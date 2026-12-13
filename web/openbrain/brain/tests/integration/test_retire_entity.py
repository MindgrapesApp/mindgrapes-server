# ABOUTME: Integration tests for retire_entity / unretire_entity (#128 S2): the dry run, what retire
# ABOUTME: closes and audits, the refusals, and how merge, split and unmerge treat a retired entity.
import json
import uuid

import pytest
from django.db import connection

from openbrain.brain.exceptions import (
    EntityMerged,
    EntityRetired,
    ReviewActionRefused,
)
from openbrain.brain.services import entities
from openbrain.brain.services.entities import (
    merge_entities,
    retire_entity,
    split_claims,
    split_entity,
    split_mention,
    unmerge_entity,
    unretire_entity,
)
from openbrain.brain.services.reviews import (
    open_provisional_binding_on_cursor,
    resolve_disambiguation,
    resolve_merge_candidate,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("brain_write_txn")]

_VEC = "[" + ",".join(["0.03"] * 1536) + "]"


def _id():
    return str(uuid.uuid4())


def _tag():
    return uuid.uuid4().hex[:8]


def _one(sql, params=()):
    with connection.cursor() as cur:
        cur.execute(sql, params)
        row = cur.fetchone()
        return row[0] if row else None


def _entity(name=None, kind="person", merged_into=None):
    eid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.entities (id, kind, canonical_name, merged_into) "
            "values (%s::uuid, %s::brain.entity_kind, %s, %s::uuid)",
            [eid, kind, name or f"Zqret {_tag()}", merged_into],
        )
    return eid


def _note(content="a retire source note", *, deleted=False):
    eid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.experiences (id, content, embedding, owner, visibility, "
            "deleted_at) values (%s::uuid, %s, %s::vector, 'itest', 'private', "
            "case when %s then now() end)",
            [eid, content, _VEC, deleted],
        )
    return eid


def _mention(note, entity, surface="zq"):
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.mentions (experience_id, entity_id, surface_form, field) "
            "values (%s::uuid, %s::uuid, %s, 'people')",
            [note, entity, surface],
        )


def _claim(subject, obj=None, note=None, polarity="asserted"):
    cid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.claims (id, subject_id, predicate, object_entity_id, "
            "object_literal, confidence, polarity) values (%s::uuid, %s::uuid, "
            "'works_at', %s::uuid, %s, 0.9, %s::brain.polarity)",
            [cid, subject, obj, None if obj else "a fact", polarity],
        )
        if note:
            cur.execute(
                "insert into brain.claim_sources (claim_id, experience_id, support_kind) "
                "values (%s::uuid, %s::uuid, 'verbatim')",
                [cid, note],
            )
    return cid


def _candidate(a, b, status="pending"):
    lo, hi = sorted([a, b])
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.merge_candidates (entity_a, entity_b, similarity, status) "
            "values (%s::uuid, %s::uuid, 0.8, %s) returning id::text",
            [lo, hi, status],
        )
        return cur.fetchone()[0]


def _guess(entity, name="Zq Guess"):
    with connection.cursor() as cur:
        return open_provisional_binding_on_cursor(
            cur,
            experience_id=_note(),
            surface=name.lower(),
            field="people",
            entity_kind="person",
            candidate_entity_id=entity,
            candidate_name=name,
            trgm_score=0.7,
            verification_score=0.7,
        )["token"]


def _status(table, key, value):
    return _one(f"select status from brain.{table} where {key} = %s::uuid", [value])


def _corrections(entity):
    return _one(
        "select count(*) from brain.correction_events "
        "where target_kind = 'entity' and target_id = %s::uuid",
        [entity],
    )


def _retired_at(entity):
    return _one("select retired_at from brain.entities where id = %s::uuid", [entity])


def _world():
    """R with a merged member, notes, claims, a candidate and a guess on each."""
    r = _entity()
    member = _entity(merged_into=r)
    other, member_other = _entity(), _entity()
    _mention(_note(), r)
    _mention(_note(), member)
    _mention(_note(deleted=True), r)
    partner = _entity()
    _mention(_note(), partner)
    claim = _claim(r, partner, _note())
    _claim(r, partner, _note(), polarity="retracted")
    return {
        "r": r,
        "member": member,
        "partner": partner,
        "claim": claim,
        "on_r": _candidate(r, other),
        "on_member": _candidate(member, member_other),
        "control": _candidate(other, member_other),
        "guess_r": _guess(r),
        "guess_member": _guess(member),
        "guess_control": _guess(other),
    }


# --- S2-AC1, AC2: dry run and apply -------------------------------------------


def test_dry_run_reports_what_retire_touches_and_writes_nothing():
    w = _world()
    before = _corrections(w["r"])

    preview = retire_entity(w["r"], dry_run=True)

    assert preview["notes"] == 2
    assert preview["claims"] == 1
    assert sorted(preview["merge_candidates"]) == sorted([w["on_r"], w["on_member"]])
    assert sorted(preview["guesses"]) == sorted([w["guess_r"], w["guess_member"]])
    assert _corrections(w["r"]) == before
    assert _retired_at(w["r"]) is None
    assert _status("merge_candidates", "id", w["on_r"]) == "pending"
    assert _status("disambiguations", "token", w["guess_r"]) == "pending"


