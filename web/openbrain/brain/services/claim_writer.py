# ABOUTME: Per-experience claim writer for the consolidation pipeline.
# ABOUTME: resolve-or-create subject/object entities, then insert claims + claim_sources.

import logging
from collections.abc import Callable

from openbrain.brain.db import dictfetchall
from openbrain.brain.nlp.surfaces import Verdict
from openbrain.brain.services.code_names import (
    is_code_entity,
    looks_like_source_code,
)
from openbrain.brain.services.entity_resolver import resolve_or_create_entity
from openbrain.brain.services.name_matching import (
    REUSE_THRESHOLD,
    _is_abbreviation,
    _normalize,
)
from openbrain.brain.services.reviews import (
    SOURCE_CLAIM,
    open_provisional_binding_on_cursor,
)

_logger = logging.getLogger(__name__)

# brain.mentions.field is ('people','topics') and this path writes no mention, so
# the value is free — it rides in the disambiguation context to say which surface
# the guess was about.
_CLAIM_FIELD = "claims"

# trgm_score (0..1) is the channel for entity binding, at the same cut-point the
# capture path uses — retuning happens once, in name_matching. This path used to
# carry its own copy of the constant to mirror the historical claims backfill;
# #73 ended that mirror, since the backfill's policy was the thing minting forks.
MATCH_THRESHOLD = REUSE_THRESHOLD

_RESOLVE_ENTITY_SQL = """
    select entity_id::text, trgm_score, phon_match, vec_score, fused_score
      from brain.resolve_entity(%s, %s::vector, %s::brain.entity_kind, 1)
"""

# The entities this experience's capture already resolved and wrote mentions for.
# merged_into is followed one level (as init/06-tools.sql does) so a mention whose
# entity was merged after capture binds to the survivor, not the tombstone.
_EXPERIENCE_BINDINGS_SQL = """
    select m.surface_form,
           coalesce(t.id, e.id)::text                    as entity_id,
           coalesce(t.kind, e.kind)::text                as kind,
           coalesce(t.canonical_name, e.canonical_name)  as canonical_name,
           coalesce(t.aliases, e.aliases)                as aliases
      from brain.mentions m
      join brain.entities e on e.id = m.entity_id
      left join brain.entities t on t.id = e.merged_into
     where m.experience_id = %s::uuid
"""

_INSERT_CLAIM_SQL = """
    insert into brain.claims (
        subject_id, predicate, predicate_detail,
        object_entity_id, object_literal, confidence
    ) values (
        %s::uuid, %s, %s,
        %s::uuid, %s, %s
    ) returning id::text as id
"""

_INSERT_CLAIM_SOURCE_SQL = """
    insert into brain.claim_sources (
        claim_id, experience_id, support_kind, source_confidence, extracted_by
    ) values (
        %s::uuid, %s::uuid, %s::brain.support_kind, %s, %s
    )
"""


# First-person surface forms that must never become an entity. A note is written
# in the owner's voice, so "I"/"me"/"my" resolve to the owner — but there is no
# owner self-entity yet (that binding is entangled with multi-user tenancy, #48),
# so the safe stopgap is to DROP the claim rather than mint a junk `person` entity
# literally named "I". Whole-string match only: "my team" / "my dog Roger" are real
# things to remember and must not be caught. See #56.
_OWNER_SELF_FORMS = frozenset(
    {
        "i",
        "me",
        "my",
        "mine",
        "myself",
        "the user",
        # Plural: "we decided", "our" — bare pronouns mint the same junk entity.
        # Multi-word ("our team") survives, since this is a whole-string match.
        "we",
        "us",
        "our",
        "ours",
        "ourselves",
    }
)


def is_owner_self_reference(name: str) -> bool:
    """True when ``name`` is a bare first-person reference to the capturing owner."""
    normalized = name.strip().strip(".,!?;:\"'").strip().lower()
    return normalized in _OWNER_SELF_FORMS


def build_binding_index(rows: list[dict]) -> dict:
    """Index capture-time bindings as (kind, normalized name) -> entity_id (#73).

    Every name the capture already tied to an entity is a key: the mention's own
    surface form plus that entity's canonical name and aliases. A key two DIFFERENT
    entities both claim is dropped rather than guessed — the capture bound both, so
    a coin-flip here is the failure this exists to prevent.
    """
    index: dict[tuple[str, str], str | None] = {}
    for row in rows:
        names = [row["surface_form"], row["canonical_name"], *(row["aliases"] or [])]
        for name in names:
            normalized = _normalize(name)
            if not normalized:
                continue
            key = (row["kind"], normalized)
            if key in index and index[key] != row["entity_id"]:
                index[key] = None
            else:
                index.setdefault(key, row["entity_id"])
    return {key: value for key, value in index.items() if value is not None}


