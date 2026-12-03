# ABOUTME: Unit tests for the reprocess_claims pure helpers: tombstone keys, repoint
# ABOUTME: composition, older-stamp detection, and the extraction cache (#131).
import json
import re
from datetime import UTC, datetime

import pytest

from openbrain.brain.consolidation import CONSOLIDATION_EXTRACTED_BY
from openbrain.brain.services import reprocess


def keyed(
    subject="s1",
    predicate="works_at",
    detail=None,
    obj=None,
    literal=None,
    names=frozenset(),
):
    return {
        "subject_survivor": subject,
        "predicate": predicate,
        "predicate_detail": detail,
        "object_survivor": obj,
        "object_literal": literal,
        "object_names": frozenset(names),
    }


def hit(candidate, tombstone):
    return reprocess.matches_tombstone(candidate, [tombstone])


def test_same_survivor_subject_and_object_match():
    a = keyed(obj="o1")
    assert hit(a, keyed(obj="o1"))
    assert reprocess.claim_key(a) == reprocess.claim_key(keyed(obj="o1"))


def test_different_subject_or_object_or_predicate_do_not_match():
    base = keyed(obj="o1")
    assert not hit(base, keyed(subject="s2", obj="o1"))
    assert not hit(base, keyed(obj="o2"))
    assert not hit(base, keyed(predicate="lives_in", obj="o1"))


def test_null_detail_equals_empty_and_detail_is_normalized():
    assert hit(keyed(detail=None, obj="o1"), keyed(detail="", obj="o1"))
    assert hit(keyed(detail="Full-Time", obj="o1"), keyed(detail="full time", obj="o1"))
    assert not hit(
        keyed(detail="part time", obj="o1"), keyed(detail="full time", obj="o1")
    )


def test_literal_against_literal_after_normalize():
    assert hit(keyed(literal="Rock-Climbing"), keyed(literal="rock climbing"))
    assert not hit(keyed(literal="rock climbing"), keyed(literal="bouldering"))


def test_literal_against_entity_name_or_alias_both_directions():
    entity = keyed(obj="o1", names={"rock climbing", "bouldering"})
    for text in ("Rock Climbing", "BOULDERING"):
        literal = keyed(literal=text)
        assert hit(literal, entity)
        assert hit(entity, literal)
    assert not hit(keyed(literal="knitting"), entity)
    assert not hit(entity, keyed(literal="knitting"))


def test_empty_literal_never_matches_entity_without_names():
    assert not hit(keyed(literal=""), keyed(obj="o1"))
    assert not hit(keyed(obj="o1"), keyed(literal=""))


def test_no_tombstones_no_match():
    assert not reprocess.matches_tombstone(keyed(obj="o1"), [])


def ev(frm, to, at, surface=False):
    return {"from": frm, "to": to, "created_at": at, "has_surface_form": surface}


def test_compose_repoints_chain():
    events = [ev("S", "T", 1), ev("T", "U", 2)]
    assert reprocess.compose_repoints(events) == {"S": "U", "T": "U"}


def test_compose_repoints_single_hop():
    assert reprocess.compose_repoints([ev("S", "T", 1)]) == {"S": "T"}


def test_compose_repoints_ignores_surface_form_events():
    events = [ev("S", "T", 1, surface=True), ev("A", "B", 2)]
    assert reprocess.compose_repoints(events) == {"A": "B"}


def test_compose_repoints_sorts_by_created_at():
    ordered = [ev("S", "T", 1), ev("T", "U", 2)]
    assert reprocess.compose_repoints(list(reversed(ordered))) == (
        reprocess.compose_repoints(ordered)
    )


def test_compose_repoints_drops_round_trip():
    assert reprocess.compose_repoints([ev("S", "T", 1), ev("T", "S", 2)]) == {"T": "S"}


def test_is_older_stamp_consolidation_versions():
    base = "anthropic/claude-haiku-4.5-consolidation-v"
    assert reprocess.is_older_stamp(base + "1")
    assert reprocess.is_older_stamp(base + "3")
    assert reprocess.is_older_stamp(CONSOLIDATION_EXTRACTED_BY + "-unreviewed")


def test_is_older_stamp_exact_current_seed_and_none_are_not_older():
    assert not reprocess.is_older_stamp(CONSOLIDATION_EXTRACTED_BY)
    assert not reprocess.is_older_stamp("seed:week-in-the-life")
    assert not reprocess.is_older_stamp(None)


