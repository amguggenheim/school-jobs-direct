"""Tests for artemis/scrapers/bing_search.py — Bing Web Search API scraper."""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from artemis.scrapers import bing_search


def _mock_response(json_data=None, status_code=200):
    r = MagicMock()
    r.status_code = status_code
    r.json.return_value = json_data or {}
    r.raise_for_status = MagicMock()
    return r


class TestBingSearch:
    """Test the low-level _bing_search function."""

    @patch("artemis.scrapers.bing_search.requests.get")
    def test_successful_search(self, mock_get):
        mock_get.return_value = _mock_response({
            "webPages": {"value": [
                {"url": "https://d.com/salary.pdf", "name": "Salary Schedule", "snippet": "2024-2025"},
                {"url": "https://d.com/cba.pdf", "name": "CBA", "snippet": "Contract"},
            ]}
        })
        results = bing_search._bing_search("test query", "fake-key", 10)
        assert len(results) == 2
        assert results[0]["url"] == "https://d.com/salary.pdf"
        assert results[0]["title"] == "Salary Schedule"
        assert results[1]["snippet"] == "Contract"

    @patch("artemis.scrapers.bing_search.requests.get")
    def test_401_returns_empty(self, mock_get):
        mock_get.return_value = _mock_response(status_code=401)
        results = bing_search._bing_search("test", "bad-key")
        assert results == []

    @patch("artemis.scrapers.bing_search.requests.get")
    def test_429_returns_empty(self, mock_get):
        mock_get.return_value = _mock_response(status_code=429)
        results = bing_search._bing_search("test", "key")
        assert results == []

    @patch("artemis.scrapers.bing_search.requests.get")
    def test_exception_returns_empty(self, mock_get):
        mock_get.side_effect = Exception("network error")
        results = bing_search._bing_search("test", "key")
        assert results == []

    @patch("artemis.scrapers.bing_search.requests.get")
    def test_empty_webpages(self, mock_get):
        mock_get.return_value = _mock_response({"webPages": {"value": []}})
        results = bing_search._bing_search("test", "key")
        assert results == []

    @patch("artemis.scrapers.bing_search.requests.get")
    def test_missing_webpages_key(self, mock_get):
        mock_get.return_value = _mock_response({"someOther": "data"})
        results = bing_search._bing_search("test", "key")
        assert results == []

    @patch("artemis.scrapers.bing_search.requests.get")
    def test_skips_empty_urls(self, mock_get):
        mock_get.return_value = _mock_response({
            "webPages": {"value": [
                {"url": "", "name": "Empty"},
                {"url": "https://d.com/real.pdf", "name": "Real"},
            ]}
        })
        results = bing_search._bing_search("test", "key")
        assert len(results) == 1


class TestDiscover:
    """Test the discover function."""

    @patch.dict("os.environ", {"BING_API_KEY": ""})
    def test_no_api_key_returns_empty(self):
        assert bing_search.discover("Test SD", "test.com") == []

    @patch.dict("os.environ", {"BING_API_KEY": "fake"})
    def test_no_domain_returns_empty(self):
        assert bing_search.discover("Test SD", "") == []

    @patch.dict("os.environ", {"BING_API_KEY": "fake"})
    @patch("artemis.scrapers.bing_search._bing_search")
    @patch("artemis.scrapers.bing_search.time.sleep")
    def test_discover_returns_candidates(self, mock_sleep, mock_search):
        mock_search.return_value = [
            {"url": "https://test.com/salary-2024-2025.pdf", "title": "Salary", "snippet": "Schedule"},
        ]
        results = bing_search.discover("Test SD", "test.com")
        assert len(results) >= 1
        assert results[0]["source"] == "bing"
        assert results[0]["year"] == "2024"
        assert results[0]["filename"] == "salary-2024-2025.pdf"

    @patch.dict("os.environ", {"BING_API_KEY": "fake"})
    @patch("artemis.scrapers.bing_search._bing_search")
    @patch("artemis.scrapers.bing_search.time.sleep")
    def test_discover_deduplicates_urls(self, mock_sleep, mock_search):
        mock_search.return_value = [
            {"url": "https://test.com/same.pdf", "title": "A", "snippet": ""},
            {"url": "https://test.com/same.pdf", "title": "B", "snippet": ""},
        ]
        results = bing_search.discover("Test SD", "test.com")
        urls = [r["url"] for r in results]
        assert urls.count("https://test.com/same.pdf") == 1

    @patch.dict("os.environ", {"BING_API_KEY": "fake"})
    @patch("artemis.scrapers.bing_search._bing_search")
    @patch("artemis.scrapers.bing_search.time.sleep")
    def test_circuit_breaker_on_consecutive_blocks(self, mock_sleep, mock_search):
        mock_search.return_value = []  # all searches return empty
        results = bing_search.discover("Test SD", "test.com")
        # Should stop after 3 consecutive blocks (no successes)
        assert mock_search.call_count == 3
        assert results == []

    @patch.dict("os.environ", {"BING_API_KEY": "fake"})
    @patch("artemis.scrapers.bing_search._bing_search")
    @patch("artemis.scrapers.bing_search.time.sleep")
    def test_no_year_in_url(self, mock_sleep, mock_search):
        mock_search.return_value = [
            {"url": "https://test.com/document.pdf", "title": "Doc", "snippet": ""},
        ]
        results = bing_search.discover("Test SD", "test.com")
        assert results[0]["year"] == ""


