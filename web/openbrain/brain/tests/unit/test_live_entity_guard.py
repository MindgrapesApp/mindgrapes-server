# ABOUTME: Fails CI when a bare `merged_into is null` filter appears outside the liveness helpers.
# ABOUTME: A live entity is unmerged AND unretired (#128); a bare filter would leak retired entities.
import re
from pathlib import Path

from django.conf import settings

WEB = Path(settings.BASE_DIR) / "openbrain"
INIT = Path(settings.BASE_DIR).parent / "init"
# Files below this number are append-only history whose live definitions the
# #128 migration re-declares, so their old text is dead.
FIRST_GUARDED_INIT = 25
# liveness.py defines the helpers, including the deliberately bare ROOT_ENTITY_SQL;
# descriptions.py is agent-facing prose, not SQL.
EXEMPT = {WEB / "brain" / "liveness.py", WEB / "mcp" / "descriptions.py"}

_BARE = re.compile(r"merged_into\s+(is\s+null|isnull)", re.IGNORECASE)
_RETIRED = re.compile(r"retired_at\s+(is\s+null|isnull)", re.IGNORECASE)


def bare_filter_lines(text: str) -> list[int]:
    """Line numbers holding a `merged_into is null` without `retired_at is null` on the same line."""
    hits = []
    for n, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if stripped.startswith(("#", "--")):
            continue
        if _BARE.search(line) and not _RETIRED.search(line):
            hits.append(n)
    return hits


def _scanned_files() -> list[Path]:
    py = [p for p in WEB.rglob("*.py") if "tests" not in p.parts and p not in EXEMPT]
    sql = [
        p
        for p in INIT.glob("*.sql")
        if int(p.name.split("-", 1)[0]) >= FIRST_GUARDED_INIT
    ]
    return sorted(py + sql)


def test_scan_flags_bare_filters():
    assert bare_filter_lines(
        "select 1 from brain.entities where merged_into is null"
    ) == [1]
    assert bare_filter_lines("WHERE merged_into ISNULL") == [1]
    assert bare_filter_lines(
        "where e.merged_into is null\n  and e.retired_at is null"
    ) == [1]


def test_scan_passes_live_predicate_and_comments():
    assert (
        bare_filter_lines("where e.merged_into is null and e.retired_at is null") == []
    )
    assert bare_filter_lines("  -- merged_into is null used to mean live") == []
    assert bare_filter_lines("    # merged_into is null") == []


def test_no_bare_merged_into_filter_in_tree():
    offenders = [
        f"{path.relative_to(Path(settings.BASE_DIR).parent)}:{n}"
        for path in _scanned_files()
        for n in bare_filter_lines(path.read_text())
    ]
    assert offenders == [], (
        "use LIVE_ENTITY_SQL (openbrain/brain/liveness.py): " + ", ".join(offenders)
    )
