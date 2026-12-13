# ABOUTME: Integration tests for the live-entity predicate (#128 S1): a retired entity is hidden
# ABOUTME: from lookups, traversal, claim listings and the review queue. Retire is set by hand here.
import json
import uuid

import pytest
from django.db import connection

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("brain_write_txn")]

_VEC = "[" + ",".join(["0.03"] * 1536) + "]"


def _id():
    return str(uuid.uuid4())


def _one(sql, params=()):
    with connection.cursor() as cur:
        cur.execute(sql, params)
        row = cur.fetchone()
        return row[0] if row else None


def _all(sql, params=()):
    with connection.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def _entity(name=None, kind="person", aliases=()):
    eid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.entities (id, kind, canonical_name, aliases) "
            "values (%s::uuid, %s::brain.entity_kind, %s, %s)",
            [eid, kind, name or f"itest-{eid[:8]}", list(aliases)],
        )
    return eid


def _retire(eid):
    with connection.cursor() as cur:
        cur.execute(
            "update brain.entities set retired_at = now() where id = %s::uuid", [eid]
        )


def _unretire(eid):
    with connection.cursor() as cur:
        cur.execute(
            "update brain.entities set retired_at = null where id = %s::uuid", [eid]
        )


def _merge(loser, winner):
    with connection.cursor() as cur:
        cur.execute(
            "update brain.entities set merged_into = %s::uuid where id = %s::uuid",
            [winner, loser],
        )


def _note(content="a retired-entity source note", owner="itest"):
    eid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.experiences (id, content, embedding, owner, visibility, source_kind) "
            "values (%s::uuid, %s, %s::vector, %s, 'private', 'manual')",
            [eid, content, _VEC, owner],
        )
    return eid


def _mention(note, entity, surface, field="people"):
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.mentions (experience_id, entity_id, surface_form, field) "
            "values (%s::uuid, %s::uuid, %s, %s)",
            [note, entity, surface, field],
        )


def _claim(subject, obj=None, *, predicate="works_at", confidence=0.9, literal=None):
    cid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.claims (id, subject_id, predicate, object_entity_id, "
            "object_literal, confidence) values (%s::uuid, %s::uuid, %s, %s::uuid, %s, %s)",
            [cid, subject, predicate, obj, literal, confidence],
        )
    return cid


def _source(claim, note, kind="verbatim"):
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.claim_sources (claim_id, experience_id, support_kind) "
            "values (%s::uuid, %s::uuid, %s::brain.support_kind)",
            [claim, note, kind],
        )


# --- S1-AC1: schema --------------------------------------------------------------


def test_entities_carry_nullable_retire_columns():
    cols = dict(
        _all(
            "select column_name, is_nullable from information_schema.columns "
            "where table_schema='brain' and table_name='entities' "
            "and column_name in ('retired_at','retired_reason')"
        )
    )
    assert cols == {"retired_at": "YES", "retired_reason": "YES"}


def test_entity_is_live_exists_and_is_not_strict():
    # A strict SQL function is only inlined when its body is strict; `is null` is not.
    assert (
        _one(
            "select proisstrict from pg_proc p join pg_namespace n on n.oid = p.pronamespace "
            "where n.nspname='brain' and p.proname='entity_is_live'"
        )
        is False
    )


def test_kind_index_is_rebuilt_on_the_live_predicate():
    idx = dict(
        _all(
            "select indexname, indexdef from pg_indexes where schemaname='brain' "
            "and indexname in ('entities_kind_idx','entities_kind_live_idx')"
        )
    )
    assert "entities_kind_idx" not in idx
    assert (
        "(merged_into IS NULL) AND (retired_at IS NULL)"
        in idx["entities_kind_live_idx"]
    )


def test_ledger_records_the_retire_migration():
    # By name: the id may be renumbered if another migration lands first (#83).
    assert (
        _one("select count(*) from brain.schema_migrations where name='retire-entity'")
        == 1
    )


# --- S1-AC2: the rebuilt partial index survives entity_is_live -------------------


def _plan_nodes(plan):
    yield plan
    for child in plan.get("Plans", []):
        yield from _plan_nodes(child)


