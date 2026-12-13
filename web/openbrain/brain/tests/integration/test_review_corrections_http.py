# ABOUTME: HTTP integration tests for applying proposed corrections from /review (#143 S1).
# ABOUTME: Real brain.* schema, logged-in superuser, one rolled-back transaction per test.
import uuid

import pytest
from django.contrib.auth import get_user_model
from django.db import connection

from openbrain.brain.return_to import review_next_query
from openbrain.brain.services.reviews import propose_correction

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("brain_write_txn")]

_VEC = "[" + ",".join(["0.05"] * 1536) + "]"


@pytest.fixture
def operator(client, brain_write_txn):
    user = get_user_model().objects.create_superuser(email="op@example.com")
    client.force_login(user)
    return str(user.pk)


def _seed(owner, content="a note that turned out wrong"):
    eid = str(uuid.uuid4())
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.experiences (id, content, embedding, owner, visibility) "
            "values (%s::uuid, %s, %s::vector, %s, 'private')",
            [eid, content, _VEC, owner],
        )
    return eid


def _one(sql, params):
    with connection.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone()[0]


def _status(pid):
    return _one(
        "select status from brain.proposed_corrections where id=%s::uuid", [pid]
    )


def _deleted(eid):
    return _one(
        "select deleted_at is not null from brain.experiences where id=%s::uuid", [eid]
    )


def test_apply_experience_delete_soft_deletes_and_resolves_row(client, operator):
    exp = _seed(operator)
    pid = propose_correction(
        "experience", exp, {"action": "delete", "note": "dup"}, reason="dup"
    )["id"]

    resp = client.post(f"/review/proposed_corrections/{pid}/apply")

    assert resp.status_code == 200
    body = resp.content.decode()
    assert 'data-testid="review-action-error"' not in body
    assert _deleted(exp) is True
    assert _status(pid) == "applied"
    assert (
        _one(
            "select created_by from brain.correction_events where target_id=%s::uuid",
            [exp],
        )
        == f"ui-session:{operator}"
    )


def test_apply_unappliable_correction_shows_error_and_stays_pending(client, operator):
    exp = _seed(operator)
    pid = propose_correction("experience", exp, {"action": "frobnicate"})["id"]

    resp = client.post(f"/review/proposed_corrections/{pid}/apply")

    assert resp.status_code == 200
    body = resp.content.decode()
    assert 'data-testid="review-action-error"' in body
    assert "frobnicate" in body
    assert "plan_correction_dispatch" not in body
    assert "already handled" not in body.lower()
    assert f"/review/proposed_corrections/{pid}/reject" in body
    assert _status(pid) == "pending"
    assert _deleted(exp) is False


def test_apply_on_another_members_note_is_refused(client, operator):
    exp = _seed("itest-someone-else")
    pid = propose_correction("experience", exp, {"action": "retract"})["id"]

    resp = client.post(f"/review/proposed_corrections/{pid}/apply")

    assert 'data-testid="review-action-error"' in resp.content.decode()
    assert _status(pid) == "pending"
    assert _deleted(exp) is False


def test_review_card_shows_note_excerpt(client, operator):
    exp = _seed(operator, content="Bound iOS 26 to the wrong entity")
    propose_correction(
        "experience", exp, {"action": "retract", "fix": "see the later note"}
    )

    body = client.get("/review?surface=proposed_corrections").content.decode()

    next_query = review_next_query("proposed_corrections")
    assert f'href="/experience/{exp}{next_query}"' in body
    assert "Bound iOS 26 to the wrong entity" in body
    assert "see the later note" in body
