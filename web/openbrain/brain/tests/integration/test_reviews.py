"""Integration tests for the review/correction/disambiguation services (#120).

Seeds queue rows, runs a service, asserts the brain.* effect; brain_write_txn
rolls everything back. review_queue is not viewer-scoped, so assertions check
seeded ids are present rather than asserting exact counts.

Requires the dev stack up (make dev-up); run via make dev-test-integration.
"""

import uuid

import pytest
from django.db import connection

from openbrain.brain.services import reviews
from openbrain.brain.services.mcp_reads import pending_reviews
from openbrain.brain.services.reviews import (
    attach_entity_names,
    merge_candidate_evidence,
    propose_correction,
    request_disambiguation,
    resolve_correction,
    resolve_disambiguation,
    resolve_merge_candidate,
    review_queue,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("brain_write_txn")]

_VEC = "[" + ",".join(["0.01"] * 1536) + "]"


def _new_id():
    return str(uuid.uuid4())


def _seed_entity(kind="person", canonical_name=None):
    eid = _new_id()
    name = canonical_name or f"itest-{eid[:8]}"
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.entities (id, kind, canonical_name) "
            "values (%s::uuid, %s::brain.entity_kind, %s)",
            [eid, kind, name],
        )
    return eid


def _seed_experience(content="seed", owner="itest", visibility="private"):
    eid = _new_id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.experiences (id, content, embedding, owner, visibility) "
            "values (%s::uuid, %s, %s::vector, %s, %s::brain.visibility)",
            [eid, content, _VEC, owner, visibility],
        )
    return eid


def _seed_claim(
    subject_id,
    *,
    object_entity_id=None,
    predicate="relates_to",
    polarity="asserted",
    confidence=None,
    superseded_by=None,
):
    cid = _new_id()
    cols = ["id", "subject_id", "object_entity_id", "predicate", "polarity"]
    vals = ["%s::uuid", "%s::uuid", "%s::uuid", "%s", "%s::brain.polarity"]
    params = [cid, subject_id, object_entity_id, predicate, polarity]
    if confidence is not None:
        cols.append("confidence")
        vals.append("%s")
        params.append(confidence)
    if superseded_by is not None:
        cols.append("superseded_by")
        vals.append("%s::uuid")
        params.append(superseded_by)
    with connection.cursor() as cur:
        cur.execute(
            f"insert into brain.claims ({', '.join(cols)}) values ({', '.join(vals)})",
            params,
        )
    return cid


def _seed_claim_source(claim_id, experience_id, support_kind="verbatim"):
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.claim_sources (claim_id, experience_id, support_kind) "
            "values (%s::uuid, %s::uuid, %s::brain.support_kind)",
            [claim_id, experience_id, support_kind],
        )


def _seed_mention(experience_id, entity_id, surface_form, field="people"):
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.mentions (experience_id, entity_id, surface_form, field) "
            "values (%s::uuid, %s::uuid, %s, %s)",
            [experience_id, entity_id, surface_form, field],
        )


def _seed_merge_candidate(a, b, similarity=0.7):
    lo, hi = sorted([a, b])
    mid = _new_id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.merge_candidates (id, entity_a, entity_b, similarity) "
            "values (%s::uuid, %s::uuid, %s::uuid, %s)",
            [mid, lo, hi, similarity],
        )
    return mid


def _scalar(sql, params):
    with connection.cursor() as cur:
        cur.execute(sql, params)
        row = cur.fetchone()
        return row[0] if row else None


# --- review_queue -------------------------------------------------------------


def test_review_queue_all_surfaces_pending_items():
    a = _mentioned(_seed_entity())
    b = _mentioned(_seed_entity())
    mc = _seed_merge_candidate(a, b)

    ent = _seed_entity()
    exp = _seed_experience()
    low = _seed_claim(ent, confidence=0.3)
    _seed_claim_source(low, exp, support_kind="inferred")

    newer = _seed_claim(ent)
    older = _seed_claim(ent, superseded_by=newer)

    dis = request_disambiguation("Which Karen?", [{"label": "A"}, {"label": "B"}])
    pid = propose_correction(
        "entity", ent, {"action": "rename", "new_canonical_name": "Z"}
    )["id"]

    q = review_queue("all")
    assert mc in {r["id"] for r in q["merge_candidates"]}
    assert low in {r["claim_id"] for r in q["low_confidence_claims"]}
    assert older in {r["claim_id"] for r in q["contradictions"]}
    assert dis["token"] in {r["token"] for r in q["disambiguations"]}
    assert pid in {r["id"] for r in q["proposed_corrections"]}
    # jsonb must surface as parsed objects, not strings
    seeded = next(r for r in q["proposed_corrections"] if r["id"] == pid)
    assert seeded["suggested_change"]["action"] == "rename"


def test_review_queue_scoped_skips_other_surfaces():
    a = _mentioned(_seed_entity())
    b = _mentioned(_seed_entity())
    mc = _seed_merge_candidate(a, b)
    q = review_queue("merge_candidates")
    assert mc in {r["id"] for r in q["merge_candidates"]}
    # Scoping skips the other queries entirely, so they stay empty regardless of
    # what else is pending in the shared dev DB.
    assert q["proposed_corrections"] == []
    assert q["disambiguations"] == []
    assert q["contradictions"] == []


# --- merge-candidate impact gate (mindgrapes-server#18) ------------------------


def _seed_concept(mentions=0):
    eid = _seed_entity(kind="concept")
    for i in range(mentions):
        _seed_mention(_seed_experience(f"ctx-{eid[:8]}-{i}"), eid, "tag", "topics")
    return eid


def test_review_queue_defers_zero_impact_concept_pair():
    before = review_queue("merge_candidates")
    mc = _seed_merge_candidate(_seed_concept(mentions=1), _seed_concept(mentions=1))
    q = review_queue("merge_candidates")
    assert mc not in {r["id"] for r in q["merge_candidates"]}
    assert q["merge_candidates_deferred"] == before["merge_candidates_deferred"] + 1


def test_review_queue_deferred_pair_resurfaces_with_claim():
    a = _seed_concept(mentions=1)
    b = _seed_concept(mentions=1)
    mc = _seed_merge_candidate(a, b)
    _seed_claim(a)
    q = review_queue("merge_candidates")
    assert mc in {r["id"] for r in q["merge_candidates"]}


