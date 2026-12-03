# ABOUTME: spaCy adapter: loads the model and matches live brain entity names.
# ABOUTME: Converts a parsed Doc into the pure Tok list that surfaces.review consumes.
from collections.abc import Callable

import spacy
from spacy.matcher import PhraseMatcher

from openbrain.brain.nlp.surfaces import REVIEWED_KINDS, Tok, Verdict, review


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


def load_pipeline(model_name: str):
    try:
        return spacy.load(model_name)
    except OSError as exc:
        raise ModelNotInstalled(model_name) from exc


class KnownNames:
    """Live entity names, matched case-insensitively without touching doc.ents.

    Kept apart from spaCy's NER so a known name never replaces its PERSON or ORG
    label. ``refresh`` rebuilds the matcher only when the name set changed.
    """

    def __init__(self, nlp, names: list[tuple[str, str]]):
        self._nlp = nlp
        self.names: frozenset[tuple[str, str]] = frozenset()
        self._matcher = PhraseMatcher(nlp.vocab, attr="LOWER")
        self.refresh(names)

    def refresh(self, names: list[tuple[str, str]]) -> bool:
        fresh = frozenset(names)
        if fresh == self.names:
            return False
        matcher = PhraseMatcher(self._nlp.vocab, attr="LOWER")
        docs = [self._nlp.make_doc(name) for _kind, name in sorted(fresh)]
        docs = [d for d in docs if len(d)]
        if docs:
            matcher.add("KNOWN", docs)
        self._matcher = matcher
        self.names = fresh
        return True

    def token_indexes(self, doc) -> set[int]:
        return {i for _id, start, end in self._matcher(doc) for i in range(start, end)}


def parse(nlp, text: str, known: KnownNames | None = None) -> list[Tok]:
    doc = nlp(text)
    marked = known.token_indexes(doc) if known is not None else set()
    return [
        Tok(
            t.text,
            t.pos_,
            t.ent_type_,
            t.idx,
            t.idx + len(t.text),
            t.i in marked,
            bool(t.is_sent_start),
        )
        for t in doc
    ]


def make_reviewer(
    nlp, text: str, known: KnownNames | None = None
) -> Callable[[str, str], Verdict]:
    tokens = parse(nlp, text, known)
    return lambda surface, kind: review(tokens, text, surface, kind)


def db_reviewer(nlp, known: KnownNames, cursor_factory):
    """Build the per-experience review hook, refreshing known names each time.

    Entities minted after the worker started (including by earlier experiences)
    must count as known for the next one.
    """

    def _review(content: str) -> Callable[[str, str], Verdict]:
        with cursor_factory() as cursor:
            known.refresh(load_known_names(cursor))
        return make_reviewer(nlp, content, known)

    return _review
