# ABOUTME: Entity & claim identity-repair write services — the identity
# ABOUTME: block of the MCP tools (merge/rename/retract/split/unmerge/resolve).
"""Entity-identity repair for the MCP server (issue #120, Slice C).

Every mutation runs in its own transaction and writes at least one
brain.correction_events row via record_correction, so each change is auditable
and reversible. split_entity is the
brain's only HARD reference rewrite (mentions + claims physically repointed);
the rest are soft (merge sets merged_into, reads chase the pointer).
"""

import json

from django.db import transaction

from openbrain.brain.db import (
    brain_cursor,
    dictfetchall,
    record_correction,
    to_vector_literal,
)
from openbrain.brain.embeddings import embed_query
from openbrain.brain.exceptions import EntityMerged, ReviewActionRefused
from openbrain.brain.liveness import LIVE_ENTITY_SQL
from openbrain.brain.services.name_matching import recommend_action

EntityKind = ("person", "org", "event", "place", "concept", "animal")


def normalize_split_into(into: dict, source_kind: str) -> dict:
    """Decide whether split_entity mints a fresh entity or repoints an existing one.

    Exactly one of into.canonical_name (mint new) / into.entity_id (existing
    target) must be present; a blank canonical_name counts as absent so an empty
    string can't silently mint a nameless entity. kind defaults to the source
    entity's kind.
    """
    canonical = into.get("canonical_name")
    has_create = isinstance(canonical, str) and canonical.strip() != ""
    entity_id = into.get("entity_id")
    has_existing = isinstance(entity_id, str) and entity_id.strip() != ""

    if has_create == has_existing:
        raise ValueError(
            "normalize_split_into: provide exactly one of into.canonical_name "
            "(mint new) or into.entity_id (existing target)"
        )
    if has_existing:
        return {"mode": "existing", "entity_id": entity_id.strip()}
    return {
        "mode": "create",
        "canonical_name": canonical.strip(),
        "kind": into.get("kind") or source_kind,
        "aliases": into.get("aliases") or [],
        "metadata": into.get("metadata") or {},
    }


_ENTITY_FOR_UPDATE_SQL = """
    select id::text, kind::text as kind, canonical_name, aliases, merged_into::text
      from brain.entities where id = %s::uuid for update
"""


