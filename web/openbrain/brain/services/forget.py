# ABOUTME: Lists entities named like source code and forgets them for good (#146).
# ABOUTME: forget_entities hard-deletes an entity, its merged losers, their claims and mentions, in one audited transaction.
from django.db import transaction

from openbrain.brain.db import brain_cursor, dictfetchall, record_correction
from openbrain.brain.services.code_names import looks_like_source_code

FORGET_REASON = "source code the owner chose not to remember (#146)"

_SURVIVORS_SQL = """
    select id::text as entity_id, canonical_name, kind::text as kind
      from brain.entities
     where merged_into is null
"""

# Each root plus every entity merged into it, at any depth.
_FAMILY_CTE = """
    with recursive fam(root, id) as (
        select id, id from brain.entities where id = any(%(ids)s::uuid[])
        union all
        select f.root, e.id from brain.entities e join fam f on e.merged_into = f.id
    )
"""

_COUNTS_SQL = (
    _FAMILY_CTE
    + """
    select f.root::text as entity_id,
           count(distinct f.id) - 1 as merged,
           (select count(distinct m.experience_id)
              from brain.mentions m join fam g on g.id = m.entity_id
             where g.root = f.root) as notes,
           (select count(*) from brain.claims c
             where exists (select 1 from fam g
                            where g.root = f.root
                              and (c.subject_id = g.id or c.object_entity_id = g.id)))
               as claims
      from fam f
     group by f.root
"""
)

_LOCK_SQL = (
    _FAMILY_CTE
    + """
    select f.root::text as root, e.id::text as id, e.canonical_name, e.kind::text as kind,
           e.aliases
      from fam f join brain.entities e on e.id = f.id
     order by f.root, (f.root = f.id) desc, e.canonical_name
       for update of e
"""
)

_CLAIMS_SQL = """
    select id::text as id from brain.claims
     where subject_id = any(%(ids)s::uuid[]) or object_entity_id = any(%(ids)s::uuid[])
"""

_UNSUPERSEDE_SQL = """
    update brain.claims set superseded_by = null
     where superseded_by = any(%(claims)s::uuid[]) and not (id = any(%(claims)s::uuid[]))
"""

# A pending question about a forgotten entity has nothing left to decide.
_CANCEL_QUESTIONS_SQL = """
    update brain.disambiguations d
       set status = 'cancelled', resolved_at = now(),
           resolved_choice = jsonb_build_object('action', 'cancelled', 'reason', %(reason)s)
     where d.status = 'pending'
       and exists (select 1 from unnest(%(ids)s::text[]) as i(id)
                    where d.options::text like '%%' || i.id || '%%'
                       or coalesce(d.context::text, '') like '%%' || i.id || '%%')
"""

_CANCEL_PROPOSALS_SQL = """
    update brain.proposed_corrections
       set status = 'cancelled', resolved_at = now(), resolved_by = %(actor)s
     where status = 'pending'
       and ((target_kind = 'entity' and target_id = any(%(ids)s::uuid[]))
         or (target_kind = 'claim' and target_id = any(%(claims)s::uuid[])))
"""

_DELETE_CLAIMS_SQL = "delete from brain.claims where id = any(%(claims)s::uuid[])"
_DELETE_ENTITIES_SQL = "delete from brain.entities where id = any(%(ids)s::uuid[])"


def code_name_entities() -> list[dict]:
    """Unmerged entities whose name is source code, with what forgetting removes.

    Each row: entity_id, canonical_name, kind, notes (distinct notes mentioning it
    or a merged loser), claims (where it or a loser is subject or object), merged
    (loser count). Most at stake first.
    """
    with brain_cursor() as cursor:
        cursor.execute(_SURVIVORS_SQL)
        rows = [
            r
            for r in dictfetchall(cursor)
            if looks_like_source_code(r["canonical_name"])
        ]
        if not rows:
            return []
        cursor.execute(_COUNTS_SQL, {"ids": [r["entity_id"] for r in rows]})
        counts = {c["entity_id"]: c for c in dictfetchall(cursor)}
    for row in rows:
        found = counts.get(row["entity_id"], {})
        row.update(
            notes=found.get("notes", 0),
            claims=found.get("claims", 0),
            merged=found.get("merged", 0),
        )
    rows.sort(key=lambda r: (-(r["notes"] + r["claims"]), r["canonical_name"].lower()))
    return rows


def forget_entities(entity_ids: list[str], *, actor: str) -> dict:
    """Hard-delete each entity, the entities merged into it, every claim naming any
    of them, and their mentions and merge candidates; cancel pending questions and
    proposals about them. One correction_events row per entity keeps a before
    snapshot. All or nothing; ids that no longer exist are reported in ``missing``.
    """
    ids = list(dict.fromkeys(entity_ids))
    with transaction.atomic(), brain_cursor() as cursor:
        cursor.execute(_LOCK_SQL, {"ids": ids})
        family = dictfetchall(cursor)
        roots = {r["root"] for r in family}
        all_ids = [r["id"] for r in family]
        result = {
            "forgotten": len(roots),
            "entities_deleted": len(all_ids),
            "claims_deleted": 0,
            "questions_cancelled": 0,
            "proposals_cancelled": 0,
            "missing": [i for i in ids if i not in roots],
        }
        if not all_ids:
            return result

        cursor.execute(_CLAIMS_SQL, {"ids": all_ids})
        claims = [r["id"] for r in dictfetchall(cursor)]
        claim_count = _claims_per_root(cursor, family)
        params = {
            "ids": all_ids,
            "claims": claims,
            "actor": actor,
            "reason": FORGET_REASON,
        }
        cursor.execute(_CANCEL_QUESTIONS_SQL, params)
        result["questions_cancelled"] = cursor.rowcount
        cursor.execute(_CANCEL_PROPOSALS_SQL, params)
        result["proposals_cancelled"] = cursor.rowcount
        cursor.execute(_UNSUPERSEDE_SQL, params)
        cursor.execute(_DELETE_CLAIMS_SQL, params)
        result["claims_deleted"] = cursor.rowcount
        cursor.execute(_DELETE_ENTITIES_SQL, params)

        for root in sorted(roots):
            members = [r for r in family if r["root"] == root]
            head = members[0]
            record_correction(
                cursor,
                target_kind="entity",
                target_id=root,
                before={
                    "canonical_name": head["canonical_name"],
                    "kind": head["kind"],
                    "aliases": list(head["aliases"] or []),
                    "merged_names": [m["canonical_name"] for m in members[1:]],
                    "claims": claim_count[root],
                },
                after={"forgotten": True},
                reason=FORGET_REASON,
                created_by=actor,
            )
    return result


def _claims_per_root(cursor, family: list[dict]) -> dict[str, int]:
    counts = {}
    for root in {r["root"] for r in family}:
        members = [r["id"] for r in family if r["root"] == root]
        cursor.execute(
            "select count(*) from brain.claims "
            "where subject_id = any(%s::uuid[]) or object_entity_id = any(%s::uuid[])",
            [members, members],
        )
        counts[root] = cursor.fetchone()[0]
    return counts
