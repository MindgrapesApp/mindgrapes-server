# ABOUTME: End-to-end tests for retire_entity / unretire_entity over MCP (#128 S2): the owner picks a
# ABOUTME: merge card's retire choice from review_queue, calls it, and can undo it with unretire_entity.
import uuid

import pytest
from django.db import connection

from openbrain.brain.services import entities

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("brain_write_txn")]

_VEC = "[" + ",".join(["0.03"] * 1536) + "]"


@pytest.fixture(autouse=True)
def _no_embeddings(monkeypatch):
    monkeypatch.setattr(entities, "embed_query", lambda _text: [0.03] * 1536)


def _id():
    return str(uuid.uuid4())


def _one(sql, params=()):
    with connection.cursor() as cur:
        cur.execute(sql, params)
        row = cur.fetchone()
        return row[0] if row else None


def _entity(name, merged_into=None):
    eid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.entities (id, kind, canonical_name, merged_into) "
            "values (%s::uuid, 'person', %s, %s::uuid)",
            [eid, name, merged_into],
        )
    return eid


def _note(*, deleted=False, superseded=False):
    eid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.experiences (id, content, embedding, owner, visibility, "
            "deleted_at) values (%s::uuid, 'a retire e2e note', %s::vector, 'itest', "
            "'private', case when %s then now() end)",
            [eid, _VEC, deleted],
        )
        if superseded:
            cur.execute(
                "update brain.experiences set superseded_by = %s::uuid "
                "where id = %s::uuid",
                [_note(), eid],
            )
    return eid


def _mention(note, entity, surface):
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.mentions (experience_id, entity_id, surface_form, field) "
            "values (%s::uuid, %s::uuid, %s, 'people')",
            [note, entity, surface],
        )


def _claim(subject, note):
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.claims (subject_id, predicate, object_literal, confidence) "
            "values (%s::uuid, 'works_at', 'Zq Labs', 0.9) returning id::text",
            [subject],
        )
        cid = cur.fetchone()[0]
        cur.execute(
            "insert into brain.claim_sources (claim_id, experience_id, support_kind) "
            "values (%s::uuid, %s::uuid, 'verbatim')",
            [cid, note],
        )
    return cid


def _candidate(a, b):
    lo, hi = sorted([a, b])
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.merge_candidates (entity_a, entity_b, similarity) "
            "values (%s::uuid, %s::uuid, 0.8) returning id::text",
            [lo, hi],
        )
        return cur.fetchone()[0]


def _world():
    """A well-attested full name and a bare first name with one live mention."""
    tag = uuid.uuid4().hex[:8]
    full = _entity(f"Zqwilma Flint {tag}")
    bare_name = f"Zqwilma{tag}"
    bare = _entity(bare_name)
    for _ in range(3):
        _mention(_note(), full, "Wilma Flint")
    _claim(full, _note())
    _mention(_note(), bare, "Wilma")
    # A soft-deleted note and a superseded one mention the bare side: neither
    # is a live note.
    _mention(_note(deleted=True), bare, "Wilma")
    _mention(_note(superseded=True), bare, "Wilma")
    mid = _candidate(full, bare)
    return {"full": full, "bare": bare, "bare_name": bare_name, "mid": mid}


def _card(call_tool, mid):
    queue = call_tool("review_queue", {"kind": "merge_candidates"})
    card = next((c for c in queue["merge_candidates"] if c["id"] == mid), None)
    return queue, card


def _retire_choices(card):
    return [
        c for c in card["choices"] if (c["how"] or {}).get("tool") == "retire_entity"
    ]


def _resolves(call_tool, name, entity_id):
    out = call_tool("resolve_entity", {"name": name})
    return entity_id in [c["entity_id"] for c in out["candidates"]]


