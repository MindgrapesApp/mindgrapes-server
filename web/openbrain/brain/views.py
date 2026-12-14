# ABOUTME: Brain UI views: thin function-based views over the brain.* read and write services.
# ABOUTME: Dashboard, search, recent, activity, entity, experience, review, and retract pages.
"""Brain UI views — thin FBVs that orchestrate a read service and render.

Every view is gated by brain_login_required and guards on brain_schema_present()
so the app still renders a friendly page on the sqlite local/test default, where
brain.* does not exist. The viewer for the privacy filter is always the logged-in
member (viewer_id) — never the all-seeing null viewer the MCP service allows.
"""

import json
import re
import uuid
from urllib.parse import urlencode

from django.contrib import messages
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseForbidden,
    HttpResponseNotAllowed,
)
from django.shortcuts import redirect, render
from django.utils import timezone

from openbrain.brain.auth import brain_login_required, viewer_id
from openbrain.brain.db import brain_schema_present
from openbrain.brain.embeddings import EmbeddingError
from openbrain.brain.exceptions import (
    ExperienceNotFound,
    NotOwner,
    ReviewActionRefused,
    Superseded,
)
from openbrain.brain.return_to import (
    NOTICE_TAG,
    retract_notice,
    review_next_query,
    safe_next,
)
from openbrain.brain.services.activity import get_activity
from openbrain.brain.services.deletes import (
    get_usage,
    retract_experiences,
    retract_preview,
    soft_delete_experience,
)
from openbrain.brain.services.edits import edit_experience
from openbrain.brain.services.entities import confirm_claim, retract_claim
from openbrain.brain.services.feed import bucket_by_day, get_recent_feed
from openbrain.brain.services.forget import code_name_entities, forget_entities
from openbrain.brain.services.mcp_reads import pending_reviews
from openbrain.brain.services.merge_batch import (
    BATCH_SIZE,
    decide_merges,
    merge_batch_rows,
)
from openbrain.brain.services.reads import (
    get_entity_detail,
    get_entity_mentions,
    get_experience_detail,
    get_summary,
    recently_active_entities,
    search_experiences,
)
from openbrain.brain.services.review_guidance import CHECKLIST_IF_LEFT
from openbrain.brain.services.reviews import (
    attach_claim_details,
    attach_correction_targets,
    attach_entity_names,
    attach_review_guidance,
    bind_checklist,
    merge_candidate_evidence,
    resolve_correction,
    resolve_disambiguation,
    resolve_merge_candidate,
    resolve_provisional_binds,
    review_queue,
)
from openbrain.brain.services.visibility import set_visibility

# Shown on the edit form after an embedding-service failure: the write is aborted
# before any DB mutation, so the user's text is intact and a retry is safe.
_EDIT_SERVICE_ERROR = (
    "The embedding service didn’t respond, so nothing was changed. Try again."
)

DEFAULT_MENTIONS_LIMIT = 50
MAX_MENTIONS_LIMIT = 200
DEFAULT_SEARCH_LIMIT = 10
MAX_SEARCH_LIMIT = 50
DEFAULT_FEED_LIMIT = 20
MAX_FEED_LIMIT = 100


def _int_param(request, name, default):
    try:
        return int(request.GET.get(name, default))
    except (TypeError, ValueError):
        return default


def _pagination(request):
    limit = _int_param(request, "limit", DEFAULT_MENTIONS_LIMIT)
    limit = max(1, min(limit, MAX_MENTIONS_LIMIT))
    offset = max(0, _int_param(request, "offset", 0))
    return limit, offset


@brain_login_required
def dashboard(request):
    if not brain_schema_present():
        return render(request, "brain/_schema_unavailable.html")
    return render(
        request,
        "brain/dashboard.html",
        {
            "summary": get_summary(),
            "recently_active": recently_active_entities(viewer_id(request)),
        },
    )


