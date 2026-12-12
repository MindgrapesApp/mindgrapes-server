# ABOUTME: Unit tests for looks_like_source_code, the rule that keeps code identifiers out of memory (#146).
# ABOUTME: Names are made up; positives are code-shaped, negatives are products, domains, devices and plain words.
import pytest

from openbrain.brain.services.code_names import is_code_entity, looks_like_source_code

CODE = [
    "invoice_parser.py",
    "invoice_parser.py line 40",
    "src/billing/views.py",
    "useCart.ts:88",
    "AppDelegate.mm",
    "compute_totals()",
    "render_page() function",
    "Order.objects.get(pk=...)",
    "fetchQuote()",
    "TAX_RATE_TABLE",
    "parser.py TAX_RATE_TABLE",
    "cart_item_count",
    "null tenant_id value",
    "POST /orders/apply_coupon",
    "billingQueue",
    "normalizeSku helper",
    "Order.unitPrice",
    "InvoiceFormatter.formatTotals",
    "window.locationHash",
    "app.orders table",
    "sales.match_orders function",
    "com.acme.sdk.core",
    "unit_test_for_setPrice",
    ".env",
    ".env.local",
    ".env.acme-dev",
    ".env.acme-prod",
    "config/.env.prod",
    "billing_view.py line 131",
]

NOT_CODE = [
    "iOS 26",
    "macOS",
    "watchOS app",
    "iPhone",
    "Acme iOS",
    "AcmeDx decision meeting",
    "BigCorp",
    "eBay",
    "GL.iNet router",
    "acme.com",
    "app.acme.com",
    "shop.acme.co.uk",
    "Claude.ai",
    "openbrain-mcp.example.ts.net",
    "git@gitlab.com",
    "@acme_dev scope",
    "@acme_dev/cli",
    "deploy.md",
    "docs/deploy.md",
    "BILLING_DESIGN.md",
    "Envoy proxy",
    "environment.md",
    "docker-compose.yml",
    "light.kitchen_overhead",
    "switch.office_fan",
    "scene.movie_night",
    "automation.water_leak_alarm",
    "SDK v203",
    "release 4.4.1.1",
    "Ada Lovelace",
    "market selection",
    "PR #635",
    "2026-04-08",
    "",
    "Node.js",
    "Vue.js",
    "D3.js",
    "photo.jpg",
    "report.pdf",
    "budget.xlsx",
    "ada.lovelace@example.com",
    "IMG_1234",
    "DSC_0001",
    "COVID_19",
]


@pytest.mark.parametrize("name", CODE)
def test_code_shaped_names_are_code(name):
    assert looks_like_source_code(name) is True


@pytest.mark.parametrize("name", NOT_CODE)
def test_products_domains_devices_and_words_are_not_code(name):
    assert looks_like_source_code(name) is False


@pytest.mark.parametrize("name", ["ada.lovelace", "deGrasse Tyson", "sam_client"])
def test_people_and_animals_are_never_code(name):
    assert is_code_entity(name, "person") is False
    assert is_code_entity(name, "animal") is False


def test_other_kinds_follow_the_name_rule():
    assert is_code_entity("invoice_parser.py", "concept") is True
    assert is_code_entity("Acme iOS", "org") is False
