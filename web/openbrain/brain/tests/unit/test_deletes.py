"""Unit tests for the delete write service (no Postgres).

StubCursor replays the multi-statement soft-delete flow so the sole-source
retraction logic, the idempotent re-delete no-op, the owner guard, and the
privacy 404 ladder are all driven in-memory. Sole-source SQL correctness against
the real schema is asserted in the integration suite.
"""

import json
from datetime import UTC, datetime

import pytest

from openbrain.brain.exceptions import ExperienceNotFound, NotOwner
from openbrain.brain.services.deletes import get_usage, soft_delete_experience
from openbrain.brain.tests.unit._support import StubCursor, patch_brain_cursor

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _no_claim_validity_pass(monkeypatch):
    """StubCursor pops one queued result per execute; the #173 pass's lock and plan
    queries would drain it. The pass and every hook are covered in integration."""
    monkeypatch.setattr(
        "openbrain.brain.services.deletes.lock_claim_validity", lambda cursor: None
    )
    monkeypatch.setattr(
        "openbrain.brain.services.deletes.reconcile_claim_validity", lambda cursor: None
    )


ID = "11111111-1111-1111-1111-111111111111"
_DEL = "openbrain.brain.services.deletes"
_DT = datetime(2026, 6, 20, 12, 0, tzinfo=UTC)


def _patch(monkeypatch, cursor):
    patch_brain_cursor(monkeypatch, cursor, module=_DEL)


def test_soft_delete_owner_retracts_sole_source_claim(monkeypatch):
    cursor = StubCursor(
        [
            ([], []),  # retract advisory lock (#118)
            (["owner", "visibility", "deleted_at"], [("alice", "private", None)]),
            (
                ["claim_id", "subject", "predicate", "object", "retract"],
                [("claimA", "Acme", "discussed", "x", True)],
            ),  # cascade claims: claimA has no other live source
            (["entity_id", "name", "kind", "orphaned"], []),  # cascade entities
            (["token", "question"], []),  # cascade guesses
            ([], []),  # lock claimA
            ([], []),  # retract claimA
            ([], []),  # correction: claim
            (["deleted_at"], [(_DT,)]),  # soft-delete returning deleted_at
            (["token"], []),  # cancel the note's pending guesses
            ([], []),  # correction: experience
        ]
    )
    _patch(monkeypatch, cursor)

    result = soft_delete_experience("alice", ID)

    assert result["deleted_at"] == _DT
    assert result["retracted_claim_ids"] == ["claimA"]
    assert result["already_deleted"] is False
    # One claim correction then one experience correction.
    claim_corr_sql, claim_corr_params = cursor.calls[7]
    assert "correction_events" in claim_corr_sql
    assert claim_corr_params[0] == "claim"
    assert json.loads(claim_corr_params[3]) == {"polarity": "retracted"}
    exp_corr_sql, exp_corr_params = cursor.calls[10]
    assert exp_corr_params[0] == "experience"
    assert json.loads(exp_corr_params[2]) == {"deleted_at": None}
    assert exp_corr_params[5] == "ui-session:alice"


def test_soft_delete_is_idempotent_no_op_when_already_deleted(monkeypatch):
    cursor = StubCursor(
        [
            ([], []),  # retract advisory lock (#118)
            (["owner", "visibility", "deleted_at"], [("alice", "private", _DT)]),
        ]
    )
    _patch(monkeypatch, cursor)

    result = soft_delete_experience("alice", ID)

    assert result["already_deleted"] is True
    assert result["deleted_at"] == _DT  # the original timestamp is kept
    assert result["retracted_claim_ids"] == []
    # No cascade scan, no update, no corrections: only the lock and SELECT ran.
    assert len(cursor.calls) == 2


