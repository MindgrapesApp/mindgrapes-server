# ABOUTME: Integration tests for the claim writer's repoint and skip hooks (#131).
# ABOUTME: Run against the real brain.* schema inside a rolled-back transaction.

import uuid

import pytest
from django.db import connection

from openbrain.brain.services.claim_writer import (
    new_accumulator,
    write_claim_for_experience,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("brain_write_txn")]

EXTRACTED_BY = "itest-reprocess"


def _scalar(sql, params=None):
    with connection.cursor() as cur:
        cur.execute(sql, params or [])
        return cur.fetchone()[0]


def _seed_experience():
    eid = str(uuid.uuid4())
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.experiences (id, content, owner, visibility) "
            "values (%s::uuid, %s, %s, %s::brain.visibility)",
            [eid, "reprocess hook seed", "itest", "private"],
        )
    return eid


def _seed_entity(canonical_name, kind="person"):
    eid = str(uuid.uuid4())
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.entities (id, kind, canonical_name, aliases) "
            "values (%s::uuid, %s::brain.entity_kind, %s, array[%s]::text[])",
            [eid, kind, canonical_name, canonical_name],
        )
    return eid


def _seed_mention(experience_id, entity_id, surface):
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.mentions "
            "(experience_id, entity_id, surface_form, field) "
            "values (%s::uuid, %s::uuid, %s, 'people')",
            [experience_id, entity_id, surface],
        )


def _claim(subject, subject_kind, obj, object_kind):
    return {
        "subject": subject,
        "subject_kind": subject_kind,
        "predicate": "works_at",
        "predicate_detail": None,
        "object": obj,
        "object_kind": object_kind,
        "support_kind": "verbatim",
        "confidence": 0.9,
    }


def _claim_count():
    return _scalar("select count(*) from brain.claims")


def _write(exp, claim, bindings=None, **hooks):
    acc = new_accumulator()
    with connection.cursor() as cur:
        result = write_claim_for_experience(
            cur, exp, None, claim, EXTRACTED_BY, acc, bindings, **hooks
        )
    return result, acc


def test_skip_claim_suppresses_insert():
    exp = _seed_experience()
    before = _claim_count()

    result, acc = _write(
        exp,
        _claim("Qwxplorb Ninefold", "person", "Qwxplorb Holdings", "org"),
        skip_claim=lambda key: True,
    )

    assert result is None
    assert _claim_count() == before
    assert acc["claims_suppressed"] == 1
    assert acc["claims_inserted"] == 0


def test_skip_claim_receives_final_key():
    exp = _seed_experience()
    seen = []

    _write(
        exp,
        _claim("Qwxplorb Ninefold", "person", "Qwxplorb Holdings", "org"),
        skip_claim=lambda key: seen.append(key) or True,
    )

    assert set(seen[0]) == {
        "subject_id",
        "predicate",
        "predicate_detail",
        "object_entity_id",
        "object_literal",
    }
    assert seen[0]["predicate"] == "works_at"


def test_unsuppressed_claim_returns_id():
    exp = _seed_experience()

    result, acc = _write(
        exp,
        _claim("Qwxplorb Ninefold", "person", "Qwxplorb Holdings", "org"),
        skip_claim=lambda key: False,
    )

    assert result is not None
    assert _scalar("select count(*) from brain.claims where id=%s::uuid", [result]) == 1
    assert acc["claims_suppressed"] == 0


def test_repoints_map_bound_subject():
    exp = _seed_experience()
    s = _seed_entity("Qwxplorb Subject")
    t = _seed_entity("Qwxplorb Target")
    _seed_mention(exp, s, "Qwxplorb Subject")
    bindings = {("person", "qwxplorb subject"): s}

    result, _ = _write(
        exp,
        _claim("Qwxplorb Subject", "person", "Qwxplorb Holdings", "org"),
        bindings,
        repoints={s: t},
    )

    assert (
        _scalar("select subject_id::text from brain.claims where id=%s::uuid", [result])
        == t
    )


def test_repoints_map_bound_object():
    exp = _seed_experience()
    s = _seed_entity("Qwxplorb Subject")
    o = _seed_entity("Qwxplorb Object", kind="org")
    t = _seed_entity("Qwxplorb Target", kind="org")
    bindings = {
        ("person", "qwxplorb subject"): s,
        ("org", "qwxplorb object"): o,
    }

    result, _ = _write(
        exp,
        _claim("Qwxplorb Subject", "person", "Qwxplorb Object", "org"),
        bindings,
        repoints={o: t},
    )

    assert (
        _scalar(
            "select object_entity_id::text from brain.claims where id=%s::uuid",
            [result],
        )
        == t
    )


def test_repoint_key_skips_provisional():
    existing = _seed_entity("Zorptangle")
    exp = _seed_experience()
    target = _seed_entity("Qwxplorb Target")
    pending = _scalar("select count(*) from brain.disambiguations")

    _, acc = _write(
        exp,
        _claim("Vorptangle", "person", "Qwxplorb Holdings", "org"),
        repoints={existing: target},
    )

    assert acc["provisional_binds_queued"] == 0
    assert acc["disambiguation_tokens"] == []
    assert _scalar("select count(*) from brain.disambiguations") == pending


def test_disambiguation_token_recorded():
    _seed_entity("Zorptangle")
    exp = _seed_experience()

    _, acc = _write(exp, _claim("Vorptangle", "person", "Qwxplorb Holdings", "org"))

    assert acc["provisional_binds_queued"] == 1
    assert len(acc["disambiguation_tokens"]) == 1
    assert acc["disambiguation_tokens"][0]


def test_entities_created_records_mint_and_auto_merge():
    existing = _seed_entity("Jon Zorptangle")
    exp = _seed_experience()

    _, acc = _write(
        exp, _claim("John Zorptangle", "person", "Qwxplorb Ninefold", "org")
    )

    assert len(acc["entities_created"]) == 2
    merged_from, minted = acc["entities_created"]
    assert (
        _scalar(
            "select merged_into::text from brain.entities where id=%s::uuid",
            [merged_from],
        )
        == existing
    )
    assert (
        _scalar("select canonical_name from brain.entities where id=%s::uuid", [minted])
        == "Qwxplorb Ninefold"
    )
