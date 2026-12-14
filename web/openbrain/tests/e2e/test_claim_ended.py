# ABOUTME: Playwright e2e for #173: once the claim-validity pass ends a works_at claim, the
# ABOUTME: entity page tags that claim's row as ended. Seeds and deletes its own rows.
"""Run with the dev stack up:

    PGHOST=localhost PGPORT=5435 POSTGRES_DB=openbrain_dev POSTGRES_USER=openbrain \\
        POSTGRES_PASSWORD=devpassword uv run pytest \\
        openbrain/tests/e2e/test_claim_ended.py -m e2e \\
        --ds=config.settings.test_integration
"""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import override_settings
from playwright.sync_api import expect
from pytest_django.live_server_helper import LiveServer

from openbrain.brain.db import brain_schema_present
from openbrain.brain.services.claim_validity import reconcile_claim_validity
from openbrain.tests.e2e import brain_fixtures as bf

pytestmark = [pytest.mark.e2e]

DEV_DB = "openbrain_dev"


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


def _entity(token, name, kind):
    eid = str(uuid.uuid4())
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.entities (id, kind, canonical_name) "
            "values (%s::uuid, %s::brain.entity_kind, %s)",
            [eid, kind, f"{name} {token}"],
        )
    return eid


def _dated_note(owner, token, n, occurred_at):
    note = bf.seed_experience(owner, token, n=n)
    with connection.cursor() as cur:
        cur.execute(
            "update brain.experiences set occurred_at = %s where id = %s::uuid",
            [occurred_at, note],
        )
    return note


def _claim(subject, obj, note, predicate, confidence):
    cid = str(uuid.uuid4())
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.claims (id, subject_id, predicate, object_entity_id, "
            "confidence) values (%s::uuid, %s::uuid, %s, %s::uuid, %s)",
            [cid, subject, predicate, obj, confidence],
        )
        cur.execute(
            "insert into brain.claim_sources (claim_id, experience_id, support_kind) "
            "values (%s::uuid, %s::uuid, 'verbatim')",
            [cid, note],
        )
    return cid


@pytest.fixture
def operator(live):
    token = bf.make_token()
    user = get_user_model().objects.create_superuser(email=f"{token}@e2e.example.net")
    state = SimpleNamespace(token=token, seeded=[], entities=[], session_key=None)
    try:
        state.session_key = bf.login_session(user)
        a = _dated_note(str(user.pk), token, 0, datetime(2026, 5, 3, tzinfo=UTC))
        b = _dated_note(str(user.pk), token, 1, datetime(2026, 7, 24, tzinfo=UTC))
        state.seeded += [a, b]
        person = _entity(token, "Ada", "person")
        org = _entity(token, "Acme", "org")
        state.entities += [person, org]
        state.person = person
        state.works = _claim(person, org, a, "works_at", 1.0)
        state.ender = _claim(person, org, b, "used_to_work_at", 0.95)
        with connection.cursor() as cur:
            reconcile_claim_validity(cur)
        yield state
    finally:
        errors = []
        try:
            bf.cleanup(state.seeded, state.session_key, user, token)
        except Exception as exc:
            errors.append(exc)
        with connection.cursor() as cur:
            cur.execute(
                "delete from brain.entities where id = any(%s::uuid[])",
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


def test_entity_page_tags_the_ended_claim(page, operator):
    page.goto(f"/entity/{operator.person}")

    ended_row = page.locator(
        f'[data-testid="claim-row"][data-claim-id="{operator.works}"]'
    )
    ender_row = page.locator(
        f'[data-testid="claim-row"][data-claim-id="{operator.ender}"]'
    )
    expect(ended_row.get_by_test_id("claim-ended")).to_have_count(1)
    expect(ender_row).to_be_visible()
    expect(ender_row.get_by_test_id("claim-ended")).to_have_count(0)