def test_review_queue_concept_pair_with_two_mentions_visible():
    mc = _seed_merge_candidate(_seed_concept(mentions=2), _seed_concept(mentions=1))
    q = review_queue("merge_candidates")
    assert mc in {r["id"] for r in q["merge_candidates"]}


def test_review_queue_person_pair_not_deferred():
    mc = _seed_merge_candidate(_mentioned(_seed_entity()), _mentioned(_seed_entity()))
    q = review_queue("merge_candidates")
    assert mc in {r["id"] for r in q["merge_candidates"]}


def test_pending_reviews_count_excludes_deferred():
    before = pending_reviews()["merge_candidates"]
    _seed_merge_candidate(_seed_concept(mentions=1), _seed_concept(mentions=1))
    assert pending_reviews()["merge_candidates"] == before
    _seed_merge_candidate(_mentioned(_seed_entity()), _mentioned(_seed_entity()))
    assert pending_reviews()["merge_candidates"] == before + 1


# --- merge stakes order + husk deferral (#143 S4) -----------------------------


def _mentioned(entity_id, mentions=1):
    """Give an entity mentions so a pair built from it is not a husk (#143 S4)."""
    for _ in range(mentions):
        _seed_mention(_seed_experience(), entity_id, "m")
    return entity_id


def _merge_ids():
    return [r["id"] for r in review_queue("merge_candidates")["merge_candidates"]]


def test_merge_candidates_ordered_by_stakes_before_similarity():
    # high: 3 + 1 notes, 1 claim = 5 at stake, low similarity.
    a = _mentioned(_seed_entity(), 3)
    b = _mentioned(_seed_entity())
    _seed_claim(b)
    high = _seed_merge_candidate(a, b, similarity=0.56)
    # low: 1 + 1 notes, no claims = 2 at stake, high similarity.
    low = _seed_merge_candidate(
        _mentioned(_seed_entity()), _mentioned(_seed_entity()), similarity=0.95
    )
    ids = _merge_ids()
    assert ids.index(high) < ids.index(low)


def test_merge_candidates_equal_stakes_ordered_by_similarity():
    lower = _seed_merge_candidate(
        _mentioned(_seed_entity()), _mentioned(_seed_entity()), similarity=0.6
    )
    higher = _seed_merge_candidate(
        _mentioned(_seed_entity()), _mentioned(_seed_entity()), similarity=0.8
    )
    ids = _merge_ids()
    assert ids.index(higher) < ids.index(lower)


def test_merge_candidates_claims_as_object_count_toward_stakes():
    a = _mentioned(_seed_entity())
    b = _mentioned(_seed_entity())
    for _ in range(3):
        _seed_claim(_seed_entity(), object_entity_id=b)
    with_claims = _seed_merge_candidate(a, b, similarity=0.56)
    plain = _seed_merge_candidate(
        _mentioned(_seed_entity()), _mentioned(_seed_entity()), similarity=0.95
    )
    ids = _merge_ids()
    assert ids.index(with_claims) < ids.index(plain)


def test_merge_candidates_retracted_claims_do_not_count_toward_stakes():
    a = _mentioned(_seed_entity())
    b = _mentioned(_seed_entity())
    for _ in range(3):
        _seed_claim(b, polarity="retracted")
    retracted = _seed_merge_candidate(a, b, similarity=0.6)
    plain = _seed_merge_candidate(
        _mentioned(_seed_entity()), _mentioned(_seed_entity()), similarity=0.8
    )
    ids = _merge_ids()
    assert ids.index(plain) < ids.index(retracted)


def test_review_queue_merge_rows_keep_mcp_shape():
    _seed_merge_candidate(_mentioned(_seed_entity()), _mentioned(_seed_entity()))
    rows = review_queue("merge_candidates")["merge_candidates"]
    assert rows
    for row in rows:
        assert set(row) == {"id", "entity_a", "entity_b", "similarity", "created_at"}


def test_husk_pair_deferred_and_excluded_from_pending_reviews():
    before_q = review_queue("merge_candidates")
    before_count = pending_reviews()["merge_candidates"]
    husk = _seed_merge_candidate(_mentioned(_seed_entity(), 2), _seed_entity())
    q = review_queue("merge_candidates")
    assert husk not in {r["id"] for r in q["merge_candidates"]}
    assert q["merge_candidates_deferred"] == before_q["merge_candidates_deferred"] + 1
    assert pending_reviews()["merge_candidates"] == before_count


def test_husk_with_only_retracted_claims_stays_deferred():
    empty = _seed_entity()
    _seed_claim(empty, polarity="retracted")
    husk = _seed_merge_candidate(_mentioned(_seed_entity()), empty)
    assert husk not in _merge_ids()


def test_husk_pair_reappears_when_husk_gains_a_mention():
    empty = _seed_entity()
    husk = _seed_merge_candidate(_mentioned(_seed_entity()), empty)
    before_count = pending_reviews()["merge_candidates"]
    _mentioned(empty)
    assert husk in _merge_ids()
    assert pending_reviews()["merge_candidates"] == before_count + 1


def test_husk_pair_reappears_when_husk_gains_a_claim_as_object():
    empty = _seed_entity()
    husk = _seed_merge_candidate(_mentioned(_seed_entity()), empty)
    _seed_claim(_seed_entity(), object_entity_id=empty)
    assert husk in _merge_ids()


def test_husk_rule_counts_mentions_of_merged_children():
    # The side is a live survivor whose only mention sits on an entity merged
    # into it: the decision is about real notes, so it is not a husk.
    survivor = _seed_entity()
    child = _mentioned(_seed_entity())
    _merge_into(child, survivor)
    pair = _seed_merge_candidate(_mentioned(_seed_entity()), survivor)
    assert pair in _merge_ids()


def test_husk_rule_follows_a_merged_side_to_its_survivor():
    # The side itself was merged elsewhere: count the survivor it points at.
    survivor = _mentioned(_seed_entity())
    tombstone = _seed_entity()
    _merge_into(tombstone, survivor)
    pair = _seed_merge_candidate(_mentioned(_seed_entity()), tombstone)
    assert pair in _merge_ids()


# --- pairs already decided under another row (#153) --------------------------


