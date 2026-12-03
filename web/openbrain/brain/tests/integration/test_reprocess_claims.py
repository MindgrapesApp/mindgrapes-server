# ABOUTME: Integration tests for the claim writer's repoint and skip hooks (#131).
# ABOUTME: Run against the real brain.* schema inside a rolled-back transaction.

import json
import uuid

import pytest
from django.db import connection

from openbrain.brain.consolidation import CONSOLIDATION_EXTRACTED_BY, UNREVIEWED_SUFFIX
from openbrain.brain.nlp.surfaces import Verdict
from openbrain.brain.services import reprocess as reprocess_module
from openbrain.brain.services.claim_writer import (
    new_accumulator,
    write_claim_for_experience,
)
from openbrain.brain.services.entities import (
    merge_entities,
    retract_claim,
    split_claims,
    split_entity,
)
from openbrain.brain.services.reprocess import (
    IneligibleIds,
    _retract_claims_on_cursor,
    exclusion_counts,
    extract_to_file,
    extraction_record,
    junk_candidates,
    key_claims,
    load_cache,
    load_repoints,
    load_tombstones,
    parse_ids,
    reprocess_experience,
    run_reprocess,
    select_experiences,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("brain_write_txn")]

EXTRACTED_BY = "itest-reprocess"


def _scalar(sql, params=None):
    with connection.cursor() as cur:
        cur.execute(sql, params or [])
        return cur.fetchone()[0]


def _seed_experience(status="pending", captured_at=None):
    eid = str(uuid.uuid4())
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.experiences "
            "(id, content, owner, visibility, consolidation_status, captured_at) "
            "values (%s::uuid, %s, %s, %s::brain.visibility, "
            "%s::brain.consolidation_status, coalesce(%s::timestamptz, now()))",
            [eid, "reprocess hook seed", "itest", "private", status, captured_at],
        )
    return eid


def _seed_entity(canonical_name, kind="person"):
    eid = str(uuid.uuid4())
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.entities (id, kind, canonical_name, aliases) "
            "values (%s::uuid, %s::brain.entity_kind, %s, array[%s]::text[])",
            [eid, kind, canonical_name, canonical_name],
        )
    return eid


def _seed_mention(experience_id, entity_id, surface):
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.mentions "
            "(experience_id, entity_id, surface_form, field) "
            "values (%s::uuid, %s::uuid, %s, 'people')",
            [experience_id, entity_id, surface],
        )


def _claim(subject, subject_kind, obj, object_kind):
    return {
        "subject": subject,
        "subject_kind": subject_kind,
        "predicate": "works_at",
        "predicate_detail": None,
        "object": obj,
        "object_kind": object_kind,
        "support_kind": "verbatim",
        "confidence": 0.9,
    }


def _claim_count():
    return _scalar("select count(*) from brain.claims")


def _write(exp, claim, bindings=None, **hooks):
    acc = new_accumulator()
    with connection.cursor() as cur:
        result = write_claim_for_experience(
            cur, exp, None, claim, EXTRACTED_BY, acc, bindings, **hooks
        )
    return result, acc


def test_skip_claim_suppresses_insert():
    exp = _seed_experience()
    before = _claim_count()

    result, acc = _write(
        exp,
        _claim("Qwxplorb Ninefold", "person", "Qwxplorb Holdings", "org"),
        skip_claim=lambda key: True,
    )

    assert result is None
    assert _claim_count() == before
    assert acc["claims_suppressed"] == 1
    assert acc["claims_inserted"] == 0


def test_skip_claim_receives_final_key():
    exp = _seed_experience()
    seen = []

    _write(
        exp,
        _claim("Qwxplorb Ninefold", "person", "Qwxplorb Holdings", "org"),
        skip_claim=lambda key: seen.append(key) or True,
    )

    assert set(seen[0]) == {
        "subject_id",
        "predicate",
        "predicate_detail",
        "object_entity_id",
        "object_literal",
    }
    assert seen[0]["predicate"] == "works_at"


def test_unsuppressed_claim_returns_id():
    exp = _seed_experience()

    result, acc = _write(
        exp,
        _claim("Qwxplorb Ninefold", "person", "Qwxplorb Holdings", "org"),
        skip_claim=lambda key: False,
    )

    assert result is not None
    assert _scalar("select count(*) from brain.claims where id=%s::uuid", [result]) == 1
    assert acc["claims_suppressed"] == 0


def test_repoints_map_bound_subject():
    exp = _seed_experience()
    s = _seed_entity("Qwxplorb Subject")
    t = _seed_entity("Qwxplorb Target")
    _seed_mention(exp, s, "Qwxplorb Subject")
    bindings = {("person", "qwxplorb subject"): s}

    result, _ = _write(
        exp,
        _claim("Qwxplorb Subject", "person", "Qwxplorb Holdings", "org"),
        bindings,
        repoints={s: t},
    )

    assert (
        _scalar("select subject_id::text from brain.claims where id=%s::uuid", [result])
        == t
    )


def test_repoints_map_bound_object():
    exp = _seed_experience()
    s = _seed_entity("Qwxplorb Subject")
    o = _seed_entity("Qwxplorb Object", kind="org")
    t = _seed_entity("Qwxplorb Target", kind="org")
    bindings = {
        ("person", "qwxplorb subject"): s,
        ("org", "qwxplorb object"): o,
    }

    result, _ = _write(
        exp,
        _claim("Qwxplorb Subject", "person", "Qwxplorb Object", "org"),
        bindings,
        repoints={o: t},
    )

    assert (
        _scalar(
            "select object_entity_id::text from brain.claims where id=%s::uuid",
            [result],
        )
        == t
    )


def test_repoint_key_skips_provisional():
    existing = _seed_entity("Zorptangle")
    exp = _seed_experience()
    target = _seed_entity("Qwxplorb Target")
    pending = _scalar("select count(*) from brain.disambiguations")

    _, acc = _write(
        exp,
        _claim("Vorptangle", "person", "Qwxplorb Holdings", "org"),
        repoints={existing: target},
    )

    assert acc["provisional_binds_queued"] == 0
    assert acc["disambiguation_tokens"] == []
    assert _scalar("select count(*) from brain.disambiguations") == pending


def test_disambiguation_token_recorded():
    _seed_entity("Zorptangle")
    exp = _seed_experience()

    _, acc = _write(exp, _claim("Vorptangle", "person", "Qwxplorb Holdings", "org"))

    assert acc["provisional_binds_queued"] == 1
    assert len(acc["disambiguation_tokens"]) == 1
    assert acc["disambiguation_tokens"][0]


def test_entities_created_records_mint_and_auto_merge():
    existing = _seed_entity("Jon Zorptangle")
    exp = _seed_experience()

    _, acc = _write(
        exp, _claim("John Zorptangle", "person", "Qwxplorb Ninefold", "org")
    )

    assert len(acc["entities_created"]) == 2
    merged_from, minted = acc["entities_created"]
    assert (
        _scalar(
            "select merged_into::text from brain.entities where id=%s::uuid",
            [merged_from],
        )
        == existing
    )
    assert (
        _scalar("select canonical_name from brain.entities where id=%s::uuid", [minted])
        == "Qwxplorb Ninefold"
    )


V3 = "anthropic/claude-haiku-4.5-consolidation-v3"
MIGRATION_STAMP = "anthropic/claude-haiku-4.5-migration-v1"


