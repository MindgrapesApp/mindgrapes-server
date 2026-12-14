# ABOUTME: Agent-facing briefs for review_queue items (#143 S5): a plain summary, the skip default,
# ABOUTME: and each choice with the MCP tool call that performs it. Additive fields only.
"""What the /review page tells a person, said to an agent over MCP (#143 S5).

describe_review_queue takes the review_queue result and returns a copy whose
items each gain:

- summary: one plain sentence naming what is being asked (names, the claim
  statement, the note excerpt; no bare UUIDs).
- if_skipped: what happens when nobody acts (the default).
- choices: [{label, effect, how, note?}]. how is {tool, args}, the existing
  MCP tool call that performs the choice with its arguments filled in, or None
  when only the /review page can do it (note says so). note is left out when
  there is nothing to add, to keep large queues small.

Provisional binds also carry surface, guessed_entity_id, guessed_name,
excerpt, warning (guess_checks.suspicion, when it fires) and, when several
tokens share a group on the page, group_size; the group's first item lists
group_tokens and the others point at it with group_of. Merge pairs
carry the entity names, kinds, note counts and the S4 stakes.

The service rows are never mutated: the page's attach_* helpers run on
copies, and only the fields named here are added. Every lookup is batched
per surface, so the query count does not grow with the queue.
"""

from openbrain.brain.auth import can_viewer_read
from openbrain.brain.db import brain_cursor, dictfetchall
from openbrain.brain.services import guess_checks, review_guidance, reviews
from openbrain.brain.services.mcp_reads import pending_reviews

EXCERPT_CHARS = 200
RETRACT_REASON = "Marked wrong during review."
RETIRE_REASON = "Retired during review: not a real thing."
RETIRE_NOTE = (
    "Call retire_entity with dry_run=true first: it writes nothing and lists the "
    "entities this would leave with no live link (orphans)."
)
PAGE_ONLY = "No MCP tool does this; the owner can do it on the /review page."


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _clip(text: str | None) -> str | None:
    if not text:
        return None
    text = " ".join(text.split())
    return text if len(text) <= EXCERPT_CHARS else text[: EXCERPT_CHARS - 3] + "..."


def _choice(label, effect, tool=None, args=None, note=None) -> dict:
    how = {"tool": tool, "args": args or {}} if tool else None
    choice = {"label": label, "effect": effect, "how": how}
    if note:
        choice["note"] = note
    return choice


def _effects(guidance: dict) -> dict[str, dict]:
    return {a["kind"]: a for a in guidance["actions"]}


def merge_brief(row: dict) -> dict:
    """row carries attach_entity_names' names, kinds, counts and the stakes."""
    a = row.get("entity_a_name") or "the first entity"
    b = row.get("entity_b_name") or "the second entity"
    a_notes = row.get("entity_a_count") or 0
    b_notes = row.get("entity_b_count") or 0
    stakes_notes = row.get("stakes_notes") or 0
    stakes_claims = row.get("stakes_claims") or 0
    guidance = review_guidance.merge_guidance(a, b)
    effects = _effects(guidance)

    def side(name, kind, notes):
        detail = ", ".join(x for x in (kind, _plural(notes, "note")) if x)
        return f'"{name}" ({detail})'

    sides = [
        (a, row.get("entity_a"), a_notes, b, row.get("entity_b")),
        (b, row.get("entity_b"), b_notes, a, row.get("entity_a")),
    ]
    sides.sort(key=lambda s: -s[2])
    choices = [
        _choice(
            f'Merge into "{winner}"',
            f'{effects["merge"]["effect"]} "{winner}" keeps its name; "{loser}" '
            "becomes an alias.",
            "resolve_merge_candidate",
            {"id": row["id"], "decision": "merge", "winner_id": winner_id},
        )
        for winner, winner_id, _, loser, _ in sides
    ]
    keep = effects["keep_separate"]
    choices.append(
        _choice(
            keep["label"],
            keep["effect"],
            "resolve_merge_candidate",
            {"id": row["id"], "decision": "keep_separate"},
        )
    )
    for key, name in (("entity_a", a), ("entity_b", b)):
        label, _, effect = review_guidance.retire_action(
            name,
            row.get(f"{key}_live_notes") or 0,
            row.get(f"{key}_claims") or 0,
        )
        choices.append(
            _choice(
                label,
                effect,
                "retire_entity",
                {
                    "entity_id": row.get(f"{key}_live_id") or row.get(key),
                    "reason": RETIRE_REASON,
                },
                RETIRE_NOTE,
            )
        )
    return {
        "summary": (
            f"Are {side(a, row.get('entity_a_kind'), a_notes)} and "
            f"{side(b, row.get('entity_b_kind'), b_notes)} the same thing, with "
            f"{_plural(stakes_notes, 'note')} and {_plural(stakes_claims, 'claim')} "
            "at stake?"
        ),
        "if_skipped": guidance["if_skipped"],
        "choices": choices,
        "entity_a_name": row.get("entity_a_name"),
        "entity_a_kind": row.get("entity_a_kind"),
        "entity_a_notes": a_notes,
        "entity_b_name": row.get("entity_b_name"),
        "entity_b_kind": row.get("entity_b_kind"),
        "entity_b_notes": b_notes,
        "stakes_notes": stakes_notes,
        "stakes_claims": stakes_claims,
        "entity_a_claims": row.get("entity_a_claims") or 0,
        "entity_b_claims": row.get("entity_b_claims") or 0,
        "entity_a_live_notes": row.get("entity_a_live_notes") or 0,
        "entity_b_live_notes": row.get("entity_b_live_notes") or 0,
    }


