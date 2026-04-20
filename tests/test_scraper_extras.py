"""Tests for EdJoinScraper, GenericHTMLScraper, and scrapers/registry.py."""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

SCRAPING_SETTINGS = {
    "request_delay_seconds": 0,
    "request_timeout_seconds": 5,
    "user_agent": "TestBot/1.0",
    "max_retries": 1,
}


def _cfg(name: str, url: str, scraper: str = "edjoin") -> dict:
    return {"name": name, "url": url, "scraper": scraper}


def _mock_resp(json_data=None, text: str = "", status_code: int = 200):
    m = MagicMock()
    m.status_code = status_code
    m.text = text
    m.url = "https://example.com/careers"
    m.raise_for_status = MagicMock()
    if json_data is not None:
        m.json.return_value = json_data
    return m


# ===========================================================================
# _parse_dotnet_date
# ===========================================================================

class TestParseDotnetDate:
    def setup_method(self):
        from scrapers.edjoin import _parse_dotnet_date
        self.parse = _parse_dotnet_date

    def test_valid_timestamp(self):
        # /Date(0)/ = 1970-01-01
        assert self.parse("/Date(0)/") == "1970-01-01"

    def test_real_timestamp(self):
        # 1770595200000 ms = 2026-02-09
        result = self.parse("/Date(1770595200000)/")
        assert result.startswith("2026-")

    def test_empty_string_returns_empty(self):
        assert self.parse("") == ""

    def test_none_returns_empty(self):
        assert self.parse(None) == ""

    def test_garbage_returns_empty(self):
        assert self.parse("not-a-date") == ""

    def test_missing_parens_returns_empty(self):
        assert self.parse("/Date 1234/") == ""


# ===========================================================================
# EdJoinScraper._extract_district_id
# ===========================================================================

class TestEdJoinExtractDistrictId:
    def _make_scraper(self, url: str):
        from scrapers.edjoin import EdJoinScraper
        return EdJoinScraper(_cfg("Test SD", url), SCRAPING_SETTINGS)

    def test_extracts_id(self):
        s = self._make_scraper("https://www.edjoin.org/Home/Jobs?districtID=770")
        assert s._extract_district_id() == "770"

    def test_no_id_returns_empty(self):
        s = self._make_scraper("https://www.edjoin.org/Home/Jobs")
        assert s._extract_district_id() == ""

    def test_multiple_params(self):
        s = self._make_scraper("https://www.edjoin.org/Home/Jobs?foo=bar&districtID=42&x=y")
        assert s._extract_district_id() == "42"


# ===========================================================================
# EdJoinScraper.fetch_listings
# ===========================================================================

