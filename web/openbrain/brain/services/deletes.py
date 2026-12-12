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
"""

from datetime import datetime

from django.db import transaction

from openbrain.brain.auth import can_edit_visibility, can_viewer_read
from openbrain.brain.db import brain_cursor, dictfetchall, record_correction
from openbrain.brain.exceptions import ExperienceNotFound, NotOwner, Superseded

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

# Claims sourced by this experience whose only remaining live source was it.
_ORPHANED_CLAIMS_SQL = """
    with affected as (
        select cs.claim_id::text as claim_id
          from brain.claim_sources cs
         where cs.experience_id = %(id)s::uuid
    )
    select a.claim_id
      from affected a
      join brain.claims c on c.id::text = a.claim_id
     where c.polarity = 'asserted'
       and not exists (
           select 1
             from brain.claim_sources cs2
             join brain.experiences e2 on e2.id = cs2.experience_id
            where cs2.claim_id::text = a.claim_id
              and cs2.experience_id <> %(id)s::uuid
              and e2.deleted_at is null
              and e2.superseded_by is null
       )
"""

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

_PREVIEW_SQL = """
    with sel as (select unnest(%(ids)s::uuid[]) as id)
    select
      (select count(distinct c.id)::int
         from brain.claims c
        where c.polarity = 'asserted'
          and exists (select 1 from brain.claim_sources cs
                        join brain.experiences e on e.id = cs.experience_id
                       where cs.claim_id = c.id
                         and cs.experience_id in (select id from sel)
                         and e.deleted_at is null and e.superseded_by is null)
          and not exists (select 1 from brain.claim_sources cs
                            join brain.experiences e on e.id = cs.experience_id
                           where cs.claim_id = c.id
                             and cs.experience_id not in (select id from sel)
                             and e.deleted_at is null and e.superseded_by is null)
      ) as claims_to_retract,
      (select count(distinct m.entity_id)::int
         from brain.mentions m where m.experience_id in (select id from sel)
      ) as mentioned_entity_count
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


def _apply_soft_delete(
    cursor,
    viewer: str,
    experience_id: str,
    *,
    already_deleted: bool,
    reason: str,
    created_by: str | None = None,
) -> tuple[datetime, list[str]]:
    cursor.execute(_SOFT_DELETE_SQL, [experience_id])
    deleted_at = cursor.fetchone()[0]

    retracted_claim_ids: list[str] = []
    if not already_deleted:
        cursor.execute(_ORPHANED_CLAIMS_SQL, {"id": experience_id})
        retracted_claim_ids = [r["claim_id"] for r in dictfetchall(cursor)]
        created_by = created_by or f"ui-session:{viewer}"
        for claim_id in retracted_claim_ids:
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
        record_correction(
            cursor,
            target_kind="experience",
            target_id=experience_id,
            before={"deleted_at": None},
            after={"deleted_at": deleted_at.isoformat()},
            reason=reason,
            created_by=created_by,
        )
    return deleted_at, retracted_claim_ids


def soft_delete_experience(
    viewer: str | None,
    experience_id: str,
    *,
    reason: str = "soft-delete via UI",
    created_by: str | None = None,
) -> dict:
    """Soft-delete an experience (owner only) and auto-retract sole-source claims.

    Raises ExperienceNotFound when missing or not viewer-readable, NotOwner when
    readable but not owned. Idempotent: a second call sets already_deleted and
    retracts nothing. reason / created_by label the audit rows (default: the UI
    delete by ui-session:<viewer>); resolve_correction passes its own.
    """
    with transaction.atomic(), brain_cursor() as cursor:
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
        deleted_at, retracted_claim_ids = _apply_soft_delete(
            cursor,
            viewer,
            experience_id,
            already_deleted=already_deleted,
            reason=reason,
            created_by=created_by,
        )

    return {
        "deleted_at": deleted_at,
        "retracted_claim_ids": retracted_claim_ids,
        "already_deleted": already_deleted,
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
    """Counts for the bulk-retract confirm modal; writes nothing.

    Raises ExperienceNotFound / NotOwner / Superseded by _check_batch precedence.
    """
    with brain_cursor() as cursor:
        cursor.execute(_BATCH_SELECT_SQL, [experience_ids])
        _check_batch(viewer, experience_ids, dictfetchall(cursor))
        cursor.execute(_PREVIEW_SQL, {"ids": experience_ids})
        counts = dictfetchall(cursor)[0]
    return {
        "count": len(experience_ids),
        "claims_to_retract": counts["claims_to_retract"],
        "mentioned_entity_count": counts["mentioned_entity_count"],
        "ids": list(experience_ids),
    }


def retract_experiences(viewer: str, experience_ids: list[str]) -> dict:
    """Soft-delete a batch of the viewer's experiences in one transaction.

    Claims whose live sources are all in the batch are retracted. Already
    retracted ids are reported and skipped. Raises like retract_preview and
    writes nothing when it does.
    """
    retracted: list[str] = []
    already_retracted: list[str] = []
    retracted_claim_ids: list[str] = []
    with transaction.atomic(), brain_cursor() as cursor:
        cursor.execute(_BATCH_SELECT_SQL + " for update", [experience_ids])
        rows = dictfetchall(cursor)
        _check_batch(viewer, experience_ids, rows)
        by_id = {r["id"]: r for r in rows}
        for experience_id in experience_ids:
            if by_id[experience_id]["deleted_at"] is not None:
                already_retracted.append(experience_id)
                continue
            _, claim_ids = _apply_soft_delete(
                cursor,
                viewer,
                experience_id,
                already_deleted=False,
                reason="bulk retract via UI",
            )
            retracted.append(experience_id)
            retracted_claim_ids.extend(claim_ids)
    return {
        "retracted": retracted,
        "already_retracted": already_retracted,
        "retracted_claim_ids": retracted_claim_ids,
    }
