# ABOUTME: Unit tests for the pure surface review rules (no spaCy import).
# ABOUTME: Tokens are hand-built so the decisions are tested without a model.
import subprocess
import sys

from openbrain.brain.nlp.surfaces import Tok, Verdict, review


def toks(text, spec):
    out = []
    pos = 0
    for word, tag, ent in spec:
        start = text.index(word, pos)
        out.append(Tok(word, tag, ent, start, start + len(word)))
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


def test_person_without_proper_noun_drops():
    text = "Spoke to the plumber"
    tokens = toks(text, [("the", "DET", ""), ("plumber", "NOUN", "")])
    verdict = review(tokens, text, "the plumber", "person")
    assert verdict == Verdict("drop", "the plumber", "no_proper_noun")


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
