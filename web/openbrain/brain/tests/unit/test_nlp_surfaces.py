# ABOUTME: Unit tests for the pure surface review rules (no spaCy import).
# ABOUTME: Tokens are hand-built so the decisions are tested without a model.
import subprocess
import sys

from openbrain.brain.nlp.surfaces import Tok, Verdict, review


def toks(text, spec):
    # ent "KNOWN" marks a token matched by a live entity name; "KNOWN+LABEL"
    # marks one that is known and also carries a NER label. A fourth element,
    # when present, says whether the token starts a sentence.
    out = []
    pos = 0
    for word, tag, ent, *rest in spec:
        start = text.index(word, pos)
        known = ent.startswith("KNOWN")
        label = ent.partition("+")[2] if known else ent
        sent_start = bool(rest and rest[0])
        out.append(Tok(word, tag, label, start, start + len(word), known, sent_start))
        pos = start + len(word)
    return out


def test_verb_led_person_surface_repairs_to_proper_noun():
    text = "Need to reconnect with Dana soon"
    tokens = toks(
        text,
        [
            ("Need", "VERB", ""),
            ("to", "PART", ""),
            ("reconnect", "VERB", ""),
            ("with", "ADP", ""),
            ("Dana", "PROPN", "PERSON"),
            ("soon", "ADV", ""),
        ],
    )
    verdict = review(tokens, text, "reconnect with Dana", "person")
    assert verdict == Verdict("repair", "Dana", "open_loop_shape")


def test_verb_led_surface_without_proper_noun_drops():
    text = "Remember to follow up next week"
    tokens = toks(
        text,
        [
            ("Remember", "VERB", ""),
            ("to", "PART", ""),
            ("follow", "VERB", ""),
            ("up", "ADP", ""),
            ("next", "ADJ", ""),
            ("week", "NOUN", ""),
        ],
    )
    verdict = review(tokens, text, "follow up next week", "person")
    assert verdict.action == "drop"
    assert verdict.reason == "open_loop_shape"


def test_aux_then_verb_counts_as_open_loop_shape():
    text = "Must call Dana"
    tokens = toks(
        text,
        [("Must", "AUX", ""), ("call", "VERB", ""), ("Dana", "PROPN", "PERSON")],
    )
    verdict = review(tokens, text, "Must call Dana", "person")
    assert verdict == Verdict("repair", "Dana", "open_loop_shape")


# Controller-ruled change (#129 F8): a non-verb-led person without a proper noun
# is kept and flagged, not dropped.
def test_person_without_proper_noun_is_kept_and_flagged():
    text = "Spoke to the plumber"
    tokens = toks(text, [("the", "DET", ""), ("plumber", "NOUN", "")])
    verdict = review(tokens, text, "the plumber", "person")
    assert verdict == Verdict("keep", "the plumber", "no_proper_noun", flagged=True)


def test_lowercase_known_entity_is_kept():
    text = "talked to dana today"
    tokens = toks(text, [("dana", "NOUN", "KNOWN")])
    verdict = review(tokens, text, "dana", "person")
    assert verdict.action == "keep"
    assert not verdict.flagged


def test_org_without_org_span_is_flagged_not_dropped():
    text = "Met with Acme yesterday"
    tokens = toks(text, [("Acme", "PROPN", "")])
    verdict = review(tokens, text, "Acme", "org")
    assert verdict == Verdict("keep", "Acme", "kind_unsupported", flagged=True)


def test_org_with_org_span_is_kept_unflagged():
    text = "Met with Acme yesterday"
    tokens = toks(text, [("Acme", "PROPN", "ORG")])
    verdict = review(tokens, text, "Acme", "org")
    assert not verdict.flagged


def test_concept_is_never_reviewed():
    text = "Thinking about reconnect plans"
    tokens = toks(text, [("reconnect", "VERB", "")])
    assert review(tokens, text, "reconnect", "concept").action == "keep"


def test_surface_absent_from_text_is_kept():
    text = "Met with Dana"
    tokens = toks(text, [("Dana", "PROPN", "PERSON")])
    verdict = review(tokens, text, "Dana Smith", "person")
    assert verdict.action == "keep"
    assert not verdict.flagged


def test_surface_location_is_case_insensitive():
    text = "Met with DANA today"
    tokens = toks(text, [("DANA", "PROPN", "PERSON")])
    assert review(tokens, text, "dana", "person").action == "keep"


def test_module_does_not_import_spacy():
    code = "import openbrain.brain.nlp.surfaces, sys; assert 'spacy' not in sys.modules"
    subprocess.run([sys.executable, "-c", code], check=True)


