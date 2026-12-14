"""Soft-delete + usage-count read for the Brain UI (US-6).

One transaction that sets
deleted_at and retracts every claim whose only remaining live source was this
experience ("live" = no deleted_at and no superseded_by), writing one
correction_event per retraction plus one for the experience. Re-deleting is a
no-op — the coalesce keeps the original timestamp and no further rows are written.

get_usage backs the delete-confirm modal: claim count, mentioned-entity count,
and entity names, gated by the same read-privacy rule (missing or not-readable →
None, which the view renders as a 404).

retract_preview and retract_experiences are the batch retract for the Search page
(#117): a read-only preview of the batch, then one all-or-nothing retract.

The cascade (#147): preview and apply run the same _CASCADE_*_SQL over the same
live ids, so the confirm lists exactly what the retract will do: the claims it
retracts (every live source is in the batch), how many claims survive on other
notes, the entities left with no live mention and no live claim, and the open
review items tied to the notes. Retract cancels the pending guesses whose source note it retracts;
their tokens go on the experience's correction row (correction_events has no
target_kind for a disambiguation). Retracts serialize on one advisory lock, so
two concurrent retracts can't each see the other's note as a live source and
leave a claim asserted with none (#118).
"""

from datetime import datetime

from django.db import transaction

from openbrain.brain.auth import can_edit_visibility, can_viewer_read
from openbrain.brain.db import brain_cursor, dictfetchall, record_correction
from openbrain.brain.exceptions import ExperienceNotFound, NotOwner, Superseded
from openbrain.brain.liveness import VISIBLE_CLAIM_SQL
from openbrain.brain.services.claim_validity import (
    lock_claim_validity,
    reconcile_claim_validity,
)

_SELECT_SQL = """
    select owner, visibility::text as visibility, deleted_at
      from brain.experiences
     where id = %s::uuid
     for update
"""

_SOFT_DELETE_SQL = """
    update brain.experiences
       set deleted_at = coalesce(deleted_at, now())
     where id = %s::uuid
    returning deleted_at
"""

# Asserted claims the batch sources, each flagged retract when no live note
# outside the batch supports it. Shared by preview and apply.
_CASCADE_CLAIMS_SQL = """
    with sel as (select unnest(%(ids)s::uuid[]) as id),
    sourced as (
        select distinct c.id, c.subject_id, c.predicate, c.object_entity_id,
               c.object_literal
          from brain.claims c
          join brain.claim_sources cs on cs.claim_id = c.id
         where cs.experience_id in (select id from sel)
           and c.polarity = 'asserted'
    )
    select s.id::text as claim_id,
           subj.canonical_name as subject,
           s.predicate,
           coalesce(obj.canonical_name, s.object_literal) as object,
           not exists (
               select 1
                 from brain.claim_sources cs2
                 join brain.experiences e2 on e2.id = cs2.experience_id
                where cs2.claim_id = s.id
                  and cs2.experience_id not in (select id from sel)
                  and e2.deleted_at is null
                  and e2.superseded_by is null
           ) as retract
      from sourced s
      left join brain.entities subj on subj.id = s.subject_id
      left join brain.entities obj on obj.id = s.object_entity_id
     order by subj.canonical_name, s.predicate, s.id
"""


def orphaned_root_sql(
    root: str, excluded_notes: str | None, excluded_claims: str
) -> str:
    """SQL boolean: the root entity is left with no live mention and no live claim.

    The husk rule (#143 S4), shared by the retract cascade (#147) and retire
    (#128 S2). root is a SQL expression naming a root entity id. A mention counts
    when its note is live and not in excluded_notes (a subquery of note ids, or
    None for no exclusion). A claim counts when it is not retracted, not in
    excluded_claims (a subquery of claim ids), and visible: a claim to a retired
    entity is hidden, so it is no live link. Mentions and claims roll up over
    merged_into, which is one level deep (init/23).
    """
    notes_leg = (
        f"and orm.experience_id not in ({excluded_notes})" if excluded_notes else ""
    )
    return f"""(
           not exists (
               select 1
                 from brain.mentions orm
                 join brain.entities ore on ore.id = orm.entity_id
                 join brain.experiences orx on orx.id = orm.experience_id
                where coalesce(ore.merged_into, ore.id) = {root}
                  {notes_leg}
                  and orx.deleted_at is null
                  and orx.superseded_by is null
           )
           and not exists (
               select 1
                 from brain.entities orn
                 join brain.claims orc
                   on orc.subject_id = orn.id or orc.object_entity_id = orn.id
                where (orn.id = {root} or orn.merged_into = {root})
                  and orc.polarity <> 'retracted'
                  and orc.id not in ({excluded_claims})
                  and {VISIBLE_CLAIM_SQL.format(claim="orc")}
           ))"""