def low_confidence_brief(row: dict) -> dict:
    """row carries attach_claim_details' statement and source_excerpt."""
    guidance = review_guidance.low_confidence_guidance()
    effects = _effects(guidance)
    statement = row.get("statement") or "this claim"
    confirm, retract = effects["confirm_claim"], effects["retract_claim"]
    return {
        "summary": (
            f'Is this guessed claim right: "{statement}" '
            f"(confidence {row.get('confidence', 0):.2f})?"
        ),
        "if_skipped": guidance["if_skipped"],
        "choices": [
            _choice(
                confirm["label"],
                confirm["effect"],
                "confirm_claim",
                {"claim_id": row["claim_id"]},
            ),
            _choice(
                retract["label"],
                retract["effect"],
                "retract_claim",
                {"claim_id": row["claim_id"], "reason": RETRACT_REASON},
            ),
        ],
        "statement": row.get("statement"),
        "excerpt": _clip(row.get("source_excerpt")),
    }


def contradiction_brief(row: dict, statement: str | None, newer: str | None) -> dict:
    guidance = review_guidance.contradiction_guidance()
    return {
        "summary": (
            f'"{statement or "An older claim"}" was superseded by '
            f'"{newer or "a newer claim"}". The older claim stays on record and '
            "the newer one takes precedence."
        ),
        "if_skipped": guidance["if_skipped"],
        "choices": [],
        "statement": statement,
        "superseded_by_statement": newer,
    }


def _option_index(options: list[dict], action: str) -> int | None:
    for i, opt in enumerate(options):
        if (opt.get("value") or {}).get("action") == action:
            return i
    return None


def disambiguation_brief(
    row: dict,
    binding: dict | None,
    group_tokens: list[str] | None = None,
    excerpt: str | None = None,
) -> dict:
    """binding is _disambiguation_bindings' entry for a provisional bind, else None."""
    options = row.get("options") or []
    guidance = review_guidance.disambiguation_guidance(options, binding)
    token = row["token"]
    if binding is None:
        return {
            "summary": row.get("question") or "A question is waiting for an answer.",
            "if_skipped": guidance["if_skipped"],
            "choices": [
                _choice(
                    action["label"],
                    action["effect"],
                    "resolve_disambiguation",
                    {"token": token, "choice": i},
                )
                for i, action in enumerate(guidance["actions"])
            ],
        }
    surface = binding.get("surface") or "a name"
    guessed = binding.get("guessed_name") or "an entity"
    kind = binding.get("entity_kind")
    size = len(group_tokens or [token])
    choices = []
    for action in guidance["actions"]:
        option_action = "confirm" if action["kind"] == "confirm_bind" else "reject"
        index = _option_index(options, option_action)
        effect = action["effect"]
        choices.append(
            _choice(
                action["label"],
                effect,
                "resolve_disambiguation" if index is not None else None,
                {"token": token, "choice": index} if index is not None else None,
                None if index is not None else PAGE_ONLY,
            )
        )
    brief = {
        "summary": (
            f'A note said "{surface}" and it was linked, as a guess, to {guessed}'
            f"{f' ({kind})' if kind else ''}. Is that the same thing?"
        ),
        "if_skipped": guidance["if_skipped"],
        "choices": choices,
        "surface": binding.get("surface"),
        "guessed_entity_id": binding.get("guessed_id"),
        "guessed_name": binding.get("guessed_name"),
        "excerpt": _clip(excerpt),
    }
    warning = guess_checks.suspicion(surface, binding.get("guessed_name"))
    if warning:
        brief["warning"] = warning
    if size > 1:
        brief["group_size"] = size
        if token == group_tokens[0]:
            brief["group_tokens"] = list(group_tokens)
        else:
            brief["group_of"] = group_tokens[0]
    return brief


