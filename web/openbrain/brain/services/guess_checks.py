# ABOUTME: Pure logic for the provisional-bind checklist on /review (#143 S3): suspicion flags,
# ABOUTME: grouping identical guesses, and the order rows are shown in. No DB, no Django.
"""Suspicion flags and grouping for provisional binds (guessed entity links).

suspicion() compares the name a note used (the surface) with the entity it was
guessed to be and returns a flag dict ({"kind", "reason", "hard"}) or None:

- numbers: each name carries a number the other lacks (iOS 26 / iOS 27).
- swapped: after casefolding, a light stem and dropping generic words, each
  name has a word the other lacks (prod / dev, View component / Image).
- part: one name is the other plus extra words (Elite Dangerous / Elite
  Dangerous galaxy map). Softer than the other two: a hint only, it neither
  pre-marks the row nor sorts it first, because most such guesses are right.

Case, plural and verb-form differences (vendors / vendor, scheduling /
schedule), generic qualifiers (endpoint, framework, app), and names equal
once case and punctuation are ignored (JaneDoe / Jane Doe) never
flag. camelCase is split into words before comparing.
"""

import re
import unicodedata

_WORD = re.compile(r"[^\W_]+")
# camelCase and PascalCase boundaries: JaneDoe, shareRecipe, PostgreSQL.
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_NON_ALNUM = re.compile(r"[^0-9a-z]+")
_ASCII_DIGITS = re.compile(r"[0-9]+")
# A version number: v2026 names the same number as 2026.
_VERSION = re.compile(r"v([0-9]+)")
# Longer words are cut before stemming; no real name word comes close.
_MAX_WORD = 64
_SUFFIXES = ("ing", "ed", "s")
# "es" is a suffix only after these endings (processes, boxes); elsewhere just "s" is (releases).
_ES_AFTER = ("ss", "x", "z", "ch", "sh")

# Words that qualify a name without changing what it names.
_GENERIC = {
    "a",
    "an",
    "the",
    "of",
    "app",
    "application",
    "endpoint",
    "framework",
    "library",
    "api",
    "service",
    "tool",
    "platform",
    "project",
    "system",
    "module",
    "package",
    "sdk",
    # Filler that joins words without changing what a name points at.
    "and",
    "at",
    "by",
    "each",
    "for",
    "from",
    "in",
    "on",
    "per",
    "to",
    "with",
    # File extensions: resolveUiView.ts names the same thing as resolveUiView.
    "css",
    "go",
    "html",
    "js",
    "json",
    "kt",
    "md",
    "py",
    "rb",
    "swift",
    "ts",
    "txt",
    "yaml",
    "yml",
}


def _strip_suffix(word: str) -> str:
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith("es") and word[:-2].endswith(_ES_AFTER) and len(word) > 4:
        return word[:-2]
    for suffix in _SUFFIXES:
        if (
            word.endswith(suffix)
            and len(word) - len(suffix) >= 3
            and not (suffix == "s" and word.endswith("ss"))
        ):
            return word[: -len(suffix)]
    return word


def _stem(word: str) -> str:
    """A light, consistent stem: both forms of a word must land on the same string.

    Strips suffixes until stable (meetings -> meeting -> meet), then treats a
    final i as y (entiti / entity), collapses a doubled final letter (plann /
    plan, process / proces) and drops a final e (schedule / schedul).
    """
    word = word.casefold()[:_MAX_WORD]
    version = _VERSION.fullmatch(word)
    if version:
        word = version.group(1)
    if _ASCII_DIGITS.fullmatch(word):
        return word.lstrip("0") or "0"
    stripped = _strip_suffix(word)
    while stripped != word:
        word, stripped = stripped, _strip_suffix(stripped)
    if word.endswith("i"):
        word = word[:-1] + "y"
    if len(word) > 3 and word[-1] == word[-2]:
        word = word[:-1]
    if word.endswith("e") and len(word) > 3:
        word = word[:-1]
    return word


_GENERIC_STEMS = {_stem(w) for w in _GENERIC}


def _words(name: str) -> list[tuple[str, str]]:
    """(original, stem) for each meaningful word; single letters are noise."""
    out = []
    for word in _WORD.findall(_CAMEL.sub(" ", name)):
        if len(word) == 1 and not _ASCII_DIGITS.fullmatch(word):
            continue
        version = _VERSION.fullmatch(word.casefold())
        if version:
            word = version.group(1)
        stem = _stem(word)
        if stem in _GENERIC_STEMS:
            continue
        out.append((word, stem))
    return out


