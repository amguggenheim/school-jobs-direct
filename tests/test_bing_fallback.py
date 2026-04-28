"""Tests for Bing fallback in discover_district.find_website().

When DDG is blocked (frequent), Bing acts as a fallback so auto-domain
correction still works.
"""
from __future__ import annotations

from unittest.mock import patch, MagicMock

from scripts.discover_district import (
    bing_search,
    _parse_bing_results,
    find_website,
    _Cache,
    _make_session,
)


def test_parse_bing_results_extracts_h2_links():
    html = '''
    <html><body>
    <li class="b_algo"><h2><a href="https://district.org">District Site</a></h2></li>
    <li class="b_algo"><h2><a href="https://other.org/page">Other</a></h2></li>
    </body></html>
    '''
    results = _parse_bing_results(html)
    assert "https://district.org" in results
    assert "https://other.org/page" in results
    assert len(results) == 2


def test_parse_bing_results_skips_bing_redirects():
    """Bing wraps some links in /ck/a redirects we can't easily decode."""
    html = '''
    <h2><a href="https://www.bing.com/ck/a?u=encoded">Redirect</a></h2>
    <h2><a href="https://real.org">Direct</a></h2>
    '''
    results = _parse_bing_results(html)
    assert "https://real.org" in results
    assert all("bing.com/ck/" not in r for r in results)


def test_parse_bing_results_skips_relative_and_anchor_links():
    html = '<h2><a href="/local">a</a></h2><h2><a href="#anchor">b</a></h2><h2><a href="javascript:void">c</a></h2>'
    assert _parse_bing_results(html) == []


def test_parse_bing_results_dedupes():
    html = '<h2><a href="https://x.org">a</a></h2><h2><a href="https://x.org">b</a></h2>'
    results = _parse_bing_results(html)
    assert results == ["https://x.org"]


def test_bing_search_returns_empty_on_non_200():
    cache = MagicMock()
    cache.get.return_value = (404, "", "")
    assert bing_search("test", MagicMock(), cache) == []


def test_bing_search_returns_empty_on_no_html():
    cache = MagicMock()
    cache.get.return_value = (200, "", "")
    assert bing_search("test", MagicMock(), cache) == []


def test_bing_search_calls_bing_url():
    cache = MagicMock()
    cache.get.return_value = (200, "", '<h2><a href="https://x.org">x</a></h2>')
    bing_search("Westminster Public Schools", MagicMock(), cache)
    fetched_url = cache.get.call_args.args[0]
    assert "bing.com/search" in fetched_url
    assert "q=" in fetched_url


def test_find_website_falls_back_to_bing_when_ddg_empty():
    """When DDG returns no candidates, Bing should be tried automatically."""
    with patch("scripts.discover_district.ddg_search", return_value=[]) as mock_ddg, \
         patch("scripts.discover_district.bing_search",
               return_value=["https://elizabeth.k12.co.us"]) as mock_bing:
        cache = MagicMock()
        # Simulate the URL being reachable when we follow it.
        cache.get.return_value = (200, "https://elizabeth.k12.co.us/", "")
        domain, website = find_website("Elizabeth SD C-1", MagicMock(), cache)
        assert mock_ddg.called
        assert mock_bing.called
        assert "elizabeth" in domain


def test_find_website_skips_bing_when_ddg_returns_results():
    """If DDG works, don't waste an extra round-trip on Bing."""
    with patch("scripts.discover_district.ddg_search",
               return_value=["https://x.k12.co.us"]) as mock_ddg, \
         patch("scripts.discover_district.bing_search") as mock_bing:
        cache = MagicMock()
        cache.get.return_value = (200, "https://x.k12.co.us/", "")
        find_website("X", MagicMock(), cache)
        assert mock_ddg.called
        assert not mock_bing.called  # DDG had results — no fallback needed
