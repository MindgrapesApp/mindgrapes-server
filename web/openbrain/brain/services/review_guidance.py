# ABOUTME: Plain-language card guidance for review items: what each button does, what skipping does.
# ABOUTME: Pure builders (no DB, no views) shared by the /review page and the review_queue MCP tool.
"""Per-surface guidance for one review item (#143 S2).

Every builder returns the same shape:

    {"actions": [{"label", "kind", "effect"}], "if_skipped": str, "skip_kind": str}

``kind`` and ``skip_kind`` are stable keys (which effect applies); ``effect`` and
``if_skipped`` are the sentences a person reads. Callers do the lookups (names,
the dispatch plan, the disambiguation context) and pass plain values in.
"""

_CORRECTION_EFFECTS = {
    "soft_delete_experience": (
        "delete_note",
        "Deletes the note and retracts any claims only it supports.",
    ),
    "split_entity": (
        "repoint",
        "Moves this note's mention onto the entity the proposal names.",
    ),
    "retract_claim": ("retract_claim", "Retracts the claim so it stops surfacing."),
}


def _guidance(actions, skip_kind, if_skipped):
    return {
        "actions": [
            {"label": label, "kind": kind, "effect": effect}
            for label, kind, effect in actions
        ],
        "skip_kind": skip_kind,
        "if_skipped": if_skipped,
    }


def merge_guidance(name_a, name_b):
    a = name_a or "the first entity"
    b = name_b or "the second entity"
    return _guidance(
        [
            (
                "Merge",
                "merge",
                (
                    f"Folds {a} and {b} into one entity. This is reversible: "
                    "you can unmerge later with your AI assistant (unmerge_entity)."
                ),
            ),
            (
                "Keep separate",
                "keep_separate",
                "Records that they are different and removes this card.",
            ),
        ],
        "stay_separate",
        "Both stay separate and this card stays in the queue.",
    )


def _count(n, word):
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def retire_action(name, notes, claims):
    """(label, kind, effect) for retiring one side of a merge card (#128 S2).

    notes is the side's live-note count, claims its visible-claim count; the
    label says nothing depends on it only when both are 0.
    """
    who = name or "this entity"
    if notes == 0 and claims == 0:
        detail = "nothing depends on it"
    else:
        detail = f"{_count(notes, 'note')}, {_count(claims, 'claim')}"
    return (
        f'Retire "{who}" ({detail})',
        "retire",
        (
            f"Marks {who} as not a real thing and hides it and its claims. Its notes "
            "stay. This card and its other open review items close. Reversible "
            "with unretire_entity."
        ),
    )


def correction_guidance(plan, target_kind):
    """Guidance for a proposed correction; plan is the dispatch plan or None."""
    if plan is None:
        apply = (
            "cannot_apply",
            "Mind Grapes can't apply this proposal as written, so Apply will "
            "refuse. Reject clears it.",
        )
    elif plan["tool"] == "rename_entity":
        new_name = plan["params"].get("new_canonical_name")
        apply = (
            "rename",
            f"Renames the entity to {new_name}." if new_name else "Renames the entity.",
        )
    else:
        apply = _CORRECTION_EFFECTS.get(
            plan["tool"], ("apply", f"Applies the change to this {target_kind}.")
        )
    return _guidance(
        [
            ("Apply", apply[0], apply[1]),
            ("Reject", "dismiss", "Dismisses the proposal. Nothing changes."),
        ],
        "nothing_changes",
        "Nothing changes and the proposal stays in the queue.",
    )


def disambiguation_guidance(options, binding):
    """Guidance for a disambiguation.

    binding is None for a plain question; for a provisional bind it carries the
    guessed entity's current name, the surface, and which pass guessed (a
    claim-pass guess owns claims, not a mention, so "Different" moves those).
    """
    if binding is None:
        return _guidance(
            [
                (opt.get("label", ""), "record_answer", "Records this answer.")
                for opt in options
            ],
            "nothing_changes",
            "Nothing changes until you answer.",
        )
    guessed = binding.get("guessed_name") or "the guessed entity"
    surface = binding.get("surface") or "this name"
    if binding.get("source") == "claim":
        reject = (
            "move_claims",
            f'Moves the claims this note made about "{surface}" to a new entity.',
        )
    else:
        reject = (
            "move_mention",
            f'Moves this note\'s "{surface}" to a new entity.',
        )
    actions = []
    for opt in options:
        action = (opt.get("value") or {}).get("action")
        if action == "confirm":
            actions.append(
                (
                    opt.get("label", ""),
                    "confirm_bind",
                    f'Makes the link permanent and teaches "{surface}" as another '
                    f"name for {guessed}.",
                )
            )
        elif action == "reject":
            actions.append((opt.get("label", ""), *reject))
    return _guidance(
        actions,
        "bind_stays",
        f"The note stays linked to {guessed}. That link is already in effect.",
    )


# The provisional-bind checklist (#143) has no per-row buttons: one submit
# rejects the ticked rows and confirms every other row on the page.
CHECKLIST_IF_LEFT = (
    "If you leave without submitting, nothing changes: every link stays as guessed."
)


def checklist_guidance(binding, count=1):
    """What ticking a checklist row does, and what leaving it unticked does.

    binding carries the surface, the live guessed entity's name and which pass
    guessed; count is how many notes the row holds. Returns {"ticked",
    "unticked"} sentences.
    """
    guessed = binding.get("guessed_name") or "the guessed entity"
    surface = binding.get("surface") or "this name"
    if binding.get("source") == "claim":
        ticked = f'Ticked: moves the claims about "{surface}" to a new entity.'
    elif count > 1:
        ticked = f'Ticked: moves "{surface}" in these {count} notes to one new entity.'
    else:
        ticked = f'Ticked: moves this note\'s "{surface}" to a new entity.'
    return {
        "ticked": ticked,
        "unticked": (
            f"Unticked when you submit: makes the link permanent and teaches "
            f'"{surface}" as another name for {guessed}.'
        ),
    }


def low_confidence_guidance():
    return _guidance(
        [
            (
                "Looks right",
                "confirm_claim",
                "Raises its confidence so relationship answers count it and it "
                "leaves this queue.",
            ),
            ("Retract", "retract_claim", "Retracts the claim so it stops surfacing."),
        ],
        "claim_stays_live",
        "The claim stays live at this confidence and still shows on entity "
        "pages. Relationship answers skip it by default.",
    )


def contradiction_guidance():
    return _guidance(
        [],
        "nothing_changes",
        "Nothing changes. The newer claim already takes precedence.",
    )


def claim_statement(
    subject_name, predicate, predicate_detail, object_name, literal, valid_until=None
):
    """One claim as a readable line: subject, predicate (or its detail), object,
    and "(until YYYY-MM-DD)" when the claim-validity pass ended it (#173)."""
    verb = predicate_detail if predicate == "other" and predicate_detail else predicate
    parts = [subject_name or "(entity)", verb]
    obj = object_name or literal
    if obj:
        parts.append(obj)
    if valid_until is not None:
        parts.append(f"(until {valid_until.date().isoformat()})")
    return " ".join(parts)
