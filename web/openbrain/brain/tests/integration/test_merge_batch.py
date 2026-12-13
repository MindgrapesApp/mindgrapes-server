# ABOUTME: Integration tests for batch merge decisions (WO-7): the rows the batch page shows, and one
# ABOUTME: submit that merges or keeps apart many pairs with one audit row each. Made-up names.
import uuid

import pytest
from django.db import connection

from openbrain.brain.services.merge_batch import decide_merges, merge_batch_rows

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("brain_write_txn")]

VIEWER = "itest-merges"
_VEC = "[" + ",".join(["0.03"] * 1536) + "]"


def _id():
    return str(uuid.uuid4())


def _note(content):
    eid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.experiences (id, content, embedding, owner) "
            "values (%s::uuid, %s, %s::vector, %s)",
            [eid, content, _VEC, VIEWER],
        )
    return eid


def _entity(name, kind="org"):
    eid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.entities (id, kind, canonical_name) "
            "values (%s::uuid, %s::brain.entity_kind, %s)",
            [eid, kind, name],
        )
    return eid


def _mention(note, entity):
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.mentions (experience_id, entity_id, surface_form, field) "
            "values (%s::uuid, %s::uuid, 'x', 'topics')",
            [note, entity],
        )


def _claim(subject, note):
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.claims (subject_id, predicate, object_literal, "
            "confidence) values (%s::uuid, 'discussed', 'a fact', 0.9) "
            "returning id::text",
            [subject],
        )
        cid = cur.fetchone()[0]
        cur.execute(
            "insert into brain.claim_sources (claim_id, experience_id, support_kind, "
            "source_confidence, extracted_by) values "
            "(%s::uuid, %s::uuid, 'verbatim', 0.9, 'itest')",
            [cid, note],
        )


def _pair(tag, *, kind_b="org", rich_b=False):
    """Two look-alike entities, each mentioned by its own note; b is richer when asked."""
    a = _entity(f"Zq{tag} Labs")
    b = _entity(f"Zq{tag} Labs Inc", kind_b)
    note_a, note_b = _note(f"zq{tag} note about A"), _note(f"zq{tag} note about B")
    _mention(note_a, a)
    _mention(note_b, b)
    if rich_b:
        _mention(_note(f"zq{tag} second note about B"), b)
        _claim(b, note_b)
    lo, hi = sorted([a, b])
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.merge_candidates (entity_a, entity_b, similarity) "
            "values (%s::uuid, %s::uuid, 0.8) returning id::text",
            [lo, hi],
        )
        return {"id": cur.fetchone()[0], "a": a, "b": b}


def _status(candidate_id):
    with connection.cursor() as cur:
        cur.execute(
            "select status from brain.merge_candidates where id = %s::uuid",
            [candidate_id],
        )
        return cur.fetchone()[0]


def _audit_rows(*entity_ids):
    with connection.cursor() as cur:
        cur.execute(
            "select count(*) from brain.correction_events "
            "where target_kind = 'entity' and target_id = any(%s::uuid[])",
            [list(entity_ids)],
        )
        return cur.fetchone()[0]


def test_rows_show_both_sides_with_counts_excerpts_and_the_richer_side_as_winner():
    tag = uuid.uuid4().hex[:8]
    pair = _pair(tag, rich_b=True)

    rows = merge_batch_rows(VIEWER, query=f"zq{tag}")

    assert [r["id"] for r in rows] == [pair["id"]]
    row = rows[0]
    sides = {s["id"]: s for s in row["sides"]}
    assert sides[pair["a"]]["name"] == f"Zq{tag} Labs"
    assert sides[pair["a"]]["kind"] == "org"
    assert sides[pair["a"]]["notes"] == 1
    assert sides[pair["a"]]["claims"] == 0
    assert sides[pair["b"]]["notes"] == 2
    assert sides[pair["b"]]["claims"] == 1
    assert sides[pair["a"]]["excerpt"] == f"zq{tag} note about A"
    assert f"zq{tag}" in sides[pair["b"]]["excerpt"]
    assert row["winner_id"] == pair["b"]


def test_one_submit_merges_unticked_pairs_and_keeps_ticked_ones_apart():
    tag = uuid.uuid4().hex[:8]
    pairs = [_pair(f"{tag}{n}") for n in range(25)]
    keep = {pairs[0]["id"], pairs[1]["id"]}
    decisions = [
        {"id": p["id"], "keep": p["id"] in keep, "winner_id": p["a"]} for p in pairs
    ]

    result = decide_merges(decisions, actor="ui-session:itest")

    assert result["merged"] == 23
    assert result["kept_separate"] == 2
    assert result["failures"] == []
    for p in pairs:
        expected = "kept_separate" if p["id"] in keep else "merged"
        assert _status(p["id"]) == expected
        assert _audit_rows(p["a"], p["b"]) == 1


def test_a_refused_row_is_reported_and_the_rest_commit():
    tag = uuid.uuid4().hex[:8]
    good = _pair(f"{tag}a")
    clash = _pair(f"{tag}b", kind_b="person")  # merge refuses a kind mismatch

    result = decide_merges(
        [
            {"id": clash["id"], "keep": False, "winner_id": clash["a"]},
            {"id": good["id"], "keep": False, "winner_id": good["a"]},
        ],
        actor="ui-session:itest",
    )

    assert result["merged"] == 1
    assert [f["id"] for f in result["failures"]] == [clash["id"]]
    assert result["failures"][0]["reason"]
    assert _status(clash["id"]) == "pending"
    assert _status(good["id"]) == "merged"


def test_an_already_decided_pair_is_reported_not_redone():
    tag = uuid.uuid4().hex[:8]
    pair = _pair(tag)
    decide_merges([{"id": pair["id"], "keep": True, "winner_id": pair["a"]}], actor="x")

    result = decide_merges(
        [{"id": pair["id"], "keep": False, "winner_id": pair["a"]}], actor="x"
    )

    assert result["merged"] == 0
    assert [f["id"] for f in result["failures"]] == [pair["id"]]
    assert _status(pair["id"]) == "kept_separate"


def test_side_claim_count_leaves_out_a_claim_on_a_retired_entity():
    tag = uuid.uuid4().hex[:8]
    pair = _pair(tag)
    junk = _entity(f"Zq{tag} junk")
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.claims (subject_id, predicate, object_entity_id, "
            "confidence) values (%s::uuid, 'knows', %s::uuid, 0.9)",
            [pair["a"], junk],
        )

    def claims_a():
        row = merge_batch_rows(VIEWER, query=f"zq{tag} labs")[0]
        return {s["id"]: s for s in row["sides"]}[pair["a"]]["claims"]

    assert claims_a() == 1
    with connection.cursor() as cur:
        cur.execute(
            "update brain.entities set retired_at = now() where id = %s::uuid", [junk]
        )
    assert claims_a() == 0
