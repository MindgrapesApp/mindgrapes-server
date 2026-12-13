# ABOUTME: Playwright e2e for the provisional-bind checklist on /review (#143 S3): flags, marks, bulk submit, keys.
# ABOUTME: Seeds a superuser, notes, entities and provisional binds in the dev Postgres, then deletes them.
"""Run with the dev stack up, like `make dev-test-e2e` but pointed at this file:

    PGHOST=localhost PGPORT=5435 POSTGRES_DB=openbrain_dev POSTGRES_USER=openbrain \\
        POSTGRES_PASSWORD=devpassword uv run pytest \\
        openbrain/tests/e2e/test_review_guesses.py -m e2e \\
        --ds=config.settings.test_integration

Every row is committed to the dev database. The page is filtered to this run's
unique token (?q=) so a submit can only list this run's guesses, and each test
checks that every other pending disambiguation (the seeded reviewdemo rows
included) is still pending afterwards. The fixture deletes the notes (mentions
cascade), the disambiguations, the correction events on the seeded entities,
and every entity named with the token, including the ones a reject created.
"""

import re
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


def _entity(state, name):
    eid = str(uuid.uuid4())
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.entities (id, kind, canonical_name) "
            "values (%s::uuid, 'concept', %s)",
            [eid, f"{name} {state.token}"],
        )
    state.entities.append(eid)
    return eid


def _guess(state, owner, surface, guessed_id):
    """A committed capture-time provisional bind: a note, its mention, its token."""
    surface = f"{surface} {state.token}"
    note = bf.seed_experience(owner, state.token, n=len(state.seeded))
    state.seeded.append(note)
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.mentions (experience_id, entity_id, surface_form, "
            "field) values (%s::uuid, %s::uuid, %s, 'topics')",
            [note, guessed_id, surface],
        )
        block = open_provisional_binding_on_cursor(
            cur,
            experience_id=note,
            surface=surface,
            field="topics",
            entity_kind="concept",
            candidate_entity_id=guessed_id,
            candidate_name="guess",
            trgm_score=0.7,
            verification_score=0.7,
        )
    state.tokens.append(block["token"])
    return SimpleNamespace(token=block["token"], note=note, surface=surface)


def _pending_others(state):
    with connection.cursor() as cur:
        cur.execute(
            "select token::text from brain.disambiguations where status = 'pending' "
            "and token <> all(%s::uuid[])",
            [state.tokens],
        )
        return {r[0] for r in cur.fetchall()}


