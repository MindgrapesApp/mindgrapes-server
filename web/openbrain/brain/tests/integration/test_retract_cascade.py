# ABOUTME: Integration tests for the retract cascade (#147): the preview lists what a retract touches,
# ABOUTME: the apply retracts exactly that, and the review items tied to a retracted note close. Made-up names.
import json
import uuid

import pytest
from django.db import connection

from openbrain.brain.services.deletes import (
    retract_experiences,
    retract_preview,
    soft_delete_experience,
)
from openbrain.brain.services.mcp_reads import pending_reviews
from openbrain.brain.services.reviews import (
    open_provisional_binding_on_cursor,
    review_queue,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("brain_write_txn")]

VIEWER = "itest-cascade"
_VEC = "[" + ",".join(["0.03"] * 1536) + "]"


def _id():
    return str(uuid.uuid4())


def _tag():
    return uuid.uuid4().hex[:8]


def _note(content="a note"):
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


def _claim(subject, *notes, literal="a fact"):
    cid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.claims (id, subject_id, predicate, object_literal, "
            "confidence) values (%s::uuid, %s::uuid, 'discussed', %s, 0.9)",
            [cid, subject, literal],
        )
        for note in notes:
            cur.execute(
                "insert into brain.claim_sources (claim_id, experience_id, "
                "support_kind, source_confidence, extracted_by) values "
                "(%s::uuid, %s::uuid, 'verbatim', 0.9, 'itest')",
                [cid, note],
            )
    return cid


def _guess(note, entity, name):
    with connection.cursor() as cur:
        return open_provisional_binding_on_cursor(
            cur,
            experience_id=note,
            surface=name.lower(),
            field="topics",
            entity_kind="org",
            candidate_entity_id=entity,
            candidate_name=name,
            trgm_score=0.7,
            verification_score=0.7,
        )["token"]


def _merge_pair(a, b):
    lo, hi = sorted([a, b])
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.merge_candidates (entity_a, entity_b, similarity) "
            "values (%s::uuid, %s::uuid, 0.8) returning id::text",
            [lo, hi],
        )
        return cur.fetchone()[0]


def _status(token):
    with connection.cursor() as cur:
        cur.execute(
            "select status from brain.disambiguations where token = %s::uuid", [token]
        )
        return cur.fetchone()[0]


def _world():
    """One junk note and one keeper note sharing an entity and a claim."""
    tag = _tag()
    junk, keeper = _note("junk"), _note("keeper")
    lonely = _entity(f"Zqlonely {tag}")
    shared = _entity(f"Zqshared {tag}")
    twin = _entity(f"Zqlonely {tag} Inc")
    _mention(junk, lonely)
    _mention(junk, shared)
    _mention(keeper, shared)
    _mention(keeper, twin)
    only_junk = _claim(lonely, junk, literal=f"only junk {tag}")
    both = _claim(shared, junk, keeper, literal=f"both {tag}")
    guess = _guess(junk, twin, f"Zqlonely {tag} Inc")
    pair = _merge_pair(lonely, twin)
    return {
        "junk": junk,
        "keeper": keeper,
        "lonely": lonely,
        "shared": shared,
        "twin": twin,
        "only_junk": only_junk,
        "both": both,
        "guess": guess,
        "pair": pair,
    }


def test_preview_lists_the_real_cascade():
    w = _world()

    cascade = retract_preview(VIEWER, [w["junk"]])["cascade"]

    assert [c["claim_id"] for c in cascade["claims_retracted"]] == [w["only_junk"]]
    assert cascade["claims_retracted"][0]["object"].startswith("only junk")
    assert cascade["claims_kept"] == 1
    assert [e["entity_id"] for e in cascade["entities_orphaned"]] == [w["lonely"]]
    assert [e["entity_id"] for e in cascade["entities_kept"]] == [w["shared"]]
    assert [g["token"] for g in cascade["guesses"]] == [w["guess"]]
    assert [m["id"] for m in cascade["merges"]] == [w["pair"]]


def test_an_entity_only_a_claim_names_is_listed_as_orphaned():
    # A claim-pass guess binds a claim's subject and writes no mention.
    w = _world()
    claim_only = _entity(f"Zqclaimonly {_tag()}")
    _claim(claim_only, w["junk"], literal="claim-only fact")

    cascade = retract_preview(VIEWER, [w["junk"]])["cascade"]

    orphaned = [e["entity_id"] for e in cascade["entities_orphaned"]]
    assert claim_only in orphaned


def test_an_entity_kept_alive_by_a_surviving_claim_is_not_orphaned():
    # Mentioned only by the junk note, but another live note supports a claim on it.
    w = _world()
    held = _entity(f"Zqheld {_tag()}")
    _mention(w["junk"], held)
    _claim(held, w["keeper"], literal="held fact")

    cascade = retract_preview(VIEWER, [w["junk"]])["cascade"]

    assert held not in [e["entity_id"] for e in cascade["entities_orphaned"]]
    assert held in [e["entity_id"] for e in cascade["entities_kept"]]


