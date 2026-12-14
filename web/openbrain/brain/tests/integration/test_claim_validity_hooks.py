# ABOUTME: Integration tests for the claim-validity hooks (#173): each service that changes the
# ABOUTME: pass's inputs re-runs it in its own transaction, so ended works_at claims stay correct.
import pytest
from django.db import connection
from django.test import override_settings

from openbrain.brain.consolidation import handle_notification
from openbrain.brain.nlp.surfaces import Verdict
from openbrain.brain.services.claim_validity import reconcile_claim_validity
from openbrain.brain.services.deletes import retract_experiences, soft_delete_experience
from openbrain.brain.services.edits import edit_experience, update_experience
from openbrain.brain.services.entities import (
    confirm_claim,
    merge_entities,
    retract_claim,
    split_claims,
    split_entity,
    unmerge_entity,
)
from openbrain.brain.services.forget import forget_entities
from openbrain.brain.services.reprocess import extraction_record, reprocess_experience
from openbrain.brain.services.reviews import resolve_merge_candidate
from openbrain.brain.tests.integration import _validity_seed as seed

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("brain_write_txn")]

OWNER = "itest"
V3 = "anthropic/claude-haiku-4.5-consolidation-v3"
_VEC_FAR = [0.04 if i % 2 == 0 else -0.04 for i in range(1536)]


def _embed_far(text):
    return _VEC_FAR


def _reconcile():
    with connection.cursor() as cur:
        reconcile_claim_validity(cur)


def _ended_by(claim_id):
    return seed.validity(claim_id)[2]


def _until(claim_id):
    return seed.validity(claim_id)[0]


def _ended_woundy():
    shape = seed.woundy()
    _reconcile()
    assert _ended_by(shape["works"]) == shape["ender"]
    return shape


def _named(entity_id):
    with connection.cursor() as cur:
        cur.execute(
            "select canonical_name from brain.entities where id = %s::uuid", [entity_id]
        )
        return cur.fetchone()[0]


def _keep_all(name, kind):
    return Verdict(action="keep", surface=name, reason="itest")


def test_consolidation_ends_the_older_claim_with_no_owner_call():
    p, o = seed.entity("person"), seed.entity("org")
    works = seed.claim(p, o, seed.note(occurred_at=seed.A_AT))
    b = seed.note("P has departed O.", occurred_at=seed.B_AT)
    with connection.cursor() as cur:
        cur.execute(
            "update brain.experiences set consolidation_status = 'in_progress' "
            "where id = %s::uuid",
            [b],
        )
        cur.execute(
            "insert into brain.mentions (experience_id, entity_id, surface_form, field) "
            "values (%s::uuid, %s::uuid, %s, 'people'), (%s::uuid, %s::uuid, %s, 'topics')",
            [b, p, _named(p), b, o, _named(o)],
        )
    extracted = {
        "claims": [
            {
                "subject": _named(p),
                "subject_kind": "person",
                "predicate": "used_to_work_at",
                "predicate_detail": None,
                "object": _named(o),
                "object_kind": "org",
                "support_kind": "verbatim",
                "confidence": 0.95,
            }
        ]
    }

    outcome = handle_notification(b, extract=lambda **_: extracted)

    assert outcome["status"] == "complete"
    assert _until(works) == seed.B_AT
    assert _ended_by(works) is not None


def test_retract_claim_on_the_ender_reopens():
    shape = _ended_woundy()

    retract_claim(shape["ender"], "itest: ender was wrong")

    assert _ended_by(shape["works"]) is None
    assert _until(shape["works"]) is None
    reasons = [r for r, _ in seed.pass_events(shape["works"])]
    assert reasons.count("reopened: no later ender") == 1


def test_confirm_claim_on_a_low_confidence_ender_ends():
    shape = seed.woundy(ender_confidence=0.5)
    _reconcile()
    assert _ended_by(shape["works"]) is None

    confirm_claim(shape["ender"], "itest: vouched", created_by="itest")

    assert _ended_by(shape["works"]) == shape["ender"]


def _split_orgs():
    p, o, o2 = seed.entity("person"), seed.entity("org"), seed.entity("org")
    works = seed.claim(p, o, seed.note(occurred_at=seed.A_AT))
    ender = seed.claim(
        p,
        o2,
        seed.note(occurred_at=seed.B_AT),
        predicate="used_to_work_at",
        confidence=0.95,
    )
    _reconcile()
    assert _ended_by(works) is None
    return {"p": p, "o": o, "o2": o2, "works": works, "ender": ender}


