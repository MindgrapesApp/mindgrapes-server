# ABOUTME: Helpers for the reprocess_claims command: selection, tombstone and repoint
# ABOUTME: loading, older-stamp detection, and the extraction cache (#131).
import hashlib
import json
import logging
import secrets
import uuid
from datetime import UTC, datetime
from pathlib import Path

from django.db import transaction

from openbrain.brain.consolidation import CONSOLIDATION_EXTRACTED_BY, UNREVIEWED_SUFFIX
from openbrain.brain.db import brain_cursor, dictfetchall, record_correction
from openbrain.brain.extraction.claims import CLAIM_SYSTEM_PROMPT, DEFAULT_MODEL
from openbrain.brain.services.claim_writer import (
    load_experience_bindings,
    new_accumulator,
    write_claim_for_experience,
)
from openbrain.brain.services.name_matching import _normalize

_logger = logging.getLogger(__name__)

PROMPT_SHA256 = hashlib.sha256(CLAIM_SYSTEM_PROMPT.encode()).hexdigest()


def claim_key(row: dict) -> tuple:
    """Comparable identity of a keyed claim, with the object parts kept apart."""
    return (
        row["subject_survivor"],
        row["predicate"],
        _normalize(row.get("predicate_detail") or ""),
        row.get("object_survivor"),
        _normalize(row.get("object_literal") or ""),
        frozenset(_normalize(n) for n in row.get("object_names") or ()),
    )


def _objects_match(a: tuple, b: tuple) -> bool:
    a_obj, a_lit, a_names = a[3], a[4], a[5]
    b_obj, b_lit, b_names = b[3], b[4], b[5]
    if a_obj is not None and a_obj == b_obj:
        return True
    if a_lit and a_lit == b_lit:
        return True
    return bool((a_lit and a_lit in b_names) or (b_lit and b_lit in a_names))


def matches_tombstone(candidate: dict, tombstones: list[dict]) -> bool:
    cand = claim_key(candidate)
    for tombstone in tombstones:
        key = claim_key(tombstone)
        if cand[:3] == key[:3] and _objects_match(cand, key):
            return True
    return False


def compose_repoints(events: list[dict]) -> dict[str, str]:
    """Fold hard-repoint events, oldest first, so S to T then T to U gives S to U."""
    mapping: dict[str, str] = {}
    for event in sorted(events, key=lambda e: e["created_at"]):
        if event.get("has_surface_form"):
            continue
        source, target = event["from"], event["to"]
        for key, value in mapping.items():
            if value == source:
                mapping[key] = target
        mapping[source] = target
        mapping = {k: v for k, v in mapping.items() if k != v}
    return mapping


def is_older_stamp(stamp: str | None, extra: frozenset[str] = frozenset()) -> bool:
    if stamp is None:
        return False
    if stamp in extra:
        return True
    return "-consolidation-v" in stamp and stamp != CONSOLIDATION_EXTRACTED_BY


