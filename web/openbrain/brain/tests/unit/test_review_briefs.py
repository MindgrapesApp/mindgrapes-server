# ABOUTME: Unit tests for the agent-facing review_queue briefs (#143 S5): summary, if_skipped,
# ABOUTME: choices with their MCP tool calls, bind warnings and groups. Pure builders plus stubbed lookups.
from openbrain.brain.services import review_briefs, reviews

MERGE_ROW = {
    "id": "mc-1",
    "entity_a": "ea",
    "entity_b": "eb",
    "similarity": 0.8,
    "created_at": "2026-06-20T12:00:00.000Z",
}

BIND_OPTIONS = [
    {"label": "Same as iOS 27", "value": {"action": "confirm", "entity_id": "g"}},
    {"label": "Different", "value": {"action": "reject"}},
]


def _bind(surface="iOS 26", guessed="iOS 27", **kw):
    return {
        "surface": surface,
        "guessed_name": guessed,
        "guessed_id": kw.get("guessed_id", "g"),
        "source": "capture",
        "entity_kind": "product",
        "experience_id": kw.get("experience_id", "x1"),
    }


def test_merge_brief_names_both_sides_and_offers_a_merge_per_winner():
    row = {
        **MERGE_ROW,
        "entity_a_name": "Ada Lovelace",
        "entity_a_kind": "person",
        "entity_a_count": 1,
        "entity_b_name": "Ada",
        "entity_b_kind": "person",
        "entity_b_count": 4,
        "stakes_notes": 5,
        "stakes_claims": 2,
    }
    brief = review_briefs.merge_brief(row)

    assert "Ada Lovelace" in brief["summary"] and '"Ada"' in brief["summary"]
    assert "ea" not in brief["summary"].split()
    assert brief["if_skipped"]
    # The side with more notes is offered as the winner first; keep separate last.
    assert [c["how"] for c in brief["choices"]] == [
        {
            "tool": "resolve_merge_candidate",
            "args": {"id": "mc-1", "decision": "merge", "winner_id": "eb"},
        },
        {
            "tool": "resolve_merge_candidate",
            "args": {"id": "mc-1", "decision": "merge", "winner_id": "ea"},
        },
        {
            "tool": "resolve_merge_candidate",
            "args": {"id": "mc-1", "decision": "keep_separate"},
        },
        {
            "tool": "retire_entity",
            "args": {"entity_id": "ea", "reason": review_briefs.RETIRE_REASON},
        },
        {
            "tool": "retire_entity",
            "args": {"entity_id": "eb", "reason": review_briefs.RETIRE_REASON},
        },
    ]
    assert brief["entity_b_notes"] == 4
    assert (brief["stakes_notes"], brief["stakes_claims"]) == (5, 2)


def test_merge_brief_retire_choices_name_each_live_side_and_its_counts():
    # #128 S2: side b was merged elsewhere (#167), so its retire acts on the live id.
    row = {
        **MERGE_ROW,
        "entity_a_name": "Ada Lovelace",
        "entity_b_name": "Ada",
        "entity_a_live_id": "ea",
        "entity_b_live_id": "eb-live",
        "entity_a_live_notes": 7,
        "entity_b_live_notes": 0,
        "entity_a_claims": 3,
        "entity_b_claims": 0,
    }
    brief = review_briefs.merge_brief(row)

    retires = [c for c in brief["choices"] if c["how"]["tool"] == "retire_entity"]
    assert [c["how"]["args"]["entity_id"] for c in retires] == ["ea", "eb-live"]
    assert "7" in retires[0]["label"] and "3" in retires[0]["label"]
    assert all(c["note"] for c in retires)
    assert (brief["entity_a_live_notes"], brief["entity_a_claims"]) == (7, 3)
    assert (brief["entity_b_live_notes"], brief["entity_b_claims"]) == (0, 0)


def test_low_confidence_brief_offers_confirm_and_retract_tools():
    brief = review_briefs.low_confidence_brief(
        {
            "claim_id": "c1",
            "confidence": 0.3,
            "statement": "Ada works_at Acme",
            "source_excerpt": "Ada joined Acme " + "x" * 600,
        }
    )
    assert "Ada works_at Acme" in brief["summary"]
    assert "0.30" in brief["summary"]
    looks_right, retract = brief["choices"]
    assert looks_right["how"] == {"tool": "confirm_claim", "args": {"claim_id": "c1"}}
    assert retract["how"] == {
        "tool": "retract_claim",
        "args": {"claim_id": "c1", "reason": review_briefs.RETRACT_REASON},
    }
    assert len(brief["excerpt"]) <= review_briefs.EXCERPT_CHARS


