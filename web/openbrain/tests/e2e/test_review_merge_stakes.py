# ABOUTME: Playwright e2e for the merge tab's stakes order and husk deferral on /review (#143 S4).
# ABOUTME: Seeds a superuser, notes, entities, mentions, a claim and three merge pairs in the dev Postgres, then deletes them.
"""Run with the dev stack up, like `make dev-test-e2e` but pointed at this file:

    PGHOST=localhost PGPORT=5435 POSTGRES_DB=openbrain_dev POSTGRES_USER=openbrain \\
        POSTGRES_PASSWORD=devpassword uv run pytest \\
        openbrain/tests/e2e/test_review_merge_stakes.py -m e2e \\
        --ds=config.settings.test_integration

Every row is committed to the dev database, so the fixture deletes exactly what
it seeded: notes through bf.cleanup (mentions cascade), then the claim, the
merge candidates and the entities.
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
            "values (%s::uuid, 'person', %s)",
            [eid, f"{name} {state.token}"],
        )
    state.entities.append(eid)
    return eid


def _mentioned(state, owner, entity_id, notes):
    for _ in range(notes):
        note = bf.seed_experience(owner, state.token, n=len(state.seeded))
        state.seeded.append(note)
        with connection.cursor() as cur:
            cur.execute(
                "insert into brain.mentions (experience_id, entity_id, surface_form, "
                "field) values (%s::uuid, %s::uuid, 'm', 'people')",
                [note, entity_id],
            )
    return entity_id


def _pair(state, a, b, similarity):
    lo, hi = sorted([a, b])
    mid = str(uuid.uuid4())
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.merge_candidates (id, entity_a, entity_b, similarity) "
            "values (%s::uuid, %s::uuid, %s::uuid, %s)",
            [mid, lo, hi, similarity],
        )
    state.pairs.append(mid)
    return mid


@pytest.fixture
def operator(live):
    token = bf.make_token()
    user = get_user_model().objects.create_superuser(email=f"{token}@e2e.example.net")
    state = SimpleNamespace(
        token=token, seeded=[], entities=[], pairs=[], session_key=None
    )
    try:
        state.session_key = bf.login_session(user)
        owner = str(user.pk)
        a = _mentioned(state, owner, _entity(state, "Stakes A"), 3)
        b = _mentioned(state, owner, _entity(state, "Stakes B"), 1)
        with connection.cursor() as cur:
            cur.execute(
                "insert into brain.claims (subject_id, predicate, object_entity_id) "
                "values (%s::uuid, 'knows', %s::uuid)",
                [a, b],
            )
        state.high = _pair(state, a, b, 0.56)
        c = _mentioned(state, owner, _entity(state, "Stakes C"), 1)
        d = _mentioned(state, owner, _entity(state, "Stakes D"), 1)
        state.low = _pair(state, c, d, 0.95)
        e = _mentioned(state, owner, _entity(state, "Stakes E"), 1)
        husk = _entity(state, "Stakes Husk")
        state.husk = _pair(state, e, husk, 0.99)
        yield state
    finally:
        errors = []
        try:
            bf.cleanup(state.seeded, state.session_key, user, token)
        except Exception as exc:
            errors.append(exc)
        with connection.cursor() as cur:
            cur.execute(
                "delete from brain.merge_candidates where id = any(%s::uuid[])",
                [state.pairs],
            )
            cur.execute(
                "delete from brain.claims where subject_id = any(%s::uuid[]) "
                "or object_entity_id = any(%s::uuid[])",
                [state.entities, state.entities],
            )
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


def test_merge_tab_orders_by_stakes_and_defers_husks(page, operator):
    page.goto(MERGES)
    high = page.locator(f"#review-item-{operator.high}")
    expect(high).to_be_visible()
    expect(page.locator(f"#review-item-{operator.low}")).to_be_visible()
    expect(page.locator(f"#review-item-{operator.husk}")).to_have_count(0)
    expect(page.get_by_test_id("merge-deferred-note")).to_be_visible()

    stakes = high.get_by_test_id("merge-stakes")
    expect(stakes).to_have_attribute("data-notes", "4")
    expect(stakes).to_have_attribute("data-claims", "1")

    order = page.locator("#review-list > .box").evaluate_all(
        "cards => cards.map(c => c.id)"
    )
    assert order.index(f"review-item-{operator.high}") < order.index(
        f"review-item-{operator.low}"
    )