def merge_entities_on_cursor(
    cursor,
    loser_id: str,
    winner_id: str,
    *,
    reason: str | None = None,
    created_by: str = "mcp:merge_entities",
) -> dict:
    """Soft-merge loser into winner on the caller's cursor: append aliases, set
    merged_into, flatten any pointers left behind the loser, resolve any pending
    candidate, audit.

    The cursor-level core of the merge path. merge_entities wraps it in its own
    transaction; the second-stage auto-merge (entity_resolver) calls it inside the
    capture transaction so the two paths write identical rows + correction_events.
    Returns {loser_id, winner_id, correction_event_id, alias_appended}.
    """
    if loser_id == winner_id:
        raise ValueError("merge_entities: loser_id and winner_id must differ")

    cursor.execute(_ENTITY_FOR_UPDATE_SQL, [loser_id])
    loser_rows = dictfetchall(cursor)
    if not loser_rows:
        raise ValueError(f"merge_entities: loser_id {loser_id} not found")
    loser = loser_rows[0]
    if loser["merged_into"]:
        raise EntityMerged(
            f"merge_entities: loser_id {loser_id} is already merged into "
            f"{loser['merged_into']}",
            entity_id=loser_id,
            merged_into=loser["merged_into"],
        )

    cursor.execute(_ENTITY_FOR_UPDATE_SQL, [winner_id])
    winner_rows = dictfetchall(cursor)
    if not winner_rows:
        raise ValueError(f"merge_entities: winner_id {winner_id} not found")
    winner = winner_rows[0]
    if winner["merged_into"]:
        raise EntityMerged(
            f"merge_entities: winner_id {winner_id} is itself merged into "
            f"{winner['merged_into']}",
            entity_id=winner_id,
            merged_into=winner["merged_into"],
        )
    if loser["kind"] != winner["kind"]:
        raise ValueError(
            f"merge_entities: kind mismatch (loser={loser['kind']}, "
            f"winner={winner['kind']})"
        )

    # Append the loser's canonical_name + every alias onto the winner so a
    # future search by any historical surface form still resolves.
    incoming = [loser["canonical_name"], *loser["aliases"]]
    cursor.execute(
        """
        update brain.entities
           set aliases = coalesce((
             select array_agg(distinct a)
               from unnest(coalesce(aliases, '{}'::text[]) || %s::text[]) a
              where a is not null
                and a <> %s
           ), '{}'::text[])
         where id = %s::uuid
        returning aliases
        """,
        [incoming, winner["canonical_name"], winner["id"]],
    )
    new_aliases = dictfetchall(cursor)[0]["aliases"]
    alias_appended = len(new_aliases or []) > len(winner["aliases"])

    cursor.execute(
        "update brain.entities set merged_into = %s::uuid where id = %s::uuid",
        [winner["id"], loser["id"]],
    )

    # Path compression: anything already pointing at the loser now points past it,
    # straight at the winner. merged_into means "the survivor", so it must stay one
    # level deep — the guards above refuse a merged loser or a merged winner, but
    # nothing stopped an *existing* loser from being orphaned behind its winner.
    # Left alone, A->B plus merge(B, C) yields A->B->C, and every merge-aware read
    # has to walk the chain instead of dereferencing once (#81).
    cursor.execute(
        "select id::text, merged_into::text from brain.entities "
        "where merged_into = %s::uuid for update",
        [loser["id"]],
    )
    orphaned = dictfetchall(cursor)
    if orphaned:
        cursor.execute(
            "update brain.entities set merged_into = %s::uuid where merged_into = %s::uuid",
            [winner["id"], loser["id"]],
        )
        for row in orphaned:
            record_correction(
                cursor,
                target_kind="entity",
                target_id=row["id"],
                before={"merged_into": row["merged_into"]},
                # compressed_via names the merge that moved this pointer, so
                # unmerge_entity can find and reverse exactly these repoints
                # instead of guessing from the winner's current loser set.
                after={"merged_into": winner["id"], "compressed_via": loser["id"]},
                reason=f"path compression: {loser['id']} merged into {winner['id']}",
                created_by=created_by,
            )

    # Mark any pending merge_candidates row covering this pair as resolved.
    cursor.execute(
        """
        update brain.merge_candidates
           set status = 'merged', resolved_at = now()
         where status = 'pending'
           and entity_a = least(%s::uuid, %s::uuid)
           and entity_b = greatest(%s::uuid, %s::uuid)
        """,
        [loser["id"], winner["id"], loser["id"], winner["id"]],
    )

    correction_id = record_correction(
        cursor,
        target_kind="entity",
        target_id=loser["id"],
        before={
            "canonical_name": loser["canonical_name"],
            "aliases": loser["aliases"],
            "merged_into": None,
        },
        after={"merged_into": winner["id"]},
        reason=reason,
        created_by=created_by,
    )

    return {
        "loser_id": loser["id"],
        "winner_id": winner["id"],
        "correction_event_id": correction_id,
        "alias_appended": alias_appended,
    }


def merge_entities(
    loser_id: str,
    winner_id: str,
    *,
    reason: str | None = None,
    created_by: str = "mcp:merge_entities",
) -> dict:
    """Soft-merge loser into winner: append aliases, set merged_into, audit.

    Returns {loser_id, winner_id, correction_event_id, alias_appended}.
    """
    with transaction.atomic(), brain_cursor() as cursor:
        return merge_entities_on_cursor(
            cursor, loser_id, winner_id, reason=reason, created_by=created_by
        )


def rename_entity(
    entity_id: str,
    new_canonical_name: str,
    *,
    reason: str | None = None,
    created_by: str = "mcp:rename_entity",
) -> dict:
    """Change an entity's canonical_name, preserving the old name as an alias."""
    new_name = new_canonical_name.strip()
    if not new_name:
        raise ValueError("rename_entity: new_canonical_name must be non-empty")

    with transaction.atomic(), brain_cursor() as cursor:
        cursor.execute(
            "select id::text, canonical_name, aliases, merged_into::text "
            "from brain.entities where id = %s::uuid for update",
            [entity_id],
        )
        rows = dictfetchall(cursor)
        if not rows:
            raise ValueError(f"rename_entity: entity {entity_id} not found")
        e = rows[0]
        if e["canonical_name"] == new_name:
            # No-op rename. Skip the audit row entirely; correction_events should
            # only fire on actual state transitions.
            return {
                "entity_id": e["id"],
                "old_canonical_name": e["canonical_name"],
                "new_canonical_name": new_name,
                "correction_event_id": "",
            }

        cursor.execute(
            """
            update brain.entities
               set canonical_name = %s,
                   aliases = (
                     select array_agg(distinct a)
                       from unnest(coalesce(aliases, '{}'::text[]) || array[%s]::text[]) a
                      where a is not null and a <> %s
                   )
             where id = %s::uuid
            """,
            [new_name, e["canonical_name"], new_name, e["id"]],
        )
        correction_id = record_correction(
            cursor,
            target_kind="entity",
            target_id=e["id"],
            before={"canonical_name": e["canonical_name"], "aliases": e["aliases"]},
            after={"canonical_name": new_name},
            reason=reason,
            created_by=created_by,
        )

    return {
        "entity_id": e["id"],
        "old_canonical_name": e["canonical_name"],
        "new_canonical_name": new_name,
        "correction_event_id": correction_id,
    }


