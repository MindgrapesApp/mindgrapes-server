# ABOUTME: Lists entities named like source code and forgets them for good (#146).
# ABOUTME: forget_entities hard-deletes a code entity, its code-named merged losers, their claims and mentions, audited.
from django.db import transaction

from openbrain.brain.db import brain_cursor, dictfetchall, record_correction
from openbrain.brain.liveness import ROOT_ENTITY_SQL
from openbrain.brain.services.claim_validity import (
    lock_claim_validity,
    reconcile_claim_validity,
)
from openbrain.brain.services.code_names import is_code_entity
from openbrain.brain.services.reviews import PROVISIONAL_BINDING_KIND

FORGET_REASON = "source code the owner chose not to remember (#146)"

_SURVIVORS_SQL = f"""
    select id::text as entity_id, canonical_name, kind::text as kind
      from brain.entities e
     where {ROOT_ENTITY_SQL.format(alias="e")}
"""

# Each root plus every entity merged into it, at any depth.
_FAMILY_SQL = """
    with recursive fam(root, id) as (
        select id, id from brain.entities where id = any(%(ids)s::uuid[])
        union all
        select f.root, e.id from brain.entities e join fam f on e.merged_into = f.id
    )
    select f.root::text as root, e.id::text as id, e.canonical_name,
           e.kind::text as kind, e.aliases, e.merged_into::text as merged_into
      from fam f join brain.entities e on e.id = f.id
     order by f.root, (f.root = f.id) desc, e.canonical_name
"""
_LOCK_FAMILY_SQL = _FAMILY_SQL + " for update of e"

# What forgetting removes, per root, given the (root, id) pairs to delete.
_COUNTS_SQL = """
    with doomed(root, id) as (
        select * from unnest(%(roots)s::uuid[], %(ids)s::uuid[])
    )
    select d.root::text as entity_id,
           count(distinct d.id) - 1 as merged,
           (select count(distinct m.experience_id)
              from brain.mentions m join doomed g on g.id = m.entity_id
             where g.root = d.root) as notes,
           (select count(*) from brain.claims c
             where exists (select 1 from doomed g
                            where g.root = d.root
                              and (c.subject_id = g.id or c.object_entity_id = g.id)))
               as claims
      from doomed d
     group by d.root
"""

_CLAIMS_SQL = """
    select id::text as id from brain.claims
     where subject_id = any(%(ids)s::uuid[]) or object_entity_id = any(%(ids)s::uuid[])
"""

# Clears only the pointer the delete would break. A claim the pass had ended keeps
# its valid_during, so the reconcile after the deletes sees it and either hands the
# end to the next ender or reopens it, with an audit row either way.
_UNSUPERSEDE_SQL = """
    update brain.claims set superseded_by = null
     where superseded_by = any(%(claims)s::uuid[]) and not (id = any(%(claims)s::uuid[]))
"""

# A pending guessed link about a forgotten entity has nothing left to decide. Other
# questions may still offer valid choices, so they stay.
_CANCEL_QUESTIONS_SQL = """
    update brain.disambiguations d
       set status = 'cancelled', resolved_at = now(),
           resolved_choice = jsonb_build_object('action', 'cancelled', 'reason', %(reason)s)
     where d.status = 'pending'
       and d.context->>'kind' = %(provisional)s
       and exists (select 1 from unnest(%(ids)s::text[]) as i(id)
                    where d.options::text like '%%' || i.id || '%%'
                       or d.context::text like '%%' || i.id || '%%')
"""

_CANCEL_PROPOSALS_SQL = """
    update brain.proposed_corrections
       set status = 'cancelled', resolved_at = now(), resolved_by = %(actor)s
     where status = 'pending'
       and ((target_kind = 'entity' and target_id = any(%(ids)s::uuid[]))
         or (target_kind = 'claim' and target_id = any(%(claims)s::uuid[])))
"""

_UNMERGE_SQL = (
    "update brain.entities set merged_into = null where id = any(%(keep)s::uuid[])"
)
_DELETE_CLAIMS_SQL = "delete from brain.claims where id = any(%(claims)s::uuid[])"
_DELETE_ENTITIES_SQL = "delete from brain.entities where id = any(%(ids)s::uuid[])"


def _split_family(family: list[dict]) -> tuple[list[dict], list[dict]]:
    """Members to delete (the root and code-named losers) and plain-named losers to
    keep. A person merged into a code name by mistake is unmerged, not deleted."""
    doomed, kept = [], []
    for member in family:
        is_root = member["id"] == member["root"]
        if is_root or is_code_entity(member["canonical_name"], member["kind"]):
            doomed.append(member)
        else:
            kept.append(member)
    return doomed, kept


