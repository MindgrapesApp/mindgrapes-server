# ABOUTME: Integration test running reprocess_claims end to end with the real spaCy review.
# ABOUTME: Skips when spaCy is absent; runs in the consolidation (worker) container (#131).
import json
import uuid
from io import StringIO

import pytest

pytest.importorskip("spacy", reason="spaCy is only installed in the worker image")

from django.core.management import call_command  # noqa: E402
from django.core.management.base import CommandError  # noqa: E402
from django.db import connection  # noqa: E402
from django.test import override_settings  # noqa: E402

from openbrain.brain.consolidation import CONSOLIDATION_EXTRACTED_BY  # noqa: E402
from openbrain.brain.services.reprocess import (  # noqa: E402
    extraction_record,
    load_cache,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("brain_write_txn")]

V3 = "anthropic/claude-haiku-4.5-consolidation-v3"
_CONTENT = "Need to reconnect with Dana at Acme after the process concludes."
_CLAIM = {
    "subject": "reconnect with Dana",
    "subject_kind": "person",
    "predicate": "works_at",
    "predicate_detail": None,
    "object": "Acme",
    "object_kind": "org",
    "support_kind": "verbatim",
    "confidence": 0.9,
}


def _seed():
    exp = str(uuid.uuid4())
    junk = str(uuid.uuid4())
    older = str(uuid.uuid4())
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.experiences (id, content, consolidation_status) "
            "values (%s::uuid, %s, 'complete')",
            [exp, _CONTENT],
        )
        cur.execute(
            "insert into brain.entities (id, kind, canonical_name, aliases) "
            "values (%s::uuid, 'person', %s, array[%s]::text[])",
            [junk, _CLAIM["subject"], _CLAIM["subject"]],
        )
        cur.execute(
            "insert into brain.claims (id, subject_id, predicate, object_literal) "
            "values (%s::uuid, %s::uuid, 'works_at', 'Acme')",
            [older, junk],
        )
        cur.execute(
            "insert into brain.claim_sources "
            "(claim_id, experience_id, support_kind, extracted_by) "
            "values (%s::uuid, %s::uuid, 'verbatim', %s)",
            [older, exp, V3],
        )
    return exp, junk, older


def _cache_file(tmp_path, exp):
    cache = tmp_path / "extractions.jsonl"
    cache.write_text(
        json.dumps(extraction_record(exp, _CONTENT, claims=[_CLAIM])) + "\n"
    )
    return cache


def _replay(tmp_path, exp, *extra, stdout=None):
    report = tmp_path / "report.jsonl"
    call_command(
        "reprocess_claims",
        "--skip-boot-gate",
        "--extractions",
        str(_cache_file(tmp_path, exp)),
        "--report",
        str(report),
        "--ids",
        exp,
        *extra,
        stdout=stdout or StringIO(),
        stderr=StringIO(),
    )
    lines = [json.loads(line) for line in report.read_text().splitlines()]
    return lines[0], lines[-1]["summary"]


def _polarity(claim_id):
    with connection.cursor() as cur:
        cur.execute(
            "select polarity::text from brain.claims where id = %s::uuid", [claim_id]
        )
        return cur.fetchone()[0]


def _v4_sources(experience_id):
    with connection.cursor() as cur:
        cur.execute(
            "select count(*) from brain.claim_sources "
            "where experience_id = %s::uuid and extracted_by = %s",
            [experience_id, CONSOLIDATION_EXTRACTED_BY],
        )
        return cur.fetchone()[0]


