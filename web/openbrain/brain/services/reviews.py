# ABOUTME: Review-queue, correction, and disambiguation write services —
# ABOUTME: the resolution/review block of the MCP tools (issue #120).
"""Review / correction / disambiguation services for the MCP server (Slice C).

review_queue surfaces five queues; propose_correction queues a non-destructive
fix; resolve_correction drains one by dispatching to the matching repair tool
(split/rename/retract claim/soft-delete experience) under an atomic conditional
UPDATE; request/resolve disambiguation move a token-keyed user choice through
its lifecycle.
"""

import json
import logging

from django.db import transaction

from openbrain.brain.auth import can_viewer_read
from openbrain.brain.db import brain_cursor, dictfetchall, parse_json
from openbrain.brain.exceptions import (
    EntityMerged,
    EntityRetired,
    ExperienceNotFound,
    NotOwner,
    ReviewActionRefused,
    Superseded,
)
from openbrain.brain.liveness import LIVE_ROOT_SQL, VISIBLE_CLAIM_SQL
from openbrain.brain.services import deletes, entities, guess_checks, review_guidance
from openbrain.brain.services.claim_validity import (
    lock_claim_validity,
    reconcile_claim_validity,
)

logger = logging.getLogger(__name__)

# Special status string surfaced verbatim to the consuming LLM so callers know to
# surface the options to the user instead of guessing.
DISAMBIGUATION_STATUS = "awaiting_user_disambiguation"

# Context marker distinguishing a provisional-binding disambiguation — opened at
# capture time by the capture-then-reconcile path (#8) — from a plain caller-driven
# request_disambiguation. resolve_disambiguation keys its reconciliation on it.
PROVISIONAL_BINDING_KIND = "provisional_binding"

# Which path made the provisional guess. A capture-time guess owns a brain.mentions
# row, so a reject repoints that mention; a claim-pass guess (#73) owns only the
# claims it wrote, so a reject repoints those. Absent on rows written before #73,
# hence the capture default — every one of them came from the capture path.
SOURCE_CAPTURE = "capture"
SOURCE_CLAIM = "claim"

_INSERT_DISAMBIGUATION_ON_CURSOR_SQL = """
    insert into brain.disambiguations (question, options, context)
         values (%s, %s::jsonb, %s::jsonb)
      returning token::text as token
"""


def open_provisional_binding_on_cursor(
    cursor,
    *,
    experience_id: str,
    surface: str,
    field: str,
    entity_kind: str,
    candidate_entity_id: str,
    candidate_name: str,
    trgm_score: float,
    verification_score: float,
    source: str = SOURCE_CAPTURE,
) -> dict:
    """Open a provisional-binding disambiguation on the caller's cursor (#8).

    Records — atomically with the capture, hence the on-cursor variant like
    merge_entities_on_cursor — a pending disambiguation whose context links the
    experience + mention to the best-guess entity it was bound to. Confirm keeps
    the bind; reject repoints the mention onto a fresh entity. Returns the
    needs_disambiguation block (token + question + options + candidate ids) the
    capture response carries so the caller can reconcile without re-resolving.

    ``source`` records which path guessed, because that decides what a reject can
    repair: a capture-time guess owns a mention, a claim-pass guess (#73) owns the
    claims it wrote and no mention at all.
    """
    options = [
        {
            "label": f"Same as {candidate_name}",
            "value": {"action": "confirm", "entity_id": candidate_entity_id},
        },
        {
            "label": f'Different — "{surface}" is another {entity_kind}',
            "value": {"action": "reject"},
        },
    ]
    question = (
        f'Is "{surface}" the same {entity_kind} as the existing "{candidate_name}"?'
    )
    context = {
        "kind": PROVISIONAL_BINDING_KIND,
        "experience_id": experience_id,
        "surface": surface,
        "field": field,
        "entity_kind": entity_kind,
        "source": source,
        "provisional_entity_id": candidate_entity_id,
        "candidate_entity_ids": [candidate_entity_id],
        "trgm_score": trgm_score,
        "verification_score": verification_score,
    }
    cursor.execute(
        _INSERT_DISAMBIGUATION_ON_CURSOR_SQL,
        [question, json.dumps(options), json.dumps(context)],
    )
    token = dictfetchall(cursor)[0]["token"]
    return {
        "surface": surface,
        "provisional_entity_id": candidate_entity_id,
        "candidate_entity_ids": [candidate_entity_id],
        "token": token,
        "question": question,
        "options": options,
    }


# Impact gate for pending merge candidates (mindgrapes-server#18): a pair of
# claim-free, one-mention-or-less concepts carries no retrievable stakes, so it
# is hidden — not resolved — and resurfaces on its own if either entity gains a
# mention or claim. Mentions roll up over merged_into like _mention_counts so
# the gate agrees with the counts the workbench displays. Fragment expects the
# mc/ea/eb aliases; shared with mcp_reads._PENDING_REVIEWS_SQL so the badge
# count matches the visible list.
LOW_IMPACT_MERGE_SQL = f"""
    ea.kind = 'concept' and eb.kind = 'concept'
    and not exists (
        select 1 from brain.claims c
         where c.polarity <> 'retracted'
           and {VISIBLE_CLAIM_SQL.format(claim="c")}
           and (c.subject_id in (mc.entity_a, mc.entity_b)
                or c.object_entity_id in (mc.entity_a, mc.entity_b)))
    and (select count(distinct m.experience_id)
           from brain.mentions m
           join brain.entities me on me.id = m.entity_id
          where coalesce(me.merged_into, me.id) = mc.entity_a) <= 1
    and (select count(distinct m.experience_id)
           from brain.mentions m
           join brain.entities me on me.id = m.entity_id
          where coalesce(me.merged_into, me.id) = mc.entity_b) <= 1
"""


# Husk gate (#143 S4): a side with no live mention (from a note neither retracted
# nor superseded, #147) and no live claim is a husk, so a
# merge decision on it changes no retrieval; the pair is deferred like the
# concept pairs above and resurfaces once the husk gains either. Counted over
# the side's live entity (merged_into is one level deep, init/23) and the
# entities merged into it, because a merge never rewrites mentions or claims.
# Each piece joins from the member entities so the lookups ride the pkey,
# entities_merged_into_idx, mentions_entity_idx and the partial claims indexes;
# subject and object are separate legs because an OR join would scan claims.
def _side_members(alias: str) -> str:
    live = f"coalesce({alias}.merged_into, {alias}.id)"
    return f"x.id = {live} or x.merged_into = {live}"


# A claim with a retired endpoint root counts nowhere (#128): a side whose only
# claim points at a retired entity is a husk.
_VISIBLE_C = VISIBLE_CLAIM_SQL.format(claim="c")


# Per live side: visible claims touching it or anything merged into it. Shared
# with merge_batch and the merge card's per-side counts.
SIDE_CLAIMS_SQL = f"""
    select coalesce(x.merged_into, x.id)::text as live_id, count(distinct c.id)::int as n
      from brain.entities x
      join brain.claims c on (c.subject_id = x.id or c.object_entity_id = x.id)
     where coalesce(x.merged_into, x.id) = any(%s::uuid[])
       and c.polarity <> 'retracted'
       and {_VISIBLE_C}
     group by 1
"""


def _claim_ids(where: str, column: str) -> str:
    return (
        f"select c.id from brain.entities x join brain.claims c on c.{column} = x.id "
        f"where ({where}) and c.polarity <> 'retracted' and {_VISIBLE_C}"
    )


def _husk_side(alias: str) -> str:
    where = _side_members(alias)
    return f"""
    (not exists (select 1 from brain.entities x
                  join brain.mentions m on m.entity_id = x.id
                  join brain.experiences mx on mx.id = m.experience_id
                 where ({where})
                   and mx.deleted_at is null and mx.superseded_by is null)
     and not exists ({_claim_ids(where, "subject_id")})
     and not exists ({_claim_ids(where, "object_entity_id")}))"""


HUSK_MERGE_SQL = f"{_husk_side('ea')} or {_husk_side('eb')}"

