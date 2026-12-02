# ABOUTME: spaCy adapter: loads the model with an EntityRuler of live brain entities.
# ABOUTME: Converts a parsed Doc into the pure Tok list that surfaces.review consumes.
from collections.abc import Callable

import spacy

from openbrain.brain.nlp.surfaces import KNOWN, REVIEWED_KINDS, Tok, Verdict, review


class ModelNotInstalled(RuntimeError):
    pass


def load_known_names(cursor) -> list[tuple[str, str]]:
    cursor.execute(
        "select kind::text, name from ("
        "  select kind, canonical_name as name from brain.entities"
        "  where merged_into is null"
        "  union"
        "  select kind, unnest(aliases) from brain.entities"
        "  where merged_into is null"
        ") n where kind::text = any(%s) and btrim(name) <> '' order by 1, 2",
        [sorted(REVIEWED_KINDS)],
    )
    return [(kind, name) for kind, name in cursor.fetchall()]


def load_pipeline(model_name: str, known_names: list[tuple[str, str]]):
    try:
        nlp = spacy.load(model_name)
    except OSError as exc:
        raise ModelNotInstalled(model_name) from exc
    patterns = []
    for _kind, name in known_names:
        pattern = [{"LOWER": t.lower_} for t in nlp.tokenizer(name) if not t.is_space]
        if pattern:
            patterns.append({"label": KNOWN, "pattern": pattern})
    if patterns:
        ruler = nlp.add_pipe("entity_ruler", before="ner")
        ruler.add_patterns(patterns)
    return nlp


def make_reviewer(nlp, text: str) -> Callable[[str, str], Verdict]:
    doc = nlp(text)
    tokens = [
        Tok(t.text, t.pos_, t.ent_type_, t.idx, t.idx + len(t.text)) for t in doc
    ]
    return lambda surface, kind: review(tokens, text, surface, kind)