def test_pair_kept_apart_under_another_row_is_hidden_after_a_merge():
    # (a, b1) pending, (a, b2) kept apart; b1 merges into b2, so (a, b1) now
    # asks the question the owner already answered.
    a = _mentioned(_seed_entity())
    b1 = _mentioned(_seed_entity())
    b2 = _mentioned(_seed_entity())
    stale = _seed_merge_candidate(a, b1)
    resolve_merge_candidate(_seed_merge_candidate(a, b2), "reject")
    assert stale in _merge_ids()
    before_q = review_queue("merge_candidates")
    before_count = pending_reviews()["merge_candidates"]

    _merge_into(b1, b2)

    q = review_queue("merge_candidates")
    assert stale not in {r["id"] for r in q["merge_candidates"]}
    assert q["merge_candidates_deferred"] == before_q["merge_candidates_deferred"]
    assert pending_reviews()["merge_candidates"] == before_count - 1


def test_pair_kept_apart_is_hidden_when_the_decided_row_names_a_merged_entity():
    # The verdict was recorded against b1, which later merged into b2; the
    # pending row names b2 directly.
    a = _mentioned(_seed_entity())
    b1 = _mentioned(_seed_entity())
    b2 = _mentioned(_seed_entity())
    resolve_merge_candidate(_seed_merge_candidate(a, b1), "reject")
    _merge_into(b1, b2)
    stale = _seed_merge_candidate(a, b2)
    assert stale not in _merge_ids()


def test_pair_whose_sides_are_now_one_entity_is_hidden():
    a = _mentioned(_seed_entity())
    b = _mentioned(_seed_entity())
    pair = _seed_merge_candidate(a, b)
    before_count = pending_reviews()["merge_candidates"]
    _merge_into(b, a)
    assert pair not in _merge_ids()
    assert pending_reviews()["merge_candidates"] == before_count - 1


def test_confirming_a_row_already_decided_elsewhere_is_refused():
    # A stale page or an agent holding an old queue still has the hidden row's
    # id; confirming it must not merge a pair the owner kept apart. The verdict
    # sits on b1, since merged into b2, so both sides of the stale row are live
    # and merge_entities alone would not refuse.
    a = _mentioned(_seed_entity())
    b1 = _mentioned(_seed_entity())
    b2 = _mentioned(_seed_entity())
    resolve_merge_candidate(_seed_merge_candidate(a, b1), "reject")
    _merge_into(b1, b2)
    stale = _seed_merge_candidate(a, b2)

    with pytest.raises(ValueError, match="already decided"):
        resolve_merge_candidate(stale, "confirm", winner_id=a)

    assert _scalar("select merged_into from brain.entities where id = %s", [a]) is None
    assert (
        _scalar("select status from brain.merge_candidates where id = %s", [stale])
        == "pending"
    )


def test_kept_apart_verdict_does_not_hide_pairs_with_other_entities():
    a = _mentioned(_seed_entity())
    b = _mentioned(_seed_entity())
    c = _mentioned(_seed_entity())
    resolve_merge_candidate(_seed_merge_candidate(a, b), "reject")
    other = _seed_merge_candidate(a, c)
    assert other in _merge_ids()


def test_attach_entity_names_adds_stakes_for_merge_cards():
    a = _mentioned(_seed_entity(), 2)
    b = _mentioned(_seed_entity())
    shared = _seed_experience()
    _seed_mention(shared, a, "a")
    _seed_mention(shared, b, "b")
    _seed_claim(a, object_entity_id=b)
    _seed_claim(b)
    _seed_claim(b, polarity="retracted")
    mc = _seed_merge_candidate(a, b)
    rows = attach_entity_names(
        review_queue("merge_candidates")["merge_candidates"], "merge_candidates"
    )
    row = next(r for r in rows if r["id"] == mc)
    # Distinct notes across both sides (the shared note once) and distinct live
    # claims touching either side (the a->b claim once).
    assert row["stakes_notes"] == 4
    assert row["stakes_claims"] == 2


def test_merge_page_rows_keep_the_loaders_stakes_without_a_second_query(
    monkeypatch,
):
    a = _mentioned(_seed_entity(), 2)
    b = _mentioned(_seed_entity())
    _seed_claim(a, object_entity_id=b)
    mc = _seed_merge_candidate(a, b)

    def boom(ids):
        raise AssertionError("stakes were computed a second time")

    monkeypatch.setattr(reviews, "_merge_stakes", boom)
    rows = attach_entity_names(
        review_queue("merge_candidates", stakes=True)["merge_candidates"],
        "merge_candidates",
    )
    row = next(r for r in rows if r["id"] == mc)
    assert (row["stakes_notes"], row["stakes_claims"]) == (3, 1)
    plain = next(
        r for r in review_queue("merge_candidates")["merge_candidates"] if r["id"] == mc
    )
    assert "stakes_notes" not in plain and "stakes_claims" not in plain


# --- propose / resolve_correction ---------------------------------------------


def test_resolve_correction_reject_stamps_without_mutating():
    ent = _seed_entity(canonical_name="Keep Name")
    pid = propose_correction(
        "entity", ent, {"action": "rename", "new_canonical_name": "Nope"}
    )["id"]
    res = resolve_correction(pid, "reject")
    assert res["status"] == "rejected"
    assert (
        _scalar("select canonical_name from brain.entities where id=%s::uuid", [ent])
        == "Keep Name"
    )
    assert (
        _scalar(
            "select status from brain.proposed_corrections where id=%s::uuid", [pid]
        )
        == "rejected"
    )


def test_resolve_correction_apply_rename_dispatches_and_stamps():
    ent = _seed_entity(canonical_name="Wrong Name")
    pid = propose_correction(
        "entity", ent, {"action": "rename", "new_canonical_name": "Right Name"}
    )["id"]
    res = resolve_correction(pid, "apply")
    assert res["status"] == "applied"
    assert res["dispatched_tool"] == "rename_entity"
    assert res["result"]["new_canonical_name"] == "Right Name"
    assert (
        _scalar("select canonical_name from brain.entities where id=%s::uuid", [ent])
        == "Right Name"
    )
    assert (
        _scalar(
            "select status from brain.proposed_corrections where id=%s::uuid", [pid]
        )
        == "applied"
    )


