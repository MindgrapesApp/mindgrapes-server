# ABOUTME: Playwright e2e for bulk retract from Search (#117) and Recent (#124), at a 390x844 phone viewport.
# ABOUTME: Runs against the dev Postgres via an in-process live server; seeds and cleans its own rows.
"""Run with the dev stack up (see `make dev-test-e2e`):

    PGHOST=localhost PGPORT=5433 uv run pytest openbrain/tests/e2e/test_bulk_retract.py \\
        -m e2e --ds=config.settings.test_integration

pytest-django's live_server and db fixtures are deliberately unused: both would
create (and flush) a test database without the brain.* schema. The live server is
built directly and the rows are committed to the shared dev database, so every
test deletes exactly what it seeded.
"""

import re
from types import SimpleNamespace

import pytest
from django.conf import settings
from django.db import connection
from django.test import override_settings
from playwright.sync_api import expect
from pytest_django.live_server_helper import LiveServer

from openbrain.brain.db import brain_schema_present
from openbrain.tests.e2e import brain_fixtures as bf

pytestmark = [pytest.mark.e2e]

PHONE = {"width": 390, "height": 844}
DEV_DB = "openbrain_dev"


@pytest.fixture(scope="session")
def brain_live_server(django_db_blocker):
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
def member(brain_live_server):
    token = bf.make_token()
    user = bf.create_member(token)
    state = SimpleNamespace(
        token=token, user=user, viewer=str(user.pk), seeded=[], session_key=None
    )
    try:
        state.session_key = bf.login_session(user)

        def seed(count=1, owner=None, visibility="private"):
            ids = []
            for _ in range(count):
                eid = bf.seed_experience(
                    owner or state.viewer, token, visibility, len(state.seeded)
                )
                state.seeded.append(eid)
                ids.append(eid)
            return ids

        state.seed = seed
        yield state
    finally:
        bf.cleanup(state.seeded, state.session_key, user, token)


@pytest.fixture
def phone(browser, brain_live_server, member):
    context = browser.new_context(viewport=PHONE, base_url=brain_live_server.url)
    context.add_cookies(
        [
            {
                "name": settings.SESSION_COOKIE_NAME,
                "value": member.session_key,
                "url": brain_live_server.url,
            }
        ]
    )
    page = context.new_page()
    try:
        yield page
    finally:
        context.close()


def _search(page, q):
    page.goto(f"/search?q={q}")
    expect(page.locator("[data-results-count]")).to_be_visible()


def _results_count(page):
    return int(page.locator("[data-results-count]").inner_text())


def _row(page, eid):
    return page.locator(f'[data-result-id="{eid}"]')


def _box(page, eid):
    return page.locator(f'input[data-select-id="{eid}"]')


def _enter_select(page, scope="#results"):
    page.get_by_test_id("select-toggle").click()
    expect(page.locator(scope)).to_have_class(re.compile(r"\bis-selecting\b"))


def test_harness_uses_dev_database(brain_live_server, phone):
    assert connection.settings_dict["NAME"] == DEV_DB
    assert brain_schema_present()
    phone.goto("/search")
    expect(phone).to_have_url(re.compile(r"/search$"))
    expect(phone.locator('input[name="q"]')).to_be_visible()
    for path in ("/static/brain/select-mode.js", "/static/vendor/htmx.min.js"):
        assert phone.request.get(path).status == 200, path


def test_bulk_retract_two_of_three(phone, member):
    a, b, c = member.seed(3)
    _search(phone, member.token)
    before = _results_count(phone)
    _enter_select(phone)
    _box(phone, a).check()
    _box(phone, b).check()
    phone.get_by_test_id("retract-open").click()
    expect(phone.get_by_test_id("retract-modal")).to_be_visible()
    phone.locator("#retract-confirm").click()

    expect(_row(phone, a)).to_have_count(0)
    expect(_row(phone, b)).to_have_count(0)
    expect(_row(phone, c)).to_have_count(1)
    expect(phone.locator("[data-results-count]")).to_have_text(str(before - 2))
    assert bf.is_retracted(a) and bf.is_retracted(b)
    assert not bf.is_retracted(c)

    phone.goto(f"/experience/{a}")
    expect(phone.locator('.notification[role="status"]')).to_be_visible()