def test_reprocess_rebinds_reconnect_phrase_to_dana(tmp_path):
    exp, junk, older = _seed()
    cache = tmp_path / "extractions.jsonl"
    cache.write_text(
        json.dumps(extraction_record(exp, _CONTENT, claims=[_CLAIM])) + "\n"
    )
    report = tmp_path / "report.jsonl"
    out = StringIO()

    call_command(
        "reprocess_claims",
        "--skip-boot-gate",
        "--extractions",
        str(cache),
        "--report",
        str(report),
        "--ids",
        exp,
        "--apply",
        stdout=out,
        stderr=StringIO(),
    )

    lines = [json.loads(line) for line in report.read_text().splitlines()]
    entry, summary = lines[0], lines[-1]["summary"]
    assert entry["status"] == "applied"
    with connection.cursor() as cur:
        cur.execute(
            "select e.canonical_name, cs.extracted_by from brain.claims c "
            "join brain.entities e on e.id = c.subject_id "
            "join brain.claim_sources cs on cs.claim_id = c.id "
            "where cs.experience_id = %s::uuid and c.polarity <> 'retracted'",
            [exp],
        )
        live = cur.fetchall()
        cur.execute(
            "select polarity::text from brain.claims where id = %s::uuid", [older]
        )
        older_polarity = cur.fetchone()[0]
    assert live == [("Dana", CONSOLIDATION_EXTRACTED_BY)]
    assert older_polarity == "retracted"
    assert [j["entity_id"] for j in summary["junk_candidates"]] == [junk]
    assert summary["run_id"] in out.getvalue()
    assert str(report) in out.getvalue()
    assert "reconnect with Dana" not in out.getvalue()


def test_replay_without_apply_is_a_dry_run(tmp_path):
    exp, _junk, older = _seed()

    entry, summary = _replay(tmp_path, exp)

    assert summary["dry_run"] is True
    assert entry["status"] == "previewed"
    assert _polarity(older) == "asserted"
    assert _v4_sources(exp) == 0


def test_keep_claims_ids_are_canonicalised(tmp_path):
    exp, _junk, older = _seed()
    keep = tmp_path / "keep.txt"
    keep.write_text(older.upper() + "\n")

    entry, _summary = _replay(tmp_path, exp, "--keep-claims", str(keep), "--apply")

    assert entry["status"] == "applied"
    assert _polarity(older) == "asserted"


def test_ineligible_ids_are_named(tmp_path):
    stray = str(uuid.uuid4())
    report = tmp_path / "report.jsonl"
    with pytest.raises(CommandError, match=stray):
        call_command(
            "reprocess_claims",
            "--skip-boot-gate",
            "--extractions",
            str(_cache_file(tmp_path, stray)),
            "--report",
            str(report),
            "--ids",
            stray,
            stdout=StringIO(),
            stderr=StringIO(),
        )
    assert not report.exists()


@override_settings(SPACY_MODEL="en_core_web_nonexistent")
def test_missing_model_exits_before_any_write(tmp_path):
    exp, _junk, older = _seed()
    report = tmp_path / "report.jsonl"
    err = StringIO()
    with pytest.raises(SystemExit) as exc:
        call_command(
            "reprocess_claims",
            "--skip-boot-gate",
            "--extractions",
            str(_cache_file(tmp_path, exp)),
            "--report",
            str(report),
            "--ids",
            exp,
            "--apply",
            stdout=StringIO(),
            stderr=err,
        )
    assert exc.value.code == 1
    assert "en_core_web_nonexistent" in err.getvalue()
    assert not report.exists()
    assert _polarity(older) == "asserted"


@override_settings(OPENROUTER_API_KEY="itest-key")
def test_extract_to_writes_one_record_per_selected_id(tmp_path, monkeypatch):
    exp, _junk, _older = _seed()
    calls = []

    def extract(*, experience_id, content, captured_at):
        calls.append(experience_id)
        return {"claims": [_CLAIM]}

    monkeypatch.setattr(
        "openbrain.brain.management.commands.reprocess_claims."
        "default_consolidation_extractor",
        extract,
    )
    path = tmp_path / "extractions.jsonl"
    out = StringIO()

    call_command(
        "reprocess_claims",
        "--skip-boot-gate",
        "--extract-to",
        str(path),
        "--ids",
        exp,
        stdout=out,
        stderr=StringIO(),
    )

    assert calls == [exp]
    assert load_cache(path)[exp]["claims"] == [_CLAIM]
    assert "extracted=1" in out.getvalue()
