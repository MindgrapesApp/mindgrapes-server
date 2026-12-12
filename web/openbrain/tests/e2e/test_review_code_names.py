# ABOUTME: Playwright e2e for the /review/code-names page: untick one code name, forget the rest (#146).
# ABOUTME: Seeds a superuser, a note, two code-named entities, a mention and a claim in the dev Postgres, then deletes them.
"""Run with the dev stack up, like `make dev-test-e2e` but pointed at this file:

    PGHOST=localhost PGPORT=5435 POSTGRES_DB=openbrain_dev POSTGRES_USER=openbrain \\
        POSTGRES_PASSWORD=devpassword uv run pytest \\
        openbrain/tests/e2e/test_review_code_names.py -m e2e \\
        --ds=config.settings.test_integration

Every row is committed to the dev database, so the fixture deletes what it
seeded: the note through bf.cleanup, then any entity the test kept, and the
audit rows the forget wrote.
"""

import uuid
from types import SimpleNamespace

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import override_settings
from playwright.sync_api import expect
from pytest_django.live_server_helper import LiveServer

from openbrain.brain.db import brain_schema_present
from openbrain.tests.e2e import brain_fixtures as bf

pytestmark = [pytest.mark.e2e]

DEV_DB = "openbrain_dev"
MERGES = "/review?surface=merge_candidates"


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


def _entity(state, name):
    eid = str(uuid.uuid4())
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.entities (id, kind, canonical_name) "
            "values (%s::uuid, 'concept', %s)",
            [eid, name],
        )
    state.entities.append(eid)
    return eid


def _exists(eid):
    with connection.cursor() as cur:
        cur.execute("select count(*) from brain.entities where id = %s::uuid", [eid])
        return cur.fetchone()[0] == 1


@pytest.fixture
def operator(live):
    token = bf.make_token()
    user = get_user_model().objects.create_superuser(email=f"{token}@e2e.example.net")
    state = SimpleNamespace(token=token, seeded=[], entities=[], session_key=None)
    try:
        state.session_key = bf.login_session(user)
        tag = uuid.uuid4().hex[:8]
        state.forget = _entity(state, f"zq{tag}_ledger.py")
        state.keep = _entity(state, f"zq{tag}_journal.py")
        note = bf.seed_experience(str(user.pk), token)
        state.seeded.append(note)
        with connection.cursor() as cur:
            cur.execute(
                "insert into brain.mentions (experience_id, entity_id, surface_form, "
                "field) values (%s::uuid, %s::uuid, 'ledger', 'topics')",
                [note, state.forget],
            )
            cur.execute(
                "insert into brain.claims (subject_id, predicate, object_literal) "
                "values (%s::uuid, 'related_to', 'posts entries')",
                [state.forget],
            )
        yield state
    finally:
        errors = []
        try:
            bf.cleanup(state.seeded, state.session_key, user, token)
        except Exception as exc:
            errors.append(exc)
        with connection.cursor() as cur:
            cur.execute(
                "delete from brain.claims where subject_id = any(%s::uuid[])",
                [state.entities],
            )
            cur.execute(
                "delete from brain.entities where id = any(%s::uuid[])",
                [state.entities],
            )
            cur.execute(
                "delete from brain.correction_events where target_id = any(%s::uuid[])",
                [state.entities],
            )
        if errors:
            raise errors[0]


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


def test_forget_ticked_code_names_keeps_the_unticked_one(page, operator):
    page.goto("/review")
    page.get_by_test_id("code-names-link").click()

    forget = page.locator(f"input[name=forget][value='{operator.forget}']")
    keep = page.locator(f"input[name=forget][value='{operator.keep}']")
    expect(forget).to_be_checked()
    expect(keep).to_be_checked()
    # The dev database holds other code names; untick everything but ours.
    for box in page.locator("input[name=forget]").all():
        box.uncheck()
    forget.check()
    expect(page.get_by_test_id("forget-count")).to_have_text("1")

    page.on("dialog", lambda dialog: dialog.accept())
    page.get_by_test_id("forget-submit").click()

    summary = page.get_by_test_id("forget-summary")
    expect(summary).to_be_visible()
    expect(summary).to_have_attribute("data-forgot", "1")
    expect(page.locator(f"input[name=forget][value='{operator.keep}']")).to_be_checked()
    expect(
        page.locator(f"input[name=forget][value='{operator.forget}']")
    ).to_have_count(0)
    assert not _exists(operator.forget)
    assert _exists(operator.keep)