def test_no_checkbox_on_unowned_shared_row(phone, member):
    (mine,) = member.seed(1)
    (theirs,) = member.seed(1, owner=f"e2e-other-{member.token}", visibility="shared")
    _search(phone, member.token)
    _enter_select(phone)
    expect(_row(phone, theirs)).to_have_count(1)
    expect(_row(phone, mine).get_by_test_id("select-checkbox")).to_be_visible()
    expect(_row(phone, theirs).get_by_test_id("select-checkbox")).to_have_count(0)


def test_new_query_clears_selection(phone, member):
    (a,) = member.seed(1)
    _search(phone, member.token)
    _enter_select(phone)
    _box(phone, a).check()
    expect(phone.get_by_test_id("retract-bar")).to_be_visible()

    query = phone.locator('input[name="q"]')
    query.fill(f"{member.token} seed")
    with phone.expect_response(lambda r: "/search?" in r.url):
        query.press("Enter")

    expect(_row(phone, a)).to_have_count(1)
    expect(phone.get_by_test_id("retract-bar")).to_be_hidden()
    expect(phone.locator("#results.is-selecting")).to_have_count(0)
    expect(_box(phone, a)).not_to_be_checked()


def test_selection_survives_show_more(phone, member):
    seeded = set(member.seed(12))
    _search(phone, member.token)
    before = _results_count(phone)
    _enter_select(phone)
    on_page = [
        i
        for i in phone.locator("input[data-select-id]").evaluate_all(
            "els => els.map(e => e.dataset.selectId)"
        )
        if i in seeded
    ]
    ticked = on_page[:2]
    assert len(ticked) == 2
    for eid in ticked:
        _box(phone, eid).check()

    with phone.expect_response(lambda r: "limit=" in r.url):
        phone.get_by_test_id("show-more").click()

    expect(phone.locator("[data-results-count]")).not_to_have_text(str(before))
    assert _results_count(phone) > before
    for eid in ticked:
        expect(_box(phone, eid)).to_be_checked()
    expect(phone.get_by_test_id("retract-bar")).to_have_attribute(
        "data-selected-count", "2"
    )
    expect(phone.get_by_test_id("retract-bar")).to_be_visible()


def test_conflict_shows_error_and_keeps_rows(phone, member):
    a, b = member.seed(2)
    _search(phone, member.token)
    _enter_select(phone)
    _box(phone, a).check()
    phone.get_by_test_id("retract-open").click()
    expect(phone.get_by_test_id("retract-modal")).to_be_visible()
    bf.mark_superseded(a, b)
    phone.locator("#retract-confirm").click()

    expect(phone.get_by_test_id("retract-error")).to_be_visible()
    expect(_row(phone, a)).to_have_count(1)
    assert not bf.is_retracted(a)


def test_tap_targets_44px(phone, member):
    member.seed(12)
    _search(phone, member.token)
    _enter_select(phone)
    boxes = phone.get_by_test_id("select-checkbox")
    expect(boxes.first).to_be_visible()
    targets = boxes.all() + [
        phone.get_by_test_id("select-cancel"),
        phone.get_by_test_id("retract-open"),
        phone.get_by_test_id("show-more"),
    ]
    for target in targets:
        box = target.bounding_box()
        assert box is not None and box["height"] >= 44, box