def load_experience_bindings(cursor, experience_id: str) -> dict:
    """Load and index what the capture bound for ``experience_id``."""
    cursor.execute(_EXPERIENCE_BINDINGS_SQL, [experience_id])
    return build_binding_index(dictfetchall(cursor))


def lookup_binding(index: dict, name: str, kind: str) -> str | None:
    """The entity this capture already bound for ``name``, or None to resolve it.

    Exact normalized match first. Failing that, a bare given name the extractor
    shortened ("Bonnie" for the bound "Bonnie Ravina") binds when exactly one bound
    entity of that kind expands it. Two bound Bonnies is ambiguous, so it falls
    through to resolution rather than picking one — the namesake caution in
    name_matching applies here too, just narrowed to one experience's participants.
    """
    normalized = _normalize(name)
    if not normalized:
        return None

    exact = index.get((kind, normalized))
    if exact is not None:
        return exact

    tokens = normalized.split()
    if len(tokens) != 1:
        return None
    expansions = {
        entity_id
        for (indexed_kind, indexed_name), entity_id in index.items()
        if indexed_kind == kind and _is_abbreviation(tokens, indexed_name.split())
    }
    return expansions.pop() if len(expansions) == 1 else None


def new_accumulator() -> dict:
    """Per-batch write counters, returned to the worker for its log line."""
    return {
        "claims_inserted": 0,
        "claim_sources_inserted": 0,
        "entities_created_for_objects": 0,
        "literal_objects_fell_back": 0,
        "claims_skipped_self": 0,
        "claims_skipped_code": 0,
        "provisional_binds_queued": 0,
        "surfaces_repaired": 0,
        "surfaces_dropped": 0,
        "surfaces_flagged": 0,
        "claims_skipped_surface": 0,
        "open_loops_detected": 0,
        "spacy_ms": 0,
        "claims_suppressed": 0,
        "entities_created": [],
        "disambiguation_tokens": [],
    }


def _review_surface(
    review_surface: Callable[[str, str], Verdict],
    experience_id: str,
    name: str,
    kind: str,
    acc: dict,
) -> Verdict | None:
    """Run the injected reviewer for one surface; None when it raises (treated as keep).

    Logs the reason, never the surface text: production surfaces are personal data.
    """
    try:
        verdict = review_surface(name, kind)
    except Exception as err:  # noqa: BLE001 — one bad surface must not fail the experience.
        _logger.warning(
            "surface review failed for %s kind=%s (%s)",
            experience_id,
            kind,
            type(err).__name__,
        )
        return None
    if verdict.reason == "open_loop_shape":
        acc["open_loops_detected"] += 1
    if verdict.flagged:
        acc["surfaces_flagged"] += 1
        _logger.info(
            "surface flagged for %s kind=%s reason=%s",
            experience_id,
            kind,
            verdict.reason,
        )
    if verdict.action == "repair":
        acc["surfaces_repaired"] += 1
        _logger.info(
            "surface repaired for %s kind=%s reason=%s",
            experience_id,
            kind,
            verdict.reason,
        )
    elif verdict.action == "drop":
        acc["surfaces_dropped"] += 1
        _logger.info(
            "surface dropped for %s kind=%s reason=%s",
            experience_id,
            kind,
            verdict.reason,
        )
    return verdict


def _object_should_be_literal(claim: dict, top: dict | None) -> bool:
    """'concept'-typed objects are usually free-form quotes/rationales — wrong to
    spawn an entity for. Try resolution first; fall back to a literal when there's
    no strong name match. Non-concept objects always bind to an entity.
    """
    if claim["object_kind"] != "concept":
        return False
    if not top or top["entity_id"] is None:
        return True
    return top["trgm_score"] < MATCH_THRESHOLD


def _resolve_top(cursor, name: str, kind: str, embedding: str | None) -> dict | None:
    cursor.execute(_RESOLVE_ENTITY_SQL, [name, embedding, kind])
    rows = dictfetchall(cursor)
    return rows[0] if rows else None


