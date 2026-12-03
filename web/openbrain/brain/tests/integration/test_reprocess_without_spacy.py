# ABOUTME: Integration tests for reprocess_claims startup: argument checks and no spaCy.
# ABOUTME: Runs in the web container, which deliberately has no spaCy installed (#131).
import importlib.util
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import override_settings

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        importlib.util.find_spec("spacy") is not None,
        reason="only meaningful where spaCy is absent",
    ),
]


def _cache_file(tmp_path):
    path = tmp_path / "extractions.jsonl"
    path.write_text("")
    return path


def _counts():
    with connection.cursor() as cur:
        cur.execute(
            "select (select count(*) from brain.claims), "
            "(select count(*) from brain.correction_events)"
        )
        return cur.fetchone()


def test_apply_exits_cleanly_when_spacy_is_missing(tmp_path, brain_db):
    report = tmp_path / "report.jsonl"
    before = _counts()
    err = StringIO()
    with pytest.raises(SystemExit) as exc:
        call_command(
            "reprocess_claims",
            "--skip-boot-gate",
            "--extractions",
            str(_cache_file(tmp_path)),
            "--report",
            str(report),
            "--apply",
            stdout=StringIO(),
            stderr=err,
        )
    assert exc.value.code == 1
    assert "[nlp] FATAL" in err.getvalue()
    assert _counts() == before
    assert not report.exists()


def test_extract_to_also_needs_spacy(tmp_path):
    out = tmp_path / "extractions.jsonl"
    err = StringIO()
    with (
        override_settings(OPENROUTER_API_KEY="itest-key"),
        pytest.raises(SystemExit) as exc,
    ):
        call_command(
            "reprocess_claims",
            "--skip-boot-gate",
            "--extract-to",
            str(out),
            stdout=StringIO(),
            stderr=err,
        )
    assert exc.value.code == 1
    assert "[nlp] FATAL" in err.getvalue()
    assert not out.exists()


def test_command_requires_report_and_readable_cache(tmp_path):
    with pytest.raises(CommandError, match="--report"):
        call_command(
            "reprocess_claims", "--extractions", str(_cache_file(tmp_path)), "--apply"
        )
    with pytest.raises(CommandError, match="not a readable file"):
        call_command(
            "reprocess_claims",
            "--extractions",
            str(tmp_path / "missing.jsonl"),
            "--report",
            str(tmp_path / "report.jsonl"),
        )


def test_command_refuses_an_existing_report(tmp_path):
    report = tmp_path / "report.jsonl"
    report.write_text("earlier run\n")
    with pytest.raises(CommandError, match="report file exists"):
        call_command(
            "reprocess_claims",
            "--extractions",
            str(_cache_file(tmp_path)),
            "--report",
            str(report),
        )
    assert report.read_text() == "earlier run\n"


def test_command_requires_exactly_one_mode(tmp_path):
    with pytest.raises(CommandError, match="exactly one of"):
        call_command("reprocess_claims", "--report", str(tmp_path / "r.jsonl"))
    with pytest.raises(CommandError, match="exactly one of"):
        call_command(
            "reprocess_claims",
            "--extract-to",
            str(tmp_path / "x.jsonl"),
            "--extractions",
            str(_cache_file(tmp_path)),
        )


def test_apply_requires_extractions(tmp_path):
    with pytest.raises(CommandError, match="--apply requires --extractions"):
        call_command(
            "reprocess_claims", "--extract-to", str(tmp_path / "x.jsonl"), "--apply"
        )


def test_keep_claims_must_be_a_file(tmp_path):
    with pytest.raises(CommandError, match="--keep-claims"):
        call_command(
            "reprocess_claims",
            "--extractions",
            str(_cache_file(tmp_path)),
            "--report",
            str(tmp_path / "report.jsonl"),
            "--keep-claims",
            str(tmp_path / "missing.txt"),
        )


def test_empty_ids_are_refused(tmp_path):
    with pytest.raises(CommandError, match="--ids"):
        call_command(
            "reprocess_claims",
            "--extractions",
            str(_cache_file(tmp_path)),
            "--report",
            str(tmp_path / "report.jsonl"),
            "--ids",
            " , ",
        )


def test_extract_to_requires_api_key(tmp_path):
    out = tmp_path / "extractions.jsonl"
    err = StringIO()
    with (
        override_settings(OPENROUTER_API_KEY=""),
        pytest.raises(SystemExit) as exc,
    ):
        call_command(
            "reprocess_claims",
            "--skip-boot-gate",
            "--extract-to",
            str(out),
            stdout=StringIO(),
            stderr=err,
        )
    assert exc.value.code == 1
    assert "OPENROUTER_API_KEY" in err.getvalue()
    assert "[nlp] FATAL" not in err.getvalue()
    assert not out.exists()


def test_keep_claims_rejects_malformed_ids(tmp_path):
    keep = tmp_path / "keep.txt"
    keep.write_text("0b6f4c1e-5d0a-4a7e-9c55-1f2d3e4a5b6c\nnot-a-uuid\n")
    with pytest.raises(CommandError, match="not-a-uuid"):
        call_command(
            "reprocess_claims",
            "--extractions",
            str(_cache_file(tmp_path)),
            "--report",
            str(tmp_path / "report.jsonl"),
            "--keep-claims",
            str(keep),
        )
