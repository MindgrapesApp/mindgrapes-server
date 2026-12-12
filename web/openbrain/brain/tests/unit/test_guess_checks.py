# ABOUTME: Unit tests for the provisional-bind checklist logic: suspicion flags, grouping, ordering (#143 S3).
# ABOUTME: Uses production-shaped guesses (names made up); asserts flag kinds, not reason wording, except computed words.
import pytest

from openbrain.brain.services.guess_checks import (
    bind_key,
    group_binds,
    group_key,
    suspicion,
)

WRONG_HARD = [
    ("iOS 26", "iOS 27", "numbers"),
    ("2026-03-25", "2026-06-25", "numbers"),
    (".env.clipdish-prod", ".env.clipdish-dev", "swapped"),
    ("Ann-Bea Acme meeting", "ACME Zenith meeting", "swapped"),
    (
        "View component with absoluteFill style on React Native Fabric",
        "Image with absoluteFill style on React Native Fabric",
        "swapped",
    ),
]

RIGHT = [
    ("POST /capture", "POST /capture endpoint"),
    ("scheduling next roundtable", "schedule next roundtable"),
    ("recommender vendors", "recommender vendor"),
    ("Ada Lovelace", "ada lovelace"),
    ("Acme meetings", "Acme meeting"),
    ("vector embeddings", "vector embedding"),
    ("entities table", "entity table"),
    ("dependencies audit", "dependency audit"),
    ("release planning", "release plan"),
    ("shipping checklist", "ship checklist"),
    ("processes doc", "process doc"),
]


@pytest.mark.parametrize(("surface", "guessed", "kind"), WRONG_HARD)
def test_hard_flags_on_real_wrong_guesses(surface, guessed, kind):
    flag = suspicion(surface, guessed)
    assert flag is not None
    assert flag["kind"] == kind
    assert flag["hard"] is True
    assert flag["reason"]


def test_part_of_whole_is_a_soft_flag():
    flag = suspicion("Elite Dangerous", "Elite Dangerous galaxy map")
    assert flag["kind"] == "part"
    assert flag["hard"] is False
    assert suspicion("Elite Dangerous galaxy map", "Elite Dangerous")["kind"] == "part"


@pytest.mark.parametrize(("surface", "guessed"), RIGHT)
def test_no_flag_on_real_right_guesses(surface, guessed):
    assert suspicion(surface, guessed) is None


def test_swapped_reason_names_the_differing_words():
    reason = suspicion(".env.clipdish-prod", ".env.clipdish-dev")["reason"]
    assert "'prod'" in reason and "'dev'" in reason


def test_numbers_reason_names_the_differing_numbers():
    reason = suspicion("iOS 26", "iOS 27")["reason"]
    assert "26" in reason and "27" in reason


def test_missing_name_is_not_flagged():
    assert suspicion("Ada", None) is None
    assert suspicion("", "Ada") is None


def test_group_key_ignores_case_and_outer_space():
    assert group_key("  Elite Dangerous ", "e-1") == group_key("elite dangerous", "e-1")
    assert group_key("Elite Dangerous", "e-1") != group_key("Elite Dangerous", "e-2")


def test_group_key_keeps_kinds_apart():
    assert group_key("Mercury", "e-1", "person") != group_key("Mercury", "e-1", "place")
    assert bind_key(_bind("t", "Mercury", "e-1", "m", kind="person")) == group_key(
        "mercury", "e-1", "person"
    )


def test_group_binds_never_mixes_entity_kinds():
    groups = group_binds(
        [
            _bind("t1", "Mercury", "e-1", "Mercury", kind="person"),
            _bind("t2", "Mercury", "e-1", "Mercury", kind="place"),
        ]
    )
    assert sorted(tuple(g["tokens"]) for g in groups) == [("t1",), ("t2",)]


def _bind(token, surface, guessed_id, guessed_name, kind="concept"):
    return {
        "token": token,
        "surface": surface,
        "guessed_id": guessed_id,
        "guessed_name": guessed_name,
        "entity_kind": kind,
        "experience_id": f"x-{token}",
    }


def test_group_binds_collapses_same_surface_and_guess():
    groups = group_binds(
        [
            _bind("t1", "Elite Dangerous", "e-1", "Elite Dangerous galaxy map"),
            _bind("t2", "elite dangerous ", "e-1", "Elite Dangerous galaxy map"),
            _bind("t3", "Elite Dangerous", "e-2", "Elite Dangerous"),
        ]
    )
    by_tokens = {tuple(g["tokens"]) for g in groups}
    assert by_tokens == {("t1", "t2"), ("t3",)}
    elite = next(g for g in groups if g["tokens"] == ["t1", "t2"])
    assert elite["count"] == 2
    assert elite["experience_ids"] == ["x-t1", "x-t2"]


def test_group_binds_orders_hard_first_then_by_size_part_earns_no_priority():
    groups = group_binds(
        [
            _bind("ok1", "POST /capture", "e-1", "POST /capture endpoint"),
            _bind("ok2", "recommender vendors", "e-2", "recommender vendor"),
            _bind("ok3", "recommender vendors", "e-2", "recommender vendor"),
            _bind("part", "Elite Dangerous", "e-3", "Elite Dangerous galaxy map"),
            _bind("hard1", "iOS 26", "e-4", "iOS 27"),
            _bind("hard2", ".env.prod", "e-5", ".env.dev"),
            _bind("hard3", ".env.prod", "e-5", ".env.dev"),
        ]
    )
    assert [g["tokens"][0] for g in groups] == ["hard2", "hard1", "ok2", "part", "ok1"]


