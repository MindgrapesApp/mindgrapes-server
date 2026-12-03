# ABOUTME: Helpers for the reprocess_claims command: tombstone keys, repoint composition,
# ABOUTME: older-stamp detection, and the extraction cache (#131).
import hashlib
import json
import secrets
from datetime import UTC, datetime
from pathlib import Path

from openbrain.brain.consolidation import CONSOLIDATION_EXTRACTED_BY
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
