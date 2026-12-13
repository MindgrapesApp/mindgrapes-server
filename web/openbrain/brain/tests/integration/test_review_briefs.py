# ABOUTME: Integration tests for the agent-facing review_queue briefs (#143 S5) on real brain.* rows:
# ABOUTME: names not UUIDs, bind warnings and groups, viewer-scoped excerpts, and `how` round-trips.
import json
import time
import uuid

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from openbrain.brain.services import entities, review_briefs, reviews
from openbrain.brain.services.reviews import (
    open_provisional_binding_on_cursor,
    review_queue,
)
from openbrain.mcp.schemas import ReviewQueueResult
from openbrain.mcp.serialization import serialize

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("brain_write_txn")]

_VEC = "[" + ",".join(["0.03"] * 1536) + "]"


def _id():
    return str(uuid.uuid4())


def _entity(name, kind="concept"):
    eid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.entities (id, kind, canonical_name) "
            "values (%s::uuid, %s::brain.entity_kind, %s)",
            [eid, kind, name],
        )
    return eid


def _note(content="a brief source note", owner="itest", visibility="private"):
    eid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.experiences (id, content, embedding, owner, visibility) "
            "values (%s::uuid, %s, %s::vector, %s, %s::brain.visibility)",
            [eid, content, _VEC, owner, visibility],
        )
    return eid


def _mention(note, entity, surface, field="topics"):
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.mentions (experience_id, entity_id, surface_form, field) "
            "values (%s::uuid, %s::uuid, %s, %s)",
            [note, entity, surface, field],
        )


def _guess(surface, guessed_id, guessed_name, note=None):
    note = note or _note()
    _mention(note, guessed_id, surface)
    with connection.cursor() as cur:
        block = open_provisional_binding_on_cursor(
            cur,
            experience_id=note,
            surface=surface,
            field="topics",
            entity_kind="concept",
            candidate_entity_id=guessed_id,
            candidate_name=guessed_name,
            trgm_score=0.7,
            verification_score=0.7,
        )
    return block["token"], note


def _one(sql, params):
    with connection.cursor() as cur:
        cur.execute(sql, params)
        row = cur.fetchone()
        return row[0] if row else None


def _briefed(surface, viewer="itest"):
    return review_briefs.describe_review_queue(review_queue(surface), viewer)[surface]


def _item(items, key, value):
    return next(i for i in items if i[key] == value)


def _choice_for(item, action):
    """The choice whose how picks the stored option with this value.action."""
    return next(
        c
        for c in item["choices"]
        if c["how"]
        and item["options"][c["how"]["args"]["choice"]]["value"]["action"] == action
    )


def test_merge_brief_uses_names_and_its_merge_args_resolve_the_pair():
    tag = _id()[:8]
    a = _entity(f"Ada Lovelace {tag}", "person")
    b = _entity(f"Ada {tag}", "person")
    _mention(_note(), a, "Ada Lovelace", "people")
    for _ in range(2):
        _mention(_note(), b, "Ada", "people")
    lo, hi = sorted([a, b])
    mid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.merge_candidates (id, entity_a, entity_b, similarity) "
            "values (%s::uuid, %s::uuid, %s::uuid, 0.8)",
            [mid, lo, hi],
        )

    item = _item(_briefed("merge_candidates"), "id", mid)

    assert f"Ada Lovelace {tag}" in item["summary"]
    assert a not in item["summary"] and b not in item["summary"]
    assert item["stakes_notes"] == 3
    first = item["choices"][0]
    assert first["how"]["args"] == {"id": mid, "decision": "merge", "winner_id": b}
    reviews.resolve_merge_candidate(mid, "confirm", winner_id=b)
    assert (
        _one("select status from brain.merge_candidates where id=%s::uuid", [mid])
        == "merged"
    )


def test_bind_brief_warns_on_ios_26_vs_27_and_its_reject_args_repoint_the_note():
    tag = "briefsios"
    ios = _entity(f"iOS 27 {tag}")
    token, note = _guess(f"iOS 26 {tag}", ios, f"iOS 27 {tag}")

    item = _item(_briefed("disambiguations"), "token", token)

    assert item["warning"]["kind"] == "numbers" and item["warning"]["hard"]
    assert f'"iOS 26 {tag}"' in item["summary"]
    assert ios not in item["summary"]
    assert item["excerpt"] == "a brief source note"
    hidden = _item(_briefed("disambiguations", "someone-else"), "token", token)
    assert hidden["excerpt"] is None
    reject = _choice_for(item, "reject")
    args = reject["how"]["args"]
    assert reject["how"]["tool"] == "resolve_disambiguation"
    reviews.resolve_disambiguation(args["token"], args["choice"])
    assert _one(
        "select status::text from brain.disambiguations where token=%s::uuid",
        [token],
    ) == ("resolved")
    moved = _one(
        "select entity_id::text from brain.mentions "
        "where experience_id=%s::uuid and surface_form=%s",
        [note, f"iOS 26 {tag}"],
    )
    assert moved != ios