def test_batch_preview_counts_claims_whose_live_sources_are_all_in_the_batch():
    w = _world()

    cascade = retract_preview(VIEWER, [w["junk"], w["keeper"]])["cascade"]

    assert {c["claim_id"] for c in cascade["claims_retracted"]} == {
        w["only_junk"],
        w["both"],
    }
    assert cascade["claims_kept"] == 0


def test_apply_retracts_what_the_preview_listed_and_cancels_the_guesses():
    w = _world()
    preview = retract_preview(VIEWER, [w["junk"]])["cascade"]

    result = retract_experiences(VIEWER, [w["junk"]])

    assert result["retracted_claim_ids"] == [
        c["claim_id"] for c in preview["claims_retracted"]
    ]
    assert result["cancelled_guesses"] == [w["guess"]]
    assert _status(w["guess"]) == "cancelled"
    with connection.cursor() as cur:
        cur.execute(
            "select after from brain.correction_events where target_kind = "
            "'experience' and target_id = %s::uuid",
            [w["junk"]],
        )
        after = cur.fetchone()[0]
    after = json.loads(after) if isinstance(after, str) else after
    assert after["cancelled_guesses"] == [w["guess"]]


def test_single_retract_cancels_the_guesses_too():
    w = _world()

    result = soft_delete_experience(VIEWER, w["junk"])

    assert result["cancelled_guesses"] == [w["guess"]]
    assert _status(w["guess"]) == "cancelled"


def test_retract_leaves_guesses_from_other_notes_pending():
    w = _world()
    other = _guess(w["keeper"], w["shared"], "Zqshared other")

    retract_experiences(VIEWER, [w["junk"]])

    assert _status(other) == "pending"


def test_queue_hides_a_guess_whose_note_was_retracted_before_this_rule():
    # Older rows: the note was retracted when retract still left guesses open.
    w = _world()
    with connection.cursor() as cur:
        cur.execute(
            "update brain.experiences set deleted_at = now() where id = %s::uuid",
            [w["junk"]],
        )
    before = pending_reviews()["disambiguations"]

    tokens = [d["token"] for d in review_queue("disambiguations")["disambiguations"]]

    assert w["guess"] not in tokens
    assert _status(w["guess"]) == "pending"
    with connection.cursor() as cur:
        cur.execute(
            "update brain.experiences set deleted_at = null where id = %s::uuid",
            [w["junk"]],
        )
    assert pending_reviews()["disambiguations"] == before + 1


def test_merge_pair_whose_side_lost_its_last_live_mention_leaves_the_queue():
    w = _world()
    # Retract the claim so only the mention keeps the lonely side alive.
    with connection.cursor() as cur:
        cur.execute(
            "update brain.claims set polarity = 'retracted' where id = %s::uuid",
            [w["only_junk"]],
        )
    visible = [m["id"] for m in review_queue("merge_candidates")["merge_candidates"]]
    assert w["pair"] in visible

    retract_experiences(VIEWER, [w["junk"]])

    visible = [m["id"] for m in review_queue("merge_candidates")["merge_candidates"]]
    assert w["pair"] not in visible


def _entity_claim(subject, obj, note):
    cid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.claims (id, subject_id, predicate, object_entity_id, "
            "confidence) values (%s::uuid, %s::uuid, 'works_at', %s::uuid, 0.9)",
            [cid, subject, obj],
        )
        cur.execute(
            "insert into brain.claim_sources (claim_id, experience_id, support_kind, "
            "source_confidence, extracted_by) values "
            "(%s::uuid, %s::uuid, 'verbatim', 0.9, 'itest')",
            [cid, note],
        )
    return cid


def test_a_claim_to_a_retired_entity_does_not_keep_a_counterparty_alive():
    # #128 S2: the only other link is a claim to a retired entity, which is hidden.
    w = _world()
    tag = _tag()
    counterparty = _entity(f"Zqcounter {tag}")
    retired = _entity(f"Zqretired {tag}")
    _mention(w["junk"], counterparty)
    _mention(w["junk"], retired)
    _entity_claim(counterparty, retired, w["keeper"])
    with connection.cursor() as cur:
        cur.execute(
            "update brain.entities set retired_at = now() where id = %s::uuid",
            [retired],
        )

    cascade = retract_preview(VIEWER, [w["junk"]])["cascade"]

    orphaned = [e["entity_id"] for e in cascade["entities_orphaned"]]
    kept = [e["entity_id"] for e in cascade["entities_kept"]]
    assert counterparty in orphaned
    assert retired not in orphaned + kept
