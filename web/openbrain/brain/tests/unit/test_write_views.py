"""Unit tests for the brain write views (gating, wiring, exception mapping).

Run on sqlite with the schema guard forced True and the write services
monkeypatched to canned results/exceptions — we assert the owner gating, the
HTTP status mapping (404/403/400), the success redirect, and the edit-error
microcopy, not SQL. The DB-effect parity lives in the integration suite.
"""

import json
import uuid

import pytest

from openbrain.brain.embeddings import EmbeddingError
from openbrain.brain.exceptions import ExperienceNotFound, NotOwner, Superseded

pytestmark = pytest.mark.django_db

ID = "11111111-1111-1111-1111-111111111111"
NEW_ID = "22222222-2222-2222-2222-222222222222"


@pytest.fixture
def member(django_user_model):
    return django_user_model.objects.create_user(email="m@example.com", password="x")


@pytest.fixture
def schema_on(monkeypatch):
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)


def _detail(*, is_owner=True, is_live=True):
    return {
        "experience": {
            "id": ID,
            "content": "the original thought",
            "metadata": {"k": 1},
            "visibility": "private",
            "is_live": is_live,
            "can_change_visibility": is_owner,
            "captured_at": None,
            "consolidation_status": "consolidated",
        },
        "mentions": [],
        "claims_sourced_here": [],
    }


