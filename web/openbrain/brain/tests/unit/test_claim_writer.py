# ABOUTME: Unit tests for the claim writer's pure decisions (no DB).
# ABOUTME: Pins the object literal-vs-entity policy and the accumulator.

import pytest

from openbrain.brain.nlp.surfaces import Verdict
from openbrain.brain.services import claim_writer
from openbrain.brain.services.claim_writer import (
    MATCH_THRESHOLD,
    _object_should_be_literal,
    build_binding_index,
    is_owner_self_reference,
    lookup_binding,
    new_accumulator,
)
from openbrain.brain.services.name_matching import REUSE_THRESHOLD
from openbrain.brain.services.reviews import SOURCE_CLAIM


def _binding(entity_id, canonical_name, surface_form=None, kind="person", aliases=None):
    """One row as _EXPERIENCE_BINDINGS_SQL returns it."""
    return {
        "surface_form": surface_form or canonical_name,
        "entity_id": entity_id,
        "kind": kind,
        "canonical_name": canonical_name,
        "aliases": aliases if aliases is not None else [canonical_name],
    }


def _claim(object_kind="org"):
    return {
        "subject": "B",
        "subject_kind": "person",
        "predicate": "works_at",
        "predicate_detail": None,
        "object": "Initech",
        "object_kind": object_kind,
        "support_kind": "verbatim",
        "confidence": 0.9,
    }


def _top(entity_id="e1", trgm_score=0.9):
    return {
        "entity_id": entity_id,
        "trgm_score": trgm_score,
        "phon_match": False,
        "vec_score": 0.5,
        "fused_score": 0.5,
    }


def test_non_concept_object_is_never_literal():
    # Even with no resolver match, a typed (org/person/...) object binds to an entity.
    assert _object_should_be_literal(_claim("org"), None) is False
    assert _object_should_be_literal(_claim("person"), _top(trgm_score=0.1)) is False


def test_concept_object_with_no_match_is_literal():
    assert _object_should_be_literal(_claim("concept"), None) is True
    assert _object_should_be_literal(_claim("concept"), _top(entity_id=None)) is True


def test_concept_object_with_weak_match_is_literal():
    assert _object_should_be_literal(_claim("concept"), _top(trgm_score=0.5)) is True


def test_concept_object_with_strong_match_binds_to_entity():
    assert _object_should_be_literal(_claim("concept"), _top(trgm_score=0.9)) is False
    # The boundary is inclusive: trgm == threshold binds (mirrors the >= in the writer).
    assert (
        _object_should_be_literal(_claim("concept"), _top(trgm_score=MATCH_THRESHOLD))
        is False
    )


# #73: the claim pass binds to what the capture already resolved.
def test_binding_matches_the_canonical_name():
    index = build_binding_index([_binding("e1", "Bonnie Ravina")])
    assert lookup_binding(index, "Bonnie Ravina", "person") == "e1"
    # Normalization folds case and punctuation, as name_matching does elsewhere.
    assert lookup_binding(index, "bonnie  ravina", "person") == "e1"


def test_binding_matches_an_alias_and_the_mention_surface():
    index = build_binding_index(
        [
            _binding(
                "e1",
                "Bonnie Ravina",
                surface_form="the Bonnie from Full Circle",
                aliases=["Bonnie Ravina", "B. Ravina"],
            )
        ]
    )
    assert lookup_binding(index, "B. Ravina", "person") == "e1"
    assert lookup_binding(index, "the Bonnie from Full Circle", "person") == "e1"


def test_bare_given_name_binds_to_its_only_expansion():
    # The extractor routinely shortens a full name it saw in the content.
    index = build_binding_index([_binding("e1", "Bonnie Ravina")])
    assert lookup_binding(index, "Bonnie", "person") == "e1"


def test_ambiguous_given_name_does_not_bind():
    # Two bound Bonnies: no basis to pick, so fall through to resolution.
    index = build_binding_index(
        [_binding("e1", "Bonnie Ravina"), _binding("e2", "Bonnie Chen")]
    )
    assert lookup_binding(index, "Bonnie", "person") is None