def content_sha256(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()


def extraction_record(
    experience_id: str,
    content: str,
    *,
    claims: list[dict] | None = None,
    error: str | None = None,
) -> dict:
    if (claims is None) == (error is None):
        raise ValueError("extraction_record needs exactly one of claims or error")
    record = {
        "experience_id": experience_id,
        "content_sha256": content_sha256(content),
        "prompt_sha256": PROMPT_SHA256,
        "model": DEFAULT_MODEL,
        "extracted_at": datetime.now(UTC).isoformat(),
    }
    if error is not None:
        record["error"] = error
    else:
        record["claims"] = claims
    return record


def validate_cached(
    record: dict, content: str, prompt_sha: str = PROMPT_SHA256
) -> str | None:
    if record.get("error") is not None:
        return "extraction error"
    if record.get("prompt_sha256") != prompt_sha:
        return "prompt changed"
    if record.get("content_sha256") != content_sha256(content):
        return "content changed"
    return None


def load_cache(path) -> dict[str, dict]:
    path = Path(path)
    if not path.exists():
        return {}
    cache: dict[str, dict] = {}
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        current = cache.get(record["experience_id"])
        if (
            record.get("error") is not None
            and current is not None
            and current.get("error") is None
        ):
            continue
        cache[record["experience_id"]] = record
    return cache


def new_run_id(now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    return f"{now.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(2)}"


UNREVIEWED_EXTRACTED_BY = CONSOLIDATION_EXTRACTED_BY + UNREVIEWED_SUFFIX
OLDER_STAMP_PATTERN = "%-consolidation-v%"
REPROCESS_CREATED_BY_PATTERN = "reprocess:%"
MACHINE_RETRACTION_REASONS = [
    "auto-retract: source experience superseded",
    "auto-retract: sole source deleted",
]


class IneligibleIds(ValueError):
    def __init__(self, ids: list[str]):
        self.ids = ids
        super().__init__(f"ineligible experience ids: {', '.join(ids)}")


def _canonical_id(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return value


def parse_ids(value: str) -> list[str]:
    path = Path(value)
    try:
        is_file = path.is_file()
    except OSError:
        is_file = False
    text = path.read_text() if is_file else value
    ids: list[str] = []
    for part in text.replace(",", "\n").splitlines():
        part = part.strip()
        if part:
            ids.append(_canonical_id(part))
    return list(dict.fromkeys(ids))


_SELECT_SQL = """
select e.id::text as id
  from brain.experiences e
 where e.superseded_by is null
   and e.deleted_at is null
   and e.consolidation_status = 'complete'
   and not exists (
     select 1 from brain.correction_events ce
      where ce.target_kind = 'experience'
        and ce.target_id = e.id
        and ce.created_by like %(reprocess)s
   )
   and not exists (
     select 1 from brain.claim_sources cs
       join brain.claims c on c.id = cs.claim_id
      where cs.experience_id = e.id
        and c.polarity <> 'retracted'
        and ((cs.extracted_by like %(older)s and cs.extracted_by <> %(v4)s)
             or cs.extracted_by = any(%(extra)s::text[])) is not true
   )
   and (not %(unreviewed)s or exists (
     select 1 from brain.claim_sources cs
       join brain.claims c on c.id = cs.claim_id
      where cs.experience_id = e.id
        and c.polarity <> 'retracted'
        and cs.extracted_by = %(unreviewed_stamp)s
   ))
   and (%(ids)s::uuid[] is null or e.id = any(%(ids)s::uuid[]))
 order by e.captured_at, e.id
 limit %(limit)s
"""


def select_experiences(
    cursor,
    *,
    ids: list[str] | None = None,
    unreviewed: bool = False,
    older_stamps: frozenset[str] = frozenset(),
    limit: int | None = None,
) -> list[str]:
    """Eligible experience ids by captured_at; raises IneligibleIds for a bad --ids."""
    wanted = None
    if ids is not None:
        wanted = []
        for raw in ids:
            try:
                wanted.append(str(uuid.UUID(raw)))
            except ValueError:
                continue
    cursor.execute(
        _SELECT_SQL,
        {
            "reprocess": REPROCESS_CREATED_BY_PATTERN,
            "older": OLDER_STAMP_PATTERN,
            "v4": CONSOLIDATION_EXTRACTED_BY,
            "extra": sorted(older_stamps),
            "unreviewed": unreviewed,
            "unreviewed_stamp": UNREVIEWED_EXTRACTED_BY,
            "ids": wanted,
            "limit": None if ids is not None else limit,
        },
    )
    selected = [row["id"] for row in dictfetchall(cursor)]
    if ids is not None:
        eligible = set(selected)
        offenders = [i for i in ids if _canonical_id(i) not in eligible]
        if offenders:
            raise IneligibleIds(list(dict.fromkeys(offenders)))
        if limit is not None:
            selected = selected[:limit]
    return selected


_KEY_ENTITIES_SQL = """
select e.id::text as id,
       s.id::text as survivor,
       s.canonical_name,
       s.aliases
  from brain.entities e
  join brain.entities s on s.id = coalesce(e.merged_into, e.id)
 where e.id = any(%s::uuid[])
"""


def key_claims(cursor, rows: list[dict]) -> list[dict]:
    """Hydrate raw claim rows into keyed claims: survivors plus object names."""
    entity_ids = {
        str(row[col])
        for row in rows
        for col in ("subject_id", "object_entity_id")
        if row.get(col) is not None
    }
    entities: dict[str, dict] = {}
    if entity_ids:
        cursor.execute(_KEY_ENTITIES_SQL, [sorted(entity_ids)])
        entities = {e["id"]: e for e in dictfetchall(cursor)}

    def survivor(entity_id):
        if entity_id is None:
            return None
        entity = entities.get(str(entity_id))
        return entity["survivor"] if entity else str(entity_id)

    keyed = []
    for row in rows:
        obj = row.get("object_entity_id")
        names: list[str] = []
        if obj is not None and str(obj) in entities:
            entity = entities[str(obj)]
            names = [entity["canonical_name"], *(entity["aliases"] or [])]
        item = {
            "subject_survivor": survivor(row["subject_id"]),
            "predicate": row["predicate"],
            "predicate_detail": row.get("predicate_detail"),
            "object_survivor": survivor(obj),
            "object_literal": row.get("object_literal"),
            "object_names": names,
        }
        if "claim_id" in row:
            item["claim_id"] = row["claim_id"]
        keyed.append(item)
    return keyed


_TOMBSTONES_SQL = """
with recursive lineage (id) as (
  select %(x)s::uuid
  union
  select e.id
    from brain.experiences e
    join lineage l on e.superseded_by = l.id
)
select c.id::text as claim_id,
       c.subject_id::text as subject_id,
       c.predicate,
       c.predicate_detail,
       c.object_entity_id::text as object_entity_id,
       c.object_literal
  from brain.claims c
  left join lateral (
    select ce.id, ce.reason, ce.created_by
      from brain.correction_events ce
     where ce.target_kind = 'claim'
       and ce.target_id = c.id
       and ce.after->>'polarity' = 'retracted'
     order by ce.created_at desc, ce.id desc
     limit 1
  ) ev on true
 where c.polarity = 'retracted'
   and exists (
     select 1 from brain.claim_sources cs
      where cs.claim_id = c.id
        and cs.experience_id in (select id from lineage)
   )
   and (ev.id is null
        or (coalesce(ev.created_by, '') not like %(reprocess)s
            and coalesce(ev.reason, '') <> all(%(machine)s::text[])))
 order by c.id
"""


def load_tombstones(cursor, experience_id) -> list[dict]:
    """Keyed human-retracted claims sourced on X or its supersede ancestors."""
    cursor.execute(
        _TOMBSTONES_SQL,
        {
            "x": str(experience_id),
            "reprocess": REPROCESS_CREATED_BY_PATTERN,
            "machine": MACHINE_RETRACTION_REASONS,
        },
    )
    return key_claims(cursor, dictfetchall(cursor))


_REPOINTS_SQL = """
select ce.before->>'entity_id' as "from",
       ce.after->>'entity_id' as "to",
       ce.created_at,
       ce.before ? 'surface_form' as has_surface_form
  from brain.correction_events ce
 where ce.target_kind = 'entity'
   and ce.before ? 'entity_id'
   and ce.after ? 'entity_id'
   and (ce.before->>'experience_id' = %(x)s
        or ce.before->'experience_ids' ? %(x)s)
   and not ce.before ? 'surface_form'
   and coalesce(ce.created_by, '') not like %(reprocess)s
 order by ce.created_at, ce.id
"""


def load_repoints(cursor, experience_id) -> dict[str, str]:
    """Human split repoints scoped to X, composed oldest first."""
    cursor.execute(
        _REPOINTS_SQL,
        {"x": str(experience_id), "reprocess": REPROCESS_CREATED_BY_PATTERN},
    )
    return compose_repoints(dictfetchall(cursor))


CUTOVER_REASON = "superseded by v4 reprocess (#131)"
MANIFEST_REASON = "v4 reprocess manifest (#131)"

_LOCK_CLAIMS_SQL = """
select id::text as id, polarity::text as polarity
  from brain.claims
 where id = any(%s::uuid[])
 order by id
   for update
"""

_RETRACT_SQL = """
update brain.claims
   set polarity = 'retracted'
 where id = %s::uuid
   and polarity <> 'retracted'
"""


def _retract_claims_on_cursor(
    cursor, claim_ids: list[str], *, reason: str, created_by: str
) -> list[str]:
    """Retract claims in bulk on the caller's cursor; already-retracted ids are skipped."""
    if not claim_ids:
        return []
    cursor.execute(_LOCK_CLAIMS_SQL, [list(claim_ids)])
    prior = {row["id"]: row["polarity"] for row in dictfetchall(cursor)}
    changed: list[str] = []
    for claim_id in claim_ids:
        polarity = prior.get(claim_id)
        if polarity is None or polarity == "retracted":
            continue
        cursor.execute(_RETRACT_SQL, [claim_id])
        if cursor.rowcount != 1:
            continue
        record_correction(
            cursor,
            target_kind="claim",
            target_id=claim_id,
            before={"polarity": polarity},
            after={"polarity": "retracted"},
            reason=reason,
            created_by=created_by,
        )
        changed.append(claim_id)
    return changed


_LOCK_EXPERIENCE_SQL = """
select content, embedding::text as embedding, superseded_by, deleted_at,
       consolidation_status::text as consolidation_status
  from brain.experiences
 where id = %s::uuid
   for update
"""

_OLDER_CLAIMS_SQL = """
select c.id::text as claim_id,
       c.subject_id::text as subject_id,
       c.predicate,
       c.predicate_detail,
       c.object_entity_id::text as object_entity_id,
       c.object_literal,
       cs.extracted_by,
       exists (
         select 1 from brain.claim_sources o
           join brain.experiences oe on oe.id = o.experience_id
          where o.claim_id = c.id
            and o.experience_id <> %(x)s::uuid
            and oe.superseded_by is null
            and oe.deleted_at is null
       ) as shared
  from brain.claims c
  join brain.claim_sources cs on cs.claim_id = c.id
 where cs.experience_id = %(x)s::uuid
   and c.polarity <> 'retracted'
 order by c.id
"""

_CLAIM_ROWS_SQL = """
select id::text as claim_id,
       subject_id::text as subject_id,
       predicate,
       predicate_detail,
       object_entity_id::text as object_entity_id,
       object_literal
  from brain.claims
 where id = any(%s::uuid[])
"""

_ENTITY_NAMES_SQL = """
select id::text as id, canonical_name
  from brain.entities
 where id = any(%s::uuid[])
"""


def _render_claims(cursor, rows: list[dict]) -> list[dict]:
    """Claims as names: subject, predicate, detail, and object name or literal."""
    ids = {
        str(row[col])
        for row in rows
        for col in ("subject_id", "object_entity_id")
        if row.get(col) is not None
    }
    names: dict[str, str] = {}
    if ids:
        cursor.execute(_ENTITY_NAMES_SQL, [sorted(ids)])
        names = {r["id"]: r["canonical_name"] for r in dictfetchall(cursor)}
    rendered = []
    for row in rows:
        obj = row.get("object_entity_id")
        rendered.append(
            {
                "subject": names.get(str(row["subject_id"])),
                "predicate": row["predicate"],
                "predicate_detail": row.get("predicate_detail"),
                "object": names.get(str(obj)) if obj else row.get("object_literal"),
            }
        )
    return rendered


def _report_entry(experience_id: str, status: str, reason: str | None = None) -> dict:
    return {
        "experience_id": experience_id,
        "status": status,
        "reason": reason,
        "v4_claims": 0,
        "kept": [],
        "kept_by_flag": [],
        "dropped": [],
        "new": [],
        "suppressed": [],
        "shared": [],
        "counters": {},
        "retracted_claim_ids": [],
        "entities_created": [],
    }


def _older_claims(cursor, experience_id: str, older_stamps: frozenset[str]):
    cursor.execute(_OLDER_CLAIMS_SQL, {"x": experience_id})
    rows: dict[str, dict] = {}
    for row in dictfetchall(cursor):
        if is_older_stamp(row["extracted_by"], older_stamps):
            rows.setdefault(row["claim_id"], row)
    return list(rows.values())


def _claim_rows(cursor, claim_ids: list[str]) -> list[dict]:
    if not claim_ids:
        return []
    cursor.execute(_CLAIM_ROWS_SQL, [claim_ids])
    by_id = {row["claim_id"]: row for row in dictfetchall(cursor)}
    return [by_id[claim_id] for claim_id in claim_ids]


def _diff(
    cursor, older: list[dict], v4_rows: list[dict], keep_claim_ids: frozenset[str]
):
    """Class older claims as shared, kept by flag, kept-matching or dropped (in that
    precedence); v4 claims whose key matches no older claim are new."""
    v4_keyed = key_claims(cursor, v4_rows)
    older_keyed = key_claims(cursor, older)
    v4_keys = {claim_key(k) for k in v4_keyed}
    older_keys = {claim_key(k) for k in older_keyed}
    kept, kept_by_flag, shared, dropped = [], [], [], []
    for raw, keyed in zip(older, older_keyed, strict=True):
        if raw["shared"]:
            shared.append(raw)
        elif raw["claim_id"] in keep_claim_ids:
            kept_by_flag.append(raw)
        elif claim_key(keyed) in v4_keys:
            kept.append(raw)
        else:
            dropped.append(raw)
    new = [
        raw
        for raw, keyed in zip(v4_rows, v4_keyed, strict=True)
        if claim_key(keyed) not in older_keys
    ]
    return kept, kept_by_flag, shared, dropped, new


def _reprocess_locked(
    cursor,
    experience_id: str,
    *,
    record: dict,
    review_surface,
    run_id: str,
    dry_run: bool,
    older_stamps: frozenset[str],
    keep_claim_ids: frozenset[str],
) -> dict:
    cursor.execute(_LOCK_EXPERIENCE_SQL, [experience_id])
    rows = dictfetchall(cursor)
    if (
        not rows
        or rows[0]["superseded_by"] is not None
        or rows[0]["deleted_at"] is not None
        or rows[0]["consolidation_status"] != "complete"
    ):
        return _report_entry(experience_id, "skipped", "not eligible")
    row = rows[0]
    if content_sha256(row["content"]) != record.get("content_sha256"):
        return _report_entry(experience_id, "skipped", "content changed")

    bindings = load_experience_bindings(cursor, experience_id)
    tombstones = load_tombstones(cursor, experience_id)
    repoints = load_repoints(cursor, experience_id)
    older = _older_claims(cursor, experience_id, older_stamps)

    suppressed: list[dict] = []

    def skip_claim(candidate: dict) -> bool:
        if matches_tombstone(key_claims(cursor, [candidate])[0], tombstones):
            suppressed.append(candidate)
            return True
        return False

    acc = new_accumulator()
    v4_ids: list[str] = []
    for claim in record["claims"]:
        claim_id = write_claim_for_experience(
            cursor,
            experience_id,
            row["embedding"],
            claim,
            CONSOLIDATION_EXTRACTED_BY,
            acc,
            bindings,
            review_surface,
            repoints=repoints,
            skip_claim=skip_claim,
        )
        if claim_id is not None:
            v4_ids.append(claim_id)

    kept, kept_by_flag, shared, dropped, new = _diff(
        cursor, older, _claim_rows(cursor, v4_ids), keep_claim_ids
    )

    sole = [raw["claim_id"] for raw in older if not raw["shared"]]
    honored = [claim_id for claim_id in sole if claim_id in keep_claim_ids]
    created_by = f"reprocess:{run_id}"
    retracted = _retract_claims_on_cursor(
        cursor,
        [claim_id for claim_id in sole if claim_id not in keep_claim_ids],
        reason=CUTOVER_REASON,
        created_by=created_by,
    )
    record_correction(
        cursor,
        target_kind="experience",
        target_id=experience_id,
        before={"older_claim_ids": [raw["claim_id"] for raw in older]},
        after={
            "v4_claim_ids": v4_ids,
            "retracted_claim_ids": retracted,
            "kept_claim_ids": honored,
            "entities_created": acc["entities_created"],
            "disambiguation_tokens": acc["disambiguation_tokens"],
        },
        reason=MANIFEST_REASON,
        created_by=created_by,
    )

    entry = _report_entry(experience_id, "previewed" if dry_run else "applied")
    entry.update(
        v4_claims=len(v4_ids),
        kept=_render_claims(cursor, kept),
        kept_by_flag=_render_claims(cursor, kept_by_flag),
        dropped=_render_claims(cursor, dropped),
        new=_render_claims(cursor, new),
        suppressed=_render_claims(cursor, suppressed),
        shared=_render_claims(cursor, shared),
        counters={k: v for k, v in acc.items() if not isinstance(v, list)},
        retracted_claim_ids=retracted,
        entities_created=list(acc["entities_created"]),
    )
    if dry_run:
        transaction.set_rollback(True)
    return entry


def reprocess_experience(
    experience_id: str,
    *,
    record: dict,
    review_surface,
    run_id: str,
    dry_run: bool,
    older_stamps: frozenset[str] = frozenset(),
    keep_claim_ids: frozenset[str] = frozenset(),
) -> dict:
    """Replay one cached extraction in its own transaction: cut over, or preview."""
    if validate_cached(record, "") == "extraction error":
        # Only the error half of validate_cached applies here; the content hash is
        # re-checked under the row lock, and the prompt check belongs to the caller.
        return _report_entry(experience_id, "skipped", "extraction error")
    try:
        with transaction.atomic(), brain_cursor() as cursor:
            return _reprocess_locked(
                cursor,
                experience_id,
                record=record,
                review_surface=review_surface,
                run_id=run_id,
                dry_run=dry_run,
                older_stamps=older_stamps,
                keep_claim_ids=keep_claim_ids,
            )
    except Exception as err:  # noqa: BLE001 — one experience must not stop the run.
        _logger.warning(
            "reprocess: %s write failed (%s)", experience_id, type(err).__name__
        )
        return _report_entry(
            experience_id, "skipped", f"write failed: {type(err).__name__}"
        )