# Read-time guard (#147): a pending question whose source note was retracted
# asks about a note the owner threw away. Retract cancels these now; this hides
# rows left open by retracts made before that. Fragment expects the d alias;
# shared with mcp_reads._PENDING_REVIEWS_SQL.
LIVE_SOURCE_GUESS_SQL = """
    not exists (select 1 from brain.experiences gx
                 where gx.id::text = d.context->>'experience_id'
                   and gx.deleted_at is not null)
"""

# Read-time guard (#128): a pending question about a guessed entity whose live
# root is retired asks about something the owner already called junk. Retire
# cancels these; this hides any left open. Fragment expects the d alias;
# shared with mcp_reads._PENDING_REVIEWS_SQL.
LIVE_GUESS_ENTITY_SQL = """
    not exists (select 1 from brain.entities ge
                  join brain.entities gr on gr.id = coalesce(ge.merged_into, ge.id)
                 where ge.id::text = d.context->>'provisional_entity_id'
                   and gr.retired_at is not null)
"""

# Retired-side gate (#128): a pair with a side whose live root is retired is not
# a question any more. Hidden, never counted as deferred. Fragment expects the
# mc/ea/eb aliases; shared with mcp_reads._PENDING_REVIEWS_SQL.
RETIRED_SIDE_SQL = (
    f"not ({LIVE_ROOT_SQL.format(alias='ea')} and {LIVE_ROOT_SQL.format(alias='eb')})"
)

# Every pending pair the review list hides and the badge leaves out. Fragment
# expects the mc/ea/eb aliases; shared with mcp_reads._PENDING_REVIEWS_SQL.
DEFERRED_MERGE_SQL = f"({LOW_IMPACT_MERGE_SQL}) or ({HUSK_MERGE_SQL})"

# Already-decided gate (#153): a merge closes only its own row, so another
# pending row can come to name, through merged_into, two entities that are now
# one, or a pair the owner kept apart under a different row. Those questions
# are answered; unlike DEFERRED_MERGE_SQL they never resurface and are not
# counted as deferred. Only 'kept_separate' counts: 'skipped' is a deferral
# the owner may revisit (dedup_entities #95), so it hides nothing here.
# Fragment expects the mc/ea/eb aliases; shared with
# mcp_reads._PENDING_REVIEWS_SQL.
_LIVE_A = "coalesce(ea.merged_into, ea.id)"
_LIVE_B = "coalesce(eb.merged_into, eb.id)"
DECIDED_MERGE_SQL = f"""
    {_LIVE_A} = {_LIVE_B}
    or exists (
        select 1 from brain.merge_candidates kc
          join brain.entities ka on ka.id = kc.entity_a
          join brain.entities kb on kb.id = kc.entity_b
         where kc.status = 'kept_separate'
           and least(coalesce(ka.merged_into, ka.id), coalesce(kb.merged_into, kb.id))
               = least({_LIVE_A}, {_LIVE_B})
           and greatest(coalesce(ka.merged_into, ka.id), coalesce(kb.merged_into, kb.id))
               = greatest({_LIVE_A}, {_LIVE_B}))
"""

# What a merge decision puts at stake: distinct notes mentioning either side and
# distinct live claims touching either side, each over the live entity and the
# entities merged into it. Expects the mc/ea/eb aliases.
_BOTH = f"{_side_members('ea')} or {_side_members('eb')}"
_STAKES_COLUMNS = f"""
    (select count(distinct m.experience_id) from brain.entities x
       join brain.mentions m on m.entity_id = x.id
      where ({_BOTH}))::int as stakes_notes,
    (select count(*) from ({_claim_ids(_BOTH, "subject_id")}
                           union {_claim_ids(_BOTH, "object_entity_id")}) s
    )::int as stakes_claims
"""


def _load_merge_candidates(cursor) -> tuple[list[dict], int]:
    """Pending visible pairs, most at stake first (#143 S4), plus the deferred count.

    Order: notes plus claims at stake, then similarity, then age. Rows keep
    stakes_notes / stakes_claims; review_queue drops them unless asked for
    stakes, so the MCP row shape stays the five fields of MergeCandidateItem and
    the /review page reuses these figures instead of computing them again.
    """
    # ponytail: correlated subqueries per pending pair — fine at review-queue
    # scale, same rationale as _mention_counts.
    cursor.execute(
        f"""
        select * from (
          select mc.id::text, mc.entity_a::text as entity_a,
                 mc.entity_b::text as entity_b, mc.similarity, mc.created_at,
                 ({DEFERRED_MERGE_SQL}) as deferred,
                 {_STAKES_COLUMNS}
            from brain.merge_candidates mc
            join brain.entities ea on ea.id = mc.entity_a
            join brain.entities eb on eb.id = mc.entity_b
           where mc.status = 'pending'
             and not ({DECIDED_MERGE_SQL})
             and not ({RETIRED_SIDE_SQL})
        ) p
         order by p.stakes_notes + p.stakes_claims desc, p.similarity desc,
                  p.created_at
        """
    )
    rows = dictfetchall(cursor)
    visible: list[dict] = []
    deferred = 0
    for row in rows:
        if row.pop("deferred"):
            deferred += 1
            continue
        row["similarity"] = float(row["similarity"])
        visible.append(row)
    return visible, deferred


def _merge_stakes(candidate_ids: list[str]) -> dict[str, dict]:
    """Notes and claims at stake per merge candidate id, as the list is ordered."""
    if not candidate_ids:
        return {}
    with brain_cursor() as cursor:
        cursor.execute(
            f"""
            select mc.id::text as id, {_STAKES_COLUMNS}
              from brain.merge_candidates mc
              join brain.entities ea on ea.id = mc.entity_a
              join brain.entities eb on eb.id = mc.entity_b
             where mc.id = any(%s::uuid[])
            """,
            [candidate_ids],
        )
        return {row.pop("id"): row for row in dictfetchall(cursor)}


# --- god-node (split candidate) detection (mindgrapes-server#15) --------------
#
# Over-connected entities are "junk drawers" that bury retrieval; surfacing the
# most claim-connected ones lets a human split them via the existing split_entity
# tool. The pass is READ-ONLY — it computes degree at read time and writes nothing
# (no cache, no table). Splitting stays a separate, human-initiated call.
#
# These three constants are the single tuning point for the pass. They ship
# deliberately conservative because the dev DB is near-empty; the live-brain
# ≥60% precision review (#15) tunes them post-deploy — start with the exclusion
# set, then the degree floor.

# Top-N most-connected entities to surface. Parameterized into the query (not
# string-interpolated) per the #15 sketch.
GOD_NODE_TOP_N = 20

# Minimum claim-degree for an entity to be worth flagging; below this the
# over-collapsed signal is just noise (a normal, sparsely-connected entity).
GOD_NODE_MIN_DEGREE = 5

# Mechanical hubs — entities central by bookkeeping, not meaning (the
# analyze.py:god_nodes nuance) — would dominate a raw degree ranking without ever
# being junk drawers worth splitting. The canonical case is the brain's owner
# "self" person, who appears in nearly every experience. Exclude them by
# canonical_name (compared case-insensitively). Empty by default: the maintainer
# populates this from the live-brain precision review, adding the owner's name(s)
# and any other bookkeeping node that keeps surfacing. Keep it a small explicit
# set here — deliberately not a scoring model.
GOD_NODE_EXCLUDED_NAMES: frozenset[str] = frozenset()

# Degree = count of non-retracted claims incident on the entity, following
# merged_into on BOTH endpoints so a soft-merge survivor accumulates its losers'
# degree. UNION (not UNION ALL) collapses the two endpoint rows of a claim whose
# subject and object resolve to the same survivor, so such a claim counts once,
# not twice. object_entity_id is nullable (object_literal claims), so the object
# leg filters it out. The exclusion list is compared against the survivor's
# lowered canonical_name; an empty list excludes nothing.
_SPLIT_CANDIDATES_SQL = f"""
    with endpoints as (
            select c.id as claim_id, coalesce(se.merged_into, se.id) as entity_id
              from brain.claims c
              join brain.entities se on se.id = c.subject_id
             where c.polarity <> 'retracted'
               and {_VISIBLE_C}
        union
            select c.id as claim_id, coalesce(oe.merged_into, oe.id) as entity_id
              from brain.claims c
              join brain.entities oe on oe.id = c.object_entity_id
             where c.polarity <> 'retracted'
               and c.object_entity_id is not null
               and {_VISIBLE_C}
    )
    select ep.entity_id::text     as entity_id,
           ent.canonical_name     as canonical_name,
           ent.kind::text         as kind,
           count(*)::int          as degree
      from endpoints ep
      join brain.entities ent on ent.id = ep.entity_id
     where lower(ent.canonical_name) <> all(%s::text[])
       and ent.retired_at is null
     group by ep.entity_id, ent.canonical_name, ent.kind
    having count(*) >= %s
     order by degree desc, entity_id
     limit %s
"""