def retract_claim(
    claim_id: str,
    reason: str,
    *,
    created_by: str = "mcp:retract_claim",
) -> dict:
    """Mark a claim retracted (polarity='retracted') so it stops surfacing."""
    if not reason or not reason.strip():
        raise ValueError("retract_claim: reason is required for audit trail")

    with transaction.atomic(), brain_cursor() as cursor:
        cursor.execute(
            "select id::text, polarity::text as polarity "
            "from brain.claims where id = %s::uuid for update",
            [claim_id],
        )
        rows = dictfetchall(cursor)
        if not rows:
            raise ValueError(f"retract_claim: claim {claim_id} not found")
        c = rows[0]
        if c["polarity"] == "retracted":
            raise ValueError(f"retract_claim: claim {claim_id} is already retracted")

        cursor.execute(
            "update brain.claims set polarity = 'retracted' where id = %s::uuid",
            [c["id"]],
        )
        correction_id = record_correction(
            cursor,
            target_kind="claim",
            target_id=c["id"],
            before={"polarity": c["polarity"]},
            after={"polarity": "retracted"},
            reason=reason,
            created_by=created_by,
        )

    return {
        "claim_id": c["id"],
        "prior_polarity": c["polarity"],
        "correction_event_id": correction_id,
    }


CONFIRMED_CONFIDENCE = 0.9


def confirm_claim(
    claim_id: str,
    reason: str,
    *,
    created_by: str,
) -> dict:
    """A person vouches for a claim: raise its confidence to CONFIRMED_CONFIDENCE.

    Lifts an inferred claim out of the low-confidence review queue (#143). The
    claim's support_kind is untouched. A retracted or missing claim is refused
    (ReviewActionRefused); one already at the confirmed confidence raises a plain
    ValueError, which /review reads as already handled.
    """
    with transaction.atomic(), brain_cursor() as cursor:
        cursor.execute(
            "select id::text, polarity::text as polarity, confidence "
            "from brain.claims where id = %s::uuid for update",
            [claim_id],
        )
        rows = dictfetchall(cursor)
        if not rows:
            raise ReviewActionRefused("this claim no longer exists", code="claim_gone")
        c = rows[0]
        if c["polarity"] == "retracted":
            raise ReviewActionRefused(
                "this claim was retracted", code="claim_retracted"
            )
        before = float(c["confidence"])
        if before >= CONFIRMED_CONFIDENCE:
            raise ValueError(f"confirm_claim: claim {claim_id} is already confirmed")

        cursor.execute(
            "update brain.claims set confidence = %s where id = %s::uuid",
            [CONFIRMED_CONFIDENCE, c["id"]],
        )
        correction_id = record_correction(
            cursor,
            target_kind="claim",
            target_id=c["id"],
            before={"confidence": before},
            after={"confidence": CONFIRMED_CONFIDENCE},
            reason=reason,
            created_by=created_by,
        )

    return {
        "claim_id": c["id"],
        "prior_confidence": before,
        "confidence": CONFIRMED_CONFIDENCE,
        "correction_event_id": correction_id,
    }


