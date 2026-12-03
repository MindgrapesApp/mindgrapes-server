# ABOUTME: Integration test wiring the real spaCy reviewer into consolidation.
# ABOUTME: Skips when spaCy is absent; runs in the consolidation (worker) container.
import uuid

import pytest

pytest.importorskip("spacy", reason="spaCy is only installed in the worker image")

from django.conf import settings  # noqa: E402
from django.db import connection  # noqa: E402

from openbrain.brain.consolidation import handle_notification  # noqa: E402
from openbrain.brain.nlp.pipeline import (  # noqa: E402
    KnownNames,
    db_reviewer,
    load_pipeline,
    make_reviewer,
)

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


def _junk_count():
    with connection.cursor() as cur:
        cur.execute(
            "select count(*) from brain.entities where canonical_name = %s",
            ["reconnect with Dana"],
        )
        return cur.fetchone()[0]


def test_reconnect_phrase_binds_claim_to_repaired_person():
    eid = str(uuid.uuid4())
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.experiences "
            "(id, content, embedding, consolidation_status, consolidation_attempts) "
            "values (%s::uuid, %s, %s::vector, 'in_progress', 1)",
            [eid, _CONTENT, _VEC],
        )
    nlp = load_pipeline(settings.SPACY_MODEL)
    junk_before = _junk_count()

    outcome = handle_notification(
        eid,
        extract=lambda **_k: _CLAIMS,
        review=lambda content: make_reviewer(nlp, content),
    )

    assert outcome["status"] == "complete"
    assert outcome["surfaces_repaired"] == 1
    assert outcome["open_loops_detected"] == 1
    assert outcome["spacy_ms"] >= 0
    junk = _junk_count() - junk_before
    with connection.cursor() as cur:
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


def test_lowercase_org_surface_binds_to_the_seeded_entity():
    eid = str(uuid.uuid4())
    org_id = str(uuid.uuid4())
    content = "Spoke with Dana at zorblax industries about the contract."
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.entities (id, kind, canonical_name) "
            "values (%s::uuid, 'org', 'Zorblax Industries')",
            [org_id],
        )
        cur.execute(
            "insert into brain.experiences "
            "(id, content, embedding, consolidation_status, consolidation_attempts) "
            "values (%s::uuid, %s, %s::vector, 'in_progress', 1)",
            [eid, content, _VEC],
        )
    nlp = load_pipeline(settings.SPACY_MODEL)
    claims = {
        "claims": [
            _CLAIMS["claims"][0] | {"subject": "Dana", "object": "zorblax industries"}
        ]
    }

    outcome = handle_notification(
        eid,
        extract=lambda **_k: claims,
        review=db_reviewer(nlp, KnownNames(nlp, []), connection.cursor),
    )

    assert outcome["status"] == "complete"
    with connection.cursor() as cur:
        cur.execute(
            "select c.object_entity_id::text from brain.claims c "
            "join brain.claim_sources cs on cs.claim_id = c.id "
            "where cs.experience_id = %s::uuid",
            [eid],
        )
        object_ids = [r[0] for r in cur.fetchall()]
        cur.execute(
            "select count(*) from brain.entities "
            "where kind = 'org' and lower(canonical_name) = 'zorblax industries'"
        )
        minted = cur.fetchone()[0]
    assert object_ids == [org_id]
    assert minted == 1