def _seed_claim(
    experience_id,
    subject_id,
    stamp,
    *,
    polarity="asserted",
    predicate="works_at",
    object_entity_id=None,
    object_literal="Qwxplorb Holdings",
):
    cid = str(uuid.uuid4())
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.claims (id, subject_id, predicate, object_entity_id, "
            "object_literal, polarity) values (%s::uuid, %s::uuid, %s, %s::uuid, %s, "
            "%s::brain.polarity)",
            [
                cid,
                subject_id,
                predicate,
                object_entity_id,
                None if object_entity_id else object_literal,
                polarity,
            ],
        )
        cur.execute(
            "insert into brain.claim_sources "
            "(claim_id, experience_id, support_kind, extracted_by) "
            "values (%s::uuid, %s::uuid, 'verbatim', %s)",
            [cid, experience_id, stamp],
        )
    return cid


def _add_source(claim_id, experience_id, stamp):
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.claim_sources "
            "(claim_id, experience_id, support_kind, extracted_by) "
            "values (%s::uuid, %s::uuid, 'verbatim', %s)",
            [claim_id, experience_id, stamp],
        )


def _write_manifest(experience_id, created_by="reprocess:20261203T000000Z-abcd"):
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.correction_events "
            "(target_kind, target_id, before, after, created_by) "
            "values ('experience', %s::uuid, '{}'::jsonb, '{}'::jsonb, %s)",
            [experience_id, created_by],
        )


def _supersede(old_id, new_id):
    with connection.cursor() as cur:
        cur.execute(
            "update brain.experiences set superseded_by = %s::uuid where id = %s::uuid",
            [new_id, old_id],
        )


def _selected(**kwargs):
    with connection.cursor() as cur:
        return select_experiences(cur, **kwargs)


def _older_experience(status="complete", captured_at=None):
    exp = _seed_experience(status=status, captured_at=captured_at)
    subject = _seed_entity("Qwxplorb Ninefold")
    _seed_claim(exp, subject, V3)
    return exp


def test_select_experiences_default_rules():
    older = _older_experience()
    zero = _seed_experience(status="complete")
    pending = _older_experience(status="pending")
    superseded = _older_experience()
    _supersede(superseded, zero)
    deleted = _older_experience()
    with connection.cursor() as cur:
        cur.execute(
            "update brain.experiences set deleted_at = now() where id = %s::uuid",
            [deleted],
        )

    selected = _selected()

    assert older in selected
    assert zero in selected
    assert pending not in selected
    assert superseded not in selected
    assert deleted not in selected


def test_select_experiences_orders_and_limits_by_captured_at():
    later = _older_experience(captured_at="2001-01-02T00:00:00Z")
    earlier = _older_experience(captured_at="2001-01-01T00:00:00Z")

    assert _selected(ids=[later, earlier]) == [earlier, later]
    assert _selected(ids=[later, earlier], limit=1) == [earlier]


def test_select_experiences_skips_manifest():
    applied = _seed_experience(status="complete")
    fresh = _seed_experience(status="complete")
    _write_manifest(applied)
    _write_manifest(fresh, created_by="mcp:update_experience")

    selected = _selected()

    assert applied not in selected
    assert fresh in selected


def test_select_experiences_unreviewed():
    unreviewed = _seed_experience(status="complete")
    _seed_claim(
        unreviewed,
        _seed_entity("Qwxplorb Ninefold"),
        CONSOLIDATION_EXTRACTED_BY + UNREVIEWED_SUFFIX,
    )
    older = _older_experience()
    retracted_only = _older_experience()
    _seed_claim(
        retracted_only,
        _seed_entity("Qwxplorb Ninefold"),
        CONSOLIDATION_EXTRACTED_BY + UNREVIEWED_SUFFIX,
        polarity="retracted",
    )

    default = _selected()
    narrowed = _selected(unreviewed=True)

    assert unreviewed in default and older in default
    assert unreviewed in narrowed
    assert older not in narrowed
    assert retracted_only not in narrowed


def test_select_experiences_superseded_id_raises():
    eligible = _older_experience()
    superseded = _older_experience()
    _supersede(superseded, eligible)
    events = _scalar("select count(*) from brain.correction_events")

    with pytest.raises(IneligibleIds) as exc:
        _selected(ids=[eligible, superseded])

    assert exc.value.ids == [superseded]
    assert _scalar("select count(*) from brain.correction_events") == events


def test_select_experiences_malformed_and_unknown_ids_are_ineligible():
    eligible = _older_experience()
    unknown = str(uuid.uuid4())

    with pytest.raises(IneligibleIds) as exc:
        _selected(ids=[eligible, unknown, "not-a-uuid"])

    assert exc.value.ids == [unknown, "not-a-uuid"]


def test_selection_excludes_seed_and_exact_v4():
    older = _older_experience()
    seeded = _seed_experience(status="complete")
    _seed_claim(seeded, _seed_entity("Qwxplorb Ninefold"), "seed:week-in-the-life")
    v4 = _older_experience()
    _seed_claim(v4, _seed_entity("Qwxplorb Ninefold"), CONSOLIDATION_EXTRACTED_BY)
    unstamped = _older_experience()
    _seed_claim(unstamped, _seed_entity("Qwxplorb Ninefold"), None)
    retracted_v4 = _older_experience()
    _seed_claim(
        retracted_v4,
        _seed_entity("Qwxplorb Ninefold"),
        CONSOLIDATION_EXTRACTED_BY,
        polarity="retracted",
    )

    selected = _selected()

    assert older in selected
    assert retracted_v4 in selected
    assert seeded not in selected
    assert v4 not in selected
    assert unstamped not in selected
    with pytest.raises(IneligibleIds) as exc:
        _selected(ids=[older, seeded])
    assert exc.value.ids == [seeded]


def test_selection_judges_only_the_source_on_x():
    shared = _older_experience()
    other = _seed_experience(status="complete")
    claim = _seed_claim(
        other, _seed_entity("Qwxplorb Ninefold"), "seed:week-in-the-life"
    )
    _add_source(claim, shared, V3)

    selected = _selected()

    assert shared in selected
    assert other not in selected


def test_older_stamp_extra_includes_migration_stamp():
    migrated = _seed_experience(status="complete")
    _seed_claim(migrated, _seed_entity("Qwxplorb Ninefold"), MIGRATION_STAMP)

    assert migrated not in _selected()
    assert migrated in _selected(older_stamps=frozenset({MIGRATION_STAMP}))


def test_select_experiences_ids_normalized(tmp_path):
    a = _older_experience(captured_at="2001-01-01T00:00:00Z")
    b = _older_experience(captured_at="2001-01-02T00:00:00Z")

    from_list = parse_ids(f" {b} , {a.upper()},{b},, ")
    ids_file = tmp_path / "ids.txt"
    ids_file.write_text(f"{a}\n {b} \n\n{a}\n")
    from_file = parse_ids(str(ids_file))

    assert from_list == [b, a]
    assert from_file == [a, b]
    assert _selected(ids=from_list) == [a, b]

    many = [str(uuid.uuid4()) for _ in range(8)]
    assert parse_ids(",".join([*many, many[0]])) == many


