# ABOUTME: Integration test running reprocess_claims end to end with the real spaCy review.
# ABOUTME: Skips when spaCy is absent; runs in the consolidation (worker) container (#131).
import json
import uuid
from io import StringIO

import pytest

pytest.importorskip("spacy", reason="spaCy is only installed in the worker image")

from django.core.management import call_command  # noqa: E402
from django.db import connection  # noqa: E402

from openbrain.brain.consolidation import CONSOLIDATION_EXTRACTED_BY  # noqa: E402
from openbrain.brain.services.reprocess import extraction_record  # noqa: E402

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