def _load_split_candidates(cursor) -> list[dict]:
    # ponytail: two index-only scans over the partial claims indexes unioned per
    # claim — fine at the single-user scale this queue serves, same rationale as
    # _mention_counts; revisit if the graph ever grows large.
    excluded = [name.lower() for name in GOD_NODE_EXCLUDED_NAMES]
    cursor.execute(
        _SPLIT_CANDIDATES_SQL, [excluded, GOD_NODE_MIN_DEGREE, GOD_NODE_TOP_N]
    )
    return dictfetchall(cursor)


# Most rows the low-confidence and contradiction loaders return; review_briefs
# reports a true count past it.
REVIEW_LIST_CAP = 200


def _load_low_confidence_claims(cursor) -> list[dict]:
    cursor.execute(
        f"""
        select c.id::text          as claim_id,
               c.subject_id::text  as subject_id,
               c.predicate         as predicate,
               c.confidence        as confidence,
               'inferred'::text    as support_kind
          from brain.claims c
         where c.polarity <> 'retracted'
           and {_VISIBLE_C}
           and c.confidence < 0.6
           and exists (select 1 from brain.claim_sources cs
                        where cs.claim_id = c.id and cs.support_kind = 'inferred')
         order by c.confidence asc
         limit %s
        """,
        [REVIEW_LIST_CAP],
    )
    rows = dictfetchall(cursor)
    for row in rows:
        row["confidence"] = float(row["confidence"])
    return rows


def _load_contradictions(cursor) -> list[dict]:
    cursor.execute(
        f"""
        select c.id::text             as claim_id,
               c.superseded_by::text  as superseded_by,
               c.subject_id::text     as subject_id,
               c.predicate            as predicate
          from brain.claims c
         where c.superseded_by is not null
           and c.valid_during is null
           and c.polarity <> 'retracted'
           and {_VISIBLE_C}
         order by c.created_at desc
         limit %s
        """,
        [REVIEW_LIST_CAP],
    )
    return dictfetchall(cursor)


def _load_disambiguations(cursor) -> list[dict]:
    cursor.execute(
        f"""
        select token::text as token, question, options, created_at
          from brain.disambiguations d
         where status = 'pending'
           and {LIVE_SOURCE_GUESS_SQL}
           and {LIVE_GUESS_ENTITY_SQL}
         order by created_at
        """
    )
    rows = dictfetchall(cursor)
    for row in rows:
        row["options"] = parse_json(row["options"])
    return rows


def _load_proposed_corrections(cursor) -> list[dict]:
    cursor.execute(
        """
        select id::text, target_kind::text as target_kind, target_id::text as target_id,
               suggested_change, reason, created_at
          from brain.proposed_corrections
         where status = 'pending'
         order by created_at
        """
    )
    rows = dictfetchall(cursor)
    for row in rows:
        row["suggested_change"] = parse_json(row["suggested_change"])
    return rows


# Ordered so the result object's keys keep the shipped review_queue shape.
_REVIEW_LOADERS = (
    ("merge_candidates", _load_merge_candidates),
    ("low_confidence_claims", _load_low_confidence_claims),
    ("contradictions", _load_contradictions),
    ("disambiguations", _load_disambiguations),
    ("proposed_corrections", _load_proposed_corrections),
    ("split_candidates", _load_split_candidates),
)


def review_queue(kind: str = "all", *, stakes: bool = False) -> dict:
    """Return items awaiting human review across six surfaces.

    kind scopes to one surface; default 'all' returns every queue. Read-only —
    including the split_candidates god-node pass (#15), which computes entity
    degree at read time and writes nothing. merge_candidates_deferred counts the
    pending pairs hidden by the low-impact gate (DEFERRED_MERGE_SQL: the concept
    rule plus husk pairs) so the truncation is visible, not silent. stakes=True
    keeps each merge row's stakes_notes / stakes_claims (the /review page shows
    them); the default drops them, keeping the MCP row shape.
    """
    result: dict = {key: [] for key, _ in _REVIEW_LOADERS}
    result["merge_candidates_deferred"] = 0
    with brain_cursor() as cursor:
        for key, loader in _REVIEW_LOADERS:
            if kind != "all" and kind != key:
                continue
            if key == "merge_candidates":
                result[key], result["merge_candidates_deferred"] = loader(cursor)
                if not stakes:
                    for row in result[key]:
                        del row["stakes_notes"], row["stakes_claims"]
            else:
                result[key] = loader(cursor)
    return result


def attach_entity_names(rows: list[dict], surface: str) -> list[dict]:
    """Attach display names for the entity UUIDs a review surface carries.

    review_queue returns bare UUIDs (the MCP ReviewQueueResult shape is fixed and
    must not change), but the web workbench needs names to show a merge's two
    entities and to deep-link a low-confidence / contradicted claim's subject. One
    batched lookup over brain.entities; a UUID with no live row (hard-deleted
    since) falls back to None rather than raising. Rows are mutated in place and
    returned for convenience.
    """
    if surface == "merge_candidates":
        id_fields = ("entity_a", "entity_b")
    elif surface in ("low_confidence_claims", "contradictions"):
        id_fields = ("subject_id",)
    else:
        return rows
    if not rows:
        return rows

    ids = {row[f] for row in rows for f in id_fields if row.get(f)}
    lookup: dict[str, dict] = {}
    if ids:
        with brain_cursor() as cursor:
            cursor.execute(
                """
                select id::text, canonical_name, kind::text as kind,
                       merged_into::text as merged_into
                  from brain.entities
                 where id = any(%s::uuid[])
                    or id in (select merged_into from brain.entities
                               where id = any(%s::uuid[]))
                """,
                [list(ids), list(ids)],
            )
            lookup = {row["id"]: row for row in dictfetchall(cursor)}

    counts = _mention_counts(rows, lookup) if surface == "merge_candidates" else {}
    # Rows from review_queue(stakes=True) already carry their stakes.
    unstaked = [r["id"] for r in rows if r.get("id") and "stakes_notes" not in r]
    stakes = (
        _merge_stakes(unstaked) if surface == "merge_candidates" and unstaked else {}
    )

    def _live_id(side_id):
        ent = lookup.get(side_id)
        return ent["merged_into"] if ent and ent["merged_into"] else side_id

    side_claims: dict[str, int] = {}
    live_notes: dict[str, int] = {}
    if surface == "merge_candidates":
        live_ids = list(
            {_live_id(row.get(s)) for row in rows for s in id_fields if row.get(s)}
        )
        side_claims, live_notes = _side_retire_counts(live_ids)

    for row in rows:
        if surface == "merge_candidates":
            for side in ("entity_a", "entity_b"):
                live = _live_id(row.get(side))
                # Name a side merged elsewhere by its live entity (#167).
                ent = lookup.get(live) or lookup.get(row.get(side))
                row[f"{side}_name"] = ent["canonical_name"] if ent else None
                row[f"{side}_kind"] = ent["kind"] if ent else None
                row[f"{side}_count"] = counts.get(live, 0)
                # What retiring this side hides (#128 S2): the same counts a
                # retire_entity dry run gives.
                row[f"{side}_live_id"] = live
                row[f"{side}_claims"] = side_claims.get(live, 0)
                row[f"{side}_live_notes"] = live_notes.get(live, 0)
            row.update(stakes.get(row.get("id"), {}))
        else:
            ent = lookup.get(row.get("subject_id"))
            row["subject_name"] = ent["canonical_name"] if ent else None
    return rows