def test_contradiction_brief_has_no_choices():
    brief = review_briefs.contradiction_brief(
        {"claim_id": "c1", "superseded_by": "c2"},
        "Ada lives_in Rome",
        "Ada lives_in Oslo",
    )
    assert "Ada lives_in Rome" in brief["summary"]
    assert "Ada lives_in Oslo" in brief["summary"]
    assert brief["choices"] == []
    assert brief["if_skipped"]
    # The summary must not call the older claim live while if_skipped says the
    # newer one already takes precedence.
    assert "still live" not in brief["summary"]


def test_plain_disambiguation_brief_resolves_by_option_index():
    row = {
        "token": "t1",
        "question": "Which Ada?",
        "options": [{"label": "A"}, {"label": "B"}],
    }
    brief = review_briefs.disambiguation_brief(row, None)
    assert brief["summary"] == "Which Ada?"
    assert [c["how"] for c in brief["choices"]] == [
        {"tool": "resolve_disambiguation", "args": {"token": "t1", "choice": 0}},
        {"tool": "resolve_disambiguation", "args": {"token": "t1", "choice": 1}},
    ]
    assert "warning" not in brief and "group_size" not in brief


def test_bind_brief_warns_on_differing_numbers_and_maps_choices_to_stored_options():
    # Stored order differs from guidance order on purpose: index comes from options.
    options = list(reversed(BIND_OPTIONS))
    row = {"token": "t1", "question": "q", "options": options}
    brief = review_briefs.disambiguation_brief(row, _bind(), excerpt="note text")

    assert '"iOS 26"' in brief["summary"] and "iOS 27" in brief["summary"]
    assert brief["warning"]["kind"] == "numbers"
    assert brief["warning"]["hard"] is True
    by_label = {c["label"]: c["how"]["args"]["choice"] for c in brief["choices"]}
    assert by_label == {"Same as iOS 27": 1, "Different": 0}
    assert brief["excerpt"] == "note text"
    assert brief["guessed_entity_id"] == "g"
    assert "group_size" not in brief


def test_bind_brief_has_no_warning_when_the_guess_looks_fine():
    row = {"token": "t1", "question": "q", "options": BIND_OPTIONS}
    brief = review_briefs.disambiguation_brief(row, _bind("vendors", "vendor"))
    assert "warning" not in brief


def test_grouped_bind_brief_lists_tokens_on_the_first_member_only():
    group = ["t1", "t2", "t3"]
    first = review_briefs.disambiguation_brief(
        {"token": "t1", "question": "q", "options": BIND_OPTIONS},
        _bind("vendors", "vendor"),
        group,
    )
    other = review_briefs.disambiguation_brief(
        {"token": "t2", "question": "q", "options": BIND_OPTIONS},
        _bind("vendors", "vendor"),
        group,
    )
    assert first["group_size"] == other["group_size"] == 3
    assert first["group_tokens"] == group and "group_of" not in first
    assert other["group_of"] == "t1" and "group_tokens" not in other
    assert other["choices"][1]["how"]["args"] == {"token": "t2", "choice": 1}


def test_correction_brief_applies_and_rejects_via_resolve_correction():
    row = {
        "id": "p1",
        "target_kind": "experience",
        "target_id": "x1",
        "suggested_change": {"action": "delete"},
        "reason": "duplicate note",
        "target_excerpt": "Lunch with Ada",
    }
    target = review_briefs._correction_target(row, {}, {})
    brief = review_briefs.correction_brief(row, target)
    assert "Lunch with Ada" in brief["summary"]
    assert "duplicate note" in brief["summary"]
    assert [c["how"]["args"] for c in brief["choices"]] == [
        {"id": "p1", "decision": "apply"},
        {"id": "p1", "decision": "reject"},
    ]


def test_correction_target_never_shows_a_bare_uuid():
    unreadable = {"target_kind": "experience", "target_id": "x9"}
    assert "x9" not in review_briefs._correction_target(unreadable, {}, {})
    entity = {"target_kind": "entity", "target_id": "e1"}
    assert '"Ada"' in review_briefs._correction_target(entity, {"e1": "Ada"}, {})
    claim = {"target_kind": "claim", "target_id": "c1"}
    assert "Ada knows Bo" in review_briefs._correction_target(
        claim, {}, {"c1": "Ada knows Bo"}
    )