def test_resolver_plan_uses_the_live_kind_index_with_entity_is_live_inlined():
    # The plain call on purpose: the service wrapper's `with ordinality` plans as an
    # opaque Function Scan and would show nothing about the index.
    with connection.cursor() as cur:
        cur.execute("set local enable_seqscan = off")
        cur.execute(
            "explain (format json) select * from brain.resolve_entity("
            "'Grace', null, 'person', 5)"
        )
        raw = cur.fetchone()[0]
    plan = (json.loads(raw) if isinstance(raw, str) else raw)[0]["Plan"]
    nodes = list(_plan_nodes(plan))
    on_live_idx = [n for n in nodes if n.get("Index Name") == "entities_kind_live_idx"]
    assert len(on_live_idx) >= 2
    for n in nodes:
        for key in ("Filter", "Index Cond"):
            assert "entity_is_live" not in n.get(key, "")


def _resolver_ids(name):
    return {
        r[0]
        for r in _all(
            "select entity_id::text from brain.resolve_entity(%s, null::vector, "
            "'person'::brain.entity_kind, 20)",
            [name],
        )
    }


def test_resolver_returns_a_member_lookup_only_while_unretired():
    name = f"Zephyrine Quorvath {uuid.uuid4().hex[:6]}"
    eid = _entity(name)
    assert eid in _resolver_ids(name)
    _retire(eid)
    assert eid not in _resolver_ids(name)


# --- S1-AC8: summary_cache --------------------------------------------------------


def _summary():
    with connection.cursor() as cur:
        cur.execute("refresh materialized view brain.summary_cache")
    return _all("select entity_count, claim_count from brain.summary_cache")[0]


def test_summary_cache_drops_a_retired_entity_and_its_claims():
    r, a, b = _entity(), _entity(), _entity()
    _claim(r, a)
    _claim(b, r)
    _claim(a, b)  # stays visible
    ents, claims = _summary()
    _retire(r)
    assert _summary() == (ents - 1, claims - 2)


# --- S1-AC5: claim listings -------------------------------------------------------


def test_entity_page_hides_claims_with_a_retired_counterparty():
    from openbrain.brain.services.reads import get_entity_detail

    a, r = _entity(), _entity()
    cid = _claim(a, r)

    def as_subject():
        detail = get_entity_detail("itest", a, 50, 0)
        return {c["claim_id"] for c in detail["claims_as_subject"]}

    assert cid in as_subject()
    _retire(r)
    assert cid not in as_subject()
    _unretire(r)
    assert cid in as_subject()


def test_low_confidence_and_contradiction_queues_hide_retired_endpoints():
    from openbrain.brain.services.mcp_reads import pending_reviews
    from openbrain.brain.services.reviews import review_queue

    a, r = _entity(), _entity()
    low = _claim(a, r, confidence=0.2)
    _source(low, _note(), kind="inferred")
    newer = _claim(a, r)
    old = _claim(r, a)
    with connection.cursor() as cur:
        cur.execute(
            "update brain.claims set superseded_by = %s::uuid where id = %s::uuid",
            [newer, old],
        )

    def listed():
        q = review_queue("all")
        return (
            {c["claim_id"] for c in q["low_confidence_claims"]},
            {c["claim_id"] for c in q["contradictions"]},
        )

    lows, contras = listed()
    assert low in lows and old in contras
    _retire(r)
    lows, contras = listed()
    assert low not in lows and old not in contras
    counts = pending_reviews()
    q = review_queue("all")
    assert counts["low_confidence_claims"] == len(q["low_confidence_claims"])
    assert counts["contradictions"] == len(q["contradictions"])


# --- S1-AC6: mention clouds -------------------------------------------------------


def test_feed_and_recently_active_leave_a_retired_entity_out():
    from openbrain.brain.services.feed import get_recent_feed
    from openbrain.brain.services.reads import recently_active_entities

    note = _note()
    eid = _entity()
    _mention(note, eid, "Someone")

    def feed_ids():
        items = get_recent_feed("itest", 50, 0)["experiences"]
        row = next(i for i in items if i["id"] == note)
        return {e["id"] for e in row["entities"]}

    def active_ids():
        return {r["id"] for r in recently_active_entities("itest", limit=1000)}

    assert eid in feed_ids() and eid in active_ids()
    _retire(eid)
    assert eid not in feed_ids() and eid not in active_ids()


