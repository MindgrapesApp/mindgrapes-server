# ABOUTME: Integration tests for forgetting code-named entities (#146): the list and the hard delete.
# ABOUTME: Real brain.* schema; each test runs in one rolled-back transaction. Names are made up.
import json
import uuid

import pytest
from django.db import connection

from openbrain.brain.services.forget import code_name_entities, forget_entities
from openbrain.brain.services.reviews import (
    open_provisional_binding_on_cursor,
    request_disambiguation,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("brain_write_txn")]

_VEC = "[" + ",".join(["0.03"] * 1536) + "]"


def _id():
    return str(uuid.uuid4())


def _tag():
    return uuid.uuid4().hex[:8]


def _entity(name, kind="concept", merged_into=None):
    eid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.entities (id, kind, canonical_name, merged_into) "
            "values (%s::uuid, %s::brain.entity_kind, %s, %s::uuid)",
            [eid, kind, name, merged_into],
        )
    return eid


def _note(content="a note about code"):
    eid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.experiences (id, content, embedding, owner) "
            "values (%s::uuid, %s, %s::vector, 'itest')",
            [eid, content, _VEC],
        )
    return eid


def _mention(note, entity, surface):
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.mentions (experience_id, entity_id, surface_form, field) "
            "values (%s::uuid, %s::uuid, %s, 'topics')",
            [note, entity, surface],
        )


def _claim(subject, note, *, object_entity=None, literal=None, superseded_by=None):
    cid = _id()
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.claims (id, subject_id, predicate, object_entity_id, "
            "object_literal, confidence, superseded_by) values "
            "(%s::uuid, %s::uuid, 'related_to', %s::uuid, %s, 0.9, %s::uuid)",
            [cid, subject, object_entity, literal, superseded_by],
        )
        cur.execute(
            "insert into brain.claim_sources (claim_id, experience_id, support_kind, "
            "source_confidence, extracted_by) values "
            "(%s::uuid, %s::uuid, 'verbatim', 0.9, 'itest')",
            [cid, note],
        )
    return cid


def _one(sql, params):
    with connection.cursor() as cur:
        cur.execute(sql, params)
        row = cur.fetchone()
        return row[0] if row else None


def _exists(table, column, value):
    return bool(
        _one(f"select count(*) from brain.{table} where {column} = %s::uuid", [value])
    )


def _listed(ids):
    rows = {r["entity_id"]: r for r in code_name_entities()}
    return {i: rows.get(i) for i in ids}


def test_lists_code_named_entities_with_their_counts():
    tag = _tag()
    code = _entity(f"zq{tag}_parser.py")
    plain = _entity(f"Zq {tag} Billing")
    loser = _entity(f"zq{tag}_parser_old.py", merged_into=code)
    note = _note()
    _mention(note, code, f"zq{tag}_parser.py")
    _claim(code, note, literal="parses invoices")

    listed = _listed([code, plain, loser])

    assert listed[plain] is None
    assert listed[loser] is None  # merged losers go with their survivor
    assert listed[code]["canonical_name"] == f"zq{tag}_parser.py"
    assert listed[code]["notes"] == 1
    assert listed[code]["claims"] == 1
    assert listed[code]["merged"] == 1