def _repoint_entity_references(
    cursor,
    *,
    source_id: str,
    target_id: str,
    experience_ids: list[str],
    reason: str | None,
    created_by: str,
) -> dict:
    """HARD reference rewrite scoped to a set of experiences (caller's txn).

    Moves every binding of source_id onto target_id across mentions.entity_id,
    claims.subject_id, and claims.object_entity_id (claims in scope via any
    claim_sources row pointing at experience_ids). One correction_events row is
    written only when something actually moved, recording enough to reverse the
    repoint by running it back source<->target over the same experience set.
    """
    # Move mentions via insert-then-delete: the mentions PK is
    # (experience_id, entity_id, surface_form, field), so a bare `set entity_id`
    # collides when the target already carries the same surface form in the same
    # experience. `on conflict do nothing` keeps the existing target row; the
    # delete then clears the source binding either way.
    cursor.execute(
        """
        insert into brain.mentions (experience_id, entity_id, surface_form, field, created_at)
             select experience_id, %s::uuid, surface_form, field, created_at
               from brain.mentions
              where entity_id = %s::uuid
                and experience_id = any(%s::uuid[])
        on conflict do nothing
        """,
        [target_id, source_id, experience_ids],
    )
    cursor.execute(
        "delete from brain.mentions "
        "where entity_id = %s::uuid and experience_id = any(%s::uuid[])",
        [source_id, experience_ids],
    )
    mentions_repointed = cursor.rowcount or 0

    cursor.execute(
        """
        update brain.claims c
           set subject_id = %s::uuid
         where c.subject_id = %s::uuid
           and exists (
             select 1 from brain.claim_sources cs
              where cs.claim_id = c.id
                and cs.experience_id = any(%s::uuid[])
           )
        """,
        [target_id, source_id, experience_ids],
    )
    claims_subject_repointed = cursor.rowcount or 0

    cursor.execute(
        """
        update brain.claims c
           set object_entity_id = %s::uuid
         where c.object_entity_id = %s::uuid
           and exists (
             select 1 from brain.claim_sources cs
              where cs.claim_id = c.id
                and cs.experience_id = any(%s::uuid[])
           )
        """,
        [target_id, source_id, experience_ids],
    )
    claims_object_repointed = cursor.rowcount or 0

    correction_ids: list[str] = []
    total = mentions_repointed + claims_subject_repointed + claims_object_repointed
    if total > 0:
        correction_ids.append(
            record_correction(
                cursor,
                target_kind="entity",
                target_id=source_id,
                before={"entity_id": source_id, "experience_ids": experience_ids},
                after={
                    "entity_id": target_id,
                    "mentions_repointed": mentions_repointed,
                    "claims_subject_repointed": claims_subject_repointed,
                    "claims_object_repointed": claims_object_repointed,
                },
                reason=reason,
                created_by=created_by,
            )
        )

    return {
        "mentions_repointed": mentions_repointed,
        "claims_subject_repointed": claims_subject_repointed,
        "claims_object_repointed": claims_object_repointed,
        "correction_event_ids": correction_ids,
    }


def split_entity(
    source_entity_id: str,
    experience_ids: list[str],
    into: dict,
    *,
    reason: str | None = None,
    created_by: str = "mcp:split_entity",
) -> dict:
    """Split an over-collapsed entity by repointing a subset of its references."""
    if not isinstance(experience_ids, list) or len(experience_ids) == 0:
        raise ValueError("split_entity: experience_ids must be a non-empty array")

    with transaction.atomic(), brain_cursor() as cursor:
        cursor.execute(
            "select id::text, kind::text as kind, merged_into::text "
            "from brain.entities where id = %s::uuid for update",
            [source_entity_id],
        )
        src_rows = dictfetchall(cursor)
        if not src_rows:
            raise ValueError(
                f"split_entity: source_entity_id {source_entity_id} not found"
            )
        source = src_rows[0]
        if source["merged_into"]:
            # A merged-away entity has no live references — reads chase the
            # pointer to its winner — so splitting one would move rows the winner
            # is assumed to own. Unmerge it first, then split the winner.
            raise EntityMerged(
                f"split_entity: source_entity_id {source_entity_id} is merged into "
                f"{source['merged_into']}; unmerge it first",
                entity_id=source_entity_id,
                merged_into=source["merged_into"],
            )

        normalized = normalize_split_into(into, source["kind"])

        target_created = False
        if normalized["mode"] == "existing":
            cursor.execute(
                "select id::text, merged_into::text "
                "from brain.entities where id = %s::uuid for update",
                [normalized["entity_id"]],
            )
            tgt_rows = dictfetchall(cursor)
            if not tgt_rows:
                raise ValueError(
                    f"split_entity: into.entity_id {normalized['entity_id']} not found"
                )
            if tgt_rows[0]["merged_into"]:
                raise EntityMerged(
                    f"split_entity: into.entity_id {normalized['entity_id']} is itself "
                    f"merged into {tgt_rows[0]['merged_into']}",
                    entity_id=normalized["entity_id"],
                    merged_into=tgt_rows[0]["merged_into"],
                )
            target_id = normalized["entity_id"]
        else:
            cursor.execute(
                """
                insert into brain.entities (kind, canonical_name, aliases, metadata)
                     values (%s::brain.entity_kind, %s, %s::text[], %s::jsonb)
                  returning id::text
                """,
                [
                    normalized["kind"],
                    normalized["canonical_name"],
                    normalized["aliases"],
                    json.dumps(normalized["metadata"]),
                ],
            )
            target_id = dictfetchall(cursor)[0]["id"]
            target_created = True

        if target_id == source_entity_id:
            raise ValueError("split_entity: target and source must differ")

        repoint = _repoint_entity_references(
            cursor,
            source_id=source_entity_id,
            target_id=target_id,
            experience_ids=experience_ids,
            reason=reason,
            created_by=created_by,
        )

    return {
        "source_entity_id": source_entity_id,
        "target_entity_id": target_id,
        "target_created": target_created,
        "mentions_repointed": repoint["mentions_repointed"],
        "claims_repointed": (
            repoint["claims_subject_repointed"] + repoint["claims_object_repointed"]
        ),
        "correction_event_ids": repoint["correction_event_ids"],
    }


