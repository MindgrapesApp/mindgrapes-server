# ABOUTME: Integration tests for the claim-validity pass (#173): a later used_to_work_at ends an
# ABOUTME: older works_at by setting valid_during and superseded_by, audited and idempotent.
import io
from datetime import UTC, datetime

import pytest
from django.core.management import call_command
from django.db import connection

from openbrain.brain.services.claim_validity import (
    plan_claim_validity,
    reconcile_claim_validity,
)
from openbrain.brain.tests.integration import _validity_seed as seed

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("brain_write_txn")]


def _reconcile():
    with connection.cursor() as cur:
        return reconcile_claim_validity(cur)


def _is_open(claim_id):
    until, _, ended_by = seed.validity(claim_id)
    return until is None and ended_by is None


def test_later_ender_ends_the_works_at_claim_and_keeps_it_asserted():
    shape = seed.woundy()

    _reconcile()

    until, lower_inf, ended_by = seed.validity(shape["works"])
    assert until == seed.B_AT
    assert lower_inf is True
    assert ended_by == shape["ender"]
    with connection.cursor() as cur:
        cur.execute(
            "select polarity::text from brain.claims where id = %s::uuid",
            [shape["works"]],
        )
        assert cur.fetchone()[0] == "asserted"


def test_the_ender_itself_is_never_ended():
    shape = seed.woundy()
    _reconcile()
    assert _is_open(shape["ender"])


def test_one_audit_row_and_a_second_run_writes_nothing():
    shape = seed.woundy()

    _reconcile()
    events = seed.pass_events(shape["works"])
    assert len(events) == 1
    assert events[0][1]["superseded_by"] == shape["ender"]
    assert events[0][1]["valid_during"] is not None

    again = _reconcile()
    assert again["ended"] == 0
    assert again["reopened"] == 0
    assert len(seed.pass_events(shape["works"])) == 1


def test_insertion_order_does_not_change_the_end_state():
    forward = seed.woundy()
    backward = seed.woundy(ender_first=True)

    _reconcile()

    assert seed.validity(forward["works"])[0] == seed.validity(backward["works"])[0]
    assert seed.validity(backward["works"])[2] == backward["ender"]


def test_ender_on_or_before_the_works_at_note_leaves_it_alone():
    p, o = seed.entity("person"), seed.entity("org")
    a = seed.note(occurred_at=seed.B_AT)
    works = seed.claim(p, o, a)
    b = seed.note(occurred_at=seed.B_AT)
    seed.claim(p, o, b, predicate="used_to_work_at", confidence=0.95)
    early = seed.note(occurred_at=seed.A_AT)
    seed.claim(p, o, early, predicate="used_to_work_at", confidence=0.95)

    _reconcile()

    assert _is_open(works)


def test_same_note_pair_is_a_tie_and_is_left_alone():
    p, o = seed.entity("person"), seed.entity("org")
    n = seed.note(occurred_at=seed.A_AT)
    works = seed.claim(p, o, n)
    seed.claim(p, o, n, predicate="used_to_work_at", confidence=0.95)

    with connection.cursor() as cur:
        plan = plan_claim_validity(cur)
    _reconcile()

    assert _is_open(works)
    assert plan["ties"] >= 1


def test_low_confidence_ender_does_not_end():
    shape = seed.woundy(ender_confidence=0.5)
    _reconcile()
    assert _is_open(shape["works"])


def test_suspected_ender_does_not_end():
    shape = seed.woundy(ender_confidence=0.9, ender_polarity="suspected")
    _reconcile()
    assert _is_open(shape["works"])


def test_ender_on_a_different_org_does_not_end():
    p, o, other = seed.entity("person"), seed.entity("org"), seed.entity("org")
    works = seed.claim(p, o, seed.note(occurred_at=seed.A_AT))
    seed.claim(
        p,
        other,
        seed.note(occurred_at=seed.B_AT),
        predicate="used_to_work_at",
        confidence=0.95,
    )
    _reconcile()
    assert _is_open(works)


def test_captured_at_orders_notes_without_occurred_at():
    p, o = seed.entity("person"), seed.entity("org")
    works = seed.claim(p, o, seed.note(captured_at=seed.A_AT))
    ender = seed.claim(
        p,
        o,
        seed.note(captured_at=seed.B_AT),
        predicate="used_to_work_at",
        confidence=0.95,
    )
    _reconcile()
    assert seed.validity(works)[0] == seed.B_AT
    assert seed.validity(works)[2] == ender


def test_claims_on_a_merged_subject_are_ended():
    p, o = seed.entity("person"), seed.entity("org")
    loser = seed.entity("person", merged_into=p)
    works = seed.claim(loser, o, seed.note(occurred_at=seed.A_AT))
    ender = seed.claim(
        p,
        o,
        seed.note(occurred_at=seed.B_AT),
        predicate="used_to_work_at",
        confidence=0.95,
    )
    _reconcile()
    assert seed.validity(works)[2] == ender


def test_hand_seeded_supersede_without_a_range_is_not_the_pass_row():
    shape = seed.woundy(ender_confidence=0.5)
    newer = seed.claim(shape["p"], shape["o"], seed.note(occurred_at=seed.B_AT))
    with connection.cursor() as cur:
        cur.execute(
            "update brain.claims set superseded_by = %s::uuid where id = %s::uuid",
            [newer, shape["works"]],
        )

    _reconcile()

    until, _, ended_by = seed.validity(shape["works"])
    assert until is None
    assert ended_by == newer
    assert seed.pass_events(shape["works"]) == []


def test_a_claim_whose_ender_disappears_is_reopened_with_an_audit_row():
    shape = seed.woundy()
    _reconcile()
    with connection.cursor() as cur:
        cur.execute(
            "update brain.claims set polarity = 'retracted' where id = %s::uuid",
            [shape["ender"]],
        )

    result = _reconcile()

    assert result["reopened"] >= 1
    assert _is_open(shape["works"])
    reasons = [r for r, _ in seed.pass_events(shape["works"])]
    assert sorted(reasons) == sorted(
        ["ended by a later used_to_work_at claim", "reopened: no later ender"]
    )


def test_command_dry_run_prints_the_change_and_writes_nothing():
    shape = seed.woundy()
    out = io.StringIO()

    call_command("reconcile_claim_validity", stdout=out)

    assert _is_open(shape["works"])
    assert seed.pass_events(shape["works"]) == []
    line = next(x for x in out.getvalue().splitlines() if shape["works"] in x)
    assert "works_at" in line
    assert "2026-07-24" in line


def test_command_apply_ends_the_claim_once():
    shape = seed.woundy()
    out = io.StringIO()

    call_command("reconcile_claim_validity", "--apply", stdout=out)

    assert seed.validity(shape["works"])[0] == datetime(2026, 7, 24, 14, 2, tzinfo=UTC)
    assert len(seed.pass_events(shape["works"])) == 1
