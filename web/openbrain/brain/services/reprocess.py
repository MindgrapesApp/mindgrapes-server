# ABOUTME: Helpers for the reprocess_claims command: selection, tombstone and repoint
# ABOUTME: loading, older-stamp detection, and the extraction cache (#131).
import hashlib
import json
import secrets
import uuid
from datetime import UTC, datetime
from pathlib import Path

from openbrain.brain.consolidation import CONSOLIDATION_EXTRACTED_BY, UNREVIEWED_SUFFIX
from openbrain.brain.db import dictfetchall
from openbrain.brain.extraction.claims import CLAIM_SYSTEM_PROMPT, DEFAULT_MODEL
from openbrain.brain.services.name_matching import _normalize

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
