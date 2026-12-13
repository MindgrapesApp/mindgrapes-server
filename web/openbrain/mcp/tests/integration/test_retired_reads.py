# ABOUTME: End-to-end MCP tests for #128 S1: a retired entity drops out of resolve_entity,
# ABOUTME: relationships_to, get_experience claims and review_queue. Retire is set by hand.
import json
import uuid

import pytest
from django.db import connection
from django.test import override_settings

from openbrain.brain.services.mcp_reads import pending_reviews

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("brain_write_txn")]

_VEC = "[" + ",".join(["0.03"] * 1536) + "]"


def _zero_embed(text):
    return [0.03] * 1536


def _id():
    return str(uuid.uuid4())


def _exec(sql, params=()):
    with connection.cursor() as cur:
        cur.execute(sql, params)


def _entity(name, kind="person"):
    eid = _id()
    _exec(
        "insert into brain.entities (id, kind, canonical_name) "
        "values (%s::uuid, %s::brain.entity_kind, %s)",
        [eid, kind, name],
    )
    return eid


def _set_retired(eid, retired):
    _exec(
        "update brain.entities set retired_at = case when %s then now() end "
        "where id = %s::uuid",
        [retired, eid],
    )


def _note():
    nid = _id()
    _exec(
        "insert into brain.experiences (id, content, embedding, owner, visibility, source_kind) "
        "values (%s::uuid, 'a retired-reads note', %s::vector, 'itest', 'private', 'manual')",
        [nid, _VEC],
    )
    return nid


def _mention(note, entity, surface):
    _exec(
        "insert into brain.mentions (experience_id, entity_id, surface_form, field) "
        "values (%s::uuid, %s::uuid, %s, 'people')",
        [note, entity, surface],
    )


def _claim(subject, obj, *, confidence=0.9, source=None, support="verbatim"):
    cid = _id()
    _exec(
        "insert into brain.claims (id, subject_id, predicate, object_entity_id, confidence) "
        "values (%s::uuid, %s::uuid, 'knows', %s::uuid, %s)",
        [cid, subject, obj, confidence],
    )
    if source:
        _exec(
            "insert into brain.claim_sources (claim_id, experience_id, support_kind) "
            "values (%s::uuid, %s::uuid, %s::brain.support_kind)",
            [cid, source, support],
        )
    return cid


@override_settings(
    BRAIN_EMBED_FN="openbrain.mcp.tests.integration.test_retired_reads._zero_embed"
)
def test_resolve_entity_leaves_a_retired_exact_match_out(call_tool):
    name = f"Quorvath Ellisandre {uuid.uuid4().hex[:6]}"
    eid = _entity(name)

    live = call_tool("resolve_entity", {"name": name, "kind": "person"})
    assert live["candidates"][0]["entity_id"] == eid

    _set_retired(eid, True)
    retired = call_tool("resolve_entity", {"name": name, "kind": "person"})
    assert eid not in {c["entity_id"] for c in retired["candidates"]}


def test_relationships_to_skips_a_retired_counterparty_and_seed(call_tool):
    a, r, b = (_entity(f"Walk {n} {_id()[:6]}") for n in "ARB")
    _claim(a, r)
    _claim(r, b)

    def related(seed):
        out = call_tool(
            "relationships_to", {"entity_id": seed, "max_hops": 2, "min_confidence": 0}
        )
        return {row["entity_id"] for row in out["related"]}

    assert {r, b} <= related(a)
    assert {a, b} <= related(r)

    _set_retired(r, True)
    assert related(a).isdisjoint({r, b})
    assert related(r) == set()


def test_get_experience_hides_a_claim_whose_object_is_retired(call_tool):
    note = _note()
    subject, obj = _entity(f"Sub {_id()[:6]}"), _entity(f"Obj {_id()[:6]}")
    cid = _claim(subject, obj, source=note)

    def sourced():
        out = call_tool("get_experience", {"experience_id": note})
        return {c["claim_id"] for c in out["claims_sourced_here"]}

    assert cid in sourced()
    _set_retired(obj, True)
    assert cid not in sourced()
    _set_retired(obj, False)
    assert cid in sourced()


def _pending_pair():
    a, b = _entity(f"Grace Hopper {_id()[:6]}"), _entity(f"Grace {_id()[:6]}")
    _mention(_note(), a, "Grace Hopper")
    _mention(_note(), b, "Grace")
    lo, hi = sorted([a, b])
    mid = _id()
    _exec(
        "insert into brain.merge_candidates (id, entity_a, entity_b, similarity) "
        "values (%s::uuid, %s::uuid, %s::uuid, 0.8)",
        [mid, lo, hi],
    )
    return mid, a, b


def _guess(guessed_id):
    context = {
        "kind": "provisional_binding",
        "surface": "Gracie",
        "source": "capture",
        "provisional_entity_id": guessed_id,
    }
    options = [
        {"label": "Same", "value": {"action": "confirm", "entity_id": guessed_id}},
        {"label": "Different", "value": {"action": "reject"}},
    ]
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.disambiguations (question, options, context) "
            "values ('q', %s::jsonb, %s::jsonb) returning token::text",
            [json.dumps(options), json.dumps(context)],
        )
        return cur.fetchone()[0]


def _queue(call_tool):
    return call_tool("review_queue", {"kind": "all"})


def test_review_queue_hides_pairs_and_guesses_on_a_retired_entity(call_tool):
    mid, _, b = _pending_pair()
    # A side merged into the retired root is hidden too.
    side = _entity(f"Side {_id()[:6]}")
    _exec(
        "update brain.entities set merged_into = %s::uuid where id = %s::uuid",
        [b, side],
    )
    other = _entity(f"Grace H {_id()[:6]}")
    _mention(_note(), other, "Grace H")
    lo, hi = sorted([side, other])
    mid2 = _id()
    _exec(
        "insert into brain.merge_candidates (id, entity_a, entity_b, similarity) "
        "values (%s::uuid, %s::uuid, %s::uuid, 0.8)",
        [mid2, lo, hi],
    )
    token = _guess(b)

    before = _queue(call_tool)
    deferred_before = before["merge_candidates_deferred"]
    assert {mid, mid2} <= {r["id"] for r in before["merge_candidates"]}
    assert token in {r["token"] for r in before["disambiguations"]}

    _set_retired(b, True)
    after = _queue(call_tool)
    assert {mid, mid2}.isdisjoint({r["id"] for r in after["merge_candidates"]})
    assert token not in {r["token"] for r in after["disambiguations"]}

    assert after["merge_candidates_deferred"] == deferred_before  # hidden, not deferred
    counts = pending_reviews()
    for surface in ("merge_candidates", "disambiguations"):
        assert counts[surface] == len(after[surface]), surface