def test_resolve_correction_apply_retract_dispatches():
    ent = _seed_entity()
    claim = _seed_claim(ent)
    pid = propose_correction("claim", claim, {"action": "retract"})["id"]
    res = resolve_correction(pid, "apply")
    assert res["dispatched_tool"] == "retract_claim"
    assert (
        _scalar("select polarity::text from brain.claims where id=%s::uuid", [claim])
        == "retracted"
    )


def test_resolve_correction_apply_repoint_dispatches_split():
    src = _seed_entity(kind="person", canonical_name="Karen")
    exp = _seed_experience()
    _seed_mention(exp, src, "Karen")
    pid = propose_correction(
        "experience",
        exp,
        {
            "action": "repoint_participant",
            "source_entity_id": src,
            "into": {"canonical_name": "Karen B"},
        },
    )["id"]
    res = resolve_correction(pid, "apply")
    assert res["dispatched_tool"] == "split_entity"
    assert (
        _scalar(
            "select count(*) from brain.mentions where entity_id=%s::uuid and experience_id=%s::uuid",
            [src, exp],
        )
        == 0
    )


def test_resolve_correction_already_resolved_raises():
    ent = _seed_entity()
    pid = propose_correction(
        "entity", ent, {"action": "rename", "new_canonical_name": "X"}
    )["id"]
    resolve_correction(pid, "reject")
    with pytest.raises(ValueError, match="already"):
        resolve_correction(pid, "apply")


def test_resolve_correction_dispatch_failure_rolls_back_to_pending():
    # target an entity that does not exist: rename dispatch raises, and the claim
    # stamp must roll back so the proposal returns to the queue.
    missing = _new_id()
    pid = propose_correction(
        "entity", missing, {"action": "rename", "new_canonical_name": "X"}
    )["id"]
    with pytest.raises(ValueError, match="not found"):
        resolve_correction(pid, "apply")
    assert (
        _scalar(
            "select status from brain.proposed_corrections where id=%s::uuid", [pid]
        )
        == "pending"
    )


# --- resolve_merge_candidate (web action path, #137) --------------------------


def test_resolve_merge_candidate_confirm_merges_into_chosen_winner():
    winner = _mentioned(_seed_entity(canonical_name="Keep Me"))
    loser = _mentioned(_seed_entity(canonical_name="Fold Me"))
    mc = _seed_merge_candidate(winner, loser)
    before = pending_reviews()["merge_candidates"]

    res = resolve_merge_candidate(mc, "confirm", winner_id=winner)

    assert res["decision"] == "confirm"
    assert res["winner_id"] == winner
    # The loser now points at the winner; the candidate is no longer pending.
    assert (
        _scalar(
            "select merged_into::text from brain.entities where id=%s::uuid", [loser]
        )
        == winner
    )
    assert (
        _scalar("select status from brain.merge_candidates where id=%s::uuid", [mc])
        == "merged"
    )
    assert mc not in {
        r["id"] for r in review_queue("merge_candidates")["merge_candidates"]
    }
    assert pending_reviews()["merge_candidates"] == before - 1


def test_resolve_merge_candidate_reject_keeps_entities_separate():
    a = _mentioned(_seed_entity(canonical_name="Stay A"))
    b = _mentioned(_seed_entity(canonical_name="Stay B"))
    mc = _seed_merge_candidate(a, b)
    before = pending_reviews()["merge_candidates"]

    res = resolve_merge_candidate(mc, "reject")

    assert res["decision"] == "reject"
    # Neither entity was merged; the candidate is stamped kept_separate.
    assert (
        _scalar("select merged_into from brain.entities where id=%s::uuid", [a]) is None
    )
    assert (
        _scalar("select merged_into from brain.entities where id=%s::uuid", [b]) is None
    )
    assert (
        _scalar("select status from brain.merge_candidates where id=%s::uuid", [mc])
        == "kept_separate"
    )
    assert pending_reviews()["merge_candidates"] == before - 1


def test_resolve_merge_candidate_confirm_winner_must_be_in_pair():
    a = _seed_entity()
    b = _seed_entity()
    outsider = _seed_entity()
    mc = _seed_merge_candidate(a, b)
    with pytest.raises(ValueError, match="winner_id"):
        resolve_merge_candidate(mc, "confirm", winner_id=outsider)


def test_resolve_merge_candidate_already_resolved_raises():
    a = _seed_entity()
    b = _seed_entity()
    mc = _seed_merge_candidate(a, b)
    resolve_merge_candidate(mc, "reject")
    with pytest.raises(ValueError, match="already"):
        resolve_merge_candidate(mc, "confirm", winner_id=a)


# --- attach_entity_names (web display enrichment, #137) -----------------------


def test_attach_entity_names_enriches_merge_candidates():
    a = _mentioned(_seed_entity(kind="org", canonical_name="Acme"))
    b = _mentioned(_seed_entity(kind="org", canonical_name="Acme Inc"))
    _seed_merge_candidate(a, b)
    rows = review_queue("merge_candidates")["merge_candidates"]
    enriched = attach_entity_names(rows, "merge_candidates")
    seeded = next(
        r
        for r in enriched
        if {r["entity_a_name"], r["entity_b_name"]} == {"Acme", "Acme Inc"}
    )
    assert seeded["entity_a_kind"] == "org"
    assert seeded["entity_b_kind"] == "org"


def test_attach_entity_names_enriches_subject_for_contradictions():
    ent = _seed_entity(canonical_name="Subject X")
    newer = _seed_claim(ent)
    older = _seed_claim(ent, superseded_by=newer)
    rows = review_queue("contradictions")["contradictions"]
    enriched = attach_entity_names(rows, "contradictions")
    seeded = next(r for r in enriched if r["claim_id"] == older)
    assert seeded["subject_name"] == "Subject X"


def test_attach_entity_names_tolerates_missing_entity():
    # A row whose entity was since hard-deleted falls back to None, never KeyError.
    rows = [{"claim_id": _new_id(), "subject_id": _new_id(), "predicate": "x"}]
    enriched = attach_entity_names(rows, "low_confidence_claims")
    assert enriched[0]["subject_name"] is None


# --- merge-candidate evidence + counts (#155) ---------------------------------