# Live entities the batch touches: mentioned by a batch note, or the subject or
# object of a claim a batch note sources (a claim-pass guess binds a claim and
# writes no mention). Merged losers roll up to their live entity (merged_into is
# one level deep per init/23); a root already retired (#128) is left out.
# Orphaned follows the husk rule (orphaned_root_sql) as it will stand after the
# retract: no live mention from a note outside the batch, and no live claim left
# once the batch's claims are retracted.
_CASCADE_ENTITIES_SQL = f"""
    with sel as (select unnest(%(ids)s::uuid[]) as id),
    retracting as (
        select c.id
          from brain.claims c
         where c.polarity = 'asserted'
           and exists (select 1 from brain.claim_sources cs
                        where cs.claim_id = c.id
                          and cs.experience_id in (select id from sel))
           and not exists (
               select 1
                 from brain.claim_sources cs2
                 join brain.experiences e2 on e2.id = cs2.experience_id
                where cs2.claim_id = c.id
                  and cs2.experience_id not in (select id from sel)
                  and e2.deleted_at is null
                  and e2.superseded_by is null)
    ),
    touched as (
        select coalesce(e.merged_into, e.id) as root
          from brain.mentions m
          join brain.entities e on e.id = m.entity_id
         where m.experience_id in (select id from sel)
        union
        select coalesce(e.merged_into, e.id)
          from brain.claim_sources cs
          join brain.claims c on c.id = cs.claim_id
          join brain.entities e on e.id in (c.subject_id, c.object_entity_id)
         where cs.experience_id in (select id from sel)
    )
    select r.id::text as entity_id, r.canonical_name as name, r.kind::text as kind,
           {orphaned_root_sql("r.id", "select id from sel", "select id from retracting")}
           as orphaned
      from touched t
      join brain.entities r on r.id = t.root
     where r.retired_at is null
     order by r.canonical_name, r.id
"""

# Pending questions whose source note is in the batch.
_CASCADE_GUESSES_SQL = """
    select token::text as token, question
      from brain.disambiguations
     where status = 'pending'
       and context->>'experience_id' = any(%(ids)s::text[])
     order by created_at, token
"""

# Pending merge pairs with a side in the given entities (the would-be orphans).
_CASCADE_MERGES_SQL = """
    select mc.id::text as id, ea.canonical_name as name_a, eb.canonical_name as name_b
      from brain.merge_candidates mc
      join brain.entities ea on ea.id = mc.entity_a
      join brain.entities eb on eb.id = mc.entity_b
     where mc.status = 'pending'
       and (mc.entity_a = any(%(entities)s::uuid[])
            or mc.entity_b = any(%(entities)s::uuid[]))
     order by mc.created_at, mc.id
"""

_CANCEL_GUESSES_SQL = """
    update brain.disambiguations
       set status = 'cancelled', resolved_at = now(),
           resolved_choice = jsonb_build_object(
               'action', 'cancelled', 'reason', 'source note retracted')
     where status = 'pending'
       and context->>'experience_id' = %s
    returning token::text
"""

_LOCK_CLAIMS_SQL = """
    select id from brain.claims where id = any(%s::uuid[]) for update
"""

# One lock for every retract, so liveness checks never race (#118).
_RETRACT_LOCK_SQL = "select pg_advisory_xact_lock(hashtext('brain.retract'))"

_RETRACT_CLAIM_SQL = """
    update brain.claims
       set polarity = 'retracted'
     where id = %s::uuid
       and polarity = 'asserted'
"""

_USAGE_EXISTS_SQL = """
    select owner, visibility::text as visibility
      from brain.experiences
     where id = %s::uuid
"""

_USAGE_SQL = """
    select
      (select count(*)::int
         from brain.claim_sources
        where experience_id = %(id)s::uuid)                 as claim_count,
      (select count(*)::int
         from brain.mentions
        where experience_id = %(id)s::uuid)                 as mentioned_entity_count,
      coalesce((select array_agg(e.canonical_name order by e.canonical_name)
         from brain.mentions m
         join brain.entities e on e.id = m.entity_id
        where m.experience_id = %(id)s::uuid), '{}'::text[]) as mentioned_entity_names
"""