def test_key_claims_merged_subject_keys_to_survivor():
    loser = _seed_entity("Qwxplorb Loser")
    winner = _seed_entity("Qwxplorb Winner")
    obj = _seed_entity("Qwxplorb Object", kind="org")
    obj_winner = _seed_entity("Qwxplorb Object Winner", kind="org")
    merge_entities(loser, winner, reason="itest")
    merge_entities(obj, obj_winner, reason="itest")
    rows = [
        {
            "claim_id": "c-1",
            "subject_id": loser,
            "predicate": "works_at",
            "predicate_detail": None,
            "object_entity_id": obj,
            "object_literal": None,
        },
        {
            "subject_id": winner,
            "predicate": "likes",
            "predicate_detail": "Mostly",
            "object_entity_id": None,
            "object_literal": "tea",
        },
    ]

    with connection.cursor() as cur:
        entity_keyed, literal_keyed = key_claims(cur, rows)

    assert entity_keyed["claim_id"] == "c-1"
    assert entity_keyed["subject_survivor"] == winner
    assert entity_keyed["object_survivor"] == obj_winner
    assert "Qwxplorb Object Winner" in entity_keyed["object_names"]
    assert "claim_id" not in literal_keyed
    assert literal_keyed["subject_survivor"] == winner
    assert literal_keyed["object_survivor"] is None
    assert literal_keyed["object_literal"] == "tea"
    assert literal_keyed["predicate_detail"] == "Mostly"
    assert not literal_keyed["object_names"]


def _retraction_event(claim_id, created_by, reason=None):
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.correction_events "
            "(target_kind, target_id, before, after, reason, created_by) "
            "values ('claim', %s::uuid, '{\"polarity\": \"asserted\"}'::jsonb, "
            '\'{"polarity": "retracted"}\'::jsonb, %s, %s)',
            [claim_id, reason, created_by],
        )


def _tombstone_ids(experience_id):
    with connection.cursor() as cur:
        return {t["claim_id"] for t in load_tombstones(cur, experience_id)}


def test_load_tombstones_ancestor_human_vs_machine_retraction():
    x0 = _seed_experience(status="complete")
    x = _seed_experience(status="complete")
    _supersede(x0, x)
    subject = _seed_entity("Qwxplorb Ninefold")
    human = _seed_claim(x0, subject, V3, predicate="works_at")
    machine = _seed_claim(x0, subject, V3, predicate="lives_in")
    asserted = _seed_claim(x0, subject, V3, predicate="likes")
    retract_claim(human, "misread", created_by="mcp:retract_claim")
    retract_claim(
        machine,
        "auto-retract: source experience superseded",
        created_by="mcp:update_experience",
    )

    with connection.cursor() as cur:
        tombstones = load_tombstones(cur, x)

    ids = {t["claim_id"] for t in tombstones}
    assert human in ids
    assert machine not in ids
    assert asserted not in ids
    keyed = next(t for t in tombstones if t["claim_id"] == human)
    assert keyed["subject_survivor"] == subject
    assert keyed["predicate"] == "works_at"


def test_load_tombstones_sole_source_deleted_is_machine():
    x = _seed_experience(status="complete")
    subject = _seed_entity("Qwxplorb Ninefold")
    claim = _seed_claim(x, subject, V3, polarity="retracted")
    _retraction_event(
        claim, "mcp:delete_experience", "auto-retract: sole source deleted"
    )

    assert claim not in _tombstone_ids(x)


def test_load_tombstones_reprocess_retraction_is_not_a_tombstone():
    x = _seed_experience(status="complete")
    subject = _seed_entity("Qwxplorb Ninefold")
    claim = _seed_claim(x, subject, V3, polarity="retracted")
    _retraction_event(claim, "reprocess:run-x")

    assert claim not in _tombstone_ids(x)


def test_load_tombstones_without_event_or_creator_counts():
    x = _seed_experience(status="complete")
    subject = _seed_entity("Qwxplorb Ninefold")
    legacy = _seed_claim(x, subject, V3, polarity="retracted", predicate="works_at")
    anonymous = _seed_claim(x, subject, V3, polarity="retracted", predicate="likes")
    _retraction_event(anonymous, None, None)

    ids = _tombstone_ids(x)

    assert legacy in ids
    assert anonymous in ids


def test_load_tombstones_ignores_unrelated_experience():
    x = _seed_experience(status="complete")
    other = _seed_experience(status="complete")
    claim = _seed_claim(
        other, _seed_entity("Qwxplorb Ninefold"), V3, polarity="retracted"
    )

    assert claim not in _tombstone_ids(x)


def _repoints(experience_id):
    with connection.cursor() as cur:
        return load_repoints(cur, experience_id)


def test_load_repoints_split_claims():
    x = _seed_experience(status="complete")
    other = _seed_experience(status="complete")
    s = _seed_entity("Qwxplorb Subject")
    _seed_claim(x, s, V3)
    _seed_claim(other, s, V3)

    result = split_claims(s, x, into={"canonical_name": "Qwxplorb Target"})

    assert _repoints(x) == {s: result["target_entity_id"]}
    assert _repoints(other) == {}


def test_load_repoints_split_entity_experience_ids():
    x = _seed_experience(status="complete")
    s = _seed_entity("Qwxplorb Subject")
    _seed_claim(x, s, V3)

    result = split_entity(s, [x], into={"canonical_name": "Qwxplorb Target"})

    assert _repoints(x) == {s: result["target_entity_id"]}


def test_load_repoints_matches_uppercase_experience_ids_array():
    x = _seed_experience(status="complete")
    s = _seed_entity("Qwxplorb Subject")
    t = _seed_entity("Qwxplorb Target")
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.correction_events "
            "(target_kind, target_id, before, after, created_by) "
            "values ('entity', %s::uuid, %s::jsonb, %s::jsonb, 'mcp:x')",
            [
                s,
                json.dumps({"entity_id": s.upper(), "experience_ids": [x.upper()]}),
                json.dumps({"entity_id": t.upper()}),
            ],
        )

    assert _repoints(x) == {s: t}


def test_load_repoints_uppercase_split_claims_event():
    x = _seed_experience(status="complete")
    s = _seed_entity("Qwxplorb Subject")
    t = _seed_entity("Qwxplorb Target")
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.correction_events "
            "(target_kind, target_id, before, after, created_by) "
            "values ('entity', %s::uuid, %s::jsonb, %s::jsonb, 'mcp:x')",
            [
                s,
                json.dumps({"entity_id": s.upper(), "experience_id": x.upper()}),
                json.dumps({"entity_id": t.upper()}),
            ],
        )

    assert _repoints(x) == {s: t}


def test_load_repoints_excludes_surface_form_and_reprocess_events():
    x = _seed_experience(status="complete")
    s = _seed_entity("Qwxplorb Subject")
    t = _seed_entity("Qwxplorb Target")
    with connection.cursor() as cur:
        for before, created_by in (
            ({"entity_id": s, "experience_id": x, "surface_form": "Q"}, "mcp:x"),
            ({"entity_id": s, "experience_id": x}, "reprocess:run-x"),
        ):
            cur.execute(
                "insert into brain.correction_events "
                "(target_kind, target_id, before, after, created_by) "
                "values ('entity', %s::uuid, %s::jsonb, %s::jsonb, %s)",
                [s, json.dumps(before), json.dumps({"entity_id": t}), created_by],
            )

    assert _repoints(x) == {}


RUN_ID = "20261203T000000Z-beef"
CREATED_BY = f"reprocess:{RUN_ID}"