class TestRun:
    """Test the run function."""

    @patch.dict("os.environ", {"BING_API_KEY": ""})
    def test_no_api_key_returns_zeros(self):
        result = bing_search.run("Test SD", "test.com", MagicMock())
        assert result == {"downloaded": 0, "errors": 0, "best_score": 0}

    @patch.dict("os.environ", {"BING_API_KEY": ""})
    def test_no_domain_returns_zeros(self):
        result = bing_search.run("Test SD", "", MagicMock())
        assert result == {"downloaded": 0, "errors": 0, "best_score": 0}

    @patch.dict("os.environ", {"BING_API_KEY": "fake"})
    @patch("artemis.scrapers.bing_search.discover")
    @patch("artemis.scrapers.bing_search.download_pdf")
    @patch("artemis.scrapers.bing_search.scorer.score", return_value=500)
    def test_run_downloads_high_score_pdfs(self, mock_score, mock_dl, mock_discover):
        mock_discover.return_value = [
            {"url": "https://d.com/salary.pdf", "title": "Salary", "snippet": "2025",
             "filename": "salary.pdf", "year": "2025"},
        ]
        mock_dl.return_value = True
        result = bing_search.run("Test SD", "test.com", MagicMock())
        assert result["downloaded"] == 1
        assert result["best_score"] == 500

    @patch.dict("os.environ", {"BING_API_KEY": "fake"})
    @patch("artemis.scrapers.bing_search.discover")
    @patch("artemis.scrapers.bing_search.scorer.score", return_value=10)
    def test_run_skips_low_score(self, mock_score, mock_discover):
        mock_discover.return_value = [
            {"url": "https://d.com/junk.pdf", "title": "Junk", "snippet": "",
             "filename": "junk.pdf", "year": ""},
        ]
        result = bing_search.run("Test SD", "test.com", MagicMock())
        assert result["downloaded"] == 0

    @patch.dict("os.environ", {"BING_API_KEY": "fake"})
    @patch("artemis.scrapers.bing_search.discover")
    def test_run_skips_non_pdf_urls(self, mock_discover):
        mock_discover.return_value = [
            {"url": "https://d.com/page.html", "title": "Page", "snippet": "",
             "filename": "page.html", "year": ""},
        ]
        result = bing_search.run("Test SD", "test.com", MagicMock())
        assert result["downloaded"] == 0

    @patch.dict("os.environ", {"BING_API_KEY": "fake"})
    @patch("artemis.scrapers.bing_search.discover")
    @patch("artemis.scrapers.bing_search.download_pdf")
    @patch("artemis.scrapers.bing_search.scorer.score", return_value=500)
    def test_run_handles_download_error(self, mock_score, mock_dl, mock_discover):
        mock_discover.return_value = [
            {"url": "https://d.com/salary.pdf", "title": "Salary", "snippet": "",
             "filename": "salary.pdf", "year": ""},
        ]
        mock_dl.side_effect = Exception("download failed")
        result = bing_search.run("Test SD", "test.com", MagicMock())
        assert result["errors"] == 1
        assert result["downloaded"] == 0