def _bind_entity(
    cursor,
    experience_id: str,
    name: str,
    kind: str,
    embedding: str | None,
    acc: dict,
    bindings: dict | None,
    repoints: dict[str, str] | None = None,
) -> str:
    """Bind ``name`` to an entity: the capture's binding, else shared resolution.

    Unbound surfaces go through the SAME resolver the capture path uses (#73) —
    previously this path ran its own private match-or-create, which meant a
    borderline guess minted a duplicate with no merge candidate and no queue entry
    to catch it. A borderline guess now binds to the best candidate and opens a
    disambiguation marked claim-sourced, so rejecting it repoints the claims this
    pass wrote rather than a mention that does not exist.
    """
    bound = lookup_binding(bindings, name, kind) if bindings else None
    if bound is not None:
        return bound

    outcome = resolve_or_create_entity(
        cursor, experience_id, embedding, surface=name, field=_CLAIM_FIELD, kind=kind
    )
    if outcome["action"] == "created":
        acc["entities_created_for_objects"] += 1
        acc["entities_created"].append(outcome["entity_id"])
    elif outcome["action"] == "auto_merged":
        acc["entities_created"].append(outcome["merged_from_entity_id"])
    if outcome.get("provisional") and not (
        repoints and outcome["candidate_entity_id"] in repoints
    ):
        opened = open_provisional_binding_on_cursor(
            cursor,
            experience_id=experience_id,
            surface=name,
            field=_CLAIM_FIELD,
            entity_kind=outcome["kind"],
            candidate_entity_id=outcome["candidate_entity_id"],
            candidate_name=outcome["candidate_name"],
            trgm_score=outcome["trgm_score"],
            verification_score=outcome["verification_score"],
            source=SOURCE_CLAIM,
        )
        acc["disambiguation_tokens"].append(opened["token"])
        acc["provisional_binds_queued"] += 1
    return outcome["entity_id"]


def _review_claim_surfaces(
    review_surface: Callable[[str, str], Verdict] | None,
    experience_id: str,
    claim: dict,
    bindings: dict | None,
    acc: dict,
) -> tuple[str, str] | None:
    """The (subject, object) names to bind after review, or None to skip the claim.

    Both entity surfaces are reviewed before either is bound, so a dropped object
    cannot leave a freshly minted subject behind. Concept and literal objects are
    not reviewed, and a subject or object the capture already bound is trusted
    as-is. A repaired surface is then looked up in the bindings under its new name.
    """
    subject_name, object_name = claim["subject"], claim["object"]
    if review_surface is None:
        return subject_name, object_name
    skip = False
    if not (bindings and lookup_binding(bindings, subject_name, claim["subject_kind"])):
        verdict = _review_surface(
            review_surface, experience_id, subject_name, claim["subject_kind"], acc
        )
        if verdict is not None:
            skip = verdict.action == "drop"
            if verdict.action == "repair":
                subject_name = verdict.surface
    if claim["object_kind"] != "concept" and not (
        bindings and lookup_binding(bindings, object_name, claim["object_kind"])
    ):
        verdict = _review_surface(
            review_surface, experience_id, object_name, claim["object_kind"], acc
        )
        if verdict is not None:
            skip = skip or verdict.action == "drop"
            if verdict.action == "repair":
                object_name = verdict.surface
    if skip:
        acc["claims_skipped_surface"] += 1
        return None
    return subject_name, object_name