@brain_login_required
def recent_feed(request):
    """Reverse-chronological feed of recent captures; htmx Load-more pages it.

    Hard nav renders recent.html (tabs + first page); an htmx request returns the
    matching page partial so the trailing Load-more button can append the next
    page in place. The List|Timeline tabs share this URL via ?view. Timeline
    buckets the same rows by day (#135); the cont slug carried in the Load-more
    URL lets the next page suppress a repeated leading header.
    """
    if not brain_schema_present():
        return render(request, "brain/_schema_unavailable.html")
    limit = max(
        1, min(_int_param(request, "limit", DEFAULT_FEED_LIMIT), MAX_FEED_LIMIT)
    )
    offset = max(0, _int_param(request, "offset", 0))
    view = "timeline" if request.GET.get("view") == "timeline" else "list"
    viewer = viewer_id(request)
    page = get_recent_feed(viewer, limit, offset)
    page["viewer"] = viewer
    page["feed_limit"] = limit
    page["view"] = view
    if view == "timeline":
        groups = bucket_by_day(page["experiences"], timezone.localdate())
        page["groups"] = groups
        page["cont"] = request.GET.get("cont", "")
        page["next_cont"] = groups[-1]["slug"] if groups else ""
        partial = "brain/_timeline.html"
    else:
        partial = "brain/_feed_page.html"
    template = partial if request.htmx else "brain/recent.html"
    return render(request, template, page)


@brain_login_required
def activity_log(request):
    """The change-event audit log (#136); htmx Load-more pages it.

    Reverse-chronological brain.correction_events with the actor (human vs. the
    consolidation worker) and an expandable before/after. Gated to the operator
    (superuser): correction_events has no per-row owner, so there is no viewer
    filter — see #52. A hard nav renders activity.html; an htmx request returns
    the page partial so the trailing Load-more appends in place.
    """
    if not brain_schema_present():
        return render(request, "brain/_schema_unavailable.html")
    if not request.user.is_superuser:
        return HttpResponseForbidden(
            "The activity log is available to the operator only."
        )
    limit = max(
        1, min(_int_param(request, "limit", DEFAULT_FEED_LIMIT), MAX_FEED_LIMIT)
    )
    offset = max(0, _int_param(request, "offset", 0))
    page = get_activity(limit, offset)
    page["feed_limit"] = limit
    template = "brain/_activity_page.html" if request.htmx else "brain/activity.html"
    return render(request, template, page)


# Surfaces shown on /review, in tab order, each with a human label. The first
# four are actionable (low-confidence claims gained Looks right / Retract in
# #143); contradictions stays display-only (#137 decision) and deep-links out.
# Only claims with superseded_by set and no valid_during land there: the
# claim-validity pass (#173) sets both on ended claims, which are history, not
# contradictions. Nothing writes the remaining shape today, so the tab is hidden
# while empty.
_REVIEW_SURFACES = (
    ("merge_candidates", "Merge candidates"),
    ("proposed_corrections", "Proposed corrections"),
    ("disambiguations", "Disambiguations"),
    ("low_confidence_claims", "Low-confidence claims"),
    ("contradictions", "Contradictions"),
)
_REVIEW_SURFACE_KEYS = {key for key, _ in _REVIEW_SURFACES}

# The element-id / action-url key each surface's rows are addressed by.
_ROW_ID_FIELD = {
    "merge_candidates": "id",
    "proposed_corrections": "id",
    "disambiguations": "token",
    "low_confidence_claims": "claim_id",
    "contradictions": "claim_id",
}

# (surface, action) the POST router accepts; anything else is a 400. The view is
# only a router over the existing mutations — no new write logic lives here.
_REVIEW_ACTIONS = {
    ("merge_candidates", "confirm"),
    ("merge_candidates", "reject"),
    ("proposed_corrections", "apply"),
    ("proposed_corrections", "reject"),
    ("disambiguations", "resolve"),
    ("low_confidence_claims", "confirm"),
    ("low_confidence_claims", "retract"),
}

# Tabs left out of /review while their count is zero (#143): nothing writes
# contradictions today (see _REVIEW_SURFACES), so an always-empty tab is noise.
# The surface itself stays.
_HIDDEN_WHEN_EMPTY = {"contradictions"}


class _ActionBadRequest(Exception):
    """A malformed review action (missing winner/choice) → 400, not an error."""


def _first_nonempty_surface(counts):
    for key, _ in _REVIEW_SURFACES:
        if counts.get(key, 0):
            return key
    return _REVIEW_SURFACES[0][0]