def test_binding_is_kind_scoped():
    index = build_binding_index([_binding("e1", "Naftiko", kind="org")])
    assert lookup_binding(index, "Naftiko", "org") == "e1"
    assert lookup_binding(index, "Naftiko", "person") is None


def test_name_claimed_by_two_entities_is_dropped():
    # Same alias on two bound entities of one kind — ambiguous, not a coin flip.
    index = build_binding_index(
        [
            _binding("e1", "Rick Nucci", aliases=["Rick Nucci", "Rick"]),
            _binding("e2", "Rick Ellis", aliases=["Rick Ellis", "Rick"]),
        ]
    )
    assert lookup_binding(index, "Rick", "person") is None
    assert lookup_binding(index, "Rick Nucci", "person") == "e1"


def test_lookup_with_no_bindings_or_blank_name():
    index = build_binding_index([_binding("e1", "Bonnie Ravina")])
    assert lookup_binding({}, "Bonnie Ravina", "person") is None
    assert lookup_binding(index, "   ", "person") is None


def test_borderline_bind_queues_a_claim_sourced_question(monkeypatch):
    # #73: an unbound borderline surface used to mint a silent duplicate. It now
    # binds to the candidate and queues the guess — marked claim-sourced, since a
    # reject has to repoint claims, not the mention this path never wrote.
    opened = {}
    monkeypatch.setattr(
        claim_writer,
        "resolve_or_create_entity",
        lambda *a, **k: {
            "entity_id": "existing-1",
            "action": "provisional",
            "provisional": True,
            "kind": "person",
            "candidate_entity_id": "existing-1",
            "candidate_name": "John Smith",
            "trgm_score": 0.62,
            "verification_score": 0.7,
        },
    )
    monkeypatch.setattr(
        claim_writer,
        "open_provisional_binding_on_cursor",
        lambda _cursor, **kwargs: opened.update(kwargs) or {"token": "tok-1"},
    )
    acc = new_accumulator()

    entity_id = claim_writer._bind_entity(
        None, "exp-1", "Jon Smith", "person", None, acc, {}
    )

    assert entity_id == "existing-1"
    assert acc["entities_created_for_objects"] == 0  # no fork minted
    assert acc["provisional_binds_queued"] == 1
    assert opened["source"] == SOURCE_CLAIM
    assert opened["surface"] == "Jon Smith"
    assert opened["candidate_entity_id"] == "existing-1"


def test_bound_surface_never_reaches_the_resolver(monkeypatch):
    def _boom(*_a, **_k):
        raise AssertionError("a bound surface must not be re-resolved")

    monkeypatch.setattr(claim_writer, "resolve_or_create_entity", _boom)
    index = build_binding_index([_binding("e1", "Bonnie Ravina")])

    assert (
        claim_writer._bind_entity(
            None, "exp-1", "Bonnie", "person", None, new_accumulator(), index
        )
        == "e1"
    )


def test_threshold_is_the_shared_reuse_constant():
    # #73: the claim path used to carry its own copy of 0.85, free to drift from
    # the capture path during retuning. One constant, one place to retune.
    assert MATCH_THRESHOLD is REUSE_THRESHOLD


def test_new_accumulator_shape():
    acc = new_accumulator()
    assert acc == {
        "claims_inserted": 0,
        "claim_sources_inserted": 0,
        "entities_created_for_objects": 0,
        "literal_objects_fell_back": 0,
        "claims_skipped_self": 0,
        "claims_skipped_code": 0,
        "provisional_binds_queued": 0,
        "surfaces_repaired": 0,
        "surfaces_dropped": 0,
        "surfaces_flagged": 0,
        "claims_skipped_surface": 0,
        "open_loops_detected": 0,
        "spacy_ms": 0,
        "claims_suppressed": 0,
        "entities_created": [],
        "disambiguation_tokens": [],
    }