def test_detail_shows_owner_controls(client, member, schema_on, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr(
        "openbrain.brain.views.get_experience_detail",
        lambda v, i: _detail(is_owner=True),
    )
    body = client.get(f"/experience/{ID}").content.decode()
    assert f"/experience/{ID}/edit" in body
    assert f"/experience/{ID}/delete" in body
    assert f"/experience/{ID}/visibility" in body


def test_detail_hides_controls_for_non_owner(client, member, schema_on, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr(
        "openbrain.brain.views.get_experience_detail",
        lambda v, i: _detail(is_owner=False),
    )
    body = client.get(f"/experience/{ID}").content.decode()
    assert f"/experience/{ID}/edit" not in body
    assert f"/experience/{ID}/delete" not in body


def test_edit_get_renders_form_for_owner(client, member, schema_on, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr(
        "openbrain.brain.views.get_experience_detail",
        lambda v, i: _detail(is_owner=True),
    )
    resp = client.get(f"/experience/{ID}/edit")
    assert resp.status_code == 200
    body = resp.content.decode()
    assert "the original thought" in body
    # The always-on supersede warning (no live cosine preview in v1).
    assert "new version" in body.lower()


def test_edit_get_forbidden_for_non_owner(client, member, schema_on, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr(
        "openbrain.brain.views.get_experience_detail",
        lambda v, i: _detail(is_owner=False),
    )
    assert client.get(f"/experience/{ID}/edit").status_code == 403


def test_edit_post_redirects_to_same_row_in_place(
    client, member, schema_on, monkeypatch
):
    client.force_login(member)
    monkeypatch.setattr(
        "openbrain.brain.views.edit_experience",
        lambda *a, **k: {"mode": "in_place", "new_id": None},
    )
    resp = client.post(f"/experience/{ID}/edit", {"content": "tweaked"})
    assert resp.status_code == 302
    assert resp.url == f"/experience/{ID}"


def test_edit_post_redirects_to_new_row_on_supersede(
    client, member, schema_on, monkeypatch
):
    client.force_login(member)
    monkeypatch.setattr(
        "openbrain.brain.views.edit_experience",
        lambda *a, **k: {"mode": "superseded", "new_id": NEW_ID},
    )
    resp = client.post(f"/experience/{ID}/edit", {"content": "totally different"})
    assert resp.status_code == 302
    assert resp.url == f"/experience/{NEW_ID}"


def test_edit_post_embedding_failure_rerenders_with_microcopy(
    client, member, schema_on, monkeypatch
):
    client.force_login(member)

    def _boom(*a, **k):
        raise EmbeddingError("openrouter down")

    monkeypatch.setattr("openbrain.brain.views.edit_experience", _boom)
    monkeypatch.setattr(
        "openbrain.brain.views.get_experience_detail",
        lambda v, i: _detail(is_owner=True),
    )
    resp = client.post(f"/experience/{ID}/edit", {"content": "tweaked"})
    assert resp.status_code == 200
    # No partial write happened; the user keeps their text and a retry message.
    assert "nothing was changed" in resp.content.decode().lower()


def test_edit_post_non_owner_forbidden(client, member, schema_on, monkeypatch):
    client.force_login(member)

    def _deny(*a, **k):
        raise NotOwner(ID)

    monkeypatch.setattr("openbrain.brain.views.edit_experience", _deny)
    assert client.post(f"/experience/{ID}/edit", {"content": "x"}).status_code == 403


def test_delete_get_renders_modal_with_usage(client, member, schema_on, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr(
        "openbrain.brain.views.get_experience_detail",
        lambda v, i: _detail(is_owner=True),
    )
    monkeypatch.setattr(
        "openbrain.brain.views.get_usage",
        lambda v, i: {
            "claim_count": 3,
            "mentioned_entity_count": 2,
            "mentioned_entity_names": ["Acme", "Fernworks"],
        },
    )
    monkeypatch.setattr(
        "openbrain.brain.views.retract_preview", lambda v, ids: _preview(ids)
    )
    body = client.get(f"/experience/{ID}/delete").content.decode()
    assert "3" in body and "Acme" in body
    assert 'data-testid="retract-cascade"' in body
    assert "Zqorphan" in body


def test_delete_get_without_cascade_falls_back_to_counts(
    client, member, schema_on, monkeypatch
):
    client.force_login(member)
    monkeypatch.setattr(
        "openbrain.brain.views.get_experience_detail",
        lambda v, i: _detail(is_owner=True),
    )
    monkeypatch.setattr(
        "openbrain.brain.views.get_usage",
        lambda v, i: {
            "claim_count": 1,
            "mentioned_entity_count": 0,
            "mentioned_entity_names": [],
        },
    )

    def _superseded(v, ids):
        raise Superseded(ids)

    monkeypatch.setattr("openbrain.brain.views.retract_preview", _superseded)
    resp = client.get(f"/experience/{ID}/delete")
    assert resp.status_code == 200
    assert 'data-testid="retract-cascade"' not in resp.content.decode()


def test_delete_post_soft_deletes_and_redirects(client, member, schema_on, monkeypatch):
    client.force_login(member)
    called = {}
    monkeypatch.setattr(
        "openbrain.brain.views.soft_delete_experience",
        lambda v, i: called.setdefault("hit", (v, i)) or {"already_deleted": False},
    )
    resp = client.post(f"/experience/{ID}/delete")
    assert resp.status_code == 302
    assert resp.url == f"/experience/{ID}"
    assert called["hit"][1] == ID


def test_delete_post_non_owner_forbidden(client, member, schema_on, monkeypatch):
    client.force_login(member)

    def _deny(*a, **k):
        raise NotOwner(ID)

    monkeypatch.setattr("openbrain.brain.views.soft_delete_experience", _deny)
    assert client.post(f"/experience/{ID}/delete").status_code == 403


def test_visibility_post_flips_and_returns_control(
    client, member, schema_on, monkeypatch
):
    client.force_login(member)
    monkeypatch.setattr(
        "openbrain.brain.views.set_visibility",
        lambda v, i, vis: {
            "id": i,
            "visibility": vis,
            "changed_fields": ["visibility"],
        },
    )
    resp = client.post(f"/experience/{ID}/visibility", {"visibility": "shared"})
    assert resp.status_code == 200
    # The swapped-in control reflects the new state and offers the reverse toggle.
    assert "shared" in resp.content.decode().lower()


def test_visibility_post_bad_value_is_400(client, member, schema_on, monkeypatch):
    client.force_login(member)

    def _bad(*a, **k):
        raise ValueError("nope")

    monkeypatch.setattr("openbrain.brain.views.set_visibility", _bad)
    assert (
        client.post(
            f"/experience/{ID}/visibility", {"visibility": "public"}
        ).status_code
        == 400
    )


def test_visibility_post_non_owner_forbidden(client, member, schema_on, monkeypatch):
    client.force_login(member)

    def _deny(*a, **k):
        raise NotOwner(ID)

    monkeypatch.setattr("openbrain.brain.views.set_visibility", _deny)
    resp = client.post(f"/experience/{ID}/visibility", {"visibility": "private"})
    assert resp.status_code == 403


def _preview(ids):
    return {
        "count": len(ids),
        "claims_to_retract": 1,
        "mentioned_entity_count": 3,
        "ids": list(ids),
        "cascade": {
            "claims_retracted": [
                {
                    "claim_id": "c1",
                    "subject": "Acme",
                    "predicate": "discussed",
                    "object": "a fact",
                }
            ],
            "claims_kept": 2,
            "entities_orphaned": [
                {"entity_id": "e1", "name": "Zqorphan", "kind": "org"}
            ],
            "entities_kept": [{"entity_id": "e2", "name": "Acme", "kind": "org"}],
            "guesses": [{"token": "t1", "question": "q"}],
            "merges": [],
        },
    }


def test_bulk_retract_get_renders_modal_counts(client, member, schema_on, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr(
        "openbrain.brain.views.retract_preview", lambda v, ids: _preview([ID, NEW_ID])
    )
    resp = client.get(f"/experiences/retract?id={ID}&id={NEW_ID}")
    assert resp.status_code == 200
    assert 'data-testid="retract-modal"' in resp.content.decode()


def test_modal_renders_one_hidden_id_per_previewed_id(
    client, member, schema_on, monkeypatch
):
    client.force_login(member)
    monkeypatch.setattr(
        "openbrain.brain.views.retract_preview", lambda v, ids: _preview([ID, NEW_ID])
    )
    body = client.get(f"/experiences/retract?id={ID}&id={NEW_ID}").content.decode()
    assert body.count('name="id"') == 2
    assert f'value="{ID}"' in body and f'value="{NEW_ID}"' in body


def test_duplicate_ids_are_deduped(client, member, schema_on, monkeypatch):
    client.force_login(member)
    seen = {}

    def _stub(viewer, experience_ids):
        seen["ids"] = experience_ids
        return _preview(experience_ids)

    monkeypatch.setattr("openbrain.brain.views.retract_preview", _stub)
    assert client.get(f"/experiences/retract?id={ID}&id={ID}").status_code == 200
    assert seen["ids"] == [ID]


def test_uppercase_id_is_normalised(client, member, schema_on, monkeypatch):
    client.force_login(member)
    seen = {}

    def _stub(viewer, experience_ids):
        seen["ids"] = experience_ids
        return _preview(experience_ids)

    monkeypatch.setattr("openbrain.brain.views.retract_preview", _stub)
    client.get(f"/experiences/retract?id={ID}&id={ID.upper()}")
    assert seen["ids"] == [ID]


_BAD_IDS = [
    "",
    "id=not-a-uuid",
    "&".join(f"id={uuid.uuid4()}" for _ in range(51)),
]


@pytest.mark.parametrize("query", _BAD_IDS, ids=["none", "not-uuid", "fifty-one"])
def test_bulk_retract_bad_ids_400(client, member, schema_on, query):
    client.force_login(member)
    assert client.get(f"/experiences/retract?{query}").status_code == 400
    resp = client.post(
        "/experiences/retract", query, content_type="application/x-www-form-urlencoded"
    )
    assert resp.status_code == 400


@pytest.mark.parametrize(
    "exc, status", [(ExperienceNotFound, 404), (NotOwner, 403), (Superseded, 409)]
)
def test_bulk_retract_maps_exceptions(
    client, member, schema_on, monkeypatch, exc, status
):
    client.force_login(member)

    def _raise(viewer, ids):
        raise exc(ids)

    monkeypatch.setattr("openbrain.brain.views.retract_experiences", _raise)
    monkeypatch.setattr("openbrain.brain.views.retract_preview", _raise)
    assert client.post("/experiences/retract", {"id": [ID]}).status_code == status
    assert client.get(f"/experiences/retract?id={ID}").status_code == status


def test_bulk_retract_post_sets_hx_trigger_ids(client, member, schema_on, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr(
        "openbrain.brain.views.retract_experiences",
        lambda v, ids: {
            "retracted": [ID],
            "already_retracted": [NEW_ID],
            "retracted_claim_ids": [],
        },
    )
    resp = client.post("/experiences/retract", {"id": [ID, NEW_ID]})
    assert resp.status_code == 200
    assert 'data-testid="retract-status"' in resp.content.decode()
    assert json.loads(resp["HX-Trigger"])["brain:retracted"]["ids"] == [ID, NEW_ID]


def test_bulk_retract_status_counts_only_newly_retracted(
    client, member, schema_on, monkeypatch
):
    client.force_login(member)
    monkeypatch.setattr(
        "openbrain.brain.views.retract_experiences",
        lambda v, ids: {
            "retracted": [ID],
            "already_retracted": [NEW_ID],
            "retracted_claim_ids": [],
        },
    )
    resp = client.post("/experiences/retract", {"id": [ID, NEW_ID]})
    assert 'data-retracted-count="1"' in resp.content.decode()
    assert json.loads(resp["HX-Trigger"])["brain:retracted"]["ids"] == [ID, NEW_ID]
    # Recent's Load-more offset shifts only by rows that left the live feed now (#124).
    assert json.loads(resp["HX-Trigger"])["brain:retracted"]["retracted"] == 1


def test_bulk_retract_post_without_csrf_token_is_403(member, schema_on, monkeypatch):
    from django.test import Client

    called = []
    monkeypatch.setattr(
        "openbrain.brain.views.retract_experiences",
        lambda v, ids: called.append(ids),
    )
    strict = Client(enforce_csrf_checks=True)
    strict.force_login(member)
    assert strict.post("/experiences/retract", {"id": [ID]}).status_code == 403
    assert called == []


def test_bulk_retract_requires_login(client):
    assert client.post("/experiences/retract", {"id": [ID]}).status_code == 302


REVIEW_NEXT = "/review?surface=disambiguations&q=Acme"


def _retract_ok(monkeypatch):
    monkeypatch.setattr(
        "openbrain.brain.views.get_experience_detail",
        lambda v, i: _detail(is_owner=True),
    )
    monkeypatch.setattr(
        "openbrain.brain.views.soft_delete_experience",
        lambda v, i: {
            "already_deleted": False,
            "cancelled_guesses": ["t1", "t2"],
            "retracted_claim_ids": ["c1"],
        },
    )


def _notices(resp):
    from django.contrib.messages import get_messages

    return [str(m) for m in get_messages(resp.wsgi_request)]


def test_delete_post_with_local_next_redirects_there_with_a_notice(
    client, member, schema_on, monkeypatch
):
    client.force_login(member)
    _retract_ok(monkeypatch)
    resp = client.post(f"/experience/{ID}/delete", {"next": REVIEW_NEXT})
    assert resp.status_code == 302
    assert resp.url == REVIEW_NEXT
    [notice] = _notices(resp)
    assert "the original thought" in notice and "2 guesses" in notice


def test_delete_post_htmx_with_local_next_sets_hx_redirect(
    client, member, schema_on, monkeypatch
):
    client.force_login(member)
    _retract_ok(monkeypatch)
    resp = client.post(
        f"/experience/{ID}/delete", {"next": REVIEW_NEXT}, HTTP_HX_REQUEST="true"
    )
    assert resp.status_code == 204
    assert resp["HX-Redirect"] == REVIEW_NEXT


@pytest.mark.parametrize("bad", ["https://evil.example/", "//evil.example"])
def test_delete_post_with_off_site_next_stays_on_the_note(
    client, member, schema_on, monkeypatch, bad
):
    client.force_login(member)
    _retract_ok(monkeypatch)
    resp = client.post(f"/experience/{ID}/delete", {"next": bad})
    assert resp.url == f"/experience/{ID}"
    assert _notices(resp) == []


def test_delete_post_without_next_queues_no_notice(
    client, member, schema_on, monkeypatch
):
    client.force_login(member)
    _retract_ok(monkeypatch)
    resp = client.post(f"/experience/{ID}/delete")
    assert resp.url == f"/experience/{ID}"
    assert _notices(resp) == []


def test_detail_forwards_a_local_next_to_the_retract_modal(
    client, member, schema_on, monkeypatch
):
    from urllib.parse import urlencode

    client.force_login(member)
    monkeypatch.setattr(
        "openbrain.brain.views.get_experience_detail",
        lambda v, i: _detail(is_owner=True),
    )
    body = client.get(f"/experience/{ID}", {"next": REVIEW_NEXT}).content.decode()
    assert f"/experience/{ID}/delete?{urlencode({'next': REVIEW_NEXT})}" in body


def test_detail_drops_an_off_site_next(client, member, schema_on, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr(
        "openbrain.brain.views.get_experience_detail",
        lambda v, i: _detail(is_owner=True),
    )
    body = client.get(f"/experience/{ID}", {"next": "//evil.example"}).content.decode()
    assert "evil.example" not in body


def test_delete_modal_posts_the_next_it_was_given(
    client, member, schema_on, monkeypatch
):
    client.force_login(member)
    monkeypatch.setattr(
        "openbrain.brain.views.get_experience_detail",
        lambda v, i: _detail(is_owner=True),
    )
    monkeypatch.setattr("openbrain.brain.views.get_usage", lambda v, i: None)
    monkeypatch.setattr(
        "openbrain.brain.views.retract_preview", lambda v, ids: _preview(ids)
    )
    body = client.get(
        f"/experience/{ID}/delete", {"next": REVIEW_NEXT}
    ).content.decode()
    assert 'data-testid="retract-next"' in body
    assert 'value="/review?surface=disambiguations&amp;q=Acme"' in body