def test_duplicated_bind_carries_group_size_and_its_confirm_args_resolve():
    tag = "briefsgroup"
    vendor = _entity(f"vendor {tag}")
    t1, _ = _guess(f"vendors {tag}", vendor, f"vendor {tag}")
    t2, _ = _guess(f"Vendors {tag}", vendor, f"vendor {tag}")

    items = _briefed("disambiguations")
    first, second = _item(items, "token", t1), _item(items, "token", t2)

    assert first["group_size"] == 2 and second["group_size"] == 2
    # Both rows share a created_at here, so either may lead the group.
    leader, member = (first, second) if "group_tokens" in first else (second, first)
    assert sorted(leader["group_tokens"]) == sorted([t1, t2])
    assert member["group_of"] == leader["token"]
    assert "warning" not in first
    confirm = _choice_for(first, "confirm")
    reviews.resolve_disambiguation(**confirm["how"]["args"])
    assert (
        _one(
            "select status::text from brain.disambiguations where token=%s::uuid",
            [t1],
        )
        == "resolved"
    )


def test_low_confidence_excerpt_is_viewer_scoped_and_retract_args_retract():
    ada = _entity("Ada briefs", "person")
    acme = _entity("Acme briefs", "org")
    cid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.claims (id, subject_id, predicate, object_entity_id, "
            "confidence) values (%s::uuid, %s::uuid, 'works_at', %s::uuid, 0.2)",
            [cid, ada, acme],
        )
        cur.execute(
            "insert into brain.claim_sources (claim_id, experience_id, support_kind) "
            "values (%s::uuid, %s::uuid, 'inferred')",
            [cid, _note("Ada started at Acme briefs", owner="itest")],
        )

    mine = _item(_briefed("low_confidence_claims", "itest"), "claim_id", cid)
    theirs = _item(_briefed("low_confidence_claims", "someone-else"), "claim_id", cid)

    assert "Ada briefs works_at Acme briefs" in mine["summary"]
    assert mine["excerpt"] == "Ada started at Acme briefs"
    assert theirs["excerpt"] is None
    retract = next(c for c in mine["choices"] if c["how"]["tool"] == "retract_claim")
    entities.retract_claim(**retract["how"]["args"])
    assert (
        _one("select polarity::text from brain.claims where id=%s::uuid", [cid])
        == "retracted"
    )


def test_correction_brief_quotes_the_note_and_its_reject_args_resolve():
    note = _note("Lunch with Ada briefs", owner="itest")
    proposal = reviews.propose_correction(
        "experience", note, {"action": "delete", "note": "duplicate"}, reason="dup"
    )

    item = _item(_briefed("proposed_corrections", "itest"), "id", proposal["id"])
    hidden = _item(
        _briefed("proposed_corrections", "someone-else"), "id", proposal["id"]
    )

    assert "Lunch with Ada briefs" in item["summary"]
    assert "Lunch with Ada briefs" not in hidden["summary"]
    assert note not in hidden["summary"]
    reject = item["choices"][1]["how"]["args"]
    reviews.resolve_correction(reject["id"], reject["decision"], viewer="itest")
    assert (
        _one(
            "select status::text from brain.proposed_corrections where id=%s::uuid",
            [proposal["id"]],
        )
        == "rejected"
    )


def test_contradiction_brief_states_both_claims():
    ada = _entity("Ada contra", "person")
    rome = _entity("Rome contra", "place")
    oslo = _entity("Oslo contra", "place")
    newer = _id()
    older = _id()
    with connection.cursor() as cur:
        for cid, city, sup in ((newer, oslo, None), (older, rome, newer)):
            cur.execute(
                "insert into brain.claims (id, subject_id, predicate, "
                "object_entity_id, superseded_by) "
                "values (%s::uuid, %s::uuid, 'lives_in', %s::uuid, %s::uuid)",
                [cid, ada, city, sup],
            )

    item = _item(_briefed("contradictions"), "claim_id", older)

    assert item["statement"] == "Ada contra lives_in Rome contra"
    assert item["superseded_by_statement"] == "Ada contra lives_in Oslo contra"
    assert "Rome contra" in item["summary"] and "Oslo contra" in item["summary"]
    assert item["choices"] == []


