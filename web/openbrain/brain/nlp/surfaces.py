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
KNOWN = "KNOWN"


@dataclass(frozen=True)
class Tok:
    text: str
    pos: str
    ent_type: str
    start: int
    end: int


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


def _is_proper(tok: Tok) -> bool:
    if tok.pos == "PROPN":
        return True
    return tok.ent_type == KNOWN and tok.pos not in _NON_PROPER_POS


def _has_label(tok: Tok, kind: str) -> bool:
    if tok.ent_type == KNOWN:
        return True
    labels = KIND_LABELS.get(kind)
    return bool(tok.ent_type) and (labels is None or tok.ent_type in labels)


def _open_loop_shape(inside: list[Tok]) -> bool:
    if not inside:
        return False
    if inside[0].pos == "VERB":
        return True
    return len(inside) > 1 and inside[0].pos == "AUX" and inside[1].pos == "VERB"


def _labelled_first(tok: Tok, kind: str) -> bool:
    # A NER label compatible with the kind marks a real entity. For non-person
    # kinds a KNOWN first word counts too ("Save the Children" must stay whole).
    # For persons it does not: a known junk entity ("reconnect with Dana") is KNOWN
    # on every token, so a KNOWN first word only skips the rule when there is no
    # proper run to repair.
    return _has_label(tok, kind) and (tok.ent_type != KNOWN or kind != "person")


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
    return bool(tok.ent_type) and not _has_label(tok, kind)


def _repair_run(inside: list[Tok], kind: str) -> tuple[list[Tok], bool]:
    """Pick the run a surface repairs to, and whether the pick was ambiguous.

    Runs carrying another kind's NER label are never picked ("Google" is not a
    person). Runs labelled for this kind win over unlabelled ones. A tie for the
    longest candidate is ambiguous: the caller flags instead of guessing.
    """
    runs = [r for r in _proper_runs(inside) if not any(_wrong_kind(t, kind) for t in r)]
    labelled = [r for r in runs if any(_has_label(t, kind) for t in r)]
    candidates = labelled or runs
    if not candidates:
        return [], False
    longest = max(len(r) for r in candidates)
    best = [r for r in candidates if len(r) == longest]
    if len(best) > 1:
        return [], True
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
        if inside[0].ent_type != KNOWN:
            if kind == "person":
                return Verdict("drop", surface, "open_loop_shape")
            return Verdict("keep", surface, "open_loop_shape", flagged=True)
    if kind == "person" and not any(_is_proper(t) for t in inside):
        return Verdict("keep", surface, "no_proper_noun", flagged=True)
    if not _supported(inside, kind):
        return Verdict("keep", surface, "kind_unsupported", flagged=True)
    return Verdict("keep", surface, "ok")