def _repoint_single_mention(
    cursor,
    *,
    source_id: str,
    target_id: str,
    experience_id: str,
    surface_form: str,
    field: str,
    reason: str | None,
    created_by: str,
) -> dict:
    """HARD move of ONE mention onto target_id (caller's txn).

    Where _repoint_entity_references sweeps every mention of the source in an
    experience, this filters on surface_form + field too, so exactly the one
    (experience_id, surface_form, field) binding moves and a co-mentioned sibling
    surface bound to the same source stays put. Insert-then-delete keeps the
    mentions PK safe when the target already carries the same surface form in the
    same experience. Claims are deliberately untouched — a mention-scoped unbind
    (a rejected provisional participant, #8) is about the surface link, not the
    entity's claims. One correction_events row only when the mention moved.
    """
    cursor.execute(
        """
        insert into brain.mentions (experience_id, entity_id, surface_form, field, created_at)
             select experience_id, %s::uuid, surface_form, field, created_at
               from brain.mentions
              where entity_id = %s::uuid
                and experience_id = %s::uuid
                and surface_form = %s
                and field = %s
        on conflict do nothing
        """,
        [target_id, source_id, experience_id, surface_form, field],
    )
    cursor.execute(
        """
        delete from brain.mentions
         where entity_id = %s::uuid
           and experience_id = %s::uuid
           and surface_form = %s
           and field = %s
        """,
        [source_id, experience_id, surface_form, field],
    )
    mentions_repointed = cursor.rowcount or 0

    correction_ids: list[str] = []
    if mentions_repointed > 0:
        correction_ids.append(
            record_correction(
                cursor,
                target_kind="entity",
                target_id=source_id,
                before={
                    "entity_id": source_id,
                    "experience_id": experience_id,
                    "surface_form": surface_form,
                    "field": field,
                },
                after={
                    "entity_id": target_id,
                    "mentions_repointed": mentions_repointed,
                },
                reason=reason,
                created_by=created_by,
            )
        )

    return {
        "mentions_repointed": mentions_repointed,
        "correction_event_ids": correction_ids,
    }


def split_mention(
    source_entity_id: str,
    experience_id: str,
    surface_form: str,
    field: str,
    into: dict,
    *,
    reason: str | None = None,
    created_by: str = "mcp:split_mention",
    allow_merged_source: bool = False,
) -> dict:
    """Split one over-collapsed mention off an entity by repointing a single binding.

    Mention-scoped sibling of split_entity: split_entity moves EVERY reference of
    the source in an experience, while this moves exactly the one (experience_id,
    surface_form, field) mention onto a fresh or existing target and leaves every
    co-mention of the same source in that experience untouched. That granularity is
    what a rejected provisional participant bind (#8) needs — the reviewer unbinds
    one guess, not the whole entity in that capture.

    allow_merged_source lets a rejected guess move its mention off a merged-away
    entity (#143): a soft merge leaves mentions on the loser, so that is where
    the guessed mention still lives. Moving it off creates no reference to the
    tombstone, and a later unmerge simply no longer carries it. Default False
    keeps the "unmerge it first" refusal for every other caller.
    """
    with transaction.atomic(), brain_cursor() as cursor:
        cursor.execute(
            "select id::text, kind::text as kind, merged_into::text "
            "from brain.entities where id = %s::uuid for update",
            [source_entity_id],
        )
        src_rows = dictfetchall(cursor)
        if not src_rows:
            raise ValueError(
                f"split_mention: source_entity_id {source_entity_id} not found"
            )
        source = src_rows[0]
        if source["merged_into"] and not allow_merged_source:
            raise EntityMerged(
                f"split_mention: source_entity_id {source_entity_id} is merged into "
                f"{source['merged_into']}; unmerge it first",
                entity_id=source_entity_id,
                merged_into=source["merged_into"],
            )

        normalized = normalize_split_into(into, source["kind"])

        target_created = False
        if normalized["mode"] == "existing":
            cursor.execute(
                "select id::text, merged_into::text "
                "from brain.entities where id = %s::uuid for update",
                [normalized["entity_id"]],
            )
            tgt_rows = dictfetchall(cursor)
            if not tgt_rows:
                raise ValueError(
                    f"split_mention: into.entity_id {normalized['entity_id']} not found"
                )
            if tgt_rows[0]["merged_into"]:
                raise EntityMerged(
                    f"split_mention: into.entity_id {normalized['entity_id']} is itself "
                    f"merged into {tgt_rows[0]['merged_into']}",
                    entity_id=normalized["entity_id"],
                    merged_into=tgt_rows[0]["merged_into"],
                )
            target_id = normalized["entity_id"]
        else:
            cursor.execute(
                """
                insert into brain.entities (kind, canonical_name, aliases, metadata)
                     values (%s::brain.entity_kind, %s, %s::text[], %s::jsonb)
                  returning id::text
                """,
                [
                    normalized["kind"],
                    normalized["canonical_name"],
                    normalized["aliases"],
                    json.dumps(normalized["metadata"]),
                ],
            )
            target_id = dictfetchall(cursor)[0]["id"]
            target_created = True

        if target_id == source_entity_id:
            raise ValueError("split_mention: target and source must differ")

        repoint = _repoint_single_mention(
            cursor,
            source_id=source_entity_id,
            target_id=target_id,
            experience_id=experience_id,
            surface_form=surface_form,
            field=field,
            reason=reason,
            created_by=created_by,
        )

    return {
        "source_entity_id": source_entity_id,
        "target_entity_id": target_id,
        "target_created": target_created,
        "mentions_repointed": repoint["mentions_repointed"],
        "correction_event_ids": repoint["correction_event_ids"],
    }


