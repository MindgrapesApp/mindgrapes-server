# ABOUTME: Pure decision rules that judge an extracted entity name against tokens.
# ABOUTME: Never imports spaCy; the pipeline adapts Docs into Tok lists.
import re
from dataclasses import dataclass
from typing import Literal

REVIEWED_KINDS = {"person", "org", "place", "event", "animal"}
KIND_LABELS = {
    "person": {"PERSON"},
    "org": {"ORG"},
    "place": {"GPE", "LOC", "FAC"},
    "event": {"EVENT"},
}


@dataclass(frozen=True)
class Tok:
    # ent_type is spaCy's own NER label. known_kinds lists the kinds of live entity
    # names this token sits inside; trusted_kinds the subset whose stored name
    # starts with a capital. They are kept apart from ent_type so a known name
    # never hides NER's label. Junk minted from open loops is stored lowercase
    # ("reconnect with Bo"), so only trusted names may protect a surface.
    text: str
    pos: str
    ent_type: str
    start: int
    end: int
    known_kinds: frozenset[str] = frozenset()
    trusted_kinds: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Verdict:
    action: Literal["keep", "repair", "drop"]
    surface: str
    reason: str
    flagged: bool = False


_NON_PROPER_POS = {
    "VERB",
    "AUX",
    "ADP",
    "PART",
    "DET",
    "SCONJ",
    "CCONJ",
    "PRON",
    "PUNCT",
}


def _capitalized(tok: Tok) -> bool:
    return tok.text[:1].isupper()


def _is_proper(tok: Tok) -> bool:
    if tok.pos == "PROPN":
        return True
    if not tok.known_kinds:
        return False
    # A capitalized word of a trusted name is a name even when the tagger calls it
    # a verb ("Rob Jones"); a lowercase or untrusted one is not ("reconnect").
    if tok.trusted_kinds and _capitalized(tok):
        return True
    return tok.pos not in _NON_PROPER_POS


def _ner_label(tok: Tok, kind: str) -> bool:
    labels = KIND_LABELS.get(kind)
    return bool(tok.ent_type) and (labels is None or tok.ent_type in labels)


def _has_label(tok: Tok, kind: str) -> bool:
    return kind in tok.known_kinds or _ner_label(tok, kind)


def _open_loop_shape(inside: list[Tok]) -> bool:
    if not inside:
        return False
    if inside[0].pos == "VERB":
        return True
    return len(inside) > 1 and inside[0].pos == "AUX" and inside[1].pos == "VERB"


def _labelled_first(tok: Tok, kind: str) -> bool:
    # A NER label compatible with the kind marks a real entity. So does a first
    # word of a trusted name of this kind, written capitalized ("Save the
    # Children"). Junk entities are known too, but stored lowercase, so untrusted.
    if _ner_label(tok, kind):
        return True
    return kind in tok.trusted_kinds and _capitalized(tok)


def _proper_runs(inside: list[Tok]) -> list[list[Tok]]:
    runs: list[list[Tok]] = []
    run: list[Tok] = []
    for tok in inside:
        if _is_proper(tok):
            run.append(tok)
        elif run:
            runs.append(run)
            run = []
    if run:
        runs.append(run)
    return runs


def _wrong_kind(tok: Tok, kind: str) -> bool:
    if _ner_label(tok, kind):
        return False
    if tok.ent_type:
        return True
    return bool(tok.known_kinds) and kind not in tok.known_kinds


def _repair_run(inside: list[Tok], kind: str) -> tuple[list[Tok], bool]:
    """Pick the run a surface repairs to, and whether the pick was ambiguous.

    Runs labelled or known as another kind are never picked ("Google" is not a
    person), nor are runs with no capital ("designer"). Runs with this kind's NER
    label win, then runs of a trusted name of this kind, then the rest. A tie for
    the longest candidate is ambiguous: the caller flags instead of guessing. A
    run covering the whole surface is no repair at all.
    """
    runs = [
        r
        for r in _proper_runs(inside)
        if any(_capitalized(t) for t in r) and not any(_wrong_kind(t, kind) for t in r)
    ]
    ner = [r for r in runs if any(_ner_label(t, kind) for t in r)]
    trusted = [r for r in runs if any(kind in t.trusted_kinds for t in r)]
    candidates = ner or trusted or runs
    if not candidates:
        return [], False
    longest = max(len(r) for r in candidates)
    best = [r for r in candidates if len(r) == longest]
    if len(best) > 1:
        return [], True
    if len(best[0]) == len(inside):
        return [], False
    return best[0], False


def _supported(inside: list[Tok], kind: str) -> bool:
    return any(_has_label(tok, kind) for tok in inside)


def _locate(
    tokens: list[Tok], text: str, surface: str, kind: str
) -> tuple[int, int] | None:
    if not surface:
        return None
    starts = {t.start for t in tokens}
    ends = {t.end for t in tokens}
    aligned = [
        (m.start(), m.end())
        for m in re.finditer(re.escape(surface), text, re.IGNORECASE)
        if m.start() in starts and m.end() in ends
    ]
    for begin, end in aligned:
        inside = [t for t in tokens if t.start >= begin and t.end <= end]
        if any(_is_proper(t) or _has_label(t, kind) for t in inside):
            return begin, end
    return aligned[0] if aligned else None


def review(tokens: list[Tok], text: str, surface: str, kind: str) -> Verdict:
    if kind not in REVIEWED_KINDS:
        return Verdict("keep", surface, "kind_not_reviewed")
    span = _locate(tokens, text, surface, kind)
    if span is None:
        return Verdict("keep", surface, "surface_not_found")
    begin, end = span
    inside = [t for t in tokens if t.start >= begin and t.end <= end]

    if _open_loop_shape(inside) and not _labelled_first(inside[0], kind):
        run, ambiguous = _repair_run(inside, kind)
        if ambiguous:
            return Verdict("keep", surface, "ambiguous_repair", flagged=True)
        if run:
            return Verdict(
                "repair", text[run[0].start : run[-1].end], "open_loop_shape"
            )
        if not inside[0].known_kinds:
            if kind == "person":
                return Verdict("drop", surface, "open_loop_shape")
            return Verdict("keep", surface, "open_loop_shape", flagged=True)
    if kind == "person" and not any(_is_proper(t) for t in inside):
        return Verdict("keep", surface, "no_proper_noun", flagged=True)
    if not _supported(inside, kind):
        return Verdict("keep", surface, "kind_unsupported", flagged=True)
    return Verdict("keep", surface, "ok")
