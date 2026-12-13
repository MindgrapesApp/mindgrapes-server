# ABOUTME: Integration tests for `manage.py backfill_embeddings` against brain.experiences.
# ABOUTME: Covers #74 — dry run writes nothing, --apply fills only null vectors, --limit caps it.
"""The operator door for rows left without a vector by an embeddings outage (#74).

The consolidation worker normally fills a missing embedding. This command covers
rows that ran out of attempts during a long outage. Seeded rows carry a captured_at
far in the past so they sort ahead of anything else in the shared dev database; the
tests run inside brain_write_txn, so nothing is kept.

Requires the dev stack up (make dev-up); run via make dev-test-integration.
"""

import io
import uuid

import pytest
from django.core.management import call_command
from django.db import connection
from django.test import override_settings

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("brain_write_txn")]

_MOD = "openbrain.brain.tests.integration.test_backfill_embeddings_command"
_FILL_LIT = "[" + ",".join(["0.25"] * 1536) + "]"
_KEEP_LIT = "[" + ",".join(["0.05"] * 1536) + "]"


def _embed(_text):
    return [0.25] * 1536


def _seed(embedding_lit=None, day=1):
    eid = str(uuid.uuid4())
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.experiences (id, content, embedding, captured_at) "
            "values (%s::uuid, %s, %s::vector, %s::timestamptz)",
            [eid, f"backfill {eid}", embedding_lit, f"1990-01-{day:02d}T00:00:00Z"],
        )
    return eid


def _embedding(eid):
    with connection.cursor() as cur:
        cur.execute(
            "select embedding::text from brain.experiences where id = %s::uuid", [eid]
        )
        return cur.fetchone()[0]


def _run(*args):
    out = io.StringIO()
    call_command("backfill_embeddings", *args, stdout=out)
    return out.getvalue()


@override_settings(BRAIN_EMBED_FN=f"{_MOD}._embed")
def test_dry_run_lists_candidates_and_writes_nothing():
    first, second = _seed(day=1), _seed(day=2)

    output = _run("--limit", "2")

    assert first in output and second in output
    assert _embedding(first) is None
    assert _embedding(second) is None


@override_settings(BRAIN_EMBED_FN=f"{_MOD}._embed")
def test_apply_fills_null_vectors_and_leaves_existing_ones():
    missing = _seed(day=1)
    present = _seed(embedding_lit=_KEEP_LIT, day=1)

    _run("--apply", "--limit", "1")

    assert _embedding(missing) == _FILL_LIT
    assert _embedding(present) == _KEEP_LIT


@override_settings(BRAIN_EMBED_FN=f"{_MOD}._embed")
def test_limit_caps_how_many_rows_are_written():
    first, second = _seed(day=1), _seed(day=2)

    _run("--apply", "--limit", "1")

    assert _embedding(first) == _FILL_LIT
    assert _embedding(second) is None