def test_merge_entities_ends():
    s = _split_orgs()

    merge_entities(s["o2"], s["o"])

    assert _ended_by(s["works"]) == s["ender"]


def test_unmerge_entity_reopens():
    s = _split_orgs()
    with connection.cursor() as cur:
        cur.execute(
            "update brain.entities set merged_into = %s::uuid where id = %s::uuid",
            [s["o"], s["o2"]],
        )
    _reconcile()
    assert _ended_by(s["works"]) == s["ender"]

    unmerge_entity(s["o2"])

    assert _ended_by(s["works"]) is None


def test_resolve_merge_candidate_merge_ends():
    s = _split_orgs()
    lo, hi = sorted([s["o"], s["o2"]])
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.merge_candidates (entity_a, entity_b, similarity, status) "
            "values (%s::uuid, %s::uuid, 0.8, 'pending') returning id::text",
            [lo, hi],
        )
        candidate = cur.fetchone()[0]

    resolve_merge_candidate(candidate, "confirm", winner_id=s["o"])

    assert _ended_by(s["works"]) == s["ender"]


def test_split_claims_moving_the_ender_off_the_subject_reopens():
    shape = _ended_woundy()

    split_claims(shape["p"], shape["b"], {"canonical_name": f"Zqsplit {seed.tag()}"})

    assert _ended_by(shape["works"]) is None


def test_split_entity_moving_the_ender_note_off_the_subject_reopens():
    shape = _ended_woundy()

    split_entity(shape["p"], [shape["b"]], {"canonical_name": f"Zqsplit {seed.tag()}"})

    assert _ended_by(shape["works"]) is None


def test_update_experience_backdating_the_ender_note_reopens():
    shape = _ended_woundy()

    update_experience(None, shape["b"], {"occurred_at": "2026-01-01T00:00:00+00:00"})

    assert _ended_by(shape["works"]) is None
    assert _until(shape["works"]) is None


def test_soft_delete_of_the_ender_note_reopens():
    shape = _ended_woundy()

    soft_delete_experience(OWNER, shape["b"])

    assert _ended_by(shape["works"]) is None


def test_retract_experiences_of_the_ender_note_reopens():
    shape = _ended_woundy()

    retract_experiences(OWNER, [shape["b"]])

    assert _ended_by(shape["works"]) is None


@override_settings(
    BRAIN_EMBED_FN="openbrain.brain.tests.integration.test_claim_validity_hooks._embed_far"
)
def test_superseding_edit_of_the_ender_note_reopens():
    shape = _ended_woundy()

    result = edit_experience(OWNER, shape["b"], content="a wholly unrelated idea")

    assert result["mode"] == "superseded"
    assert _ended_by(shape["works"]) is None


def _reprocess_b(shape, *, dry_run):
    with connection.cursor() as cur:
        cur.execute(
            "update brain.claim_sources set extracted_by = %s where claim_id = %s::uuid",
            [V3, shape["ender"]],
        )
        cur.execute(
            "select content from brain.experiences where id = %s::uuid", [shape["b"]]
        )
        content = cur.fetchone()[0]
    record = extraction_record(
        shape["b"],
        content,
        claims=[
            {
                "subject": _named(shape["p"]),
                "subject_kind": "person",
                "predicate": "likes",
                "predicate_detail": None,
                "object": "Zqtea",
                "object_kind": "concept",
                "support_kind": "verbatim",
                "confidence": 0.9,
            }
        ],
    )
    return reprocess_experience(
        shape["b"],
        record=record,
        review_surface=_keep_all,
        run_id="20261214T000000Z-c173",
        dry_run=dry_run,
    )


def test_reprocess_dropping_the_ender_reopens():
    shape = _ended_woundy()

    report = _reprocess_b(shape, dry_run=False)

    assert report["status"] == "applied"
    assert _ended_by(shape["works"]) is None


def test_reprocess_dry_run_leaves_the_claim_ended():
    shape = _ended_woundy()
    events_before = seed.pass_events(shape["works"])

    _reprocess_b(shape, dry_run=True)

    assert _ended_by(shape["works"]) == shape["ender"]
    assert seed.pass_events(shape["works"]) == events_before


def _edit_then_consolidate(note_id, extracted):
    result = edit_experience(OWNER, note_id, content="a wholly unrelated idea")
    assert result["mode"] == "superseded"
    new_id = result["new_id"]
    with connection.cursor() as cur:
        cur.execute(
            "update brain.experiences set consolidation_status = 'in_progress', "
            "embedding = %s::vector where id = %s::uuid",
            [seed.VEC, new_id],
        )
    outcome = handle_notification(new_id, extract=lambda **_: extracted)
    assert outcome["status"] == "complete"
    return new_id