def test_owner_retires_a_bare_name_from_its_merge_card_and_can_undo_it(call_tool):
    w = _world()
    queue, card = _card(call_tool, w["mid"])
    assert card is not None
    before_total = queue["totals"]["merge_candidates"]
    choice = next(
        c for c in _retire_choices(card) if c["how"]["args"]["entity_id"] == w["bare"]
    )
    assert _resolves(call_tool, w["bare_name"], w["bare"])

    call_tool(choice["how"]["tool"], choice["how"]["args"])

    queue, card = _card(call_tool, w["mid"])
    assert card is None
    assert queue["totals"]["merge_candidates"] == before_total - 1
    assert (
        _one("select status from brain.merge_candidates where id=%s::uuid", [w["mid"]])
        == "skipped"
    )
    assert not _resolves(call_tool, w["bare_name"], w["bare"])

    call_tool("unretire_entity", {"entity_id": w["bare"]})

    assert _resolves(call_tool, w["bare_name"], w["bare"])
    assert (
        _one("select status from brain.merge_candidates where id=%s::uuid", [w["mid"]])
        == "skipped"
    )
    assert _card(call_tool, w["mid"])[1] is None


def test_every_merge_card_offers_a_retire_choice_for_each_live_side(call_tool):
    w = _world()
    queue = call_tool("review_queue", {"kind": "merge_candidates"})

    for card in queue["merge_candidates"]:
        ids = {c["how"]["args"]["entity_id"] for c in _retire_choices(card)}
        assert len(_retire_choices(card)) == 2
        assert len(ids) == 2
    card = next(c for c in queue["merge_candidates"] if c["id"] == w["mid"])
    assert {c["how"]["args"]["entity_id"] for c in _retire_choices(card)} == {
        w["full"],
        w["bare"],
    }


def test_a_side_merged_elsewhere_is_retired_through_its_live_entity(call_tool):
    w = _world()
    live = _entity(f"Zqwilma live {uuid.uuid4().hex[:8]}")
    _mention(_note(), live, "Wilma")
    with connection.cursor() as cur:
        cur.execute(
            "update brain.entities set merged_into = %s::uuid where id = %s::uuid",
            [live, w["bare"]],
        )

    card = _card(call_tool, w["mid"])[1]

    ids = {c["how"]["args"]["entity_id"] for c in _retire_choices(card)}
    assert ids == {w["full"], live}


def test_card_counts_match_the_dry_run(call_tool):
    w = _world()
    card = _card(call_tool, w["mid"])[1]

    for side in (w["full"], w["bare"]):
        letter = "a" if card["entity_a"] == side else "b"
        dry = call_tool("retire_entity", {"entity_id": side, "dry_run": True})
        assert card[f"entity_{letter}_live_notes"] == dry["notes"]
        assert card[f"entity_{letter}_claims"] == dry["claims"]
        label = next(
            c["label"]
            for c in _retire_choices(card)
            if c["how"]["args"]["entity_id"] == side
        )
        if dry["notes"] or dry["claims"]:
            assert str(dry["notes"]) in label and str(dry["claims"]) in label
    # The bare side's soft-deleted and superseded notes do not count as live.
    bare_letter = "a" if card["entity_a"] == w["bare"] else "b"
    assert card[f"entity_{bare_letter}_live_notes"] == 1


def test_dry_run_writes_nothing_and_matches_the_apply(call_tool):
    w = _world()
    corrections = _one(
        "select count(*) from brain.correction_events where target_id=%s::uuid",
        [w["bare"]],
    )

    dry = call_tool("retire_entity", {"entity_id": w["bare"], "dry_run": True})

    assert (
        _one("select retired_at from brain.entities where id=%s::uuid", [w["bare"]])
        is None
    )
    assert (
        _one(
            "select count(*) from brain.correction_events where target_id=%s::uuid",
            [w["bare"]],
        )
        == corrections
    )
    assert dry["merge_candidates"] == [w["mid"]]

    applied = call_tool("retire_entity", {"entity_id": w["bare"], "reason": "junk"})

    for key in ("notes", "claims", "orphans", "merge_candidates", "guesses"):
        assert applied[key] == dry[key]
    assert applied["correction_event_id"]