def test_split_brief_names_the_tool_and_what_the_caller_must_pick():
    brief = review_briefs.split_brief(
        {"entity_id": "e1", "canonical_name": "Stuff", "kind": "concept", "degree": 42}
    )
    assert '"Stuff"' in brief["summary"] and "42 claims" in brief["summary"]
    (split,) = brief["choices"]
    assert split["how"] == {"tool": "split_entity", "args": {"source_entity_id": "e1"}}
    assert "experience_ids" in split["note"]


def test_describe_review_queue_groups_binds_and_keeps_service_rows_untouched(
    monkeypatch,
):
    bindings = {
        "t1": _bind(experience_id="x1"),
        "t2": _bind(experience_id="x2"),
        "t3": _bind("Elite", "Elite Dangerous", guessed_id="h", experience_id="x3"),
    }
    monkeypatch.setattr(reviews, "_disambiguation_bindings", lambda rows: bindings)
    seen = {}

    def excerpts(ids, viewer):
        seen["viewer"] = viewer
        return {"x1": "first note"}

    monkeypatch.setattr(review_briefs, "_note_excerpts", excerpts)
    rows = [
        {"token": t, "question": "q", "options": BIND_OPTIONS, "created_at": "c"}
        for t in ("t1", "t2", "t3")
    ]
    queue = {
        "disambiguations": rows,
        "merge_candidates": [],
        "merge_candidates_deferred": 2,
    }

    out = review_briefs.describe_review_queue(queue, "42")

    assert seen["viewer"] == "42"
    t1, t2, t3 = out["disambiguations"]
    assert t1["group_tokens"] == ["t1", "t2"] and t2["group_size"] == 2
    assert t2["group_of"] == "t1"
    assert out["totals"] == {"disambiguations": 3, "merge_candidates": 0}
    assert "group_size" not in t3
    assert t1["excerpt"] == "first note" and t2["excerpt"] is None
    assert out["merge_candidates_deferred"] == 2
    # Additive: original keys kept, and the service rows are not mutated.
    assert set(rows[0]) <= set(t1)
    assert "summary" not in rows[0]