class TestEdJoinFetchListings:
    def _scraper(self, url="https://www.edjoin.org/Home/Jobs?districtID=770"):
        from scrapers.edjoin import EdJoinScraper
        return EdJoinScraper(_cfg("Test SD", url), SCRAPING_SETTINGS)

    def test_no_district_id_returns_empty(self):
        s = self._scraper("https://www.edjoin.org/Home/Jobs")
        assert s.fetch_listings() == []

    def test_session_fail_returns_empty(self):
        s = self._scraper()
        with patch.object(s.session, "get", side_effect=Exception("timeout")):
            assert s.fetch_listings() == []

    def test_api_fail_returns_empty(self):
        s = self._scraper()
        # First call (session cookie) succeeds, second (API) fails
        good = _mock_resp(text="<html>")
        with patch.object(s.session, "get", side_effect=[good, Exception("API down")]):
            assert s.fetch_listings() == []

    def test_empty_data_returns_empty(self):
        s = self._scraper()
        cookie_resp = _mock_resp(text="<html>")
        api_resp = _mock_resp(json_data={"data": [], "totalPages": 1})
        with patch.object(s.session, "get", side_effect=[cookie_resp, api_resp]):
            assert s.fetch_listings() == []

    def test_single_job_parsed(self):
        s = self._scraper()
        cookie_resp = _mock_resp(text="<html>")
        api_resp = _mock_resp(json_data={
            "data": [{
                "postingID": "999",
                "positionTitle": "  Math Teacher  ",
                "districtName": "Test SD",
                "city": "Denver",
                "fullCountyName": "Denver County",
                "postingDate": "/Date(0)/",
                "displayUntil": "/Date(0)/",
                "categoryName": "Teaching",
            }],
            "totalPages": 1,
        })
        with patch.object(s.session, "get", side_effect=[cookie_resp, api_resp]):
            listings = s.fetch_listings()
        assert len(listings) == 1
        job = listings[0]
        assert job.title == "Math Teacher"
        assert job.url == "https://www.edjoin.org/Home/JobPosting/999"
        assert "Denver" in job.location

    def test_job_without_title_skipped(self):
        s = self._scraper()
        cookie_resp = _mock_resp(text="<html>")
        api_resp = _mock_resp(json_data={
            "data": [
                {"postingID": "1", "positionTitle": ""},  # no title — skip
                {"postingID": "2", "positionTitle": "Art Teacher",
                 "districtName": "Test SD", "city": "", "fullCountyName": "",
                 "postingDate": "", "displayUntil": "", "categoryName": ""},
            ],
            "totalPages": 1,
        })
        with patch.object(s.session, "get", side_effect=[cookie_resp, api_resp]):
            listings = s.fetch_listings()
        assert len(listings) == 1
        assert listings[0].title == "Art Teacher"

    def test_job_without_posting_id_skipped(self):
        s = self._scraper()
        cookie_resp = _mock_resp(text="<html>")
        api_resp = _mock_resp(json_data={
            "data": [
                {"postingID": "", "positionTitle": "Science Teacher"},
            ],
            "totalPages": 1,
        })
        with patch.object(s.session, "get", side_effect=[cookie_resp, api_resp]):
            assert s.fetch_listings() == []

    def test_pagination_stops_at_total_pages(self):
        s = self._scraper()
        cookie_resp = _mock_resp(text="<html>")
        page1 = _mock_resp(json_data={
            "data": [{"postingID": "1", "positionTitle": "Job 1",
                      "districtName": "D", "city": "", "fullCountyName": "",
                      "postingDate": "", "displayUntil": "", "categoryName": ""}],
            "totalPages": 2,
        })
        page2 = _mock_resp(json_data={
            "data": [{"postingID": "2", "positionTitle": "Job 2",
                      "districtName": "D", "city": "", "fullCountyName": "",
                      "postingDate": "", "displayUntil": "", "categoryName": ""}],
            "totalPages": 2,
        })
        with patch.object(s.session, "get", side_effect=[cookie_resp, page1, page2]):
            listings = s.fetch_listings()
        assert len(listings) == 2

    def test_city_county_combined(self):
        s = self._scraper()
        cookie_resp = _mock_resp(text="<html>")
        api_resp = _mock_resp(json_data={
            "data": [{"postingID": "5", "positionTitle": "Nurse",
                      "districtName": "Test SD", "city": "Boulder",
                      "fullCountyName": "Boulder County",
                      "postingDate": "", "displayUntil": "", "categoryName": ""}],
            "totalPages": 1,
        })
        with patch.object(s.session, "get", side_effect=[cookie_resp, api_resp]):
            listings = s.fetch_listings()
        assert listings[0].location == "Boulder, Boulder County"

    def test_city_only_no_county(self):
        s = self._scraper()
        cookie_resp = _mock_resp(text="<html>")
        api_resp = _mock_resp(json_data={
            "data": [{"postingID": "6", "positionTitle": "Nurse",
                      "districtName": "Test SD", "city": "Boulder",
                      "fullCountyName": "",
                      "postingDate": "", "displayUntil": "", "categoryName": ""}],
            "totalPages": 1,
        })
        with patch.object(s.session, "get", side_effect=[cookie_resp, api_resp]):
            listings = s.fetch_listings()
        assert listings[0].location == "Boulder"

    def test_uses_district_name_from_config_when_key_absent(self):
        s = self._scraper()
        cookie_resp = _mock_resp(text="<html>")
        api_resp = _mock_resp(json_data={
            "data": [{"postingID": "7", "positionTitle": "Teacher",
                      # districtName key absent — falls back to config name
                      "city": "", "fullCountyName": "",
                      "postingDate": "", "displayUntil": "", "categoryName": ""}],
            "totalPages": 1,
        })
        with patch.object(s.session, "get", side_effect=[cookie_resp, api_resp]):
            listings = s.fetch_listings()
        assert listings[0].district == "Test SD"

    def test_reported_total_but_zero_parsed_raises_blocked(self):
        # API claims jobs exist but nothing was parseable — that's the
        # silent-schema-change case the 3-point resilience contract is
        # meant to catch before the 3-run circuit breaker trips.
        from scrapers.base import ScraperBlocked
        s = self._scraper()
        cookie_resp = _mock_resp(text="<html>")
        api_resp = _mock_resp(json_data={
            "data": [
                # All entries unparseable: no postingID / no title
                {"postingID": "", "positionTitle": ""},
            ],
            "totalPages": 1,
            "total": 42,
        })
        with patch.object(s.session, "get", side_effect=[cookie_resp, api_resp]):
            with pytest.raises(ScraperBlocked):
                s.fetch_listings()