@brain_login_required
def review_inbox(request):
    """Operator workbench over the five review-queue surfaces (#137).

    Gated to the superuser like /activity (#136): review_queue / pending_reviews
    are not viewer-scoped (single-user janitorial), so exposing them to another
    member would leak the operator's queue. multi-user: revisit under #52.
    Server-rendered tab links select the surface; the first non-empty one is the
    default. Actions are htmx POSTs that swap a single row + the navbar badge.
    """
    if not brain_schema_present():
        return render(request, "brain/_schema_unavailable.html")
    if not request.user.is_superuser:
        return HttpResponseForbidden(
            "The review queue is available to the operator only."
        )
    counts = pending_reviews()
    surfaces = _tab_surfaces(counts)
    active = request.GET.get("surface")
    if active not in _REVIEW_SURFACE_KEYS:
        active = _first_nonempty_surface(counts)
    queue = review_queue(active, stakes=True)
    rows, checklist = queue[active], None
    if active == "disambiguations":
        rows, checklist = bind_checklist(
            rows, viewer_id(request), query=request.GET.get("q")
        )
        _count_marks(checklist)
    rows = _review_rows(request, active, rows)
    return render(
        request,
        "brain/review.html",
        {
            "surfaces": surfaces,
            "active": active,
            "rows": rows,
            "checklist": checklist,
            "checklist_if_left": CHECKLIST_IF_LEFT,
            "counts": counts,
            "total": counts["total"],
            "deferred": queue.get("merge_candidates_deferred", 0),
            "note_next": review_next_query(active, request.GET.get("q")),
        },
    )


def _tab_surfaces(counts):
    """The /review tabs with their counts; also re-rendered out-of-band after actions."""
    return [
        {"key": key, "label": label, "count": counts.get(key, 0)}
        for key, label in _REVIEW_SURFACES
        if counts.get(key, 0) or key not in _HIDDEN_WHEN_EMPTY
    ]


def _review_rows(request, surface, rows):
    """Enrich one surface's rows for display and key each by its row id."""
    rows = attach_entity_names(rows, surface)
    if surface == "proposed_corrections":
        rows = attach_correction_targets(rows, viewer_id(request))
    if surface == "low_confidence_claims":
        rows = attach_claim_details(rows, viewer_id(request))
    rows = attach_review_guidance(rows, surface)
    id_field = _ROW_ID_FIELD[surface]
    for row in rows:
        row["row_id"] = row.get(id_field)
    return rows


def _pending_row(request, surface, row_id):
    """The still-pending row for a refused action, re-rendered with its buttons."""
    rows = _review_rows(request, surface, review_queue(surface, stakes=True)[surface])
    return next((row for row in rows if row["row_id"] == row_id), None)


_SERVICE_PREFIX = re.compile(r"^[a-z_]+: ")

# Refusal codes (ReviewActionRefused.code) whose service text names internal
# parameters or ids; each gets a plain sentence instead.
_REFUSAL_TEXT = {
    "entity_merged": (
        "One of these entities changed while you were reviewing. Reload and try again"
    ),
    "entity_retired": (
        "One of these entities was retired while you were reviewing. Reload and "
        "try again"
    ),
    "invalid_winner": "Pick one of the two entities to keep",
    "nothing_to_move": (
        "Nothing to move: the note no longer links to that entity, or never did. "
        "Reject this correction if it was already handled"
    ),
    "no_matching_choice": "That answer is not one of this question's options",
}


def _refusal_message(exc):
    """A plain reason for the card, chosen by the refusal's code when it has one."""
    code = getattr(exc, "code", None)
    if code == "unknown_action":
        action = exc.fields.get("action")
        return f"This correction asks for '{action}', which Mind Grapes can't apply"
    if code in _REFUSAL_TEXT:
        return _REFUSAL_TEXT[code]
    text = _SERVICE_PREFIX.sub("", str(exc))
    return text[:1].upper() + text[1:]


def _dispatch_review_action(request, surface, row_id, action, actor):
    """Route one (surface, action) to its existing mutation; return the result."""
    if surface == "merge_candidates":
        if action == "confirm":
            winner = request.POST.get("winner_id")
            if not winner:
                raise _ActionBadRequest("confirm requires a winner_id")
            return resolve_merge_candidate(
                row_id, "confirm", winner_id=winner, created_by=actor
            )
        return resolve_merge_candidate(row_id, "reject", created_by=actor)
    if surface == "proposed_corrections":
        return resolve_correction(
            row_id, action, created_by=actor, viewer=viewer_id(request)
        )
    if surface == "low_confidence_claims":
        if action == "confirm":
            return confirm_claim(
                row_id,
                "confirmed on /review: the owner says it looks right",
                created_by=actor,
            )
        return retract_claim(
            row_id,
            "retracted on /review: the owner says it is wrong",
            created_by=actor,
        )
    # disambiguations
    choice = request.POST.get("choice")
    if not choice:
        raise _ActionBadRequest("resolve requires a choice")
    return resolve_disambiguation(row_id, choice)