def test_retire_returns_what_the_dry_run_listed_and_sets_retired_at():
    w = _world()
    preview = retire_entity(w["r"], dry_run=True)

    out = retire_entity(w["r"], reason="junk")

    assert _retired_at(w["r"]) is not None
    assert out["retired_at"]
    for key in ("notes", "claims", "orphans", "merge_candidates", "guesses"):
        assert out[key] == preview[key]
    assert (
        _one("select retired_reason from brain.entities where id=%s::uuid", [w["r"]])
        == "junk"
    )


# --- S2-AC3, AC4: what retire closes ------------------------------------------


def test_retire_skips_candidates_on_the_entity_and_its_members_only():
    w = _world()

    retire_entity(w["r"])

    for mid in (w["on_r"], w["on_member"]):
        assert _status("merge_candidates", "id", mid) == "skipped"
        assert _one(
            "select resolved_at from brain.merge_candidates where id=%s::uuid", [mid]
        )
    assert _status("merge_candidates", "id", w["control"]) == "pending"


def test_retire_cancels_guesses_on_the_entity_and_its_members_only():
    w = _world()

    retire_entity(w["r"])

    for token in (w["guess_r"], w["guess_member"]):
        assert _status("disambiguations", "token", token) == "cancelled"
        assert (
            _one(
                "select resolved_choice->>'action' from brain.disambiguations "
                "where token=%s::uuid",
                [token],
            )
            == "cancelled"
        )
    assert _status("disambiguations", "token", w["guess_control"]) == "pending"


# --- S2-AC5: the audit row ----------------------------------------------------


def test_retire_writes_one_correction_listing_what_it_closed():
    w = _world()
    before = _corrections(w["r"])

    out = retire_entity(w["r"], reason="junk")

    assert _corrections(w["r"]) == before + 1
    after = _one(
        "select after from brain.correction_events where id=%s::uuid",
        [out["correction_event_id"]],
    )
    after = after if isinstance(after, dict) else json.loads(after)
    assert sorted(after["closed_merge_candidates"]) == sorted(
        [w["on_r"], w["on_member"]]
    )
    assert sorted(after["cancelled_guesses"]) == sorted(
        [w["guess_r"], w["guess_member"]]
    )
    assert after["retired_at"]
    assert (after["hidden_notes"], after["hidden_claims"]) == (
        out["notes"],
        out["claims"],
    )


# --- orphans (60g) ------------------------------------------------------------


def test_orphans_are_counterparties_left_with_no_live_link():
    r = _entity()
    lonely = _entity()
    mentioned = _entity()
    _claim(r, lonely, _note())
    _claim(mentioned, r, _note())
    _mention(_note(), mentioned)

    preview = retire_entity(r, dry_run=True)

    assert [o["entity_id"] for o in preview["orphans"]] == [lonely]


# --- S2-AC6: refusals ---------------------------------------------------------


def test_retire_refuses_a_missing_entity():
    with pytest.raises(ValueError, match="not found"):
        retire_entity(_id())


def test_retire_refuses_a_merged_entity_and_writes_nothing():
    w = _world()
    before = _corrections(w["member"])

    with pytest.raises(EntityMerged):
        retire_entity(w["member"])

    assert _corrections(w["member"]) == before
    assert _retired_at(w["member"]) is None


def test_retire_refuses_an_already_retired_entity_and_writes_nothing():
    r = _entity()
    retire_entity(r)
    before = _corrections(r)

    with pytest.raises(ValueError, match="already"):
        retire_entity(r)

    assert _corrections(r) == before


def test_dry_run_refuses_an_already_retired_entity():
    r = _entity()
    retire_entity(r)

    with pytest.raises(ValueError, match="already"):
        retire_entity(r, dry_run=True)


# --- S2-AC7: unretire ---------------------------------------------------------


def test_unretire_restores_the_entity_and_leaves_closed_pairs_closed(monkeypatch):
    monkeypatch.setattr(entities, "embed_query", lambda text: [0.0] * 1536)
    name = f"Zqunretire {_tag()}"
    w = _world()
    with connection.cursor() as cur:
        cur.execute(
            "update brain.entities set canonical_name=%s where id=%s::uuid",
            [name, w["r"]],
        )
    retire_entity(w["r"], reason="junk")
    assert w["r"] not in [
        c["entity_id"] for c in entities.resolve_entity(name)["candidates"]
    ]
    before = _corrections(w["r"])

    unretire_entity(w["r"])

    assert _retired_at(w["r"]) is None
    assert (
        _one("select retired_reason from brain.entities where id=%s::uuid", [w["r"]])
        is None
    )
    assert _corrections(w["r"]) == before + 1
    assert w["r"] in [
        c["entity_id"] for c in entities.resolve_entity(name)["candidates"]
    ]
    assert _status("merge_candidates", "id", w["on_r"]) == "skipped"