_SIDE_LIVE_NOTES_SQL = """
    select coalesce(e.merged_into, e.id)::text as live_id,
           count(distinct m.experience_id)::int as n
      from brain.entities e
      join brain.mentions m on m.entity_id = e.id
      join brain.experiences x on x.id = m.experience_id
     where coalesce(e.merged_into, e.id) = any(%s::uuid[])
       and x.deleted_at is null and x.superseded_by is null
     group by 1
"""


def _side_retire_counts(live_ids: list[str]) -> tuple[dict, dict]:
    """Visible claims and live notes per live side, over it and its members."""
    if not live_ids:
        return {}, {}
    with brain_cursor() as cursor:
        cursor.execute(SIDE_CLAIMS_SQL, [live_ids])
        claims = {r["live_id"]: r["n"] for r in dictfetchall(cursor)}
        cursor.execute(_SIDE_LIVE_NOTES_SQL, [live_ids])
        notes = {r["live_id"]: r["n"] for r in dictfetchall(cursor)}
    return claims, notes


def attach_correction_targets(rows: list[dict], viewer: str | None) -> list[dict]:
    """Attach the note excerpt an experience-targeted correction is about.

    Like attach_entity_names this is web-only display enrichment; the MCP
    review_queue shape is untouched. The read is viewer-scoped: a note the viewer
    may not read (or that no longer exists) gets target_excerpt None. Rows are
    mutated in place and returned.
    """
    ids = {r["target_id"] for r in rows if r.get("target_kind") == "experience"}
    if not ids:
        return rows
    with brain_cursor() as cursor:
        cursor.execute(
            """
            select id::text, left(content, 400) as excerpt, owner,
                   visibility::text as visibility, deleted_at is not null as deleted
              from brain.experiences
             where id = any(%s::uuid[])
            """,
            [list(ids)],
        )
        lookup = {
            r["id"]: r
            for r in dictfetchall(cursor)
            if can_viewer_read(viewer, r["owner"], r["visibility"])
        }
    for row in rows:
        exp = lookup.get(row.get("target_id"))
        if row.get("target_kind") == "experience":
            row["target_excerpt"] = exp["excerpt"] if exp else None
            row["target_deleted"] = exp["deleted"] if exp else False
    return rows


def attach_claim_details(rows: list[dict], viewer: str | None) -> list[dict]:
    """Attach a readable statement and one source-note excerpt to claim rows.

    Display enrichment for the low-confidence surface (#143 S2); the review_queue
    shape is untouched. subject_name is kept when attach_entity_names already
    set it, else filled here. The object entity name follows merged_into to the
    live entity. The excerpt is
    the newest non-deleted source the viewer may read, preferring an inferred
    one; with none, source_id and source_excerpt are None. Mutates and returns.
    """
    ids = [r["claim_id"] for r in rows if r.get("claim_id")]
    if not ids:
        return rows
    with brain_cursor() as cursor:
        cursor.execute(
            """
            select c.id::text as claim_id, c.predicate_detail, c.object_literal,
                   s.canonical_name as subject_name,
                   upper(c.valid_during) as valid_until,
                   coalesce(live.id, o.id)::text as object_id,
                   coalesce(live.canonical_name, o.canonical_name) as object_name
              from brain.claims c
              join brain.entities s on s.id = c.subject_id
              left join brain.entities o on o.id = c.object_entity_id
              left join brain.entities live on live.id = o.merged_into
             where c.id = any(%s::uuid[])
            """,
            [ids],
        )
        claims = {r["claim_id"]: r for r in dictfetchall(cursor)}
        cursor.execute(
            """
            select cs.claim_id::text as claim_id, e.id::text as id,
                   left(e.content, 400) as excerpt, e.owner,
                   e.visibility::text as visibility
              from brain.claim_sources cs
              join brain.experiences e on e.id = cs.experience_id
             where cs.claim_id = any(%s::uuid[])
               and e.deleted_at is null
             order by (cs.support_kind = 'inferred') desc, e.captured_at desc
            """,
            [ids],
        )
        sources: dict[str, dict] = {}
        for src in dictfetchall(cursor):
            if src["claim_id"] in sources:
                continue
            if can_viewer_read(viewer, src["owner"], src["visibility"]):
                sources[src["claim_id"]] = src
    for row in rows:
        claim = claims.get(row.get("claim_id"), {})
        src = sources.get(row.get("claim_id"))
        row["subject_name"] = row.get("subject_name") or claim.get("subject_name")
        row["predicate_detail"] = claim.get("predicate_detail")
        row["object_id"] = claim.get("object_id")
        row["object_name"] = claim.get("object_name")
        row["object_literal"] = claim.get("object_literal")
        row["statement"] = review_guidance.claim_statement(
            row.get("subject_name"),
            row.get("predicate"),
            row["predicate_detail"],
            row["object_name"],
            row["object_literal"],
            claim.get("valid_until"),
        )
        row["source_id"] = src["id"] if src else None
        row["source_excerpt"] = src["excerpt"] if src else None
    return rows


def _disambiguation_bindings(rows: list[dict]) -> dict[str, dict]:
    """token -> binding for provisional binds: the guessed live entity (id, name),
    surface, source, entity_kind and experience_id from the context."""
    tokens = [r["token"] for r in rows if r.get("token")]
    if not tokens:
        return {}
    with brain_cursor() as cursor:
        cursor.execute(
            """
            select d.token::text as token, d.context,
                   coalesce(live.canonical_name, e.canonical_name) as guessed_name,
                   coalesce(live.id, e.id)::text as guessed_id
              from brain.disambiguations d
              left join brain.entities e
                on e.id = case
                     when d.context->>'provisional_entity_id'
                          ~* '^[0-9a-f-]{36}$'
                     then (d.context->>'provisional_entity_id')::uuid
                   end
              left join brain.entities live on live.id = e.merged_into
             where d.token = any(%s::uuid[])
            """,
            [tokens],
        )
        found = dictfetchall(cursor)
    bindings = {}
    for row in found:
        context = parse_json(row["context"]) if row.get("context") else {}
        if context.get("kind") != PROVISIONAL_BINDING_KIND:
            continue
        bindings[row["token"]] = {
            "guessed_name": row["guessed_name"],
            "guessed_id": row["guessed_id"],
            "surface": context.get("surface"),
            "source": context.get("source", SOURCE_CAPTURE),
            "entity_kind": context.get("entity_kind"),
            "experience_id": context.get("experience_id"),
        }
    return bindings


# Groups shown per page of the provisional-bind checklist (#143 S3).
GUESS_PAGE_SIZE = 50


def _guess_excerpts(groups: list[dict], viewer: str | None) -> None:
    """Attach up to three viewer-readable, non-deleted source excerpts per group."""
    ids = {x for g in groups for x in g["experience_ids"]}
    found = {}
    if ids:
        with brain_cursor() as cursor:
            cursor.execute(
                """
                select id::text, left(content, 400) as excerpt, owner,
                       visibility::text as visibility
                  from brain.experiences
                 where id = any(%s::uuid[]) and deleted_at is null
                """,
                [list(ids)],
            )
            found = {
                r["id"]: r
                for r in dictfetchall(cursor)
                if can_viewer_read(viewer, r["owner"], r["visibility"])
            }
    for group in groups:
        readable = [
            found[x] for x in dict.fromkeys(group["experience_ids"]) if x in found
        ]
        group["excerpts"] = [
            {"id": r["id"], "excerpt": r["excerpt"]} for r in readable[:3]
        ]