# #56: first-person subjects/objects must NOT mint a junk entity named "I".
@pytest.mark.parametrize(
    "name",
    [
        "I",
        "i",
        "me",
        "My",
        "mine",
        "myself",
        "the user",
        "  Me  ",
        "I.",
        '"me"',
        "I,",
        "we",
        "We",
        "us",
        "our",
        "ours",
        "ourselves",
    ],
)
def test_is_owner_self_reference_true(name):
    assert is_owner_self_reference(name) is True


@pytest.mark.parametrize(
    # No false positives: real names, and multi-word phrases that merely start
    # with a pronoun ("my team" is a real thing to remember, not the owner).
    "name",
    [
        "Ian",
        "Mimi",
        "my team",
        "my dog Roger",
        "our team",
        "Ines",
        "user",
        "Miles",
        "",
        "  ",
    ],
)
def test_is_owner_self_reference_false(name):
    assert is_owner_self_reference(name) is False


# #129: the per-experience surface reviewer repairs or drops names before binding.
class _Cursor:
    def execute(self, *_a, **_k):
        pass


@pytest.fixture
def writer(monkeypatch):
    """claim_writer with binding and SQL stubbed; records what got bound."""
    bound = []

    def _bind(_cursor, _eid, name, kind, _emb, _acc, bindings, _repoints=None):
        found = lookup_binding(bindings, name, kind) if bindings else None
        bound.append((name, kind, found))
        return found or f"new:{name}"

    monkeypatch.setattr(claim_writer, "_bind_entity", _bind)
    monkeypatch.setattr(claim_writer, "dictfetchall", lambda _c: [{"id": "c1"}])
    return bound


def _write(claim, review_surface=None, bindings=None):
    acc = new_accumulator()
    claim_writer.write_claim_for_experience(
        _Cursor(), "exp-1", None, claim, "test", acc, bindings, review_surface
    )
    return acc


def test_dropped_subject_skips_claim(writer):
    def review(name, kind):
        if name == "B":
            return Verdict("drop", name, "no_proper_noun")
        return Verdict("keep", name, "ok")

    acc = _write(_claim(), review)

    assert acc["claims_inserted"] == 0
    assert acc["claims_skipped_surface"] == 1
    assert acc["surfaces_dropped"] == 1
    assert writer == []


def test_dropped_object_skips_claim(writer):
    def review(name, kind):
        if name == "Initech":
            return Verdict("drop", name, "open_loop_shape")
        return Verdict("keep", name, "ok")

    acc = _write(_claim("org"), review)

    assert acc["claims_inserted"] == 0
    assert acc["claims_skipped_surface"] == 1
    assert writer == []  # the subject is not minted for a claim that is skipped


def test_repaired_surface_uses_capture_binding(writer):
    index = build_binding_index([_binding("e1", "Dana")])
    claim = _claim("org") | {"subject": "reconnect with Dana"}

    def review(name, kind):
        if name == "reconnect with Dana":
            return Verdict("repair", "Dana", "open_loop_shape")
        return Verdict("keep", name, "ok")

    acc = _write(claim, review, index)

    assert writer[0] == ("Dana", "person", "e1")
    assert acc["surfaces_repaired"] == 1
    assert acc["claims_inserted"] == 1


def test_flagged_counts_regardless_of_action(writer):
    def review(name, kind):
        return Verdict("keep", name, "kind_unsupported", flagged=True)

    acc = _write(_claim(), review)

    assert acc["surfaces_flagged"] == 2
    assert acc["claims_inserted"] == 1


def test_concept_object_is_not_reviewed(writer, monkeypatch):
    monkeypatch.setattr(claim_writer, "_resolve_top", lambda *a: None)
    seen = []

    def review(name, kind):
        seen.append(kind)
        return Verdict("keep", name, "ok")

    _write(_claim("concept"), review)

    assert seen == ["person"]


def test_reviewer_exception_on_one_surface_is_keep(writer):
    def review(name, kind):
        raise RuntimeError("boom")

    acc = _write(_claim(), review)

    assert acc["claims_inserted"] == 1
    assert [b[0] for b in writer] == ["B", "Initech"]


