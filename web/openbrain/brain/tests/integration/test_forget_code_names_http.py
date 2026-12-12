# ABOUTME: HTTP integration tests for the /review/code-names page that forgets code-named entities (#146).
# ABOUTME: Real brain.* schema, logged-in superuser, one rolled-back transaction per test. Names are made up.
import uuid

import pytest
from django.contrib.auth import get_user_model
from django.db import connection

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("brain_write_txn")]


@pytest.fixture
def operator(client, brain_write_txn):
    user = get_user_model().objects.create_superuser(email="op@example.com")
    client.force_login(user)
    return str(user.pk)


def _entity(name, kind="concept"):
    eid = str(uuid.uuid4())
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.entities (id, kind, canonical_name) "
            "values (%s::uuid, %s::brain.entity_kind, %s)",
            [eid, kind, name],
        )
    return eid


def _exists(eid):
    with connection.cursor() as cur:
        cur.execute("select count(*) from brain.entities where id = %s::uuid", [eid])
        return cur.fetchone()[0] == 1


def test_page_lists_code_names_ticked_and_leaves_plain_names_out(client, operator):
    tag = uuid.uuid4().hex[:8]
    code = _entity(f"zq{tag}_ledger.py")
    plain = _entity(f"Zq {tag} Ledger", kind="org")

    resp = client.get("/review/code-names")

    assert resp.status_code == 200
    body = resp.content.decode()
    assert f'value="{code}" data-testid="code-name-mark" checked' in body
    assert plain not in body


def test_submit_forgets_ticked_names_and_keeps_unticked_ones(client, operator):
    tag = uuid.uuid4().hex[:8]
    forget = _entity(f"zq{tag}_ledger.py")
    keep = _entity(f"zq{tag}_journal.py")

    resp = client.post(
        "/review/code-names", {"shown": [forget, keep], "forget": [forget]}
    )

    assert resp.status_code == 302
    assert "forgot=1" in resp["Location"]
    assert not _exists(forget)
    assert _exists(keep)
    with connection.cursor() as cur:
        cur.execute(
            "select created_by from brain.correction_events "
            "where target_kind = 'entity' and target_id = %s::uuid",
            [forget],
        )
        assert cur.fetchone()[0] == f"ui-session:{operator}"


def test_submit_never_forgets_a_name_that_is_not_code(client, operator):
    plain = _entity(f"Zq {uuid.uuid4().hex[:8]} Ledger", kind="org")

    resp = client.post("/review/code-names", {"shown": [plain], "forget": [plain]})

    assert resp.status_code == 302
    assert "forgot=0" in resp["Location"]
    assert _exists(plain)


def test_submit_ignores_ids_that_were_not_shown(client, operator):
    code = _entity(f"zq{uuid.uuid4().hex[:8]}_ledger.py")

    client.post("/review/code-names", {"forget": [code]})

    assert _exists(code)


def test_page_is_for_the_operator_only(client, brain_write_txn):
    user = get_user_model().objects.create_user(email="member@example.com")
    client.force_login(user)

    assert client.get("/review/code-names").status_code == 403
    assert client.post("/review/code-names", {}).status_code == 403