def test_mid_token_match_is_kept_not_dropped():
    text = "talked to Danaher today"
    tokens = toks(text, [("Danaher", "PROPN", "ORG")])
    verdict = review(tokens, text, "Dana", "person")
    assert verdict == Verdict("keep", "Dana", "surface_not_found")


def test_later_token_aligned_occurrence_is_used():
    text = "Jodana said to reconnect with Dana"
    tokens = toks(
        text,
        [
            ("Jodana", "PROPN", ""),
            ("said", "VERB", ""),
            ("to", "PART", ""),
            ("reconnect", "VERB", ""),
            ("with", "ADP", ""),
            ("Dana", "PROPN", "PERSON"),
        ],
    )
    verdict = review(tokens, text, "Dana", "person")
    assert verdict.action == "keep"
    assert verdict.reason == "ok"


def test_known_junk_entity_repairs_to_its_proper_run():
    text = "Need to reconnect with Dana soon"
    tokens = toks(
        text,
        [
            ("reconnect", "VERB", "KNOWN"),
            ("with", "ADP", "KNOWN"),
            ("Dana", "PROPN", "KNOWN"),
        ],
    )
    verdict = review(tokens, text, "reconnect with Dana", "person")
    assert verdict == Verdict("repair", "Dana", "open_loop_shape")


def test_locate_prefers_the_occurrence_with_a_proper_token():
    text = "Mark the calendar. Lunch with Mark on Friday."
    tokens = toks(
        text,
        [
            ("Mark", "VERB", ""),
            ("the", "DET", ""),
            ("calendar", "NOUN", ""),
            ("Lunch", "NOUN", ""),
            ("with", "ADP", ""),
            ("Mark", "PROPN", "PERSON"),
        ],
    )
    # second "Mark" starts after the first; toks() finds occurrences in order
    verdict = review(tokens, text, "Mark", "person")
    assert verdict == Verdict("keep", "Mark", "ok")


def test_locate_falls_back_to_first_aligned_match():
    text = "Mark the calendar. Mark it done."
    tokens = toks(
        text,
        [("Mark", "VERB", ""), ("the", "DET", ""), ("Mark", "VERB", "")],
    )
    verdict = review(tokens, text, "Mark", "person")
    assert verdict == Verdict("drop", "Mark", "open_loop_shape")


def test_non_person_open_loop_without_proper_run_is_flagged_keep():
    text = "Save the Children is a charity"
    tokens = toks(
        text,
        [("Save", "VERB", ""), ("the", "DET", ""), ("Children", "NOUN", "")],
    )
    verdict = review(tokens, text, "Save the Children", "org")
    assert verdict == Verdict("keep", "Save the Children", "open_loop_shape", True)


def test_org_with_labelled_first_token_skips_open_loop_rule():
    text = "Save the Children is a charity"
    tokens = toks(
        text,
        [("Save", "VERB", "ORG"), ("the", "DET", "ORG"), ("Children", "NOUN", "ORG")],
    )
    verdict = review(tokens, text, "Save the Children", "org")
    assert verdict == Verdict("keep", "Save the Children", "ok")


def test_known_first_token_skips_open_loop_rule_when_no_proper_run():
    # A known entity whose words are all non-proper POS has nothing to repair to.
    text = "Take the Lead is a charity"
    tokens = toks(
        text,
        [("Take", "VERB", "KNOWN"), ("the", "DET", "KNOWN"), ("Lead", "VERB", "KNOWN")],
    )
    verdict = review(tokens, text, "Take the Lead", "org")
    assert verdict == Verdict("keep", "Take the Lead", "ok")


def test_non_person_open_loop_with_proper_run_still_repairs():
    text = "Visit Acme Corp today"
    tokens = toks(
        text,
        [("Visit", "VERB", ""), ("Acme", "PROPN", ""), ("Corp", "PROPN", "")],
    )
    verdict = review(tokens, text, "Visit Acme Corp", "org")
    assert verdict == Verdict("repair", "Acme Corp", "open_loop_shape")


def test_known_org_with_known_tail_is_kept_whole():
    text = "Donated to Save the Children today"
    tokens = toks(
        text,
        [
            ("Save", "VERB", "KNOWN"),
            ("the", "DET", "KNOWN"),
            ("Children", "NOUN", "KNOWN"),
        ],
    )
    verdict = review(tokens, text, "Save the Children", "org")
    assert verdict == Verdict("keep", "Save the Children", "ok")