_BATCH_SELECT_SQL = """
    select id::text as id, owner, visibility::text as visibility,
           deleted_at, superseded_by
      from brain.experiences
     where id = any(%s::uuid[])
     order by id
"""


def get_usage(viewer: str, experience_id: str) -> dict | None:
    """Usage counts for the delete-confirm modal, or None when missing/private."""
    with brain_cursor() as cursor:
        cursor.execute(_USAGE_EXISTS_SQL, [experience_id])
        rows = dictfetchall(cursor)
        if not rows:
            return None
        if not can_viewer_read(viewer, rows[0]["owner"], rows[0]["visibility"]):
            return None
        cursor.execute(_USAGE_SQL, {"id": experience_id})
        return dictfetchall(cursor)[0]


def _cascade(cursor, live_ids: list[str]) -> dict:
    """What retracting live_ids touches. Read-only; preview and apply share it."""
    if not live_ids:
        return {
            "claims_retracted": [],
            "claims_kept": 0,
            "entities_orphaned": [],
            "entities_kept": [],
            "guesses": [],
            "merges": [],
        }
    cursor.execute(_CASCADE_CLAIMS_SQL, {"ids": live_ids})
    claims = dictfetchall(cursor)
    cursor.execute(_CASCADE_ENTITIES_SQL, {"ids": live_ids})
    entities = dictfetchall(cursor)
    orphaned = [e for e in entities if e.pop("orphaned")]
    cursor.execute(_CASCADE_GUESSES_SQL, {"ids": live_ids})
    guesses = dictfetchall(cursor)
    merges: list[dict] = []
    if orphaned:
        cursor.execute(
            _CASCADE_MERGES_SQL, {"entities": [e["entity_id"] for e in orphaned]}
        )
        merges = dictfetchall(cursor)
    retracted = [c for c in claims if c.pop("retract")]
    return {
        "claims_retracted": retracted,
        "claims_kept": len(claims) - len(retracted),
        "entities_orphaned": orphaned,
        "entities_kept": [e for e in entities if e not in orphaned],
        "guesses": guesses,
        "merges": merges,
    }


def _apply_retract(
    cursor,
    experience_ids: list[str],
    *,
    reason: str,
    created_by: str,
) -> dict:
    """Retract live experience_ids in the caller's transaction, which already holds
    _RETRACT_LOCK_SQL: soft-delete each,
    retract the claims the cascade flags, cancel each note's pending guesses, and
    audit every change. Returns the timestamps, retracted claims and cancelled
    guess tokens."""
    cascade = _cascade(cursor, experience_ids)
    claim_ids = [c["claim_id"] for c in cascade["claims_retracted"]]
    if claim_ids:
        cursor.execute(_LOCK_CLAIMS_SQL, [claim_ids])
    for claim_id in claim_ids:
        cursor.execute(_RETRACT_CLAIM_SQL, [claim_id])
        record_correction(
            cursor,
            target_kind="claim",
            target_id=claim_id,
            before={"polarity": "asserted"},
            after={"polarity": "retracted"},
            reason="auto-retract: sole source deleted",
            created_by=created_by,
        )
    deleted: dict[str, datetime] = {}
    cancelled: list[str] = []
    for experience_id in experience_ids:
        cursor.execute(_SOFT_DELETE_SQL, [experience_id])
        deleted_at = cursor.fetchone()[0]
        deleted[experience_id] = deleted_at
        cursor.execute(_CANCEL_GUESSES_SQL, [experience_id])
        tokens = [r[0] for r in cursor.fetchall()]
        cancelled.extend(tokens)
        after = {"deleted_at": deleted_at.isoformat()}
        if tokens:
            after["cancelled_guesses"] = tokens
        record_correction(
            cursor,
            target_kind="experience",
            target_id=experience_id,
            before={"deleted_at": None},
            after=after,
            reason=reason,
            created_by=created_by,
        )
    reconcile_claim_validity(cursor)
    return {
        "deleted_at": deleted,
        "retracted_claim_ids": claim_ids,
        "cancelled_guesses": cancelled,
    }