def test_soft_delete_non_owner_but_readable_raises_not_owner(monkeypatch):
    cursor = StubCursor(
        [
            ([], []),  # retract advisory lock (#118)
            (["owner", "visibility", "deleted_at"], [("bob", "shared", None)]),
        ]
    )
    _patch(monkeypatch, cursor)

    with pytest.raises(NotOwner):
        soft_delete_experience("alice", ID)
    # Nothing ran after the ownership SELECT.
    assert len(cursor.calls) == 2


def test_soft_delete_private_not_mine_raises_not_found(monkeypatch):
    cursor = StubCursor(
        [
            ([], []),  # retract advisory lock (#118)
            (["owner", "visibility", "deleted_at"], [("bob", "private", None)]),
        ]
    )
    _patch(monkeypatch, cursor)

    with pytest.raises(ExperienceNotFound):
        soft_delete_experience("alice", ID)


def test_soft_delete_missing_raises_not_found(monkeypatch):
    cursor = StubCursor([([], []), (["owner", "visibility", "deleted_at"], [])])
    _patch(monkeypatch, cursor)

    with pytest.raises(ExperienceNotFound):
        soft_delete_experience("alice", ID)


def test_get_usage_returns_counts_for_readable_row(monkeypatch):
    cursor = StubCursor(
        [
            (["owner", "visibility"], [("alice", "private")]),
            (
                ["claim_count", "mentioned_entity_count", "mentioned_entity_names"],
                [(3, 2, ["Acme", "Fernworks"])],
            ),
        ]
    )
    _patch(monkeypatch, cursor)

    usage = get_usage("alice", ID)

    assert usage["claim_count"] == 3
    assert usage["mentioned_entity_count"] == 2
    assert usage["mentioned_entity_names"] == ["Acme", "Fernworks"]


def test_get_usage_missing_is_none(monkeypatch):
    cursor = StubCursor([(["owner", "visibility"], [])])
    _patch(monkeypatch, cursor)
    assert get_usage("alice", ID) is None


def test_get_usage_private_not_mine_is_none(monkeypatch):
    cursor = StubCursor([(["owner", "visibility"], [("bob", "private")])])
    _patch(monkeypatch, cursor)
    assert get_usage("alice", ID) is None


# --- batch retract precedence (404 > 403 > 409) --------------------------------

OTHER_ID = "22222222-2222-2222-2222-222222222222"
MISSING_ID = "33333333-3333-3333-3333-333333333333"
THIRD_ID = "44444444-4444-4444-4444-444444444444"


def _row(id, owner="alice", visibility="private", superseded_by=None):
    return {
        "id": id,
        "owner": owner,
        "visibility": visibility,
        "deleted_at": None,
        "superseded_by": superseded_by,
    }


def test_check_batch_precedence_missing_beats_not_owned():
    from openbrain.brain.services.deletes import _check_batch

    rows = [_row(OTHER_ID, owner="bob", visibility="shared")]
    with pytest.raises(ExperienceNotFound):
        _check_batch("alice", [OTHER_ID, MISSING_ID], rows=rows)


def test_check_batch_not_owned_beats_superseded():
    from openbrain.brain.services.deletes import _check_batch

    rows = [
        _row(OTHER_ID, owner="bob", visibility="shared"),
        _row(ID, superseded_by=THIRD_ID),
    ]
    with pytest.raises(NotOwner):
        _check_batch("alice", [ID, OTHER_ID], rows=rows)


def test_check_batch_superseded_raises():
    from openbrain.brain.exceptions import Superseded
    from openbrain.brain.services.deletes import _check_batch

    rows = [_row(ID), _row(OTHER_ID, superseded_by=ID)]
    with pytest.raises(Superseded):
        _check_batch("alice", [ID, OTHER_ID], rows=rows)


def test_check_batch_private_not_mine_is_not_found():
    from openbrain.brain.services.deletes import _check_batch

    rows = [_row(OTHER_ID, owner="bob", visibility="private")]
    with pytest.raises(ExperienceNotFound):
        _check_batch("alice", [OTHER_ID], rows=rows)