def test_known_org_with_punctuation_is_kept_whole():
    text = "Donated to Make-A-Wish today"
    tokens = toks(
        text,
        [
            ("Make", "VERB", "KNOWN"),
            ("-", "PUNCT", "KNOWN"),
            ("A", "DET", "KNOWN"),
            ("-", "PUNCT", "KNOWN"),
            ("Wish", "PROPN", "KNOWN"),
        ],
    )
    verdict = review(tokens, text, "Make-A-Wish", "org")
    assert verdict == Verdict("keep", "Make-A-Wish", "ok")


def test_repair_run_never_includes_punctuation():
    text = "Call - Dana today"
    tokens = toks(
        text,
        [("Call", "VERB", ""), ("-", "PUNCT", "KNOWN"), ("Dana", "PROPN", "")],
    )
    verdict = review(tokens, text, "Call - Dana", "person")
    assert verdict == Verdict("repair", "Dana", "open_loop_shape")


def test_repair_prefers_the_run_labelled_for_the_kind():
    text = "ask Google about Sarah today"
    tokens = toks(
        text,
        [
            ("ask", "VERB", ""),
            ("Google", "PROPN", "ORG"),
            ("about", "ADP", ""),
            ("Sarah", "PROPN", "PERSON"),
            ("today", "NOUN", ""),
        ],
    )
    verdict = review(tokens, text, "ask Google about Sarah", "person")
    assert verdict == Verdict("repair", "Sarah", "open_loop_shape")


def test_repair_never_picks_a_run_labelled_for_another_kind():
    text = "ask Google about it"
    tokens = toks(
        text,
        [
            ("ask", "VERB", ""),
            ("Google", "PROPN", "ORG"),
            ("about", "ADP", ""),
            ("it", "PRON", ""),
        ],
    )
    verdict = review(tokens, text, "ask Google about it", "person")
    assert verdict.action != "repair"


def test_tied_unlabelled_runs_are_flagged_not_repaired():
    text = "ask Google about Sarah today"
    tokens = toks(
        text,
        [
            ("ask", "VERB", ""),
            ("Google", "PROPN", ""),
            ("about", "ADP", ""),
            ("Sarah", "PROPN", ""),
            ("today", "NOUN", ""),
        ],
    )
    verdict = review(tokens, text, "ask Google about Sarah", "person")
    assert verdict == Verdict(
        "keep", "ask Google about Sarah", "ambiguous_repair", flagged=True
    )


def test_known_junk_place_repairs_instead_of_being_protected():
    text = "Need to head to Boston on Monday"
    tokens = toks(
        text,
        [
            ("head", "VERB", "KNOWN"),
            ("to", "ADP", "KNOWN"),
            ("Boston", "PROPN", "KNOWN+GPE"),
        ],
    )
    verdict = review(tokens, text, "head to Boston", "place")
    assert verdict == Verdict("repair", "Boston", "open_loop_shape")


def test_known_person_keeps_its_ner_label_and_stays_whole():
    text = "Rob Jones called about the lease"
    tokens = toks(
        text,
        [
            ("Rob", "VERB", "KNOWN+PERSON", True),
            ("Jones", "PROPN", "KNOWN+PERSON"),
            ("called", "VERB", ""),
        ],
    )
    verdict = review(tokens, text, "Rob Jones", "person")
    assert verdict == Verdict("keep", "Rob Jones", "ok")


def test_known_person_missed_by_ner_is_not_cut_to_last_name():
    text = "Rob Jones called about the lease"
    tokens = toks(
        text,
        [
            ("Rob", "VERB", "KNOWN", True),
            ("Jones", "PROPN", "KNOWN"),
            ("called", "VERB", ""),
        ],
    )
    verdict = review(tokens, text, "Rob Jones", "person")
    assert verdict == Verdict("keep", "Rob Jones", "ok")


def test_sentence_initial_known_junk_repairs_to_the_ner_person():
    text = "Reconnect with Bo next week"
    tokens = toks(
        text,
        [
            ("Reconnect", "VERB", "KNOWN", True),
            ("with", "ADP", "KNOWN"),
            ("Bo", "PROPN", "KNOWN+PERSON"),
        ],
    )
    verdict = review(tokens, text, "Reconnect with Bo", "person")
    assert verdict == Verdict("repair", "Bo", "open_loop_shape")


def test_sentence_initial_capital_alone_does_not_protect_a_known_name():
    text = "Head to Boston on Monday"
    tokens = toks(
        text,
        [
            ("Head", "VERB", "KNOWN", True),
            ("to", "ADP", "KNOWN"),
            ("Boston", "PROPN", "KNOWN+GPE"),
        ],
    )
    verdict = review(tokens, text, "Head to Boston", "place")
    assert verdict == Verdict("repair", "Boston", "open_loop_shape")