def test_is_older_stamp_migration_stamps_only_with_extras():
    for stamp in (
        "anthropic/claude-haiku-4.5-migration-v1",
        "gpt-4o-mini-migration-v1",
        "gpt-4o-mini",
    ):
        assert not reprocess.is_older_stamp(stamp)
        assert reprocess.is_older_stamp(stamp, frozenset({stamp}))


def test_content_sha256_is_stable_hex():
    assert reprocess.content_sha256("hi") == reprocess.content_sha256("hi")
    assert reprocess.content_sha256("hi") != reprocess.content_sha256("ho")
    assert re.fullmatch(r"[0-9a-f]{64}", reprocess.content_sha256("hi"))


def test_extraction_record_fields():
    rec = reprocess.extraction_record("e1", "body", claims=[{"predicate": "p"}])
    assert rec["experience_id"] == "e1"
    assert rec["content_sha256"] == reprocess.content_sha256("body")
    assert rec["prompt_sha256"] == reprocess.PROMPT_SHA256
    assert rec["claims"] == [{"predicate": "p"}]
    assert "error" not in rec
    assert rec["model"] and rec["extracted_at"]
    err = reprocess.extraction_record("e1", "body", error="boom")
    assert err["error"] == "boom" and "claims" not in err


def test_validate_cached_usable_record():
    rec = reprocess.extraction_record("e1", "body", claims=[])
    assert reprocess.validate_cached(rec, "body") is None


def test_validate_cached_content_changed():
    rec = reprocess.extraction_record("e1", "body", claims=[])
    assert reprocess.validate_cached(rec, "edited") == "content changed"


def test_validate_cached_prompt_changed():
    rec = reprocess.extraction_record("e1", "body", claims=[])
    assert (
        reprocess.validate_cached(rec, "body", prompt_sha="other") == "prompt changed"
    )


def test_validate_cached_error_record():
    rec = reprocess.extraction_record("e1", "body", error="boom")
    assert reprocess.validate_cached(rec, "body") == "extraction error"
    assert reprocess.validate_cached(rec, "edited") == "extraction error"


def test_load_cache_last_good_record_wins(tmp_path):
    path = tmp_path / "cache.jsonl"
    good1 = reprocess.extraction_record("e1", "a", claims=[{"n": 1}])
    good2 = reprocess.extraction_record("e1", "a", claims=[{"n": 2}])
    bad = reprocess.extraction_record("e1", "a", error="boom")
    only_bad1 = reprocess.extraction_record("e2", "b", error="first")
    only_bad2 = reprocess.extraction_record("e2", "b", error="second")
    lines = [good1, good2, bad, only_bad1, only_bad2]
    path.write_text("\n".join(json.dumps(r) for r in lines) + "\n\n")
    cache = reprocess.load_cache(path)
    assert cache["e1"]["claims"] == [{"n": 2}]
    assert cache["e2"]["error"] == "second"


def test_load_cache_missing_file_is_empty(tmp_path):
    assert reprocess.load_cache(tmp_path / "nope.jsonl") == {}


def test_run_id_format():
    assert re.fullmatch(r"\d{8}T\d{6}Z-[0-9a-f]{4}", reprocess.new_run_id())
    fixed = datetime(2026, 12, 3, 4, 5, 6, tzinfo=UTC)
    assert reprocess.new_run_id(fixed).startswith("20261203T040506Z-")


def test_load_cache_skips_torn_line(tmp_path):
    path = tmp_path / "cache.jsonl"
    good = reprocess.extraction_record("e1", "a", claims=[])
    path.write_text(json.dumps(good) + '\n{"experience_id": "e2", "cla')
    assert list(reprocess.load_cache(path)) == ["e1"]


def test_empty_error_string_counts_as_error(tmp_path):
    rec = reprocess.extraction_record("e1", "body", error="")
    assert reprocess.validate_cached(rec, "body") == "extraction error"
    path = tmp_path / "cache.jsonl"
    good = reprocess.extraction_record("e1", "body", claims=[])
    path.write_text(json.dumps(good) + "\n" + json.dumps(rec) + "\n")
    assert "error" not in reprocess.load_cache(path)["e1"]


def test_extraction_record_requires_exactly_one_of_claims_and_error():
    with pytest.raises(ValueError):
        reprocess.extraction_record("e1", "body", claims=[], error="boom")
    with pytest.raises(ValueError):
        reprocess.extraction_record("e1", "body")


def test_claim_key_normalizes_raw_object_names():
    entity = keyed(obj="o1", names={"Dana  SMITH"})
    assert hit(keyed(literal="dana smith"), entity)
    assert hit(entity, keyed(literal="dana smith"))