def _repoint_claims_in_experience(
    cursor,
    *,
    source_id: str,
    target_id: str,
    experience_id: str,
    reason: str | None,
    created_by: str,
) -> dict:
    """HARD move of ONE experience's claim bindings onto target_id (caller's txn).

    Claim-path sibling of _repoint_single_mention (#73): a bind the consolidation
    pass guessed produced claims, not a mention, so rejecting that guess moves the
    claims that guess produced — subject and object side — and leaves every other
    reference to the source alone. Mentions are deliberately untouched here, the
    mirror image of _repoint_single_mention leaving claims alone. One
    correction_events row only when something actually moved.
    """
    cursor.execute(
        """
        update brain.claims c
           set subject_id = %s::uuid
         where c.subject_id = %s::uuid
           and exists (
             select 1 from brain.claim_sources cs
              where cs.claim_id = c.id
                and cs.experience_id = %s::uuid
           )
        """,
        [target_id, source_id, experience_id],
    )
    subjects_repointed = cursor.rowcount or 0

    cursor.execute(
        """
        update brain.claims c
           set object_entity_id = %s::uuid
         where c.object_entity_id = %s::uuid
           and exists (
             select 1 from brain.claim_sources cs
              where cs.claim_id = c.id
                and cs.experience_id = %s::uuid
           )
        """,
        [target_id, source_id, experience_id],
    )
    objects_repointed = cursor.rowcount or 0

    claims_repointed = subjects_repointed + objects_repointed
    correction_ids: list[str] = []
    if claims_repointed > 0:
        correction_ids.append(
            record_correction(
                cursor,
                target_kind="entity",
                target_id=source_id,
                before={"entity_id": source_id, "experience_id": experience_id},
                after={"entity_id": target_id, "experience_id": experience_id},
                reason=reason,
                created_by=created_by,
            )
        )
    return {
        "claims_repointed": claims_repointed,
        "claims_subject_repointed": subjects_repointed,
        "claims_object_repointed": objects_repointed,
        "correction_event_ids": correction_ids,
    }


