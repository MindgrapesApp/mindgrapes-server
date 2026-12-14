# ABOUTME: Drift test for #173: every ender pair in claim_validity.ENDED_BY must be documented
# ABOUTME: in docs/predicates.md under "Current-state predicates and what ends them".
from pathlib import Path

from openbrain.brain.services.claim_validity import ENDED_BY

DOC = Path(__file__).resolve().parents[5] / "docs" / "predicates.md"
HEADING = "## Current-state predicates and what ends them"


def _section():
    text = DOC.read_text()
    start = text.index(HEADING)
    end = text.find("\n## ", start + len(HEADING))
    return text[start : end if end != -1 else None]


def test_every_ender_pair_is_documented():
    section = _section()
    for ender, target in ENDED_BY.items():
        line = next(
            (
                x
                for x in section.splitlines()
                if x.startswith(f"- `{target}` is current-state")
            ),
            None,
        )
        assert line is not None, f"{target} has no current-state line"
        assert f"`{ender}`" in line, f"{target} line does not name its ender {ender}"