def _extracted(p, o, predicate, confidence):
    return {
        "claims": [
            {
                "subject": _named(p),
                "subject_kind": "person",
                "predicate": predicate,
                "predicate_detail": None,
                "object": _named(o),
                "object_kind": "org",
                "support_kind": "verbatim",
                "confidence": confidence,
            }
        ]
    }


def _claim_from(note_id, predicate):
    with connection.cursor() as cur:
        cur.execute(
            "select c.id::text from brain.claims c join brain.claim_sources cs "
            "on cs.claim_id = c.id where cs.experience_id = %s::uuid "
            "and c.predicate = %s",
            [note_id, predicate],
        )
        return cur.fetchone()[0]


@override_settings(
    BRAIN_EMBED_FN="openbrain.brain.tests.integration.test_claim_validity_hooks._embed_far"
)
def test_editing_the_older_note_keeps_its_first_capture_clock():
    p, o = seed.entity("person"), seed.entity("org")
    a = seed.note("P works at O.", captured_at=seed.A_AT)
    seed.claim(p, o, a)
    b = seed.note("P has departed O.", occurred_at=seed.B_AT)
    ender = seed.claim(p, o, b, predicate="used_to_work_at", confidence=0.95)
    for entity_id, field in ((p, "people"), (o, "topics")):
        with connection.cursor() as cur:
            cur.execute(
                "insert into brain.mentions (experience_id, entity_id, surface_form, "
                "field) values (%s::uuid, %s::uuid, %s, %s)",
                [a, entity_id, _named(entity_id), field],
            )
    _reconcile()

    a2 = _edit_then_consolidate(a, _extracted(p, o, "works_at", 1.0))

    works2 = _claim_from(a2, "works_at")
    assert _ended_by(works2) == ender
    assert _until(works2) == seed.B_AT


@override_settings(
    BRAIN_EMBED_FN="openbrain.brain.tests.integration.test_claim_validity_hooks._embed_far"
)
def test_editing_the_ender_note_keeps_its_first_capture_clock():
    p, o = seed.entity("person"), seed.entity("org")
    works = seed.claim(p, o, seed.note("P works at O.", occurred_at=seed.A_AT))
    b = seed.note("P has departed O.", captured_at=seed.B_AT)
    seed.claim(p, o, b, predicate="used_to_work_at", confidence=0.95)
    for entity_id, field in ((p, "people"), (o, "topics")):
        with connection.cursor() as cur:
            cur.execute(
                "insert into brain.mentions (experience_id, entity_id, surface_form, "
                "field) values (%s::uuid, %s::uuid, %s, %s)",
                [b, entity_id, _named(entity_id), field],
            )
    _reconcile()

    b2 = _edit_then_consolidate(b, _extracted(p, o, "used_to_work_at", 0.95))

    assert _ended_by(works) == _claim_from(b2, "used_to_work_at")
    assert _until(works) == seed.B_AT


def test_forgetting_the_ender_subject_clears_both_columns():
    p, o = seed.entity("person"), seed.entity("org")
    loser = seed.entity("person", merged_into=p)
    works = seed.claim(p, o, seed.note(occurred_at=seed.A_AT))
    seed.claim(
        loser,
        o,
        seed.note(occurred_at=seed.B_AT),
        predicate="used_to_work_at",
        confidence=0.95,
    )
    _reconcile()
    assert _ended_by(works) is not None

    forget_entities([loser], actor="itest")

    assert seed.validity(works) == (None, None, None)


def test_forgetting_the_first_ender_hands_the_end_to_the_next_ender():
    p, o = seed.entity("person"), seed.entity("org")
    loser = seed.entity("person", merged_into=p)
    works = seed.claim(p, o, seed.note(occurred_at=seed.A_AT))
    seed.claim(
        loser,
        o,
        seed.note(occurred_at=seed.B_AT),
        predicate="used_to_work_at",
        confidence=0.95,
    )
    later_at = seed.B_AT.replace(month=9)
    second = seed.claim(
        p,
        o,
        seed.note(occurred_at=later_at),
        predicate="used_to_work_at",
        confidence=0.95,
    )
    _reconcile()
    assert _until(works) == seed.B_AT

    forget_entities([loser], actor="itest")

    assert _ended_by(works) == second
    assert _until(works) == later_at
    assert len(seed.pass_events(works)) == 2
