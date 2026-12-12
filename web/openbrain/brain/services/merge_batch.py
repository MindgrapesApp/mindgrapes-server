# ABOUTME: Batch merge decisions for /review/merges: the pending pairs with both sides' stakes and an
# ABOUTME: excerpt each, and one submit that merges or keeps apart many pairs, reporting failures per row.
"""Merge candidates decided many at a time (the guess checklist pattern, #143 S3).

merge_batch_rows lists the visible pending pairs in the review queue's stakes
order, each side carrying its name, kind, distinct notes mentioning it, live
claims touching it (both over the live entity and anything merged into it) and
one viewer-readable excerpt. The default winner is the side with more at stake.

decide_merges runs each decision on its own: a merge goes through
resolve_merge_candidate, which audits it; a keep-apart stamps the pair
kept_separate and, unlike the single-card reject, writes one correction row so
every pair a batch decided is in the activity log. A refusal or an already
decided pair is reported on its row and the rest commit.
"""

from django.db import transaction

from openbrain.brain.auth import can_viewer_read
from openbrain.brain.db import brain_cursor, dictfetchall, record_correction
from openbrain.brain.exceptions import ReviewActionRefused
from openbrain.brain.services.reviews import (
    attach_entity_names,
    resolve_merge_candidate,
    review_queue,
)

BATCH_SIZE = 25

# Per live side: live claims touching it or anything merged into it.
_SIDE_CLAIMS_SQL = """
    select coalesce(x.merged_into, x.id)::text as live_id, count(distinct c.id)::int as n
      from brain.entities x
      join brain.claims c on (c.subject_id = x.id or c.object_entity_id = x.id)
     where coalesce(x.merged_into, x.id) = any(%s::uuid[])
       and c.polarity <> 'retracted'
     group by 1
"""

# Per live side: its most recent live notes, newest first, for one readable excerpt.
_SIDE_NOTES_SQL = """
    select side.id::text as live_id, n.id::text as note_id,
           left(n.content, 240) as excerpt, n.owner, n.visibility::text as visibility
      from unnest(%s::uuid[]) as side(id)
      cross join lateral (
          select distinct on (x.captured_at, x.id) x.id, x.content, x.owner,
                 x.visibility, x.captured_at
            from brain.mentions m
            join brain.entities e on e.id = m.entity_id
            join brain.experiences x on x.id = m.experience_id
           where coalesce(e.merged_into, e.id) = side.id
             and x.deleted_at is null and x.superseded_by is null
           order by x.captured_at desc, x.id
           limit 5
      ) n
"""

_KEEP_APART_SQL = """
    update brain.merge_candidates
       set status = 'kept_separate', resolved_at = now()
     where id = %s::uuid and status = 'pending'
    returning entity_a::text as entity_a, entity_b::text as entity_b
"""


def merge_batch_rows(
    viewer: str | None, *, query: str | None = None, limit: int = BATCH_SIZE
) -> list[dict]:
    """Up to limit visible pending pairs, most at stake first, each with sides."""
    rows = review_queue("merge_candidates", stakes=True)["merge_candidates"]
    attach_entity_names(rows, "merge_candidates")
    if query:
        needle = query.casefold()
        rows = [
            r
            for r in rows
            if needle in (r.get("entity_a_name") or "").casefold()
            or needle in (r.get("entity_b_name") or "").casefold()
        ]
    rows = rows[:limit]
    if not rows:
        return []
    ids = list({r[s] for r in rows for s in ("entity_a", "entity_b")})
    with brain_cursor() as cursor:
        cursor.execute(
            "select id::text, coalesce(merged_into, id)::text as live "
            "from brain.entities where id = any(%s::uuid[])",
            [ids],
        )
        live = {r["id"]: r["live"] for r in dictfetchall(cursor)}
        live_ids = list(set(live.values()))
        cursor.execute(_SIDE_CLAIMS_SQL, [live_ids])
        claims = {r["live_id"]: r["n"] for r in dictfetchall(cursor)}
        cursor.execute(_SIDE_NOTES_SQL, [live_ids])
        excerpts: dict[str, str] = {}
        for note in dictfetchall(cursor):
            if note["live_id"] in excerpts:
                continue
            if can_viewer_read(viewer, note["owner"], note["visibility"]):
                excerpts[note["live_id"]] = note["excerpt"]
    for row in rows:
        sides = []
        for side in ("entity_a", "entity_b"):
            live_id = live.get(row[side], row[side])
            sides.append(
                {
                    "id": row[side],
                    "name": row.get(f"{side}_name"),
                    "kind": row.get(f"{side}_kind"),
                    "notes": row.get(f"{side}_count", 0),
                    "claims": claims.get(live_id, 0),
                    "excerpt": excerpts.get(live_id),
                }
            )
        row["sides"] = sides
        a, b = sides
        row["winner_id"] = (
            b["id"] if b["notes"] + b["claims"] > a["notes"] + a["claims"] else a["id"]
        )
    return rows


def _keep_apart(candidate_id: str, actor: str) -> None:
    with transaction.atomic(), brain_cursor() as cursor:
        cursor.execute(_KEEP_APART_SQL, [candidate_id])
        rows = dictfetchall(cursor)
        if not rows:
            raise ValueError(f"candidate {candidate_id} is no longer pending")
        record_correction(
            cursor,
            target_kind="entity",
            target_id=rows[0]["entity_a"],
            before={"merge_candidate": candidate_id, "status": "pending"},
            after={"status": "kept_separate", "kept_apart_from": rows[0]["entity_b"]},
            reason="kept separate in batch merge review",
            created_by=actor,
        )


def decide_merges(decisions: list[dict], *, actor: str) -> dict:
    """Apply [{id, keep, winner_id}] one pair at a time; report what failed.

    Returns {merged, kept_separate, failures: [{id, reason}]}.
    """
    result = {"merged": 0, "kept_separate": 0, "failures": []}
    for decision in decisions:
        try:
            if decision["keep"]:
                _keep_apart(decision["id"], actor)
                result["kept_separate"] += 1
            else:
                resolve_merge_candidate(
                    decision["id"],
                    "confirm",
                    winner_id=decision["winner_id"],
                    reason="merged in batch merge review",
                    created_by=actor,
                )
                result["merged"] += 1
        except (ReviewActionRefused, ValueError) as exc:
            result["failures"].append({"id": decision["id"], "reason": str(exc)})
    return result
