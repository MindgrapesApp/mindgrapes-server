# ABOUTME: End-to-end MCP tests for #173: after the claim-validity pass ends a works_at claim,
# ABOUTME: search_thoughts and get_experience mark it past with valid_until, and nothing hides it.
import uuid

import pytest
from django.db import connection
from django.test import override_settings

from openbrain.brain.services.claim_validity import reconcile_claim_validity
from openbrain.brain.tests.integration import _validity_seed as seed

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("brain_write_txn")]

UNTIL = "2026-07-24T14:02:00.000Z"


def _seed_embed(text):
    return [0.04] * 1536


def _reconcile():
    with connection.cursor() as cur:
        reconcile_claim_validity(cur)


def _woundy_with_word():
    word = f"Zqvalidity{uuid.uuid4().hex[:8]}"
    shape = seed.woundy()
    with connection.cursor() as cur:
        cur.execute(
            "update brain.experiences set content = %s where id = %s::uuid",
            [f"{word} works at the org.", shape["a"]],
        )
    shape["word"] = word
    return shape


def _search_claims(call_tool, shape):
    out = call_tool(
        "search_thoughts",
        {"query": shape["word"], "limit": 50, "with_provenance": True},
    )
    hit = next(r for r in out["hits"] if r["id"] == shape["a"])
    return {c["claim_id"]: c for c in hit["provenance"]}


def _experience_claims(call_tool, note_id):
    out = call_tool("get_experience", {"experience_id": note_id})
    return {c["claim_id"]: c for c in out["claims_sourced_here"]}


@override_settings(
    BRAIN_EMBED_FN="openbrain.mcp.tests.integration.test_claim_validity_reads._seed_embed"
)
def test_search_thoughts_marks_the_ended_claim_past(call_tool):
    shape = _woundy_with_word()
    before = _search_claims(call_tool, shape)
    assert before[shape["works"]]["valid_until"] is None

    _reconcile()

    after = _search_claims(call_tool, shape)
    assert set(after) == set(before)
    assert after[shape["works"]]["valid_until"] == UNTIL
    assert after[shape["works"]]["superseded_by"] == shape["ender"]


def test_get_experience_marks_the_ended_claim_past(call_tool):
    shape = seed.woundy()
    before = _experience_claims(call_tool, shape["a"])
    assert before[shape["works"]]["valid_until"] is None

    _reconcile()

    after = _experience_claims(call_tool, shape["a"])
    assert set(after) == set(before)
    assert after[shape["works"]]["valid_until"] == UNTIL
    assert after[shape["works"]]["superseded_by"] == shape["ender"]
    ender_side = _experience_claims(call_tool, shape["b"])
    assert ender_side[shape["ender"]]["valid_until"] is None


def test_relationships_to_still_reaches_the_past_employer(call_tool):
    shape = seed.woundy()
    _reconcile()

    out = call_tool(
        "relationships_to",
        {"entity_id": shape["p"], "max_hops": 1, "min_confidence": 0},
    )

    assert shape["o"] in {row["entity_id"] for row in out["related"]}
