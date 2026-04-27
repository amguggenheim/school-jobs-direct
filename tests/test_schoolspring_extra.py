"""Additional SchoolSpring scraper coverage — error paths, pagination, domain parsing."""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch, call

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
    return {"name": name, "url": url, "scraper": "schoolspring"}


def _mock_resp(json_data, status=200):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = json_data
    r.text = ""
    r.encoding = "utf-8"
    return r


class TestSchoolSpringErrors:
    def test_api_request_exception(self):
        from scrapers.schoolspring import SchoolSpringScraper
        scraper = SchoolSpringScraper(_make_config("Test", "https://test.schoolspring.com/"), SCRAPING_SETTINGS)
        with patch.object(scraper, "_get", side_effect=Exception("timeout")), \
             patch.object(scraper, "_fetch_via_playwright", return_value=[]):
            listings = scraper.fetch_listings()
        assert listings == []

    def test_api_success_false(self):
        from scrapers.schoolspring import SchoolSpringScraper
        scraper = SchoolSpringScraper(_make_config("Test", "https://test.schoolspring.com/"), SCRAPING_SETTINGS)
        resp = _mock_resp({"success": False, "message": "rate limited"})
        with patch.object(scraper, "_get", return_value=resp), \
             patch.object(scraper, "_fetch_via_playwright", return_value=[]):
            listings = scraper.fetch_listings()
        assert listings == []

    def test_unexpected_response_type(self):
        from scrapers.schoolspring import SchoolSpringScraper
        scraper = SchoolSpringScraper(_make_config("Test", "https://test.schoolspring.com/"), SCRAPING_SETTINGS)
        resp = _mock_resp("not a dict")
        # _safe_json returns a string, not dict
        with patch.object(scraper, "_get", return_value=resp), \
             patch.object(scraper, "_safe_json", return_value="unexpected"), \
             patch.object(scraper, "_fetch_via_playwright", return_value=[]):
            listings = scraper.fetch_listings()
        assert listings == []

    def test_value_not_dict(self):
        from scrapers.schoolspring import SchoolSpringScraper
        scraper = SchoolSpringScraper(_make_config("Test", "https://test.schoolspring.com/"), SCRAPING_SETTINGS)
        resp = _mock_resp({"success": True, "value": "not a dict"})
        with patch.object(scraper, "_get", return_value=resp), \
             patch.object(scraper, "_fetch_via_playwright", return_value=[]):
            listings = scraper.fetch_listings()
        assert listings == []

    def test_skips_jobs_without_title(self):
        from scrapers.schoolspring import SchoolSpringScraper
        scraper = SchoolSpringScraper(_make_config("Test", "https://test.schoolspring.com/"), SCRAPING_SETTINGS)
        resp = _mock_resp({"success": True, "value": {"jobsList": [
            {"jobId": "1", "title": "", "location": "Denver"},
            {"jobId": "2", "title": "   ", "location": "Denver"},
        ]}})
        with patch.object(scraper, "_get", return_value=resp), \
             patch.object(scraper, "_fetch_via_playwright", return_value=[]):
            listings = scraper.fetch_listings()
        assert listings == []

    def test_skips_duplicate_job_ids(self):
        from scrapers.schoolspring import SchoolSpringScraper
        scraper = SchoolSpringScraper(_make_config("Test", "https://test.schoolspring.com/"), SCRAPING_SETTINGS)
        resp = _mock_resp({"success": True, "value": {"jobsList": [
            {"jobId": "1", "title": "Math Teacher", "location": "Denver"},
            {"jobId": "1", "title": "Math Teacher Copy", "location": "Denver"},
        ]}})
        with patch.object(scraper, "_get", return_value=resp):
            listings = scraper.fetch_listings()
        assert len(listings) == 1


class TestSchoolSpringPagination:
    def test_pagination_by_total_records(self):
        from scrapers.schoolspring import SchoolSpringScraper
        scraper = SchoolSpringScraper(_make_config("Test", "https://test.schoolspring.com/"), SCRAPING_SETTINGS)

        # Page 1: 100 unique jobs, totalRecords says 101 so we paginate
        jobs_page1 = [{"jobId": str(i), "title": f"Job {i}", "location": "A"} for i in range(100)]
        page1 = _mock_resp({"success": True, "value": {
            "totalRecords": 101,
            "jobsList": jobs_page1,
        }})
        page2 = _mock_resp({"success": True, "value": {
            "totalRecords": 101,
            "jobsList": [{"jobId": "200", "title": "Job 200", "location": "B"}],
        }})

        with patch.object(scraper, "_get", side_effect=[page1, page2]):
            listings = scraper.fetch_listings()
        assert len(listings) == 101

    def test_incomplete_pagination_raises_scraper_blocked(self):
        """Reaching the end of pagination with <80% of reported total now
        raises ScraperBlocked so anomaly detection picks it up — silent
        partial returns let the orchestrator quietly deactivate good rows."""
        import pytest
        from scrapers.base import ScraperBlocked
        from scrapers.schoolspring import SchoolSpringScraper
        scraper = SchoolSpringScraper(_make_config("Test", "https://test.schoolspring.com/"), SCRAPING_SETTINGS)

        # 100 reported, 1 returned → clean exit (1 < page_size of 100), 99%
        # gap, total >= 10 → trip the silent-truncation guard.
        resp = _mock_resp({"success": True, "value": {
            "totalRecords": 100,
            "jobsList": [{"jobId": "1", "title": "Job 1", "location": "A"}],
        }})
        with patch.object(scraper, "_get", return_value=resp):
            with pytest.raises(ScraperBlocked, match="incomplete"):
                scraper.fetch_listings()

    def test_small_total_does_not_raise(self):
        """Tiny totals are below the floor — a 1-of-2 dedup drop must NOT
        false-positive when total < 10."""
        from scrapers.schoolspring import SchoolSpringScraper
        scraper = SchoolSpringScraper(_make_config("Test", "https://test.schoolspring.com/"), SCRAPING_SETTINGS)
        resp = _mock_resp({"success": True, "value": {
            "totalRecords": 2,
            "jobsList": [{"jobId": "1", "title": "Job 1", "location": "A"}],
        }})
        with patch.object(scraper, "_get", return_value=resp):
            listings = scraper.fetch_listings()
        assert len(listings) == 1


class TestSchoolSpringDomainName:
    def test_extract_subdomain(self):
        from scrapers.schoolspring import SchoolSpringScraper
        scraper = SchoolSpringScraper(
            _make_config("Test", "https://d128.schoolspring.com/"), SCRAPING_SETTINGS
        )
        assert scraper._get_domain_name() == "d128"

    def test_no_subdomain(self):
        from scrapers.schoolspring import SchoolSpringScraper
        scraper = SchoolSpringScraper(
            _make_config("Test", "https://schoolspring.com/"), SCRAPING_SETTINGS
        )
        assert scraper._get_domain_name() == ""

    def test_employer_location_combined(self):
        from scrapers.schoolspring import SchoolSpringScraper
        scraper = SchoolSpringScraper(_make_config("Test", "https://d128.schoolspring.com/"), SCRAPING_SETTINGS)
        resp = _mock_resp({"success": True, "value": {"jobsList": [
            {"jobId": "1", "title": "Teacher", "employer": "Lincoln HS", "location": "Denver, CO",
             "description": "Full time position", "jobType": "Teaching"},
        ]}})
        with patch.object(scraper, "_get", return_value=resp):
            listings = scraper.fetch_listings()
        assert "Lincoln HS" in listings[0].location
        assert "Denver" in listings[0].location
        assert "Teaching" in listings[0].description_snippet
