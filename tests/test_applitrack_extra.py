"""Additional AppliTrack scraper tests — SPA API, default.aspx fallback, redirect handling."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch, PropertyMock

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from storage.models import JobListing

SCRAPING_SETTINGS = {
    "request_delay_seconds": 0,
    "request_timeout_seconds": 5,
    "user_agent": "TestBot/1.0",
    "max_retries": 1,
}


def _make_config(name, url):
    return {"name": name, "url": url, "scraper": "applitrack"}


def _mock_resp(text="", status=200, json_data=None, headers=None):
    r = MagicMock()
    r.status_code = status
    r.text = text
    r.encoding = "latin-1"
    r.headers = headers or {}
    if json_data is not None:
        r.json.return_value = json_data
    else:
        r.json.side_effect = ValueError("No JSON")
    return r


class TestSpaApiFallback:
    """Test _try_spa_api_fallback — the JSON API probe."""

    def test_spa_api_returns_listings(self):
        from scrapers.applitrack import AppliTrackScraper
        scraper = AppliTrackScraper(
            _make_config("Test SD", "https://www.applitrack.com/test/onlineapp/"), SCRAPING_SETTINGS
        )
        api_data = [
            {"jobId": "101", "title": "Math Teacher", "location": "Denver", "postedDate": "2025-01-15"},
            {"jobId": "102", "title": "Science Teacher", "location": "Aurora", "postedDate": "2025-01-16"},
        ]
        api_resp = _mock_resp(json_data=api_data)

        with patch.object(scraper, "_get", return_value=api_resp), \
             patch.object(scraper, "_safe_json", return_value=api_data):
            listings = scraper._try_spa_api_fallback("https://www.applitrack.com/test/onlineapp/")

        assert len(listings) == 2
        assert listings[0].title == "Math Teacher"
        assert "101" in listings[0].url

    def test_spa_api_empty_returns_empty(self):
        from scrapers.applitrack import AppliTrackScraper
        scraper = AppliTrackScraper(
            _make_config("Test SD", "https://www.applitrack.com/test/onlineapp/"), SCRAPING_SETTINGS
        )
        with patch.object(scraper, "_get", return_value=_mock_resp(json_data=[])), \
             patch.object(scraper, "_safe_json", return_value=[]):
            listings = scraper._try_spa_api_fallback("https://www.applitrack.com/test/onlineapp/")
        assert listings == []

    def test_spa_api_exception_returns_empty(self):
        from scrapers.applitrack import AppliTrackScraper
        scraper = AppliTrackScraper(
            _make_config("Test SD", "https://www.applitrack.com/test/onlineapp/"), SCRAPING_SETTINGS
        )
        with patch.object(scraper, "_get", side_effect=Exception("timeout")):
            listings = scraper._try_spa_api_fallback("https://www.applitrack.com/test/onlineapp/")
        assert listings == []

    def test_spa_api_deduplicates_job_ids(self):
        from scrapers.applitrack import AppliTrackScraper
        scraper = AppliTrackScraper(
            _make_config("Test SD", "https://www.applitrack.com/test/onlineapp/"), SCRAPING_SETTINGS
        )
        api_data = [
            {"jobId": "101", "title": "Math Teacher", "location": "Denver"},
            {"jobId": "101", "title": "Math Teacher Dup", "location": "Denver"},
        ]
        with patch.object(scraper, "_get", return_value=_mock_resp(json_data=api_data)), \
             patch.object(scraper, "_safe_json", return_value=api_data):
            listings = scraper._try_spa_api_fallback("https://www.applitrack.com/test/onlineapp/")
        assert len(listings) == 1

    def test_spa_api_skips_no_title(self):
        from scrapers.applitrack import AppliTrackScraper
        scraper = AppliTrackScraper(
            _make_config("Test SD", "https://www.applitrack.com/test/onlineapp/"), SCRAPING_SETTINGS
        )
        api_data = [
            {"jobId": "101", "title": "", "location": "Denver"},
            {"jobId": "102", "title": "Valid", "location": "Denver"},
        ]
        with patch.object(scraper, "_get", return_value=_mock_resp(json_data=api_data)), \
             patch.object(scraper, "_safe_json", return_value=api_data):
            listings = scraper._try_spa_api_fallback("https://www.applitrack.com/test/onlineapp/")
        assert len(listings) == 1
        assert listings[0].title == "Valid"

    def test_spa_api_data_key_variant(self):
        """Test JSON with 'data' key instead of plain array."""
        from scrapers.applitrack import AppliTrackScraper
        scraper = AppliTrackScraper(
            _make_config("Test SD", "https://www.applitrack.com/test/onlineapp/"), SCRAPING_SETTINGS
        )
        api_data = {"data": [{"jobId": "1", "title": "Teacher", "location": "A"}]}
        with patch.object(scraper, "_get", return_value=_mock_resp(json_data=api_data)), \
             patch.object(scraper, "_safe_json", return_value=api_data):
            listings = scraper._try_spa_api_fallback("https://www.applitrack.com/test/onlineapp/")
        assert len(listings) == 1

    def test_spa_api_alternate_field_names(self):
        """Test alternate JSON field names (Title, JobID, Location)."""
        from scrapers.applitrack import AppliTrackScraper
        scraper = AppliTrackScraper(
            _make_config("Test SD", "https://www.applitrack.com/test/onlineapp/"), SCRAPING_SETTINGS
        )
        api_data = [{"JobID": "1", "Title": "Teacher", "Location": "Denver"}]
        with patch.object(scraper, "_get", return_value=_mock_resp(json_data=api_data)), \
             patch.object(scraper, "_safe_json", return_value=api_data):
            listings = scraper._try_spa_api_fallback("https://www.applitrack.com/test/onlineapp/")
        assert len(listings) == 1


class TestDefaultAspxFallback:
    """Test _try_default_aspx_fallback."""

    def test_default_aspx_with_markers(self):
        from scrapers.applitrack import AppliTrackScraper
        scraper = AppliTrackScraper(
            _make_config("Test SD", "https://www.applitrack.com/test/onlineapp/"), SCRAPING_SETTINGS
        )
        html = '<html>VacanciesAreOnThisPage<a href="default.aspx?AppliTrackJobId=1&AppliTrackLayoutMode=detail&AppliTrackViewPosting=1">Math Teacher</a></html>'
        resp = _mock_resp(text=html)

        with patch.object(scraper, "_get", return_value=resp), \
             patch.object(scraper, "_parse_output_page", return_value=[
                 JobListing(district="Test", title="Math Teacher", url="http://x", location="Denver")
             ]) as mock_parse:
            listings = scraper._try_default_aspx_fallback("https://www.applitrack.com/test/onlineapp/")
        assert len(listings) == 1

    def test_default_aspx_no_markers_no_iframe(self):
        from scrapers.applitrack import AppliTrackScraper
        scraper = AppliTrackScraper(
            _make_config("Test SD", "https://www.applitrack.com/test/onlineapp/"), SCRAPING_SETTINGS
        )
        resp = _mock_resp(text="<html>Nothing here</html>")
        with patch.object(scraper, "_get", return_value=resp):
            listings = scraper._try_default_aspx_fallback("https://www.applitrack.com/test/onlineapp/")
        assert listings == []

    def test_default_aspx_exception(self):
        from scrapers.applitrack import AppliTrackScraper
        scraper = AppliTrackScraper(
            _make_config("Test SD", "https://www.applitrack.com/test/onlineapp/"), SCRAPING_SETTINGS
        )
        with patch.object(scraper, "_get", side_effect=Exception("timeout")):
            listings = scraper._try_default_aspx_fallback("https://www.applitrack.com/test/onlineapp/")
        assert listings == []

    def test_default_aspx_iframe_fallback(self):
        from scrapers.applitrack import AppliTrackScraper
        scraper = AppliTrackScraper(
            _make_config("Test SD", "https://www.applitrack.com/test/onlineapp/"), SCRAPING_SETTINGS
        )
        # First response has an iframe pointing to Output.asp
        iframe_html = '<html><iframe src="jobpostings/Output.asp?all=1"></iframe></html>'
        output_html = '<html>VacanciesAreOnThisPage</html>'
        resp1 = _mock_resp(text=iframe_html)
        resp2 = _mock_resp(text=output_html)

        with patch.object(scraper, "_get", side_effect=[resp1, resp2]), \
             patch.object(scraper, "_parse_output_page", return_value=[
                 JobListing(district="Test", title="Teacher", url="http://x", location="A")
             ]):
            listings = scraper._try_default_aspx_fallback("https://www.applitrack.com/test/onlineapp/")
        assert len(listings) == 1


class TestFetchOutputPage:
    """Test _fetch_output_page redirect handling."""

    def test_redirect_to_output_asp(self):
        from scrapers.applitrack import AppliTrackScraper
        scraper = AppliTrackScraper(
            _make_config("Test SD", "https://www.applitrack.com/test/onlineapp/"), SCRAPING_SETTINGS
        )
        redirect_resp = _mock_resp(text="", status=302, headers={
            "Location": "https://www.applitrack.com/test/onlineapp/jobpostings/Output.asp?all=1"
        })
        final_resp = _mock_resp(text="VacanciesAreOnThisPage")

        with patch.object(scraper, "_get", side_effect=[redirect_resp, final_resp]):
            result = scraper._fetch_output_page("https://www.applitrack.com/test/onlineapp/jobpostings/Output.asp?all=1")
        assert result.text == "VacanciesAreOnThisPage"

    def test_redirect_to_non_output_falls_back(self):
        from scrapers.applitrack import AppliTrackScraper
        scraper = AppliTrackScraper(
            _make_config("Test SD", "https://www.applitrack.com/test/onlineapp/"), SCRAPING_SETTINGS
        )
        redirect_resp = _mock_resp(text="", status=301, headers={
            "Location": "https://www.applitrack.com/test/default.aspx"
        })
        fallback_resp = _mock_resp(text="VacanciesAreOnThisPage")

        with patch.object(scraper, "_get", side_effect=[redirect_resp, fallback_resp]):
            result = scraper._fetch_output_page("https://www.applitrack.com/test/onlineapp/jobpostings/Output.asp?all=1")
        assert result.text == "VacanciesAreOnThisPage"

    def test_redirect_to_foreign_host_ignored(self):
        from scrapers.applitrack import AppliTrackScraper
        scraper = AppliTrackScraper(
            _make_config("Test SD", "https://www.applitrack.com/test/onlineapp/"), SCRAPING_SETTINGS
        )
        redirect_resp = _mock_resp(text="", status=302, headers={
            "Location": "https://evil.com/phish"
        })
        fallback_resp = _mock_resp(text="OK")

        with patch.object(scraper, "_get", side_effect=[redirect_resp, fallback_resp]):
            result = scraper._fetch_output_page("https://www.applitrack.com/test/onlineapp/jobpostings/Output.asp?all=1")
        assert result.text == "OK"

    def test_first_fetch_timeout_retries(self):
        from scrapers.applitrack import AppliTrackScraper
        scraper = AppliTrackScraper(
            _make_config("Test SD", "https://www.applitrack.com/test/onlineapp/"), SCRAPING_SETTINGS
        )
        final_resp = _mock_resp(text="VacanciesAreOnThisPage")

        with patch.object(scraper, "_get", side_effect=[Exception("timeout"), final_resp]):
            result = scraper._fetch_output_page("https://www.applitrack.com/test/onlineapp/jobpostings/Output.asp")
        assert result.text == "VacanciesAreOnThisPage"

    def test_both_fetches_fail_raises(self):
        from scrapers.applitrack import AppliTrackScraper
        scraper = AppliTrackScraper(
            _make_config("Test SD", "https://www.applitrack.com/test/onlineapp/"), SCRAPING_SETTINGS
        )
        with patch.object(scraper, "_get", side_effect=Exception("timeout")):
            with pytest.raises(Exception, match="timeout"):
                scraper._fetch_output_page("https://www.applitrack.com/test/onlineapp/jobpostings/Output.asp")


class TestFetchListingsIntegration:
    """Test the full fetch_listings flow with SPA API taking priority."""

    def test_spa_api_used_first(self):
        from scrapers.applitrack import AppliTrackScraper
        scraper = AppliTrackScraper(
            _make_config("Test SD", "https://www.applitrack.com/test/onlineapp/"), SCRAPING_SETTINGS
        )
        api_data = [{"jobId": "1", "title": "Teacher", "location": "Denver"}]

        with patch.object(scraper, "_try_spa_api_fallback", return_value=[
            JobListing(district="Test", title="Teacher", url="http://x", location="Denver")
        ]) as mock_spa:
            listings = scraper.fetch_listings()

        assert len(listings) == 1
        mock_spa.assert_called_once()

    def test_falls_through_to_output_asp(self):
        from scrapers.applitrack import AppliTrackScraper
        scraper = AppliTrackScraper(
            _make_config("Test SD", "https://www.applitrack.com/test/onlineapp/"), SCRAPING_SETTINGS
        )
        output_resp = _mock_resp(text='<html>VacanciesAreOnThisPage<a href="default.aspx?AppliTrackJobId=1">Teacher</a></html>')

        with patch.object(scraper, "_try_spa_api_fallback", return_value=[]), \
             patch.object(scraper, "_fetch_output_page", return_value=output_resp), \
             patch.object(scraper, "_parse_output_page", return_value=[
                 JobListing(district="Test", title="Teacher", url="http://x", location="Denver")
             ]):
            listings = scraper.fetch_listings()
        assert len(listings) == 1

    def test_no_markers_tries_default_aspx(self):
        from scrapers.applitrack import AppliTrackScraper
        scraper = AppliTrackScraper(
            _make_config("Test SD", "https://www.applitrack.com/test/onlineapp/"), SCRAPING_SETTINGS
        )
        empty_resp = _mock_resp(text="<html>Nothing</html>")

        with patch.object(scraper, "_try_spa_api_fallback", return_value=[]), \
             patch.object(scraper, "_fetch_output_page", return_value=empty_resp), \
             patch.object(scraper, "_try_default_aspx_fallback", return_value=[
                 JobListing(district="Test", title="Teacher", url="http://x", location="Denver")
             ]):
            listings = scraper.fetch_listings()
        assert len(listings) == 1

    def test_all_fallbacks_fail_returns_empty(self):
        from scrapers.applitrack import AppliTrackScraper
        scraper = AppliTrackScraper(
            _make_config("Test SD", "https://www.applitrack.com/test/onlineapp/"), SCRAPING_SETTINGS
        )
        empty_resp = _mock_resp(text="<html>Nothing</html>")

        with patch.object(scraper, "_try_spa_api_fallback", return_value=[]), \
             patch.object(scraper, "_fetch_output_page", return_value=empty_resp), \
             patch.object(scraper, "_try_default_aspx_fallback", return_value=[]):
            listings = scraper.fetch_listings()
        assert listings == []
