# ABOUTME: HTTP integration tests for the bulk retract confirm and apply routes (#117).
# ABOUTME: Real brain.* schema, logged-in member, one rolled-back transaction per test.
import json
import uuid

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import override_settings

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("brain_write_txn")]

OTHER = "itest-other-member"
_VEC = "[" + ",".join(["0.05"] * 1536) + "]"


def _boom(text):
    raise AssertionError("retract must not embed")


@pytest.fixture
def logged_in(client, brain_write_txn):
    user = get_user_model().objects.create_user(email="r@example.com", password="x")
    client.force_login(user)
    return str(user.pk)


def _seed(owner, visibility="private"):
    eid = str(uuid.uuid4())
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.experiences (id, content, embedding, owner, visibility) "
            "values (%s::uuid, %s, %s::vector, %s, %s::brain.visibility)",
            [eid, "seed", _VEC, owner, visibility],
        )
    return eid


def _deleted(eid):
    with connection.cursor() as cur:
        cur.execute(
            "select deleted_at is not null from brain.experiences where id = %s::uuid",
            [eid],
        )
        return cur.fetchone()[0]


def test_post_with_other_members_id_403_changes_nothing(client, logged_in):
    mine = _seed(logged_in)
    theirs = _seed(OTHER, "shared")
    resp = client.post("/experiences/retract", {"id": [mine, theirs]})
    assert resp.status_code == 403
    assert not _deleted(mine) and not _deleted(theirs)


def test_post_superseded_id_409_changes_nothing(client, logged_in):
    a = _seed(logged_in)
    b = _seed(logged_in)
    with connection.cursor() as cur:
        cur.execute(
            "update brain.experiences set superseded_by = %s::uuid where id = %s::uuid",
            [a, b],
        )
    resp = client.post("/experiences/retract", {"id": [a, b]})
    assert resp.status_code == 409
    assert not _deleted(a) and not _deleted(b)


def test_post_missing_and_unowned_ids_404(client, logged_in):
    hidden = _seed(OTHER, "private")
    mine = _seed(logged_in)
    resp = client.post("/experiences/retract", {"id": [hidden, mine]})
    assert resp.status_code == 404
    resp = client.post("/experiences/retract", {"id": [mine, str(uuid.uuid4())]})
    assert resp.status_code == 404
    assert not _deleted(mine)


def test_post_success_sets_deleted_at_and_returns_ids(client, logged_in):
    a = _seed(logged_in)
    b = _seed(logged_in)
    resp = client.post("/experiences/retract", {"id": [a, b]})
    assert resp.status_code == 200
    assert json.loads(resp["HX-Trigger"])["brain:retracted"]["ids"] == [a, b]
    assert _deleted(a) and _deleted(b)


def test_get_renders_modal_for_owned_ids(client, logged_in):
    a = _seed(logged_in)
    resp = client.get(f"/experiences/retract?id={a}")
    assert resp.status_code == 200
    assert 'data-testid="retract-modal"' in resp.content.decode()


@override_settings(BRAIN_EMBED_FN=_boom)
def test_post_does_not_embed(client, logged_in):
    a = _seed(logged_in)
    assert client.post("/experiences/retract", {"id": [a]}).status_code == 200