@brain_login_required
def review_action(request, surface, id, action):
    """POST-only: apply one review decision and swap the row + navbar badge (#137).

    Routes to the matching existing mutation. A row already resolved elsewhere
    raises ValueError from the service; we render an idempotent "already handled"
    partial (200) rather than a 500. A refusal (ReviewActionRefused: the service
    could not apply the decision) re-renders the still-pending card with the
    reason, never a checkmark (#143). The response carries the row plus an
    hx-swap-oob badge (and an Inbox-zero flash when the last item clears).
    """
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    if not brain_schema_present():
        return render(request, "brain/_schema_unavailable.html")
    if not request.user.is_superuser:
        return HttpResponseForbidden(
            "The review queue is available to the operator only."
        )
    if (surface, action) not in _REVIEW_ACTIONS:
        return HttpResponseBadRequest("Unknown review surface or action.")

    row_id = str(id)
    actor = f"ui-session:{request.user.pk}"
    try:
        item = _dispatch_review_action(request, surface, row_id, action, actor)
        item["resolved"] = True
    except _ActionBadRequest as exc:
        return HttpResponseBadRequest(str(exc))
    except ReviewActionRefused as exc:
        item = _pending_row(request, surface, row_id) or {"row_missing": True}
        item["action_error"] = _refusal_message(exc)
    except ValueError:
        item = {"already_handled": True}
    item["row_id"] = row_id
    counts = pending_reviews()
    return render(
        request,
        "brain/_review_action.html",
        {
            "surface": surface,
            "item": item,
            "note_next": review_next_query(surface),
            "surfaces": _tab_surfaces(counts),
            "review_pending_total": counts["total"],
            "inbox_zero": counts["total"] == 0,
        },
    )


MAX_BULK_GUESSES = 1000


def _count_marks(checklist):
    """Guesses in rows pre-marked wrong and the rest: the submit button's counts."""
    groups = checklist["groups"]
    checklist["marked"] = sum(g["count"] for g in groups if g.get("marked"))
    checklist["others"] = sum(g["count"] for g in groups if not g.get("marked"))
    return checklist


def _token_list(values):
    """Deduped tokens from comma-joined values; None when any is not a UUID."""
    out, seen = [], set()
    for value in values:
        for raw in value.split(","):
            try:
                token = str(uuid.UUID(raw.strip()))
            except ValueError:
                return None
            if token not in seen:
                seen.add(token)
                out.append(token)
    return out


def _bulk_guess_tokens(querydict):
    """(confirm tokens, reject groups) from a checklist POST; None when malformed.

    Each ``shown`` value is one row's comma-joined tokens and each ``reject``
    value a marked row's, kept as a group so its rejects share one new
    entity. Only listed tokens are ever acted on: confirm is the shown tokens
    not marked, and a marked token must also be shown.
    """
    shown = _token_list(querydict.getlist("shown"))
    reject = _token_list(querydict.getlist("reject"))
    if shown is None or reject is None or not 1 <= len(shown) <= MAX_BULK_GUESSES:
        return None
    rejected = set(reject)
    if not rejected <= set(shown):
        return None
    groups, seen = [], set()
    for value in querydict.getlist("reject"):
        group = [t for t in _token_list([value]) if t not in seen]
        seen.update(group)
        if group:
            groups.append(group)
    return [t for t in shown if t not in rejected], groups


# Bulk guess refusals by code. Anything else gets the generic sentence, so a
# service message (parameter names, ids) never reaches the page.
_GUESS_REFUSAL_TEXT = {
    "entity_merged": (
        "The entity it would move to was merged into another while you were "
        "reviewing. Submit again to retry"
    ),
    "entity_retired": (
        "The entity it would move to was retired while you were reviewing. "
        "Submit again to retry"
    ),
    "not_a_guess": "This is not a guessed link",
}


def _guess_refusal(code):
    """A plain sentence for a refused guess, chosen by its refusal code."""
    return _GUESS_REFUSAL_TEXT.get(code, "Mind Grapes could not apply this guess")