def test_attach_entity_names_attaches_mention_counts():
    # Blast-radius signal: each side carries a distinct-experience mention count.
    heavy = _seed_entity(canonical_name="heavy")
    light = _seed_entity(canonical_name="light")
    for _ in range(3):
        _seed_mention(_seed_experience(), heavy, "heavy")
    _seed_mention(_seed_experience(), light, "light")
    _seed_merge_candidate(heavy, light)

    rows = review_queue("merge_candidates")["merge_candidates"]
    enriched = attach_entity_names(rows, "merge_candidates")
    row = next(r for r in enriched if {r["entity_a"], r["entity_b"]} == {heavy, light})
    by_entity = {
        row["entity_a"]: row["entity_a_count"],
        row["entity_b"]: row["entity_b_count"],
    }
    assert by_entity == {heavy: 3, light: 1}


def test_attach_entity_names_count_follows_merged_into():
    # A candidate entity already merged elsewhere reports the live winner's count.
    winner = _seed_entity(canonical_name="winner")
    loser = _seed_entity(canonical_name="loser")
    # loser points at winner; both their mentions resolve onto winner.
    with connection.cursor() as cur:
        cur.execute(
            "update brain.entities set merged_into = %s::uuid where id = %s::uuid",
            [winner, loser],
        )
    _seed_mention(_seed_experience(), winner, "winner")
    _seed_mention(_seed_experience(), loser, "loser")

    other = _seed_entity(canonical_name="other")
    rows = [{"id": _new_id(), "entity_a": loser, "entity_b": other}]
    enriched = attach_entity_names(rows, "merge_candidates")
    by_entity = {
        enriched[0]["entity_a"]: enriched[0]["entity_a_count"],
        enriched[0]["entity_b"]: enriched[0]["entity_b_count"],
    }
    # loser dereferences to winner: 2 experiences (winner's + loser's) under it.
    assert by_entity[loser] == 2
    assert by_entity[other] == 0


def test_merge_candidate_evidence_respects_viewer_scope():
    ent = _seed_entity(canonical_name="scoped")
    other = _seed_entity(canonical_name="other")
    mine = _seed_experience(content="mine", owner="itest", visibility="private")
    shared = _seed_experience(content="shared", owner="someone", visibility="shared")
    hidden = _seed_experience(content="hidden", owner="someone", visibility="private")
    for exp in (mine, shared, hidden):
        _seed_mention(exp, ent, "scoped")
    cand = _seed_merge_candidate(ent, other)

    evidence = merge_candidate_evidence("itest", cand)
    side = next(s for s in (evidence["a"], evidence["b"]) if s["id"] == ent)
    seen = {e["experience_id"] for e in side["experiences"]}
    assert seen == {mine, shared}
    assert hidden not in seen


def test_merge_candidate_evidence_caps_two_per_side():
    ent = _seed_entity(canonical_name="busy")
    other = _seed_entity(canonical_name="quiet")
    for _ in range(3):
        _seed_mention(_seed_experience(), ent, "busy")
    cand = _seed_merge_candidate(ent, other)

    evidence = merge_candidate_evidence("itest", cand)
    side = next(s for s in (evidence["a"], evidence["b"]) if s["id"] == ent)
    assert len(side["experiences"]) == 2
    assert side["name"] == "busy"


def test_merge_candidate_evidence_missing_candidate_returns_none():
    assert merge_candidate_evidence("itest", _new_id()) is None


# --- split_candidates god-node detection (#15) --------------------------------


def _merge_into(loser_id, winner_id):
    with connection.cursor() as cur:
        cur.execute(
            "update brain.entities set merged_into = %s::uuid where id = %s::uuid",
            [winner_id, loser_id],
        )


def _split_candidate_ids(kind="split_candidates"):
    return {r["entity_id"] for r in review_queue(kind)["split_candidates"]}


def _split_candidate(entity_id):
    for r in review_queue("split_candidates")["split_candidates"]:
        if r["entity_id"] == entity_id:
            return r
    return None


def test_review_queue_flags_crowded_entity_not_sparse():
    # One entity wired to many claims; several wired to few. The crowded one is a
    # split candidate; the sparse ones stay below the degree floor.
    crowded = _seed_entity(kind="concept", canonical_name="crowded hub")
    for _ in range(reviews.GOD_NODE_MIN_DEGREE + 3):
        _seed_claim(crowded)  # null-object claim: counts only the subject endpoint
    sparse = [_seed_entity(kind="concept") for _ in range(3)]
    for s in sparse:
        _seed_claim(s)

    flagged = _split_candidate_ids()
    assert crowded in flagged
    assert flagged.isdisjoint(sparse)
    row = _split_candidate(crowded)
    assert row["degree"] == reviews.GOD_NODE_MIN_DEGREE + 3
    assert row["kind"] == "concept"
    assert row["canonical_name"] == "crowded hub"


def test_review_queue_split_candidate_follows_merged_into():
    # A soft-merge survivor accumulates its loser's degree; neither half alone
    # clears the floor, so only the followed merged_into edge surfaces it.
    survivor = _seed_entity(kind="concept", canonical_name="survivor")
    loser = _seed_entity(kind="concept", canonical_name="loser")
    half = reviews.GOD_NODE_MIN_DEGREE - 2
    for _ in range(half):
        _seed_claim(survivor)
    for _ in range(half):
        _seed_claim(loser)
    _merge_into(loser, survivor)

    flagged = _split_candidate_ids()
    assert survivor in flagged
    assert loser not in flagged  # the loser resolves to the survivor
    assert _split_candidate(survivor)["degree"] == 2 * half


def test_review_queue_split_candidate_no_double_count_self_edge():
    # A claim whose subject and object resolve to the same survivor counts once,
    # not twice, even across a merged_into edge.
    survivor = _seed_entity(kind="concept", canonical_name="self hub")
    loser = _seed_entity(kind="concept", canonical_name="self hub loser")
    _merge_into(loser, survivor)
    # subject=survivor, object=loser -> both coalesce to survivor: 1, not 2.
    for _ in range(reviews.GOD_NODE_MIN_DEGREE):
        _seed_claim(survivor, object_entity_id=loser)

    assert _split_candidate(survivor)["degree"] == reviews.GOD_NODE_MIN_DEGREE


