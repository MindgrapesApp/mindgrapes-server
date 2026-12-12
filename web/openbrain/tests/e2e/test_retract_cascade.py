# ABOUTME: Playwright e2e for the retract cascade (#147): the confirm lists what a retract touches,
# ABOUTME: and confirming retracts the sole-source claim and closes the note's open guess. Made-up names.
"""Run with the dev stack up:

    PGHOST=localhost PGPORT=5435 POSTGRES_DB=openbrain_dev POSTGRES_USER=openbrain \\
        POSTGRES_PASSWORD=devpassword uv run pytest \\
        openbrain/tests/e2e/test_retract_cascade.py -m e2e \\
        --ds=config.settings.test_integration

Every row is committed to the dev database, so the fixture deletes what it
seeded: the note and its claim through bf.cleanup, then the entity, the guess
and the audit rows.
"""

import uuid
from types import SimpleNamespace

import pytest
from django.conf import settings
from django.db import connection
from django.test import override_settings
from playwright.sync_api import expect
from pytest_django.live_server_helper import LiveServer

from openbrain.brain.db import brain_schema_present
from openbrain.brain.services.reviews import open_provisional_binding_on_cursor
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


def _one(sql, params):
    with connection.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone()[0]


@pytest.fixture
def operator(live):
    token = bf.make_token()
    user = bf.create_member(token)
    state = SimpleNamespace(token=token, seeded=[], session_key=None)
    entity = str(uuid.uuid4())
    state.name = f"Zqorphan {uuid.uuid4().hex[:8]}"
    try:
        state.session_key = bf.login_session(user)
        note = bf.seed_experience(str(user.pk), token)
        state.seeded.append(note)
        state.note = note
        with connection.cursor() as cur:
            cur.execute(
                "insert into brain.entities (id, kind, canonical_name) "
                "values (%s::uuid, 'org', %s)",
                [entity, state.name],
            )
            cur.execute(
                "insert into brain.mentions (experience_id, entity_id, surface_form, "
                "field) values (%s::uuid, %s::uuid, 'zq', 'topics')",
                [note, entity],
            )
            cur.execute(
                "insert into brain.claims (subject_id, predicate, object_literal, "
                "confidence) values (%s::uuid, 'discussed', 'a junk fact', 0.9) "
                "returning id::text",
                [entity],
            )
            state.claim = cur.fetchone()[0]
            cur.execute(
                "insert into brain.claim_sources (claim_id, experience_id, "
                "support_kind, source_confidence, extracted_by) values "
                "(%s::uuid, %s::uuid, 'verbatim', 0.9, 'e2e')",
                [state.claim, note],
            )
            state.guess = open_provisional_binding_on_cursor(
                cur,
                experience_id=note,
                surface="zq",
                field="topics",
                entity_kind="org",
                candidate_entity_id=entity,
                candidate_name=state.name,
                trgm_score=0.7,
                verification_score=0.7,
            )["token"]
        yield state
    finally:
        errors = []
        try:
            bf.cleanup(state.seeded, state.session_key, user, token)
        except Exception as exc:
            errors.append(exc)
        with connection.cursor() as cur:
            cur.execute(
                "delete from brain.disambiguations where context->>'experience_id' "
                "= any(%s::text[])",
                [state.seeded],
            )
            cur.execute("delete from brain.entities where id = %s::uuid", [entity])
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


def test_confirm_lists_the_cascade_and_retract_closes_the_guess(page, operator):
    page.goto(f"/experience/{operator.note}")
    page.locator(f"[hx-get='/experience/{operator.note}/delete']").click()

    cascade = page.get_by_test_id("retract-cascade")
    expect(cascade).to_be_visible()
    expect(page.get_by_test_id("cascade-claims")).to_contain_text("a junk fact")
    expect(page.get_by_test_id("cascade-orphans")).to_contain_text(operator.name)
    expect(page.get_by_test_id("cascade-guesses")).to_have_attribute("data-count", "1")

    page.locator("#delete-modal").get_by_role("button", name="Retract").click()

    expect(page.locator("#delete-modal")).to_have_count(0)
    assert bf.is_retracted(operator.note)
    assert (
        _one(
            "select polarity::text from brain.claims where id = %s::uuid",
            [operator.claim],
        )
        == "retracted"
    )
    assert (
        _one(
            "select status from brain.disambiguations where token = %s::uuid",
            [operator.guess],
        )
        == "cancelled"
    )