def _bulk_report(querydict, results):
    """Summary counts plus one issue per submitted row that did not fully apply."""
    by_token = {r["token"]: r for r in results}
    counts = {"confirmed": 0, "rejected": 0, "refused": 0, "already_handled": 0}
    for result in results:
        counts[result["outcome"]] += 1
    issues, refused = [], {}
    for value in querydict.getlist("shown"):
        failed = [
            by_token[t]
            for t in _token_list([value]) or []
            if by_token.get(t, {}).get("outcome") in ("refused", "already_handled")
        ]
        if not failed:
            continue
        hard = [r for r in failed if r["outcome"] == "refused"]
        code = hard[0].get("code") if hard else None
        reason = _guess_refusal(code) if hard else None
        for r in hard:
            refused[r["token"]] = reason
        issues.append(
            {
                "kind": "refused" if hard else "already_handled",
                "surface": failed[0].get("surface"),
                "count": len(failed),
                "reason": reason,
                "code": code,
            }
        )
    return counts, issues, refused


@brain_login_required
def review_bulk_guesses(request):
    """POST-only: confirm or reject the listed provisional binds (#143 S3).

    Superuser-gated and CSRF-checked like review_action. The POST lists every
    token to act on; each goes through resolve_disambiguation on its own, so a
    failure is reported on its row and the rest commit. Re-renders the
    checklist (next page first) with a summary, plus the out-of-band badge.
    """
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    if not brain_schema_present():
        return render(request, "brain/_schema_unavailable.html")
    if not request.user.is_superuser:
        return HttpResponseForbidden(
            "The review queue is available to the operator only."
        )
    tokens = _bulk_guess_tokens(request.POST)
    if tokens is None:
        return HttpResponseBadRequest(
            f"List 1 to {MAX_BULK_GUESSES} valid guesses; marked ones must be listed."
        )
    confirm, reject_groups = tokens
    results = resolve_provisional_binds(confirm, [], reject_groups=reject_groups)
    counts, issues, refused = _bulk_report(request.POST, results)
    query = request.POST.get("q")
    _, checklist = bind_checklist(
        review_queue("disambiguations")["disambiguations"],
        viewer_id(request),
        query=query,
    )
    for group in checklist["groups"]:
        errors = [refused[t] for t in group["tokens"] if t in refused]
        if errors:
            group["error"] = errors[0]
    _count_marks(checklist)
    pending = pending_reviews()
    return render(
        request,
        "brain/_guess_bulk_done.html",
        {
            "checklist": checklist,
            "checklist_if_left": CHECKLIST_IF_LEFT,
            "bulk": {**counts, "failed": counts["refused"] + counts["already_handled"]},
            "issues": issues,
            "note_next": review_next_query("disambiguations", query),
            "surfaces": _tab_surfaces(pending),
            "review_pending_total": pending["total"],
            "inbox_zero": pending["total"] == 0,
        },
    )


def _forget_summary(params) -> dict | None:
    if "forgot" not in params:
        return None
    try:
        return {k: int(params.get(k, 0)) for k in ("forgot", "claims", "questions")}
    except ValueError:
        return None


@brain_login_required
def review_code_names(request):
    """List entities named like source code and forget the ticked ones (#146).

    Superuser-gated like the rest of /review. A POST forgets only ids that the
    page listed ("shown"), that were ticked ("forget"), and that still look like
    code now, so a crafted or stale form cannot remove a plain name. The delete
    is permanent and audited; the redirect carries the counts for the summary.
    """
    if request.method not in ("GET", "POST"):
        return HttpResponseNotAllowed(["GET", "POST"])
    if not brain_schema_present():
        return render(request, "brain/_schema_unavailable.html")
    if not request.user.is_superuser:
        return HttpResponseForbidden(
            "The review queue is available to the operator only."
        )
    if request.method == "POST":
        listed = {row["entity_id"] for row in code_name_entities()}
        shown = set(request.POST.getlist("shown"))
        ids = [i for i in request.POST.getlist("forget") if i in shown and i in listed]
        result = forget_entities(ids, actor=f"ui-session:{request.user.pk}")
        return redirect(
            f"/review/code-names?forgot={result['forgotten']}"
            f"&claims={result['claims_deleted']}"
            f"&questions={result['questions_cancelled']}"
        )
    rows = code_name_entities()
    return render(
        request,
        "brain/review_code_names.html",
        {
            "rows": rows,
            "summary": _forget_summary(request.GET),
            "totals": {
                "notes": sum(r["notes"] for r in rows),
                "claims": sum(r["claims"] for r in rows),
            },
        },
    )