def _keep_all(name, kind):
    return Verdict(action="keep", surface=name, reason="itest")


def _cached(subject, subject_kind, obj, object_kind, predicate="works_at"):
    return {**_claim(subject, subject_kind, obj, object_kind), "predicate": predicate}


def _record(experience_id, claims):
    content = _scalar(
        "select content from brain.experiences where id=%s::uuid", [experience_id]
    )
    return extraction_record(experience_id, content, claims=claims)


def _reprocess(experience_id, claims, *, dry_run=False, **kwargs):
    return _run_checked(
        experience_id,
        record=_record(experience_id, claims),
        dry_run=dry_run,
        **kwargs,
    )


def _run_checked(experience_id, *, record, dry_run=False, **kwargs):
    """Run reprocess_experience and assert item 62: no pre-existing entity changed."""
    entities_before = _entity_snapshot()
    report = reprocess_experience(
        experience_id,
        record=record,
        review_surface=_keep_all,
        run_id=RUN_ID,
        dry_run=dry_run,
        **kwargs,
    )
    entities_after = _entity_snapshot()
    assert {k: entities_after.get(k, "deleted") for k in entities_before} == (
        entities_before
    )
    return report


def _brain_counts(experience_id):
    return {
        "claims": _scalar("select count(*) from brain.claims"),
        "claim_sources": _scalar("select count(*) from brain.claim_sources"),
        "entities": _scalar("select count(*) from brain.entities"),
        "disambiguations": _scalar("select count(*) from brain.disambiguations"),
        "merge_candidates": _scalar("select count(*) from brain.merge_candidates"),
        "correction_events": _scalar("select count(*) from brain.correction_events"),
        "aliases": _scalar(
            "select coalesce(sum(cardinality(aliases)), 0) from brain.entities"
        ),
        "mentions": _scalar("select count(*) from brain.mentions"),
        "status": _scalar(
            "select consolidation_status::text from brain.experiences "
            "where id=%s::uuid",
            [experience_id],
        ),
    }


def _polarity(claim_id):
    return _scalar(
        "select polarity::text from brain.claims where id=%s::uuid", [claim_id]
    )


def _events(target_id, created_by=CREATED_BY):
    with connection.cursor() as cur:
        cur.execute(
            "select target_kind, before, after, reason from brain.correction_events "
            "where target_id=%s::uuid and created_by=%s order by created_at, id",
            [target_id, created_by],
        )
        return cur.fetchall()


def _manifest(experience_id):
    rows = [e for e in _events(experience_id) if e[0] == "experience"]
    assert len(rows) == 1
    _, before, after, reason = rows[0]
    as_dict = lambda v: json.loads(v) if isinstance(v, str) else v  # noqa: E731
    return as_dict(before), as_dict(after), reason


def _v4_sources(experience_id):
    with connection.cursor() as cur:
        cur.execute(
            "select cs.claim_id::text, cs.extracted_by from brain.claim_sources cs "
            "join brain.claims c on c.id = cs.claim_id "
            "where cs.experience_id=%s::uuid and cs.extracted_by not like %s",
            [experience_id, "%-consolidation-v3"],
        )
        return cur.fetchall()


def _entity_snapshot():
    with connection.cursor() as cur:
        cur.execute("select id::text, merged_into::text from brain.entities")
        return dict(cur.fetchall())


def test_dry_run_writes_nothing():
    _seed_entity("Zorptangle")
    _seed_entity("Jon Zorptangle")
    exp = _seed_experience(status="complete")
    older = _seed_claim(exp, _seed_entity("Hyldrecht Avanzo"), V3)
    before = _brain_counts(exp)

    report = _reprocess(
        exp,
        [
            _cached("Qwxplorb Ninefold", "person", "Qwxplorb Gadgetry", "concept"),
            _cached("Vorptangle", "person", "Qwxplorb Gadgetry", "concept"),
            _cached("John Zorptangle", "person", "Qwxplorb Gadgetry", "concept"),
        ],
        dry_run=True,
    )

    assert _brain_counts(exp) == before
    assert _polarity(older) == "asserted"
    assert report["status"] == "previewed"
    assert report["v4_claims"] == 3
    assert report["counters"]["entities_created_for_objects"] == 1
    assert report["counters"]["provisional_binds_queued"] == 1
    assert len(report["entities_created"]) == 2
    assert {c["subject"] for c in report["new"]} == {
        "Qwxplorb Ninefold",
        "Zorptangle",
        "Jon Zorptangle",
    }
    assert report["retracted_claim_ids"] == [older]
    assert [c["subject"] for c in report["dropped"]] == ["Hyldrecht Avanzo"]


def test_apply_suppresses_human_retracted_claim():
    exp = _seed_experience(status="complete")
    subject = _seed_entity("Qwxplorb Ninefold")
    _seed_mention(exp, subject, "Qwxplorb Ninefold")
    claim = _seed_claim(exp, subject, V3)
    retract_claim(claim, "misread")

    report = _reprocess(
        exp, [_cached("Qwxplorb Ninefold", "person", "Qwxplorb Holdings", "concept")]
    )

    assert report["status"] == "applied"
    assert report["counters"]["claims_suppressed"] == 1
    assert report["v4_claims"] == 0
    assert report["suppressed"] == [
        {
            "subject": "Qwxplorb Ninefold",
            "predicate": "works_at",
            "predicate_detail": None,
            "object": "Qwxplorb Holdings",
        }
    ]
    assert _v4_sources(exp) == []


def test_apply_suppresses_retraction_on_merged_subject():
    exp = _seed_experience(status="complete")
    loser = _seed_entity("Qwxplorb Ninefold")
    winner = _seed_entity("Qwxplorb Ninefold Senior")
    claim = _seed_claim(exp, loser, V3)
    retract_claim(claim, "misread")
    merge_entities(loser, winner, reason="itest")
    _seed_mention(exp, winner, "Qwxplorb Ninefold")

    report = _reprocess(
        exp, [_cached("Qwxplorb Ninefold", "person", "Qwxplorb Holdings", "concept")]
    )

    assert report["counters"]["claims_suppressed"] == 1
    assert report["v4_claims"] == 0
    assert _v4_sources(exp) == []


def test_apply_replays_split_repoint():
    source = _seed_entity("Zorptangle")
    exp = _seed_experience(status="complete")
    _seed_claim(exp, source, V3)
    split = split_claims(source, exp, into={"canonical_name": "Qwxplorb Target"})
    target = split["target_entity_id"]
    pending = _scalar(
        "select count(*) from brain.disambiguations where status = 'pending'"
    )

    report = _reprocess(
        exp, [_cached("Vorptangle", "person", "Qwxplorb Holdings", "concept")]
    )

    assert report["status"] == "applied"
    [(claim_id, _)] = _v4_sources(exp)
    assert (
        _scalar(
            "select subject_id::text from brain.claims where id=%s::uuid", [claim_id]
        )
        == target
    )
    assert (
        _scalar("select count(*) from brain.disambiguations where status = 'pending'")
        == pending
    )
    assert report["counters"]["provisional_binds_queued"] == 0


