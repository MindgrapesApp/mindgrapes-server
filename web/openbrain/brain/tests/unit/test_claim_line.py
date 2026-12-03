# ABOUTME: Unit tests for the shared claim-line partial used on experience and entity pages.
# ABOUTME: Pins the polarity markers so a retracted or denied claim never renders as live.
from django.template.loader import render_to_string


def _claim(polarity):
    return {
        "claim_id": "c1",
        "predicate": "works_at",
        "predicate_detail": None,
        "polarity": polarity,
        "subject": {"id": "s1", "canonical_name": "Grace", "kind": "person"},
        "object": {"id": None, "canonical_name": None, "kind": None, "literal": "Acme"},
    }


def test_retracted_claim_is_marked():
    html = render_to_string("brain/_claim_line.html", {"claim": _claim("retracted")})
    assert 'data-testid="claim-retracted"' in html


def test_denied_claim_is_marked():
    html = render_to_string("brain/_claim_line.html", {"claim": _claim("denied")})
    assert 'data-testid="claim-denied"' in html


def test_asserted_claim_carries_no_polarity_marker():
    html = render_to_string("brain/_claim_line.html", {"claim": _claim("asserted")})
    assert "claim-retracted" not in html
    assert "claim-denied" not in html