def split_claims(
    source_entity_id: str,
    experience_id: str,
    into: dict,
    *,
    reason: str | None = None,
    created_by: str = "mcp:split_claims",
    allow_merged_source: bool = False,
) -> dict:
    """Split one experience's claims off an entity the claim pass guessed wrong.

    Claim-scoped sibling of split_mention: where that one unbinds a rejected
    provisional PARTICIPANT (which owns a mention), this unbinds a rejected
    provisional CLAIM bind (which owns claims and no mention, #73). The claims
    written from ``experience_id`` move onto a fresh or existing target; claims
    from every other experience stay with the source. allow_merged_source works
    as in split_mention: the claims of a merged-away guess still sit on it.
    """
    with transaction.atomic(), brain_cursor() as cursor:
        cursor.execute(
            "select id::text, kind::text as kind, merged_into::text "
            "from brain.entities where id = %s::uuid for update",
            [source_entity_id],
        )
        src_rows = dictfetchall(cursor)
        if not src_rows:
            raise ValueError(
                f"split_claims: source_entity_id {source_entity_id} not found"
            )
        source = src_rows[0]
        if source["merged_into"] and not allow_merged_source:
            raise EntityMerged(
                f"split_claims: source_entity_id {source_entity_id} is merged into "
                f"{source['merged_into']}; unmerge it first",
                entity_id=source_entity_id,
                merged_into=source["merged_into"],
            )

        normalized = normalize_split_into(into, source["kind"])

        target_created = False
        if normalized["mode"] == "existing":
            cursor.execute(
                "select id::text, merged_into::text "
                "from brain.entities where id = %s::uuid for update",
                [normalized["entity_id"]],
            )
            tgt_rows = dictfetchall(cursor)
            if not tgt_rows:
                raise ValueError(
                    f"split_claims: into.entity_id {normalized['entity_id']} not found"
                )
            if tgt_rows[0]["merged_into"]:
                raise EntityMerged(
                    f"split_claims: into.entity_id {normalized['entity_id']} is itself "
                    f"merged into {tgt_rows[0]['merged_into']}",
                    entity_id=normalized["entity_id"],
                    merged_into=tgt_rows[0]["merged_into"],
                )
            target_id = normalized["entity_id"]
        else:
            cursor.execute(
                """
                insert into brain.entities (kind, canonical_name, aliases, metadata)
                     values (%s::brain.entity_kind, %s, %s::text[], %s::jsonb)
                  returning id::text
                """,
                [
                    normalized["kind"],
                    normalized["canonical_name"],
                    normalized["aliases"],
                    json.dumps(normalized["metadata"]),
                ],
            )
            target_id = dictfetchall(cursor)[0]["id"]
            target_created = True

        if target_id == source_entity_id:
            raise ValueError("split_claims: target and source must differ")

        repoint = _repoint_claims_in_experience(
            cursor,
            source_id=source_entity_id,
            target_id=target_id,
            experience_id=experience_id,
            reason=reason,
            created_by=created_by,
        )

    return {
        "source_entity_id": source_entity_id,
        "target_entity_id": target_id,
        "target_created": target_created,
        "claims_repointed": repoint["claims_repointed"],
        "correction_event_ids": repoint["correction_event_ids"],
    }


def unmerge_entity(
    entity_id: str,
    *,
    reason: str | None = None,
    created_by: str = "mcp:unmerge_entity",
) -> dict:
    """Undo a soft merge: clear merged_into so the entity stands on its own again.

    Aliases that merge appended to the winner are intentionally left in place —
    they are indistinguishable from independently-added aliases, and dropping
    them risks clobbering legitimate search surface.
    """
    with transaction.atomic(), brain_cursor() as cursor:
        cursor.execute(
            "select id::text, merged_into::text "
            "from brain.entities where id = %s::uuid for update",
            [entity_id],
        )
        rows = dictfetchall(cursor)
        if not rows:
            raise ValueError(f"unmerge_entity: entity {entity_id} not found")
        e = rows[0]
        if not e["merged_into"]:
            raise ValueError(f"unmerge_entity: entity {entity_id} is not merged")

        cursor.execute(
            "update brain.entities set merged_into = null where id = %s::uuid",
            [e["id"]],
        )

        # Undo the path compression this merge performed: anything merge_entities
        # repointed past e now points back at e. Scoped by compressed_via so a
        # loser that pointed at the winner on its own is left alone, and guarded on
        # the current pointer so a later merge that moved it again wins.
        cursor.execute(
            """
            update brain.entities t
               set merged_into = %s::uuid
              from brain.correction_events ce
             where ce.target_kind = 'entity'
               and ce.target_id = t.id
               and ce.after ->> 'compressed_via' = %s
               and t.merged_into = (ce.after ->> 'merged_into')::uuid
            returning t.id::text as id
            """,
            [e["id"], e["id"]],
        )
        restored = [row["id"] for row in dictfetchall(cursor)]
        for target_id in restored:
            record_correction(
                cursor,
                target_kind="entity",
                target_id=target_id,
                before={"merged_into": e["merged_into"]},
                after={"merged_into": e["id"]},
                reason=f"path compression undone: {e['id']} unmerged",
                created_by=created_by,
            )

        # The pair to reopen is the one that was actually judged, which is not
        # always the current pointer. Path compression repoints A past B onto B's
        # winner, so A ends up naming an entity nobody ever weighed it against and
        # for which no candidate row exists — keying the reopen on merged_into
        # would match nothing and strand the real (A, B) row on 'merged' forever
        # (#81). Walk the compression events on this entity backwards instead:
        # each names the pointer it wrote and the tombstone it moved past, so
        # following merged_into -> compressed_via lands on the decided partner.
        # depth caps a lineage made cyclic by repeated merge/unmerge; an entity
        # that was never compressed has no rows here and stays at depth 0, which
        # is the current pointer.
        cursor.execute(
            """
            with recursive lineage(partner, depth) as (
                select %s::text, 0
              union all
                select ce.after ->> 'compressed_via', l.depth + 1
                  from lineage l
                  join brain.correction_events ce
                    on ce.target_kind = 'entity'
                   and ce.target_id = %s::uuid
                   and ce.after ->> 'compressed_via' is not null
                   and ce.after ->> 'merged_into' = l.partner
                 where l.depth < 32
            )
            select partner from lineage order by depth desc limit 1
            """,
            [e["merged_into"], e["id"]],
        )
        decided_with = dictfetchall(cursor)[0]["partner"]

        # Reopen the merge_candidates row merge_entities resolved so the pair
        # resurfaces in review_queue rather than carrying a stale 'merged' verdict.
        cursor.execute(
            """
            update brain.merge_candidates
               set status = 'pending', resolved_at = null
             where status = 'merged'
               and entity_a = least(%s::uuid, %s::uuid)
               and entity_b = greatest(%s::uuid, %s::uuid)
            """,
            [e["id"], decided_with, e["id"], decided_with],
        )
        correction_id = record_correction(
            cursor,
            target_kind="entity",
            target_id=e["id"],
            before={"merged_into": e["merged_into"]},
            after={"merged_into": None},
            reason=reason,
            created_by=created_by,
        )

    return {
        "entity_id": e["id"],
        "prior_merged_into": e["merged_into"],
        "correction_event_id": correction_id,
    }