def _merge_decisions(post) -> list[dict]:
    """[{id, keep, winner_id}] for every shown pair; ticked "keep" pairs stay apart."""
    keep = set(post.getlist("keep"))
    decisions = []
    for raw in dict.fromkeys(post.getlist("shown")):
        try:
            candidate_id = str(uuid.UUID(raw))
        except ValueError:
            continue
        decisions.append(
            {
                "id": candidate_id,
                "keep": raw in keep,
                "winner_id": post.get(f"winner-{raw}"),
            }
        )
    return decisions[:BATCH_SIZE]


@brain_login_required
def review_merges(request):
    """Decide many merge suggestions in one submit (the guess checklist pattern).

    Superuser-gated like the rest of /review. GET lists up to BATCH_SIZE visible
    pairs, most at stake first, optionally filtered by name (q). The POST acts on
    the pairs the page showed: ticked "keep" pairs stay apart, the rest merge into
    the chosen side. Each pair commits on its own and a failure is reported on its
    row; the page then shows the result and the next batch.
    """
    if request.method not in ("GET", "POST"):
        return HttpResponseNotAllowed(["GET", "POST"])
    if not brain_schema_present():
        return render(request, "brain/_schema_unavailable.html")
    if not request.user.is_superuser:
        return HttpResponseForbidden(
            "The review queue is available to the operator only."
        )
    query = (request.POST.get("q") or request.GET.get("q") or "").strip()
    result = None
    if request.method == "POST":
        decisions = _merge_decisions(request.POST)
        if not decisions:
            return HttpResponseBadRequest("List at least one shown pair.")
        result = decide_merges(decisions, actor=f"ui-session:{request.user.pk}")
    rows = merge_batch_rows(viewer_id(request), query=query or None)
    return render(
        request,
        "brain/review_merges.html",
        {"rows": rows, "query": query, "result": result},
    )


@brain_login_required
def merge_evidence(request, id):
    """Lazy-loaded evidence partial for a merge-candidate card (#155).

    Superuser-gated like the rest of /review. Returns ≤2 viewer-scoped example
    experiences per side so the operator can confirm two entities mean the same
    thing without leaving the queue. A vanished candidate renders an empty
    partial rather than 404 — the toggle just shows "no examples".
    """
    if not brain_schema_present():
        return render(request, "brain/_schema_unavailable.html")
    if not request.user.is_superuser:
        return HttpResponseForbidden(
            "The review queue is available to the operator only."
        )
    evidence = merge_candidate_evidence(viewer_id(request), str(id))
    # Only the merge tab lazy-loads this partial, so its note links return there.
    return render(
        request,
        "brain/_review_evidence.html",
        {"evidence": evidence, "note_next": review_next_query("merge_candidates")},
    )


@brain_login_required
def experience_detail(request, id):
    if not brain_schema_present():
        return render(request, "brain/_schema_unavailable.html")
    detail = get_experience_detail(viewer_id(request), str(id))
    if detail is None:
        # Missing and private-and-not-mine are an identical 404 (US-3).
        raise Http404
    # Owner-only write controls; can_change_visibility is the owner predicate.
    detail["is_owner"] = detail["experience"]["can_change_visibility"]
    # A note opened from /review carries the tab to return to after a retract (#160).
    next_url = safe_next(request, request.GET.get("next"))
    detail["next_query"] = "?" + urlencode({"next": next_url}) if next_url else ""
    return render(request, "brain/experience_detail.html", detail)


@brain_login_required
def entity_detail(request, id):
    if not brain_schema_present():
        return render(request, "brain/_schema_unavailable.html")
    limit, offset = _pagination(request)
    detail = get_entity_detail(viewer_id(request), str(id), limit, offset)
    if detail is None:
        raise Http404
    detail["entity_id"] = str(id)
    detail["mentions_limit"] = limit
    return render(request, "brain/entity_detail.html", detail)


@brain_login_required
def search(request):
    if not brain_schema_present():
        return render(request, "brain/_schema_unavailable.html")
    query = (request.GET.get("q") or "").strip()
    limit = max(
        1, min(_int_param(request, "limit", DEFAULT_SEARCH_LIMIT), MAX_SEARCH_LIMIT)
    )
    # results is None until a query is run, distinguishing "no query yet" from
    # an empty result set in the template.
    viewer = viewer_id(request)
    context = {
        "q": query,
        "results": None,
        "error": False,
        "viewer": viewer,
        "limit": limit,
        "next_limit": min(limit + 10, MAX_SEARCH_LIMIT),
        "show_more": False,
    }
    if query:
        try:
            results = search_experiences(viewer, query, limit)
            context["results"] = results
            context["show_more"] = (
                bool(results) and len(results) == limit < MAX_SEARCH_LIMIT
            )
        except EmbeddingError:
            # The embedding service is a read-time dependency; degrade to a
            # retry-able message instead of a 500.
            context["error"] = True
    template = "brain/_results.html" if request.htmx else "brain/search.html"
    return render(request, template, context)


