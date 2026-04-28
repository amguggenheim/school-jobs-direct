"""Tests for direct_crawl parent-context propagation.

The bug we're guarding against: PDF links found on a known salary page
(e.g. Westminster's `/financial-transparency/salary-schedules`) had
empty `snippet` and opaque URLs, so the scorer's relevance gate killed
them at score 0. _collect_pdf_links now accepts `parent_context` and
threads it into each candidate's snippet, letting the page context
carry signal that the URL/title alone can't.
"""
from __future__ import annotations

from artemis.scrapers.direct_crawl import (
    _collect_pdf_links,
    _extract_page_context,
)


def test_extract_page_context_pulls_title():
    html = "<html><head><title>Salary Schedules - Westminster Public Schools</title></head></html>"
    ctx = _extract_page_context(html, "https://wps.org/foo")
    assert "Salary Schedules" in ctx
    assert "Westminster" in ctx


def test_extract_page_context_pulls_url_slug():
    html = "<html></html>"  # no title
    ctx = _extract_page_context(html, "https://district.org/departments/financial/salary-schedules")
    assert "salary schedules" in ctx
    assert "departments" in ctx
    assert "-" not in ctx  # hyphens normalized to spaces


def test_extract_page_context_combines_title_and_slug():
    html = "<html><head><title>HR Page</title></head></html>"
    ctx = _extract_page_context(html, "https://x.org/staff/salary-schedules")
    assert "HR Page" in ctx
    assert "salary schedules" in ctx


def test_extract_page_context_caps_length():
    long_title = "x" * 500
    html = f"<html><head><title>{long_title}</title></head></html>"
    ctx = _extract_page_context(html, "https://x.org/")
    assert len(ctx) <= 300


def test_extract_page_context_handles_garbage():
    """Malformed HTML and bad URLs don't crash."""
    assert _extract_page_context("", "") == ""
    assert _extract_page_context("<<broken>>", "not a url") != ""  # falls back to slug


def test_collect_pdf_links_default_snippet_empty():
    """Backward compat: when caller doesn't pass parent_context, snippet stays empty."""
    html = '<html><body><a href="/foo.pdf">Foo</a></body></html>'
    items = _collect_pdf_links(html, "https://x.org/")
    assert len(items) == 1
    assert items[0]["snippet"] == ""


def test_collect_pdf_links_propagates_parent_context():
    html = '<html><body><a href="/foo.pdf">Educational Support Personnel</a></body></html>'
    items = _collect_pdf_links(
        html,
        "https://wps.org/salary-schedules",
        parent_context="Salary Schedules - Westminster Public Schools",
    )
    assert len(items) == 1
    assert "Salary Schedules" in items[0]["snippet"]
    assert items[0]["title"] == "Educational Support Personnel"


def test_context_lifts_opaque_url_above_relevance_gate():
    """End-to-end: opaque URL + minimal title + salary-page context >= MIN_DOWNLOAD_SCORE."""
    from artemis.utils.scorer import score
    from artemis.config import MIN_DOWNLOAD_SCORE
    s_no_ctx = score(
        url="https://wps.org/fs/resource-manager/view/abc-123",
        title="Educational Support Personnel",
        snippet="",
        year="2025",
    )
    s_with_ctx = score(
        url="https://wps.org/fs/resource-manager/view/abc-123",
        title="Educational Support Personnel",
        snippet="Salary Schedules - Westminster Public Schools | departments financial transparency salary schedules",
        year="2025",
    )
    # Without context: relevance gate kills it (no salary keyword)
    assert s_no_ctx == 0
    # With context: salary keyword in snippet → passes gate, rich-tier scores it
    assert s_with_ctx >= MIN_DOWNLOAD_SCORE