def bind_checklist(
    rows: list[dict],
    viewer: str | None,
    *,
    query: str | None = None,
    limit: int = GUESS_PAGE_SIZE,
) -> tuple[list[dict], dict]:
    """Split pending disambiguation rows into plain questions and the bind checklist.

    Provisional binds (#8) are grouped by surface and live guessed entity,
    flagged and ordered by guess_checks (#143 S3); query keeps groups whose
    surface or guessed name contains it (case-insensitive). Only the first
    ``limit`` groups get excerpts (viewer-scoped) and per-row checklist lines
    (review_guidance.checklist_guidance); the rest are counted. Returns (plain rows, {groups, total_groups,
    total_guesses, shown, query}). Display enrichment only: writes nothing.
    """
    bindings = _disambiguation_bindings(rows)
    plain = [r for r in rows if r.get("token") not in bindings]
    binds = [
        {**bindings[r["token"]], "token": r["token"], "options": r.get("options")}
        for r in rows
        if r.get("token") in bindings
    ]
    groups = guess_checks.group_binds(binds)
    needle = (query or "").strip().casefold()
    if needle:
        groups = [
            g
            for g in groups
            if needle in g["surface"].casefold()
            or needle in (g["guessed_name"] or "").casefold()
        ]
    page = groups[:limit]
    _guess_excerpts(page, viewer)
    first = {b["token"]: b for b in binds}
    for group in page:
        bind = {**first[group["tokens"][0]], "guessed_name": group["guessed_name"]}
        group["checklist_guidance"] = review_guidance.checklist_guidance(
            bind, group["count"]
        )
    return plain, {
        "groups": page,
        "total_groups": len(groups),
        "total_guesses": sum(g["count"] for g in groups),
        "shown": len(page),
        "query": (query or "").strip(),
    }


def _option_for(options: list[dict], action: str) -> dict | None:
    return next(
        (o for o in options if (o.get("value") or {}).get("action") == action), None
    )


def _resolve_listed_bind(token, choice, row, reject_into_entity_id=None) -> dict:
    """One bulk decision on a re-read token row; never raises."""
    context = parse_json(row["context"]) if row and row.get("context") else {}
    result = {
        "token": token,
        "choice": choice,
        "reason": None,
        "surface": context.get("surface"),
        "new_entity_id": None,
        "code": None,
    }
    if row is None or row["status"] != "pending":
        result["outcome"] = "already_handled"
        return result
    option = _option_for(parse_json(row["options"]) or [], choice)
    if context.get("kind") != PROVISIONAL_BINDING_KIND or option is None:
        result["outcome"] = "refused"
        result["reason"] = "this is not a guessed link"
        result["code"] = "not_a_guess"
        return result
    try:
        done = resolve_disambiguation(
            token,
            {"label": option.get("label")},
            reject_into_entity_id=reject_into_entity_id,
        )
        result["outcome"] = "confirmed" if choice == "confirm" else "rejected"
        reconciliation = done.get("reconciliation") or {}
        if reconciliation.get("target_created"):
            result["new_entity_id"] = reconciliation.get("target_entity_id")
    except ReviewActionRefused as exc:
        result["outcome"] = "refused"
        result["reason"] = str(exc)
        result["code"] = exc.code
    except ValueError:
        result["outcome"] = "already_handled"
    except Exception:
        logger.exception("bulk resolve of disambiguation %s failed", token)
        result["outcome"] = "refused"
        result["reason"] = "something went wrong while applying it"
        result["code"] = "error"
    return result


def resolve_provisional_binds(
    confirm: list[str],
    reject: list[str],
    *,
    reject_groups: list[list[str]] | None = None,
) -> list[dict]:
    """Confirm or reject each listed provisional-bind token, one at a time (#143 S3).

    Acts only on the tokens passed in. Each is re-read first: gone or no longer
    pending is already_handled; a token that is not a provisional bind is
    refused untouched. The rest go through resolve_disambiguation with the
    stored option whose action matches, so each commits (and audits) on its
    own and a failure never blocks the others.

    reject_groups are checklist rows (the same surface guessed as the same
    entity): the first token that rejects successfully mints the new entity,
    and the rest are rejected into it, so a group makes one entity, not one
    per note. Tokens before it that fail (refused, already handled) do not
    stop the later ones from sharing it. A token in ``reject``
    is a group of one. Returns one result per token: {token, choice, outcome
    (confirmed / rejected / refused / already_handled), reason, code (the
    refusal's code, or None), surface, new_entity_id}.
    """
    groups = [list(g) for g in reject_groups or [] if g] + [[t] for t in reject]
    tokens = list(confirm) + [t for g in groups for t in g]
    if not tokens:
        return []
    with brain_cursor() as cursor:
        cursor.execute(
            """
            select token::text as token, status::text as status, options, context
              from brain.disambiguations
             where token = any(%s::uuid[])
            """,
            [tokens],
        )
        current = {r["token"]: r for r in dictfetchall(cursor)}
    results = [_resolve_listed_bind(t, "confirm", current.get(t)) for t in confirm]
    for group in groups:
        into = None
        for token in group:
            result = _resolve_listed_bind(token, "reject", current.get(token), into)
            into = into or result["new_entity_id"]
            results.append(result)
    return results


def _correction_plan(row: dict) -> dict | None:
    change = row.get("suggested_change")
    if not isinstance(change, dict):
        return None
    try:
        return plan_correction_dispatch(
            change, row.get("target_id"), target_kind=row.get("target_kind")
        )
    except ValueError:
        return None


def attach_review_guidance(rows: list[dict], surface: str) -> list[dict]:
    """Attach row["guidance"]: what each button does and what skipping does.

    Built by the pure review_guidance builders (#143 S2). Merge rows expect
    attach_entity_names to have run. Disambiguation rows look up their context
    so a provisional bind (already in effect) reads differently from a plain
    question. Not viewer-scoped: it reads entity names and the queue rows only.
    """
    if surface == "disambiguations":
        bindings = _disambiguation_bindings(rows)
    for row in rows:
        if surface == "merge_candidates":
            guidance = review_guidance.merge_guidance(
                row.get("entity_a_name"), row.get("entity_b_name")
            )
        elif surface == "proposed_corrections":
            guidance = review_guidance.correction_guidance(
                _correction_plan(row), row.get("target_kind")
            )
        elif surface == "disambiguations":
            guidance = review_guidance.disambiguation_guidance(
                row.get("options") or [], bindings.get(row.get("token"))
            )
        elif surface == "low_confidence_claims":
            guidance = review_guidance.low_confidence_guidance()
        elif surface == "contradictions":
            guidance = review_guidance.contradiction_guidance()
        else:
            continue
        row["guidance"] = guidance
    return rows


def _mention_counts(rows: list[dict], lookup: dict[str, dict]) -> dict[str, int]:
    """Distinct-experience mention count per LIVE entity for the merge pairs.

    A merge is a soft merged_into pointer (mentions aren't rewritten), so the
    join resolves each mention onto coalesce(merged_into, id) — the count reflects
    the live entity the user is actually deciding about, rolling up any already-
    merged children. Covered by mentions_entity_idx.

    # ponytail: scans mentions x entities for the pair's live ids — fine at the
    # single-user scale this queue serves; revisit if the queue ever fans out.
    """
    live_ids = set()
    for row in rows:
        for side in ("entity_a", "entity_b"):
            sid = row.get(side)
            if not sid:
                continue
            ent = lookup.get(sid)
            live_ids.add(ent["merged_into"] if ent and ent["merged_into"] else sid)
    if not live_ids:
        return {}
    with brain_cursor() as cursor:
        cursor.execute(
            """
            select coalesce(e.merged_into, e.id)::text as live_id,
                   count(distinct m.experience_id)::int as cnt
              from brain.mentions m
              join brain.entities e on e.id = m.entity_id
             where coalesce(e.merged_into, e.id) = any(%s::uuid[])
             group by 1
            """,
            [list(live_ids)],
        )
        return {r["live_id"]: r["cnt"] for r in dictfetchall(cursor)}


def merge_candidate_evidence(viewer: str, candidate_id: str) -> dict | None:
    """Up to 2 example experiences per side of a pending merge candidate (#155).

    Reuses the viewer-scoped mention->experience read (reads.get_entity_mentions),
    so the evidence peek never surfaces another member's private experiences.
    Returns None when the candidate row is gone (bad id, or resolved + pruned) so
    the view can render nothing rather than 500.
    """
    from openbrain.brain.services import reads

    with brain_cursor() as cursor:
        cursor.execute(
            """
            select mc.entity_a::text as entity_a, mc.entity_b::text as entity_b,
                   ea.canonical_name as a_name, eb.canonical_name as b_name
              from brain.merge_candidates mc
              left join brain.entities ea on ea.id = mc.entity_a
              left join brain.entities eb on eb.id = mc.entity_b
             where mc.id = %s::uuid
            """,
            [candidate_id],
        )
        rows = dictfetchall(cursor)
    if not rows:
        return None
    cand = rows[0]

    def _side(entity_id, name):
        page = reads.get_entity_mentions(viewer, entity_id, 2, 0)
        return {"id": entity_id, "name": name, "experiences": page["mentions"]}

    return {
        "a": _side(cand["entity_a"], cand["a_name"]),
        "b": _side(cand["entity_b"], cand["b_name"]),
    }