def test_unretire_refuses_an_entity_that_is_not_retired():
    r = _entity()
    before = _corrections(r)

    with pytest.raises(ValueError, match="not retired"):
        unretire_entity(r)

    assert _corrections(r) == before


def test_unretire_refuses_a_merged_entity():
    winner = _entity()
    loser = _entity(merged_into=winner)
    with connection.cursor() as cur:
        cur.execute(
            "update brain.entities set retired_at = now() where id=%s::uuid", [loser]
        )

    with pytest.raises(EntityMerged):
        unretire_entity(loser)


# --- S2-AC8: merge and unmerge ------------------------------------------------


@pytest.mark.parametrize("retired_side", ["loser", "winner"])
def test_merge_refuses_a_retired_side(retired_side):
    loser, winner = _entity(), _entity()
    retire_entity(loser if retired_side == "loser" else winner)

    with pytest.raises(EntityRetired):
        merge_entities(loser, winner)

    assert (
        _one("select merged_into from brain.entities where id=%s::uuid", [loser])
        is None
    )


def test_resolve_merge_candidate_refuses_a_pair_with_a_retired_side():
    a, b = _entity(), _entity()
    mid = _candidate(a, b)
    # Retired by hand: retire_entity would have closed the pair.
    with connection.cursor() as cur:
        cur.execute(
            "update brain.entities set retired_at = now() where id=%s::uuid", [b]
        )

    with pytest.raises(ReviewActionRefused) as refused:
        resolve_merge_candidate(mid, "confirm", winner_id=a)

    assert refused.value.code == "entity_retired"
    assert _status("merge_candidates", "id", mid) == "pending"


def _merged_pair():
    loser, root = _entity(), _entity()
    mid = _candidate(loser, root)
    merge_entities(loser, root)
    assert _status("merge_candidates", "id", mid) == "merged"
    return loser, root, mid


def test_unmerge_out_of_a_retired_root_skips_the_decided_pair():
    loser, root, mid = _merged_pair()
    retire_entity(root)

    out = unmerge_entity(loser)

    assert (
        _one("select merged_into from brain.entities where id=%s::uuid", [loser])
        is None
    )
    assert _retired_at(loser) is None
    assert _status("merge_candidates", "id", mid) == "skipped"
    assert _one(
        "select resolved_at from brain.merge_candidates where id=%s::uuid", [mid]
    )
    after = _one(
        "select after from brain.correction_events where id=%s::uuid",
        [out["correction_event_id"]],
    )
    after = after if isinstance(after, dict) else json.loads(after)
    assert after["skipped_merge_candidate"] == mid

    unretire_entity(root)
    assert _status("merge_candidates", "id", mid) == "skipped"


def test_unmerge_out_of_a_live_root_still_reopens_the_pair():
    loser, root, mid = _merged_pair()

    unmerge_entity(loser)

    assert _status("merge_candidates", "id", mid) == "pending"


# --- S2-AC9: split into a retired target --------------------------------------


def _split_world():
    source, target = _entity(), _entity()
    note = _note()
    _mention(note, source, "zq source")
    claim = _claim(source, None, note)
    retire_entity(target)
    return source, target, note, claim


def _moved(source, note, claim):
    return (
        _one(
            "select count(*) from brain.mentions where entity_id=%s::uuid "
            "and experience_id=%s::uuid",
            [source, note],
        ),
        _one("select subject_id::text from brain.claims where id=%s::uuid", [claim]),
    )


def test_split_entity_refuses_a_retired_target():
    source, target, note, claim = _split_world()

    with pytest.raises(EntityRetired):
        split_entity(source, [note], {"entity_id": target})

    assert _moved(source, note, claim) == (1, source)


def test_split_mention_refuses_a_retired_target():
    source, target, note, claim = _split_world()

    with pytest.raises(EntityRetired):
        split_mention(source, note, "zq source", "people", {"entity_id": target})

    assert _moved(source, note, claim) == (1, source)


def test_split_claims_refuses_a_retired_target():
    source, target, note, claim = _split_world()

    with pytest.raises(EntityRetired):
        split_claims(source, note, {"entity_id": target})

    assert _moved(source, note, claim) == (1, source)


def test_rejecting_a_guess_into_a_retired_entity_is_refused_with_its_code():
    guessed, target = _entity(), _entity()
    note = _note()
    _mention(note, guessed, "zq guessed")
    with connection.cursor() as cur:
        block = open_provisional_binding_on_cursor(
            cur,
            experience_id=note,
            surface="zq guessed",
            field="people",
            entity_kind="person",
            candidate_entity_id=guessed,
            candidate_name="Zq Guessed",
            trgm_score=0.7,
            verification_score=0.7,
        )
    reject = next(o for o in block["options"] if o["value"]["action"] == "reject")
    retire_entity(target)

    with pytest.raises(ReviewActionRefused) as refused:
        resolve_disambiguation(
            block["token"], {"label": reject["label"]}, reject_into_entity_id=target
        )

    assert refused.value.code == "entity_retired"
    assert _status("disambiguations", "token", block["token"]) == "pending"
