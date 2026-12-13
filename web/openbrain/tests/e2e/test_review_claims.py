# ABOUTME: Playwright e2e for low-confidence claim actions and card guidance on /review (#143 S2).
# ABOUTME: Seeds a superuser, notes, entities, claims and a provisional bind in the dev Postgres, then deletes them.
"""Run with the dev stack up, like `make dev-test-e2e` but pointed at this file:

    PGHOST=localhost PGPORT=5435 POSTGRES_DB=openbrain_dev POSTGRES_USER=openbrain \\
        POSTGRES_PASSWORD=devpassword uv run pytest \\
        openbrain/tests/e2e/test_review_claims.py -m e2e \\
        --ds=config.settings.test_integration

Every row is committed to the dev database, so the fixture deletes exactly what
it seeded: claims and their correction events through bf.cleanup, then the
entities and the disambiguation it added.
"""

import json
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
from openbrain.brain.return_to import review_next_query
from openbrain.tests.e2e import brain_fixtures as bf

pytestmark = [pytest.mark.e2e]

DEV_DB = "openbrain_dev"
LOW = "/review?surface=low_confidence_claims"
DISAMBIGUATIONS = "/review?surface=disambiguations"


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


def _entity(token, name, kind="person"):
    eid = str(uuid.uuid4())
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.entities (id, kind, canonical_name) "
            "values (%s::uuid, %s::brain.entity_kind, %s)",
            [eid, kind, f"{name} {token}"],
        )
    return eid


def _claim(subject, obj, note):
    cid = str(uuid.uuid4())
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.claims (id, subject_id, predicate, object_entity_id, "
            "confidence) values (%s::uuid, %s::uuid, 'works_at', %s::uuid, 0.001)",
            [cid, subject, obj],
        )
        cur.execute(
            "insert into brain.claim_sources (claim_id, experience_id, support_kind) "
            "values (%s::uuid, %s::uuid, 'inferred')",
            [cid, note],
        )
    return cid


def _provisional_bind(note, guessed, surface):
    context = {
        "kind": "provisional_binding",
        "experience_id": note,
        "surface": surface,
        "field": "people",
        "entity_kind": "person",
        "source": "capture",
        "provisional_entity_id": guessed,
        "candidate_entity_ids": [guessed],
    }
    options = [
        {
            "label": "Same as the guess",
            "value": {"action": "confirm", "entity_id": guessed},
        },
        {
            "label": f'Different: "{surface}" is another person with a long name',
            "value": {"action": "reject"},
        },
    ]
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.disambiguations (question, options, context) "
            "values (%s, %s::jsonb, %s::jsonb) returning token::text",
            [f"Is {surface} the guess?", json.dumps(options), json.dumps(context)],
        )
        return cur.fetchone()[0]


@pytest.fixture
def operator(live):
    token = bf.make_token()
    user = get_user_model().objects.create_superuser(email=f"{token}@e2e.example.net")
    state = SimpleNamespace(
        token=token, seeded=[], entities=[], tokens=[], session_key=None
    )
    try:
        state.session_key = bf.login_session(user)
        note = bf.seed_experience(str(user.pk), token)
        state.seeded.append(note)
        ada = _entity(token, "Ada")
        acme = _entity(token, "Acme", kind="org")
        state.entities += [ada, acme]
        state.claims = [_claim(ada, acme, note), _claim(acme, ada, note)]
        state.tokens.append(_provisional_bind(note, ada, f"Ada L {token}"))
        state.note = note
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


def _claim_state(cid):
    with connection.cursor() as cur:
        cur.execute(
            "select polarity::text, confidence from brain.claims where id = %s::uuid",
            [cid],
        )
        return cur.fetchone()


def _assert_buttons_inside(card):
    box = card.bounding_box()
    buttons = card.locator("button")
    for i in range(buttons.count()):
        b = buttons.nth(i).bounding_box()
        if b is None:  # hidden, e.g. the merge modal before it opens
            continue
        label = buttons.nth(i).inner_text()
        assert b["x"] >= box["x"] - 0.5, label
        assert b["x"] + b["width"] <= box["x"] + box["width"] + 0.5, label


def test_looks_right_and_retract_resolve_low_confidence_claims(page, operator):
    confirm_cid, retract_cid = operator.claims
    page.goto(LOW)
    keep = page.locator(f"#review-item-{confirm_cid}")
    drop = page.locator(f"#review-item-{retract_cid}")
    expect(keep.get_by_test_id("claim-statement")).to_contain_text(operator.token)
    href = f"/experience/{operator.note}{review_next_query('low_confidence_claims')}"
    expect(keep.locator(f'a[href="{href}"]')).to_be_visible()
    expect(keep.get_by_test_id("review-if-skipped")).to_be_visible()

    keep.get_by_role("button", name=re.compile(r"^Looks right")).click()
    expect(keep.locator("button")).to_have_count(0)
    drop.get_by_role("button", name=re.compile(r"^Retract")).click()
    expect(drop.locator("button")).to_have_count(0)

    expect(keep.get_by_test_id("review-action-error")).to_have_count(0)
    expect(drop.get_by_test_id("review-action-error")).to_have_count(0)
    polarity, confidence = _claim_state(confirm_cid)
    assert polarity != "retracted" and confidence == pytest.approx(0.9)
    assert _claim_state(retract_cid)[0] == "retracted"

    page.goto(LOW)
    expect(page.locator(f"#review-item-{confirm_cid}")).to_have_count(0)
    expect(page.locator(f"#review-item-{retract_cid}")).to_have_count(0)


@pytest.mark.parametrize("width", [1200, 375])
def test_cards_show_skip_default_and_keep_buttons_inside(page, operator, width):
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{DISAMBIGUATIONS}&q={operator.token}")
    card = page.locator(f"#review-item-{operator.tokens[0]}")
    # Provisional binds render as checklist rows (#143 S3): the row says what
    # ticking and leaving it unticked do, and one page line says what leaving
    # the page does (the checklist has no per-row buttons or skip).
    card.locator("summary").click()
    expect(card.get_by_test_id("review-if-skipped")).to_have_count(0)
    unticked = card.locator('[data-testid=guess-effect][data-kind="unticked"]')
    expect(unticked).to_be_visible()
    expect(unticked).to_contain_text(operator.token)
    expect(
        card.locator('[data-testid=guess-effect][data-kind="ticked"]')
    ).to_be_visible()
    expect(page.get_by_test_id("guess-if-left")).to_be_visible()
    _assert_buttons_inside(card)

    page.goto(LOW)
    claim_card = page.locator(f"#review-item-{operator.claims[0]}")
    expect(claim_card.get_by_test_id("review-if-skipped")).to_be_visible()
    _assert_buttons_inside(claim_card)


@pytest.mark.parametrize("width", [1200, 375])
def test_every_card_keeps_buttons_inside(page, operator, width):
    """Whatever merge and correction cards are pending stay inside their box."""
    page.set_viewport_size({"width": width, "height": 900})
    for surface in ("merge_candidates", "proposed_corrections"):
        page.goto(f"/review?surface={surface}")
        cards = page.locator("#review-list > .box")
        for i in range(cards.count()):
            _assert_buttons_inside(cards.nth(i))
