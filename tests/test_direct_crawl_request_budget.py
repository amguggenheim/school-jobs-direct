"""Tests for the per-domain request budget in artemis.scrapers.direct_crawl.

The budget caps fetches per domain per discover() call. At CO+DE scale
it shouldn't fire; at 50-state scale it prevents looking like a DDoS to
small district webmasters.
"""
from __future__ import annotations

from unittest.mock import patch, MagicMock

import pytest

from artemis.scrapers import direct_crawl as dc


@pytest.fixture(autouse=True)
def _reset_budget():
    """Each test gets a clean budget state."""
    dc._reset_request_budget()
    yield
    dc._reset_request_budget()


# ── _consume_request_budget ────────────────────────────────────────────────

def test_consume_under_budget_returns_true():
    """First few requests against a domain succeed."""
    for _ in range(5):
        assert dc._consume_request_budget("https://district.org/page") is True


def test_consume_at_budget_returns_true_for_last():
    """The Nth request (where N == budget) is the LAST allowed."""
    budget = dc._REQUEST_BUDGET_DEFAULT
    for i in range(budget):
        assert dc._consume_request_budget("https://district.org/page") is True


def test_consume_over_budget_returns_false():
    budget = dc._REQUEST_BUDGET_DEFAULT
    for _ in range(budget):
        dc._consume_request_budget("https://district.org/page")
    # The (budget+1)-th call exhausts and is suppressed
    assert dc._consume_request_budget("https://district.org/page") is False


def test_budget_is_per_domain():
    """A district A's budget exhaustion shouldn't block district B."""
    budget = dc._REQUEST_BUDGET_DEFAULT
    for _ in range(budget):
        dc._consume_request_budget("https://district-a.org/page")
    # district-b is independent
    assert dc._consume_request_budget("https://district-b.org/page") is True


def test_budget_normalizes_netloc_case():
    """DOMAIN.ORG and domain.org should share a budget."""
    budget = dc._REQUEST_BUDGET_DEFAULT
    for _ in range(budget):
        dc._consume_request_budget("https://DISTRICT.ORG/page")
    # Same domain in different case → still over budget
    assert dc._consume_request_budget("https://district.org/page") is False


def test_consume_handles_missing_netloc_gracefully():
    """Malformed URL (no netloc) shouldn't crash; returns True so the
    request still goes through (caller will handle the error)."""
    assert dc._consume_request_budget("") is True
    assert dc._consume_request_budget("not-a-url") is True


# ── _reset_request_budget ──────────────────────────────────────────────────

def test_reset_clears_state():
    budget = dc._REQUEST_BUDGET_DEFAULT
    for _ in range(budget):
        dc._consume_request_budget("https://district.org/page")
    # Just under budget after exhausting
    assert dc._consume_request_budget("https://district.org/page") is False

    dc._reset_request_budget()
    # After reset, fresh budget
    assert dc._consume_request_budget("https://district.org/page") is True


# ── _fetch_html_with_url respects the budget ──────────────────────────────

def test_fetch_html_suppresses_over_budget(caplog):
    """When budget is exhausted, _fetch_html_with_url returns (None, None)
    without ever calling session.get."""
    sess = MagicMock()
    # Pre-exhaust the budget for this domain
    for _ in range(dc._REQUEST_BUDGET_DEFAULT):
        dc._consume_request_budget("https://district.org/page")

    with caplog.at_level("WARNING", logger="artemis"):
        html, final = dc._fetch_html_with_url("https://district.org/page", sess)

    assert html is None
    assert final is None
    sess.get.assert_not_called()
    # Verify the warning surfaces in logs
    assert any("budget" in r.message.lower() for r in caplog.records)


def test_fetch_html_under_budget_proceeds_to_request():
    """When under budget, _fetch_html_with_url makes the request as usual."""
    sess = MagicMock()
    resp = MagicMock()
    resp.status_code = 200
    resp.text = "<html>ok</html>"
    resp.url = "https://district.org/page"
    resp.raise_for_status = MagicMock()
    sess.get.return_value = resp

    with patch("artemis.utils.rate_limiter.politely"):
        html, final = dc._fetch_html_with_url("https://district.org/page", sess)
    assert html == "<html>ok</html>"
    assert final == "https://district.org/page"
    sess.get.assert_called_once()
