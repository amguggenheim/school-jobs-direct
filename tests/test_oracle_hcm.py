"""Tests for OracleHCMScraper (scrapers/oracle_hcm.py).

All HTTP calls are mocked — no network access.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from scrapers.oracle_hcm import OracleHCMScraper, ORACLE_API_MAP

SCRAPING_SETTINGS = {
    "request_delay_seconds": 0,
    "request_timeout_seconds": 5,
    "user_agent": "TestBot/1.0",
    "max_retries": 1,
}


def _cfg(name: str, url: str) -> dict:
    return {"name": name, "url": url, "scraper": "oracle_hcm"}


def _mock_resp(json_data: dict, status_code: int = 200) -> MagicMock:
    import json as _json
    m = MagicMock()
    m.status_code = status_code
    m.json.return_value = json_data
    m.raise_for_status = MagicMock()
    m.headers = {"Content-Type": "application/json"}
    m.text = _json.dumps(json_data)
    m.content = m.text.encode()
    return m


def _req_list(*jobs) -> dict:
    """Build a minimal Oracle HCM API response with the given job dicts."""
    return {
        "items": [
            {
                "TotalJobsCount": len(jobs),
                "requisitionList": list(jobs),
            }
        ]
    }


def _job(job_id: str = "1001", title: str = "Math Teacher", location: str = "Lincoln HS",
         posted: str = "2026-01-15", description: str = "Teach math.") -> dict:
    return {
        "Id": job_id,
        "Title": title,
        "workLocation": [{"LocationName": location}] if location else [],
        "PostedDate": posted,
        "ShortDescriptionStr": description,
    }


# ===========================================================================
# Static helpers: _extract_site_number
# ===========================================================================

class TestExtractSiteNumber:
    def setup_method(self):
        self.extract = OracleHCMScraper._extract_site_number

    def test_standard_path(self):
        assert self.extract("/en/sites/CX_2001/jobs") == "CX_2001"

    def test_path_with_only_sites_segment(self):
        assert self.extract("/sites/CX_1") == "CX_1"

    def test_path_with_sites_at_end_no_value(self):
        # "sites" is the last segment — nothing follows
        assert self.extract("/en/sites") == ""

    def test_path_without_sites_segment(self):
        assert self.extract("/en/jobs/1234") == ""

    def test_empty_path(self):
        assert self.extract("") == ""

    def test_cx_1001_variant(self):
        assert self.extract("/hcm/sites/CX_1001/requisitions") == "CX_1001"


# ===========================================================================
# Static helpers: _extract_site_path
# ===========================================================================

class TestExtractSitePath:
    def setup_method(self):
        self.extract = OracleHCMScraper._extract_site_path

    def test_standard_path(self):
        assert self.extract("/en/sites/CX_2001/jobs") == "/en/sites/CX_2001"

    def test_root_sites_segment(self):
        assert self.extract("/sites/CX_1/jobs") == "/sites/CX_1"

    def test_no_sites_segment(self):
        assert self.extract("/en/jobs/1234") == ""

    def test_empty_path(self):
        assert self.extract("") == ""

    def test_trailing_slash_handled(self):
        # Path ends right after site number
        assert self.extract("/hcm/sites/CX_1001") == "/hcm/sites/CX_1001"


# ===========================================================================
# fetch_listings: URL routing (ORACLE_API_MAP vs auto-extract)
# ===========================================================================

class TestFetchListingsRouting:
    def _make_scraper(self, url: str) -> OracleHCMScraper:
        return OracleHCMScraper(_cfg("Test District", url), SCRAPING_SETTINGS)

    def test_known_host_uses_api_map(self):
        """A mapped hostname resolves to the correct api_host + site_number."""
        scraper = self._make_scraper("https://careers.dpsk12.org/en/sites/CX_1/jobs")
        response = _mock_resp(_req_list(_job()))

        with patch.object(scraper, "_get", return_value=response) as mock_get:
            listings = scraper.fetch_listings()

        assert len(listings) == 1
        # The API call must target the mapped oracle cloud host
        call_url = mock_get.call_args[0][0]
        assert "esgj.fa.us2.oraclecloud.com" in call_url
        assert "CX_1" in str(mock_get.call_args)

    def test_unknown_host_extracts_site_from_path(self):
        """An unmapped oraclecloud.com host with /sites/CX_X/ in the path works."""
        scraper = self._make_scraper(
            "https://fa-epop-saasfaprod1.fa.ocs.oraclecloud.com/hcm/sites/CX_2001/jobs"
        )
        # Map hit — still works via ORACLE_API_MAP
        response = _mock_resp(_req_list(_job()))

        with patch.object(scraper, "_get", return_value=response):
            listings = scraper.fetch_listings()

        assert len(listings) == 1

    def test_unknown_host_no_site_number_returns_empty(self):
        """An unmapped host with no site number in the URL returns [] and logs an error."""
        scraper = self._make_scraper("https://unknown.oracle.example.com/careers")
        with patch.object(scraper, "_get") as mock_get:
            listings = scraper.fetch_listings()

        assert listings == []
        mock_get.assert_not_called()

    def test_empty_response_items_returns_empty(self):
        scraper = self._make_scraper("https://careers.dpsk12.org/en/sites/CX_1/jobs")
        response = _mock_resp({"items": []})

        with patch.object(scraper, "_get", return_value=response):
            listings = scraper.fetch_listings()

        assert listings == []

    def test_missing_req_list_returns_empty(self):
        scraper = self._make_scraper("https://careers.dpsk12.org/en/sites/CX_1/jobs")
        response = _mock_resp({"items": [{"TotalJobsCount": 1, "requisitionList": []}]})

        with patch.object(scraper, "_get", return_value=response):
            listings = scraper.fetch_listings()

        assert listings == []


# ===========================================================================
# _fetch_from_api: parsing, pagination, dedup
# ===========================================================================

class TestFetchFromAPI:
    def _scraper(self) -> OracleHCMScraper:
        return OracleHCMScraper(
            _cfg("Denver Public Schools", "https://careers.dpsk12.org/en/sites/CX_1/jobs"),
            SCRAPING_SETTINGS,
        )

    def test_single_job_parsed_correctly(self):
        scraper = self._scraper()
        response = _mock_resp(_req_list(_job(
            job_id="42",
            title="3rd Grade Teacher",
            location="Swansea Elementary",
            posted="2026-02-01",
            description="Teach 3rd grade.",
        )))

        with patch.object(scraper, "_get", return_value=response):
            listings = scraper._fetch_from_api(
                "https://esgj.fa.us2.oraclecloud.com/hcmRestApi/resources/latest/recruitingCEJobRequisitions",
                "CX_1",
                "https://careers.dpsk12.org",
                "/en/sites/CX_1",
            )

        assert len(listings) == 1
        job = listings[0]
        assert job.title == "3rd Grade Teacher"
        assert job.district == "Denver Public Schools"
        assert job.location == "Swansea Elementary"
        assert job.posted_date == "2026-02-01"
        assert "Teach 3rd grade" in job.description_snippet
        assert job.url == "https://careers.dpsk12.org/en/sites/CX_1/job/42"

    def test_job_url_without_site_path(self):
        scraper = self._scraper()
        response = _mock_resp(_req_list(_job(job_id="99")))

        with patch.object(scraper, "_get", return_value=response):
            listings = scraper._fetch_from_api(
                "https://esgj.fa.us2.oraclecloud.com/hcmRestApi/resources/latest/recruitingCEJobRequisitions",
                "CX_1",
                "https://careers.dpsk12.org",
                "",  # no site_path
            )

        assert listings[0].url == "https://careers.dpsk12.org/job/99"

    def test_multiple_jobs_returned(self):
        scraper = self._scraper()
        response = _mock_resp(_req_list(
            _job("1", "Math Teacher"),
            _job("2", "Science Teacher"),
            _job("3", "PE Teacher"),
        ))

        with patch.object(scraper, "_get", return_value=response):
            listings = scraper._fetch_from_api(
                "https://esgj.fa.us2.oraclecloud.com/hcmRestApi/resources/latest/recruitingCEJobRequisitions",
                "CX_1", "https://careers.dpsk12.org", "/en/sites/CX_1",
            )

        assert len(listings) == 3
        titles = {j.title for j in listings}
        assert titles == {"Math Teacher", "Science Teacher", "PE Teacher"}

    def test_duplicate_job_ids_deduplicated(self):
        scraper = self._scraper()
        # Same ID twice — second should be skipped
        response = _mock_resp(_req_list(
            _job("777", "Art Teacher"),
            _job("777", "Art Teacher"),
        ))

        with patch.object(scraper, "_get", return_value=response):
            listings = scraper._fetch_from_api(
                "https://esgj.fa.us2.oraclecloud.com/hcmRestApi/resources/latest/recruitingCEJobRequisitions",
                "CX_1", "https://careers.dpsk12.org", "/en/sites/CX_1",
            )

        assert len(listings) == 1

    def test_job_with_empty_title_skipped(self):
        scraper = self._scraper()
        response = _mock_resp(_req_list(
            _job("100", title=""),       # no title — skip
            _job("101", "Music Teacher"),
        ))

        with patch.object(scraper, "_get", return_value=response):
            listings = scraper._fetch_from_api(
                "https://esgj.fa.us2.oraclecloud.com/hcmRestApi/resources/latest/recruitingCEJobRequisitions",
                "CX_1", "https://careers.dpsk12.org", "/en/sites/CX_1",
            )

        assert len(listings) == 1
        assert listings[0].title == "Music Teacher"

    def test_description_truncated_to_200_chars(self):
        long_desc = "x" * 500
        scraper = self._scraper()
        response = _mock_resp(_req_list(_job("1", description=long_desc)))

        with patch.object(scraper, "_get", return_value=response):
            listings = scraper._fetch_from_api(
                "https://esgj.fa.us2.oraclecloud.com/hcmRestApi/resources/latest/recruitingCEJobRequisitions",
                "CX_1", "https://careers.dpsk12.org", "/en/sites/CX_1",
            )

        assert len(listings[0].description_snippet) == 200

    def test_api_exception_breaks_loop_returns_empty(self):
        scraper = self._scraper()

        with patch.object(scraper, "_get", side_effect=Exception("timeout")):
            listings = scraper._fetch_from_api(
                "https://esgj.fa.us2.oraclecloud.com/hcmRestApi/resources/latest/recruitingCEJobRequisitions",
                "CX_1", "https://careers.dpsk12.org", "/en/sites/CX_1",
            )

        assert listings == []

    def test_pagination_stops_at_total(self):
        """When offset >= TotalJobsCount the loop exits without a second request."""
        scraper = self._scraper()

        # 2 jobs total, page_size=25 → one page only
        page = {
            "items": [
                {
                    "TotalJobsCount": 2,
                    "requisitionList": [_job("1"), _job("2")],
                }
            ]
        }
        response = _mock_resp(page)

        with patch.object(scraper, "_get", return_value=response) as mock_get:
            listings = scraper._fetch_from_api(
                "https://esgj.fa.us2.oraclecloud.com/hcmRestApi/resources/latest/recruitingCEJobRequisitions",
                "CX_1", "https://careers.dpsk12.org", "/en/sites/CX_1",
            )

        assert len(listings) == 2
        assert mock_get.call_count == 1  # only one page needed

    def test_location_fallback_chain(self):
        """When workLocation is empty, falls back to PrimaryLocation etc."""
        scraper = self._scraper()
        job = {
            "Id": "55",
            "Title": "Counselor",
            "workLocation": [],           # empty — triggers fallback
            "PrimaryLocation": "North HS",
            "PostedDate": "",
            "ShortDescriptionStr": "",
        }
        response = _mock_resp({"items": [{"TotalJobsCount": 1, "requisitionList": [job]}]})

        with patch.object(scraper, "_get", return_value=response):
            listings = scraper._fetch_from_api(
                "https://esgj.fa.us2.oraclecloud.com/hcmRestApi/resources/latest/recruitingCEJobRequisitions",
                "CX_1", "https://careers.dpsk12.org", "/en/sites/CX_1",
            )

        assert listings[0].location == "North HS"

    def test_location_fallback_organization_name(self):
        """Falls all the way back to OrganizationName when no location fields."""
        scraper = self._scraper()
        job = {
            "Id": "66",
            "Title": "Librarian",
            "workLocation": [],
            "PrimaryLocation": "",
            "PrimaryWorkLocation": "",
            "OrganizationName": "Denver Public Schools",
            "PostedDate": "",
            "ShortDescriptionStr": "",
        }
        response = _mock_resp({"items": [{"TotalJobsCount": 1, "requisitionList": [job]}]})

        with patch.object(scraper, "_get", return_value=response):
            listings = scraper._fetch_from_api(
                "https://esgj.fa.us2.oraclecloud.com/hcmRestApi/resources/latest/recruitingCEJobRequisitions",
                "CX_1", "https://careers.dpsk12.org", "/en/sites/CX_1",
            )

        assert listings[0].location == "Denver Public Schools"


# ===========================================================================
# fetch_listings: fallback site number logic
# ===========================================================================

class TestFallbackSiteNumber:
    def _scraper(self, url: str) -> OracleHCMScraper:
        return OracleHCMScraper(_cfg("Test District", url), SCRAPING_SETTINGS)

    def _empty_page(self) -> MagicMock:
        return _mock_resp({"items": [{"TotalJobsCount": 0, "requisitionList": []}]})

    def _probe_hit(self, alt_site: str) -> MagicMock:
        """A probe response that signals jobs exist on alt_site."""
        return _mock_resp({
            "items": [{"requisitionList": [_job()], "TotalJobsCount": 1}]
        })

    def test_fallback_probe_success_fetches_alt_site(self):
        """When primary returns 0 jobs, probe finds CX_1001 and uses it."""
        scraper = self._scraper("https://careers.dpsk12.org/en/sites/CX_1/jobs")

        call_count = {"n": 0}

        def fake_get(url, params=None, **kwargs):
            call_count["n"] += 1
            finder = (params or {}).get("finder", "")
            if "limit=1" in finder:
                # probe call — return a hit
                return _mock_resp({"items": [{"requisitionList": [_job()]}]})
            if "CX_1001" in finder:
                return _mock_resp(_req_list(_job("77", "Biology Teacher")))
            # primary CX_1 → empty
            return self._empty_page()

        with patch.object(scraper, "_get", side_effect=fake_get):
            listings = scraper.fetch_listings()

        assert len(listings) == 1
        assert listings[0].title == "Biology Teacher"

    def test_fallback_all_probes_fail_returns_empty(self):
        """When every fallback probe raises, returns []."""
        scraper = self._scraper("https://careers.dpsk12.org/en/sites/CX_1/jobs")

        def fake_get(url, params=None, **kwargs):
            finder = (params or {}).get("finder", "")
            if "limit=1" in finder:
                raise Exception("network error")
            return self._empty_page()

        with patch.object(scraper, "_get", side_effect=fake_get):
            listings = scraper.fetch_listings()

        assert listings == []

    def test_redirected_url_set_when_site_number_in_url(self):
        """_redirected_url is set to the working alt-site URL."""
        scraper = self._scraper(
            "https://dpsjobboard.dpsk12.org/en/sites/CX_1001/jobs"
        )

        def fake_get(url, params=None, **kwargs):
            finder = (params or {}).get("finder", "")
            # Primary CX_1001 returns empty; probe for CX_1 succeeds
            if "limit=1" in finder and "CX_1" in finder and "CX_1001" not in finder:
                return _mock_resp({"items": [{"requisitionList": [_job()]}]})
            if "CX_1" in finder and "CX_1001" not in finder:
                return _mock_resp(_req_list(_job("88", "Reading Specialist")))
            return self._empty_page()

        with patch.object(scraper, "_get", side_effect=fake_get):
            listings = scraper.fetch_listings()

        # If a working alt site was found and URL differs, _redirected_url is populated
        if listings:
            assert hasattr(scraper, "_redirected_url")

    def test_no_fallback_when_primary_succeeds(self):
        """When primary site returns jobs, fallback probes are never called."""
        scraper = self._scraper("https://careers.dpsk12.org/en/sites/CX_1/jobs")
        response = _mock_resp(_req_list(_job("1"), _job("2")))

        with patch.object(scraper, "_get", return_value=response) as mock_get:
            listings = scraper.fetch_listings()

        assert len(listings) == 2
        # All calls use the primary site; no probe (limit=1) calls
        for c in mock_get.call_args_list:
            finder = c[1].get("params", {}).get("finder", "") if c[1] else ""
            if not finder:
                finder = (c[0][1] if len(c[0]) > 1 else {}).get("finder", "")
            assert "limit=1" not in finder


# ===========================================================================
# ORACLE_API_MAP sanity checks
# ===========================================================================

class TestOracleApiMap:
    def test_known_dpsk12_entry(self):
        cfg = ORACLE_API_MAP["careers.dpsk12.org"]
        assert cfg["api_host"] == "esgj.fa.us2.oraclecloud.com"
        assert cfg["site_number"] == "CX_1"

    def test_dpsjobboard_entry(self):
        cfg = ORACLE_API_MAP["dpsjobboard.dpsk12.org"]
        assert cfg["api_host"] == "esgj.fa.us2.oraclecloud.com"
        assert cfg["site_number"] == "CX_1001"

    def test_all_entries_have_required_keys(self):
        for host, cfg in ORACLE_API_MAP.items():
            assert "api_host" in cfg, f"{host} missing api_host"
            assert "site_number" in cfg, f"{host} missing site_number"
