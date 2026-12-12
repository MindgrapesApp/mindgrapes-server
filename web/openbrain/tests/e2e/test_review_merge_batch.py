# ABOUTME: Playwright e2e for /review/merges (WO-7): one submit decides 25 merge suggestions,
# ABOUTME: keeping the ticked pairs apart and merging the rest, with one audit row per pair. Made-up names.
"""Run with the dev stack up:

    PGHOST=localhost PGPORT=5435 POSTGRES_DB=openbrain_dev POSTGRES_USER=openbrain \\
        POSTGRES_PASSWORD=devpassword uv run pytest \\
        openbrain/tests/e2e/test_review_merge_batch.py -m e2e \\
        --ds=config.settings.test_integration

Every row is committed to the dev database, so the fixture deletes what it
seeded: the notes through bf.cleanup, then the entities (their mentions and
merge suggestions cascade) and the audit rows.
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
PAIRS = 25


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


def _seed_pair(state, owner, n):
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    note = bf.seed_experience(owner, state.token, n=n)
    state.seeded.append(note)
    with connection.cursor() as cur:
        for eid, name in (
            (a, f"Zq{state.tag} {n} Labs"),
            (b, f"Zq{state.tag} {n} Labs Inc"),
        ):
            cur.execute(
                "insert into brain.entities (id, kind, canonical_name) "
                "values (%s::uuid, 'org', %s)",
                [eid, name],
            )
            cur.execute(
                "insert into brain.mentions (experience_id, entity_id, surface_form, "
                "field) values (%s::uuid, %s::uuid, 'zq', 'topics')",
                [note, eid],
            )
            state.entities.append(eid)
        lo, hi = sorted([a, b])
        cur.execute(
            "insert into brain.merge_candidates (entity_a, entity_b, similarity) "
            "values (%s::uuid, %s::uuid, 0.8) returning id::text",
            [lo, hi],
        )
        return cur.fetchone()[0]


@pytest.fixture
def operator(live):
    token = bf.make_token()
    user = get_user_model().objects.create_superuser(email=f"{token}@e2e.example.net")
    state = SimpleNamespace(
        token=token, tag=uuid.uuid4().hex[:8], seeded=[], entities=[], session_key=None
    )
    try:
        state.session_key = bf.login_session(user)
        state.pairs = [_seed_pair(state, str(user.pk), n) for n in range(PAIRS)]
        yield state
    finally:
        errors = []
        try:
            bf.cleanup(state.seeded, state.session_key, user, token)
        except Exception as exc:
            errors.append(exc)
        with connection.cursor() as cur:
            cur.execute(
                "delete from brain.correction_events where target_id = any(%s::uuid[])",
                [state.entities],
            )
            cur.execute(
                "update brain.entities set merged_into = null "
                "where id = any(%s::uuid[])",
                [state.entities],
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


def _statuses(ids):
    with connection.cursor() as cur:
        cur.execute(
            "select id::text, status from brain.merge_candidates "
            "where id = any(%s::uuid[])",
            [ids],
        )
        return dict(cur.fetchall())


def _audit_rows(entities):
    with connection.cursor() as cur:
        cur.execute(
            "select count(*) from brain.correction_events "
            "where target_kind = 'entity' and target_id = any(%s::uuid[])",
            [entities],
        )
        return cur.fetchone()[0]


def test_one_submit_decides_25_pairs(page, operator):
    page.goto("/review")
    page.get_by_test_id("merge-batch-link").click()
    page.get_by_test_id("merge-batch-filter").fill(f"Zq{operator.tag}")
    page.get_by_test_id("merge-batch-filter").press("Enter")

    rows = page.get_by_test_id("merge-batch-row")
    expect(rows).to_have_count(PAIRS)
    keep = operator.pairs[:2]
    for candidate in keep:
        page.locator(f"[data-candidate='{candidate}'] input[name=keep]").check()
    expect(page.get_by_test_id("merge-batch-merge-count")).to_have_text(str(PAIRS - 2))
    expect(page.get_by_test_id("merge-batch-keep-count")).to_have_text("2")

    page.on("dialog", lambda dialog: dialog.accept())
    page.get_by_test_id("merge-batch-submit").click()

    summary = page.get_by_test_id("merge-batch-summary")
    expect(summary).to_have_attribute("data-merged", str(PAIRS - 2))
    expect(summary).to_have_attribute("data-kept", "2")
    expect(summary).to_have_attribute("data-failed", "0")
    statuses = _statuses(operator.pairs)
    assert [statuses[c] for c in keep] == ["kept_separate", "kept_separate"]
    assert {statuses[c] for c in operator.pairs[2:]} == {"merged"}
    assert _audit_rows(operator.entities) == PAIRS