def test_forget_removes_the_entity_and_everything_that_names_it():
    tag = _tag()
    code = _entity(f"zq{tag}_totals()")
    loser = _entity(f"zq{tag}_totals", merged_into=code)
    keep = _entity(f"Zq {tag} Accounts", kind="org")
    note = _note()
    _mention(note, code, f"zq{tag}_totals()")
    _mention(note, keep, f"Zq {tag} Accounts")
    as_subject = _claim(code, note, literal="sums lines")
    as_object = _claim(keep, note, object_entity=code)
    survivor = _claim(keep, note, literal="is a team", superseded_by=as_subject)
    with connection.cursor() as cur:
        question = open_provisional_binding_on_cursor(
            cur,
            experience_id=note,
            surface=f"zq{tag} totals",
            field="topics",
            entity_kind="concept",
            candidate_entity_id=code,
            candidate_name=f"zq{tag}_totals()",
            trgm_score=0.7,
            verification_score=0.7,
        )["token"]
        cur.execute(
            "insert into brain.proposed_corrections (target_kind, target_id, "
            "suggested_change) values ('claim', %s::uuid, '{}'::jsonb) returning id",
            [as_object],
        )
        proposal = str(cur.fetchone()[0])

    result = forget_entities([code], actor="itest")

    assert result["forgotten"] == 1
    assert result["entities_deleted"] == 2
    assert result["claims_deleted"] == 2
    assert result["questions_cancelled"] == 1
    assert result["proposals_cancelled"] == 1
    assert not _exists("entities", "id", code)
    assert not _exists("entities", "id", loser)
    assert not _exists("mentions", "entity_id", code)
    assert not _exists("claims", "id", as_subject)
    assert not _exists("claims", "id", as_object)
    assert not _exists("claim_sources", "claim_id", as_subject)
    assert _exists("entities", "id", keep)
    assert _exists("mentions", "entity_id", keep)
    assert (
        _one("select superseded_by from brain.claims where id = %s::uuid", [survivor])
        is None
    )
    assert (
        _one(
            "select status from brain.disambiguations where token = %s::uuid",
            [question],
        )
        == "cancelled"
    )
    assert (
        _one(
            "select status from brain.proposed_corrections where id = %s::uuid",
            [proposal],
        )
        == "cancelled"
    )
    before = _one(
        "select before from brain.correction_events "
        "where target_kind = 'entity' and target_id = %s::uuid",
        [code],
    )
    before = before if isinstance(before, dict) else json.loads(before)
    assert before["canonical_name"] == f"zq{tag}_totals()"
    assert before["claims"] == 2
    assert before["merged_names"] == [f"zq{tag}_totals"]


def test_forget_leaves_unrelated_questions_pending():
    tag = _tag()
    code = _entity(f"zq{tag}Queue")
    other = _entity(f"Zq {tag} Queue Team", kind="org")
    note = _note()
    _mention(note, other, f"Zq {tag} Queue Team")
    with connection.cursor() as cur:
        token = open_provisional_binding_on_cursor(
            cur,
            experience_id=note,
            surface=f"Zq {tag} Queue Team",
            field="topics",
            entity_kind="org",
            candidate_entity_id=other,
            candidate_name=f"Zq {tag} Queue Team",
            trgm_score=0.7,
            verification_score=0.7,
        )["token"]

    forget_entities([code], actor="itest")

    assert (
        _one("select status from brain.disambiguations where token = %s::uuid", [token])
        == "pending"
    )


def test_forgetting_a_missing_entity_reports_it_and_changes_nothing():
    gone = _id()

    result = forget_entities([gone], actor="itest")

    assert result["forgotten"] == 0
    assert result["missing"] == [gone]


def test_a_plain_name_merged_into_code_is_split_off_and_kept():
    tag = _tag()
    code = _entity(f"zq{tag}_client.py")
    person = _entity(f"Zq {tag} Client", kind="person", merged_into=code)
    code_loser = _entity(f"zq{tag}_client", merged_into=code)
    note = _note()
    _mention(note, person, f"Zq {tag} Client")
    kept_claim = _claim(person, note, literal="runs the account")

    listed = _listed([code])[code]
    result = forget_entities([code], actor="itest")

    assert listed["kept_names"] == [f"Zq {tag} Client"]
    assert listed["merged"] == 1
    assert result["entities_deleted"] == 2
    assert result["entities_unmerged"] == 1
    assert not _exists("entities", "id", code_loser)
    assert (
        _one("select merged_into from brain.entities where id = %s::uuid", [person])
        is None
    )
    assert _exists("mentions", "entity_id", person)
    assert _exists("claims", "id", kept_claim)


def test_a_question_offering_other_choices_stays_pending():
    tag = _tag()
    code = _entity(f"zq{tag}_mapper.py")
    other = _entity(f"Zq {tag} Mapper Team", kind="org")
    token = request_disambiguation(
        "Which mapper?",
        [
            {"label": "code", "value": {"entity_id": code}},
            {"label": "team", "value": {"entity_id": other}},
        ],
    )["token"]

    forget_entities([code], actor="itest")

    assert (
        _one("select status from brain.disambiguations where token = %s::uuid", [token])
        == "pending"
    )