@pytest.mark.parametrize("view", ["list", "timeline"])
def test_recent_bulk_retract_two_of_three(phone, member, view):
    a, b, c = member.seed(3)
    phone.goto(f"/recent?view={view}")
    _enter_select(phone, "#feed")
    _box(phone, a).check()
    _box(phone, b).check()
    phone.get_by_test_id("retract-open").click()
    expect(phone.get_by_test_id("retract-modal")).to_be_visible()
    phone.locator("#retract-confirm").click()

    expect(_row(phone, a)).to_have_count(0)
    expect(_row(phone, b)).to_have_count(0)
    expect(_row(phone, c)).to_have_count(1)
    expect(phone.get_by_test_id("retract-bar")).to_be_hidden()
    assert bf.is_retracted(a) and bf.is_retracted(b)
    assert not bf.is_retracted(c)


def test_recent_no_checkbox_on_unowned_shared_row(phone, member):
    (theirs,) = member.seed(1, owner=f"e2e-other-{member.token}", visibility="shared")
    (mine,) = member.seed(1)
    phone.goto("/recent")
    _enter_select(phone, "#feed")
    expect(_row(phone, theirs)).to_have_count(1)
    expect(_row(phone, mine).get_by_test_id("select-checkbox")).to_be_visible()
    expect(_row(phone, theirs).get_by_test_id("select-checkbox")).to_have_count(0)


def test_recent_selection_survives_load_more(phone, member):
    older, newest = member.seed(2)
    phone.goto("/recent?limit=1")
    _enter_select(phone, "#feed")
    _box(phone, newest).check()

    with phone.expect_response(lambda r: "offset=" in r.url):
        phone.locator("#feed-more").click()

    expect(_box(phone, older)).to_be_visible()
    # Load-more focus handling still runs after the select-mode changes: focus
    # lands on the next Load-more button, or on a row link on the last page.
    phone.wait_for_function(
        "() => document.activeElement.id === 'feed-more'"
        " || !!document.activeElement.closest('#feed-list li.box')"
    )
    expect(_box(phone, newest)).to_be_checked()
    expect(_box(phone, older)).not_to_be_checked()
    expect(phone.get_by_test_id("retract-bar")).to_have_attribute(
        "data-selected-count", "1"
    )


@pytest.mark.parametrize("view", ["list", "timeline"])
def test_recent_load_more_after_retract_skips_nothing(phone, member, view):
    # Retracting loaded rows shrinks the live feed; the next Load-more must not
    # skip the rows that slid up into the retracted rows' offsets.
    third, second, first = member.seed(3)
    phone.goto(f"/recent?view={view}&limit=2")
    _enter_select(phone, "#feed")
    _box(phone, first).check()
    _box(phone, second).check()
    phone.get_by_test_id("retract-open").click()
    phone.locator("#retract-confirm").click()
    expect(_row(phone, first)).to_have_count(0)

    with phone.expect_response(lambda r: "offset=" in r.url):
        phone.locator("#feed-more").click()

    expect(_row(phone, third)).to_have_count(1)
    expect(_row(phone, third)).to_be_visible()


def test_recent_failed_load_more_retry_after_retract_skips_nothing(phone, member):
    # The offset shift must survive a failed Load-more, so the retry still
    # asks for the corrected offset rather than the button's stale one.
    third, second, first = member.seed(3)
    phone.goto("/recent?limit=2")
    _enter_select(phone, "#feed")
    _box(phone, first).check()
    _box(phone, second).check()
    phone.get_by_test_id("retract-open").click()
    phone.locator("#retract-confirm").click()
    expect(_row(phone, first)).to_have_count(0)

    failed = []

    def fail_once(route):
        if not failed:
            failed.append(route.request.url)
            route.fulfill(status=500, body="boom")
        else:
            route.continue_()

    phone.route("**/recent?offset=*", fail_once)
    with phone.expect_response(lambda r: "offset=" in r.url and r.status == 500):
        phone.locator("#feed-more").click()
    with phone.expect_response(lambda r: "offset=" in r.url and r.status == 200):
        phone.locator("#feed-more").click()

    expect(_row(phone, third)).to_have_count(1)