def propose_correction(
    target_kind: str,
    target_id: str,
    suggested_change: dict,
    *,
    reason: str | None = None,
) -> dict:
    """Queue a non-destructive correction proposal in 'pending' status."""
    with brain_cursor() as cursor:
        cursor.execute(
            """
            insert into brain.proposed_corrections
                 (target_kind, target_id, suggested_change, reason)
                 values (%s::brain.target_kind, %s::uuid, %s::jsonb, %s)
              returning id::text
            """,
            [target_kind, target_id, json.dumps(suggested_change or {}), reason],
        )
        new_id = dictfetchall(cursor)[0]["id"]
    return {"id": new_id, "status": "pending"}


def _refusal(exc: Exception) -> ReviewActionRefused | None:
    """A coded refusal for a repair that refused, or None for a real crash.

    ExperienceNotFound / NotOwner stringify to a bare id, so name the refusal.
    The code (and fields) let /review pick its sentence without reading the
    message; a ReviewActionRefused raised further down keeps its own.
    """
    if isinstance(exc, ReviewActionRefused):
        return exc
    if isinstance(exc, ExperienceNotFound):
        return ReviewActionRefused(
            "the note was not found, or you cannot read it", code="note_not_found"
        )
    if isinstance(exc, NotOwner):
        return ReviewActionRefused(
            "only the note's owner can delete it", code="not_owner"
        )
    if isinstance(exc, Superseded):
        return ReviewActionRefused(
            "the note has been superseded by a newer version", code="superseded"
        )
    if isinstance(exc, EntityMerged):
        return ReviewActionRefused(
            str(exc),
            code="entity_merged",
            entity_id=exc.entity_id,
            merged_into=exc.merged_into,
        )
    if isinstance(exc, EntityRetired):
        return ReviewActionRefused(
            str(exc), code="entity_retired", entity_id=exc.entity_id
        )
    if isinstance(exc, ValueError):
        return ReviewActionRefused(str(exc))
    return None


def _assert_proposal_was_pending(proposal_id: str):
    """Raise a precise error when a conditional claim updated zero rows."""
    with brain_cursor() as cursor:
        cursor.execute(
            "select status from brain.proposed_corrections where id = %s::uuid",
            [proposal_id],
        )
        rows = dictfetchall(cursor)
    if not rows:
        raise ValueError(f"resolve_correction: proposal {proposal_id} not found")
    raise ValueError(
        f"resolve_correction: proposal {proposal_id} is already {rows[0]['status']}"
    )


def _references_in(entity_id: str, experience_ids) -> bool:
    """Whether split_entity would move anything: a mention of entity_id in those
    experiences, or a claim on it sourced from one. False means a repoint has
    nothing to move (already moved, or a source that never matched), and
    applying it would only mint an empty entity."""
    if not isinstance(experience_ids, list) or not experience_ids:
        return True
    with brain_cursor() as cursor:
        cursor.execute(
            """
            select exists (
                     select 1 from brain.mentions
                      where entity_id = %s::uuid
                        and experience_id = any(%s::uuid[]))
                or exists (
                     select 1 from brain.claims c
                       join brain.claim_sources cs on cs.claim_id = c.id
                      where %s::uuid in (c.subject_id, c.object_entity_id)
                        and cs.experience_id = any(%s::uuid[])) as found
            """,
            [entity_id, experience_ids, entity_id, experience_ids],
        )
        return bool(dictfetchall(cursor)[0]["found"])


def _claim_polarity(claim_id: str) -> str | None:
    with brain_cursor() as cursor:
        cursor.execute(
            "select polarity::text as polarity from brain.claims where id = %s::uuid",
            [claim_id],
        )
        rows = dictfetchall(cursor)
    return rows[0]["polarity"] if rows else None


def _run_correction_plan(
    plan: dict,
    *,
    reason: str | None,
    proposal_reason: str | None,
    resolved_by: str,
    viewer: str | None,
):
    """Call the repair tool plan_correction_dispatch chose; return its outcome."""
    tool = plan["tool"]
    params = plan["params"]
    if tool == "split_entity":
        if not _references_in(params["source_entity_id"], params["experience_ids"]):
            # Nothing to move covers both "already moved" and "never matched" (a
            # wrong or missing source id). They look the same from here, so refuse
            # rather than report an apply that changed nothing.
            raise ReviewActionRefused(
                "resolve_correction: nothing to move for this repoint",
                code="nothing_to_move",
            )
        return entities.split_entity(
            params["source_entity_id"],
            params["experience_ids"],
            params["into"],
            reason=params.get("reason") or reason,
            created_by=resolved_by,
        )
    elif tool == "rename_entity":
        return entities.rename_entity(
            params["entity_id"],
            params["new_canonical_name"],
            reason=params.get("reason") or reason,
            created_by=resolved_by,
        )
    elif tool == "soft_delete_experience":
        return deletes.soft_delete_experience(
            viewer,
            params["experience_id"],
            reason=params.get("reason")
            or reason
            or proposal_reason
            or "applied via resolve_correction",
            created_by=resolved_by,
        )
    else:  # retract_claim
        if _claim_polarity(params["claim_id"]) == "retracted":
            return {"claim_id": params["claim_id"], "already_done": True}
        return entities.retract_claim(
            params["claim_id"],
            params.get("reason") or reason or "applied via resolve_correction",
            created_by=resolved_by,
        )


def resolve_correction(
    proposal_id: str,
    decision: str,
    *,
    reason: str | None = None,
    created_by: str = "mcp:resolve_correction",
    viewer: str | None = None,
) -> dict:
    """Transition a proposed_corrections row pending -> applied/rejected.

    The row is claimed with a single conditional UPDATE (... where status =
    'pending'), which is atomic, so a concurrent resolve can't double-apply and
    we never hold a transaction open across the dispatched repair. On apply we
    dispatch only after the claim commits; each repair tool runs in its OWN
    transaction. If the dispatch fails we roll the row back to 'pending' so it
    can be retried, and raise ReviewActionRefused carrying the reason; a row
    that is no longer pending raises a plain ValueError ('already <status>').
    viewer is the owner check for an experience soft delete (None = operator).
    """
    if decision not in ("apply", "reject"):
        raise ValueError("resolve_correction: decision must be 'apply' or 'reject'")
    resolved_by = created_by

    if decision == "reject":
        with brain_cursor() as cursor:
            cursor.execute(
                """
                update brain.proposed_corrections
                   set status = 'rejected', resolved_at = now(), resolved_by = %s
                 where id = %s::uuid and status = 'pending'
              returning id::text
                """,
                [resolved_by, proposal_id],
            )
            rows = dictfetchall(cursor)
        if not rows:
            _assert_proposal_was_pending(proposal_id)
        return {"id": proposal_id, "decision": "reject", "status": "rejected"}

    # Atomically claim the row (capturing its payload) before dispatching.
    with brain_cursor() as cursor:
        cursor.execute(
            """
            update brain.proposed_corrections
               set status = 'applied', resolved_at = now(), resolved_by = %s
             where id = %s::uuid and status = 'pending'
          returning target_id::text as target_id, target_kind::text as target_kind,
                    suggested_change, reason
            """,
            [resolved_by, proposal_id],
        )
        claimed = dictfetchall(cursor)
    if not claimed:
        _assert_proposal_was_pending(proposal_id)
    target_id = claimed[0]["target_id"]
    target_kind = claimed[0]["target_kind"]
    proposal_reason = claimed[0]["reason"]
    suggested_change = parse_json(claimed[0]["suggested_change"])

    try:
        plan = plan_correction_dispatch(
            suggested_change, target_id, target_kind=target_kind
        )
        tool = plan["tool"]
        outcome = _run_correction_plan(
            plan,
            reason=reason,
            proposal_reason=proposal_reason,
            resolved_by=resolved_by,
            viewer=viewer,
        )
        return {
            "id": proposal_id,
            "decision": "apply",
            "status": "applied",
            "dispatched_tool": tool,
            "result": outcome,
        }
    except Exception as exc:
        # Dispatch failed after the claim committed: undo the stamp so the
        # proposal returns to the queue rather than lingering as phantom 'applied'.
        try:
            with brain_cursor() as cursor:
                cursor.execute(
                    """
                    update brain.proposed_corrections
                       set status = 'pending', resolved_at = null, resolved_by = null
                     where id = %s::uuid and status = 'applied'
                    """,
                    [proposal_id],
                )
        except Exception:
            pass
        refusal = _refusal(exc)
        if refusal is None:
            raise
        if refusal is exc:
            raise
        raise refusal from exc