def _correction_target(row: dict, names: dict, statements: dict) -> str:
    kind, target = row.get("target_kind"), row.get("target_id")
    if kind == "experience":
        if row.get("target_excerpt"):
            return f'the note "{_clip(row["target_excerpt"])}"'
        return "a note you cannot read, or one that no longer exists"
    if kind == "entity" and names.get(target):
        return f'the entity "{names[target]}"'
    if kind == "claim" and statements.get(target):
        return f'the claim "{statements[target]}"'
    return f"a {kind or 'record'} that no longer exists"


def correction_brief(row: dict, target: str) -> dict:
    guidance = review_guidance.correction_guidance(
        reviews._correction_plan(row), row.get("target_kind")
    )
    apply, dismiss = guidance["actions"]
    reason = (row.get("reason") or "").strip()
    return {
        "summary": (
            f"A change was proposed to {target}"
            f"{f', because: {reason}' if reason else ''}."
        ),
        "if_skipped": guidance["if_skipped"],
        "choices": [
            _choice(
                apply["label"],
                apply["effect"],
                "resolve_correction",
                {"id": row["id"], "decision": "apply"},
            ),
            _choice(
                dismiss["label"],
                dismiss["effect"],
                "resolve_correction",
                {"id": row["id"], "decision": "reject"},
            ),
        ],
        "target_excerpt": _clip(row.get("target_excerpt")),
    }


def split_brief(row: dict) -> dict:
    name = row.get("canonical_name") or "this entity"
    degree = row.get("degree") or 0
    return {
        "summary": (
            f'"{name}" ({row.get("kind")}) is linked by '
            f"{_plural(degree, 'claim')}, so it may lump several things together."
        ),
        "if_skipped": "Nothing changes. It stays one entity.",
        "choices": [
            _choice(
                "Split",
                "Moves the references in the notes you pick onto another entity.",
                "split_entity",
                {"source_entity_id": row["entity_id"]},
                note="Pick experience_ids and into (a new canonical_name, or an "
                "existing entity_id) before calling; review the entity first.",
            )
        ],
    }


def _claim_statements(ids: list[str]) -> dict[str, str]:
    """claim id -> readable statement, the object followed to its live entity."""
    if not ids:
        return {}
    with brain_cursor() as cursor:
        cursor.execute(
            """
            select c.id::text as id, c.predicate, c.predicate_detail,
                   c.object_literal, s.canonical_name as subject_name,
                   upper(c.valid_during) as valid_until,
                   coalesce(live.canonical_name, o.canonical_name) as object_name
              from brain.claims c
              join brain.entities s on s.id = c.subject_id
              left join brain.entities o on o.id = c.object_entity_id
              left join brain.entities live on live.id = o.merged_into
             where c.id = any(%s::uuid[])
            """,
            [list(set(ids))],
        )
        return {
            r["id"]: review_guidance.claim_statement(
                r["subject_name"],
                r["predicate"],
                r["predicate_detail"],
                r["object_name"],
                r["object_literal"],
                r["valid_until"],
            )
            for r in dictfetchall(cursor)
        }


def _entity_names(ids: list[str]) -> dict[str, str]:
    if not ids:
        return {}
    with brain_cursor() as cursor:
        cursor.execute(
            "select id::text, canonical_name from brain.entities "
            "where id = any(%s::uuid[])",
            [list(set(ids))],
        )
        return {r["id"]: r["canonical_name"] for r in dictfetchall(cursor)}


def _note_excerpts(ids: list[str], viewer: str | None) -> dict[str, str]:
    """experience id -> excerpt, only for live notes the viewer may read."""
    if not ids:
        return {}
    with brain_cursor() as cursor:
        cursor.execute(
            """
            select id::text, left(content, 400) as excerpt, owner,
                   visibility::text as visibility
              from brain.experiences
             where id = any(%s::uuid[]) and deleted_at is null
            """,
            [list(set(ids))],
        )
        return {
            r["id"]: r["excerpt"]
            for r in dictfetchall(cursor)
            if can_viewer_read(viewer, r["owner"], r["visibility"])
        }


def _merge_items(rows, viewer):
    named = reviews.attach_entity_names([dict(r) for r in rows], "merge_candidates")
    return [{**row, **merge_brief(n)} for row, n in zip(rows, named, strict=True)]


def _low_confidence_items(rows, viewer):
    copies = reviews.attach_entity_names(
        [dict(r) for r in rows], "low_confidence_claims"
    )
    detailed = reviews.attach_claim_details(copies, viewer)
    return [
        {**row, **low_confidence_brief(d)}
        for row, d in zip(rows, detailed, strict=True)
    ]


def _contradiction_items(rows, viewer):
    ids = [r["claim_id"] for r in rows] + [
        r["superseded_by"] for r in rows if r.get("superseded_by")
    ]
    statements = _claim_statements(ids)
    return [
        {
            **row,
            **contradiction_brief(
                row,
                statements.get(row["claim_id"]),
                statements.get(row.get("superseded_by")),
            ),
        }
        for row in rows
    ]


