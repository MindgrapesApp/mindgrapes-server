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


def _is_proper(tok: Tok) -> bool:
    return tok.pos == "PROPN" or tok.ent_type == KNOWN


def _open_loop_shape(inside: list[Tok]) -> bool:
    if not inside:
        return False
    if inside[0].pos == "VERB":
        return True
    return len(inside) > 1 and inside[0].pos == "AUX" and inside[1].pos == "VERB"


def _longest_proper_run(inside: list[Tok]) -> list[Tok]:
    best: list[Tok] = []
    run: list[Tok] = []
    for tok in inside:
        if _is_proper(tok):
            run.append(tok)
            if len(run) > len(best):
                best = list(run)
        else:
            run = []
    return best


def _supported(inside: list[Tok], kind: str) -> bool:
    labels = KIND_LABELS.get(kind)
    for tok in inside:
        if tok.ent_type == KNOWN:
            return True
        if tok.ent_type and (labels is None or tok.ent_type in labels):
            return True
    return False


def _locate(tokens: list[Tok], text: str, surface: str) -> tuple[int, int] | None:
    if not surface:
        return None
    starts = {t.start for t in tokens}
    ends = {t.end for t in tokens}
    for m in re.finditer(re.escape(surface), text, re.IGNORECASE):
        if m.start() in starts and m.end() in ends:
            return m.start(), m.end()
    return None


def review(tokens: list[Tok], text: str, surface: str, kind: str) -> Verdict:
    if kind not in REVIEWED_KINDS:
        return Verdict("keep", surface, "kind_not_reviewed")
    span = _locate(tokens, text, surface)
    if span is None:
        return Verdict("keep", surface, "surface_not_found")
    begin, end = span
    inside = [t for t in tokens if t.start >= begin and t.end <= end]

    if _open_loop_shape(inside):
        run = _longest_proper_run(inside)
        if not run:
            return Verdict("drop", surface, "open_loop_shape")
        return Verdict("repair", text[run[0].start : run[-1].end], "open_loop_shape")
    if kind == "person" and not any(_is_proper(t) for t in inside):
        return Verdict("drop", surface, "no_proper_noun")
    if not _supported(inside, kind):
        return Verdict("keep", surface, "kind_unsupported", flagged=True)
    return Verdict("keep", surface, "ok")