def resolve_merge_candidate(
    candidate_id: str,
    decision: str,
    *,
    winner_id: str | None = None,
    reason: str | None = None,
    created_by: str = "ui:resolve_merge_candidate",
) -> dict:
    """Apply or dismiss a pending brain.merge_candidates row from the review UI.

    confirm merges the non-winner of the pair into winner_id via merge_entities
    (which appends aliases, sets merged_into, and audits) and stamps the
    candidate 'merged'. Each side is first followed to its live entity (#167).
    reject stamps the candidate 'kept_separate' without touching either entity —
    a "no, keep them apart" decision, so like resolve_disambiguation it writes
    no correction_event. A candidate that is no longer pending raises a
    precise 'already <status>' error so the web layer can render an idempotent
    "already handled" partial instead of a 500.
    """
    if decision not in ("confirm", "reject"):
        raise ValueError(
            "resolve_merge_candidate: decision must be 'confirm' or 'reject'"
        )

    with brain_cursor() as cursor:
        cursor.execute(
            f"""
            select mc.entity_a::text as entity_a, mc.entity_b::text as entity_b,
                   {_LIVE_A}::text as live_a, {_LIVE_B}::text as live_b,
                   mc.status, ({DECIDED_MERGE_SQL}) as decided
              from brain.merge_candidates mc
              join brain.entities ea on ea.id = mc.entity_a
              join brain.entities eb on eb.id = mc.entity_b
             where mc.id = %s::uuid
            """,
            [candidate_id],
        )
        rows = dictfetchall(cursor)
    if not rows:
        raise ValueError(f"resolve_merge_candidate: candidate {candidate_id} not found")
    candidate = rows[0]
    if candidate["status"] != "pending":
        raise ValueError(
            f"resolve_merge_candidate: candidate {candidate_id} is already "
            f"{candidate['status']}"
        )
    # Hidden from the queue (#153), but a stale page or agent may still hold the
    # id. A plain ValueError renders as "already handled" on /review.
    if candidate["decided"]:
        raise ValueError(
            f"resolve_merge_candidate: candidate {candidate_id} is already decided "
            "under another row"
        )

    if decision == "reject":
        with brain_cursor() as cursor:
            cursor.execute(
                """
                update brain.merge_candidates
                   set status = 'kept_separate', resolved_at = now()
                 where id = %s::uuid and status = 'pending'
              returning id::text
                """,
                [candidate_id],
            )
            updated = dictfetchall(cursor)
        if not updated:
            # Lost a race between the status read and this claim.
            raise ValueError(
                f"resolve_merge_candidate: candidate {candidate_id} is already resolved"
            )
        return {"id": candidate_id, "decision": "reject", "status": "kept_separate"}

    # A side may have been merged elsewhere since the pair was raised (#167):
    # the merge acts on each side's live entity, and winner_id may name either
    # the side the card was built from or that side's live entity.
    live_a, live_b = candidate["live_a"], candidate["live_b"]
    if winner_id in (candidate["entity_a"], live_a):
        winner_id, loser_id = live_a, live_b
    elif winner_id in (candidate["entity_b"], live_b):
        winner_id, loser_id = live_b, live_a
    else:
        raise ReviewActionRefused(
            "resolve_merge_candidate: winner_id must be one of the candidate's two "
            "entities",
            code="invalid_winner",
        )
    # One transaction: merge_entities stamps only the row naming exactly these
    # two ids, so this row is stamped here. Any refusal (kind mismatch) rolls
    # both back and leaves the row pending.
    try:
        with transaction.atomic(), brain_cursor() as cursor:
            lock_claim_validity(cursor)
            outcome = entities.merge_entities_on_cursor(
                cursor, loser_id, winner_id, reason=reason, created_by=created_by
            )
            cursor.execute(
                "update brain.merge_candidates set status = 'merged', "
                "resolved_at = now() where id = %s::uuid and status = 'pending'",
                [candidate_id],
            )
            reconcile_claim_validity(cursor)
    except ValueError as exc:
        raise _refusal(exc) from exc
    return {
        "id": candidate_id,
        "decision": "confirm",
        "status": "merged",
        "winner_id": winner_id,
        "loser_id": loser_id,
        "result": outcome,
    }


def request_disambiguation(
    question: str,
    options: list[dict],
    *,
    context: dict | None = None,
) -> dict:
    """Halt the task and ask the user to choose between options (>= 2)."""
    if not isinstance(options, list) or len(options) < 2:
        raise ValueError(
            "request_disambiguation: options must contain at least 2 entries"
        )
    if not question.strip():
        raise ValueError("request_disambiguation: question is required")

    with brain_cursor() as cursor:
        cursor.execute(
            """
            insert into brain.disambiguations (question, options, context)
                 values (%s, %s::jsonb, %s::jsonb)
              returning token::text as token
            """,
            [question, json.dumps(options), json.dumps(context) if context else None],
        )
        token = dictfetchall(cursor)[0]["token"]

    return {
        "status": DISAMBIGUATION_STATUS,
        "token": token,
        "question": question,
        "options": options,
    }


def resolve_disambiguation(
    token: str, choice, *, reject_into_entity_id: str | None = None
) -> dict:
    """Apply the user's choice to a pending disambiguation token.

    For a plain disambiguation this writes NO correction_events: the
    disambiguations row itself (status, resolved_at, resolved_choice) is the audit
    trail. For a provisional-binding token (#8) it additionally reconciles the
    best-guess bind AFTER the token is stamped resolved and its transaction
    commits — mirroring resolve_correction, so the reconciling repair runs in its
    own transaction and never nests inside the token update. Reject repoints just
    the one bound mention via split_mention (which audits); confirm leaves the
    bind in place and appends the surface as an alias. If the reconciliation fails
    the token is reopened so the bind resurfaces in review_queue for another
    attempt.

    reject_into_entity_id (bulk group rejects, #143 S3) makes a provisional
    reject move the mention or claims onto that existing entity instead of
    minting a new one. Default None keeps the single-reject and MCP behavior.
    """
    with transaction.atomic(), brain_cursor() as cursor:
        # A reject reaches split_claims, which runs the claim-validity pass; take
        # its lock before the disambiguation row lock so the lock order holds (#173).
        lock_claim_validity(cursor)
        cursor.execute(
            """
            select token::text as token, question, options, context, status
              from brain.disambiguations where token = %s::uuid for update
            """,
            [token],
        )
        rows = dictfetchall(cursor)
        if not rows:
            raise ValueError(f"resolve_disambiguation: token {token} not found")
        row = rows[0]
        if row["status"] != "pending":
            raise ValueError(
                f"resolve_disambiguation: token {token} is already {row['status']}"
            )

        options = parse_json(row["options"])
        resolved = match_choice(options, choice)
        if not resolved:
            raise ReviewActionRefused(
                "resolve_disambiguation: choice did not match any of the "
                f"{len(options)} options",
                code="no_matching_choice",
            )

        cursor.execute(
            """
            update brain.disambiguations
               set status = 'resolved', resolved_choice = %s::jsonb, resolved_at = now()
             where token = %s::uuid
            """,
            [json.dumps(resolved), row["token"]],
        )

    context = parse_json(row["context"]) if row.get("context") else {}
    result = {
        "token": row["token"],
        "resolved_choice": resolved,
        "question": row["question"],
    }
    if context.get("kind") == PROVISIONAL_BINDING_KIND:
        try:
            result["reconciliation"] = _reconcile_provisional_binding(
                context, resolved, reject_into_entity_id=reject_into_entity_id
            )
        except Exception as exc:
            try:
                with brain_cursor() as cursor:
                    cursor.execute(
                        """
                        update brain.disambiguations
                           set status = 'pending', resolved_choice = null,
                               resolved_at = null
                         where token = %s::uuid and status = 'resolved'
                        """,
                        [row["token"]],
                    )
            except Exception:
                pass
            if isinstance(exc, ValueError):
                raise _refusal(exc) from exc
            raise
    return result