@pytest.fixture
def operator(live):
    token = bf.make_token()
    user = get_user_model().objects.create_superuser(email=f"{token}@e2e.example.net")
    state = SimpleNamespace(
        token=token, seeded=[], entities=[], tokens=[], session_key=None
    )
    try:
        state.session_key = bf.login_session(user)
        state.others = _pending_others(state)
        owner = str(user.pk)
        ios27 = _entity(state, "iOS 27")
        dev = _entity(state, ".env.clipdish-dev")
        galaxy = _entity(state, "Elite Dangerous galaxy map")
        vendor = _entity(state, "recommender vendor")
        capture = _entity(state, "POST /capture endpoint")
        state.ios = _guess(state, owner, "iOS 26", ios27)
        state.env = _guess(state, owner, ".env.clipdish-prod", dev)
        state.elite = [
            _guess(state, owner, "Elite Dangerous", galaxy),
            _guess(state, owner, "Elite Dangerous", galaxy),
        ]
        state.vendor = _guess(state, owner, "recommender vendors", vendor)
        state.capture = _guess(state, owner, "POST /capture", capture)
        state.guessed = {
            "ios": ios27,
            "env": dev,
            "galaxy": galaxy,
            "vendor": vendor,
            "capture": capture,
        }
        yield state
    finally:
        errors = []
        try:
            bf.cleanup(state.seeded, state.session_key, user, token)
        except Exception as exc:
            errors.append(exc)
        with connection.cursor() as cur:
            cur.execute(
                "delete from brain.disambiguations where token = any(%s::uuid[])",
                [state.tokens],
            )
            cur.execute(
                "select id::text from brain.entities where canonical_name like %s",
                [f"% {token}"],
            )
            entity_ids = sorted({r[0] for r in cur.fetchall()} | set(state.entities))
            cur.execute(
                "delete from brain.correction_events where target_id = any(%s::uuid[])",
                [entity_ids],
            )
            cur.execute(
                "delete from brain.merge_candidates where entity_a = any(%s::uuid[]) "
                "or entity_b = any(%s::uuid[])",
                [entity_ids, entity_ids],
            )
            cur.execute(
                "delete from brain.entities where id = any(%s::uuid[])", [entity_ids]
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


def _url(state):
    return f"/review?surface=disambiguations&q={state.token}"


def _row(page, guess):
    return page.locator(f"#review-item-{guess.token}")


def _mention_entity(guess):
    with connection.cursor() as cur:
        cur.execute(
            "select entity_id::text from brain.mentions "
            "where experience_id = %s::uuid and surface_form = %s",
            [guess.note, guess.surface],
        )
        return cur.fetchone()[0]


def _status(guess):
    with connection.cursor() as cur:
        cur.execute(
            "select status::text from brain.disambiguations where token = %s::uuid",
            [guess.token],
        )
        return cur.fetchone()[0]


def _aliases(entity_id):
    with connection.cursor() as cur:
        cur.execute(
            "select aliases from brain.entities where id = %s::uuid", [entity_id]
        )
        return cur.fetchone()[0] or []


def _corrections(entity_id):
    with connection.cursor() as cur:
        cur.execute(
            "select count(*) from brain.correction_events where target_id = %s::uuid",
            [entity_id],
        )
        return cur.fetchone()[0]


def test_hard_flags_first_and_premarked_then_bulk_submit(page, operator):
    page.goto(_url(operator))
    rows = page.get_by_test_id("guess-row")
    expect(rows).to_have_count(5)
    kinds = rows.evaluate_all("rs => rs.map(r => r.dataset.flagKind || '')")
    assert sorted(kinds[:2]) == ["numbers", "swapped"]
    assert kinds[2:] == ["part", "", ""]
    elite = _row(page, operator.elite[0])
    expect(elite.get_by_test_id("guess-count")).to_have_text("×2")
    expect(_row(page, operator.ios).get_by_test_id("guess-flag")).to_have_attribute(
        "data-hard", "true"
    )
    expect(elite.get_by_test_id("guess-flag")).to_have_attribute("data-hard", "false")
    for guess in (operator.ios, operator.env):
        expect(_row(page, guess).get_by_test_id("guess-mark")).to_be_checked()
    for guess in (operator.elite[0], operator.vendor, operator.capture):
        expect(_row(page, guess).get_by_test_id("guess-mark")).not_to_be_checked()
    expect(page.get_by_test_id("reject-count")).to_have_text("2")

    _row(page, operator.env).get_by_test_id("guess-mark").uncheck()
    expect(page.get_by_test_id("reject-count")).to_have_text("1")
    elite.get_by_test_id("guess-mark").check()
    # Counts are guesses, not rows: the Elite row holds two.
    expect(page.get_by_test_id("reject-count")).to_have_text("3")
    expect(page.get_by_test_id("confirm-count")).to_have_text("3")
    tab = page.locator("#review-tab-count-disambiguations")
    pending_before = int(tab.inner_text())

    dialogs = []
    page.on("dialog", lambda d: (dialogs.append(d.message), d.accept()))
    page.get_by_test_id("guess-submit").click()

    summary = page.get_by_test_id("bulk-summary")
    expect(summary).to_have_attribute("data-confirmed", "3")
    expect(summary).to_have_attribute("data-rejected", "3")
    expect(summary).to_have_attribute("data-refused", "0")
    expect(summary).to_be_focused()
    assert len(dialogs) == 1
    assert "3" in dialogs[0]
    expect(page.get_by_test_id("guess-row")).to_have_count(0)
    expect(tab).to_have_text(str(pending_before - 6))

    page.reload()
    expect(page.get_by_test_id("guess-row")).to_have_count(0)

    assert _status(operator.ios) == "resolved"
    assert _mention_entity(operator.ios) != operator.guessed["ios"]
    assert _corrections(operator.guessed["ios"]) == 1
    assert _status(operator.env) == "resolved"
    assert _mention_entity(operator.env) == operator.guessed["env"]
    assert operator.env.surface in _aliases(operator.guessed["env"])
    for guess in operator.elite:
        assert _status(guess) == "resolved"
        assert _mention_entity(guess) != operator.guessed["galaxy"]
    assert _corrections(operator.guessed["galaxy"]) == 2
    assert len({_mention_entity(g) for g in operator.elite}) == 1
    assert operator.elite[0].surface not in _aliases(operator.guessed["galaxy"])
    for key, guess in (("vendor", operator.vendor), ("capture", operator.capture)):
        assert _mention_entity(guess) == operator.guessed[key]
        assert guess.surface in _aliases(operator.guessed[key])
    assert operator.others <= _pending_others(operator)


def test_keyboard_moves_marks_and_enter_asks_first(page, operator):
    page.goto(_url(operator))
    rows = page.get_by_test_id("guess-row")
    expect(rows).to_have_count(5)
    expect(page.get_by_test_id("guess-keys-hint")).to_be_visible()

    # Keys only act once focus is inside the checklist.
    page.keyboard.press("j")
    page.keyboard.press("x")
    first = rows.nth(0).get_by_test_id("guess-mark")
    expect(first).not_to_be_focused()
    expect(page.get_by_test_id("reject-count")).to_have_text("2")

    first.focus()
    expect(first).to_be_checked()
    page.keyboard.press("x")
    expect(first).not_to_be_checked()
    expect(page.get_by_test_id("reject-count")).to_have_text("1")

    for _ in range(4):
        page.keyboard.press("j")
    last = rows.nth(4).get_by_test_id("guess-mark")
    expect(last).to_be_focused()
    page.keyboard.press("x")
    expect(last).to_be_checked()
    expect(page.get_by_test_id("reject-count")).to_have_text("2")
    page.keyboard.press("k")
    expect(rows.nth(3).get_by_test_id("guess-mark")).to_be_focused()

    dialogs = []
    page.on("dialog", lambda d: (dialogs.append(d.message), d.dismiss()))
    page.keyboard.press("Enter")
    page.get_by_test_id("guess-submit").wait_for()
    assert len(dialogs) == 1
    assert "2" in dialogs[0]
    expect(page.get_by_test_id("bulk-summary")).to_have_count(0)
    for guess in (operator.ios, operator.env, operator.vendor, *operator.elite):
        assert _status(guess) == "pending"
    assert operator.others <= _pending_others(operator)


@pytest.mark.parametrize("width", [1200, 375])
def test_checklist_fits_the_viewport(page, operator, width):
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(_url(operator))
    expect(page.get_by_test_id("guess-row")).to_have_count(5)
    box = page.get_by_test_id("guess-checklist").bounding_box()
    for el in (
        page.get_by_test_id("guess-submit"),
        *[page.get_by_test_id("guess-row").nth(i) for i in range(5)],
    ):
        b = el.bounding_box()
        assert b["x"] >= box["x"] - 0.5
        assert b["x"] + b["width"] <= box["x"] + box["width"] + 0.5
    overflow = page.evaluate(
        "document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    assert overflow <= 0


def test_a_rejected_submit_shows_a_visible_error_and_keeps_the_list(page, operator):
    page.goto(_url(operator))
    rows = page.get_by_test_id("guess-row")
    expect(rows).to_have_count(5)
    expect(page.get_by_test_id("guess-submit-error")).to_be_hidden()
    page.locator("input[name=shown]").first.evaluate("el => { el.value = 'nope'; }")

    page.on("dialog", lambda d: d.accept())
    page.get_by_test_id("guess-submit").click()

    error = page.get_by_test_id("guess-submit-error")
    expect(error).to_be_visible()
    expect(error).to_be_focused()
    expect(rows).to_have_count(5)
    for guess in (operator.ios, operator.env, operator.vendor, *operator.elite):
        assert _status(guess) == "pending"


def _retract_from_review(page, operator, guess):
    """Open the guess row's source note from Disambiguations and retract it (#160)."""
    page.goto(_url(operator))
    row = _row(page, guess)
    row.locator("summary").click()
    row.locator(f'a[href^="/experience/{guess.note}?next="]').click()
    expect(page).to_have_url(re.compile(rf"/experience/{guess.note}\?next="))
    _click_once_htmx_bound(page.get_by_role("button", name="Retract"))
    _click_once_htmx_bound(
        page.locator("#delete-modal").get_by_role("button", name="Retract")
    )
    page.wait_for_url(f"**{_url(operator)}")


def _click_once_htmx_bound(button):
    """Click an htmx button only after htmx has bound it: a click on a button
    swapped in a moment ago can land before its hx-post listener exists."""
    button.wait_for()
    button.page.wait_for_function(
        "el => el['htmx-internal-data'] && el['htmx-internal-data'].initHash",
        arg=button.element_handle(),
    )
    button.click()


def test_retract_from_a_guess_note_returns_to_the_tab_with_a_notice(page, operator):
    _retract_from_review(page, operator, operator.ios)

    notice = page.get_by_test_id("brain-notice")
    expect(notice).to_contain_text(operator.token)
    expect(notice).to_contain_text("1 guess")
    expect(_row(page, operator.ios)).to_have_count(0)
    expect(page.get_by_test_id("guess-row")).to_have_count(4)
    assert bf.is_retracted(operator.ios.note)
    assert _status(operator.ios) == "cancelled"
    assert _pending_others(operator) == operator.others


def test_retract_one_note_of_a_grouped_row_shrinks_the_row(page, operator):
    first, second = operator.elite
    page.goto(_url(operator))
    expect(_row(page, first).get_by_test_id("guess-count")).to_have_text("×2")

    _retract_from_review(page, operator, first)

    expect(page.get_by_test_id("brain-notice")).to_be_visible()
    kept = _row(page, second)
    expect(kept).to_be_visible()
    expect(kept.get_by_test_id("guess-count")).to_have_count(0)
    assert _status(first) == "cancelled"
    assert _status(second) == "pending"
