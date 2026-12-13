# ABOUTME: The review return path (#160): note links opened from /review carry a next back to the tab,
# ABOUTME: the retract accepts only a local next, and the notice says what the retract closed.
from urllib.parse import urlencode

from django.template.defaultfilters import pluralize
from django.utils.http import url_has_allowed_host_and_scheme

NOTICE_TAG = "brain-notice"
_EXCERPT_CHARS = 80


def review_next_query(surface, query=None):
    """The `?next=` query string a /review note link carries back to its tab."""
    params = {"surface": surface}
    if query and query.strip():
        params["q"] = query.strip()
    return "?" + urlencode({"next": "/review?" + urlencode(params)})


def safe_next(request, value):
    """value when it is a path on this site, else None."""
    if value and url_has_allowed_host_and_scheme(
        value, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return value
    return None


def retract_notice(content, result):
    """One line naming the retracted note and the review items the retract closed."""
    excerpt = content[:_EXCERPT_CHARS]
    if len(content) > _EXCERPT_CHARS:
        excerpt += "…"
    parts = [f'Retracted "{excerpt}"']
    guesses = len(result.get("cancelled_guesses") or [])
    claims = len(result.get("retracted_claim_ids") or [])
    if guesses:
        parts.append(f"{guesses} guess{pluralize(guesses, 'es')} closed")
    if claims:
        parts.append(f"{claims} claim{pluralize(claims)} retracted")
    return " · ".join(parts)