# ===========================================================================
# GenericHTMLScraper
# ===========================================================================

SIMPLE_HTML = """
<html><body>
  <a href="/jobs/math-teacher">Math Teacher Opening</a>
  <a href="/jobs/principal">Assistant Principal Position</a>
  <a href="/about">About Us</a>
  <a href="/login">Sign In</a>
  <a href="#">Anchor only</a>
  <a href="/jobs/x">Hi</a>
</body></html>
"""

class TestGenericHTMLScraper:
    def _scraper(self):
        from scrapers.generic_html import GenericHTMLScraper
        return GenericHTMLScraper(
            _cfg("Test SD", "https://example.com/careers", "generic_html"),
            SCRAPING_SETTINGS,
        )

    def test_fetch_failure_returns_empty(self):
        s = self._scraper()
        with patch.object(s, "_get", side_effect=Exception("timeout")):
            assert s.fetch_listings() == []

    def test_parse_returns_job_listings(self):
        s = self._scraper()
        resp = _mock_resp(text=SIMPLE_HTML)
        resp.url = "https://example.com/careers"
        with patch.object(s, "_get", return_value=resp):
            listings = s.fetch_listings()
        titles = [j.title for j in listings]
        assert "Math Teacher Opening" in titles
        assert "Assistant Principal Position" in titles

    def test_nav_links_skipped(self):
        s = self._scraper()
        resp = _mock_resp(text=SIMPLE_HTML)
        resp.url = "https://example.com/careers"
        with patch.object(s, "_get", return_value=resp):
            listings = s.fetch_listings()
        titles = [j.title for j in listings]
        assert "About Us" not in titles
        assert "Sign In" not in titles

    def test_anchor_only_skipped(self):
        s = self._scraper()
        html = '<html><body><a href="#">Anchor</a></body></html>'
        resp = _mock_resp(text=html)
        resp.url = "https://example.com/careers"
        with patch.object(s, "_get", return_value=resp):
            assert s.fetch_listings() == []

    def test_short_text_skipped(self):
        s = self._scraper()
        # "Hi" is 2 chars — below the 5-char minimum
        html = '<html><body><a href="/jobs/x">Hi</a></body></html>'
        resp = _mock_resp(text=html)
        resp.url = "https://example.com/careers"
        with patch.object(s, "_get", return_value=resp):
            assert s.fetch_listings() == []

    def test_duplicate_urls_deduplicated(self):
        s = self._scraper()
        html = """
        <html><body>
          <a href="/jobs/teacher">Math Teacher Opening</a>
          <a href="/jobs/teacher">Math Teacher Opening</a>
        </body></html>
        """
        resp = _mock_resp(text=html)
        resp.url = "https://example.com/careers"
        with patch.object(s, "_get", return_value=resp):
            listings = s.fetch_listings()
        assert len(listings) == 1

    def test_relative_urls_resolved(self):
        s = self._scraper()
        html = '<html><body><a href="/jobs/teacher">Principal Opening Here</a></body></html>'
        resp = _mock_resp(text=html)
        resp.url = "https://example.com/careers"
        with patch.object(s, "_get", return_value=resp):
            listings = s.fetch_listings()
        assert listings[0].url == "https://example.com/jobs/teacher"

    def test_district_name_set(self):
        s = self._scraper()
        html = '<html><body><a href="/jobs/1">Elementary Teacher Position</a></body></html>'
        resp = _mock_resp(text=html)
        resp.url = "https://example.com/careers"
        with patch.object(s, "_get", return_value=resp):
            listings = s.fetch_listings()
        assert listings[0].district == "Test SD"

    def test_same_page_link_skipped(self):
        s = self._scraper()
        # Link points back to the careers page itself
        html = '<html><body><a href="https://example.com/careers">Careers Home</a></body></html>'
        resp = _mock_resp(text=html)
        resp.url = "https://example.com/careers"
        with patch.object(s, "_get", return_value=resp):
            assert s.fetch_listings() == []

    def test_employment_markers_but_zero_links_raises_blocked(self):
        # Page advertises openings in body text but has no parseable links
        # — almost always a bot wall or rewritten layout. Surface as
        # blocked so anomaly detection catches it promptly.
        from scrapers.base import ScraperBlocked
        s = self._scraper()
        html = (
            "<html><body>"
            "<h1>Current Openings</h1>"
            "<p>We are hiring! Apply now for open positions.</p>"
            # No links with 5+ char text pointing anywhere useful
            "</body></html>"
        )
        resp = _mock_resp(text=html)
        resp.url = "https://example.com/careers"
        with patch.object(s, "_get", return_value=resp):
            with pytest.raises(ScraperBlocked):
                s.fetch_listings()

    def test_empty_page_without_markers_returns_empty(self):
        # No markers + no links should be a legitimate zero, not a block.
        s = self._scraper()
        html = "<html><body><p>Check back later.</p></body></html>"
        resp = _mock_resp(text=html)
        resp.url = "https://example.com/careers"
        with patch.object(s, "_get", return_value=resp):
            assert s.fetch_listings() == []