def code_name_entities() -> list[dict]:
    """Unmerged entities whose name is source code, with what forgetting removes.

    Each row: entity_id, canonical_name, kind, notes (distinct notes mentioning it
    or a code-named merged loser), claims (where any of those is subject or
    object), merged (code-named loser count), kept_names (plain-named losers that
    forgetting unmerges instead). Most at stake first.
    """
    with brain_cursor() as cursor:
        cursor.execute(_SURVIVORS_SQL)
        rows = [
            r
            for r in dictfetchall(cursor)
            if is_code_entity(r["canonical_name"], r["kind"])
        ]
        if not rows:
            return []
        cursor.execute(_FAMILY_SQL, {"ids": [r["entity_id"] for r in rows]})
        doomed, kept = _split_family(dictfetchall(cursor))
        cursor.execute(
            _COUNTS_SQL,
            {"roots": [m["root"] for m in doomed], "ids": [m["id"] for m in doomed]},
        )
        counts = {c["entity_id"]: c for c in dictfetchall(cursor)}
    for row in rows:
        found = counts.get(row["entity_id"], {})
        row.update(
            notes=found.get("notes", 0),
            claims=found.get("claims", 0),
            merged=found.get("merged", 0),
            kept_names=[
                m["canonical_name"] for m in kept if m["root"] == row["entity_id"]
            ],
        )
    rows.sort(key=lambda r: (-(r["notes"] + r["claims"]), r["canonical_name"].lower()))
    return rows


def forget_entities(entity_ids: list[str], *, actor: str) -> dict:
    """Hard-delete each entity and its code-named merged losers, every claim naming
    any of them, and their mentions and merge candidates; unmerge plain-named losers
    so they survive; cancel pending guessed links and proposals about the deleted
    ones. One correction_events row per entity keeps a before snapshot. All or
    nothing; ids that no longer exist are reported in ``missing``.
    """
    ids = list(dict.fromkeys(entity_ids))
    with transaction.atomic(), brain_cursor() as cursor:
        lock_claim_validity(cursor)
        cursor.execute(_LOCK_FAMILY_SQL, {"ids": ids})
        family = dictfetchall(cursor)
        roots = {r["root"] for r in family}
        doomed, kept = _split_family(family)
        doomed_ids = [m["id"] for m in doomed]
        result = {
            "forgotten": len(roots),
            "entities_deleted": len(doomed_ids),
            "entities_unmerged": len(kept),
            "claims_deleted": 0,
            "questions_cancelled": 0,
            "proposals_cancelled": 0,
            "missing": [i for i in ids if i not in roots],
        }
        if not doomed_ids:
            return result

        cursor.execute(_CLAIMS_SQL, {"ids": doomed_ids})
        claims = [r["id"] for r in dictfetchall(cursor)]
        claim_count = _claims_per_root(cursor, doomed)
        params = {
            "ids": doomed_ids,
            "claims": claims,
            "keep": [m["id"] for m in kept if m["merged_into"] in doomed_ids],
            "actor": actor,
            "reason": FORGET_REASON,
            "provisional": PROVISIONAL_BINDING_KIND,
        }
        cursor.execute(_CANCEL_QUESTIONS_SQL, params)
        result["questions_cancelled"] = cursor.rowcount
        cursor.execute(_CANCEL_PROPOSALS_SQL, params)
        result["proposals_cancelled"] = cursor.rowcount
        cursor.execute(_UNMERGE_SQL, params)
        cursor.execute(_UNSUPERSEDE_SQL, params)
        cursor.execute(_DELETE_CLAIMS_SQL, params)
        result["claims_deleted"] = cursor.rowcount
        cursor.execute(_DELETE_ENTITIES_SQL, params)
        reconcile_claim_validity(cursor)

        for root in sorted(roots):
            members = [m for m in doomed if m["root"] == root]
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
                    "unmerged_names": [
                        m["canonical_name"] for m in kept if m["root"] == root
                    ],
                    "claims": claim_count[root],
                },
                after={"forgotten": True},
                reason=FORGET_REASON,
                created_by=actor,
            )
    return result


def _claims_per_root(cursor, doomed: list[dict]) -> dict[str, int]:
    counts = {}
    for root in {m["root"] for m in doomed}:
        members = [m["id"] for m in doomed if m["root"] == root]
        cursor.execute(
            "select count(*) from brain.claims "
            "where subject_id = any(%s::uuid[]) or object_entity_id = any(%s::uuid[])",
            [members, members],
        )
        counts[root] = cursor.fetchone()[0]
    return counts