def test_review_queue_split_candidate_follows_object_leg_merged_into():
    # The loser appears ONLY as claim objects (distinct subjects), so its degree
    # reaches the survivor solely through the object endpoint's merged_into
    # coalesce. Neither the survivor's own subject-leg claims nor the loser's
    # object-leg claims clear the floor alone, so only the followed object edge
    # surfaces the survivor. Discriminates the object-leg coalesce the same way
    # follows_merged_into discriminates the subject leg.
    survivor = _seed_entity(kind="concept", canonical_name="object-leg survivor")
    loser = _seed_entity(kind="concept", canonical_name="object-leg loser")
    half = reviews.GOD_NODE_MIN_DEGREE - 2
    for _ in range(half):
        _seed_claim(survivor)  # survivor's own subject-leg claims
    for _ in range(half):
        # fresh distinct subject each time; loser only ever the object endpoint
        _seed_claim(_seed_entity(kind="concept"), object_entity_id=loser)
    _merge_into(loser, survivor)

    flagged = _split_candidate_ids()
    assert survivor in flagged
    assert loser not in flagged  # the loser resolves to the survivor
    assert _split_candidate(survivor)["degree"] == 2 * half


def test_review_queue_split_candidate_excludes_retracted():
    ent = _seed_entity(kind="concept", canonical_name="mixed polarity hub")
    keep = reviews.GOD_NODE_MIN_DEGREE + 1
    for _ in range(keep):
        _seed_claim(ent)
    for _ in range(4):
        _seed_claim(ent, polarity="retracted")

    row = _split_candidate(ent)
    assert row is not None
    assert row["degree"] == keep  # retracted claims never count toward degree


def test_review_queue_excludes_mechanical_hub(monkeypatch):
    # A high-degree entity named as a mechanical hub (the tuning point) is not a
    # junk drawer to split, so it is suppressed while a genuine hub still surfaces.
    hub = _seed_entity(kind="person", canonical_name="Owner Self")
    genuine = _seed_entity(kind="concept", canonical_name="genuine hub")
    for _ in range(reviews.GOD_NODE_MIN_DEGREE + 3):
        _seed_claim(hub)
        _seed_claim(genuine)
    monkeypatch.setattr(reviews, "GOD_NODE_EXCLUDED_NAMES", frozenset({"owner self"}))

    flagged = _split_candidate_ids()
    assert hub not in flagged
    assert genuine in flagged


def test_review_queue_split_candidates_is_read_only():
    # The god-node pass computes at read time and writes nothing.
    crowded = _seed_entity(kind="concept", canonical_name="readonly hub")
    for _ in range(reviews.GOD_NODE_MIN_DEGREE + 2):
        _seed_claim(crowded)

    tables = (
        "brain.entities",
        "brain.claims",
        "brain.correction_events",
        "brain.merge_candidates",
        "brain.disambiguations",
        "brain.proposed_corrections",
    )
    before = {t: _scalar(f"select count(*) from {t}", []) for t in tables}
    review_queue("split_candidates")
    review_queue("all")
    after = {t: _scalar(f"select count(*) from {t}", []) for t in tables}
    assert before == after


def test_review_queue_scoped_split_candidates_skips_other_surfaces():
    crowded = _seed_entity(kind="concept", canonical_name="scoped hub")
    for _ in range(reviews.GOD_NODE_MIN_DEGREE + 1):
        _seed_claim(crowded)
    q = review_queue("split_candidates")
    assert crowded in {r["entity_id"] for r in q["split_candidates"]}
    assert q["merge_candidates"] == []
    assert q["low_confidence_claims"] == []
    assert q["contradictions"] == []


def test_review_queue_all_includes_split_candidates_lane():
    q = review_queue("all")
    assert "split_candidates" in q
    assert isinstance(q["split_candidates"], list)


# --- request / resolve_disambiguation -----------------------------------------


def test_request_disambiguation_requires_two_options():
    with pytest.raises(ValueError, match="at least 2"):
        request_disambiguation("Q?", [{"label": "only"}])


def test_resolve_disambiguation_by_index_marks_resolved():
    d = request_disambiguation(
        "Which?", [{"label": "A", "value": 1}, {"label": "B", "value": 2}]
    )
    res = resolve_disambiguation(d["token"], 1)
    assert res["resolved_choice"] == {"label": "B", "value": 2}
    assert (
        _scalar(
            "select status from brain.disambiguations where token=%s::uuid",
            [d["token"]],
        )
        == "resolved"
    )


def test_resolve_disambiguation_already_resolved_raises():
    d = request_disambiguation("Which?", [{"label": "A"}, {"label": "B"}])
    resolve_disambiguation(d["token"], "A")
    with pytest.raises(ValueError, match="already"):
        resolve_disambiguation(d["token"], "B")


# --- S1 (#143): experience corrections apply; refusals are typed --------------


def _proposal_status(pid):
    return _scalar(
        "select status from brain.proposed_corrections where id=%s::uuid", [pid]
    )


def _deleted(eid):
    return _scalar(
        "select deleted_at is not null from brain.experiences where id=%s::uuid",
        [eid],
    )


@pytest.mark.parametrize(
    "change",
    [
        {"action": "delete", "note": "duplicate of a later note"},
        {"action": "retract", "fix": "the right fact lives elsewhere"},
    ],
)
def test_resolve_correction_experience_delete_or_retract_soft_deletes(change):
    owner = f"itest-owner-{_new_id()[:8]}"
    exp = _seed_experience(owner=owner)
    ent = _seed_entity()
    sole = _seed_claim(ent)
    _seed_claim_source(sole, exp)
    pid = propose_correction("experience", exp, change, reason="wrong note")["id"]

    res = resolve_correction(pid, "apply", viewer=owner, created_by="ui-session:42")

    assert res["dispatched_tool"] == "soft_delete_experience"
    assert res["result"]["retracted_claim_ids"] == [sole]
    assert _deleted(exp) is True
    assert _proposal_status(pid) == "applied"
    assert (
        _scalar("select polarity::text from brain.claims where id=%s::uuid", [sole])
        == "retracted"
    )
    with connection.cursor() as cur:
        cur.execute(
            "select target_kind::text, created_by, reason from brain.correction_events "
            "where target_id = %s::uuid",
            [exp],
        )
        events = cur.fetchall()
    assert len(events) == 1
    assert events[0][0] == "experience"
    assert events[0][1] == "ui-session:42"
    assert events[0][2] == "wrong note"


