# ABOUTME: Integration tests for the provisional-bind checklist and its bulk confirm/reject (#143 S3).
# ABOUTME: Real brain.* schema and real provisional binds; each test runs in one rolled-back transaction.
import uuid

import pytest
from django.contrib.auth import get_user_model
from django.db import connection

from openbrain.brain.services.reviews import (
    bind_checklist,
    open_provisional_binding_on_cursor,
    request_disambiguation,
    resolve_disambiguation,
    resolve_provisional_binds,
    review_queue,
)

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


def _note(content="a guess source note", owner="itest", visibility="private"):
    eid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.experiences (id, content, embedding, owner, visibility) "
            "values (%s::uuid, %s, %s::vector, %s, %s::brain.visibility)",
            [eid, content, _VEC, owner, visibility],
        )
    return eid


def _guess(surface, guessed_id, guessed_name, note=None, field="topics"):
    """A capture-time provisional bind: the mention plus its pending token."""
    note = note or _note()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.mentions (experience_id, entity_id, surface_form, field) "
            "values (%s::uuid, %s::uuid, %s, %s)",
            [note, guessed_id, surface, field],
        )
        block = open_provisional_binding_on_cursor(
            cur,
            experience_id=note,
            surface=surface,
            field=field,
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


def _status(token):
    return _one(
        "select status::text from brain.disambiguations where token=%s::uuid", [token]
    )


def _mention_entity(note, surface):
    return _one(
        "select entity_id::text from brain.mentions "
        "where experience_id=%s::uuid and surface_form=%s",
        [note, surface],
    )


def _aliases(entity_id):
    return (
        _one("select aliases from brain.entities where id=%s::uuid", [entity_id]) or []
    )


def _corrections(entity_id):
    return _one(
        "select count(*) from brain.correction_events where target_id=%s::uuid",
        [entity_id],
    )


def _outcomes(results):
    return {r["token"]: r["outcome"] for r in results}


def _checklist(viewer="itest", **kw):
    rows = review_queue("disambiguations")["disambiguations"]
    return bind_checklist(rows, viewer, **kw)


# --- bind_checklist -----------------------------------------------------------


def test_checklist_groups_flags_and_splits_out_plain_questions():
    tag = "guesschecka"
    galaxy = _entity(f"Elite Dangerous galaxy map {tag}")
    ios = _entity(f"iOS 27 {tag}")
    t1, _ = _guess(f"Elite Dangerous {tag}", galaxy, "g")
    t2, _ = _guess(f" elite dangerous {tag.upper()}", galaxy, "g")
    t3, _ = _guess(f"iOS 26 {tag}", ios, "i")
    plain = request_disambiguation(f"Which {tag}?", [{"label": "A"}, {"label": "B"}])

    plain_rows, checklist = _checklist(query=tag)

    groups = checklist["groups"]
    # One transaction stamps every row with the same created_at, so the order
    # inside a group is not fixed here.
    assert [sorted(g["tokens"]) for g in groups] == [[t3], sorted([t1, t2])]
    assert groups[0]["flag"]["kind"] == "numbers"
    assert groups[1]["flag"]["kind"] == "part"
    assert groups[1]["count"] == 2
    assert checklist["total_groups"] == 2
    assert plain["token"] in {r["token"] for r in plain_rows}
    assert not {t1, t2, t3} & {r["token"] for r in plain_rows}


def test_checklist_groups_follow_merges_to_the_live_entity():
    tag = "guesscheckb"
    old = _entity(f"Ada old {tag}")
    live = _entity(f"Ada {tag}")
    with connection.cursor() as cur:
        cur.execute(
            "update brain.entities set merged_into=%s::uuid where id=%s::uuid",
            [live, old],
        )
    t1, _ = _guess(f"Ada {tag}", old, "x")
    t2, _ = _guess(f"Ada {tag}", live, "x")

    _, checklist = _checklist(query=tag)

    [group] = checklist["groups"]
    assert sorted(group["tokens"]) == sorted([t1, t2])
    assert group["guessed_name"] == f"Ada {tag}"
    assert group["guessed_id"] == live
    # Leaving the row unticked teaches the surface to the live entity, by name.
    assert f"Ada {tag}" in group["checklist_guidance"]["unticked"]
    assert "Ada old" not in group["checklist_guidance"]["unticked"]


def test_checklist_excerpts_are_viewer_scoped_and_paged():
    tag = "guesscheckc"
    target = _entity(f"Target {tag}")
    mine = _note(f"{tag} my readable note", owner="viewer-1")
    theirs = _note(f"{tag} someone else's note", owner="other")
    _guess(f"Target one {tag}", target, "t", note=mine)
    _guess(f"Target two {tag}", target, "t", note=theirs)
    _guess(f"Target three {tag}", target, "t")

    _, checklist = _checklist("viewer-1", query=tag, limit=2)

    assert checklist["total_groups"] == 3
    assert len(checklist["groups"]) == 2
    _, full = _checklist("viewer-1", query=tag)
    excerpts = {
        g["surface"]: [e["excerpt"] for e in g["excerpts"]] for g in full["groups"]
    }
    assert excerpts[f"Target one {tag}"] == [f"{tag} my readable note"]
    assert excerpts[f"Target two {tag}"] == []


# --- resolve_provisional_binds -------------------------------------------------


def test_bulk_confirm_keeps_the_mention_and_appends_the_alias():
    guessed = _entity("POST /capture endpoint guesscheckd")
    token, note = _guess("POST /capture guesscheckd", guessed, "p")

    results = resolve_provisional_binds([token], [])

    assert _outcomes(results) == {token: "confirmed"}
    assert _status(token) == "resolved"
    assert _mention_entity(note, "POST /capture guesscheckd") == guessed
    assert "POST /capture guesscheckd" in _aliases(guessed)


def test_bulk_reject_moves_a_whole_group_to_new_entities_with_audit():
    guessed = _entity("Elite Dangerous galaxy map guesschecke")
    surface = "Elite Dangerous guesschecke"
    t1, n1 = _guess(surface, guessed, "g")
    t2, n2 = _guess(surface, guessed, "g")

    results = resolve_provisional_binds([], [t1, t2])

    assert _outcomes(results) == {t1: "rejected", t2: "rejected"}
    for token, note in ((t1, n1), (t2, n2)):
        assert _status(token) == "resolved"
        moved = _mention_entity(note, surface)
        assert moved != guessed
        assert (
            _one("select canonical_name from brain.entities where id=%s::uuid", [moved])
            == surface
        )
    assert _corrections(guessed) == 2
    assert surface not in _aliases(guessed)


def test_bulk_token_resolved_elsewhere_is_already_handled_rest_commit():
    guessed = _entity("iOS 27 guesscheckf")
    gone, _ = _guess("iOS 26 guesscheckf", guessed, "i")
    keep, keep_note = _guess("iOS 26 guesscheckf", guessed, "i")
    resolve_disambiguation(gone, 1)

    results = resolve_provisional_binds([], [gone, keep])

    assert _outcomes(results) == {gone: "already_handled", keep: "rejected"}
    assert _mention_entity(keep_note, "iOS 26 guesscheckf") != guessed


def test_bulk_refused_reject_stays_pending_and_does_not_block_the_rest(monkeypatch):
    from openbrain.brain.services import entities

    guessed = _entity("Prod env guesscheckg")
    other = _entity("Other guesscheckg")
    stuck, stuck_note = _guess("prod env guesscheckg", guessed, "p")
    fine, _ = _guess("other thing guesscheckg", other, "o")
    real = entities.split_mention

    def _refuse(source_entity_id, experience_id, *args, **kwargs):
        if experience_id == stuck_note:
            raise ValueError("split_mention: refused for this test")
        return real(source_entity_id, experience_id, *args, **kwargs)

    monkeypatch.setattr(entities, "split_mention", _refuse)

    results = resolve_provisional_binds([fine], [stuck])

    assert _outcomes(results) == {stuck: "refused", fine: "confirmed"}
    refused = next(r for r in results if r["token"] == stuck)
    assert refused["reason"]
    assert _status(stuck) == "pending"
    assert _mention_entity(stuck_note, "prod env guesscheckg") == guessed


def _merge(loser, winner):
    from openbrain.brain.services.entities import merge_entities

    merge_entities(loser, winner, reason="test merge", created_by="test")


def _new_entities(name):
    return _one("select count(*) from brain.entities where canonical_name = %s", [name])


def test_reject_of_a_guess_whose_entity_was_merged_moves_the_mention_off():
    merged_away = _entity("Prod env guesscheckn")
    live = _entity("Dev env guesscheckn")
    surface = "prod env guesscheckn"
    token, note = _guess(surface, merged_away, "p")
    _merge(merged_away, live)

    results = resolve_provisional_binds([], [token])

    assert _outcomes(results) == {token: "rejected"}
    assert _status(token) == "resolved"
    moved = _mention_entity(note, surface)
    assert moved not in (merged_away, live)
    assert _new_entities(surface) == 1
    assert (
        _one(
            "select merged_into::text from brain.entities where id=%s::uuid",
            [merged_away],
        )
        == live
    )
    assert (
        _one(
            "select count(*) from brain.correction_events "
            "where target_id=%s::uuid and after->>'entity_id' = %s",
            [merged_away, moved],
        )
        == 1
    )


def test_reject_of_a_merged_claim_pass_guess_moves_its_claims_off():
    merged_away = _entity("Claim guess guesschecko")
    live = _entity("Claim live guesschecko")
    note = _note()
    claim = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.claims (id, subject_id, predicate, object_literal) "
            "values (%s::uuid, %s::uuid, 'related_to', 'x')",
            [claim, merged_away],
        )
        cur.execute(
            "insert into brain.claim_sources (claim_id, experience_id, support_kind) "
            "values (%s::uuid, %s::uuid, 'verbatim')",
            [claim, note],
        )
        block = open_provisional_binding_on_cursor(
            cur,
            experience_id=note,
            surface="claim thing guesschecko",
            field="claims",
            entity_kind="concept",
            candidate_entity_id=merged_away,
            candidate_name="c",
            trgm_score=0.7,
            verification_score=0.7,
            source="claim",
        )
    _merge(merged_away, live)

    results = resolve_provisional_binds([], [block["token"]])

    assert _outcomes(results) == {block["token"]: "rejected"}
    subject = _one(
        "select subject_id::text from brain.claims where id=%s::uuid", [claim]
    )
    assert subject not in (merged_away, live)


