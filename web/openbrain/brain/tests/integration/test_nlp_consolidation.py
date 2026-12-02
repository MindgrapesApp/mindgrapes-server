# ABOUTME: Integration test wiring the real spaCy reviewer into consolidation.
# ABOUTME: Skips when spaCy is absent; runs in the consolidation (worker) container.
import uuid

import pytest

pytest.importorskip("spacy", reason="spaCy is only installed in the worker image")

from django.conf import settings  # noqa: E402
from django.db import connection  # noqa: E402

from openbrain.brain.consolidation import handle_notification  # noqa: E402
from openbrain.brain.nlp.pipeline import load_pipeline, make_reviewer  # noqa: E402

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("brain_write_txn")]

_VEC = "[" + ",".join(["0.05"] * 1536) + "]"
_CONTENT = "Need to reconnect with Dana at Acme after the process concludes."
_CLAIMS = {
    "claims": [
        {
            "subject": "reconnect with Dana",
            "subject_kind": "person",
            "predicate": "works_at",
            "predicate_detail": None,
            "object": "Acme",
            "object_kind": "org",
            "support_kind": "verbatim",
            "confidence": 0.9,
        }
    ]
}


def test_reconnect_phrase_binds_claim_to_repaired_person():
    eid = str(uuid.uuid4())
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.experiences "
            "(id, content, embedding, consolidation_status, consolidation_attempts) "
            "values (%s::uuid, %s, %s::vector, 'in_progress', 1)",
            [eid, _CONTENT, _VEC],
        )
    nlp = load_pipeline(settings.SPACY_MODEL, [])

    outcome = handle_notification(
        eid,
        extract=lambda **_k: _CLAIMS,
        review=lambda content: make_reviewer(nlp, content),
    )

    assert outcome["status"] == "complete"
    assert outcome["surfaces_repaired"] == 1
    with connection.cursor() as cur:
        cur.execute(
            "select count(*) from brain.entities where canonical_name = %s",
            ["reconnect with Dana"],
        )
        junk = cur.fetchone()[0]
        cur.execute(
            "select e.canonical_name from brain.claims c "
            "join brain.entities e on e.id = c.subject_id "
            "join brain.claim_sources cs on cs.claim_id = c.id "
            "where cs.experience_id = %s::uuid",
            [eid],
        )
        subjects = cur.fetchall()
    assert junk == 0
    assert subjects == [("Dana",)]