def test_resolve_correction_experience_delete_not_owner_refuses_and_stays_pending():
    from openbrain.brain.exceptions import ReviewActionRefused

    exp = _seed_experience(owner="itest-someone-else", visibility="shared")
    pid = propose_correction("experience", exp, {"action": "delete"})["id"]

    with pytest.raises(ReviewActionRefused):
        resolve_correction(pid, "apply", viewer="itest-not-the-owner")

    assert _proposal_status(pid) == "pending"
    assert _deleted(exp) is False


def test_resolve_correction_experience_delete_missing_refuses():
    from openbrain.brain.exceptions import ReviewActionRefused

    pid = propose_correction("experience", _new_id(), {"action": "delete"})["id"]
    with pytest.raises(ReviewActionRefused):
        resolve_correction(pid, "apply", viewer="itest-owner")
    assert _proposal_status(pid) == "pending"


def test_resolve_correction_unknown_action_refuses_and_stays_pending():
    from openbrain.brain.exceptions import ReviewActionRefused

    ent = _seed_entity()
    pid = propose_correction("entity", ent, {"action": "frobnicate"})["id"]
    with pytest.raises(ReviewActionRefused, match="unknown action"):
        resolve_correction(pid, "apply")
    assert _proposal_status(pid) == "pending"


def test_resolve_correction_already_resolved_is_not_a_refusal():
    from openbrain.brain.exceptions import ReviewActionRefused

    ent = _seed_entity()
    pid = propose_correction(
        "entity", ent, {"action": "rename", "new_canonical_name": "X"}
    )["id"]
    resolve_correction(pid, "reject")
    with pytest.raises(ValueError, match="already") as info:
        resolve_correction(pid, "apply")
    assert not isinstance(info.value, ReviewActionRefused)


def test_resolve_merge_candidate_kind_mismatch_refuses_and_stays_pending():
    from openbrain.brain.exceptions import ReviewActionRefused

    a = _seed_entity(kind="person")
    b = _seed_entity(kind="org")
    mc = _seed_merge_candidate(a, b)
    with pytest.raises(ReviewActionRefused, match="kind mismatch"):
        resolve_merge_candidate(mc, "confirm", winner_id=a)
    assert (
        _scalar("select status from brain.merge_candidates where id=%s::uuid", [mc])
        == "pending"
    )


def test_resolve_merge_candidate_bad_winner_refuses():
    from openbrain.brain.exceptions import ReviewActionRefused

    a = _seed_entity()
    b = _seed_entity()
    mc = _seed_merge_candidate(a, b)
    with pytest.raises(ReviewActionRefused, match="winner_id"):
        resolve_merge_candidate(mc, "confirm", winner_id=_seed_entity())


# --- merge candidates whose side was merged elsewhere (#167) -------------------


def _fold(loser, winner):
    """Merge loser into winner outside the candidate, as an earlier dedup run did."""
    with connection.cursor() as cur:
        cur.execute(
            "update brain.entities set merged_into = %s::uuid where id = %s::uuid",
            [winner, loser],
        )


def _merged_into(entity_id):
    return _scalar(
        "select merged_into::text from brain.entities where id=%s::uuid", [entity_id]
    )


def _candidate_status(mc):
    return _scalar("select status from brain.merge_candidates where id=%s::uuid", [mc])


def test_resolve_merge_candidate_follows_loser_side_merged_elsewhere():
    full = _mentioned(_seed_entity(canonical_name="Pat Full"))
    bare = _seed_entity(canonical_name="Pat")
    middle = _mentioned(_seed_entity(canonical_name="Pat Middle"))
    mc = _seed_merge_candidate(full, bare)
    _fold(bare, middle)

    res = resolve_merge_candidate(mc, "confirm", winner_id=full)

    assert _merged_into(middle) == full
    assert _merged_into(bare) == full
    assert _candidate_status(mc) == "merged"
    assert res["winner_id"] == full
    assert res["loser_id"] == middle


def test_resolve_merge_candidate_follows_winner_side_merged_elsewhere():
    full = _seed_entity(canonical_name="Sam Full")
    other = _mentioned(_seed_entity(canonical_name="Sam Other"))
    live_winner = _mentioned(_seed_entity(canonical_name="Sam Live"))
    mc = _seed_merge_candidate(full, other)
    _fold(full, live_winner)

    res = resolve_merge_candidate(mc, "confirm", winner_id=full)

    assert _merged_into(other) == live_winner
    assert _candidate_status(mc) == "merged"
    assert res["winner_id"] == live_winner


def test_resolve_merge_candidate_accepts_live_id_as_winner():
    full = _mentioned(_seed_entity(canonical_name="Lee Full"))
    bare = _seed_entity(canonical_name="Lee")
    live = _mentioned(_seed_entity(canonical_name="Lee Live"))
    mc = _seed_merge_candidate(full, bare)
    _fold(bare, live)

    resolve_merge_candidate(mc, "confirm", winner_id=live)

    assert _merged_into(full) == live
    assert _candidate_status(mc) == "merged"


def test_resolve_merge_candidate_live_kind_mismatch_leaves_everything_pending():
    from openbrain.brain.exceptions import ReviewActionRefused

    person = _mentioned(_seed_entity(kind="person", canonical_name="Kai"))
    bare = _seed_entity(kind="person", canonical_name="K")
    org = _mentioned(_seed_entity(kind="org", canonical_name="Kai Org"))
    mc = _seed_merge_candidate(person, bare)
    _fold(bare, org)

    with pytest.raises(ReviewActionRefused, match="kind mismatch"):
        resolve_merge_candidate(mc, "confirm", winner_id=person)

    assert _candidate_status(mc) == "pending"
    assert _merged_into(person) is None
    assert _merged_into(org) is None


def test_attach_entity_names_names_a_merged_side_by_its_live_entity():
    full = _mentioned(_seed_entity(canonical_name="Robin Full"))
    bare = _seed_entity(kind="person", canonical_name="Robin")
    live = _mentioned(_seed_entity(kind="person", canonical_name="Robin Live"))
    mc = _seed_merge_candidate(full, bare)
    _fold(bare, live)

    rows = attach_entity_names(
        [
            r
            for r in review_queue("merge_candidates")["merge_candidates"]
            if r["id"] == mc
        ],
        "merge_candidates",
    )

    assert {rows[0]["entity_a_name"], rows[0]["entity_b_name"]} == {
        "Robin Full",
        "Robin Live",
    }