def test_apply_cutover_semantics():
    _seed_entity("Jon Zorptangle")
    exp = _seed_experience(status="complete")
    other = _seed_experience(status="complete")
    seeded = _seed_experience(status="complete")
    person = _seed_entity("Qwxplorb Ninefold")
    org = _seed_entity("Qwxplorb Holdings", kind="org")
    _seed_mention(exp, person, "Qwxplorb Ninefold")
    _seed_mention(exp, org, "Qwxplorb Holdings")
    matching = _seed_claim(exp, person, V3, object_entity_id=org)
    dropped = _seed_claim(
        exp, person, V3, predicate="lives_in", object_literal="Qwxplorb Flats"
    )
    shared = _seed_claim(
        exp, person, V3, predicate="likes", object_literal="Qwxplorb Tea"
    )
    _add_source(shared, other, V3)
    kept = _seed_claim(
        exp, person, V3, predicate="knows", object_literal="Qwxplorb Keeper"
    )
    untouched = _seed_claim(seeded, person, "seed:week-in-the-life")
    counts = _brain_counts(exp)
    entities_before = _entity_snapshot()

    report = _reprocess(
        exp,
        [
            _cached("Qwxplorb Ninefold", "person", "Qwxplorb Holdings", "org"),
            _cached("John Zorptangle", "person", "Qwxplorb Gadgetry", "concept"),
        ],
        keep_claim_ids=frozenset({kept}),
    )

    assert report["status"] == "applied"
    assert sorted(report["retracted_claim_ids"]) == sorted([matching, dropped])
    for claim_id in (matching, dropped):
        assert _polarity(claim_id) == "retracted"
        assert len(_events(claim_id)) == 1
    v4 = _v4_sources(exp)
    assert len(v4) == 2
    assert {stamp for _, stamp in v4} == {CONSOLIDATION_EXTRACTED_BY}
    assert _polarity(untouched) == "asserted"
    assert _events(untouched) == []
    assert _polarity(shared) == "asserted"
    assert [c["predicate"] for c in report["shared"]] == ["likes"]
    assert _polarity(kept) == "asserted"
    assert [c["object"] for c in report["kept"]] == ["Qwxplorb Holdings"]
    assert [c["subject"] for c in report["new"]] == ["Jon Zorptangle"]
    assert len(report["new"]) == 1
    assert report["new"][0]["claim_id"] in {claim_id for claim_id, _ in v4}
    assert [c["claim_id"] for c in report["kept"]] == [matching]
    assert [c["claim_id"] for c in report["dropped"]] == [dropped]
    assert [c["claim_id"] for c in report["shared"]] == [shared]

    before, after, reason = _manifest(exp)
    assert reason == "v4 reprocess manifest (#131)"
    assert sorted(before["older_claim_ids"]) == sorted(
        [matching, dropped, shared, kept]
    )
    assert sorted(after["v4_claim_ids"]) == sorted(c for c, _ in v4)
    assert sorted(after["retracted_claim_ids"]) == sorted([matching, dropped])
    assert after["kept_claim_ids"] == [kept]
    assert after["disambiguation_tokens"] == []

    after_counts = _brain_counts(exp)
    assert after_counts["status"] == "complete"
    assert after_counts["claims"] >= counts["claims"]
    assert after_counts["claim_sources"] >= counts["claim_sources"]

    entities_after = _entity_snapshot()
    assert {k: entities_after[k] for k in entities_before} == entities_before
    created = set(entities_after) - set(entities_before)
    assert created
    assert created == set(after["entities_created"])
    assert created == set(report["entities_created"])


