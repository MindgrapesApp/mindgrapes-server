# ABOUTME: The claim-validity pass (#173): a later used_to_work_at claim ends an older works_at
# ABOUTME: claim by setting its valid_during and superseded_by, recomputed set-based and audited.
"""Claim validity: which current-state claims a later claim has ended.

The pass owns ``brain.claims.valid_during`` and, for rows where that range is
set, ``superseded_by`` ("ended by this later claim"). It recomputes the desired
end state of every in-scope claim from the whole claim graph, writes only rows
whose stored state differs, and both ends and reopens. Desired state depends
only on the claim set and each source note's clock, so the result does not
depend on capture order. Rows with ``superseded_by`` set and ``valid_during``
null are not the pass's and are never touched.

Callers hook it into their own transaction: ``lock_claim_validity`` as the
first statement, ``reconcile_claim_validity`` after the last claim or entity
write. docs/predicates.md documents the rule.
"""

from openbrain.brain.db import dictfetchall, record_correction

# ender predicate -> the current-state predicate it ends (same subject and object).
ENDED_BY = {"used_to_work_at": "works_at"}
MIN_ENDER_CONFIDENCE = 0.6
CREATED_BY = "consolidation:claim_validity"

_ENDED_REASON = "ended by a later used_to_work_at claim"
_REOPENED_REASON = "reopened: no later ender"

_LOCK_SQL = "select pg_advisory_xact_lock(hashtext('brain.claim_validity'))"

# A source note's clock: occurred_at, else the start of occurred_window, else the
# captured_at of the earliest note in its supersede lineage (an edit re-dates the
# new row, so the origin keeps the date the fact was first written down).
_TIMED_CTE = """
with recursive origin (id, origin_captured_at) as (
  select e.id, e.captured_at
    from brain.experiences e
   where not exists (select 1 from brain.experiences p where p.superseded_by = e.id)
  union all
  select n.id, o.origin_captured_at
    from origin o
    join brain.experiences p on p.id = o.id
    join brain.experiences n on n.id = p.superseded_by
),
pairs (ender, target) as (
  select * from unnest(%(enders)s::text[], %(targets)s::text[])
),
timed as (
  select c.id, c.predicate, c.confidence, c.polarity,
         coalesce(s.merged_into, s.id) as subj,
         coalesce(coalesce(o.merged_into, o.id)::text,
                  'literal:' || lower(btrim(c.object_literal))) as obj,
         min(coalesce(e.occurred_at, lower(e.occurred_window), og.origin_captured_at))
           as first_t,
         max(coalesce(e.occurred_at, lower(e.occurred_window), og.origin_captured_at))
           as last_t
    from brain.claims c
    join brain.entities s on s.id = c.subject_id
    left join brain.entities o on o.id = c.object_entity_id
    join brain.claim_sources cs on cs.claim_id = c.id
    join brain.experiences e on e.id = cs.experience_id and e.deleted_at is null
    join origin og on og.id = e.id
   where c.predicate in (select ender from pairs union select target from pairs)
     and c.polarity <> 'retracted'
   group by c.id, c.predicate, c.confidence, c.polarity, s.merged_into, s.id,
            o.merged_into, o.id, c.object_literal
),
eligible as (
  select t.id as target_id, u.id as ender_id, u.first_t, t.last_t
    from timed t
    join pairs pr on pr.target = t.predicate
    join timed u
      on u.predicate = pr.ender
     and u.polarity = 'asserted'
     and u.confidence >= %(min_confidence)s
     and u.subj = t.subj and u.obj = t.obj
),
desired as (
  select distinct on (target_id) target_id as id, ender_id as ended_by,
         first_t as valid_until
    from eligible
   where first_t > last_t
   order by target_id, first_t, ender_id
)
"""

_PLAN_SQL = (
    _TIMED_CTE
    + """
select c.id::text as claim_id,
       c.predicate,
       c.superseded_by::text as before_superseded_by,
       c.valid_during::text as before_valid_during,
       d.ended_by::text as after_superseded_by,
       case when d.id is null then null
            else tstzrange(null, d.valid_until, '[)')::text end as after_valid_during,
       d.valid_until
  from brain.claims c
  left join desired d on d.id = c.id
 where c.polarity <> 'retracted'
   and not (c.superseded_by is not null and c.valid_during is null)
   and (d.id is not null or c.valid_during is not null)
   and (c.superseded_by is distinct from d.ended_by
        or c.valid_during is distinct from
           case when d.id is null then null
                else tstzrange(null, d.valid_until, '[)') end)
 order by c.id
"""
)

_TIES_SQL = (
    _TIMED_CTE
    + """
select count(distinct target_id)
  from eligible
 where target_id not in (select id from desired)
"""
)

_APPLY_SQL = """
update brain.claims
   set valid_during = case when %(until)s::timestamptz is null then null
                           else tstzrange(null, %(until)s::timestamptz, '[)') end,
       superseded_by = %(ended_by)s::uuid
 where id = %(claim_id)s::uuid
"""


def _params() -> dict:
    return {
        "enders": list(ENDED_BY.keys()),
        "targets": list(ENDED_BY.values()),
        "min_confidence": MIN_ENDER_CONFIDENCE,
    }


def lock_claim_validity(cursor) -> None:
    """Serialize pass runs; take it first in a hooked transaction (re-entrant)."""
    cursor.execute(_LOCK_SQL)


def plan_claim_validity(cursor) -> dict:
    """Compute the pass's changes without writing.

    Returns ``{"changes": [...], "ties": n}``. Each change carries claim_id,
    predicate, before and after (``{superseded_by, valid_during}``, the range as
    text) and valid_until (the new end, or None for a reopen). ``ties`` counts
    claims with an eligible ender that does not strictly postdate them; those
    are left alone.
    """
    params = _params()
    cursor.execute(_PLAN_SQL, params)
    rows = dictfetchall(cursor)
    cursor.execute(_TIES_SQL, params)
    ties = cursor.fetchone()[0]
    changes = [
        {
            "claim_id": row["claim_id"],
            "predicate": row["predicate"],
            "before": {
                "superseded_by": row["before_superseded_by"],
                "valid_during": row["before_valid_during"],
            },
            "after": {
                "superseded_by": row["after_superseded_by"],
                "valid_during": row["after_valid_during"],
            },
            "valid_until": row["valid_until"],
        }
        for row in rows
    ]
    return {"changes": changes, "ties": ties}


def reconcile_claim_validity(cursor) -> dict:
    """Apply the plan in the caller's transaction; one correction row per change."""
    lock_claim_validity(cursor)
    plan = plan_claim_validity(cursor)
    ended = reopened = 0
    for change in plan["changes"]:
        cursor.execute(
            _APPLY_SQL,
            {
                "claim_id": change["claim_id"],
                "until": change["valid_until"],
                "ended_by": change["after"]["superseded_by"],
            },
        )
        is_end = change["valid_until"] is not None
        record_correction(
            cursor,
            target_kind="claim",
            target_id=change["claim_id"],
            before=change["before"],
            after=change["after"],
            reason=_ENDED_REASON if is_end else _REOPENED_REASON,
            created_by=CREATED_BY,
        )
        if is_end:
            ended += 1
        else:
            reopened += 1
    return {"ended": ended, "reopened": reopened, "ties": plan["ties"]}