def test_entity_correction_names_the_entity_and_its_apply_args_rename():
    ent = _entity("Ada typo briefs", "person")
    proposal = reviews.propose_correction(
        "entity", ent, {"action": "rename", "new_canonical_name": "Ada briefs"}
    )

    item = _item(_briefed("proposed_corrections"), "id", proposal["id"])

    assert '"Ada typo briefs"' in item["summary"]
    assert ent not in item["summary"]
    apply = item["choices"][0]["how"]["args"]
    assert apply["decision"] == "apply"
    reviews.resolve_correction(apply["id"], apply["decision"], viewer="itest")
    assert (
        _one("select canonical_name from brain.entities where id=%s::uuid", [ent])
        == "Ada briefs"
    )


def test_every_surface_validates_against_the_mcp_output_schema():
    _guess("iOS 26 briefsschema", _entity("iOS 27 briefsschema"), "x")
    _briefed_all = review_briefs.describe_review_queue(review_queue("all"), "itest")
    result = ReviewQueueResult.model_validate(serialize(_briefed_all))
    assert any(d.summary for d in result.disambiguations)


def test_limit_returns_hard_warnings_first_with_totals_on_real_rows():
    tag = "briefslimit"
    vendor = _entity(f"vendor {tag}")
    for _ in range(3):
        _guess(f"vendors {tag}", vendor, "v")
    hard, _ = _guess(f"iOS 26 {tag}", _entity(f"iOS 27 {tag}"), "i")
    rows = review_queue("disambiguations")

    out = review_briefs.describe_review_queue(rows, "itest", limit=1)

    assert out["totals"]["disambiguations"] == len(rows["disambiguations"])
    (only,) = out["disambiguations"]
    assert only["warning"]["hard"] is True
    ReviewQueueResult.model_validate(
        serialize({**review_queue("disambiguations"), **out})
    )


def test_disambiguation_briefs_batch_their_queries_at_production_scale():
    """560 pending binds (production's backlog) cost the same queries as three."""
    tag = "briefsscale"
    entities_ = [_entity(f"thing {n} {tag}") for n in range(400)]
    tokens = []
    for n in range(560):
        k = n % 400
        token, _ = _guess(f"thing {k} {tag}", entities_[k], f"thing {k} {tag}")
        tokens.append(token)
    rows = review_queue("disambiguations")["disambiguations"]
    ours = [r for r in rows if r["token"] in set(tokens)]
    assert len(ours) == 560

    with CaptureQueriesContext(connection) as small:
        review_briefs.describe_review_queue({"disambiguations": ours[:3]}, "itest")
    started = time.perf_counter()
    with CaptureQueriesContext(connection) as large:
        out = review_briefs.describe_review_queue({"disambiguations": ours}, "itest")
    elapsed = time.perf_counter() - started
    limited = review_briefs.describe_review_queue(
        {"disambiguations": ours}, "itest", limit=25
    )

    assert len(large.captured_queries) == len(small.captured_queries)
    assert len(out["disambiguations"]) == 560
    assert len(limited["disambiguations"]) == 25
    assert limited["totals"]["disambiguations"] == 560
    bare = len(json.dumps({"disambiguations": ours}, default=str))
    full = len(json.dumps(serialize(out)))
    page = len(json.dumps(serialize(limited)))
    print(
        f"\nS5 timing: 560 binds briefed in {elapsed:.3f}s, "
        f"{len(large.captured_queries)} queries; bytes: {bare} before briefs, "
        f"{full} briefed (limit=None), {page} briefed (limit=25)"
    )


def test_totals_are_true_counts_past_the_list_cap_and_only_for_loaded_surfaces():
    from openbrain.brain.services.mcp_reads import pending_reviews

    subject = _entity("Capped briefs", "person")
    note = _note("capped low-confidence source")
    with connection.cursor() as cur:
        for _ in range(reviews.REVIEW_LIST_CAP + 5):
            cid = _id()
            cur.execute(
                "insert into brain.claims (id, subject_id, predicate, object_literal, "
                "confidence) values (%s::uuid, %s::uuid, 'related_to', 'x', 0.1)",
                [cid, subject],
            )
            cur.execute(
                "insert into brain.claim_sources (claim_id, experience_id, "
                "support_kind) values (%s::uuid, %s::uuid, 'inferred')",
                [cid, note],
            )
    queue = review_queue("low_confidence_claims")
    assert len(queue["low_confidence_claims"]) == reviews.REVIEW_LIST_CAP

    out = review_briefs.describe_review_queue(
        queue, "itest", limit=3, kind="low_confidence_claims"
    )

    expected = pending_reviews()["low_confidence_claims"]
    assert expected > reviews.REVIEW_LIST_CAP
    assert out["totals"] == {"low_confidence_claims": expected}
    assert len(out["low_confidence_claims"]) == 3
    ReviewQueueResult.model_validate(serialize(out))
