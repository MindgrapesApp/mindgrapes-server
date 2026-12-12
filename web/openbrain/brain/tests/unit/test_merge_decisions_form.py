# ABOUTME: Unit tests for _merge_decisions, which turns the /review/merges form into per-pair decisions.
# ABOUTME: Pure parsing: shown ids, ticked keep boxes, the chosen winner, bad ids and the batch cap.
import uuid

from django.http import QueryDict

from openbrain.brain.services.merge_batch import BATCH_SIZE
from openbrain.brain.views import _merge_decisions


def _form(**lists):
    q = QueryDict(mutable=True)
    for key, values in lists.items():
        q.setlist(key, values)
    return q


def test_shown_pairs_become_decisions_with_keep_and_winner():
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    q = _form(shown=[a, b], keep=[a])
    q["winner-" + b] = "w"

    assert _merge_decisions(q) == [
        {"id": a, "keep": True, "winner_id": None},
        {"id": b, "keep": False, "winner_id": "w"},
    ]


def test_bad_and_repeated_ids_are_dropped():
    a = str(uuid.uuid4())
    q = _form(shown=[a, "not-a-uuid", a])

    assert [d["id"] for d in _merge_decisions(q)] == [a]


def test_a_keep_box_for_an_unshown_pair_does_nothing():
    a, stray = str(uuid.uuid4()), str(uuid.uuid4())
    q = _form(shown=[a], keep=[stray])

    assert _merge_decisions(q) == [{"id": a, "keep": False, "winner_id": None}]


def test_the_batch_is_capped():
    q = _form(shown=[str(uuid.uuid4()) for _ in range(BATCH_SIZE + 5)])

    assert len(_merge_decisions(q)) == BATCH_SIZE
