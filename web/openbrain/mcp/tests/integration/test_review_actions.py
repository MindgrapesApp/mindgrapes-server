# ABOUTME: Integration tests for the MCP review actions (#164): resolve_merge_candidate and
# ABOUTME: confirm_claim, called through the real server against the dev Postgres.
import uuid

import pytest
from django.db import connection
from fastmcp.exceptions import ToolError

from openbrain.brain.services.review_briefs import describe_review_queue
from openbrain.brain.services.reviews import review_queue

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("brain_write_txn")]

_VEC = "[" + ",".join(["0.03"] * 1536) + "]"


def _id():
    return str(uuid.uuid4())


def _one(sql, params):
    with connection.cursor() as cur:
        cur.execute(sql, params)
        row = cur.fetchone()
        return row[0] if row else None


def _entity(name, kind="person"):
    eid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.entities (id, kind, canonical_name) "
            "values (%s::uuid, %s::brain.entity_kind, %s)",
            [eid, kind, name],
        )
    return eid


def _note(content="a review action source note"):
    eid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.experiences (id, content, embedding, owner, visibility) "
            "values (%s::uuid, %s, %s::vector, 'itest', 'private')",
            [eid, content, _VEC],
        )
    return eid


def _mention(note, entity, surface):
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.mentions (experience_id, entity_id, surface_form, field) "
            "values (%s::uuid, %s::uuid, %s, 'people')",
            [note, entity, surface],
        )


def _pair():
    """Two mentioned people and a pending candidate for them; review_queue lists it."""
    tag = _id()[:8]
    a = _entity(f"Grace Hopper {tag}")
    b = _entity(f"Grace {tag}")
    _mention(_note(), a, "Grace Hopper")
    _mention(_note(), b, "Grace")
    lo, hi = sorted([a, b])
    mid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.merge_candidates (id, entity_a, entity_b, similarity) "
            "values (%s::uuid, %s::uuid, %s::uuid, 0.8)",
            [mid, lo, hi],
        )
    assert mid in _queued_candidates()
    return mid, a, b


def _queued_candidates():
    return {r["id"] for r in review_queue("merge_candidates")["merge_candidates"]}


def _status(mid):
    return _one("select status from brain.merge_candidates where id=%s::uuid", [mid])


def test_keep_separate_leaves_queue_and_entities_untouched(call_tool):
    mid, a, b = _pair()
    names = {
        e: _one("select canonical_name from brain.entities where id=%s::uuid", [e])
        for e in (a, b)
    }

    out = call_tool("resolve_merge_candidate", {"id": mid, "decision": "keep_separate"})

    assert out["status"] == "kept_separate"
    assert mid not in _queued_candidates()
    for e in (a, b):
        assert (
            _one("select merged_into from brain.entities where id=%s::uuid", [e])
            is None
        )
        assert (
            _one("select canonical_name from brain.entities where id=%s::uuid", [e])
            == names[e]
        )


def test_merge_by_candidate_stamps_merged(call_tool):
    mid, a, b = _pair()

    out = call_tool(
        "resolve_merge_candidate", {"id": mid, "decision": "merge", "winner_id": a}
    )

    assert (out["status"], out["winner_id"], out["loser_id"]) == ("merged", a, b)
    assert (
        str(_one("select merged_into from brain.entities where id=%s::uuid", [b])) == a
    )
    assert _status(mid) == "merged"


def test_merge_follows_a_side_merged_elsewhere(call_tool):
    # #167: the short-name side was folded into a third entity after the pair
    # was raised. The card names that live entity and the merge lands on it.
    mid, a, b = _pair()
    live = _entity(f"Grace Brewster {_id()[:8]}")
    _mention(_note(), live, "Grace Brewster")
    with connection.cursor() as cur:
        cur.execute(
            "update brain.entities set merged_into = %s::uuid where id = %s::uuid",
            [live, b],
        )
    card = call_tool("review_queue", {"kind": "merge_candidates"})
    row = next(r for r in card["merge_candidates"] if r["id"] == mid)
    live_name = _one(
        "select canonical_name from brain.entities where id=%s::uuid", [live]
    )
    assert live_name in {row["entity_a_name"], row["entity_b_name"]}

    out = call_tool(
        "resolve_merge_candidate", {"id": mid, "decision": "merge", "winner_id": a}
    )

    assert (out["status"], out["winner_id"], out["loser_id"]) == ("merged", a, live)
    assert (
        str(_one("select merged_into from brain.entities where id=%s::uuid", [live]))
        == a
    )
    assert (
        str(_one("select merged_into from brain.entities where id=%s::uuid", [b])) == a
    )
    assert _status(mid) == "merged"


