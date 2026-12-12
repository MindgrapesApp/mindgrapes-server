# ABOUTME: HTTP integration tests for the /review/merges batch page (WO-7): the listing and one submit.
# ABOUTME: Real brain.* schema, logged-in superuser, one rolled-back transaction per test. Names are made up.
import re
import uuid

import pytest
from django.contrib.auth import get_user_model
from django.db import connection

from openbrain.brain.tests.integration.test_merge_batch import _pair, _status

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("brain_write_txn")]


@pytest.fixture
def operator(client, brain_write_txn):
    user = get_user_model().objects.create_superuser(email="op@example.com")
    client.force_login(user)
    return str(user.pk)


def _merged_into(entity_id):
    with connection.cursor() as cur:
        cur.execute(
            "select merged_into::text from brain.entities where id = %s::uuid",
            [entity_id],
        )
        return cur.fetchone()[0]


def test_page_lists_both_sides_with_the_richer_side_picked(client, operator):
    tag = uuid.uuid4().hex[:8]
    pair = _pair(tag, rich_b=True)

    resp = client.get(f"/review/merges?q=zq{tag}")

    assert resp.status_code == 200
    body = resp.content.decode()
    assert body.count('data-testid="merge-batch-row"') == 1
    assert f"Zq{tag} Labs Inc" in body
    winner = rf'name="winner-{pair["id"]}" value="{pair["b"]}"[^>]*checked'
    assert re.search(winner, body)


def test_submit_keeps_ticked_pairs_apart_and_merges_the_rest(client, operator):
    tag = uuid.uuid4().hex[:8]
    kept, merged = _pair(f"{tag}k"), _pair(f"{tag}m")

    resp = client.post(
        "/review/merges",
        {
            "shown": [kept["id"], merged["id"]],
            "keep": [kept["id"]],
            f"winner-{kept['id']}": kept["a"],
            f"winner-{merged['id']}": merged["b"],
            "q": f"zq{tag}",
        },
    )

    assert resp.status_code == 200
    body = resp.content.decode()
    assert 'data-merged="1"' in body and 'data-kept="1"' in body
    assert _status(kept["id"]) == "kept_separate"
    assert _status(merged["id"]) == "merged"
    assert _merged_into(merged["a"]) == merged["b"]
    assert 'data-testid="merge-batch-empty"' in body


def test_a_failed_row_is_listed_with_its_reason(client, operator):
    tag = uuid.uuid4().hex[:8]
    clash = _pair(tag, kind_b="person")

    resp = client.post(
        "/review/merges",
        {"shown": [clash["id"]], f"winner-{clash['id']}": clash["a"]},
    )

    body = resp.content.decode()
    assert 'data-failed="1"' in body
    assert f'data-candidate="{clash["id"]}"' in body
    assert _status(clash["id"]) == "pending"


def test_post_without_shown_pairs_is_rejected(client, operator):
    assert client.post("/review/merges", {"shown": ["not-a-uuid"]}).status_code == 400


def test_non_superuser_gets_403(client, brain_write_txn):
    user = get_user_model().objects.create_user(email="member@example.com")
    client.force_login(user)
    assert client.get("/review/merges").status_code == 403