_APPEND_ALIAS_ON_CURSOR_SQL = f"""
    update brain.entities e
       set aliases = case
         when %s = any(aliases) then aliases
         else array_append(aliases, %s)
       end
     where e.id = %s::uuid and {LIVE_ENTITY_SQL.format(alias="e")}
    returning id::text
"""


def append_alias(entity_id: str, alias: str) -> bool:
    """Idempotently append a surface form to a live entity's aliases.

    Mirrors entity_resolver's strong-match alias append: additive search surface,
    not an audited state transition, so it writes no correction_event. A merged-
    away entity is skipped (its winner owns the surface). Returns True when a live
    row was targeted, whether or not the alias was already present.
    """
    alias = (alias or "").strip()
    if not alias:
        return False
    with transaction.atomic(), brain_cursor() as cursor:
        cursor.execute(_APPEND_ALIAS_ON_CURSOR_SQL, [alias, alias, entity_id])
        return bool(dictfetchall(cursor))


def resolve_entity(
    name: str,
    *,
    context_text: str | None = None,
    kind: str = "person",
    top_k: int = 5,
) -> dict:
    """Fuzzy + phonetic + semantic candidate lookup for a name.

    Embeds context_text (or the name itself) and ranks candidates via the
    brain.resolve_entity SQL function. Read-only.

    Ranking is the function's, not ours (#80). This wrapper used to re-sort by
    fused_score, which undid init/21's promotion of a perfect trgm match and put
    the dual-channel competitor back on top — while recommendation, banded off
    max(trgm) below, still said 'reuse'. candidates[0] and recommendation
    disagreed, and the tool description tells callers to take candidates[0].
    """
    text = (context_text or "").strip() or name
    vec = to_vector_literal(embed_query(text))

    with brain_cursor() as cursor:
        cursor.execute(
            """
            select r.entity_id::text   as entity_id,
                   e.canonical_name    as canonical_name,
                   e.kind::text        as kind,
                   r.trgm_score        as trgm_score,
                   r.phon_match        as phon_match,
                   r.vec_score         as vec_score,
                   r.fused_score       as fused_score
              from brain.resolve_entity(%s, %s::vector, %s::brain.entity_kind, %s)
                   with ordinality
                   as r(entity_id, trgm_score, phon_match, vec_score, fused_score, ord)
              join brain.entities e on e.id = r.entity_id
             order by r.ord
            """,
            [name, vec, kind, top_k],
        )
        candidates = dictfetchall(cursor)

    for row in candidates:
        row["trgm_score"] = float(row["trgm_score"])
        row["phon_match"] = bool(row["phon_match"])
        row["vec_score"] = float(row["vec_score"])
        row["fused_score"] = float(row["fused_score"])

    # Band the best name-similarity in the result server-side so the 0.85/0.55
    # cut-points live in one place (#8), not replicated across client prompts.
    # Best-of, not candidates[0]: fusion can seat a dual-channel competitor above
    # an exact match (#73), and banding off the head then recommends 'create'
    # while a trgm 1.0 row sits further down the same response.
    top_trgm = max((c["trgm_score"] for c in candidates), default=0.0)
    return {
        "query_name": name,
        "query_kind": kind,
        "candidates": candidates,
        "recommendation": recommend_action(top_trgm),
    }