# ===========================================================================
# scrapers/registry.py
# ===========================================================================

class TestScraperRegistry:
    def test_valid_type_returns_instance(self):
        from scrapers.registry import get_scraper
        from scrapers.applitrack import AppliTrackScraper
        cfg = _cfg("Test SD", "https://example.com", "applitrack")
        s = get_scraper(cfg, SCRAPING_SETTINGS)
        assert isinstance(s, AppliTrackScraper)

    def test_generic_html_type(self):
        from scrapers.registry import get_scraper
        from scrapers.generic_html import GenericHTMLScraper
        cfg = _cfg("Test SD", "https://example.com", "generic_html")
        s = get_scraper(cfg, SCRAPING_SETTINGS)
        assert isinstance(s, GenericHTMLScraper)

    def test_unknown_type_falls_back_to_generic_html(self):
        from scrapers.registry import get_scraper
        from scrapers.generic_html import GenericHTMLScraper
        cfg = _cfg("Test SD", "https://example.com", "totally_unknown_scraper")
        s = get_scraper(cfg, SCRAPING_SETTINGS)
        assert isinstance(s, GenericHTMLScraper)

    def test_all_known_types_importable(self):
        """Every entry in _SCRAPER_MAP should resolve to an importable class."""
        from scrapers.registry import _SCRAPER_MAP, get_scraper
        for scraper_type, path in _SCRAPER_MAP.items():
            # Skip Playwright-based scrapers that require a live browser
            if scraper_type in ("browser", "oracle_hcm", "redrover"):
                continue
            cfg = _cfg("Test SD", "https://example.com/Home/Jobs?districtID=1", scraper_type)
            s = get_scraper(cfg, SCRAPING_SETTINGS)
            assert s is not None, f"{scraper_type} returned None"

    def test_import_error_falls_back_to_generic_html(self):
        from scrapers.registry import get_scraper
        from scrapers.generic_html import GenericHTMLScraper

        cfg = _cfg("Test SD", "https://example.com", "applitrack")
        with patch("importlib.import_module", side_effect=ImportError("simulated")):
            s = get_scraper(cfg, SCRAPING_SETTINGS)
        assert isinstance(s, GenericHTMLScraper)
