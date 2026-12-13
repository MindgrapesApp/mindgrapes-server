# ABOUTME: Playwright e2e for applying proposed corrections on /review (#143 S1).
# ABOUTME: Seeds a superuser, notes and proposals in the dev Postgres and deletes them after.
"""Run with the dev stack up, like `make dev-test-e2e` but pointed at this file:

    PGHOST=localhost PGPORT=5435 POSTGRES_DB=openbrain_dev POSTGRES_USER=openbrain \\
        POSTGRES_PASSWORD=devpassword uv run pytest \\
        openbrain/tests/e2e/test_review_corrections.py -m e2e \\
        --ds=config.settings.test_integration

Like test_bulk_retract, the live server is built directly (pytest-django's would
create a test database without brain.*), and every row is committed to the dev
database, so the fixture deletes exactly what it seeded.
"""

from types import SimpleNamespace

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import override_settings
from playwright.sync_api import expect
from pytest_django.live_server_helper import LiveServer

from openbrain.brain.db import brain_schema_present
from openbrain.brain.return_to import review_next_query
from openbrain.brain.services.reviews import propose_correction
from openbrain.tests.e2e import brain_fixtures as bf

pytestmark = [pytest.mark.e2e]

DEV_DB = "openbrain_dev"
REVIEW = "/review?surface=proposed_corrections"


@pytest.fixture(scope="module")
def live(django_db_blocker):
    if settings.DATABASES["default"]["ENGINE"] != "django.db.backends.postgresql":
        pytest.skip("needs the dev Postgres: --ds=config.settings.test_integration")
    with django_db_blocker.unblock():
        assert connection.settings_dict["NAME"] == DEV_DB
        assert brain_schema_present()
        pinned = override_settings(BRAIN_EMBED_FN=bf.EMBED_FN)
        pinned.enable()
        server = LiveServer("localhost")
        try:
            yield server
        finally:
            server.stop()
            pinned.disable()


@pytest.fixture
def operator(live):
    token = bf.make_token()
    user = get_user_model().objects.create_superuser(email=f"{token}@e2e.example.net")
    state = SimpleNamespace(
        token=token, viewer=str(user.pk), seeded=[], proposals=[], session_key=None
    )
    try:
        state.session_key = bf.login_session(user)

        def propose(change, owner=None):
            eid = bf.seed_experience(
                owner or state.viewer, token, "private", len(state.seeded)
            )
            state.seeded.append(eid)
            pid = propose_correction(
                "experience", eid, change, reason=f"{token} e2e reason"
            )["id"]
            state.proposals.append(pid)
            return eid, pid

        state.propose = propose
        yield state
    finally:
        with connection.cursor() as cur:
            cur.execute(
                "delete from brain.proposed_corrections where id = any(%s::uuid[])",
                [state.proposals],
            )
        bf.cleanup(state.seeded, state.session_key, user, token)


@pytest.fixture
def page(browser, live, operator):
    context = browser.new_context(base_url=live.url)
    context.add_cookies(
        [
            {
                "name": settings.SESSION_COOKIE_NAME,
                "value": operator.session_key,
                "url": live.url,
            }
        ]
    )
    page = context.new_page()
    try:
        yield page
    finally:
        context.close()


def _status(pid):
    with connection.cursor() as cur:
        cur.execute(
            "select status from brain.proposed_corrections where id = %s::uuid", [pid]
        )
        return cur.fetchone()[0]


def _card(page, pid):
    return page.locator(f"#review-item-{pid}")


def test_apply_experience_delete_resolves_the_row(page, operator):
    eid, pid = operator.propose({"action": "delete", "note": "duplicate"})
    page.goto(REVIEW)
    card = _card(page, pid)
    expect(card.get_by_test_id("correction-target-excerpt")).to_contain_text(
        operator.token
    )
    href = f"/experience/{eid}{review_next_query('proposed_corrections')}"
    expect(card.locator(f'a[href="{href}"]')).to_be_visible()

    card.get_by_role("button", name="Apply").click()

    expect(card.locator("button")).to_have_count(0)
    expect(card.get_by_test_id("review-action-error")).to_have_count(0)
    assert bf.is_retracted(eid)
    assert _status(pid) == "applied"

    page.goto(REVIEW)
    expect(_card(page, pid)).to_have_count(0)


def test_unappliable_correction_shows_could_not_apply(page, operator):
    eid, pid = operator.propose(
        {"action": "delete"}, owner=f"e2e-other-{operator.token}"
    )
    page.goto(REVIEW)
    card = _card(page, pid)

    card.get_by_role("button", name="Apply").click()

    expect(card.get_by_test_id("review-action-error")).to_be_visible()
    expect(card.get_by_role("button", name="Reject")).to_be_visible()
    assert not bf.is_retracted(eid)
    assert _status(pid) == "pending"

    page.goto(REVIEW)
    expect(_card(page, pid)).to_have_count(1)