def test_apply_is_atomic_when_retract_fails(monkeypatch, caplog):
    exp = _seed_experience(status="complete")
    person = _seed_entity("Qwxplorb Ninefold")
    _seed_mention(exp, person, "Qwxplorb Ninefold")
    older = _seed_claim(
        exp, person, V3, predicate="lives_in", object_literal="Qwxplorb Flats"
    )

    def explode(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(
        reprocess_module, "_retract_claims_on_cursor", explode, raising=True
    )

    with caplog.at_level("WARNING", logger="openbrain.brain.reprocess"):
        report = _reprocess(
            exp,
            [_cached("Qwxplorb Ninefold", "person", "Qwxplorb Holdings", "concept")],
        )

    assert report["status"] == "skipped"
    assert report["reason"] == "write failed: RuntimeError"
    assert [r.getMessage() for r in caplog.records] == [
        f"reprocess: {exp} write failed (RuntimeError)"
    ]
    assert _v4_sources(exp) == []
    assert _polarity(older) == "asserted"
    assert _events(exp) == []


def test_content_changed_under_lock_skips():
    exp = _seed_experience(status="complete")
    older = _seed_claim(exp, _seed_entity("Qwxplorb Ninefold"), V3)
    record = _record(exp, [])
    with connection.cursor() as cur:
        cur.execute(
            "update brain.experiences set content = 'edited' where id=%s::uuid", [exp]
        )
    counts = _brain_counts(exp)

    report = _run_checked(exp, record=record)

    assert report["status"] == "skipped"
    assert report["reason"] == "content changed"
    assert _brain_counts(exp) == counts
    assert _polarity(older) == "asserted"


@pytest.mark.parametrize("state", ["pending", "superseded", "deleted"])
def test_not_eligible_under_lock_skips(state):
    exp = _seed_experience(status="pending" if state == "pending" else "complete")
    if state == "superseded":
        _supersede(exp, _seed_experience(status="complete"))
    elif state == "deleted":
        with connection.cursor() as cur:
            cur.execute(
                "update brain.experiences set deleted_at = now() where id=%s::uuid",
                [exp],
            )
    counts = _brain_counts(exp)

    report = _reprocess(exp, [])

    assert report["status"] == "skipped"
    assert report["reason"] == "not eligible"
    assert _brain_counts(exp) == counts


def test_apply_zero_v4_claims_retracts_and_flags():
    exp = _seed_experience(status="complete")
    older = _seed_claim(exp, _seed_entity("Qwxplorb Ninefold"), V3)

    report = _reprocess(exp, [])

    assert report["status"] == "applied"
    assert report["v4_claims"] == 0
    assert report["retracted_claim_ids"] == [older]
    assert _polarity(older) == "retracted"
    _, after, _ = _manifest(exp)
    assert after["v4_claim_ids"] == []
    assert after["retracted_claim_ids"] == [older]


def test_retract_claims_on_cursor_skips_already_retracted():
    exp = _seed_experience(status="complete")
    subject = _seed_entity("Qwxplorb Ninefold")
    asserted = _seed_claim(exp, subject, V3, predicate="works_at")
    denied = _seed_claim(exp, subject, V3, predicate="likes", polarity="denied")
    retracted = _seed_claim(exp, subject, V3, predicate="knows", polarity="retracted")

    with connection.cursor() as cur:
        changed = _retract_claims_on_cursor(
            cur, [asserted, denied, retracted], reason="r", created_by=CREATED_BY
        )

    assert sorted(changed) == sorted([asserted, denied])
    assert _polarity(denied) == "retracted"
    assert _events(retracted) == []
    [(_, before, after, reason)] = _events(denied)
    before = json.loads(before) if isinstance(before, str) else before
    assert before == {"polarity": "denied"}
    assert reason == "r"


def test_older_stamps_widen_the_cutover():
    exp = _seed_experience(status="complete")
    subject = _seed_entity("Qwxplorb Ninefold")
    migrated = _seed_claim(exp, subject, MIGRATION_STAMP, predicate="works_at")
    seeded = _seed_claim(exp, subject, "seed:week-in-the-life", predicate="likes")

    report = _reprocess(exp, [], dry_run=True)
    assert report["retracted_claim_ids"] == []
    assert report["dropped"] == []

    report = _reprocess(exp, [], older_stamps=frozenset({MIGRATION_STAMP}))

    assert report["retracted_claim_ids"] == [migrated]
    assert _polarity(migrated) == "retracted"
    assert _polarity(seeded) == "asserted"
    before, _, _ = _manifest(exp)
    assert before["older_claim_ids"] == [migrated]


def test_keep_flag_claim_reported_kept_by_flag_not_dropped():
    exp = _seed_experience(status="complete")
    person = _seed_entity("Qwxplorb Ninefold")
    flagged = _seed_claim(
        exp, person, V3, predicate="knows", object_literal="Qwxplorb Keeper"
    )

    report = _reprocess(exp, [], keep_claim_ids=frozenset({flagged}))

    assert _polarity(flagged) == "asserted"
    assert report["dropped"] == []
    assert [c["object"] for c in report["kept_by_flag"]] == ["Qwxplorb Keeper"]
    assert [c["claim_id"] for c in report["kept_by_flag"]] == [flagged]


def test_shared_claim_reported_as_shared_even_when_matching():
    exp = _seed_experience(status="complete")
    other = _seed_experience(status="complete")
    person = _seed_entity("Qwxplorb Ninefold")
    org = _seed_entity("Qwxplorb Holdings", kind="org")
    _seed_mention(exp, person, "Qwxplorb Ninefold")
    _seed_mention(exp, org, "Qwxplorb Holdings")
    shared = _seed_claim(exp, person, V3, object_entity_id=org)
    _add_source(shared, other, V3)

    report = _reprocess(
        exp, [_cached("Qwxplorb Ninefold", "person", "Qwxplorb Holdings", "org")]
    )

    assert [c["object"] for c in report["shared"]] == ["Qwxplorb Holdings"]
    assert [c["claim_id"] for c in report["shared"]] == [shared]
    assert report["kept"] == []
    assert _polarity(shared) == "asserted"
    assert len(_v4_sources(exp)) == 1


def test_extraction_error_record_skips_without_writes():
    exp = _seed_experience(status="complete")
    older = _seed_claim(exp, _seed_entity("Qwxplorb Ninefold"), V3)
    content = _scalar("select content from brain.experiences where id=%s::uuid", [exp])
    record = extraction_record(exp, content, error="TimeoutError")
    counts = _brain_counts(exp)

    report = _run_checked(exp, record=record)

    assert report["status"] == "skipped"
    assert report["reason"] == "extraction error"
    assert _brain_counts(exp) == counts
    assert _polarity(older) == "asserted"


def _set_content(experience_id, content):
    with connection.cursor() as cur:
        cur.execute(
            "update brain.experiences set content = %s where id=%s::uuid",
            [content, experience_id],
        )


def _review_keep_all(content):
    return _keep_all


def _run(tmp_path, cache, *, dry_run=False, review=_review_keep_all, **kwargs):
    report_path = tmp_path / ("dry.jsonl" if dry_run else "apply.jsonl")
    summary = run_reprocess(
        cache=cache,
        review=review,
        run_id=RUN_ID,
        dry_run=dry_run,
        report_path=report_path,
        **kwargs,
    )
    lines = [json.loads(line) for line in report_path.read_text().splitlines()]
    assert lines[-1] == {"summary": summary}
    return summary, {e["experience_id"]: e for e in lines[:-1]}


def _cache(*records):
    return {r["experience_id"]: r for r in records}


def test_no_llm_call_outside_extract_to(tmp_path, monkeypatch):
    calls = []

    def stub(*args, **kwargs):
        calls.append(args)
        raise RuntimeError("no LLM in replay")

    monkeypatch.setattr("openbrain.brain.extraction.claims.call_openrouter_json", stub)
    a = _older_experience(captured_at="2001-01-01T00:00:00Z")
    b = _older_experience(captured_at="2001-01-02T00:00:00Z")
    cache = _cache(
        _record(
            a, [_cached("Qwxplorb Ninefold", "person", "Qwxplorb Gadgetry", "concept")]
        ),
        _record(b, []),
    )

    _, dry = _run(tmp_path, cache, dry_run=True, ids=[a, b])
    _, applied = _run(tmp_path, cache, ids=[a, b])

    assert {e["status"] for e in dry.values()} == {"previewed"}
    assert set(dry) == {a, b}
    assert {e["status"] for e in applied.values()} == {"applied"}
    assert set(applied) == {a, b}
    assert calls == []


def test_writer_failure_isolated_to_one_experience(tmp_path, monkeypatch, caplog):
    first = _older_experience(captured_at="2001-01-01T00:00:00Z")
    second = _older_experience(captured_at="2001-01-02T00:00:00Z")
    first_older = _scalar(
        "select claim_id::text from brain.claim_sources where experience_id=%s::uuid",
        [first],
    )
    real_writer = reprocess_module.write_claim_for_experience

    def writer(cursor, experience_id, *args, **kwargs):
        if experience_id == first:
            raise RuntimeError("boom")
        return real_writer(cursor, experience_id, *args, **kwargs)

    monkeypatch.setattr(reprocess_module, "write_claim_for_experience", writer)
    claim = _cached("Qwxplorb Ninefold", "person", "Qwxplorb Gadgetry", "concept")
    counts = _brain_counts(first)

    with caplog.at_level("WARNING", logger="openbrain.brain.reprocess"):
        summary, report = _run(
            tmp_path,
            _cache(_record(first, [claim]), _record(second, [claim])),
            ids=[first, second],
        )

    assert report[first]["status"] == "skipped"
    assert report[first]["reason"] == "write failed: RuntimeError"
    assert report[second]["status"] == "applied"
    assert _v4_sources(first) == []
    assert _events(first) == []
    assert len(_v4_sources(second)) == 1
    assert _brain_counts(first)["status"] == counts["status"]
    assert _polarity(first_older) == "asserted"
    assert summary["statuses"] == {"applied": 1, "skipped": 1}
    assert summary["skip_reasons"] == {"write failed: RuntimeError": 1}
    assert [r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == [
        f"reprocess: {first} write failed (RuntimeError)"
    ]


def test_review_failure_skips_one_experience(tmp_path):
    bad = _older_experience(captured_at="2001-01-01T00:00:00Z")
    good = _older_experience(captured_at="2001-01-02T00:00:00Z")
    _set_content(bad, "reprocess review explodes")
    _set_content(good, "reprocess review fine")
    older = _scalar(
        "select claim_id::text from brain.claim_sources where experience_id=%s::uuid",
        [bad],
    )

    def review(content):
        if content == "reprocess review explodes":
            raise OSError("model missing")
        return _keep_all

    summary, report = _run(
        tmp_path,
        _cache(_record(bad, []), _record(good, [])),
        review=review,
        ids=[bad, good],
    )

    assert report[bad]["status"] == "skipped"
    assert report[bad]["reason"] == "review failed"
    assert _v4_sources(bad) == []
    assert _polarity(older) == "asserted"
    assert _events(bad) == []
    assert report[good]["status"] == "applied"
    assert summary["skip_reasons"] == {"review failed": 1}


def test_pre_transaction_checks_skip(tmp_path):
    missing = _older_experience(captured_at="2001-01-01T00:00:00Z")
    changed = _older_experience(captured_at="2001-01-02T00:00:00Z")
    prompt = _older_experience(captured_at="2001-01-03T00:00:00Z")
    changed_record = _record(changed, [])
    _set_content(changed, "reprocess edited in place")
    prompt_record = {**_record(prompt, []), "prompt_sha256": "stale"}

    summary, report = _run(
        tmp_path, _cache(changed_record, prompt_record), ids=[missing, changed, prompt]
    )

    assert report[missing]["reason"] == "no cached extraction"
    assert report[changed]["reason"] == "content changed"
    assert report[prompt]["reason"] == "prompt changed"
    assert {e["status"] for e in report.values()} == {"skipped"}
    assert all(_events(x) == [] for x in (missing, changed, prompt))
    assert summary["skip_reasons"] == {
        "no cached extraction": 1,
        "content changed": 1,
        "prompt changed": 1,
    }


def test_error_record_skips_without_retract(tmp_path):
    exp = _older_experience()
    older = _scalar(
        "select claim_id::text from brain.claim_sources where experience_id=%s::uuid",
        [exp],
    )
    content = _scalar("select content from brain.experiences where id=%s::uuid", [exp])

    _, report = _run(
        tmp_path,
        _cache(extraction_record(exp, content, error="TimeoutError: slow")),
        ids=[exp],
    )

    assert report[exp]["status"] == "skipped"
    assert report[exp]["reason"] == "extraction error"
    assert _polarity(older) == "asserted"
    assert _events(exp) == []


def test_second_default_run_selects_only_prior_skips(tmp_path):
    applied = _older_experience(captured_at="2001-01-01T00:00:00Z")
    zero = _seed_experience(status="complete", captured_at="2001-01-02T00:00:00Z")
    uncached = _older_experience(captured_at="2001-01-03T00:00:00Z")
    review_fails = _older_experience(captured_at="2001-01-04T00:00:00Z")
    _set_content(review_fails, "reprocess review explodes")

    def review(content):
        if content == "reprocess review explodes":
            raise OSError("model missing")
        return _keep_all

    cache = _cache(
        _record(
            applied,
            [_cached("Qwxplorb Ninefold", "person", "Qwxplorb Gadgetry", "concept")],
        ),
        _record(zero, []),
        _record(review_fails, []),
    )

    _, first = _run(tmp_path, cache, review=review)

    assert first[applied]["status"] == "applied"
    assert first[zero]["status"] == "applied"
    assert first[uncached]["reason"] == "no cached extraction"
    assert first[review_fails]["reason"] == "review failed"
    seeded = {applied, zero, uncached, review_fails}
    assert seeded & set(_selected()) == {uncached, review_fails}

    _, second = _run(tmp_path, cache, review=review)

    assert seeded & set(second) == {uncached, review_fails}


def test_summary_totals_and_shared(tmp_path):
    exp = _seed_experience(status="complete", captured_at="2001-01-01T00:00:00Z")
    other = _seed_experience(status="complete")
    person = _seed_entity("Qwxplorb Ninefold")
    dropped = _seed_claim(
        exp, person, V3, predicate="lives_in", object_literal="Qwxplorb Flats"
    )
    shared = _seed_claim(
        exp, person, V3, predicate="likes", object_literal="Qwxplorb Tea"
    )
    _add_source(shared, other, V3)
    zero = _older_experience(captured_at="2001-01-02T00:00:00Z")
    cache = _cache(
        _record(
            exp,
            [_cached("Qwxplorb Gadgetfolk", "person", "Qwxplorb Gadgetry", "concept")],
        ),
        _record(zero, []),
    )

    summary, report = _run(tmp_path, cache, dry_run=True, ids=[exp, zero])

    assert summary["run_id"] == RUN_ID
    assert summary["dry_run"] is True
    assert summary["statuses"] == {"previewed": 2}
    assert summary["skip_reasons"] == {}
    assert summary["v4_claims"] == 1
    assert summary["retracted"] == 2
    assert summary["counters"]["claims_inserted"] == sum(
        e["counters"]["claims_inserted"] for e in report.values()
    )
    assert summary["shared"] == [
        {"experience_id": exp, "claim": report[exp]["shared"][0]}
    ]
    assert report[exp]["shared"][0]["predicate"] == "likes"
    assert dropped in report[exp]["retracted_claim_ids"]
    for key in (
        "excluded_not_complete",
        "excluded_has_v4",
        "excluded_other_stamp",
        "excluded_has_manifest",
    ):
        assert key in summary


def test_exclusion_counts_partition_live_experiences():
    selected = _older_experience()
    zero = _seed_experience(status="complete")
    failed = _older_experience(status="failed")
    pending = _older_experience(status="pending")
    in_progress = _older_experience(status="in_progress")
    v4 = _older_experience()
    _seed_claim(v4, _seed_entity("Qwxplorb Ninefold"), CONSOLIDATION_EXTRACTED_BY)
    seeded = _seed_experience(status="complete")
    _seed_claim(seeded, _seed_entity("Qwxplorb Ninefold"), "seed:week-in-the-life")
    migrated = _seed_experience(status="complete")
    _seed_claim(migrated, _seed_entity("Qwxplorb Ninefold"), MIGRATION_STAMP)
    unstamped = _seed_experience(status="complete")
    _seed_claim(unstamped, _seed_entity("Qwxplorb Ninefold"), None)
    manifest = _older_experience()
    _seed_claim(manifest, _seed_entity("Qwxplorb Ninefold"), CONSOLIDATION_EXTRACTED_BY)
    _write_manifest(manifest)
    superseded = _older_experience()
    _supersede(superseded, zero)
    ids = [
        selected, zero, failed, pending, in_progress, v4, seeded, migrated,
        unstamped, manifest, superseded,
    ]  # fmt: skip

    with connection.cursor() as cur:
        counts = exclusion_counts(cur, ids=ids)
        widened = exclusion_counts(
            cur, ids=ids, older_stamps=frozenset({MIGRATION_STAMP})
        )

    assert counts == {
        "excluded_not_complete": {"failed": 1, "pending": 1, "in_progress": 1},
        "excluded_has_manifest": 1,
        "excluded_has_v4": 1,
        "excluded_other_stamp": 3,
    }
    assert widened["excluded_other_stamp"] == 2
    for stamps, result in ((frozenset(), counts), ({MIGRATION_STAMP}, widened)):
        chosen = set(_selected(older_stamps=frozenset(stamps))) & set(ids)
        excluded = sum(result["excluded_not_complete"].values()) + sum(
            v for k, v in result.items() if k != "excluded_not_complete"
        )
        assert len(chosen) + excluded == len(ids) - 1


def _junk_ids(retracted, **kwargs):
    with connection.cursor() as cur:
        return [j["entity_id"] for j in junk_candidates(cur, retracted, **kwargs)]


def test_junk_candidates_excludes_entities_with_mentions():
    exp = _seed_experience(status="complete")
    lonely = _seed_entity("Qwxplorb Lonely")
    mentioned = _seed_entity("Qwxplorb Mentioned")
    member_mentioned = _seed_entity("Qwxplorb Grouped")
    member = _seed_entity("Qwxplorb Grouped Alias")
    merge_entities(member, member_mentioned, reason="itest")
    _seed_mention(exp, member, "Qwxplorb Grouped Alias")
    still_claimed = _seed_entity("Qwxplorb Claimed")
    obj = _seed_entity("Qwxplorb Lonely Org", kind="org")
    _seed_mention(exp, mentioned, "Qwxplorb Mentioned")
    retracted = [
        _seed_claim(exp, lonely, V3, polarity="retracted", object_entity_id=obj),
        _seed_claim(exp, mentioned, V3, polarity="retracted"),
        _seed_claim(exp, member_mentioned, V3, polarity="retracted"),
        _seed_claim(exp, still_claimed, V3, polarity="retracted"),
    ]
    _seed_claim(exp, still_claimed, V3, predicate="likes")

    with connection.cursor() as cur:
        junk = junk_candidates(cur, retracted)

    assert sorted(j["entity_id"] for j in junk) == sorted([lonely, obj])
    assert {j["canonical_name"]: j["kind"] for j in junk} == {
        "Qwxplorb Lonely": "person",
        "Qwxplorb Lonely Org": "org",
    }


def test_junk_candidates_treats_listed_ids_as_retracted():
    exp = _seed_experience(status="complete")
    subject = _seed_entity("Qwxplorb Lonely")
    claim = _seed_claim(exp, subject, V3)

    assert _junk_ids([claim]) == [subject]
    assert _junk_ids([claim], keep_entity_ids={subject}) == []


def test_junk_candidates_maps_merged_subject_to_survivor():
    exp = _seed_experience(status="complete")
    loser = _seed_entity("Qwxplorb Loser")
    winner = _seed_entity("Qwxplorb Winner")
    claim = _seed_claim(exp, loser, V3, polarity="retracted")
    merge_entities(loser, winner, reason="itest")

    assert _junk_ids([claim]) == [winner]


def test_dry_run_junk_list_matches_apply(tmp_path):
    exp = _seed_experience(status="complete")
    reemitted = _seed_entity("Qwxplorb Reemitted")
    dropped = _seed_entity("Qwxplorb Dropped")
    _seed_claim(exp, reemitted, V3, object_literal="Qwxplorb Gadgetry")
    _seed_claim(exp, dropped, V3, object_literal="Qwxplorb Gadgetry")
    cache = _cache(
        _record(
            exp,
            [_cached("Qwxplorb Reemitted", "person", "Qwxplorb Gadgetry", "concept")],
        )
    )

    dry, _ = _run(tmp_path, cache, dry_run=True, ids=[exp])
    applied, _ = _run(tmp_path, cache, ids=[exp])

    assert [j["entity_id"] for j in dry["junk_candidates"]] == [dropped]
    assert applied["junk_candidates"] == dry["junk_candidates"]


def test_extract_to_file_skips_cached_ids(tmp_path):
    good = _seed_experience(status="complete", captured_at="2001-01-01T00:00:00Z")
    stale = _seed_experience(status="complete")
    errored = _seed_experience(status="complete")
    fresh = _seed_experience(status="complete")
    failing = _seed_experience(status="complete")
    _set_content(failing, "reprocess extractor explodes")
    path = tmp_path / "extractions.jsonl"
    with path.open("w") as fh:
        for record in (
            _record(good, []),
            _record(stale, []),
            extraction_record(errored, "reprocess hook seed", error="TimeoutError: x"),
        ):
            fh.write(json.dumps(record) + "\n")
    _set_content(stale, "reprocess stale content")
    calls = []

    def extract(*, experience_id, content, captured_at):
        calls.append(experience_id)
        assert captured_at is not None
        if content == "reprocess extractor explodes":
            raise TimeoutError("slow")
        return {
            "claims": [_cached("Qwxplorb Ninefold", "person", "Qwxplorb X", "concept")]
        }

    missing = str(uuid.uuid4())
    result = extract_to_file(
        [good, stale, missing, errored, fresh, failing], path, extract=extract
    )

    assert result == {"extracted": 3, "errors": 1, "skipped_cached": 1, "missing": 1}
    assert calls == [stale, errored, fresh, failing]
    cache = load_cache(path)
    assert cache[failing]["error"] == "TimeoutError: slow"
    assert cache[fresh]["claims"][0]["subject"] == "Qwxplorb Ninefold"
    assert cache[stale]["content_sha256"] == reprocess_module.content_sha256(
        "reprocess stale content"
    )
    assert len(path.read_text().splitlines()) == 7

    calls.clear()
    again = extract_to_file([good, stale, errored, fresh], path, extract=extract)
    assert again == {"extracted": 0, "errors": 0, "skipped_cached": 4, "missing": 0}
    assert calls == []


def test_progress_log_carries_ids_and_status_only(tmp_path, caplog, monkeypatch):
    good = _older_experience(captured_at="2001-01-01T00:00:00Z")
    bad = _older_experience(captured_at="2001-01-02T00:00:00Z")
    broken = _older_experience(captured_at="2001-01-03T00:00:00Z")
    _set_content(bad, "reprocess review explodes")
    _set_content(broken, "reprocess writer explodes")
    real_writer = reprocess_module.write_claim_for_experience

    def writer(cursor, experience_id, *args, **kwargs):
        if experience_id == broken:
            raise RuntimeError("Qwxplorb secret row")
        return real_writer(cursor, experience_id, *args, **kwargs)

    monkeypatch.setattr(reprocess_module, "write_claim_for_experience", writer)

    def review(content):
        if content == "reprocess review explodes":
            raise OSError("Qwxplorb secret path")
        return _keep_all

    cache = _cache(
        _record(
            good,
            [_cached("Qwxplorb Privatus", "person", "Qwxplorb Hushed", "concept")],
        ),
        _record(bad, []),
        _record(
            broken,
            [_cached("Qwxplorb Privatus", "person", "Qwxplorb Hushed", "concept")],
        ),
    )

    with caplog.at_level("INFO", logger="openbrain.brain.reprocess"):
        _run(tmp_path, cache, review=review, ids=[good, bad, broken])

    records = [r for r in caplog.records if r.name == "openbrain.brain.reprocess"]
    info = [r.getMessage() for r in records if r.levelname == "INFO"]
    warnings = [r.getMessage() for r in records if r.levelname == "WARNING"]
    assert len(info) == 3
    assert good in info[0] and "applied" in info[0]
    assert bad in info[1] and "skipped (review failed)" in info[1]
    assert broken in info[2] and "skipped (write failed: RuntimeError)" in info[2]
    assert warnings == [
        f"reprocess: {bad} review failed (OSError)",
        f"reprocess: {broken} write failed (RuntimeError)",
    ]
    for message in info + warnings:
        assert "Qwxplorb" not in message


def test_extract_to_file_records_malformed_return_and_continues(tmp_path):
    malformed = _seed_experience(status="complete")
    _set_content(malformed, "reprocess extractor malformed")
    after = _seed_experience(status="complete")
    path = tmp_path / "extractions.jsonl"

    def extract(*, experience_id, content, captured_at):
        if content == "reprocess extractor malformed":
            return {}
        return {"claims": []}

    result = extract_to_file([malformed, after], path, extract=extract)

    assert result == {"extracted": 1, "errors": 1, "skipped_cached": 0, "missing": 0}
    cache = load_cache(path)
    assert cache[malformed]["error"] == "KeyError: 'claims'"
    assert cache[after]["claims"] == []