def write_claim_for_experience(
    cursor,
    experience_id: str,
    embedding: str | None,
    claim: dict,
    extracted_by: str,
    acc: dict,
    bindings: dict | None = None,
    review_surface: Callable[[str, str], Verdict] | None = None,
    *,
    repoints: dict[str, str] | None = None,
    skip_claim: Callable[[dict], bool] | None = None,
) -> str | None:
    """Resolve subject/object entities and insert one claim + its claim_source.

    ``claim`` is the snake_case dict that extraction/claims.py:parse_claims emits.
    ``embedding`` is the experience embedding as a pgvector text literal (used as
    resolver context). ``bindings`` is the capture-time binding index from
    load_experience_bindings: a surface the capture already tied to an entity binds
    to it directly, since re-resolving it is what forked entities in #73. The caller
    owns the surrounding transaction.

    A claim whose subject OR object is a bare first-person reference to the owner
    ("I met Jim", "Jim knows me") is DROPPED rather than written: there is no owner
    self-entity to bind it to yet (#48), and the alternative — a `person` entity
    named "I" — is silent data corruption on the most common capture shape (#56).
    A claim whose subject, or entity object, is a source-code identifier
    (``is_code_entity``) is dropped too: the owner chose not to remember code
    (#146). A concept object that mentions code is kept as literal text.

    ``repoints`` maps entity ids to the ids a human already chose; it is applied once
    to the final subject and object ids. ``skip_claim`` receives the resulting claim
    key and suppresses the insert when it returns true. Returns the inserted claim
    id, or None when the claim was skipped for any reason.
    """
    if is_owner_self_reference(claim["subject"]) or is_owner_self_reference(
        claim["object"]
    ):
        acc["claims_skipped_self"] += 1
        return None
    if is_code_entity(claim["subject"], claim["subject_kind"]) or (
        claim["object_kind"] != "concept"
        and is_code_entity(claim["object"], claim["object_kind"])
    ):
        # #146: the owner chose not to remember source-code identifiers.
        acc["claims_skipped_code"] += 1
        return None

    names = _review_claim_surfaces(review_surface, experience_id, claim, bindings, acc)
    if names is None:
        return None
    subject_name, object_name = names

    subject_id = _bind_entity(
        cursor,
        experience_id,
        subject_name,
        claim["subject_kind"],
        embedding,
        acc,
        bindings,
        repoints,
    )

    object_entity_id: str | None = None
    object_literal: str | None = None
    bound_object = (
        lookup_binding(bindings, object_name, claim["object_kind"])
        if bindings
        else None
    )
    if bound_object is not None:
        # A bound object never degrades to a literal: the capture already decided
        # this surface names an entity.
        object_entity_id = bound_object
    elif claim["object_kind"] == "concept":
        # Concept objects stay resolve-or-literal: routing them through the shared
        # resolver would mint an entity for every free-form quote it can't match.
        # A concept object naming code stays text: the decision or quote keeps its
        # words, but never binds to a code entity (#146).
        top = (
            None
            if looks_like_source_code(object_name)
            else _resolve_top(cursor, object_name, claim["object_kind"], embedding)
        )
        if _object_should_be_literal(claim, top):
            object_literal = object_name
            acc["literal_objects_fell_back"] += 1
        else:
            object_entity_id = top["entity_id"]
    else:
        object_entity_id = _bind_entity(
            cursor,
            experience_id,
            object_name,
            claim["object_kind"],
            embedding,
            acc,
            bindings,
            repoints,
        )

    if repoints:
        subject_id = repoints.get(subject_id, subject_id)
        if object_entity_id is not None:
            object_entity_id = repoints.get(object_entity_id, object_entity_id)

    if skip_claim is not None and skip_claim(
        {
            "subject_id": subject_id,
            "predicate": claim["predicate"],
            "predicate_detail": claim["predicate_detail"],
            "object_entity_id": object_entity_id,
            "object_literal": object_literal,
        }
    ):
        acc["claims_suppressed"] += 1
        return None

    cursor.execute(
        _INSERT_CLAIM_SQL,
        [
            subject_id,
            claim["predicate"],
            claim["predicate_detail"],
            object_entity_id,
            object_literal,
            claim["confidence"],
        ],
    )
    claim_id = dictfetchall(cursor)[0]["id"]
    acc["claims_inserted"] += 1

    cursor.execute(
        _INSERT_CLAIM_SOURCE_SQL,
        [
            claim_id,
            experience_id,
            claim["support_kind"],
            claim["confidence"],
            extracted_by,
        ],
    )
    acc["claim_sources_inserted"] += 1
    return claim_id


def write_claims_for_experience(
    cursor,
    experience_id: str,
    embedding: str | None,
    claims: list[dict],
    extracted_by: str,
    acc: dict | None = None,
    bindings: dict | None = None,
    review_surface: Callable[[str, str], Verdict] | None = None,
    *,
    repoints: dict[str, str] | None = None,
    skip_claim: Callable[[dict], bool] | None = None,
) -> dict:
    """Write every claim for one experience; return the accumulator."""
    a = acc if acc is not None else new_accumulator()
    for claim in claims:
        write_claim_for_experience(
            cursor,
            experience_id,
            embedding,
            claim,
            extracted_by,
            a,
            bindings,
            review_surface,
            repoints=repoints,
            skip_claim=skip_claim,
        )
    return a