def soft_delete_experience(
    viewer: str | None,
    experience_id: str,
    *,
    reason: str = "soft-delete via UI",
    created_by: str | None = None,
) -> dict:
    """Soft-delete an experience (owner only) and auto-retract sole-source claims.

    Raises ExperienceNotFound when missing or not viewer-readable, NotOwner when
    readable but not owned. Also cancels the note's pending guesses (#147).
    Idempotent: a second call sets already_deleted and retracts nothing. reason / created_by label the audit rows (default: the UI
    delete by ui-session:<viewer>); resolve_correction passes its own.
    """
    with transaction.atomic(), brain_cursor() as cursor:
        lock_claim_validity(cursor)
        cursor.execute(_RETRACT_LOCK_SQL)
        cursor.execute(_SELECT_SQL, [experience_id])
        rows = dictfetchall(cursor)
        if not rows:
            raise ExperienceNotFound(experience_id)
        before = rows[0]
        if not can_viewer_read(viewer, before["owner"], before["visibility"]):
            raise ExperienceNotFound(experience_id)
        if not can_edit_visibility(viewer, before["owner"]):
            raise NotOwner(experience_id)

        already_deleted = before["deleted_at"] is not None
        if already_deleted:
            return {
                "deleted_at": before["deleted_at"],
                "retracted_claim_ids": [],
                "cancelled_guesses": [],
                "already_deleted": True,
            }
        applied = _apply_retract(
            cursor,
            [experience_id],
            reason=reason,
            created_by=created_by or f"ui-session:{viewer}",
        )

    return {
        "deleted_at": applied["deleted_at"][experience_id],
        "retracted_claim_ids": applied["retracted_claim_ids"],
        "cancelled_guesses": applied["cancelled_guesses"],
        "already_deleted": False,
    }


def _check_batch(viewer: str, ids: list[str], rows: list[dict]) -> None:
    """Raise by precedence over the whole batch: 404, then 403, then 409."""
    by_id = {r["id"]: r for r in rows}
    missing = False
    not_owned = False
    superseded = False
    for experience_id in ids:
        row = by_id.get(experience_id)
        if row is None or not can_viewer_read(viewer, row["owner"], row["visibility"]):
            missing = True
        elif not can_edit_visibility(viewer, row["owner"]):
            not_owned = True
        elif row["superseded_by"] is not None:
            superseded = True
    if missing:
        raise ExperienceNotFound(ids)
    if not_owned:
        raise NotOwner(ids)
    if superseded:
        raise Superseded(ids)


def retract_preview(viewer: str, experience_ids: list[str]) -> dict:
    """The retract-confirm modal's content (single and batch); writes nothing.

    cascade is what retract_experiences would do to the ids not yet retracted
    (see _cascade). Raises ExperienceNotFound / NotOwner / Superseded by
    _check_batch precedence.
    """
    with brain_cursor() as cursor:
        cursor.execute(_BATCH_SELECT_SQL, [experience_ids])
        rows = dictfetchall(cursor)
        _check_batch(viewer, experience_ids, rows)
        live = [r["id"] for r in rows if r["deleted_at"] is None]
        cascade = _cascade(cursor, live)
    return {
        "count": len(experience_ids),
        "claims_to_retract": len(cascade["claims_retracted"]),
        "mentioned_entity_count": len(cascade["entities_orphaned"])
        + len(cascade["entities_kept"]),
        "ids": list(experience_ids),
        "cascade": cascade,
    }


def retract_experiences(viewer: str, experience_ids: list[str]) -> dict:
    """Soft-delete a batch of the viewer's experiences in one transaction.

    Claims whose live sources are all in the batch are retracted and the notes'
    pending guesses are cancelled, exactly as retract_preview listed. Already
    retracted ids are reported and skipped. Raises like retract_preview and
    writes nothing when it does.
    """
    with transaction.atomic(), brain_cursor() as cursor:
        lock_claim_validity(cursor)
        cursor.execute(_RETRACT_LOCK_SQL)
        cursor.execute(_BATCH_SELECT_SQL + " for update", [experience_ids])
        rows = dictfetchall(cursor)
        _check_batch(viewer, experience_ids, rows)
        by_id = {r["id"]: r for r in rows}
        retracted = [i for i in experience_ids if by_id[i]["deleted_at"] is None]
        already_retracted = [i for i in experience_ids if i not in retracted]
        applied = _apply_retract(
            cursor,
            retracted,
            reason="bulk retract via UI",
            created_by=f"ui-session:{viewer}",
        )
    return {
        "retracted": retracted,
        "already_retracted": already_retracted,
        "retracted_claim_ids": applied["retracted_claim_ids"],
        "cancelled_guesses": applied["cancelled_guesses"],
    }
