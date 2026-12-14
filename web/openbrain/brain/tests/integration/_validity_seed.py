# ABOUTME: Seeds the "Woundy shape" for the claim-validity tests (#173): a person, an org, a
# ABOUTME: dated works_at note and a later used_to_work_at note, plus readers for the pass columns.
import json
import uuid
from datetime import UTC, datetime

from django.db import connection

VEC = "[" + ",".join(["0.04"] * 1536) + "]"

A_AT = datetime(2026, 5, 3, tzinfo=UTC)
B_AT = datetime(2026, 7, 24, 14, 2, tzinfo=UTC)


def new_id():
    return str(uuid.uuid4())


def tag():
    return uuid.uuid4().hex[:8]


def entity(kind="person", name=None, merged_into=None):
    eid = new_id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.entities (id, kind, canonical_name, aliases, merged_into) "
            "values (%s::uuid, %s::brain.entity_kind, %s, array[%s]::text[], %s::uuid)",
            [eid, kind, name or f"Zqval {tag()}", name or "zqval", merged_into],
        )
    return eid


def note(content=None, *, occurred_at=None, captured_at=None):
    eid = new_id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.experiences (id, content, embedding, owner, visibility, "
            "occurred_at, consolidation_status, source_kind) values (%s::uuid, %s, "
            "%s::vector, 'itest', 'private', %s, 'complete', 'manual')",
            [eid, content or f"a validity note {tag()}", VEC, occurred_at],
        )
        if captured_at is not None:
            cur.execute(
                "update brain.experiences set captured_at = %s where id = %s::uuid",
                [captured_at, eid],
            )
    return eid


def claim(
    subject,
    obj,
    source,
    *,
    predicate="works_at",
    confidence=1.0,
    polarity="asserted",
    support_kind="verbatim",
):
    cid = new_id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.claims (id, subject_id, predicate, object_entity_id, "
            "confidence, polarity) values (%s::uuid, %s::uuid, %s, %s::uuid, %s, "
            "%s::brain.polarity)",
            [cid, subject, predicate, obj, confidence, polarity],
        )
        if source:
            cur.execute(
                "insert into brain.claim_sources (claim_id, experience_id, support_kind) "
                "values (%s::uuid, %s::uuid, %s::brain.support_kind)",
                [cid, source, support_kind],
            )
    return cid


def woundy(*, ender_first=False, ender_confidence=0.95, ender_polarity="asserted"):
    """Person P works_at O (note A, 2026-05-03); used_to_work_at O (note B, 2026-07-24)."""
    p = entity("person")
    o = entity("org")
    shape = {"p": p, "o": o}

    def _works():
        shape["a"] = note("P works at O.", occurred_at=A_AT)
        shape["works"] = claim(p, o, shape["a"], confidence=1.0)

    def _ender():
        shape["b"] = note("P has departed O.", occurred_at=B_AT)
        shape["ender"] = claim(
            p,
            o,
            shape["b"],
            predicate="used_to_work_at",
            confidence=ender_confidence,
            polarity=ender_polarity,
        )

    if ender_first:
        _ender()
        _works()
    else:
        _works()
        _ender()
    return shape


def validity(claim_id):
    """(valid_until, lower_inf, superseded_by) as stored on one claim."""
    with connection.cursor() as cur:
        cur.execute(
            "select upper(valid_during), lower_inf(valid_during), superseded_by::text "
            "from brain.claims where id = %s::uuid",
            [claim_id],
        )
        return cur.fetchone()


def pass_events(claim_id):
    with connection.cursor() as cur:
        cur.execute(
            "select reason, after from brain.correction_events where target_id = %s::uuid "
            "and created_by = 'consolidation:claim_validity' order by created_at, id",
            [claim_id],
        )
        return [
            (reason, json.loads(after) if isinstance(after, str) else after)
            for reason, after in cur.fetchall()
        ]
