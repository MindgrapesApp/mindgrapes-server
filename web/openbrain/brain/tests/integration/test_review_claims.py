# ABOUTME: Integration tests for acting on low-confidence claims and card guidance on /review (#143 S2).
# ABOUTME: Real brain.* schema; each test runs in one rolled-back transaction.
import json
import uuid

import pytest
from django.contrib.auth import get_user_model
from django.db import connection

from openbrain.brain.exceptions import ReviewActionRefused
from openbrain.brain.return_to import review_next_query
from openbrain.brain.services.entities import confirm_claim
from openbrain.brain.services.mcp_reads import pending_reviews
from openbrain.brain.services.reviews import (
    attach_claim_details,
    attach_review_guidance,
    request_disambiguation,
    review_queue,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("brain_write_txn")]

_VEC = "[" + ",".join(["0.03"] * 1536) + "]"


def _id():
    return str(uuid.uuid4())


def _entity(name=None, kind="person"):
    eid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.entities (id, kind, canonical_name) "
            "values (%s::uuid, %s::brain.entity_kind, %s)",
            [eid, kind, name or f"itest-{eid[:8]}"],
        )
    return eid


def _note(content="a source note", owner="itest", visibility="private"):
    eid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.experiences (id, content, embedding, owner, visibility) "
            "values (%s::uuid, %s, %s::vector, %s, %s::brain.visibility)",
            [eid, content, _VEC, owner, visibility],
        )
    return eid


def _claim(subject, *, confidence=0.2, predicate="works_at", obj=None, **extra):
    cid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.claims (id, subject_id, predicate, predicate_detail, "
            "object_entity_id, object_literal, confidence) "
            "values (%s::uuid, %s::uuid, %s, %s, %s::uuid, %s, %s)",
            [
                cid,
                subject,
                predicate,
                extra.get("detail"),
                obj,
                extra.get("literal"),
                confidence,
            ],
        )
    return cid


def _source(claim, note, kind="inferred"):
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.claim_sources (claim_id, experience_id, support_kind) "
            "values (%s::uuid, %s::uuid, %s::brain.support_kind)",
            [claim, note, kind],
        )


def _low_claim(**kw):
    cid = _claim(_entity("Ada"), obj=_entity("Acme", kind="org"), **kw)
    _source(cid, _note())
    return cid


def _one(sql, params):
    with connection.cursor() as cur:
        cur.execute(sql, params)
        row = cur.fetchone()
        return row[0] if row else None


def _queued(cid):
    return cid in {
        r["claim_id"]
        for r in review_queue("low_confidence_claims")["low_confidence_claims"]
    }


# --- confirm_claim ------------------------------------------------------------


def test_confirm_claim_raises_confidence_and_audits():
    cid = _low_claim()
    before = pending_reviews()

    res = confirm_claim(cid, "looks right", created_by="itest")

    assert _one("select confidence from brain.claims where id=%s::uuid", [cid]) == (
        pytest.approx(0.9)
    )
    assert (
        _one(
            "select support_kind::text from brain.claim_sources where claim_id=%s::uuid",
            [cid],
        )
        == "inferred"
    )
    ev = _one(
        "select json_build_object('b', before, 'a', after, 'by', created_by) "
        "from brain.correction_events where id=%s::uuid",
        [res["correction_event_id"]],
    )
    ev = json.loads(ev) if isinstance(ev, str) else ev
    assert ev["b"]["confidence"] == pytest.approx(0.2)
    assert ev["a"]["confidence"] == pytest.approx(0.9)
    assert ev["by"] == "itest"
    assert not _queued(cid)
    after = pending_reviews()
    assert after["low_confidence_claims"] == before["low_confidence_claims"] - 1
    assert after["total"] == before["total"] - 1


def test_confirm_claim_refuses_retracted_or_missing():
    cid = _low_claim()
    with connection.cursor() as cur:
        cur.execute(
            "update brain.claims set polarity='retracted' where id=%s::uuid", [cid]
        )
    with pytest.raises(ReviewActionRefused):
        confirm_claim(cid, "x", created_by="itest")
    with pytest.raises(ReviewActionRefused):
        confirm_claim(_id(), "x", created_by="itest")


def test_confirm_claim_twice_is_already_handled_not_refused():
    cid = _low_claim()
    confirm_claim(cid, "x", created_by="itest")
    with pytest.raises(ValueError) as exc:
        confirm_claim(cid, "x", created_by="itest")
    assert not isinstance(exc.value, ReviewActionRefused)


# --- one card per claim -------------------------------------------------------


def test_claim_with_two_inferred_sources_is_one_queue_item():
    cid = _low_claim()
    before = pending_reviews()["low_confidence_claims"]
    _source(cid, _note("second source"))

    rows = review_queue("low_confidence_claims")["low_confidence_claims"]

    assert [r["claim_id"] for r in rows].count(cid) == 1
    assert pending_reviews()["low_confidence_claims"] == before


# --- enrichment ---------------------------------------------------------------


def _row(cid):
    rows = review_queue("low_confidence_claims")["low_confidence_claims"]
    return [r for r in rows if r["claim_id"] == cid]