def test_resolve_disambiguation_unmatched_choice_refuses_and_stays_pending():
    from openbrain.brain.exceptions import ReviewActionRefused

    d = request_disambiguation("Which?", [{"label": "A"}, {"label": "B"}])
    with pytest.raises(ReviewActionRefused, match="did not match"):
        resolve_disambiguation(d["token"], "C")
    assert (
        _scalar(
            "select status from brain.disambiguations where token=%s::uuid",
            [d["token"]],
        )
        == "pending"
    )


# --- structured refusals and already-done repairs (#143 review fixes) ---------


def test_unknown_action_refusal_carries_a_code_and_the_action():
    from openbrain.brain.exceptions import ReviewActionRefused

    pid = propose_correction("entity", _seed_entity(), {"action": "frobnicate"})["id"]
    with pytest.raises(ReviewActionRefused) as info:
        resolve_correction(pid, "apply")
    assert info.value.code == "unknown_action"
    assert info.value.fields == {"action": "frobnicate"}


def test_merge_refusal_on_a_side_merged_mid_review_carries_the_entity_merged_code(
    monkeypatch,
):
    # A side merged elsewhere before the card was read is followed (#167); one
    # merged between that read and the merge still refuses with entity_merged.
    from openbrain.brain.exceptions import ReviewActionRefused
    from openbrain.brain.services import entities

    a, b, elsewhere = _seed_entity(), _seed_entity(), _seed_entity()
    mc = _seed_merge_candidate(a, b)
    real_merge = entities.merge_entities_on_cursor

    def merged_mid_review(cursor, loser_id, winner_id, **kwargs):
        cursor.execute(
            "update brain.entities set merged_into = %s::uuid where id = %s::uuid",
            [elsewhere, loser_id],
        )
        return real_merge(cursor, loser_id, winner_id, **kwargs)

    monkeypatch.setattr(entities, "merge_entities_on_cursor", merged_mid_review)
    with pytest.raises(ReviewActionRefused) as info:
        resolve_merge_candidate(mc, "confirm", winner_id=b)
    assert info.value.code == "entity_merged"
    assert _candidate_status(mc) == "pending"


def test_note_not_found_refusal_carries_a_code():
    from openbrain.brain.exceptions import ReviewActionRefused

    pid = propose_correction("experience", _new_id(), {"action": "delete"})["id"]
    with pytest.raises(ReviewActionRefused) as info:
        resolve_correction(pid, "apply", viewer="itest-owner")
    assert info.value.code == "note_not_found"


def test_apply_retract_on_a_claim_retracted_since_counts_as_applied():
    from openbrain.brain.services.entities import retract_claim

    claim = _seed_claim(_seed_entity())
    pid = propose_correction("claim", claim, {"action": "retract"})["id"]
    retract_claim(claim, "retracted elsewhere first")

    res = resolve_correction(pid, "apply")

    assert res["status"] == "applied"
    assert res["result"]["already_done"] is True
    assert _proposal_status(pid) == "applied"
    assert (
        _scalar(
            "select count(*) from brain.correction_events where target_id=%s::uuid",
            [claim],
        )
        == 1
    )


def test_apply_repoint_with_nothing_left_to_move_is_refused_without_a_husk():
    from openbrain.brain.services.entities import split_entity

    src = _seed_entity(kind="person", canonical_name="Karen already")
    exp = _seed_experience()
    _seed_mention(exp, src, "Karen already")
    pid = propose_correction(
        "experience",
        exp,
        {
            "action": "repoint_participant",
            "source_entity_id": src,
            "into": {"canonical_name": "Karen already B"},
        },
    )["id"]
    split_entity(src, [exp], {"canonical_name": "Karen already C"})

    from openbrain.brain.exceptions import ReviewActionRefused

    with pytest.raises(ReviewActionRefused) as info:
        resolve_correction(pid, "apply")

    assert info.value.code == "nothing_to_move"
    assert _proposal_status(pid) == "pending"
    assert (
        _scalar(
            "select count(*) from brain.entities where canonical_name = %s",
            ["Karen already B"],
        )
        == 0
    )


def test_apply_repoint_whose_source_never_matched_is_refused_not_applied():
    from openbrain.brain.exceptions import ReviewActionRefused

    exp = _seed_experience()
    pid = propose_correction(
        "experience",
        exp,
        {
            "action": "repoint_participant",
            "source_entity_id": _new_id(),
            "into": {"canonical_name": "Never matched B"},
        },
    )["id"]

    with pytest.raises(ReviewActionRefused) as info:
        resolve_correction(pid, "apply")

    assert info.value.code == "nothing_to_move"
    assert _proposal_status(pid) == "pending"
    assert (
        _scalar(
            "select count(*) from brain.entities where canonical_name = %s",
            ["Never matched B"],
        )
        == 0
    )


def test_merge_page_shows_stakes_from_the_loader_without_a_second_query(
    client, monkeypatch
):
    from django.contrib.auth import get_user_model

    user = get_user_model().objects.create_superuser(email="op-stakes@example.com")
    client.force_login(user)
    a = _mentioned(_seed_entity(), 2)
    b = _mentioned(_seed_entity())
    mc = _seed_merge_candidate(a, b)

    def boom(ids):
        raise AssertionError("stakes were computed a second time")

    monkeypatch.setattr(reviews, "_merge_stakes", boom)
    resp = client.get("/review?surface=merge_candidates")

    assert resp.status_code == 200
    assert f"review-item-{mc}" in resp.content.decode()


def test_contradictions_skip_a_claim_the_validity_pass_ended():
    from openbrain.brain.services.claim_validity import reconcile_claim_validity
    from openbrain.brain.tests.integration import _validity_seed as seed

    badge_before = pending_reviews()["contradictions"]
    shape = seed.woundy()
    with connection.cursor() as cur:
        reconcile_claim_validity(cur)
    assert seed.validity(shape["works"])[2] == shape["ender"]

    q = review_queue("contradictions")

    assert shape["works"] not in {r["claim_id"] for r in q["contradictions"]}
    assert pending_reviews()["contradictions"] == badge_before