def test_describe_review_queue_runs_no_lookup_when_every_surface_is_empty(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("no lookup expected")

    for name in ("attach_entity_names", "_disambiguation_bindings"):
        monkeypatch.setattr(reviews, name, boom)
    monkeypatch.setattr(review_briefs, "_claim_statements", boom)
    queue = {"merge_candidates": [], "disambiguations": []}
    out = review_briefs.describe_review_queue(queue, None)
    assert out == {**queue, "totals": {"merge_candidates": 0, "disambiguations": 0}}


def test_correction_summary_does_not_repeat_the_apply_effect():
    row = {
        "id": "p1",
        "target_kind": "entity",
        "target_id": "e1",
        "suggested_change": {"action": "rename", "new_canonical_name": "Ada"},
        "reason": None,
    }
    brief = review_briefs.correction_brief(row, 'the entity "Ad"')
    assert brief["choices"][0]["effect"] not in brief["summary"]


def test_limit_orders_binds_like_the_page_and_reports_totals(monkeypatch):
    bindings = {
        "plain": None,
        "s1": _bind("vendors", "vendor", guessed_id="v", experience_id="x1"),
        "big1": _bind("Elite", "Elite Dangerous", guessed_id="h", experience_id="x2"),
        "big2": _bind("Elite", "Elite Dangerous", guessed_id="h", experience_id="x3"),
        "hard": _bind("iOS 26", "iOS 27", guessed_id="i", experience_id="x4"),
    }
    bindings = {k: v for k, v in bindings.items() if v}
    monkeypatch.setattr(reviews, "_disambiguation_bindings", lambda rows: bindings)
    asked = {}

    def excerpts(ids, viewer):
        asked["ids"] = list(ids)
        return {}

    monkeypatch.setattr(review_briefs, "_note_excerpts", excerpts)
    monkeypatch.setattr(reviews, "attach_entity_names", lambda rows, s: rows)
    rows = [
        {"token": t, "question": "q", "options": BIND_OPTIONS, "created_at": "c"}
        for t in ("plain", "s1", "big1", "big2", "hard")
    ]
    merges = [dict(MERGE_ROW, id=f"mc{n}") for n in range(4)]
    queue = {"disambiguations": rows, "merge_candidates": merges}

    out = review_briefs.describe_review_queue(queue, None, limit=4)

    # Plain questions, then the hard warning, then the bigger group, kept together.
    assert [i["token"] for i in out["disambiguations"]] == [
        "plain",
        "hard",
        "big1",
        "big2",
    ]
    assert out["disambiguations"][2]["group_tokens"] == ["big1", "big2"]
    merges = [dict(MERGE_ROW, id=f"mc{n}") for n in range(5)]
    out_merges = review_briefs.describe_review_queue(
        {"merge_candidates": merges}, None, limit=4
    )
    assert [i["id"] for i in out_merges["merge_candidates"]] == [
        "mc0",
        "mc1",
        "mc2",
        "mc3",
    ]
    assert out["totals"] == {"disambiguations": 5, "merge_candidates": 4}
    # Excerpts are only read for the items that are returned.
    assert "x1" not in asked["ids"]
    assert len(queue["disambiguations"]) == 5


def test_no_limit_keeps_review_queue_order(monkeypatch):
    bindings = {"hard": _bind("iOS 26", "iOS 27"), "ok": _bind("vendors", "vendor")}
    monkeypatch.setattr(reviews, "_disambiguation_bindings", lambda rows: bindings)
    monkeypatch.setattr(review_briefs, "_note_excerpts", lambda ids, v: {})
    rows = [
        {"token": t, "question": "q", "options": BIND_OPTIONS, "created_at": "c"}
        for t in ("ok", "hard")
    ]
    out = review_briefs.describe_review_queue({"disambiguations": rows}, None)
    assert [i["token"] for i in out["disambiguations"]] == ["ok", "hard"]


def test_choices_leave_out_an_empty_note():
    brief = review_briefs.disambiguation_brief(
        {"token": "t1", "question": "q", "options": BIND_OPTIONS}, _bind()
    )
    assert all("note" not in c for c in brief["choices"])


def test_limit_puts_plain_questions_before_binds(monkeypatch):
    bindings = {"hard": _bind("iOS 26", "iOS 27", experience_id="x4")}
    monkeypatch.setattr(reviews, "_disambiguation_bindings", lambda rows: bindings)
    monkeypatch.setattr(review_briefs, "_note_excerpts", lambda ids, v: {})
    rows = [
        {"token": "hard", "question": "q", "options": BIND_OPTIONS, "created_at": "c"},
        {"token": "plain", "question": "Which?", "options": [{"label": "A"}]},
    ]
    out = review_briefs.describe_review_queue({"disambiguations": rows}, None, limit=1)
    assert [i["token"] for i in out["disambiguations"]] == ["plain"]


def _empty_queue():
    return {key: [] for key in review_briefs._SURFACES} | {
        "merge_candidates_deferred": 0
    }


def test_scoped_kind_reports_totals_only_for_the_loaded_surface():
    out = review_briefs.describe_review_queue(
        _empty_queue(), None, kind="proposed_corrections"
    )
    assert out["totals"] == {"proposed_corrections": 0}
    assert "totals_capped" not in out


def test_capped_surfaces_report_true_counts_or_say_they_are_capped(monkeypatch):
    lows = [
        {
            "claim_id": f"c{n}",
            "subject_id": "e",
            "predicate": "p",
            "confidence": 0.1,
            "support_kind": "inferred",
        }
        for n in range(reviews.REVIEW_LIST_CAP)
    ]
    splits = [
        {"entity_id": f"e{n}", "canonical_name": "n", "kind": "concept", "degree": 9}
        for n in range(reviews.GOD_NODE_TOP_N)
    ]
    queue = _empty_queue() | {"low_confidence_claims": lows, "split_candidates": splits}
    monkeypatch.setattr(
        review_briefs,
        "_SURFACES",
        review_briefs._SURFACES
        | {
            "low_confidence_claims": lambda r, v: r,
            "split_candidates": lambda r, v: r,
        },
    )
    monkeypatch.setattr(
        review_briefs, "pending_reviews", lambda: {"low_confidence_claims": 731}
    )

    out = review_briefs.describe_review_queue(queue, None, limit=5)

    assert out["totals"]["low_confidence_claims"] == 731
    assert out["totals"]["split_candidates"] == reviews.GOD_NODE_TOP_N
    assert out["totals_capped"] == ["split_candidates"]
