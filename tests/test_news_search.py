"""Tests for `artemis.scrapers.news_search`.

DDG is mocked — never hit the network. We assert on the query shape
(site:-restricted, district name quoted, term + filetype:pdf appended),
the dedup behaviour, and the PDF-only filter.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from artemis.scrapers import news_search as ns


def test_discover_returns_empty_for_blank_district():
    assert ns.discover("") == []


def test_discover_only_keeps_pdf_results():
    """Articles themselves (HTML pages) aren't candidates; only PDFs they
    link to. The scraper must filter the DDG results to PDF URLs."""
    fake_results = [
        {"url": "https://co.chalkbeat.org/2024/10/cba-explainer", "title": "explainer", "snippet": ""},
        {"url": "https://co.chalkbeat.org/uploads/dpsk12_cba_2024.pdf", "title": "DPS CBA", "snippet": ""},
    ]
    with (
        patch("artemis.scrapers.news_search._ddg_text", return_value=fake_results),
        patch("artemis.scrapers.news_search.time.sleep"),
    ):
        result = ns.discover("Denver Public Schools")
    urls = [c["url"] for c in result]
    assert all(u.lower().endswith(".pdf") for u in urls)


def test_discover_dedupes_across_sites_and_terms():
    """The same PDF found via multiple search queries must appear once."""
    fake_results = [
        {"url": "https://shared.example/cba_2024.pdf", "title": "CBA", "snippet": ""},
    ]
    with (
        patch("artemis.scrapers.news_search._ddg_text", return_value=fake_results),
        patch("artemis.scrapers.news_search.time.sleep"),
    ):
        result = ns.discover("DPS")
    assert len(result) == 1


def test_discover_runs_one_query_per_site_term_pair():
    """Verify the cross-product: len(_NEWS_SITES) × len(_QUERY_TERMS) DDG calls."""
    expected_calls = len(ns._NEWS_SITES) * len(ns._QUERY_TERMS)
    captured: list[str] = []

    def _fake_ddg(query, max_results=10):
        captured.append(query)
        return []

    with (
        patch("artemis.scrapers.news_search._ddg_text", side_effect=_fake_ddg),
        patch("artemis.scrapers.news_search.time.sleep"),
    ):
        ns.discover("Aurora Public Schools")
    assert len(captured) == expected_calls


def test_discover_quotes_district_name_in_query():
    """The district name must be wrapped in double quotes so DDG treats it
    as a phrase — without this, 'Aurora Public Schools' fragments and
    matches articles about generic auroras."""
    captured: list[str] = []

    def _fake_ddg(query, max_results=10):
        captured.append(query)
        return []

    with (
        patch("artemis.scrapers.news_search._ddg_text", side_effect=_fake_ddg),
        patch("artemis.scrapers.news_search.time.sleep"),
    ):
        ns.discover("Aurora Public Schools")
    # Every query must include the quoted district phrase
    assert all('"Aurora Public Schools"' in q for q in captured)


def test_discover_includes_site_restriction():
    captured: list[str] = []

    def _fake_ddg(query, max_results=10):
        captured.append(query)
        return []

    with (
        patch("artemis.scrapers.news_search._ddg_text", side_effect=_fake_ddg),
        patch("artemis.scrapers.news_search.time.sleep"),
    ):
        ns.discover("Cherry Creek")
    # All queries must be site-restricted (covers _NEWS_SITES range)
    assert all(q.startswith("site:") for q in captured)
    sites_used = {q.split()[0].split(":", 1)[1] for q in captured}
    # Every configured news site must appear at least once
    assert sites_used == set(ns._NEWS_SITES)


def test_discover_results_carry_news_search_source_and_score():
    fake_results = [
        {"url": "https://co.chalkbeat.org/uploads/teacher_cba_2024.pdf",
         "title": "Denver teachers ratify new CBA",
         "snippet": "covers steps and lanes"},
    ]
    with (
        patch("artemis.scrapers.news_search._ddg_text", return_value=fake_results),
        patch("artemis.scrapers.news_search.time.sleep"),
    ):
        result = ns.discover("Denver Public Schools")
    assert len(result) >= 1
    assert all(c["source"] == "news_search" for c in result)
    assert all(isinstance(c.get("score"), int) for c in result)


def test_discover_caps_at_max_candidates():
    """Even if hundreds of unique PDFs surface, output is capped."""
    many = [
        {"url": f"https://news.example/file_{i}.pdf", "title": f"file {i}", "snippet": ""}
        for i in range(200)
    ]
    # Each DDG call returns the same 200 results; dedupe collapses to 200
    with (
        patch("artemis.scrapers.news_search._ddg_text", return_value=many),
        patch("artemis.scrapers.news_search.time.sleep"),
    ):
        result = ns.discover("X")
    assert len(result) <= ns._MAX_CANDIDATES_PER_DISTRICT


def test_ddg_text_returns_empty_when_library_missing(monkeypatch):
    """ImportError on `ddgs` must yield [] not crash."""
    import builtins as _builtins
    real_import = _builtins.__import__

    def _failing_import(name, *args, **kwargs):
        if name == "ddgs":
            raise ImportError("not installed")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(_builtins, "__import__", _failing_import)
    assert ns._ddg_text("anything") == []
