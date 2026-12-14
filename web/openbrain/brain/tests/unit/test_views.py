# ABOUTME: Unit tests for the brain UI views on sqlite: routing, auth gate, schema guard, rendering.
# ABOUTME: Read services are monkeypatched, so templates render from canned rows.
"""Unit tests for the brain views (routing, auth gate, schema guard, rendering).

These run on sqlite, where brain.* is absent, so the schema guard short-circuits
to a friendly page. To exercise the populated render paths we monkeypatch the
schema probe to True and the read service to canned data — the template wiring
and a11y markers are what we assert, not SQL.
"""

from datetime import timedelta

import pytest
from django.utils import timezone

pytestmark = pytest.mark.django_db


@pytest.fixture
def member(django_user_model):
    return django_user_model.objects.create_user(email="m@example.com", password="x")


def test_dashboard_requires_login(client):
    resp = client.get("/")
    assert resp.status_code == 302
    assert "/accounts/login/" in resp.url
    assert "next=/" in resp.url


def test_dashboard_schema_unavailable_renders_friendly_page(client, member):
    client.force_login(member)
    resp = client.get("/")
    assert resp.status_code == 200
    assert b"not available" in resp.content.lower()


def test_dashboard_renders_stat_cards(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr(
        "openbrain.brain.views.get_summary",
        lambda: {
            "experience_count": 12,
            "entity_count": 7,
            "claim_count": 30,
            "time_range_earliest": None,
            "time_range_latest": None,
            "top_entities": [
                {
                    "id": "11111111-1111-1111-1111-111111111111",
                    "canonical_name": "Acme",
                    "kind": "org",
                    "mention_count": 9,
                }
            ],
            "top_topics": [{"topic": "product", "count": 4}],
            "refreshed_at": None,
        },
    )
    monkeypatch.setattr(
        "openbrain.brain.views.recently_active_entities", lambda viewer: []
    )
    resp = client.get("/")
    body = resp.content.decode()
    assert resp.status_code == 200
    assert "12" in body and "Acme" in body and "product" in body
    # Top entities link through to entity detail.
    assert "/entity/11111111-1111-1111-1111-111111111111" in body
    # Top topics link through to a search for that topic.
    assert "/search?q=product" in body
    # The navbar already carries Search; the dashboard header must not duplicate it.
    assert 'class="button is-link is-light level-item" href="/search"' not in body


def test_dashboard_empty_state_when_brain_empty(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr("openbrain.brain.views.get_summary", lambda: None)
    monkeypatch.setattr(
        "openbrain.brain.views.recently_active_entities", lambda viewer: []
    )
    resp = client.get("/")
    assert resp.status_code == 200
    assert b"Capture your first thought" in resp.content


def _populated_summary():
    return {
        "experience_count": 12,
        "entity_count": 7,
        "claim_count": 30,
        "time_range_earliest": None,
        "time_range_latest": None,
        "top_entities": [],
        "top_topics": [],
        "refreshed_at": None,
    }


def test_dashboard_renders_recently_active_section(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr("openbrain.brain.views.get_summary", _populated_summary)
    monkeypatch.setattr(
        "openbrain.brain.views.recently_active_entities",
        lambda viewer: [
            {
                "id": "22222222-2222-2222-2222-222222222222",
                "canonical_name": "Acme",
                "kind": "org",
                "last_mentioned_at": timezone.now() - timedelta(days=3),
                "recency": "3d",
            }
        ],
    )
    resp = client.get("/")
    body = resp.content.decode()
    assert resp.status_code == 200
    assert "Recently active" in body
    # Chip links to entity detail, shows the recency suffix, and is labelled.
    assert "/entity/22222222-2222-2222-2222-222222222222" in body
    assert "3d" in body
    assert "Acme, last mentioned" in body


def test_dashboard_recently_active_empty_state(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr("openbrain.brain.views.get_summary", _populated_summary)
    monkeypatch.setattr(
        "openbrain.brain.views.recently_active_entities", lambda viewer: []
    )
    resp = client.get("/")
    assert resp.status_code == 200
    assert b"No recent activity." in resp.content


EXP_URL = "/experience/11111111-1111-1111-1111-111111111111"


def _superseded_detail():
    return {
        "experience": {
            "id": "11111111-1111-1111-1111-111111111111",
            "content": "a thought worth keeping",
            "captured_at": None,
            "occurred_at": None,
            "occurred_window": None,
            "source_kind": "chat",
            "source_ref": None,
            "metadata": {},
            "consolidation_status": "raw",
            "superseded_by": "22222222-2222-2222-2222-222222222222",
            "deleted_at": None,
            "owner": "1",
            "visibility": "private",
            "is_live": False,
            "can_change_visibility": True,
        },
        "mentions": [
            {
                "entity_id": "33333333-3333-3333-3333-333333333333",
                "canonical_name": "Acme",
                "kind": "org",
                "surface_form": "Acme",
                "merged_into": None,
            }
        ],
        "claims_sourced_here": [],
    }


def test_experience_detail_requires_login(client):
    resp = client.get(EXP_URL)
    assert resp.status_code == 302


def test_experience_detail_404_when_service_returns_none(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr("openbrain.brain.views.get_experience_detail", lambda *a: None)
    resp = client.get(EXP_URL)
    assert resp.status_code == 404


def test_experience_detail_renders_content_and_lifecycle_banner(
    client, member, monkeypatch
):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr(
        "openbrain.brain.views.get_experience_detail",
        lambda *a: _superseded_detail(),
    )
    resp = client.get(EXP_URL)
    body = resp.content.decode()
    assert resp.status_code == 200
    assert "a thought worth keeping" in body
    # Lifecycle banner is color-independent: the word, not just a hue.
    assert "superseded" in body.lower()
    # Mentions link through to entity detail.
    assert "Acme" in body
    assert "/entity/33333333-3333-3333-3333-333333333333" in body


ENT_URL = "/entity/33333333-3333-3333-3333-333333333333"


def test_entity_detail_requires_login(client):
    resp = client.get(ENT_URL)
    assert resp.status_code == 302


def test_entity_detail_404_when_service_returns_none(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr("openbrain.brain.views.get_entity_detail", lambda *a, **k: None)
    resp = client.get(ENT_URL)
    assert resp.status_code == 404


def test_entity_detail_canonical_renders_mentions_and_links(
    client, member, monkeypatch
):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    detail = {
        "is_merged": False,
        "entity": {
            "id": "33333333-3333-3333-3333-333333333333",
            "canonical_name": "Acme",
            "kind": "org",
            "aliases": ["Acme Inc"],
            "confidence": 0.9,
            "metadata": {},
            "merged_into": None,
            "created_at": None,
        },
        "mention_count": 1,
        "mentions": [
            {
                "experience_id": "11111111-1111-1111-1111-111111111111",
                "captured_at": None,
                "occurred_at": None,
                "surface_form": "Acme",
                "content_excerpt": "met with <mark>Acme</mark> today",
            }
        ],
        "has_more": False,
        "next_offset": 1,
        "claims_as_subject": [],
        "claims_as_object": [],
    }
    monkeypatch.setattr(
        "openbrain.brain.views.get_entity_detail", lambda *a, **k: detail
    )
    body = client.get(ENT_URL).content.decode()
    assert "Acme" in body
    # Excerpt HTML is rendered, not escaped.
    assert "<mark>Acme</mark>" in body
    assert "/experience/11111111-1111-1111-1111-111111111111" in body


def test_entity_detail_merged_shows_redirect(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    detail = {
        "is_merged": True,
        "merged_into": "44444444-4444-4444-4444-444444444444",
        "merge_audit": [
            {
                "correction_event_id": "ce1",
                "before": {},
                "after": {},
                "reason": "duplicate",
                "created_at": None,
                "created_by": "consolidation",
            }
        ],
        "winner": {
            "id": "44444444-4444-4444-4444-444444444444",
            "canonical_name": "Acme",
            "kind": "org",
        },
    }
    monkeypatch.setattr(
        "openbrain.brain.views.get_entity_detail", lambda *a, **k: detail
    )
    body = client.get(ENT_URL).content.decode()
    assert "merged" in body.lower()
    assert "/entity/44444444-4444-4444-4444-444444444444" in body
    assert "Acme" in body


def test_entity_mentions_partial_renders_next_page(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    page = {
        "mentions": [
            {
                "experience_id": "55555555-5555-5555-5555-555555555555",
                "captured_at": None,
                "occurred_at": None,
                "surface_form": "Acme",
                "content_excerpt": "x <mark>Acme</mark> y",
            }
        ],
        "mention_count": 3,
        "next_offset": 2,
        "has_more": True,
    }
    monkeypatch.setattr(
        "openbrain.brain.views.get_entity_mentions", lambda *a, **k: page
    )
    resp = client.get(ENT_URL + "/mentions?offset=1&limit=1")
    body = resp.content.decode()
    assert resp.status_code == 200
    assert "/experience/55555555-5555-5555-5555-555555555555" in body
    # The Load more control advances to the next offset.
    assert "offset=2" in body


SEARCH_URL = "/search"


def _result_row():
    return {
        "id": "11111111-1111-1111-1111-111111111111",
        "content": "Met with Acme about the deal",
        "metadata": {},
        "captured_at": None,
        "occurred_at": None,
        "vec_score": 0.8,
        "lex_score": 0.4,
        "fused_score": 0.9,
        "mentioned_entities": [
            {
                "id": "33333333-3333-3333-3333-333333333333",
                "canonical_name": "Acme",
                "kind": "org",
            }
        ],
        "claim_count": 2,
    }


def test_search_requires_login(client):
    assert client.get(SEARCH_URL).status_code == 302


def test_search_empty_query_shows_form(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    resp = client.get(SEARCH_URL)
    body = resp.content.decode()
    assert resp.status_code == 200
    assert 'name="q"' in body


def test_search_full_page_renders_results_with_chips(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr(
        "openbrain.brain.views.search_experiences", lambda *a: [_result_row()]
    )
    resp = client.get(SEARCH_URL + "?q=acme")
    body = resp.content.decode()
    assert resp.status_code == 200
    assert "Acme" in body
    assert "/experience/11111111-1111-1111-1111-111111111111" in body
    assert "/entity/33333333-3333-3333-3333-333333333333" in body
    # Score chips carry a text label, not hue alone.
    assert "fused" in body and "vec" in body and "lex" in body
    assert 'name="q"' in body  # full page keeps the form


def test_search_context_show_more_when_full_page(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr(
        "openbrain.brain.views.search_experiences",
        lambda *a: [_result_row() for _ in range(10)],
    )
    resp = client.get(SEARCH_URL + "?q=acme")
    assert resp.context["show_more"] is True
    assert resp.context["limit"] == 10
    assert resp.context["next_limit"] == 20


def test_search_no_show_more_at_cap(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr(
        "openbrain.brain.views.search_experiences",
        lambda *a: [_result_row() for _ in range(50)],
    )
    resp = client.get(SEARCH_URL + "?q=acme&limit=50")
    assert resp.context["show_more"] is False
    assert resp.context["next_limit"] == 50


def test_search_context_viewer_is_user_pk(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    resp = client.get(SEARCH_URL)
    assert resp.context["viewer"] == str(member.pk)


def test_search_htmx_returns_results_partial_without_form(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr("openbrain.brain.views.search_experiences", lambda *a: [])
    resp = client.get(SEARCH_URL + "?q=nothingmatches", HTTP_HX_REQUEST="true")
    body = resp.content.decode()
    assert resp.status_code == 200
    assert "<form" not in body
    assert "nothingmatches" in body  # zero-result state echoes the query


def test_search_embedding_failure_degrades_gracefully(client, member, monkeypatch):
    from openbrain.brain.embeddings import EmbeddingError

    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)

    def boom(*a):
        raise EmbeddingError("service down")

    monkeypatch.setattr("openbrain.brain.views.search_experiences", boom)
    resp = client.get(SEARCH_URL + "?q=x")
    assert resp.status_code == 200
    assert "unavailable" in resp.content.decode().lower()


OWNED_ID = "11111111-1111-1111-1111-111111111111"
OTHER_ID = "22222222-2222-2222-2222-222222222222"


def _stub_owned_and_other(monkeypatch, member):
    owned = dict(_result_row(), id=OWNED_ID, owner=str(member.pk))
    other = dict(_result_row(), id=OTHER_ID, owner="someone-else")
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr(
        "openbrain.brain.views.search_experiences", lambda *a: [owned, other]
    )


def test_checkbox_only_for_owned_rows(client, member, monkeypatch):
    client.force_login(member)
    _stub_owned_and_other(monkeypatch, member)
    body = client.get(SEARCH_URL + "?q=acme").content.decode()
    assert body.count('data-testid="select-checkbox"') == 1
    assert f'data-select-id="{OWNED_ID}"' in body
    assert f'data-select-id="{OTHER_ID}"' not in body
    # Every row is addressable for removal after a retract, owned or not.
    assert f'data-result-id="{OWNED_ID}"' in body
    assert f'data-result-id="{OTHER_ID}"' in body


def test_select_toggle_and_bar_present_with_results(client, member, monkeypatch):
    client.force_login(member)
    _stub_owned_and_other(monkeypatch, member)
    body = client.get(SEARCH_URL + "?q=acme").content.decode()
    assert 'data-testid="select-toggle"' in body
    assert 'data-testid="retract-bar"' in body
    assert 'data-testid="select-cancel"' in body
    assert 'data-testid="retract-open"' in body
    assert "data-results-count>2<" in body


def test_select_toggle_and_bar_absent_without_results(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr("openbrain.brain.views.search_experiences", lambda *a: [])
    body = client.get(SEARCH_URL + "?q=acme").content.decode()
    assert 'data-testid="select-toggle"' not in body
    assert 'data-testid="retract-bar"' not in body


def test_show_more_link_uses_next_limit(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr(
        "openbrain.brain.views.search_experiences",
        lambda *a: [_result_row() for _ in range(10)],
    )
    body = client.get(SEARCH_URL + "?q=acme+co").content.decode()
    assert 'data-testid="show-more"' in body
    assert 'hx-get="/search?q=acme%20co&amp;limit=20"' in body


def test_show_more_absent_when_not_full_page(client, member, monkeypatch):
    client.force_login(member)
    _stub_owned_and_other(monkeypatch, member)
    body = client.get(SEARCH_URL + "?q=acme").content.decode()
    assert 'data-testid="show-more"' not in body


def test_search_page_sends_csrf_header(client, member, monkeypatch):
    client.force_login(member)
    _stub_owned_and_other(monkeypatch, member)
    body = client.get(SEARCH_URL + "?q=acme").content.decode()
    assert "X-CSRFToken" in body
    assert 'id="modal-host"' in body
    assert body.count('id="retract-status"') == 1
    assert "brain/select-mode.js" in body


RECENT_URL = "/recent"


def _feed_row(visibility="private", source="mcp", lat=None, lng=None):
    return {
        "id": "11111111-1111-1111-1111-111111111111",
        "snippet": "Met with Acme about the deal",
        "captured_at": None,
        "source": source,
        "visibility": visibility,
        "lat": lat,
        "lng": lng,
        "entities": [
            {
                "id": "33333333-3333-3333-3333-333333333333",
                "canonical_name": "Acme",
                "kind": "org",
            }
        ],
    }


def _feed_page(rows=None, has_more=False, next_offset=1):
    return {
        "experiences": rows if rows is not None else [_feed_row()],
        "has_more": has_more,
        "next_offset": next_offset,
    }


def _stub_recent_owned_and_other(monkeypatch, member, has_more=False):
    owned = dict(_feed_row(), id=OWNED_ID, owner=str(member.pk))
    other = dict(_feed_row(visibility="shared"), id=OTHER_ID, owner="someone-else")
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr(
        "openbrain.brain.views.get_recent_feed",
        lambda *a, **k: _feed_page(rows=[owned, other], has_more=has_more),
    )


@pytest.mark.parametrize("view", ["", "?view=timeline"])
def test_recent_checkbox_only_for_owned_rows(client, member, monkeypatch, view):
    client.force_login(member)
    _stub_recent_owned_and_other(monkeypatch, member)
    body = client.get(RECENT_URL + view).content.decode()
    assert body.count('data-testid="select-checkbox"') == 1
    assert f'data-select-id="{OWNED_ID}"' in body
    assert f'data-select-id="{OTHER_ID}"' not in body
    assert f'data-result-id="{OWNED_ID}"' in body
    assert f'data-result-id="{OTHER_ID}"' in body


@pytest.mark.parametrize("view", ["", "?view=timeline"])
def test_recent_select_mode_chrome_present(client, member, monkeypatch, view):
    client.force_login(member)
    _stub_recent_owned_and_other(monkeypatch, member)
    body = client.get(RECENT_URL + view).content.decode()
    assert "data-select-scope" in body
    assert 'data-testid="select-toggle"' in body
    assert 'data-testid="retract-bar"' in body
    assert "X-CSRFToken" in body
    assert 'id="modal-host"' in body
    assert body.count('id="retract-status"') == 1
    assert "brain/select-mode.js" in body


def test_recent_select_mode_absent_when_empty(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr(
        "openbrain.brain.views.get_recent_feed", lambda *a, **k: _feed_page(rows=[])
    )
    body = client.get(RECENT_URL).content.decode()
    assert 'data-testid="select-toggle"' not in body
    assert 'data-testid="retract-bar"' not in body


@pytest.mark.parametrize("view", ["", "&view=timeline"])
def test_recent_load_more_page_carries_checkboxes(client, member, monkeypatch, view):
    # Load-more appends rows outside a full render; they still need checkboxes
    # (so viewer must reach the partial) but must not repeat the bar or toggle.
    client.force_login(member)
    _stub_recent_owned_and_other(monkeypatch, member)
    body = client.get(
        RECENT_URL + "?offset=20" + view, HTTP_HX_REQUEST="true"
    ).content.decode()
    assert f'data-select-id="{OWNED_ID}"' in body
    assert 'data-testid="retract-bar"' not in body
    assert 'data-testid="select-toggle"' not in body


def test_recent_requires_login(client):
    assert client.get(RECENT_URL).status_code == 302


def test_recent_schema_unavailable_renders_friendly_page(client, member):
    client.force_login(member)
    resp = client.get(RECENT_URL)
    assert resp.status_code == 200
    assert b"not available" in resp.content.lower()


def test_recent_renders_feed_rows_with_badges_and_links(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr(
        "openbrain.brain.views.get_recent_feed",
        lambda *a, **k: _feed_page(rows=[_feed_row(visibility="shared")]),
    )
    body = client.get(RECENT_URL).content.decode()
    assert "Met with Acme about the deal" in body
    # Snippet links to the experience; entity tag links to entity detail.
    assert "/experience/11111111-1111-1111-1111-111111111111" in body
    assert "/entity/33333333-3333-3333-3333-333333333333" in body
    # Badges are color-independent: the word, not just a hue.
    assert "Shared" in body
    assert "mcp" in body  # source badge text


def test_recent_private_badge_shows_word(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr(
        "openbrain.brain.views.get_recent_feed",
        lambda *a, **k: _feed_page(rows=[_feed_row(visibility="private")]),
    )
    body = client.get(RECENT_URL).content.decode()
    assert "Private" in body


def _recent_body(client, monkeypatch, row):
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr(
        "openbrain.brain.views.get_recent_feed", lambda *a, **k: _feed_page(rows=[row])
    )
    return client.get(RECENT_URL).content.decode()


def test_recent_shows_location_chip_when_geotagged(client, member, monkeypatch):
    client.force_login(member)
    body = _recent_body(client, monkeypatch, _feed_row(lat=39.9526, lng=-75.1652))
    assert "39.9526, -75.1652" in body
    assert "https://maps.apple.com/?ll=39.952600,-75.165200" in body


def test_recent_omits_location_chip_without_coordinates(client, member, monkeypatch):
    client.force_login(member)
    body = _recent_body(client, monkeypatch, _feed_row())
    assert "maps.apple.com" not in body


def test_recent_shows_location_chip_at_zero_coordinates(client, member, monkeypatch):
    # 0.0 is the equator / prime meridian, not "no location" — a truthiness test
    # in the template would silently drop this row's chip.
    client.force_login(member)
    body = _recent_body(client, monkeypatch, _feed_row(lat=0.0, lng=0.0))
    assert "0.0000, 0.0000" in body


def test_recent_empty_state(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr(
        "openbrain.brain.views.get_recent_feed", lambda *a, **k: _feed_page(rows=[])
    )
    body = client.get(RECENT_URL).content.decode()
    assert "Capture a thought" in body


def test_recent_htmx_returns_feed_page_partial(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr(
        "openbrain.brain.views.get_recent_feed",
        lambda *a, **k: _feed_page(has_more=True, next_offset=20),
    )
    resp = client.get(RECENT_URL + "?offset=20", HTTP_HX_REQUEST="true")
    body = resp.content.decode()
    assert resp.status_code == 200
    # A partial: no page chrome (navbar) and no tabs header.
    assert "<nav" not in body
    # The Load more control advances to the next offset.
    assert "offset=20" in body
    assert "/experience/11111111-1111-1111-1111-111111111111" in body


def test_recent_no_load_more_on_last_page(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr(
        "openbrain.brain.views.get_recent_feed",
        lambda *a, **k: _feed_page(has_more=False),
    )
    resp = client.get(RECENT_URL, HTTP_HX_REQUEST="true")
    assert "Load more" not in resp.content.decode()


def _tl_row(id, captured_at, snippet="a timeline thought"):
    return {
        "id": id,
        "snippet": snippet,
        "captured_at": captured_at,
        "source": "mcp",
        "visibility": "private",
        "entities": [],
    }


def _tl_page(rows, has_more=False, next_offset=20):
    return {"experiences": rows, "has_more": has_more, "next_offset": next_offset}


def test_recent_timeline_renders_section_headers_and_omits_empty(
    client, member, monkeypatch
):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    now = timezone.now()
    rows = [
        _tl_row("11111111-1111-1111-1111-111111111111", now),  # Today
        _tl_row("22222222-2222-2222-2222-222222222222", now - timedelta(days=40)),
    ]
    monkeypatch.setattr(
        "openbrain.brain.views.get_recent_feed", lambda *a, **k: _tl_page(rows)
    )
    resp = client.get(RECENT_URL + "?view=timeline")
    body = resp.content.decode()
    assert resp.status_code == 200
    # Real headings grouped in labelled sections so the rotor lists buckets.
    assert '<section aria-labelledby="bucket-today"' in body
    assert 'id="bucket-today"' in body and ">Today<" in body
    assert ">Earlier<" in body
    # Empty buckets are omitted entirely.
    assert "Yesterday" not in body
    assert "This week" not in body
    assert "/experience/11111111-1111-1111-1111-111111111111" in body


def test_recent_timeline_loadmore_continuation_suppresses_duplicate_header(
    client, member, monkeypatch
):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    old = timezone.now() - timedelta(days=40)  # all fall in Earlier
    rows = [_tl_row("33333333-3333-3333-3333-333333333333", old)]
    monkeypatch.setattr(
        "openbrain.brain.views.get_recent_feed",
        lambda *a, **k: _tl_page(rows, has_more=True, next_offset=40),
    )
    resp = client.get(
        RECENT_URL + "?view=timeline&offset=20&cont=earlier", HTTP_HX_REQUEST="true"
    )
    body = resp.content.decode()
    assert resp.status_code == 200
    # Continuing the prior page's bucket: no new header/section, rows append OOB.
    assert "<h2" not in body
    assert "bucket-earlier" not in body
    assert 'hx-swap-oob="beforeend:#rows-earlier"' in body
    # Load-more keeps paging, still continuing the same bucket.
    assert "offset=40" in body
    assert "cont=earlier" in body


def test_recent_timeline_loadmore_new_bucket_emits_section(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    old = timezone.now() - timedelta(days=40)  # Earlier
    rows = [_tl_row("44444444-4444-4444-4444-444444444444", old)]
    monkeypatch.setattr(
        "openbrain.brain.views.get_recent_feed", lambda *a, **k: _tl_page(rows)
    )
    # Prior page ended in This week; this page opens a fresh Earlier section.
    resp = client.get(
        RECENT_URL + "?view=timeline&offset=20&cont=this-week", HTTP_HX_REQUEST="true"
    )
    body = resp.content.decode()
    assert resp.status_code == 200
    assert '<section aria-labelledby="bucket-earlier"' in body
    assert ">Earlier<" in body
    assert "hx-swap-oob" not in body


def test_recent_timeline_empty_state(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr(
        "openbrain.brain.views.get_recent_feed", lambda *a, **k: _tl_page([])
    )
    body = client.get(RECENT_URL + "?view=timeline").content.decode()
    assert "Capture a thought" in body


def test_recent_navbar_marks_active_item(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr(
        "openbrain.brain.views.get_recent_feed", lambda *a, **k: _feed_page(rows=[])
    )
    body = client.get(RECENT_URL).content.decode()
    # The shared navbar exposes the suite's destinations; Recent is current.
    assert 'aria-current="page"' in body
    assert "Activity" in body and "Review" in body and "Search" in body


# --- /activity (#136): superuser-gated change-event audit log ----------------

ACTIVITY_URL = "/activity"


@pytest.fixture
def admin(django_user_model):
    return django_user_model.objects.create_superuser(email="a@example.com")


def _event(
    change_type="supersede",
    change_label="Superseded",
    chip_class="is-warning is-light",
    target=None,
    secondary=None,
    actor=None,
    has_diff=True,
):
    return {
        "id": "ce-1",
        "change_type": change_type,
        "change_label": change_label,
        "chip_class": chip_class,
        "target": target
        or {
            "kind": "experience",
            "id": "11111111-1111-1111-1111-111111111111",
            "href": "/experience/11111111-1111-1111-1111-111111111111",
            "label": "Met with Acme about the deal",
        },
        "secondary": secondary,
        "actor": actor or {"kind": "human", "label": "You (web)", "is_auto": False},
        "reason": "supersede (cosine 0.50)",
        "created_at": None,
        "before": {"content": "old"},
        "after": {"content": "new"},
        "before_pretty": '{\n  "content": "old"\n}',
        "after_pretty": '{\n  "content": "new"\n}',
        "has_diff": has_diff,
    }


def _activity_page(events=None, has_more=False, next_offset=1):
    return {
        "events": events if events is not None else [_event()],
        "has_more": has_more,
        "next_offset": next_offset,
        "feed_limit": 20,
    }


def test_activity_requires_login(client):
    assert client.get(ACTIVITY_URL).status_code == 302


def test_activity_schema_unavailable_renders_friendly_page(client, admin):
    client.force_login(admin)
    resp = client.get(ACTIVITY_URL)
    assert resp.status_code == 200
    assert b"not available" in resp.content.lower()


def test_activity_forbidden_for_non_superuser(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr(
        "openbrain.brain.views.get_activity", lambda *a, **k: _activity_page()
    )
    assert client.get(ACTIVITY_URL).status_code == 403


def test_activity_renders_event_rows_for_superuser(client, admin, monkeypatch):
    client.force_login(admin)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr(
        "openbrain.brain.views.get_activity", lambda *a, **k: _activity_page()
    )
    body = client.get(ACTIVITY_URL).content.decode()
    # Chip carries the WORD (not color alone) and the target links through.
    assert "Superseded" in body
    assert "/experience/11111111-1111-1111-1111-111111111111" in body
    # The before/after expander is a native <details>.
    assert "<details" in body and "Show change" in body


def test_activity_merge_links_both_source_and_survivor(client, admin, monkeypatch):
    client.force_login(admin)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    event = _event(
        change_type="merge",
        change_label="Merged",
        chip_class="is-link is-light",
        target={
            "kind": "entity",
            "id": "aaaa",
            "href": "/entity/aaaa",
            "label": "Acme",
        },
        secondary={"href": "/entity/bbbb", "label": "Acme Inc"},
    )
    monkeypatch.setattr(
        "openbrain.brain.views.get_activity",
        lambda *a, **k: _activity_page(events=[event]),
    )
    body = client.get(ACTIVITY_URL).content.decode()
    assert "/entity/aaaa" in body and "/entity/bbbb" in body
    assert "Acme Inc" in body


def test_activity_worker_event_shows_auto_marker(client, admin, monkeypatch):
    client.force_login(admin)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    event = _event(
        change_type="retract",
        change_label="Retracted",
        actor={
            "kind": "consolidation",
            "label": "Consolidation worker",
            "is_auto": True,
        },
    )
    monkeypatch.setattr(
        "openbrain.brain.views.get_activity",
        lambda *a, **k: _activity_page(events=[event]),
    )
    body = client.get(ACTIVITY_URL).content.decode()
    assert "Consolidation worker" in body
    assert "auto" in body


def test_activity_empty_state(client, admin, monkeypatch):
    client.force_login(admin)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr(
        "openbrain.brain.views.get_activity", lambda *a, **k: _activity_page(events=[])
    )
    body = client.get(ACTIVITY_URL).content.decode()
    assert "No changes recorded yet" in body


def test_activity_htmx_returns_page_partial(client, admin, monkeypatch):
    client.force_login(admin)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr(
        "openbrain.brain.views.get_activity",
        lambda *a, **k: _activity_page(has_more=True, next_offset=20),
    )
    resp = client.get(ACTIVITY_URL + "?offset=20", HTTP_HX_REQUEST="true")
    body = resp.content.decode()
    assert resp.status_code == 200
    assert "<nav" not in body  # a partial — no page chrome
    assert "offset=20" in body  # Load-more advances


def test_activity_no_load_more_on_last_page(client, admin, monkeypatch):
    client.force_login(admin)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr(
        "openbrain.brain.views.get_activity",
        lambda *a, **k: _activity_page(has_more=False),
    )
    resp = client.get(ACTIVITY_URL, HTTP_HX_REQUEST="true")
    assert "activity-more" not in resp.content.decode()


# --- /review (#137): superuser-gated review workbench -------------------------

REVIEW_URL = "/review"


def _counts(**over):
    base = {
        "merge_candidates": 0,
        "low_confidence_claims": 0,
        "contradictions": 0,
        "disambiguations": 0,
        "proposed_corrections": 0,
    }
    base.update(over)
    base["total"] = sum(base.values())
    return base


def _merge_row(rid="mc-1"):
    return {
        "id": rid,
        "entity_a": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        "entity_b": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
        "entity_a_name": "Acme",
        "entity_a_kind": "org",
        "entity_a_count": 12,
        "entity_b_name": "Acme Inc",
        "entity_b_kind": "org",
        "entity_b_count": 2,
        "similarity": 0.82,
        "created_at": None,
    }


def _correction_row(rid="pc-1"):
    return {
        "id": rid,
        "target_kind": "entity",
        "target_id": "cccccccc-cccc-cccc-cccc-cccccccccccc",
        "suggested_change": {"action": "rename", "new_canonical_name": "Right"},
        "reason": "typo",
        "created_at": None,
    }


def _contradiction_row(cid="cl-1"):
    return {
        "claim_id": cid,
        "superseded_by": "dddddddd-dddd-dddd-dddd-dddddddddddd",
        "subject_id": "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee",
        "subject_name": "Acme",
        "predicate": "works_at",
    }


def _patch_review(monkeypatch, *, counts, queue=None, deferred=0):
    """Make the /review view + badge context processor render against canned data."""
    queue = queue or {}

    def _review_queue(kind="all", **_):
        full = {
            "merge_candidates": [],
            "merge_candidates_deferred": deferred,
            "low_confidence_claims": [],
            "contradictions": [],
            "disambiguations": [],
            "proposed_corrections": [],
        }
        if kind == "all":
            full.update(queue)
        elif kind in queue:
            full[kind] = queue[kind]
        return full

    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr("openbrain.brain.views.pending_reviews", lambda: counts)
    monkeypatch.setattr("openbrain.brain.views.review_queue", _review_queue)
    monkeypatch.setattr(
        "openbrain.brain.views.attach_entity_names", lambda rows, surface: rows
    )
    # Badge is rendered by the context processor on full-page loads.
    monkeypatch.setattr(
        "openbrain.brain.context_processors.brain_schema_present", lambda: True
    )
    monkeypatch.setattr(
        "openbrain.brain.context_processors.pending_reviews", lambda: counts
    )


def test_review_requires_login(client):
    assert client.get(REVIEW_URL).status_code == 302


def test_review_schema_unavailable_renders_friendly_page(client, admin):
    client.force_login(admin)
    resp = client.get(REVIEW_URL)
    assert resp.status_code == 200
    assert b"not available" in resp.content.lower()


def test_review_forbidden_for_non_superuser(client, member, monkeypatch):
    client.force_login(member)
    _patch_review(monkeypatch, counts=_counts(merge_candidates=1))
    assert client.get(REVIEW_URL).status_code == 403


def test_review_renders_tabs_and_badge_for_superuser(client, admin, monkeypatch):
    client.force_login(admin)
    _patch_review(
        monkeypatch,
        counts=_counts(merge_candidates=2, proposed_corrections=1),
        queue={"merge_candidates": [_merge_row()]},
    )
    body = client.get(REVIEW_URL).content.decode()
    # Default active surface is the first non-empty one (merge candidates here).
    assert "Acme" in body and "Acme Inc" in body
    # Navbar badge carries the total (3) as a danger tag.
    assert 'id="review-badge"' in body
    assert "tag is-danger is-rounded" in body
    assert ">3<" in body


def test_review_merge_surface_shows_deferred_note(client, admin, monkeypatch):
    client.force_login(admin)
    _patch_review(
        monkeypatch,
        counts=_counts(merge_candidates=1),
        queue={"merge_candidates": [_merge_row()]},
        deferred=41,
    )
    body = client.get(REVIEW_URL).content.decode()
    assert "41 low-impact pairs deferred" in body


def test_review_merge_surface_omits_deferred_note_when_zero(client, admin, monkeypatch):
    client.force_login(admin)
    _patch_review(
        monkeypatch,
        counts=_counts(merge_candidates=1),
        queue={"merge_candidates": [_merge_row()]},
    )
    body = client.get(REVIEW_URL).content.decode()
    assert "low-impact" not in body


def test_review_merge_row_has_confirm_reject_with_a11y_labels(
    client, admin, monkeypatch
):
    client.force_login(admin)
    _patch_review(
        monkeypatch,
        counts=_counts(merge_candidates=1),
        queue={"merge_candidates": [_merge_row()]},
    )
    body = client.get(REVIEW_URL).content.decode()
    # Decision buttons use text labels, never icon-only, and name the target.
    assert "aria-label" in body
    assert "Acme" in body  # the labels spell out the entities
    # #155: the row buttons are recolored to equal-weight neutral — Merge… is a
    # neutral is-link, Keep separate sheds the is-danger red that framed the safe
    # no-op as dangerous.
    assert "is-link" in body
    assert "is-danger is-light" not in body


def test_review_merge_row_shows_counts_reversibility_and_evidence_toggle(
    client, admin, monkeypatch
):
    client.force_login(admin)
    _patch_review(
        monkeypatch,
        counts=_counts(merge_candidates=1),
        queue={"merge_candidates": [_merge_row()]},
    )
    body = client.get(REVIEW_URL).content.decode()
    # Mention counts render as plain text next to each name (a11y: not color-only).
    assert "(12)" in body and "(2)" in body
    # One quiet line tells the user the merge is reversible.
    assert "reversible" in body.lower()
    # Evidence toggle is a real button with aria-expanded that lazy-loads once.
    assert 'aria-expanded="false"' in body
    assert 'hx-get="/review/merge_candidates/mc-1/evidence"' in body
    assert 'hx-trigger="click once"' in body
    assert 'id="evidence-mc-1"' in body


def test_review_merge_row_shows_stakes(client, admin, monkeypatch):
    client.force_login(admin)
    row = {**_merge_row(), "stakes_notes": 12, "stakes_claims": 1}
    _patch_review(
        monkeypatch,
        counts=_counts(merge_candidates=1),
        queue={"merge_candidates": [row]},
    )
    body = client.get(REVIEW_URL).content.decode()
    assert body.count('data-testid="merge-stakes"') == 1
    assert 'data-notes="12"' in body and 'data-claims="1"' in body
    # Computed counts with their pluralization.
    assert "12 notes, 1 claim at stake" in body


def test_review_merge_row_without_stakes_omits_marker(client, admin, monkeypatch):
    client.force_login(admin)
    _patch_review(
        monkeypatch,
        counts=_counts(merge_candidates=1),
        queue={"merge_candidates": [_merge_row()]},
    )
    body = client.get(REVIEW_URL).content.decode()
    assert 'data-testid="merge-stakes"' not in body


def test_review_merge_deferred_note_has_test_id(client, admin, monkeypatch):
    client.force_login(admin)
    _patch_review(
        monkeypatch,
        counts=_counts(merge_candidates=1),
        queue={"merge_candidates": [_merge_row()]},
        deferred=3,
    )
    body = client.get(REVIEW_URL).content.decode()
    assert body.count('data-testid="merge-deferred-note"') == 1


# --- /review/merge_candidates/<id>/evidence (#155) ----------------------------

EVIDENCE_URL = "/review/merge_candidates/aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa/evidence"


def _evidence():
    return {
        "a": {
            "id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            "name": "Acme",
            "experiences": [
                {
                    "experience_id": "11111111-1111-1111-1111-111111111111",
                    "captured_at": None,
                    "occurred_at": None,
                    "surface_form": "Acme",
                    # Pre-escaped HTML from format_excerpt: the <mark> must survive
                    # to the page, not be re-escaped into visible &lt;mark&gt;.
                    "content_excerpt": "Met <mark>Acme</mark> about the renewal.",
                }
            ],
        },
        "b": {
            "id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
            "name": "Acme Inc",
            "experiences": [],
        },
    }


def test_evidence_requires_login(client):
    assert client.get(EVIDENCE_URL).status_code == 302


def test_evidence_forbidden_for_non_superuser(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    assert client.get(EVIDENCE_URL).status_code == 403


def test_evidence_renders_experiences_and_empty_side(client, admin, monkeypatch):
    client.force_login(admin)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr(
        "openbrain.brain.views.merge_candidate_evidence",
        lambda viewer, cid: _evidence(),
    )
    body = client.get(EVIDENCE_URL).content.decode()
    # Excerpt HTML passes through unescaped (|safe) so the <mark> highlight renders.
    assert "Met <mark>Acme</mark> about the renewal." in body
    assert "&lt;mark&gt;" not in body
    assert "Acme" in body and "Acme Inc" in body
    # The side with no readable experiences says so rather than rendering blank.
    assert "No readable examples" in body


def test_review_display_only_surface_has_deeplink_no_action_buttons(
    client, admin, monkeypatch
):
    client.force_login(admin)
    _patch_review(
        monkeypatch,
        counts=_counts(contradictions=1),
        queue={"contradictions": [_contradiction_row()]},
    )
    body = client.get(REVIEW_URL + "?surface=contradictions").content.decode()
    # Deep-links to the subject entity; no inline confirm/resolve button.
    assert "/entity/eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee" in body
    assert "Acme" in body
    assert "hx-post" not in body


def test_review_inbox_zero_when_all_clear(client, admin, monkeypatch):
    client.force_login(admin)
    _patch_review(monkeypatch, counts=_counts())
    body = client.get(REVIEW_URL).content.decode()
    assert "Inbox zero" in body
    # Badge suppressed entirely at zero.
    assert "tag is-danger is-rounded" not in body


# --- /review action POST -----------------------------------------------------


def _action_url(surface, rid, action):
    return f"/review/{surface}/{rid}/{action}"


def test_review_action_requires_superuser(client, member, monkeypatch):
    client.force_login(member)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    resp = client.post(
        _action_url(
            "merge_candidates", "11111111-1111-1111-1111-111111111111", "reject"
        )
    )
    assert resp.status_code == 403


def test_review_action_get_not_allowed(client, admin, monkeypatch):
    client.force_login(admin)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    resp = client.get(
        _action_url(
            "merge_candidates", "11111111-1111-1111-1111-111111111111", "reject"
        )
    )
    assert resp.status_code == 405


def test_review_action_unknown_surface_or_action_is_400(client, admin, monkeypatch):
    client.force_login(admin)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    resp = client.post(
        _action_url("bogus", "11111111-1111-1111-1111-111111111111", "reject")
    )
    assert resp.status_code == 400
    resp = client.post(
        _action_url(
            "merge_candidates", "11111111-1111-1111-1111-111111111111", "frobnicate"
        )
    )
    assert resp.status_code == 400


def test_review_action_confirm_merge_swaps_row_and_oob_badge(
    client, admin, monkeypatch
):
    client.force_login(admin)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    captured = {}

    def _resolve(candidate_id, decision, *, winner_id=None, **kw):
        captured.update(id=candidate_id, decision=decision, winner_id=winner_id)
        return {"id": candidate_id, "decision": decision, "status": "merged"}

    monkeypatch.setattr("openbrain.brain.views.resolve_merge_candidate", _resolve)
    monkeypatch.setattr(
        "openbrain.brain.views.pending_reviews", lambda: _counts(merge_candidates=1)
    )
    rid = "11111111-1111-1111-1111-111111111111"
    win = "22222222-2222-2222-2222-222222222222"
    resp = client.post(
        _action_url("merge_candidates", rid, "confirm"), {"winner_id": win}
    )
    assert resp.status_code == 200
    assert captured == {"id": rid, "decision": "confirm", "winner_id": win}
    body = resp.content.decode()
    # The row is swapped to a resolved state and the badge updates out-of-band.
    assert 'hx-swap-oob="true"' in body
    assert 'id="review-badge"' in body


def test_review_action_idempotent_already_handled_not_500(client, admin, monkeypatch):
    client.force_login(admin)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)

    def _raise(*a, **k):
        raise ValueError("resolve_merge_candidate: candidate X is already merged")

    monkeypatch.setattr("openbrain.brain.views.resolve_merge_candidate", _raise)
    monkeypatch.setattr("openbrain.brain.views.pending_reviews", lambda: _counts())
    resp = client.post(
        _action_url(
            "merge_candidates", "11111111-1111-1111-1111-111111111111", "reject"
        )
    )
    assert resp.status_code == 200
    assert "already handled" in resp.content.decode().lower()


def _experience_correction_row(rid="pc-9"):
    return {
        "id": rid,
        "target_kind": "experience",
        "target_id": "ffffffff-ffff-ffff-ffff-ffffffffffff",
        "suggested_change": {"action": "delete", "note": "duplicate note"},
        "reason": "superseded by a correction note",
        "created_at": None,
        "target_excerpt": "Visited Rome on 2026-03-25",
    }


def test_review_action_refusal_shows_could_not_apply_and_keeps_row(
    client, admin, monkeypatch
):
    from openbrain.brain.exceptions import ReviewActionRefused

    client.force_login(admin)
    rid = "11111111-1111-1111-1111-111111111111"
    _patch_review(
        monkeypatch,
        counts=_counts(proposed_corrections=1),
        queue={"proposed_corrections": [_experience_correction_row(rid)]},
    )
    monkeypatch.setattr(
        "openbrain.brain.views.attach_correction_targets", lambda rows, viewer: rows
    )

    def _raise(*a, **k):
        raise ReviewActionRefused("plan_correction_dispatch: unknown action 'archive'")

    monkeypatch.setattr("openbrain.brain.views.resolve_correction", _raise)
    resp = client.post(_action_url("proposed_corrections", rid, "apply"))
    assert resp.status_code == 200
    body = resp.content.decode()
    assert 'data-testid="review-action-error"' in body
    # The refused action is named, but the internal service prefix is not.
    assert "archive" in body
    assert "plan_correction_dispatch" not in body
    assert "already handled" not in body.lower()
    assert "✓" not in body
    # The row is still the pending card: its decision buttons are back.
    assert f'id="review-item-{rid}"' in body
    assert f"/review/proposed_corrections/{rid}/reject" in body


def test_review_action_passes_viewer_to_resolve_correction(client, admin, monkeypatch):
    client.force_login(admin)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr("openbrain.brain.views.pending_reviews", lambda: _counts())
    captured = {}

    def _resolve(pid, decision, **kw):
        captured.update(kw)
        return {"id": pid, "decision": decision, "status": "applied"}

    monkeypatch.setattr("openbrain.brain.views.resolve_correction", _resolve)
    client.post(
        _action_url(
            "proposed_corrections", "11111111-1111-1111-1111-111111111111", "apply"
        )
    )
    assert captured["viewer"] == str(admin.pk)


def test_review_experience_correction_card_shows_excerpt_note_and_reason(
    client, admin, monkeypatch
):
    client.force_login(admin)
    row = _experience_correction_row()
    _patch_review(
        monkeypatch,
        counts=_counts(proposed_corrections=1),
        queue={"proposed_corrections": [row]},
    )
    seen = {}

    def _attach(rows, viewer):
        seen["viewer"] = viewer
        return rows

    monkeypatch.setattr("openbrain.brain.views.attach_correction_targets", _attach)
    body = client.get(REVIEW_URL + "?surface=proposed_corrections").content.decode()
    assert seen["viewer"] == str(admin.pk)
    assert _note_href(row["target_id"], "proposed_corrections") in body
    assert 'data-testid="correction-target-excerpt"' in body
    assert row["target_excerpt"] in body
    assert row["suggested_change"]["note"] in body
    assert row["reason"] in body


def test_review_action_confirm_merge_requires_winner(client, admin, monkeypatch):
    client.force_login(admin)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr("openbrain.brain.views.pending_reviews", lambda: _counts())
    resp = client.post(
        _action_url(
            "merge_candidates", "11111111-1111-1111-1111-111111111111", "confirm"
        )
    )
    assert resp.status_code == 400


# --- #143 S2: card guidance, low-confidence actions, hidden contradictions ----

LOW_CID = "33333333-3333-3333-3333-333333333333"


def _low_claim_row(cid=LOW_CID):
    return {
        "claim_id": cid,
        "subject_id": "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee",
        "subject_name": "Ada",
        "predicate": "other",
        "predicate_detail": "mentored",
        "object_id": "dddddddd-dddd-dddd-dddd-dddddddddddd",
        "object_name": "Babbage",
        "object_literal": None,
        "confidence": 0.31,
        "support_kind": "inferred",
        "source_id": "ffffffff-ffff-ffff-ffff-ffffffffffff",
        "source_excerpt": "Ada mentored Babbage at the lab",
    }


def test_review_contradictions_tab_hidden_when_empty(client, admin, monkeypatch):
    client.force_login(admin)
    _patch_review(
        monkeypatch,
        counts=_counts(merge_candidates=1),
        queue={"merge_candidates": [_merge_row()]},
    )
    body = client.get(REVIEW_URL).content.decode()
    assert "surface=contradictions" not in body
    assert "surface=low_confidence_claims" in body


def test_review_contradictions_tab_shown_when_nonempty(client, admin, monkeypatch):
    client.force_login(admin)
    _patch_review(
        monkeypatch,
        counts=_counts(merge_candidates=1, contradictions=2),
        queue={"merge_candidates": [_merge_row()]},
    )
    assert "surface=contradictions" in client.get(REVIEW_URL).content.decode()


def test_review_low_confidence_card_has_statement_excerpt_and_buttons(
    client, admin, monkeypatch
):
    client.force_login(admin)
    _patch_review(
        monkeypatch,
        counts=_counts(low_confidence_claims=1),
        queue={"low_confidence_claims": [_low_claim_row()]},
    )
    seen = {}

    def _details(rows, viewer):
        seen["viewer"] = viewer
        return rows

    monkeypatch.setattr("openbrain.brain.views.attach_claim_details", _details)
    body = client.get(REVIEW_URL + "?surface=low_confidence_claims").content.decode()
    assert seen["viewer"] == str(admin.pk)
    assert 'data-testid="claim-statement"' in body
    assert "mentored" in body and "Babbage" in body
    assert _note_href(NOTE, "low_confidence_claims") in body
    assert f"/review/low_confidence_claims/{LOW_CID}/confirm" in body
    assert f"/review/low_confidence_claims/{LOW_CID}/retract" in body
    assert 'data-testid="review-if-skipped" data-kind="claim_stays_live"' in body


def test_review_disambiguation_card_shows_skip_default(client, admin, monkeypatch):
    client.force_login(admin)
    row = {
        "token": "44444444-4444-4444-4444-444444444444",
        "question": "Which Karen?",
        "options": [{"label": "Karen A"}, {"label": "Karen B"}],
        "created_at": None,
    }
    _patch_review(
        monkeypatch,
        counts=_counts(disambiguations=1),
        queue={"disambiguations": [row]},
    )
    monkeypatch.setattr(
        "openbrain.brain.services.reviews._disambiguation_bindings", lambda rows: {}
    )
    body = client.get(REVIEW_URL + "?surface=disambiguations").content.decode()
    assert 'data-testid="review-if-skipped" data-kind="nothing_changes"' in body
    assert body.count('data-testid="review-effect"') == 2


def test_review_merge_and_correction_cards_carry_guidance(client, admin, monkeypatch):
    client.force_login(admin)
    _patch_review(
        monkeypatch,
        counts=_counts(merge_candidates=1),
        queue={"merge_candidates": [_merge_row()]},
    )
    body = client.get(REVIEW_URL).content.decode()
    assert 'data-testid="review-if-skipped" data-kind="stay_separate"' in body

    _patch_review(
        monkeypatch,
        counts=_counts(proposed_corrections=1),
        queue={"proposed_corrections": [_correction_row()]},
    )
    body = client.get(REVIEW_URL + "?surface=proposed_corrections").content.decode()
    assert 'data-testid="review-effect" data-kind="rename"' in body
    assert 'data-testid="review-if-skipped" data-kind="nothing_changes"' in body


@pytest.mark.parametrize(
    "action,target", [("confirm", "confirm_claim"), ("retract", "retract_claim")]
)
def test_review_action_routes_low_confidence_claim(
    client, admin, monkeypatch, action, target
):
    client.force_login(admin)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr("openbrain.brain.views.pending_reviews", lambda: _counts())
    calls = []

    def _service(claim_id, reason, *, created_by):
        calls.append((claim_id, created_by, bool(reason.strip())))
        return {"claim_id": claim_id}

    monkeypatch.setattr(f"openbrain.brain.views.{target}", _service)
    resp = client.post(_action_url("low_confidence_claims", LOW_CID, action))
    assert resp.status_code == 200
    assert calls == [(LOW_CID, f"ui-session:{admin.pk}", True)]
    assert 'data-testid="review-action-error"' not in resp.content.decode()


def test_review_action_refused_claim_gone_shows_banner_without_buttons(
    client, admin, monkeypatch
):
    from openbrain.brain.exceptions import ReviewActionRefused

    client.force_login(admin)
    _patch_review(monkeypatch, counts=_counts())
    monkeypatch.setattr(
        "openbrain.brain.views.attach_claim_details", lambda rows, viewer: rows
    )

    def _raise(*a, **k):
        raise ReviewActionRefused("this claim was retracted")

    monkeypatch.setattr("openbrain.brain.views.confirm_claim", _raise)
    resp = client.post(_action_url("low_confidence_claims", LOW_CID, "confirm"))
    body = resp.content.decode()
    assert 'data-testid="review-action-error"' in body
    assert "/review/low_confidence_claims/" not in body
    assert "already handled" not in body.lower()


# --- /review provisional-bind checklist (#143 S3) -----------------------------

BULK_URL = "/review/disambiguations/bulk"
G1 = "11111111-1111-1111-1111-111111111111"
G2 = "22222222-2222-2222-2222-222222222222"
G3 = "33333333-3333-3333-3333-333333333333"


def _group(tokens, surface, guessed, flag=None):
    return {
        "tokens": tokens,
        "count": len(tokens),
        "surface": surface,
        "guessed_id": "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee",
        "guessed_name": guessed,
        "entity_kind": "concept",
        "flag": flag,
        "marked": flag is not None,
        "excerpts": [{"id": "ffffffff-ffff-ffff-ffff-ffffffffffff", "excerpt": "src"}],
        "guidance": None,
    }


def _checklist(groups, total=None):
    return {
        "groups": groups,
        "total_groups": total if total is not None else len(groups),
        "total_guesses": sum(g["count"] for g in groups),
        "shown": len(groups),
        "query": "",
    }


def _patch_checklist(monkeypatch, groups, plain=(), total=None):
    seen = {}

    def _bind_checklist(rows, viewer, *, query=None, limit=50):
        seen["viewer"], seen["query"] = viewer, query
        return list(plain), _checklist(groups, total)

    monkeypatch.setattr("openbrain.brain.views.bind_checklist", _bind_checklist)
    return seen


HARD = {"kind": "numbers", "reason": "numbers differ: 26 vs 27", "hard": True}


def test_review_disambiguations_render_binds_as_checklist(client, admin, monkeypatch):
    client.force_login(admin)
    _patch_review(monkeypatch, counts=_counts(disambiguations=3))
    seen = _patch_checklist(
        monkeypatch,
        [
            _group([G1], "iOS 26", "iOS 27", HARD),
            _group([G2, G3], "POST /capture", "POST /capture endpoint"),
        ],
        total=120,
    )
    body = client.get(REVIEW_URL + "?surface=disambiguations&q=ios").content.decode()
    assert seen == {"viewer": str(admin.pk), "query": "ios"}
    assert body.count('data-testid="guess-row"') == 2
    assert body.count('data-testid="guess-flag"') == 1
    assert body.count('data-testid="guess-mark"') == 2
    assert f'value="{G2},{G3}"' in body
    assert 'data-testid="guess-count"' in body
    # Counts are guesses, not rows: the unmarked row holds two.
    assert 'data-testid="reject-count">1<' in body
    assert 'data-testid="confirm-count">2<' in body
    assert 'data-testid="guess-showing"' in body and "120" in body
    assert 'data-testid="guess-keys-hint"' in body
    marked = body.split(f'id="review-item-{G1}"')[1].split('id="review-item-')[0]
    unmarked = body.split(f'id="review-item-{G2}"')[1]
    assert "checked" in marked.split("guess-mark")[1].split(">")[0]
    assert "checked" not in unmarked.split("guess-mark")[1].split(">")[0]


def test_review_disambiguations_keep_plain_questions_as_cards(
    client, admin, monkeypatch
):
    client.force_login(admin)
    plain = {
        "token": "44444444-4444-4444-4444-444444444444",
        "question": "Which Karen?",
        "options": [{"label": "Karen A"}, {"label": "Karen B"}],
        "created_at": None,
    }
    _patch_review(monkeypatch, counts=_counts(disambiguations=2))
    _patch_checklist(monkeypatch, [_group([G1], "iOS 26", "iOS 27", HARD)], [plain])
    monkeypatch.setattr(
        "openbrain.brain.services.reviews._disambiguation_bindings", lambda rows: {}
    )
    body = client.get(REVIEW_URL + "?surface=disambiguations").content.decode()
    assert body.count('data-testid="guess-row"') == 1
    assert f"/review/disambiguations/{plain['token']}/resolve" in body


def _patch_bulk(monkeypatch, results=()):
    calls = []

    def _resolve(confirm, reject, *, reject_groups=None):
        calls.append((confirm, reject, reject_groups))
        return list(results)

    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr("openbrain.brain.views.pending_reviews", lambda: _counts())
    monkeypatch.setattr("openbrain.brain.views.resolve_provisional_binds", _resolve)
    monkeypatch.setattr(
        "openbrain.brain.views.review_queue",
        lambda kind="all", **_: {"disambiguations": []},
    )
    _patch_checklist(monkeypatch, [])
    return calls


def test_bulk_guesses_confirms_shown_minus_rejected(client, admin, monkeypatch):
    client.force_login(admin)
    calls = _patch_bulk(
        monkeypatch,
        [
            {"token": G1, "choice": "reject", "outcome": "rejected", "reason": None},
            {"token": G2, "choice": "confirm", "outcome": "confirmed", "reason": None},
            {"token": G3, "choice": "confirm", "outcome": "confirmed", "reason": None},
        ],
    )
    resp = client.post(BULK_URL, {"shown": [G1, f"{G2},{G3}"], "reject": [G1]})
    body = resp.content.decode()
    assert resp.status_code == 200
    assert calls == [([G2, G3], [], [[G1]])]
    assert 'data-confirmed="2"' in body and 'data-rejected="1"' in body
    assert 'hx-swap-oob="true"' in body


def test_bulk_guesses_reports_failures_per_row(client, admin, monkeypatch):
    client.force_login(admin)
    _patch_bulk(
        monkeypatch,
        [
            {
                "token": G1,
                "choice": "reject",
                "outcome": "refused",
                "reason": "split_mention: source_entity_id "
                f"{G3} is merged into {G2}; unmerge it first",
                "surface": "prod env",
            },
            {
                "token": G2,
                "choice": "confirm",
                "outcome": "already_handled",
                "reason": None,
                "surface": "dev env",
            },
        ],
    )
    body = client.post(BULK_URL, {"shown": [G1, G2], "reject": [G1]}).content.decode()
    assert 'data-testid="bulk-issue" data-kind="refused"' in body
    assert 'data-testid="bulk-issue" data-kind="already_handled"' in body
    assert "prod env" in body and "dev env" in body
    assert G3 not in body
    assert "split_mention" not in body and "source_entity_id" not in body


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"shown": ["not-a-uuid"]},
        {"shown": [f"{G1},nope"]},
        {"shown": [G1], "reject": [G2]},
        {"reject": [G1]},
    ],
)
def test_bulk_guesses_rejects_malformed_input(client, admin, monkeypatch, data):
    client.force_login(admin)
    calls = _patch_bulk(monkeypatch)
    assert client.post(BULK_URL, data).status_code == 400
    assert calls == []


def test_bulk_guesses_rejects_oversized_batch(client, admin, monkeypatch):
    import uuid

    client.force_login(admin)
    calls = _patch_bulk(monkeypatch)
    tokens = ",".join(str(uuid.uuid4()) for _ in range(1001))
    assert client.post(BULK_URL, {"shown": [tokens]}).status_code == 400
    assert calls == []


def test_bulk_guesses_is_post_only_and_superuser_only(
    client, admin, member, monkeypatch
):
    calls = _patch_bulk(monkeypatch)
    client.force_login(admin)
    assert client.get(BULK_URL).status_code == 405
    client.force_login(member)
    assert client.post(BULK_URL, {"shown": [G1]}).status_code == 403
    assert calls == []


def test_review_disambiguations_filter_with_no_match_says_so(
    client, admin, monkeypatch
):
    client.force_login(admin)
    _patch_review(monkeypatch, counts=_counts(disambiguations=1))

    def _bind_checklist(rows, viewer, *, query=None, limit=50):
        return [], {**_checklist([]), "query": query}

    monkeypatch.setattr("openbrain.brain.views.bind_checklist", _bind_checklist)
    body = client.get(REVIEW_URL + "?surface=disambiguations&q=zzz").content.decode()
    assert 'data-testid="guess-checklist"' in body
    assert 'data-testid="guess-row"' not in body
    assert "Nothing pending in this surface" not in body


def test_review_checklist_styles_soft_flags_apart_from_hard(client, admin, monkeypatch):
    client.force_login(admin)
    part = {"kind": "part", "reason": "one names a part of the other", "hard": False}
    _patch_review(monkeypatch, counts=_counts(disambiguations=2))
    _patch_checklist(
        monkeypatch,
        [
            _group([G1], "iOS 26", "iOS 27", HARD),
            {**_group([G2], "Mailjawn", "Mailjawn server", part), "marked": False},
        ],
    )
    body = client.get(REVIEW_URL + "?surface=disambiguations").content.decode()
    assert 'data-kind="numbers" data-hard="true"' in body
    assert 'data-kind="part" data-hard="false"' in body
    soft_row = body.split(f'id="review-item-{G2}"')[1]
    assert "checked" not in soft_row.split("guess-mark")[1].split(">")[0]
    assert 'data-testid="reject-count">1<' in body


def test_bulk_guesses_keeps_each_marked_row_as_one_reject_group(
    client, admin, monkeypatch
):
    client.force_login(admin)
    calls = _patch_bulk(monkeypatch)
    resp = client.post(
        BULK_URL, {"shown": [f"{G1},{G2}", G3], "reject": [f"{G1},{G2}", G3]}
    )
    assert resp.status_code == 200
    assert calls == [([], [], [[G1, G2], [G3]])]


# --- structured refusal codes (#143 review fixes) ------------------------------


def test_review_action_refusal_routes_on_its_code_not_its_text(
    client, admin, monkeypatch
):
    from openbrain.brain.exceptions import ReviewActionRefused

    client.force_login(admin)
    rid = "11111111-1111-1111-1111-111111111111"
    _patch_review(
        monkeypatch,
        counts=_counts(proposed_corrections=1),
        queue={"proposed_corrections": [_experience_correction_row(rid)]},
    )
    monkeypatch.setattr(
        "openbrain.brain.views.attach_correction_targets", lambda rows, viewer: rows
    )

    def _raise(*a, **k):
        raise ReviewActionRefused(
            "plan_correction_dispatch: no such repair",
            code="unknown_action",
            action="archive",
        )

    monkeypatch.setattr("openbrain.brain.views.resolve_correction", _raise)
    body = client.post(_action_url("proposed_corrections", rid, "apply")).content
    body = body.decode()
    assert 'data-testid="review-action-error"' in body
    assert "archive" in body
    assert "no such repair" not in body


def test_merge_refusal_for_a_retired_side_hides_the_service_text(
    client, admin, monkeypatch
):
    from openbrain.brain.exceptions import ReviewActionRefused

    client.force_login(admin)
    rid = "11111111-1111-1111-1111-111111111111"
    _patch_review(
        monkeypatch,
        counts=_counts(merge_candidates=1),
        queue={"merge_candidates": [_merge_row(rid)]},
    )
    monkeypatch.setattr(
        "openbrain.brain.views.attach_entity_names", lambda rows, surface: rows
    )

    def _raise(*a, **k):
        raise ReviewActionRefused(
            "merge_entities: loser_id 2222 is retired; unretire it first",
            code="entity_retired",
            entity_id="2222",
        )

    monkeypatch.setattr("openbrain.brain.views.resolve_merge_candidate", _raise)
    body = client.post(
        _action_url("merge_candidates", rid, "confirm"), {"winner_id": "3333"}
    ).content.decode()
    assert 'data-testid="review-action-error"' in body
    assert "loser_id" not in body
    assert "2222" not in body


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("entity_merged", "split_mention: is merged into, but no id"),
        (None, "split_mention: something we never planned for"),
        ("error", "something went wrong while applying it"),
    ],
)
def test_bulk_refusals_route_on_code_and_never_show_service_text(
    client, admin, monkeypatch, code, reason
):
    client.force_login(admin)
    _patch_bulk(
        monkeypatch,
        [
            {
                "token": G1,
                "choice": "reject",
                "outcome": "refused",
                "reason": reason,
                "code": code,
                "surface": "prod env",
            }
        ],
    )
    body = client.post(BULK_URL, {"shown": [G1], "reject": [G1]}).content.decode()
    assert f'data-code="{code or ""}"' in body
    assert "split_mention" not in body


# --- checklist guidance, counts, accessibility, tab counts (#143 review fixes) --


def _checklist_body(client, admin, monkeypatch):
    client.force_login(admin)
    _patch_review(monkeypatch, counts=_counts(disambiguations=3))
    lines = {"ticked": "ticked line", "unticked": "unticked line"}
    _patch_checklist(
        monkeypatch,
        [
            {**_group([G1], "iOS 26", "iOS 27", HARD), "checklist_guidance": lines},
            {
                **_group([G2, G3], "POST /capture", "POST /capture endpoint"),
                "checklist_guidance": lines,
                "options": [{"label": "Same as X", "value": {"action": "confirm"}}],
            },
        ],
    )
    return client.get(REVIEW_URL + "?surface=disambiguations").content.decode()


def test_checklist_rows_explain_ticked_and_unticked_not_buttons(
    client, admin, monkeypatch
):
    body = _checklist_body(client, admin, monkeypatch)
    row = body.split(f'id="review-item-{G1}"')[1].split('id="review-item-')[0]
    assert 'data-testid="guess-effect" data-kind="ticked"' in row
    assert 'data-testid="guess-effect" data-kind="unticked"' in row
    assert 'data-testid="review-effect"' not in body
    assert 'data-testid="review-if-skipped"' not in row
    assert body.count('data-testid="guess-if-left"') == 1
    assert "Same as X" not in body


def test_checklist_flag_describes_its_checkbox_and_count_is_text(
    client, admin, monkeypatch
):
    body = _checklist_body(client, admin, monkeypatch)
    row = body.split(f'id="review-item-{G1}"')[1].split('id="review-item-')[0]
    mark = row.split('data-testid="guess-mark"')[1].split(">")[0]
    assert f'aria-describedby="guess-flag-{G1}"' in mark
    assert f'id="guess-flag-{G1}"' in row
    group = body.split(f'id="review-item-{G2}"')[1]
    count = group.split('data-testid="guess-count"')[0].rsplit("<span", 1)[1]
    assert "aria-label" not in count
    assert "2 notes" in group
    assert 'data-testid="guess-submit-error"' in body


def test_review_tabs_carry_count_ids(client, admin, monkeypatch):
    body = _checklist_body(client, admin, monkeypatch)
    assert 'id="review-tab-count-disambiguations"' in body


def test_review_action_refreshes_tab_counts_out_of_band(client, admin, monkeypatch):
    client.force_login(admin)
    _patch_review(monkeypatch, counts=_counts(merge_candidates=4))
    monkeypatch.setattr(
        "openbrain.brain.views.resolve_merge_candidate", lambda *a, **k: {}
    )
    resp = client.post(_action_url("merge_candidates", G1, "reject"))
    body = resp.content.decode()
    assert resp.status_code == 200
    assert 'id="review-tab-count-merge_candidates" hx-swap-oob="true"' in body
    tab = body.split('id="review-tab-count-merge_candidates"')[1].split("</span>")[0]
    assert ">4" in tab


def test_bulk_guesses_refresh_tab_counts_out_of_band(client, admin, monkeypatch):
    client.force_login(admin)
    _patch_bulk(monkeypatch)
    body = client.post(BULK_URL, {"shown": [G1]}).content.decode()
    assert 'id="review-tab-count-disambiguations" hx-swap-oob="true"' in body


# --- note links on /review carry the tab to return to (#160) -----------------


def _note_href(experience_id, surface, q=None):
    from openbrain.brain.return_to import review_next_query

    return f'href="/experience/{experience_id}{review_next_query(surface, q)}"'


NOTE = "ffffffff-ffff-ffff-ffff-ffffffffffff"


def test_review_guess_excerpt_link_returns_to_the_filtered_tab(
    client, admin, monkeypatch
):
    client.force_login(admin)
    _patch_review(monkeypatch, counts=_counts(disambiguations=1))
    _patch_checklist(monkeypatch, [_group([G1], "iOS 26", "iOS 27", HARD)])
    body = client.get(
        REVIEW_URL, {"surface": "disambiguations", "q": "ios & co"}
    ).content.decode()
    assert _note_href(NOTE, "disambiguations", "ios & co") in body


def test_review_bulk_guesses_rerender_keeps_the_return_path(client, admin, monkeypatch):
    client.force_login(admin)
    _patch_bulk(monkeypatch)
    _patch_checklist(monkeypatch, [_group([G2], "iOS 26", "iOS 27", HARD)])
    body = client.post(
        BULK_URL, {"shown": [G1], "reject": [G1], "q": "ios"}
    ).content.decode()
    assert _note_href(NOTE, "disambiguations", "ios") in body


def test_review_correction_and_claim_links_return_to_their_tab(
    client, admin, monkeypatch
):
    client.force_login(admin)
    _patch_review(
        monkeypatch,
        counts=_counts(proposed_corrections=1, low_confidence_claims=1),
        queue={
            "proposed_corrections": [_experience_correction_row()],
            "low_confidence_claims": [_low_claim_row()],
        },
    )
    monkeypatch.setattr(
        "openbrain.brain.views.attach_correction_targets", lambda rows, viewer: rows
    )
    monkeypatch.setattr(
        "openbrain.brain.views.attach_claim_details", lambda rows, viewer: rows
    )
    body = client.get(REVIEW_URL + "?surface=proposed_corrections").content.decode()
    assert _note_href(NOTE, "proposed_corrections") in body
    body = client.get(REVIEW_URL + "?surface=low_confidence_claims").content.decode()
    assert _note_href(NOTE, "low_confidence_claims") in body


def test_review_action_rerendered_row_keeps_the_return_path(client, admin, monkeypatch):
    from openbrain.brain.exceptions import ReviewActionRefused

    client.force_login(admin)
    rid = "11111111-1111-1111-1111-111111111111"
    _patch_review(
        monkeypatch,
        counts=_counts(proposed_corrections=1),
        queue={"proposed_corrections": [_experience_correction_row(rid)]},
    )
    monkeypatch.setattr(
        "openbrain.brain.views.attach_correction_targets", lambda rows, viewer: rows
    )

    def _raise(*a, **k):
        raise ReviewActionRefused("refused")

    monkeypatch.setattr("openbrain.brain.views.resolve_correction", _raise)
    body = client.post(
        _action_url("proposed_corrections", rid, "apply")
    ).content.decode()
    assert _note_href(NOTE, "proposed_corrections") in body


def test_merge_evidence_links_return_to_the_merge_tab(client, admin, monkeypatch):
    client.force_login(admin)
    monkeypatch.setattr("openbrain.brain.views.brain_schema_present", lambda: True)
    monkeypatch.setattr(
        "openbrain.brain.views.merge_candidate_evidence",
        lambda viewer, cid: _evidence(),
    )
    body = client.get(EVIDENCE_URL).content.decode()
    assert (
        _note_href("11111111-1111-1111-1111-111111111111", "merge_candidates") in body
    )