def test_confirm_of_a_merged_guess_teaches_the_alias_to_the_live_entity():
    merged_away = _entity("Ada old guesscheckp")
    live = _entity("Ada guesscheckp")
    surface = "Ada L guesscheckp"
    token, note = _guess(surface, merged_away, "a")
    _merge(merged_away, live)

    results = resolve_provisional_binds([token], [])

    assert _outcomes(results) == {token: "confirmed"}
    assert surface in _aliases(live)
    assert _mention_entity(note, surface) == merged_away


def test_bulk_never_touches_unlisted_tokens_or_plain_questions():
    guessed = _entity("Vendor guesscheckh")
    listed, _ = _guess("vendors guesscheckh", guessed, "v")
    unlisted, unlisted_note = _guess("vendor list guesscheckh", guessed, "v")
    plain = request_disambiguation("Which one?", [{"label": "A"}, {"label": "B"}])

    results = resolve_provisional_binds([listed, plain["token"]], [])

    assert _outcomes(results) == {listed: "confirmed", plain["token"]: "refused"}
    assert _status(plain["token"]) == "pending"
    assert _status(unlisted) == "pending"
    assert _mention_entity(unlisted_note, "vendor list guesscheckh") == guessed


def test_bulk_unknown_token_is_already_handled():
    missing = _id()
    assert _outcomes(resolve_provisional_binds([missing], [])) == {
        missing: "already_handled"
    }