def test_no_reviewer_is_unchanged_behavior(writer):
    acc = _write(_claim())

    assert acc["claims_inserted"] == 1
    assert [b[0] for b in writer] == ["B", "Initech"]
    assert acc["surfaces_repaired"] == acc["surfaces_dropped"] == 0
    assert acc["surfaces_flagged"] == acc["claims_skipped_surface"] == 0


class _RecordingCursor:
    claim_params = None

    def execute(self, sql, params=None):
        if params and len(params) == 6:
            self.claim_params = params


def test_capture_bound_subject_skips_review(writer):
    index = build_binding_index([_binding("e1", "B")])
    seen = []

    def review(name, kind):
        seen.append(name)
        if name == "B":
            return Verdict("drop", name, "no_proper_noun")
        return Verdict("keep", name, "ok")

    acc = _write(_claim("org"), review, index)

    assert seen == ["Initech"]
    assert acc["claims_inserted"] == 1
    assert acc["claims_skipped_surface"] == 0


def test_capture_bound_object_skips_review(writer):
    index = build_binding_index([_binding("o1", "Initech", kind="org")])
    seen = []

    def review(name, kind):
        seen.append(name)
        return Verdict("keep", name, "ok")

    acc = _write(_claim("org"), review, index)

    assert seen == ["B"]
    assert acc["claims_inserted"] == 1


def test_repaired_object_is_bound_under_the_repaired_name(writer):
    index = build_binding_index([_binding("o1", "Acme", kind="org")])
    claim = _claim("org") | {"object": "visit Acme"}

    def review(name, kind):
        if name == "visit Acme":
            return Verdict("repair", "Acme", "open_loop_shape")
        return Verdict("keep", name, "ok")

    cursor = _RecordingCursor()
    claim_writer.write_claim_for_experience(
        cursor, "exp-1", None, claim, "test", new_accumulator(), index, review
    )

    assert cursor.claim_params[3] == "o1"


def test_open_loop_shape_verdicts_are_counted_for_any_action(writer):
    def review(name, kind):
        if name == "B":
            return Verdict("repair", "Bee", "open_loop_shape")
        return Verdict("keep", name, "open_loop_shape", flagged=True)

    acc = _write(_claim(), review)

    assert acc["open_loops_detected"] == 2


# #146: a claim whose subject, or entity object, is a code name is dropped before
# any entity is bound.
@pytest.mark.parametrize(
    ("subject", "subject_kind", "object_name", "object_kind"),
    [
        ("invoice_parser.py", "concept", "Initech", "org"),
        ("B", "person", "compute_totals()", "org"),
        ("B", "person", "billingQueue", "event"),
    ],
)
def test_code_named_subject_or_entity_object_skips_claim(
    writer, subject, subject_kind, object_name, object_kind
):
    claim = _claim(object_kind) | {
        "subject": subject,
        "subject_kind": subject_kind,
        "object": object_name,
    }

    acc = _write(claim)

    assert acc["claims_inserted"] == 0
    assert acc["claims_skipped_code"] == 1
    assert writer == []


def test_code_in_a_concept_object_is_kept_as_text(writer, monkeypatch):
    # A decision or quote that mentions code keeps its words, but never binds
    # to (or mints) an entity.
    resolved = []
    monkeypatch.setattr(
        claim_writer, "_resolve_top", lambda *a, **k: resolved.append(a) or None
    )
    claim = _claim("concept") | {"object": "rename user_id to account_id"}

    acc = _write(claim)

    assert acc["claims_inserted"] == 1
    assert acc["claims_skipped_code"] == 0
    assert acc["literal_objects_fell_back"] == 1
    assert resolved == []


def test_a_person_is_never_skipped_as_code(writer):
    acc = _write(_claim("org") | {"subject": "sam_client"})

    assert acc["claims_inserted"] == 1
    assert acc["claims_skipped_code"] == 0


def test_plain_names_still_write_the_claim(writer):
    acc = _write(_claim("org") | {"subject": "Acme iOS"})

    assert acc["claims_inserted"] == 1
    assert acc["claims_skipped_code"] == 0