def _fold(name: str) -> str:
    """Drop accents so Jurancon and Juran\u00e7on compare equal."""
    decomposed = unicodedata.normalize("NFKD", name)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _only(words, other_stems) -> list[str]:
    seen, out = set(), []
    for word, stem in words:
        if stem not in other_stems and stem not in seen:
            seen.add(stem)
            out.append(word)
    return out


def _flag(kind: str, reason: str) -> dict:
    return {"kind": kind, "reason": reason, "hard": kind != "part"}


def suspicion(surface: str | None, guessed: str | None) -> dict | None:
    """Why the guess surface -> guessed looks wrong, or None when it looks fine."""
    if not surface or not guessed:
        return None
    surface, guessed = _fold(surface), _fold(guessed)
    if _NON_ALNUM.sub("", surface.casefold()) == _NON_ALNUM.sub("", guessed.casefold()):
        return None
    a, b = _words(surface), _words(guessed)
    a_nums = [w for w in a if _ASCII_DIGITS.fullmatch(w[0])]
    b_nums = [w for w in b if _ASCII_DIGITS.fullmatch(w[0])]
    if a_nums and b_nums:
        a_only = _only(a_nums, {s for _, s in b_nums})
        b_only = _only(b_nums, {s for _, s in a_nums})
        # Both sides must carry a number the other lacks. When only one side adds
        # numbers (Phase 5 cutover / Phase 5 cutover (2026-05-08)) it is usually the
        # same thing named more precisely, which the word check calls a part.
        if a_only and b_only:
            return _flag(
                "numbers",
                f"numbers differ: {', '.join(a_only) or 'none'} vs "
                f"{', '.join(b_only) or 'none'}",
            )
    a_only = _only(a, {s for _, s in b})
    b_only = _only(b, {s for _, s in a})
    if a_only and b_only:
        return _flag(
            "swapped", f"differs by '{' '.join(a_only)}' vs '{' '.join(b_only)}'"
        )
    if a_only or b_only:
        return _flag("part", "one names a part of the other")
    return None


def group_key(
    surface: str | None, guessed_id: str | None, entity_kind: str | None = None
) -> tuple[str, str | None, str | None]:
    """Same surface (case-insensitive, trimmed) and kind bound to the same live entity.

    The kind is part of the key because a group reject mints one entity of the
    first guess's kind and moves every other note onto it.
    """
    return ((surface or "").strip().casefold(), guessed_id, entity_kind)


def bind_key(bind: dict) -> tuple[str, str | None, str | None]:
    """group_key for one bind dict (surface, guessed_id, entity_kind)."""
    return group_key(
        bind.get("surface"), bind.get("guessed_id"), bind.get("entity_kind")
    )


def _rank(group: dict) -> int:
    """Hard flags first; a soft (part) flag earns no priority over no flag."""
    flag = group["flag"]
    return 0 if flag and flag["hard"] else 1


def group_binds(binds: list[dict]) -> list[dict]:
    """Collapse binds into checklist groups: hard flags first, then larger groups.

    Each bind carries token, surface, guessed_id (live entity), guessed_name,
    entity_kind and experience_id. A group keeps the first bind's display
    fields, every token and experience id in input order, its flag, and
    whether it starts marked as wrong (only a hard flag does).
    """
    groups: dict[tuple, dict] = {}
    for bind in binds:
        key = bind_key(bind)
        group = groups.get(key)
        if group is None:
            surface = (bind.get("surface") or "").strip()
            group = groups[key] = {
                "surface": surface,
                "guessed_id": bind.get("guessed_id"),
                "guessed_name": bind.get("guessed_name"),
                "entity_kind": bind.get("entity_kind"),
                "tokens": [],
                "experience_ids": [],
                "flag": suspicion(surface, bind.get("guessed_name")),
            }
        group["tokens"].append(bind["token"])
        if bind.get("experience_id"):
            group["experience_ids"].append(bind["experience_id"])
    out = list(groups.values())
    for group in out:
        group["count"] = len(group["tokens"])
        group["marked"] = bool(group["flag"] and group["flag"]["hard"])
    out.sort(
        key=lambda g: (
            _rank(g),
            -g["count"],
            g["surface"].casefold(),
            (g["guessed_name"] or "").casefold(),
        )
    )
    return out