def test_only_hard_flags_start_marked():
    groups = group_binds(
        [
            _bind("hard", "iOS 26", "e-4", "iOS 27"),
            _bind("part", "Elite Dangerous", "e-3", "Elite Dangerous galaxy map"),
            _bind("ok", "POST /capture", "e-1", "POST /capture endpoint"),
        ]
    )
    marked = {g["tokens"][0]: g["marked"] for g in groups}
    assert marked == {"hard": True, "part": False, "ok": False}


# A fixed sample shaped like real production guesses (names made up) (#143 S3 follow-up): the flags they
# must and must not get. Part fired on 71% of 560 guesses, so it is only a hint.
PRODUCTION_HARD = [
    ("iOS 26", "iOS 27"),
    ("issue #123", "issue #23"),
    ("Claude Opus 4.6", "Claude Opus 4.7"),
    ("PostgreSQL", "PostgresML"),
    (".env.clipdish-prod", ".env.clipdish-dev"),
    ("Conservative companies", "Innovative companies"),
]

PRODUCTION_NOT_HARD = [
    ("JaneDoe", "Jane Doe"),
    ("Mailjawn", "Mailjawn server"),
    ("ClipDish iOS client", "ClipDish iOS"),
    ("recommender vendors", "recommender vendor"),
    ("the city", "city"),
    ("TheKitchenSink", "TheKitchenSink package"),
    ("share_recipe.py", "shareRecipe"),
]


@pytest.mark.parametrize(("surface", "guessed"), PRODUCTION_HARD)
def test_production_sample_hard_flags(surface, guessed):
    flag = suspicion(surface, guessed)
    assert flag is not None and flag["hard"] is True


@pytest.mark.parametrize(("surface", "guessed"), PRODUCTION_NOT_HARD)
def test_production_sample_not_hard(surface, guessed):
    flag = suspicion(surface, guessed)
    assert flag is None or flag["hard"] is False


@pytest.mark.parametrize(
    ("surface", "guessed"),
    [("JaneDoe", "Jane Doe"), ("share-recipe", "Share Recipe")],
)
def test_names_equal_ignoring_case_and_punctuation_are_not_flagged(surface, guessed):
    assert suspicion(surface, guessed) is None


def test_production_sample_none_start_marked_unless_hard():
    binds = [
        _bind(f"t{i}", s, f"e{i}", g)
        for i, (s, g) in enumerate(PRODUCTION_HARD + PRODUCTION_NOT_HARD)
    ]
    marked = {g["tokens"][0] for g in group_binds(binds) if g["marked"]}
    assert marked == {f"t{i}" for i in range(len(PRODUCTION_HARD))}


@pytest.mark.parametrize(
    ("surface", "guessed"),
    [
        ("Step ①", "Step 2"),
        ("km ²", "km 3"),
        ("9" * 5000, "1"),
        ("build " + "9" * 5000, "build " + "8" * 5000),
        ("é" * 20000, "ü" * 20000),
        ("Step ①", None),
        (None, None),
        ("", ""),
    ],
    ids=[
        "circled-digit",
        "superscript",
        "5000-digits",
        "two-5000-digit-runs",
        "long-unicode",
        "none-guessed",
        "both-none",
        "both-empty",
    ],
)
def test_suspicion_never_raises_on_odd_names(surface, guessed):
    flag = suspicion(surface, guessed)
    assert flag is None or flag["kind"] in {"numbers", "swapped", "part"}


def test_long_digit_runs_still_compare_as_numbers():
    flag = suspicion("build " + "9" * 5000, "build " + "8" * 5000)
    assert flag is not None and flag["kind"] == "numbers"


def test_leading_zeros_compare_equal():
    assert suspicion("iOS 026", "iOS 26") is None


def test_words_that_start_with_a_digit_are_not_numbers():
    flag = suspicion("4k export", "4k export 2")
    assert flag is not None and flag["kind"] == "part"


# Precision follow-up: shapes that were hard-flagged in production although the
# guess was right. Each must stay off the pre-ticked (hard) list.
RIGHT_BUT_WERE_HARD = [
    ("Phase 5 cutover", "Phase 5 cutover (2026-05-08)"),  # one side only adds a number
    ("WPD-2432", "WPD-2432 #45"),
    ("2026.6.2 tag", "v2026.6.2 tag"),  # version prefix
    ("Café Séc", "Cafe Sec"),  # accents only
    ("WEB-DL release", "WEB-DL releases"),  # plural after a hyphen
    ("zero velocity each step", "zero velocity per step"),  # filler words
    ("resolveUiView.ts", "resolveUiView helper"),  # file extension
    ("design rules", "DESIGN_RULES.md"),
]


@pytest.mark.parametrize(("surface", "guessed"), RIGHT_BUT_WERE_HARD)
def test_right_guess_shapes_are_not_hard(surface, guessed):
    flag = suspicion(surface, guessed)
    assert flag is None or flag["hard"] is False


@pytest.mark.parametrize(
    ("surface", "guessed"),
    [
        ("PR #557", "PR #558"),
        ("v2026.6.1 tag", "v2026.6.2 tag"),
        ("plan-07", "plan-06"),
    ],
)
def test_numbers_on_both_sides_that_differ_stay_hard(surface, guessed):
    flag = suspicion(surface, guessed)
    assert flag is not None and flag["kind"] == "numbers" and flag["hard"] is True