def test_claim_details_statement_and_readable_excerpt():
    ada = _entity("Ada")
    cid = _claim(ada, predicate="other", detail="mentored", obj=_entity("Babbage"))
    hidden = _note("someone else's note", owner="itest-other")
    gone = _note("deleted note", owner="viewer-1")
    with connection.cursor() as cur:
        cur.execute(
            "update brain.experiences set deleted_at=now() where id=%s::uuid", [gone]
        )
    mine = _note("Ada mentored Babbage at the lab", owner="viewer-1")
    for note in (hidden, gone, mine):
        _source(cid, note)

    [row] = attach_claim_details(_row(cid), "viewer-1")

    assert "Ada" in row["statement"] and "mentored" in row["statement"]
    assert "Babbage" in row["statement"]
    assert row["object_id"]
    assert row["source_id"] == mine
    assert "Ada mentored Babbage" in row["source_excerpt"]


def test_claim_details_literal_object_and_no_readable_source():
    cid = _claim(_entity("Ada"), predicate="born_on", literal="1815")
    _source(cid, _note(owner="itest-other"))

    [row] = attach_claim_details(_row(cid), "viewer-1")

    assert row["statement"].endswith("1815")
    assert row["source_id"] is None


def _provisional(surface, guessed_id, source="capture"):
    context = {
        "kind": "provisional_binding",
        "surface": surface,
        "source": source,
        "provisional_entity_id": guessed_id,
    }
    options = [
        {"label": "Same as X", "value": {"action": "confirm", "entity_id": guessed_id}},
        {"label": "Different", "value": {"action": "reject"}},
    ]
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.disambiguations (question, options, context) "
            "values ('q', %s::jsonb, %s::jsonb) returning token::text",
            [json.dumps(options), json.dumps(context)],
        )
        return cur.fetchone()[0]


def test_disambiguation_guidance_names_the_live_guessed_entity():
    old = _entity("iOS 27 old")
    live = _entity("iOS 27")
    with connection.cursor() as cur:
        cur.execute(
            "update brain.entities set merged_into=%s::uuid where id=%s::uuid",
            [live, old],
        )
    token = _provisional("iOS 26", old)
    plain = request_disambiguation("Which Karen?", [{"label": "A"}, {"label": "B"}])
    rows = [
        r
        for r in review_queue("disambiguations")["disambiguations"]
        if r["token"] in (token, plain["token"])
    ]

    by_token = {
        r["token"]: r["guidance"]
        for r in attach_review_guidance(rows, "disambiguations")
    }

    assert by_token[token]["skip_kind"] == "bind_stays"
    assert "iOS 27" in by_token[token]["if_skipped"]
    assert "iOS 27 old" not in by_token[token]["if_skipped"]
    assert by_token[plain["token"]]["skip_kind"] == "nothing_changes"


# --- /review HTTP -------------------------------------------------------------


@pytest.fixture
def operator(client, brain_write_txn):
    user = get_user_model().objects.create_superuser(email="op-s2@example.com")
    client.force_login(user)
    return str(user.pk)


def test_review_page_renders_claim_statement_excerpt_and_buttons(client, operator):
    cid = _claim(_entity("Ada"), obj=_entity("Acme", kind="org"), confidence=0.01)
    note = _note("Ada joined Acme last spring", owner=operator)
    _source(cid, note)

    body = client.get("/review?surface=low_confidence_claims").content.decode()

    next_query = review_next_query("low_confidence_claims")
    assert f'href="/experience/{note}{next_query}"' in body
    assert "Ada joined Acme last spring" in body
    assert f"/review/low_confidence_claims/{cid}/confirm" in body
    assert f"/review/low_confidence_claims/{cid}/retract" in body
    assert 'data-testid="review-if-skipped"' in body


def test_looks_right_via_review_resolves_the_claim(client, operator):
    cid = _low_claim()

    resp = client.post(f"/review/low_confidence_claims/{cid}/confirm")

    assert resp.status_code == 200
    assert 'data-testid="review-action-error"' not in resp.content.decode()
    assert _one("select confidence from brain.claims where id=%s::uuid", [cid]) == (
        pytest.approx(0.9)
    )
    assert (
        _one(
            "select created_by from brain.correction_events where target_id=%s::uuid",
            [cid],
        )
        == f"ui-session:{operator}"
    )
    assert not _queued(cid)


def test_retract_via_review_retracts_and_audits(client, operator):
    cid = _low_claim()
    before = pending_reviews()["total"]

    resp = client.post(f"/review/low_confidence_claims/{cid}/retract")

    assert resp.status_code == 200
    assert (
        _one("select polarity::text from brain.claims where id=%s::uuid", [cid])
        == "retracted"
    )
    assert (
        _one(
            "select created_by from brain.correction_events where target_id=%s::uuid",
            [cid],
        )
        == f"ui-session:{operator}"
    )
    assert pending_reviews()["total"] == before - 1


def test_looks_right_on_retracted_claim_shows_error_without_buttons(client, operator):
    cid = _low_claim()
    client.post(f"/review/low_confidence_claims/{cid}/retract")

    body = client.post(f"/review/low_confidence_claims/{cid}/confirm").content.decode()

    assert 'data-testid="review-action-error"' in body
    assert "hx-post" not in body.split('id="review-badge"')[0]
    assert "already handled" not in body.lower()


def test_looks_right_twice_is_already_handled(client, operator):
    cid = _low_claim()
    client.post(f"/review/low_confidence_claims/{cid}/confirm")

    body = client.post(f"/review/low_confidence_claims/{cid}/confirm").content.decode()

    assert 'data-testid="review-action-error"' not in body
    assert "already handled" in body.lower()
