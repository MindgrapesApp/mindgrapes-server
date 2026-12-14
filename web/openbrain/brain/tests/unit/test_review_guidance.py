# ABOUTME: Unit tests for the /review card guidance builders (#143 S2).
# ABOUTME: Asserts which default and per-button effect applies, not exact wording.
from datetime import UTC, datetime

from openbrain.brain.services import review_guidance
from openbrain.brain.services.review_guidance import (
    claim_statement,
    contradiction_guidance,
    correction_guidance,
    disambiguation_guidance,
    low_confidence_guidance,
    merge_guidance,
    retire_action,
)

BIND_OPTIONS = [
    {"label": "Same as Ada", "value": {"action": "confirm", "entity_id": "e-1"}},
    {"label": 'Different: "Ada L" is another person', "value": {"action": "reject"}},
]


def _kinds(guidance):
    return {a["label"]: a["kind"] for a in guidance["actions"]}


def test_every_builder_returns_a_skip_sentence_and_effects():
    for g in (
        merge_guidance("A", "B"),
        correction_guidance({"tool": "rename_entity", "params": {}}, "entity"),
        disambiguation_guidance(BIND_OPTIONS, None),
        low_confidence_guidance(),
        contradiction_guidance(),
    ):
        assert g["if_skipped"].strip()
        assert all(a["effect"].strip() for a in g["actions"])


def test_provisional_bind_skip_keeps_the_guess_and_names_the_entity():
    binding = {"guessed_name": "Ada Lovelace", "surface": "Ada L", "source": "capture"}
    g = disambiguation_guidance(BIND_OPTIONS, binding)
    assert g["skip_kind"] == "bind_stays"
    assert "Ada Lovelace" in g["if_skipped"]
    assert _kinds(g) == {
        "Same as Ada": "confirm_bind",
        'Different: "Ada L" is another person': "move_mention",
    }


def test_claim_pass_bind_reject_moves_claims_not_a_mention():
    binding = {"guessed_name": "Ada", "surface": "Ada L", "source": "claim"}
    g = disambiguation_guidance(BIND_OPTIONS, binding)
    assert _kinds(g)['Different: "Ada L" is another person'] == "move_claims"


def test_plain_disambiguation_skip_changes_nothing():
    options = [{"label": "Paris, France"}, {"label": "Paris, Texas"}]
    g = disambiguation_guidance(options, None)
    assert g["skip_kind"] == "nothing_changes"
    assert set(_kinds(g).values()) == {"record_answer"}


def test_merge_skip_keeps_both_and_the_card():
    g = merge_guidance("Acme", "Acme Inc")
    assert g["skip_kind"] == "stay_separate"
    assert set(_kinds(g).values()) == {"merge", "keep_separate"}


def test_correction_effect_follows_the_dispatched_tool():
    cases = {
        "soft_delete_experience": "delete_note",
        "rename_entity": "rename",
        "split_entity": "repoint",
        "retract_claim": "retract_claim",
    }
    for tool, kind in cases.items():
        g = correction_guidance({"tool": tool, "params": {}}, "experience")
        assert g["skip_kind"] == "nothing_changes"
        assert _kinds(g)["Apply"] == kind
        assert _kinds(g)["Reject"] == "dismiss"


def test_rename_effect_names_the_new_name():
    plan = {"tool": "rename_entity", "params": {"new_canonical_name": "Right Name"}}
    g = correction_guidance(plan, "entity")
    assert "Right Name" in g["actions"][0]["effect"]


def test_unappliable_correction_says_apply_will_refuse():
    g = correction_guidance(None, "experience")
    assert _kinds(g)["Apply"] == "cannot_apply"


def test_low_confidence_skip_leaves_claim_live():
    g = low_confidence_guidance()
    assert g["skip_kind"] == "claim_stays_live"
    assert _kinds(g) == {"Looks right": "confirm_claim", "Retract": "retract_claim"}


def test_contradiction_has_no_buttons():
    assert contradiction_guidance()["actions"] == []


def test_claim_statement_uses_object_name_or_literal():
    assert claim_statement("Ada", "works_at", None, "Acme", None) == (
        "Ada works_at Acme"
    )
    assert claim_statement("Ada", "born_on", None, None, "1815") == "Ada born_on 1815"


def test_claim_statement_uses_detail_for_other_predicate():
    text = claim_statement("Ada", "other", "mentored", "Babbage", None)
    assert "mentored" in text and "other" not in text


def test_claim_statement_tolerates_missing_names():
    text = claim_statement(None, "knows", None, None, None)
    assert "knows" in text


def test_checklist_lines_name_the_surface_and_the_live_entity():
    lines = review_guidance.checklist_guidance(
        {"surface": "iOS 26", "guessed_name": "iOS 27", "source": "capture"}, 1
    )
    assert set(lines) == {"ticked", "unticked"}
    assert '"iOS 26"' in lines["ticked"]
    assert '"iOS 26"' in lines["unticked"] and "iOS 27" in lines["unticked"]
    assert "—" not in lines["ticked"] + lines["unticked"]


def test_checklist_ticked_line_for_a_claim_pass_guess_moves_claims():
    claim = review_guidance.checklist_guidance(
        {"surface": "Acme", "guessed_name": "Acme Corp", "source": "claim"}, 1
    )
    note = review_guidance.checklist_guidance(
        {"surface": "Acme", "guessed_name": "Acme Corp", "source": "capture"}, 1
    )
    assert claim["ticked"] != note["ticked"]


def test_checklist_ticked_line_counts_a_group():
    lines = review_guidance.checklist_guidance(
        {"surface": "Elite", "guessed_name": "Elite Dangerous"}, 3
    )
    assert "3" in lines["ticked"]


def test_retire_action_says_nothing_depends_only_when_both_counts_are_zero():
    empty = retire_action("Ada", 0, 0)
    noted = retire_action("Ada", 2, 0)
    claimed = retire_action("Ada", 0, 5)

    assert {empty[1], noted[1], claimed[1]} == {"retire"}
    assert empty[0] not in (noted[0], claimed[0])
    assert "2" in noted[0]
    assert "5" in claimed[0]
    assert "Ada" in empty[0]
    assert all(effect for _, _, effect in (empty, noted, claimed))


def test_claim_statement_marks_an_ended_claim_with_its_end_date():
    until = datetime(2026, 7, 24, 14, 2, tzinfo=UTC)
    text = claim_statement("Ada", "works_at", None, "Acme", None, valid_until=until)
    assert text == "Ada works_at Acme (until 2026-07-24)"
    assert claim_statement("Ada", "works_at", None, "Acme", None, valid_until=None) == (
        "Ada works_at Acme"
    )