def _page_order(rows: list[dict], bindings: dict[str, dict]) -> list[dict]:
    """Plain (agent-requested) questions first, then provisional binds in
    checklist order (hard flags, then group size), group members together."""
    binds = [
        {**bindings[r["token"]], "token": r["token"]}
        for r in rows
        if r["token"] in bindings
    ]
    by_token = {r["token"]: r for r in rows}
    ordered = [
        by_token[t] for g in guess_checks.group_binds(binds) for t in g["tokens"]
    ]
    return [r for r in rows if r["token"] not in bindings] + ordered


def _disambiguation_items(rows, viewer, limit=None):
    bindings = reviews._disambiguation_bindings(rows)
    groups: dict[tuple, list[str]] = {}
    if limit is not None:
        rows = _page_order(rows, bindings)
    for row in rows:
        bind = bindings.get(row["token"])
        if bind:
            key = guess_checks.bind_key(bind)
            groups.setdefault(key, []).append(row["token"])
    if limit is not None:
        rows = rows[:limit]
    excerpts = _note_excerpts(
        [
            bindings[r["token"]]["experience_id"]
            for r in rows
            if bindings.get(r["token"], {}).get("experience_id")
        ],
        viewer,
    )
    out = []
    for row in rows:
        bind = bindings.get(row["token"])
        tokens = groups[guess_checks.bind_key(bind)] if bind else None
        excerpt = excerpts.get(bind.get("experience_id")) if bind else None
        out.append({**row, **disambiguation_brief(row, bind, tokens, excerpt)})
    return out


def _correction_items(rows, viewer):
    targeted = reviews.attach_correction_targets([dict(r) for r in rows], viewer)
    names = _entity_names(
        [r["target_id"] for r in rows if r.get("target_kind") == "entity"]
    )
    statements = _claim_statements(
        [r["target_id"] for r in rows if r.get("target_kind") == "claim"]
    )
    return [
        {**row, **correction_brief(t, _correction_target(t, names, statements))}
        for row, t in zip(rows, targeted, strict=True)
    ]


def _split_items(rows, viewer):
    return [{**row, **split_brief(row)} for row in rows]


_SURFACES = {
    "merge_candidates": _merge_items,
    "low_confidence_claims": _low_confidence_items,
    "contradictions": _contradiction_items,
    "disambiguations": _disambiguation_items,
    "proposed_corrections": _correction_items,
    "split_candidates": _split_items,
}


# Loaders that stop at a fixed number of rows. pending_reviews has true counts
# for the first two; split candidates are a top-N by design and have none.
_CAPS = {
    "low_confidence_claims": reviews.REVIEW_LIST_CAP,
    "contradictions": reviews.REVIEW_LIST_CAP,
    "split_candidates": reviews.GOD_NODE_TOP_N,
}


def _totals(queue: dict, kind: str) -> tuple[dict[str, int], list[str]]:
    """Full counts for the surfaces review_queue loaded, and which are capped."""
    totals, capped, counts = {}, [], None
    for surface in _SURFACES:
        rows = queue.get(surface)
        if rows is None or kind not in ("all", surface):
            continue
        totals[surface] = len(rows)
        cap = _CAPS.get(surface)
        if cap is None or len(rows) < cap:
            continue
        if counts is None:
            counts = pending_reviews()
        if surface in counts:
            totals[surface] = counts[surface]
        else:
            capped.append(surface)
    return totals, capped


def describe_review_queue(
    queue: dict, viewer: str | None, limit: int | None = None, *, kind: str = "all"
) -> dict:
    """A copy of the review_queue result with every item briefed for an agent.

    Keys and item fields of queue are kept as they are; empty surfaces run no
    query. Excerpts are scoped to viewer (None sees everything, like the
    other read paths). limit keeps at most that many items per surface, in
    urgency order (plain questions, then provisional binds in checklist order;
    the other surfaces already come in page order); None keeps every item in
    review_queue's order. kind is the surface review_queue loaded ("all" for
    every one): totals carries the full pending count of each loaded surface,
    before the cut, and totals_capped (only when non-empty) lists loaded
    surfaces whose total is only the capped list length.
    """
    out = dict(queue)
    out["totals"], capped = _totals(queue, kind)
    if capped:
        out["totals_capped"] = capped
    for surface, brief in _SURFACES.items():
        rows = queue.get(surface)
        if not rows:
            continue
        if surface == "disambiguations":
            out[surface] = _disambiguation_items(rows, viewer, limit)
        else:
            out[surface] = brief(rows if limit is None else rows[:limit], viewer)
    return out