@brain_login_required
def entity_mentions(request, id):
    """htmx 'Load more' partial: one further page of an entity's mentions."""
    if not brain_schema_present():
        return render(request, "brain/_schema_unavailable.html")
    limit, offset = _pagination(request)
    page = get_entity_mentions(viewer_id(request), str(id), limit, offset)
    page["entity_id"] = str(id)
    page["mentions_limit"] = limit
    return render(request, "brain/_mentions_page.html", page)


def _redirect(request, url):
    """302 on a hard nav; 204 + HX-Redirect so htmx does a full client redirect."""
    if getattr(request, "htmx", False):
        response = HttpResponse(status=204)
        response["HX-Redirect"] = url
        return response
    return redirect(url)


def _owned_experience_or_deny(viewer, experience_id):
    """Load an experience for an owner-only GET; raise Http404/return 403 view."""
    detail = get_experience_detail(viewer, experience_id)
    if detail is None:
        raise Http404
    if not detail["experience"]["can_change_visibility"]:
        return None, HttpResponseForbidden("Only the owner may edit this experience.")
    return detail["experience"], None


@brain_login_required
def experience_edit(request, id):
    """GET the owner-only edit form; POST applies a content/metadata edit (US-5)."""
    if not brain_schema_present():
        return render(request, "brain/_schema_unavailable.html")
    viewer = viewer_id(request)
    experience_id = str(id)

    if request.method == "POST":
        return _do_edit(request, viewer, experience_id)

    experience, denied = _owned_experience_or_deny(viewer, experience_id)
    if denied is not None:
        return denied
    if not experience["is_live"]:
        # A superseded/deleted row is an audit artifact, not editable.
        raise Http404
    experience["metadata_json"] = _metadata_json(experience.get("metadata"))
    return render(request, "brain/edit.html", {"experience": experience})


def _metadata_json(metadata):
    """Pretty JSON for the edit textarea; empty string when there's no metadata."""
    return json.dumps(metadata, indent=2) if metadata else ""


def _do_edit(request, viewer, experience_id):
    kwargs = {}
    content = request.POST.get("content")
    if content:
        kwargs["content"] = content
    metadata_raw = (request.POST.get("metadata") or "").strip()
    if metadata_raw:
        try:
            kwargs["metadata"] = json.loads(metadata_raw)
        except json.JSONDecodeError:
            return _edit_error(
                request, viewer, experience_id, "Metadata must be valid JSON."
            )
    if not kwargs:
        return _edit_error(request, viewer, experience_id, "Nothing to change.")

    try:
        result = edit_experience(viewer, experience_id, **kwargs)
    except ExperienceNotFound as exc:
        raise Http404 from exc
    except NotOwner:
        return HttpResponseForbidden("Only the owner may edit this experience.")
    except EmbeddingError:
        return _edit_error(request, viewer, experience_id, _EDIT_SERVICE_ERROR)

    # On supersede the old row is now an audit artifact; land on the live version.
    target = result.get("new_id") or experience_id
    return _redirect(request, f"/experience/{target}")


def _edit_error(request, viewer, experience_id, message):
    # Re-render the form with the user's submitted text preserved (no write ran).
    detail = get_experience_detail(viewer, experience_id)
    if detail is None:
        raise Http404
    experience = detail["experience"]
    experience["metadata_json"] = _metadata_json(experience.get("metadata"))
    return render(
        request,
        "brain/edit.html",
        {
            "experience": experience,
            "error": message,
            "submitted_content": request.POST.get("content"),
            "submitted_metadata": request.POST.get("metadata"),
        },
    )


