# ABOUTME: Unit tests for the review return path (#160): building the note link's next,
# ABOUTME: accepting only local next values, and the retract notice's computed parts.
from urllib.parse import parse_qs, urlsplit

import pytest
from django.test import RequestFactory

from openbrain.brain.return_to import retract_notice, review_next_query, safe_next


def _next_from(query):
    return parse_qs(query.lstrip("?"))["next"][0]


def test_review_next_query_round_trips_surface_and_filter():
    query = review_next_query("disambiguations", "Acme & Co")

    target = urlsplit(_next_from(query))
    assert target.path == "/review"
    assert parse_qs(target.query) == {
        "surface": ["disambiguations"],
        "q": ["Acme & Co"],
    }


def test_review_next_query_omits_an_empty_filter():
    target = urlsplit(_next_from(review_next_query("merge_candidates", "  ")))
    assert parse_qs(target.query) == {"surface": ["merge_candidates"]}


@pytest.mark.parametrize(
    "value",
    ["/review?surface=disambiguations", "/review?surface=x&q=a%20b"],
)
def test_safe_next_accepts_a_local_path(value):
    request = RequestFactory().post("/experience/x/delete")
    assert safe_next(request, value) == value


@pytest.mark.parametrize(
    "value",
    [
        "https://evil.example/",
        "//evil.example",
        "///evil.example",
        "javascript:alert(1)",
        "",
        None,
    ],
)
def test_safe_next_rejects_anything_off_site(value):
    request = RequestFactory().post("/experience/x/delete")
    assert safe_next(request, value) is None


def test_retract_notice_names_the_note_and_what_closed():
    notice = retract_notice(
        "a" * 100,
        {"cancelled_guesses": ["t1", "t2"], "retracted_claim_ids": ["c1"]},
    )
    assert '"' + "a" * 80 + '…"' in notice
    assert "2 guesses" in notice
    assert "1 claim " in notice


def test_retract_notice_leaves_out_zero_counts():
    notice = retract_notice(
        "short note", {"cancelled_guesses": [], "retracted_claim_ids": []}
    )
    assert '"short note"' in notice
    assert "·" not in notice