def _live_entity_id(entity_id: str) -> str:
    """The entity a merged-away id now reads as (merged_into is one level deep)."""
    with brain_cursor() as cursor:
        cursor.execute(
            "select coalesce(merged_into, id)::text as live "
            "from brain.entities where id = %s::uuid",
            [entity_id],
        )
        rows = dictfetchall(cursor)
    return rows[0]["live"] if rows else entity_id


def _reconcile_provisional_binding(
    context: dict, resolved: dict, *, reject_into_entity_id: str | None = None
) -> dict:
    """Apply a resolved provisional-binding choice (#8).

    confirm ratifies the best-guess bind: the mention already points at the
    provisional entity, so nothing moves — but the human's explicit "yes, same"
    appends the surface as an alias on that entity, so the NEXT capture of the
    surface strong-matches and reuses it instead of re-opening a disambiguation.
    (The capture-time bind deliberately withholds the alias to keep the guess
    visible until a human ratifies it.) reject unbinds this one guess: it repoints
    only the (experience, surface, field) mention onto a fresh entity via
    split_mention, leaving any co-mention of the same candidate in that experience
    untouched, with a correction_events audit trail. A soft merge leaves the
    mention on the merged-away guess, so reject moves it from there (#143).

    A claim-pass guess (#73) is rejected the same way but against a different
    target: it never wrote a mention, so split_mention would move nothing and the
    human's answer would be a silent no-op. split_claims moves what that guess
    actually produced — the claims from that experience.
    """
    action = (resolved.get("value") or {}).get("action")
    provisional_entity_id = context["provisional_entity_id"]
    into = (
        {"entity_id": reject_into_entity_id}
        if reject_into_entity_id
        else {"canonical_name": context["surface"], "kind": context["entity_kind"]}
    )
    if action == "confirm":
        live_entity_id = _live_entity_id(provisional_entity_id)
        alias_appended = entities.append_alias(live_entity_id, context["surface"])
        return {
            "action": "confirmed",
            "entity_id": live_entity_id,
            "alias_appended": alias_appended,
        }
    if action == "reject" and context.get("source") == SOURCE_CLAIM:
        outcome = entities.split_claims(
            provisional_entity_id,
            experience_id=context["experience_id"],
            into=into,
            reason="provisional claim binding rejected via resolve_disambiguation",
            created_by="mcp:resolve_disambiguation:reject",
            allow_merged_source=True,
        )
        return {"action": "repointed", **outcome}
    if action == "reject":
        outcome = entities.split_mention(
            provisional_entity_id,
            experience_id=context["experience_id"],
            surface_form=context["surface"],
            field=context["field"],
            into=into,
            reason="provisional binding rejected via resolve_disambiguation",
            created_by="mcp:resolve_disambiguation:reject",
            allow_merged_source=True,
        )
        return {"action": "repointed", **outcome}
    raise ValueError(
        "resolve_disambiguation: provisional-binding choice carries no "
        f"confirm/reject action: {resolved!r}"
    )


def fold_notes_into_metadata(into: dict) -> dict:
    """Fold a free-form `notes` string on a repoint target into its metadata.

    normalize_split_into only reads canonical_name/kind/aliases/metadata, so a
    `notes` field some propose_correction callers attach would be dropped; move
    it under metadata.notes instead.
    """
    notes = into.get("notes")
    if not isinstance(notes, str) or notes.strip() == "":
        return into
    rest = {k: v for k, v in into.items() if k != "notes"}
    existing = rest["metadata"] if isinstance(rest.get("metadata"), dict) else {}
    return {**rest, "metadata": {**existing, "notes": notes}}


def _plan_repoint(suggested_change: dict, target_id: str, reason: str | None) -> dict:
    """The split_entity plan for a repoint_participant correction."""
    source = suggested_change.get("source_entity_id")
    if not isinstance(source, str):
        current = suggested_change.get("current_entity_id")
        source = current if isinstance(current, str) else None
    raw_ids = suggested_change.get("experience_ids")
    experience_ids = raw_ids if isinstance(raw_ids, list) else [target_id]
    raw_into = suggested_change.get("into")
    if raw_into is None:
        raw_into = suggested_change.get("new_entity")
    if (
        not isinstance(source, str)
        or len(experience_ids) == 0
        or not isinstance(raw_into, dict)
    ):
        raise ValueError(
            "plan_correction_dispatch: repoint_participant requires a source "
            "entity (source_entity_id or current_entity_id), an experience "
            "scope (experience_ids[] or the proposal target), and a target "
            "(into or new_entity)"
        )
    return {
        "tool": "split_entity",
        "params": {
            "source_entity_id": source,
            "experience_ids": experience_ids,
            "into": fold_notes_into_metadata(raw_into),
            "reason": reason,
        },
    }


def plan_correction_dispatch(
    suggested_change: dict, target_id: str, *, target_kind: str | None = None
) -> dict:
    """Map a proposed_corrections.suggested_change onto the repair tool to apply.

    The action vocabulary is convention (it mirrors what propose_correction
    callers write), not a SQL constraint, so an unknown action raises rather than
    silently no-opping. target_id is the proposal's target, used as the natural
    fallback for rename/retract ids and as the experience scope for a
    repoint_participant proposal filed against an experience. target_kind picks
    the soft delete for a delete/retract filed against an experience.
    """
    action = suggested_change.get("action")
    if not isinstance(action, str) or not action:
        raise ValueError(
            "plan_correction_dispatch: suggested_change.action is required to "
            "apply a correction"
        )
    # suggested_change is free-form jsonb, so coerce a non-string reason to None
    # rather than letting it slip past the dispatched tool's reason validation.
    raw_reason = suggested_change.get("reason")
    reason = raw_reason if isinstance(raw_reason, str) else None

    if action == "repoint_participant":
        return _plan_repoint(suggested_change, target_id, reason)
    if action == "rename":
        new_name = suggested_change.get("new_canonical_name")
        if not isinstance(new_name, str) or not new_name.strip():
            raise ValueError(
                "plan_correction_dispatch: rename requires new_canonical_name"
            )
        entity_id = suggested_change.get("entity_id")
        return {
            "tool": "rename_entity",
            "params": {
                "entity_id": entity_id if isinstance(entity_id, str) else target_id,
                "new_canonical_name": new_name,
                "reason": reason,
            },
        }
    claim_id = suggested_change.get("claim_id")
    # On an experience, delete and retract both mean "this note is wrong": the
    # audited soft delete, which also retracts the claims it alone sourced.
    if (
        action in ("delete", "retract")
        and target_kind == "experience"
        and not isinstance(claim_id, str)
    ):
        return {
            "tool": "soft_delete_experience",
            "params": {"experience_id": target_id, "reason": reason},
        }
    if action == "delete":
        raise ValueError(
            "plan_correction_dispatch: delete applies only to an experience target"
        )
    if action == "retract":
        return {
            "tool": "retract_claim",
            "params": {
                "claim_id": claim_id if isinstance(claim_id, str) else target_id,
                "reason": reason,
            },
        }
    raise ReviewActionRefused(
        f"plan_correction_dispatch: unknown action '{action}'",
        code="unknown_action",
        action=action,
    )


def match_choice(options: list[dict], choice) -> dict | None:
    """Resolve a disambiguation selection (index / label / object) to an option.

    A bool is rejected (it is an int subclass in Python but not a numeric
    choice); a numeric index is bounds-checked so a negative never
    wraps the way Python list indexing would.
    """
    if isinstance(choice, bool):
        return None
    if isinstance(choice, int):
        return options[choice] if 0 <= choice < len(options) else None
    if isinstance(choice, str):
        return next((o for o in options if o.get("label") == choice), None)
    if isinstance(choice, dict) and "label" in choice:
        return next((o for o in options if o.get("label") == choice["label"]), None)
    return None
