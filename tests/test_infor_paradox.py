"""Tests for InforParadoxScraper — targeting ~85%+ coverage.

All tests use mocked HTTP responses — no network calls.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch, PropertyMock

import pytest

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from storage.models import JobListing

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

SCRAPING_SETTINGS = {
    "request_delay_seconds": 0,
    "request_timeout_seconds": 5,
    "user_agent": "TestBot/1.0",
    "max_retries": 1,
}


def _make_config(name: str, url: str) -> dict:
    return {"name": name, "url": url, "scraper": "infor_paradox"}


def _mock_response(text: str = "", json_data=None, status_code: int = 200):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    resp.encoding = "utf-8"
    if json_data is not None:
        resp.json.return_value = json_data
    else:
        resp.json.return_value = {}
    return resp


def _scraper(name="TestDist", url="https://jobs.example.com"):
    from scrapers.infor_paradox import InforParadoxScraper
    return InforParadoxScraper(_make_config(name, url), SCRAPING_SETTINGS)


# ---------------------------------------------------------------------------
# Sample data
# ---------------------------------------------------------------------------

PARADOX_API_PAGE1 = {
    "totalJob": 3,
    "jobs": [
        {
            "title": "Math Teacher",
            "url": "https://jobs.example.com/job/1",
            "locations": [{"locationName": "Central High"}],
            "originalPostingDate": "2026-01-15",
        },
        {
            "title": "Custodian",
            "url": "https://jobs.example.com/job/2",
            "locations": [{"locationName": "Admin Building"}],
        },
    ],
}

PARADOX_API_PAGE2 = {
    "totalJob": 3,
    "jobs": [
        {
            "title": "Bus Driver",
            "url": "https://jobs.example.com/job/3",
            "locations": [{"locationName": "Transportation"}],
        },
    ],
}


# ---------------------------------------------------------------------------
# fetch_listings orchestration
# ---------------------------------------------------------------------------

class TestFetchListings:
    """Test the top-level fetch_listings method and its fallback chain."""

    def test_returns_paradox_api_results(self):
        scraper = _scraper()
        with patch.object(scraper, "_try_paradox_api", return_value=[
            JobListing(district="TestDist", title="Teacher", url="https://x.com/1"),
        ]):
            result = scraper.fetch_listings()
        assert len(result) == 1

    def test_falls_through_to_preload_when_api_empty(self):
        scraper = _scraper()
        preload_html = """<html><script>
        window.__PRELOAD_STATE__ = {"jobs": [{"title": "Art Teacher", "url": "https://jobs.example.com/job/5", "locations": [{"locationName": "East Elem"}]}]};
        </script></html>"""

        with patch.object(scraper, "_try_paradox_api", return_value=[]):
            with patch.object(scraper, "_get", return_value=_mock_response(text=preload_html)):
                result = scraper.fetch_listings()
        assert len(result) == 1
        assert result[0].title == "Art Teacher"

    def test_falls_through_to_api_endpoints(self):
        scraper = _scraper()
        api_html = '<script>var url = "https://api.example.com/api/jobs";</script>'
        api_json = [{"title": "Nurse", "url": "https://jobs.example.com/job/9"}]

        call_count = 0
        def mock_get(url, **kwargs):
            nonlocal call_count
            call_count += 1
            if "api.example.com" in url:
                return _mock_response(json_data=api_json)
            return _mock_response(text=api_html)

        with patch.object(scraper, "_try_paradox_api", return_value=[]):
            with patch.object(scraper, "_get", side_effect=mock_get):
                result = scraper.fetch_listings()
        assert len(result) == 1
        assert result[0].title == "Nurse"

    def test_falls_through_to_browser_fallback(self):
        scraper = _scraper()

        with patch.object(scraper, "_try_paradox_api", return_value=[]):
            with patch.object(scraper, "_get", return_value=_mock_response(text="<html></html>")):
                with patch.object(scraper, "_browser_fallback", return_value=[
                    JobListing(district="TestDist", title="Librarian", url="https://x.com/7"),
                ]):
                    result = scraper.fetch_listings()
        assert len(result) == 1
        assert result[0].title == "Librarian"

    def test_paradox_api_exception_falls_through(self):
        scraper = _scraper()

        with patch.object(scraper, "_try_paradox_api", side_effect=Exception("timeout")):
            with patch.object(scraper, "_get", return_value=_mock_response(text="<html></html>")):
                with patch.object(scraper, "_browser_fallback", return_value=[]):
                    result = scraper.fetch_listings()
        assert result == []

    def test_preload_exception_falls_through(self):
        scraper = _scraper()

        with patch.object(scraper, "_try_paradox_api", return_value=[]):
            with patch.object(scraper, "_get", side_effect=Exception("network")):
                with patch.object(scraper, "_browser_fallback", return_value=[]):
                    result = scraper.fetch_listings()
        assert result == []

    def test_api_endpoints_exception_falls_through(self):
        """When preload returns empty and _try_api_endpoints raises, browser fallback runs."""
        scraper = _scraper()
        call_count = 0

        def mock_get(url, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # First call: preload extraction
                return _mock_response(text="<html></html>")
            else:
                # Second call: _try_api_endpoints
                raise Exception("api fail")

        with patch.object(scraper, "_try_paradox_api", return_value=[]):
            with patch.object(scraper, "_get", side_effect=mock_get):
                with patch.object(scraper, "_browser_fallback", return_value=[]):
                    result = scraper.fetch_listings()
        assert result == []

    def test_browser_fallback_exception_returns_empty(self):
        scraper = _scraper()

        with patch.object(scraper, "_try_paradox_api", return_value=[]):
            with patch.object(scraper, "_get", return_value=_mock_response(text="<html></html>")):
                with patch.object(scraper, "_browser_fallback", side_effect=Exception("crash")):
                    result = scraper.fetch_listings()
        assert result == []


# ---------------------------------------------------------------------------
# _try_paradox_api
# ---------------------------------------------------------------------------

class TestParadoxAPI:
    def test_single_page(self):
        scraper = _scraper()
        api_data = {
            "totalJob": 2,
            "jobs": [
                {"title": "Teacher A", "url": "https://jobs.example.com/1", "locations": [{"locationName": "Elm"}]},
                {"title": "Teacher B", "url": "https://jobs.example.com/2", "locations": [{"locationName": "Oak"}]},
            ],
        }
        with patch.object(scraper, "_get", return_value=_mock_response()):
            with patch.object(scraper, "_post", return_value=_mock_response(json_data=api_data)):
                result = scraper._try_paradox_api()
        assert len(result) == 2

    def test_pagination(self):
        scraper = _scraper()
        call_count = 0

        def mock_post(url, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return _mock_response(json_data=PARADOX_API_PAGE1)
            else:
                return _mock_response(json_data=PARADOX_API_PAGE2)

        with patch.object(scraper, "_get", return_value=_mock_response()):
            with patch.object(scraper, "_post", side_effect=mock_post):
                result = scraper._try_paradox_api()
        assert len(result) == 3
        assert call_count == 2

    def test_empty_jobs_stops_pagination(self):
        scraper = _scraper()
        api_data = {"totalJob": 0, "jobs": []}

        with patch.object(scraper, "_get", return_value=_mock_response()):
            with patch.object(scraper, "_post", return_value=_mock_response(json_data=api_data)):
                result = scraper._try_paradox_api()
        assert result == []

    def test_total_jobs_but_unparseable_raises_blocked(self):
        # API claims 5 jobs exist, but every entry is missing the
        # required fields our extractor looks for — schema drift.
        # Should raise ScraperBlocked, not return silently empty.
        from scrapers.base import ScraperBlocked
        scraper = _scraper()
        api_data = {
            "totalJob": 5,
            "jobs": [
                {"nope": "nothing useful here"},
                {"also": "garbage"},
            ],
        }
        with patch.object(scraper, "_get", return_value=_mock_response()):
            with patch.object(scraper, "_post", return_value=_mock_response(json_data=api_data)):
                with pytest.raises(ScraperBlocked):
                    scraper._try_paradox_api()

    def test_cookie_retry_on_first_failure(self):
        """First POST fails, triggers cookie refresh, second attempt succeeds."""
        scraper = _scraper()
        api_data = {
            "totalJob": 1,
            "jobs": [{"title": "Teacher", "url": "https://jobs.example.com/1"}],
        }
        call_count = 0

        def mock_post(url, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise Exception("bad cookie")
            return _mock_response(json_data=api_data)

        with patch.object(scraper, "_get", return_value=_mock_response()):
            with patch.object(scraper, "_post", side_effect=mock_post):
                result = scraper._try_paradox_api()
        assert len(result) == 1
        # Should have been called twice (fail + retry)
        assert call_count == 2

    def test_cookie_retry_not_repeated(self):
        """After cookie retry, a second failure raises."""
        scraper = _scraper()
        call_count = 0

        def mock_post(url, **kwargs):
            nonlocal call_count
            call_count += 1
            raise Exception("persistent failure")

        with patch.object(scraper, "_get", return_value=_mock_response()):
            with patch.object(scraper, "_post", side_effect=mock_post):
                with pytest.raises(Exception, match="persistent failure"):
                    scraper._try_paradox_api()

    def test_posted_date_extracted(self):
        scraper = _scraper()
        api_data = {
            "totalJob": 1,
            "jobs": [{"title": "Counselor", "url": "https://jobs.example.com/1",
                       "originalPostingDate": "2026-02-01"}],
        }
        with patch.object(scraper, "_get", return_value=_mock_response()):
            with patch.object(scraper, "_post", return_value=_mock_response(json_data=api_data)):
                result = scraper._try_paradox_api()
        assert result[0].posted_date == "2026-02-01"

    def test_page_increments(self):
        """Verify page number increments when listings < totalJob."""
        scraper = _scraper()
        page_urls = []

        def mock_post(url, **kwargs):
            page_urls.append(url)
            if "page_number=1" in url:
                return _mock_response(json_data=PARADOX_API_PAGE1)
            return _mock_response(json_data=PARADOX_API_PAGE2)

        with patch.object(scraper, "_get", return_value=_mock_response()):
            with patch.object(scraper, "_post", side_effect=mock_post):
                scraper._try_paradox_api()

        assert "page_number=1" in page_urls[0]
        assert "page_number=2" in page_urls[1]


# ---------------------------------------------------------------------------
# _extract_from_preload
# ---------------------------------------------------------------------------

class TestExtractFromPreload:
    def test_preload_state_pattern(self):
        scraper = _scraper()
        html = """<script>window.__PRELOAD_STATE__ = {"jobs": [{"title": "Science Teacher", "url": "https://jobs.example.com/job/10"}]};</script>"""
        result = scraper._extract_from_preload(html)
        assert len(result) == 1
        assert result[0].title == "Science Teacher"

    def test_initial_state_pattern(self):
        scraper = _scraper()
        html = """<script>window.__INITIAL_STATE__ = {"jobs": [{"title": "PE Teacher", "url": "https://jobs.example.com/job/11"}]};</script>"""
        result = scraper._extract_from_preload(html)
        assert len(result) == 1

    def test_data_pattern(self):
        scraper = _scraper()
        html = """<script>window.__DATA__ = {"listings": [{"title": "Music Teacher", "url": "https://jobs.example.com/12"}]};</script>"""
        result = scraper._extract_from_preload(html)
        assert len(result) == 1

    def test_job_data_array_pattern(self):
        scraper = _scraper()
        html = """<script>window.jobData = [{"title": "Librarian", "url": "https://jobs.example.com/13"}];</script>"""
        result = scraper._extract_from_preload(html)
        assert len(result) == 1

    def test_no_match_returns_empty(self):
        scraper = _scraper()
        result = scraper._extract_from_preload("<html><body>No JS here</body></html>")
        assert result == []

    def test_invalid_json_skipped(self):
        scraper = _scraper()
        html = """<script>window.__PRELOAD_STATE__ = {not valid json};</script>"""
        result = scraper._extract_from_preload(html)
        assert result == []

    def test_partial_preload_returns_empty_for_pagination(self):
        """When preload has fewer jobs than totalJob, returns [] to trigger browser."""
        scraper = _scraper()
        data = {
            "totalJob": 50,
            "jobs": [
                {"title": "Teacher 1", "url": "https://jobs.example.com/1"},
                {"title": "Teacher 2", "url": "https://jobs.example.com/2"},
            ],
        }
        html = f"<script>window.__PRELOAD_STATE__ = {json.dumps(data)};</script>"
        result = scraper._extract_from_preload(html)
        assert result == []

    def test_complete_preload_returned(self):
        """When preload has all jobs (totalJob == count), returns them."""
        scraper = _scraper()
        data = {
            "totalJob": 2,
            "jobs": [
                {"title": "Teacher 1", "url": "https://jobs.example.com/1"},
                {"title": "Teacher 2", "url": "https://jobs.example.com/2"},
            ],
        }
        html = f"<script>window.__PRELOAD_STATE__ = {json.dumps(data)};</script>"
        result = scraper._extract_from_preload(html)
        assert len(result) == 2

    def test_preload_without_total_jobs(self):
        """When totalJob key is absent, returns whatever was found."""
        scraper = _scraper()
        data = {
            "jobs": [{"title": "Solo Teacher", "url": "https://jobs.example.com/1"}],
        }
        html = f"<script>window.__PRELOAD_STATE__ = {json.dumps(data)};</script>"
        result = scraper._extract_from_preload(html)
        assert len(result) == 1


# ---------------------------------------------------------------------------
# _find_total_jobs
# ---------------------------------------------------------------------------

class TestFindTotalJobs:
    def test_top_level_total_job(self):
        scraper = _scraper()
        assert scraper._find_total_jobs({"totalJob": 42}) == 42

    def test_nested_total(self):
        scraper = _scraper()
        assert scraper._find_total_jobs({"data": {"total": 15}}) == 15

    def test_total_jobs_key(self):
        scraper = _scraper()
        assert scraper._find_total_jobs({"totalJobs": 7}) == 7

    def test_total_count_key(self):
        scraper = _scraper()
        assert scraper._find_total_jobs({"totalCount": 3}) == 3

    def test_no_total_returns_none(self):
        scraper = _scraper()
        assert scraper._find_total_jobs({"foo": "bar"}) is None

    def test_list_returns_none(self):
        scraper = _scraper()
        assert scraper._find_total_jobs([{"title": "x"}]) is None

    def test_non_int_ignored(self):
        scraper = _scraper()
        assert scraper._find_total_jobs({"totalJob": "many"}) is None

    def test_deeply_nested(self):
        scraper = _scraper()
        data = {"level1": {"level2": {"totalJob": 99}}}
        assert scraper._find_total_jobs(data) == 99


# ---------------------------------------------------------------------------
# _parse_json_state
# ---------------------------------------------------------------------------

class TestParseJsonState:
    def test_list_input(self):
        scraper = _scraper()
        data = [
            {"title": "Teacher A", "url": "https://x.com/1"},
            {"title": "Teacher B", "url": "https://x.com/2"},
        ]
        result = scraper._parse_json_state(data)
        assert len(result) == 2

    def test_dict_with_job_arrays(self):
        scraper = _scraper()
        data = {
            "jobs": [
                {"title": "Teacher C", "url": "https://x.com/3"},
            ],
            "other": "stuff",
        }
        result = scraper._parse_json_state(data)
        assert len(result) == 1

    def test_nested_dict(self):
        scraper = _scraper()
        data = {
            "inner": {
                "listings": [{"title": "Teacher D", "url": "https://x.com/4"}],
            }
        }
        result = scraper._parse_json_state(data)
        assert len(result) == 1

    def test_empty_dict(self):
        scraper = _scraper()
        assert scraper._parse_json_state({}) == []

    def test_empty_list(self):
        scraper = _scraper()
        assert scraper._parse_json_state([]) == []

    def test_non_dict_items_in_list_skipped(self):
        scraper = _scraper()
        data = {"arr": ["string", 123, None]}
        result = scraper._parse_json_state(data)
        assert result == []


# ---------------------------------------------------------------------------
# _extract_job_from_dict
# ---------------------------------------------------------------------------

class TestExtractJobFromDict:
    def test_all_fields(self):
        scraper = _scraper()
        d = {
            "title": "English Teacher",
            "url": "https://jobs.example.com/job/1",
            "location": "West High",
            "postedDate": "2026-03-01",
        }
        listing = scraper._extract_job_from_dict(d)
        assert listing is not None
        assert listing.title == "English Teacher"
        assert listing.url == "https://jobs.example.com/job/1"
        assert listing.location == "West High"
        assert listing.posted_date == "2026-03-01"
        assert listing.district == "TestDist"

    def test_short_title_rejected(self):
        scraper = _scraper()
        assert scraper._extract_job_from_dict({"title": "Hi"}) is None

    def test_no_title_rejected(self):
        scraper = _scraper()
        assert scraper._extract_job_from_dict({"url": "https://x.com/1"}) is None

    def test_relative_url_resolved(self):
        scraper = _scraper()
        d = {"title": "Custodian", "originalURL": "custodian/job/ABC"}
        listing = scraper._extract_job_from_dict(d)
        assert listing.url == "https://jobs.example.com/custodian/job/ABC"

    def test_absolute_url_preserved(self):
        scraper = _scraper()
        d = {"title": "Custodian", "url": "https://other.com/job/1"}
        listing = scraper._extract_job_from_dict(d)
        assert listing.url == "https://other.com/job/1"

    def test_no_url_uses_base(self):
        scraper = _scraper()
        d = {"title": "Some Role"}
        listing = scraper._extract_job_from_dict(d)
        assert listing.url == "https://jobs.example.com"

    def test_locations_array_of_dicts(self):
        scraper = _scraper()
        d = {
            "title": "Teacher",
            "locations": [{"locationName": "Pine Elementary"}],
        }
        listing = scraper._extract_job_from_dict(d)
        assert listing.location == "Pine Elementary"

    def test_locations_array_name_fallback(self):
        scraper = _scraper()
        d = {
            "title": "Teacher",
            "locations": [{"name": "Cedar Middle"}],
        }
        listing = scraper._extract_job_from_dict(d)
        assert listing.location == "Cedar Middle"

    def test_locations_array_city_fallback(self):
        scraper = _scraper()
        d = {
            "title": "Teacher",
            "locations": [{"city": "Boulder"}],
        }
        listing = scraper._extract_job_from_dict(d)
        assert listing.location == "Boulder"

    def test_location_string(self):
        scraper = _scraper()
        d = {"title": "Teacher", "location": "Main Campus"}
        listing = scraper._extract_job_from_dict(d)
        assert listing.location == "Main Campus"

    def test_alternate_title_keys(self):
        scraper = _scraper()
        for key in ["jobTitle", "job_title", "name", "positionTitle", "position_title"]:
            d = {key: "Role Via " + key}
            listing = scraper._extract_job_from_dict(d)
            assert listing is not None
            assert listing.title == "Role Via " + key

    def test_alternate_url_keys(self):
        scraper = _scraper()
        for key in ["applyUrl", "apply_url", "link", "detailUrl", "detail_url", "jobUrl"]:
            d = {"title": "Teacher", key: "https://x.com/job/" + key}
            listing = scraper._extract_job_from_dict(d)
            assert listing.url == "https://x.com/job/" + key

    def test_alternate_date_keys(self):
        scraper = _scraper()
        for key in ["posted_date", "datePosted", "date_posted", "createdDate", "created_at", "updatedDate"]:
            d = {"title": "Teacher", key: "2026-01-01"}
            listing = scraper._extract_job_from_dict(d)
            assert listing.posted_date == "2026-01-01"

    def test_alternate_location_keys(self):
        scraper = _scraper()
        for key in ["locationText", "location_name", "locationName", "city", "site", "building", "school", "facility"]:
            d = {"title": "Teacher", key: "Place via " + key}
            listing = scraper._extract_job_from_dict(d)
            assert listing.location == "Place via " + key

    def test_empty_title_rejected(self):
        scraper = _scraper()
        assert scraper._extract_job_from_dict({"title": ""}) is None

    def test_whitespace_stripped(self):
        scraper = _scraper()
        d = {"title": "  Math Teacher  ", "location": "  High School  "}
        listing = scraper._extract_job_from_dict(d)
        assert listing.title == "Math Teacher"
        assert listing.location == "High School"


# ---------------------------------------------------------------------------
# _try_api_endpoints
# ---------------------------------------------------------------------------

class TestTryApiEndpoints:
    def test_finds_api_url_in_html(self):
        scraper = _scraper()
        html = '<script>fetch("https://api.example.com/api/jobs/list")</script>'

        def mock_get(url, **kwargs):
            if "api.example.com" in url:
                return _mock_response(json_data=[
                    {"title": "Found Via API", "url": "https://x.com/1"},
                ])
            return _mock_response()

        with patch.object(scraper, "_get", side_effect=mock_get):
            result = scraper._try_api_endpoints(html)
        assert len(result) == 1
        assert result[0].title == "Found Via API"

    def test_careers_api_pattern(self):
        scraper = _scraper()
        html = '<script>var x = "https://example.com/careers/api/v1";</script>'

        def mock_get(url, **kwargs):
            return _mock_response(json_data=[
                {"title": "Careers API Job", "url": "https://x.com/2"},
            ])

        with patch.object(scraper, "_get", side_effect=mock_get):
            result = scraper._try_api_endpoints(html)
        assert len(result) == 1

    def test_relative_api_pattern(self):
        scraper = _scraper()
        html = '<script>var x = "/api/search-jobs";</script>'

        def mock_get(url, **kwargs):
            return _mock_response(json_data=[
                {"title": "Relative API Job", "url": "https://x.com/3"},
            ])

        with patch.object(scraper, "_get", side_effect=mock_get):
            result = scraper._try_api_endpoints(html)
        assert len(result) == 1

    def test_no_api_urls_returns_empty(self):
        scraper = _scraper()
        result = scraper._try_api_endpoints("<html><body>Nothing</body></html>")
        assert result == []

    def test_api_request_failure_continues(self):
        scraper = _scraper()
        html = '<script>fetch("https://api.example.com/api/jobs")</script>'

        with patch.object(scraper, "_get", side_effect=Exception("network error")):
            result = scraper._try_api_endpoints(html)
        assert result == []

    def test_api_returns_no_listings_continues(self):
        scraper = _scraper()
        html = '<script>fetch("https://api1.example.com/api/jobs"); fetch("https://api2.example.com/api/jobs");</script>'

        call_count = 0
        def mock_get(url, **kwargs):
            nonlocal call_count
            call_count += 1
            if "api1" in url:
                return _mock_response(json_data={"empty": True})
            return _mock_response(json_data=[
                {"title": "From Second API", "url": "https://x.com/5"},
            ])

        with patch.object(scraper, "_get", side_effect=mock_get):
            result = scraper._try_api_endpoints(html)
        assert len(result) == 1
        assert result[0].title == "From Second API"


# ---------------------------------------------------------------------------
# _browser_fallback
# ---------------------------------------------------------------------------

class TestBrowserFallback:
    def test_playwright_not_installed(self):
        scraper = _scraper()
        with patch.dict("sys.modules", {"playwright": None, "playwright.sync_api": None}):
            with patch("builtins.__import__", side_effect=ImportError("no playwright")):
                result = scraper._browser_fallback()
        assert result == []

    def test_uses_shared_browser(self):
        scraper = _scraper()
        mock_browser = MagicMock()
        mock_context = MagicMock()
        mock_page = MagicMock()
        mock_browser.new_context.return_value = mock_context
        mock_context.new_page.return_value = mock_page
        mock_page.evaluate.return_value = [
            {"title": "Browser Job", "url": "https://x.com/job/1"},
        ]
        mock_page.query_selector.return_value = None

        with patch.object(scraper, "_get_browser", return_value=mock_browser):
            result = scraper._browser_fallback()
        assert len(result) == 1
        assert result[0].title == "Browser Job"
        mock_context.close.assert_called_once()

    def test_launches_new_browser_when_no_shared(self):
        scraper = _scraper()
        mock_browser = MagicMock()
        mock_context = MagicMock()
        mock_page = MagicMock()
        mock_browser.new_context.return_value = mock_context
        mock_context.new_page.return_value = mock_page
        mock_page.evaluate.return_value = []
        mock_page.query_selector.return_value = None

        mock_pw = MagicMock()
        mock_pw.chromium.launch.return_value = mock_browser

        with patch.object(scraper, "_get_browser", return_value=None):
            with patch("playwright.sync_api.sync_playwright") as mock_sync_pw:
                mock_sync_pw.return_value.__enter__ = MagicMock(return_value=mock_pw)
                mock_sync_pw.return_value.__exit__ = MagicMock(return_value=False)
                result = scraper._browser_fallback()
        assert result == []
        mock_browser.close.assert_called_once()


# ---------------------------------------------------------------------------
# _scrape_links_with_browser
# ---------------------------------------------------------------------------

class TestScrapeLinksWithBrowser:
    def _make_mock_browser(self, pages_data, has_next=False):
        mock_browser = MagicMock()
        mock_context = MagicMock()
        mock_page = MagicMock()
        mock_browser.new_context.return_value = mock_context
        mock_context.new_page.return_value = mock_page

        mock_page.evaluate.side_effect = pages_data
        if has_next:
            next_btn = MagicMock()
            next_btn.is_enabled.side_effect = [True, False]
            mock_page.query_selector.side_effect = [next_btn, None]
        else:
            mock_page.query_selector.return_value = None

        return mock_browser, mock_context, mock_page

    def test_extracts_links(self):
        scraper = _scraper()
        links = [
            {"title": "Job One", "url": "https://x.com/job/1"},
            {"title": "Job Two", "url": "https://x.com/job/2"},
        ]
        browser, ctx, page = self._make_mock_browser([links])

        result = scraper._scrape_links_with_browser(browser)
        assert len(result) == 2
        assert result[0].title == "Job One"
        assert result[0].district == "TestDist"
        ctx.close.assert_called_once()

    def test_deduplicates_urls(self):
        scraper = _scraper()
        links = [
            {"title": "Job One", "url": "https://x.com/job/1"},
            {"title": "Job One Dup", "url": "https://x.com/job/1"},
        ]
        browser, ctx, page = self._make_mock_browser([links])

        result = scraper._scrape_links_with_browser(browser)
        assert len(result) == 1

    def test_pagination_with_next_button(self):
        scraper = _scraper()
        page1_links = [{"title": "Page 1 Job", "url": "https://x.com/job/1"}]
        page2_links = [{"title": "Page 2 Job", "url": "https://x.com/job/2"}]
        browser, ctx, page = self._make_mock_browser(
            [page1_links, page2_links], has_next=True
        )

        result = scraper._scrape_links_with_browser(browser)
        assert len(result) == 2

    def test_context_closed_on_exception(self):
        scraper = _scraper()
        mock_browser = MagicMock()
        mock_context = MagicMock()
        mock_page = MagicMock()
        mock_browser.new_context.return_value = mock_context
        mock_context.new_page.return_value = mock_page
        mock_page.goto.side_effect = Exception("timeout")

        with pytest.raises(Exception, match="timeout"):
            scraper._scrape_links_with_browser(mock_browser)
        mock_context.close.assert_called_once()

    def test_empty_page(self):
        scraper = _scraper()
        browser, ctx, page = self._make_mock_browser([[]])

        result = scraper._scrape_links_with_browser(browser)
        assert result == []