def test_resolving_twice_is_already_handled(call_tool):
    mid, _, _ = _pair()
    call_tool("resolve_merge_candidate", {"id": mid, "decision": "keep_separate"})

    with pytest.raises(ToolError, match="already"):
        call_tool("resolve_merge_candidate", {"id": mid, "decision": "keep_separate"})


def test_merge_without_winner_refuses_and_stays_pending(call_tool):
    mid, _, _ = _pair()

    with pytest.raises(ToolError, match="winner_id must be one of"):
        call_tool("resolve_merge_candidate", {"id": mid, "decision": "merge"})

    assert _status(mid) == "pending"


def test_keep_separate_ignores_winner(call_tool):
    mid, a, b = _pair()

    out = call_tool(
        "resolve_merge_candidate",
        {"id": mid, "decision": "keep_separate", "winner_id": a},
    )

    assert out["status"] == "kept_separate"
    assert _one("select merged_into from brain.entities where id=%s::uuid", [b]) is None


def test_unknown_candidate_not_found(call_tool):
    with pytest.raises(ToolError, match="not found"):
        call_tool("resolve_merge_candidate", {"id": _id(), "decision": "keep_separate"})


def _low_claim():
    """An inferred claim at confidence 0.2 from a live note; review_queue lists it."""
    tag = _id()[:8]
    subject, obj = _entity(f"Ada {tag}"), _entity(f"Acme {tag}", "concept")
    cid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.claims (id, subject_id, predicate, object_entity_id, "
            "confidence) values (%s::uuid, %s::uuid, 'works_at', %s::uuid, 0.2)",
            [cid, subject, obj],
        )
        cur.execute(
            "insert into brain.claim_sources (claim_id, experience_id, support_kind) "
            "values (%s::uuid, %s::uuid, 'inferred')",
            [cid, _note(f"Ada {tag} works at Acme {tag}")],
        )
    assert cid in _queued_claims()
    return cid


def _queued_claims():
    rows = review_queue("low_confidence_claims")["low_confidence_claims"]
    return {r["claim_id"] for r in rows}


def _audits(cid):
    with connection.cursor() as cur:
        cur.execute(
            "select created_by from brain.correction_events "
            "where target_kind = 'claim' and target_id = %s::uuid",
            [cid],
        )
        return [r[0] for r in cur.fetchall()]


def test_confirm_claim_leaves_queue_and_audits(call_tool):
    cid = _low_claim()

    out = call_tool("confirm_claim", {"claim_id": cid})

    assert out["confidence"] == pytest.approx(0.9)
    assert float(
        _one("select confidence from brain.claims where id=%s::uuid", [cid])
    ) == pytest.approx(0.9)
    assert cid not in _queued_claims()
    assert _audits(cid) == ["mcp:confirm_claim"]


def test_confirm_retracted_claim_refused(call_tool):
    cid = _low_claim()
    with connection.cursor() as cur:
        cur.execute(
            "update brain.claims set polarity = 'retracted' where id = %s::uuid", [cid]
        )

    with pytest.raises(ToolError, match="retracted"):
        call_tool("confirm_claim", {"claim_id": cid})


def test_confirm_twice_already_confirmed(call_tool):
    cid = _low_claim()
    call_tool("confirm_claim", {"claim_id": cid})

    with pytest.raises(ToolError, match="already"):
        call_tool("confirm_claim", {"claim_id": cid})

    assert len(_audits(cid)) == 1


def test_unknown_claim_no_longer_exists(call_tool):
    with pytest.raises(ToolError, match="no longer exists"):
        call_tool("confirm_claim", {"claim_id": _id()})


def _brief(surface, key, value):
    briefs = describe_review_queue(review_queue(surface), "itest")[surface]
    return next(i for i in briefs if i[key] == value)


def _choice(item, tool, **match):
    return next(
        c
        for c in item["choices"]
        if c["how"]["tool"] == tool
        and all(c["how"]["args"].get(k) == v for k, v in match.items())
    )


def test_keep_separate_brief_how_clears_the_pair(call_tool):
    mid, _, _ = _pair()
    how = _choice(
        _brief("merge_candidates", "id", mid),
        "resolve_merge_candidate",
        decision="keep_separate",
    )["how"]

    call_tool(how["tool"], how["args"])

    assert _status(mid) == "kept_separate"


def test_confirm_brief_how_clears_the_claim(call_tool):
    cid = _low_claim()
    how = _choice(_brief("low_confidence_claims", "claim_id", cid), "confirm_claim")[
        "how"
    ]

    call_tool(how["tool"], how["args"])

    assert cid not in _queued_claims()