# --- POST /review/disambiguations/bulk ------------------------------------------


@pytest.fixture
def operator(client, brain_write_txn):
    user = get_user_model().objects.create_superuser(email="op-s3@example.com")
    client.force_login(user)
    return str(user.pk)


def test_bulk_view_confirms_and_rejects_listed_rows_only(client, operator):
    tag = "guesschecki"
    right = _entity(f"recommender vendor {tag}")
    wrong = _entity(f".env.clipdish-dev {tag}")
    ok, ok_note = _guess(f"recommender vendors {tag}", right, "r")
    bad, bad_note = _guess(f".env.clipdish-prod {tag}", wrong, "e")
    untouched, _ = _guess(f"recommender vendors list {tag}", right, "r")

    resp = client.post(
        "/review/disambiguations/bulk",
        {"shown": [ok, bad], "reject": [bad], "q": tag},
    )

    body = resp.content.decode()
    assert resp.status_code == 200
    assert 'data-testid="bulk-summary"' in body
    assert 'data-confirmed="1"' in body and 'data-rejected="1"' in body
    assert 'id="review-badge" hx-swap-oob="true"' in body
    assert _mention_entity(ok_note, f"recommender vendors {tag}") == right
    assert _mention_entity(bad_note, f".env.clipdish-prod {tag}") != wrong
    assert _status(untouched) == "pending"
    assert f"review-item-{untouched}" in body
    assert f"review-item-{ok}" not in body