# --- S1-AC7: write targets and queue sides ----------------------------------------


def _embed(_text):
    return [0.03] * 1536


def test_capture_refuses_a_retired_participant_entity():
    from django.test import override_settings

    from openbrain.brain.services.captures import capture

    eid = _entity()
    _retire(eid)
    before = _one("select count(*) from brain.experiences")
    with override_settings(
        BRAIN_EMBED_FN="openbrain.brain.tests.integration.test_retired_entities._embed"
    ):
        with pytest.raises(ValueError, match="not found or merged or retired"):
            capture(
                content="x",
                owner="itest",
                account_id="household",
                participants=[{"name": "Ghost", "entity_id": eid}],
            )
    assert _one("select count(*) from brain.experiences") == before


def test_append_alias_refuses_a_retired_entity():
    from openbrain.brain.services.entities import append_alias

    eid = _entity(aliases=["Kept"])
    _retire(eid)
    assert append_alias(eid, "Ghost") is False
    assert _one("select aliases from brain.entities where id=%s::uuid", [eid]) == [
        "Kept"
    ]


def test_split_candidates_leave_a_retired_root_out():
    from openbrain.brain.services.reviews import _SPLIT_CANDIDATES_SQL

    hub = _entity()
    for _ in range(3):
        _claim(hub, _entity())

    def hubs():
        return {r[0] for r in _all(_SPLIT_CANDIDATES_SQL, [[], 3, 100000])}

    assert hub in hubs()
    _retire(hub)
    assert hub not in hubs()


def test_a_side_whose_only_claim_points_at_a_retired_entity_is_a_husk():
    from openbrain.brain.services.reviews import review_queue

    a, b, r = _entity("Husk Side A"), _entity("Husk Side B"), _entity()
    _mention(_note(), a, "Husk Side A")
    _claim(b, r)
    lo, hi = sorted([a, b])
    mid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.merge_candidates (id, entity_a, entity_b, similarity) "
            "values (%s::uuid, %s::uuid, %s::uuid, 0.8)",
            [mid, lo, hi],
        )
    assert mid in {
        m["id"] for m in review_queue("merge_candidates")["merge_candidates"]
    }
    _retire(r)
    assert mid not in {
        m["id"] for m in review_queue("merge_candidates")["merge_candidates"]
    }


# --- S1-AC9: batch jobs (dedup is tested through its command) -------------------


def test_forget_still_lists_a_retired_code_named_entity():
    # Behavior-preserving on purpose: passes with S1 reverted, fails only if forget
    # switches to LIVE_ENTITY_SQL. Forgetting is a hard delete that covers retire.
    from openbrain.brain.services.forget import code_name_entities

    eid = _entity(f"helper_fn_{uuid.uuid4().hex[:6]}.py", kind="concept")
    _retire(eid)
    assert eid in {r["entity_id"] for r in code_name_entities()}


# --- search: mention cloud and provenance -----------------------------------------


def test_search_hides_a_retired_mention_and_its_provenance_claims():
    from django.test import override_settings

    from openbrain.brain.services.mcp_reads import hybrid_search
    from openbrain.brain.services.reads import search_experiences

    marker = f"zzretiredsearch{uuid.uuid4().hex[:8]}"
    note = _note(content=f"talked with someone about {marker}")
    eid, other = _entity(), _entity()
    _mention(note, eid, "Someone")
    cid = _claim(other, eid)
    _source(cid, note)

    def found():
        hits = search_experiences("itest", marker, 5)
        mentioned = next(
            {e["id"] for e in h["mentioned_entities"]} for h in hits if h["id"] == note
        )
        prov = hybrid_search("itest", marker, limit=5, with_provenance=True)
        claims = next(
            {p["claim_id"] for p in h["provenance"]} for h in prov if h["id"] == note
        )
        return mentioned, claims

    with override_settings(
        BRAIN_EMBED_FN="openbrain.brain.tests.integration.test_retired_entities._embed"
    ):
        mentioned, claims = found()
        assert eid in mentioned and cid in claims
        _retire(eid)
        mentioned, claims = found()
        assert eid not in mentioned and cid not in claims
