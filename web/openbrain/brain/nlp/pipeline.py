# ABOUTME: spaCy adapter: loads the model and matches live brain entity names.
# ABOUTME: Converts a parsed Doc into the pure Tok list that surfaces.review consumes.
import logging
from collections import defaultdict
from collections.abc import Callable

import spacy
from spacy.matcher import PhraseMatcher

from openbrain.brain.liveness import LIVE_ENTITY_SQL
from openbrain.brain.nlp.surfaces import REVIEWED_KINDS, Tok, Verdict, review

logger = logging.getLogger("openbrain.brain.consolidation")


_LIVE_E = LIVE_ENTITY_SQL.format(alias="e")


class ModelNotInstalled(RuntimeError):
    pass


def load_known_names(cursor) -> list[tuple[str, str]]:
    cursor.execute(
        "select kind::text, name from ("
        "  select e.kind, e.canonical_name as name from brain.entities e"
        f"  where {_LIVE_E}"
        "  union"
        "  select e.kind, unnest(e.aliases) from brain.entities e"
        f"  where {_LIVE_E}"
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
    label. Each match carries its kind and whether the stored name starts with a
    capital (trusted). ``refresh`` rebuilds the matcher only when the set changed.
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
        groups: dict[str, list] = defaultdict(list)
        for kind, name in sorted(fresh):
            words = name.split()
            if words:
                key = f"{kind}:{int(words[0][:1].isupper())}"
                groups[key].append(self._nlp.make_doc(" ".join(words)))
        matcher = PhraseMatcher(self._nlp.vocab, attr="LOWER")
        for key, docs in groups.items():
            matcher.add(key, docs)
        self._matcher = matcher
        self.names = fresh
        return True

    def kinds_by_token(self, doc) -> tuple[dict[int, set], dict[int, set]]:
        known: dict[int, set] = defaultdict(set)
        trusted: dict[int, set] = defaultdict(set)
        for match_id, start, end in self._matcher(doc):
            kind, _, flag = self._nlp.vocab.strings[match_id].partition(":")
            for i in range(start, end):
                known[i].add(kind)
                if flag == "1":
                    trusted[i].add(kind)
        return known, trusted


def parse(nlp, text: str, known: KnownNames | None = None) -> list[Tok]:
    doc = nlp(text)
    known_kinds, trusted_kinds = known.kinds_by_token(doc) if known else ({}, {})
    return [
        Tok(
            t.text,
            t.pos_,
            t.ent_type_,
            t.idx,
            t.idx + len(t.text),
            frozenset(known_kinds.get(t.i, ())),
            frozenset(trusted_kinds.get(t.i, ())),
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
        try:
            with cursor_factory() as cursor:
                known.refresh(load_known_names(cursor))
        except Exception as err:  # noqa: BLE001 — stale names beat no review.
            logger.warning(
                "consolidation: known-name refresh failed, using the last set (%s)",
                type(err).__name__,
            )
        return make_reviewer(nlp, content, known)

    return _review