def test_bulk_unexpected_error_is_reported_logged_and_does_not_block(
    monkeypatch, caplog
):
    from openbrain.brain.services import reviews

    guessed = _entity("Boom guesscheckj")
    boom, _ = _guess("boom one guesscheckj", guessed, "b")
    fine, _ = _guess("boom two guesscheckj", guessed, "b")
    real = reviews.resolve_disambiguation

    def _flaky(token, choice, **kwargs):
        if token == boom:
            raise RuntimeError("unexpected")
        return real(token, choice, **kwargs)

    monkeypatch.setattr(reviews, "resolve_disambiguation", _flaky)
    with caplog.at_level("ERROR", logger="openbrain.brain.services.reviews"):
        results = resolve_provisional_binds([boom, fine], [])

    assert _outcomes(results) == {boom: "refused", fine: "confirmed"}
    assert next(r for r in results if r["token"] == boom)["reason"]
    assert [r.levelname for r in caplog.records] == ["ERROR"]
    assert boom in caplog.records[0].getMessage()


def test_bulk_reject_of_a_group_makes_one_new_entity_for_all_its_notes():
    guessed = _entity("Elite Dangerous galaxy map guesscheckk")
    surface = "Elite Dangerous guesscheckk"
    guesses = [_guess(surface, guessed, "g") for _ in range(3)]
    tokens = [t for t, _ in guesses]

    results = resolve_provisional_binds([], [], reject_groups=[tokens])

    assert _outcomes(results) == dict.fromkeys(tokens, "rejected")
    moved = {_mention_entity(note, surface) for _, note in guesses}
    assert len(moved) == 1 and guessed not in moved
    assert (
        _one("select count(*) from brain.entities where canonical_name = %s", [surface])
        == 1
    )
    assert _corrections(guessed) == 3


def test_bulk_group_reject_of_live_and_merged_guesses_makes_one_entity():
    merged_away = _entity("Stale guess guesscheckl")
    winner = _entity("Winner guesscheckl")
    surface = "stale thing guesscheckl"
    first, first_note = _guess(surface, merged_away, "s")
    second, second_note = _guess(surface, winner, "w")
    _merge(merged_away, winner)

    results = resolve_provisional_binds([], [], reject_groups=[[first, second]])

    assert _outcomes(results) == {first: "rejected", second: "rejected"}
    moved = {
        _mention_entity(first_note, surface),
        _mention_entity(second_note, surface),
    }
    assert len(moved) == 1 and not moved & {winner, merged_away}
    assert _new_entities(surface) == 1


def test_bulk_group_reject_carries_the_first_successful_new_entity():
    guessed = _entity("Elite Dangerous galaxy map guesscheckq")
    surface = "Elite Dangerous guesscheckq"
    guesses = [_guess(surface, guessed, "g") for _ in range(3)]
    tokens = [t for t, _ in guesses]
    resolve_disambiguation(tokens[0], 0)

    results = resolve_provisional_binds([], [], reject_groups=[tokens])

    assert _outcomes(results) == {
        tokens[0]: "already_handled",
        tokens[1]: "rejected",
        tokens[2]: "rejected",
    }
    moved = {_mention_entity(note, surface) for _, note in guesses[1:]}
    assert len(moved) == 1 and guessed not in moved
    assert _new_entities(surface) == 1


def test_single_reject_still_mints_its_own_entity():
    guessed = _entity("iOS 27 guesscheckm")
    t1, n1 = _guess("iOS 26 guesscheckm", guessed, "i")
    t2, n2 = _guess("iOS 26 guesscheckm", guessed, "i")

    resolve_disambiguation(t1, 1)
    resolve_disambiguation(t2, 1)

    assert _mention_entity(n1, "iOS 26 guesscheckm") != _mention_entity(
        n2, "iOS 26 guesscheckm"
    )