@brain_login_required
def experience_delete(request, id):
    """GET the owner-only confirm modal with usage counts; POST soft-deletes (US-6)."""
    if not brain_schema_present():
        return render(request, "brain/_schema_unavailable.html")
    viewer = viewer_id(request)
    experience_id = str(id)

    if request.method == "POST":
        return _retract_and_redirect(request, viewer, experience_id)

    experience, denied = _owned_experience_or_deny(viewer, experience_id)
    if denied is not None:
        return denied
    return render(
        request,
        "brain/_delete_modal.html",
        {
            "experience": experience,
            "usage": get_usage(viewer, experience_id),
            "cascade": _retract_cascade(viewer, experience_id),
            "next": safe_next(request, request.GET.get("next")),
        },
    )


def _retract_and_redirect(request, viewer, experience_id):
    """Retract one note, then return to the review tab it was opened from (#160)
    with a notice, or else stay on the note, which now shows a retracted banner."""
    next_url = safe_next(request, request.POST.get("next"))
    detail = get_experience_detail(viewer, experience_id) if next_url else None
    try:
        result = soft_delete_experience(viewer, experience_id)
    except ExperienceNotFound as exc:
        raise Http404 from exc
    except NotOwner:
        return HttpResponseForbidden("Only the owner may delete this experience.")
    if not next_url:
        # The row stays reachable, now with a deleted banner.
        return _redirect(request, f"/experience/{experience_id}")
    content = detail["experience"]["content"] if detail else ""
    messages.success(request, retract_notice(content, result), extra_tags=NOTICE_TAG)
    return _redirect(request, next_url)


def _retract_cascade(viewer, experience_id):
    """The cascade a retract of this note would run (#147), or None when it can't
    be previewed (a superseded note): the modal then falls back to its counts."""
    try:
        return retract_preview(viewer, [experience_id])["cascade"]
    except (ExperienceNotFound, NotOwner, Superseded):
        return None


MAX_RETRACT_BATCH = 50


def _retract_ids(querydict):
    """Normalised, deduped ids from repeated `id` params; None when the batch is invalid."""
    ids = []
    for raw in querydict.getlist("id"):
        try:
            value = str(uuid.UUID(raw))
        except ValueError:
            return None
        if value not in ids:
            ids.append(value)
    if not 1 <= len(ids) <= MAX_RETRACT_BATCH:
        return None
    return ids


@brain_login_required
def experiences_retract(request):
    """GET the bulk-retract confirm modal with counts; POST retracts the batch (#117)."""
    if request.method not in ("GET", "POST"):
        return HttpResponseNotAllowed(["GET", "POST"])
    if not brain_schema_present():
        return render(request, "brain/_schema_unavailable.html")
    ids = _retract_ids(request.POST if request.method == "POST" else request.GET)
    if ids is None:
        return HttpResponseBadRequest("Provide 1 to 50 valid experience ids.")
    viewer = viewer_id(request)
    try:
        if request.method == "POST":
            result = retract_experiences(viewer, ids)
        else:
            preview = retract_preview(viewer, ids)
    except ExperienceNotFound:
        return HttpResponse("Memory not found.", status=404)
    except NotOwner:
        return HttpResponseForbidden("Only the owner may retract these memories.")
    except Superseded:
        return HttpResponse("A selected memory has been superseded.", status=409)

    if request.method == "GET":
        return render(request, "brain/_retract_modal.html", {"preview": preview})
    gone = result["retracted"] + result["already_retracted"]
    response = render(
        request, "brain/_retract_done.html", {"count": len(result["retracted"])}
    )
    # ids drives row removal; retracted counts only rows that left the live feed
    # just now, which is what Recent's Load-more offset must shift by (#124).
    response["HX-Trigger"] = json.dumps(
        {"brain:retracted": {"ids": gone, "retracted": len(result["retracted"])}}
    )
    return response


@brain_login_required
def experience_visibility(request, id):
    """POST-only owner share toggle; returns the refreshed control partial (US-7)."""
    if not brain_schema_present():
        return render(request, "brain/_schema_unavailable.html")
    if request.method != "POST":
        return HttpResponseBadRequest("visibility is changed via POST")
    viewer = viewer_id(request)
    experience_id = str(id)
    try:
        result = set_visibility(
            viewer, experience_id, request.POST.get("visibility") or ""
        )
    except ValueError:
        return HttpResponseBadRequest("visibility must be 'private' or 'shared'")
    except ExperienceNotFound as exc:
        raise Http404 from exc
    except NotOwner:
        return HttpResponseForbidden("Only the owner may change visibility.")
    return render(
        request,
        "brain/_visibility_control.html",
        {
            "experience": {
                "id": experience_id,
                "visibility": result["visibility"],
                "is_owner": True,
            }
        },
    )
