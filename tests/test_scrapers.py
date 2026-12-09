"""Smoke tests for scraper parsing logic and text_match categorization.

All tests use mocked HTTP responses — no network calls.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# Ensure project root is on path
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


def _make_config(name: str, url: str, scraper: str) -> dict:
    return {"name": name, "url": url, "scraper": scraper}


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


# ---------------------------------------------------------------------------
# AppliTrack tests
# ---------------------------------------------------------------------------

APPLITRACK_HTML = """
<html><body>
<table class='title'><tr>
  <td id='wrapword'>Math Teacher - High School</td>
  <td>JobID: 12345 <input onclick="applyFor('12345','Teaching','Math Teacher')"/></td>
</tr></table>
<p id='p12345_h' class='noprint'>Openings as of 2/12/2026</p>
<ul id='p12345_' class='postingsList'>
  <li><span class='label'>Location:</span><br/>&nbsp;&nbsp;
  <span class='normal'>Lincoln High School</span></li>
</ul>

<table class='title'><tr>
  <td id='wrapword'>Principal</td>
  <td>JobID: 67890 <input onclick="applyFor('67890','Admin','Principal')"/></td>
</tr></table>
<p id='p67890_h' class='noprint'>Openings as of 2/12/2026</p>
<ul id='p67890_' class='postingsList'>
  <li><b>Location:</b> Oak Elementary School</li>
</ul>
</body></html>
"""


class TestAppliTrack:
    def test_parse_titles_and_locations(self):
        from scrapers.applitrack import AppliTrackScraper

        config = _make_config("Test District", "https://www.applitrack.com/test/onlineapp/", "applitrack")
        scraper = AppliTrackScraper(config, SCRAPING_SETTINGS)

        with patch.object(scraper, "_get", return_value=_mock_response(text=APPLITRACK_HTML)):
            listings = scraper.fetch_listings()

        assert len(listings) == 2
        titles = {l.title for l in listings}
        assert "Math Teacher - High School" in titles
        assert "Principal" in titles

        # Check that locations were extracted
        by_title = {l.title: l for l in listings}
        assert by_title["Math Teacher - High School"].location == "Lincoln High School"
        assert "Oak Elementary" in by_title["Principal"].location

    def test_fallback_to_apply_pattern(self):
        """When no wrapword td exists, fall back to applyFor pattern."""
        from scrapers.applitrack import AppliTrackScraper

        html = """<html><body>
        <input onclick="applyFor('111','Cat','Science Teacher')"/>
        </body></html>"""

        config = _make_config("Test", "https://www.applitrack.com/test/onlineapp/", "applitrack")
        scraper = AppliTrackScraper(config, SCRAPING_SETTINGS)

        with patch.object(scraper, "_get", return_value=_mock_response(text=html)):
            listings = scraper.fetch_listings()

        assert len(listings) == 1
        assert listings[0].title == "Science Teacher"

    def test_clean_location(self):
        from scrapers.applitrack import AppliTrackScraper

        assert AppliTrackScraper._clean_location("  Lincoln HS &amp; More  ") == "Lincoln HS & More"


# ---------------------------------------------------------------------------
# Oracle HCM tests
# ---------------------------------------------------------------------------

ORACLE_API_RESPONSE = {
    "items": [
        {
            "TotalJobsCount": 2,
            "requisitionList": [
                {
                    "Id": "1001",
                    "Title": "Assistant Principal",
                    "PostedDate": "2026-01-15",
                    "workLocation": [{"LocationName": "Meadow Elementary"}],
                    "PrimaryLocation": "",
                    "ShortDescriptionStr": "Lead the school...",
                },
                {
                    "Id": "1002",
                    "Title": "School Counselor",
                    "PostedDate": "2026-01-20",
                    "workLocation": [],
                    "PrimaryLocation": "District Office",
                    "ShortDescriptionStr": "",
                },
            ],
        }
    ]
}


class TestOracleHCM:
    def test_parse_api_response(self):
        from scrapers.oracle_hcm import OracleHCMScraper

        config = _make_config(
            "Test DPS",
            "https://esgj.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1",
            "oracle_hcm",
        )
        scraper = OracleHCMScraper(config, SCRAPING_SETTINGS)

        with patch.object(scraper, "_get", return_value=_mock_response(json_data=ORACLE_API_RESPONSE)):
            listings = scraper.fetch_listings()

        assert len(listings) == 2
        by_title = {l.title: l for l in listings}
        assert by_title["Assistant Principal"].location == "Meadow Elementary"
        # Falls back to PrimaryLocation when workLocation is empty
        assert by_title["School Counselor"].location == "District Office"

    def test_empty_response(self):
        from scrapers.oracle_hcm import OracleHCMScraper

        config = _make_config(
            "Empty",
            "https://esgj.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1",
            "oracle_hcm",
        )
        scraper = OracleHCMScraper(config, SCRAPING_SETTINGS)

        with patch.object(scraper, "_get", return_value=_mock_response(json_data={"items": []})):
            listings = scraper.fetch_listings()

        assert len(listings) == 0


# ---------------------------------------------------------------------------
# Workday tests
# ---------------------------------------------------------------------------

WORKDAY_API_RESPONSE = {
    "total": 2,
    "jobPostings": [
        {
            "title": "Elementary Teacher",
            "externalPath": "/job/Elementary-Teacher_R-12345",
            "postedOn": "Posted 3 Days Ago",
            "locationsText": "Thunder Ridge Elementary",
        },
        {
            "title": "Bus Driver",
            "externalPath": "/job/Bus-Driver_R-99999",
            "postedOn": "Posted Today",
            "locationsText": "Transportation Center",
        },
    ],
}


class TestWorkday:
    def test_parse_jobs_api(self):
        from scrapers.workday import WorkdayScraper

        config = _make_config("DCSD", "https://dcsd.wd5.myworkdayjobs.com/DCSD", "workday")
        scraper = WorkdayScraper(config, SCRAPING_SETTINGS)

        with patch.object(scraper, "_post", return_value=_mock_response(json_data=WORKDAY_API_RESPONSE)):
            listings = scraper.fetch_listings()

        assert len(listings) == 2
        assert listings[0].title == "Elementary Teacher"
        assert listings[0].location == "Thunder Ridge Elementary"
        assert "/DCSD/job/Elementary-Teacher" in listings[0].url


# ---------------------------------------------------------------------------
# Infor/Paradox tests
# ---------------------------------------------------------------------------

PARADOX_API_RESPONSE = {
    "totalJob": 2,
    "jobs": [
        {
            "title": "Kindergarten Teacher",
            "url": "https://jobs.bvsd.org/job/123",
            "locations": [{"locationName": "High Peaks Elementary"}],
        },
        {
            "title": "Custodian",
            "url": "https://jobs.bvsd.org/job/456",
            "locations": [{"locationName": "Education Center"}],
        },
    ],
}


class TestInforParadox:
    def test_paradox_api_parsing(self):
        from scrapers.infor_paradox import InforParadoxScraper

        config = _make_config("BVSD", "https://jobs.bvsd.org", "infor_paradox")
        scraper = InforParadoxScraper(config, SCRAPING_SETTINGS)

        # Mock both the session-establishing GET and the API POST
        with patch.object(scraper, "_get", return_value=_mock_response()):
            with patch.object(scraper, "_post", return_value=_mock_response(json_data=PARADOX_API_RESPONSE)):
                listings = scraper._try_paradox_api()

        assert len(listings) == 2
        assert listings[0].title == "Kindergarten Teacher"
        assert listings[0].location == "High Peaks Elementary"

    def test_locations_array_handling(self):
        from scrapers.infor_paradox import InforParadoxScraper

        config = _make_config("Test", "https://example.com", "infor_paradox")
        scraper = InforParadoxScraper(config, SCRAPING_SETTINGS)

        job_dict = {
            "title": "Math Teacher",
            "url": "https://example.com/job/1",
            "locations": [{"locationName": "Creekside Middle School"}],
        }
        listing = scraper._extract_job_from_dict(job_dict)
        assert listing is not None
        assert listing.location == "Creekside Middle School"

    def test_relative_url_resolved(self):
        from scrapers.infor_paradox import InforParadoxScraper

        config = _make_config("BVSD", "https://jobs.bvsd.org", "infor_paradox")
        scraper = InforParadoxScraper(config, SCRAPING_SETTINGS)

        job_dict = {
            "title": "Custodian",
            "originalURL": "custodian/job/ABC123",
            "locations": [{"locationName": "Education Center"}],
        }
        listing = scraper._extract_job_from_dict(job_dict)
        assert listing is not None
        assert listing.url == "https://jobs.bvsd.org/custodian/job/ABC123"


# ---------------------------------------------------------------------------
# SchoolSpring tests
# ---------------------------------------------------------------------------

SCHOOLSPRING_API_RESPONSE = {
    "success": True,
    "value": {
        "jobsList": [
            {
                "jobId": "3001",
                "title": "English Teacher",
                "employer": "Community HSD 128",
                "location": "Vernon Hills, IL",
                "displayDate": "Jan 15, 2026",
            },
        ],
    },
}


class TestSchoolSpring:
    def test_parse_api_response(self):
        from scrapers.schoolspring import SchoolSpringScraper

        config = _make_config("Community HSD 128", "https://d128.schoolspring.com/", "schoolspring")
        scraper = SchoolSpringScraper(config, SCRAPING_SETTINGS)

        with patch.object(scraper, "_get", return_value=_mock_response(json_data=SCHOOLSPRING_API_RESPONSE)):
            listings = scraper.fetch_listings()

        assert len(listings) == 1
        assert listings[0].title == "English Teacher"
        assert "Community HSD 128" in listings[0].location

    def test_pagination_exit_on_empty(self):
        """Scraper stops when jobsList is empty."""
        from scrapers.schoolspring import SchoolSpringScraper

        empty_resp = {"success": True, "value": {"jobsList": []}}
        config = _make_config("Test", "https://test.schoolspring.com/", "schoolspring")
        scraper = SchoolSpringScraper(config, SCRAPING_SETTINGS)

        with patch.object(scraper, "_get", return_value=_mock_response(json_data=empty_resp)), \
             patch.object(scraper, "_fetch_via_playwright", return_value=[]):
            listings = scraper.fetch_listings()

        assert len(listings) == 0

    def test_employer_portal_html_parse(self):
        """Legacy employer.schoolspring.com style parses the SSR HTML
        table directly (api.schoolspring.com returns empty for those
        employer IDs)."""
        from scrapers.schoolspring import SchoolSpringScraper

        # Two real-flavored rows + the "schoolspring" content marker
        html = """
        <html><body>
        <table>
          <tr>
            <td valign="top" class="cellData"> May&nbsp;1</td>
            <td valign="top" class="cellData">
              <a target="_blank" href="https://www.schoolspring.com/jobdetail?jobId=5684484">2026 QPS External Summer Application: Teachers</a>
            </td>
            <td valign="top" class="cellData">Quincy Public Schools</td>
            <td valign="top" class="cellData">Quincy, Massachusetts</td>
          </tr>
          <tr>
            <td valign="top" class="cellData"> Apr&nbsp;28</td>
            <td valign="top" class="cellData">
              <a target="_blank" href="https://www.schoolspring.com/jobdetail?jobId=5683111">Middle School Special Education Teacher</a>
            </td>
            <td valign="top" class="cellData">Quincy Public Schools</td>
            <td valign="top" class="cellData">Quincy, Massachusetts</td>
          </tr>
        </table>
        </body></html>
        """
        config = _make_config(
            "Quincy Public Schools",
            "https://employer.schoolspring.com/jobs/?employer=12141",
            "schoolspring",
        )
        scraper = SchoolSpringScraper(config, SCRAPING_SETTINGS)

        with patch.object(scraper, "_get", return_value=_mock_response(text=html)):
            listings = scraper.fetch_listings()

        assert len(listings) == 2
        by_title = {l.title: l for l in listings}
        summer = by_title["2026 QPS External Summer Application: Teachers"]
        sped = by_title["Middle School Special Education Teacher"]

        assert summer.url == "https://www.schoolspring.com/jobs?jobid=5684484"
        # JobListing post-init normalizes via utils.dates.normalize_posted_date.
        # The scraper injects the current year ("May 1" -> "May 1, YYYY") so
        # the normalizer can parse to ISO. Whichever year the test runs in
        # should land on May 1.
        assert summer.posted_date and summer.posted_date.endswith("-05-01")
        assert "Quincy Public Schools" in summer.location
        assert "Quincy, Massachusetts" in summer.location
        assert sped.posted_date and sped.posted_date.endswith("-04-28")
        assert all(l.district == "Quincy Public Schools" for l in listings)

    def test_employer_portal_blocked_status_reraises(self):
        from scrapers.schoolspring import SchoolSpringScraper
        from scrapers.base import ScraperBlocked

        config = _make_config(
            "Quincy Public Schools",
            "https://employer.schoolspring.com/jobs/?employer=12141",
            "schoolspring",
        )
        scraper = SchoolSpringScraper(config, SCRAPING_SETTINGS)

        with patch.object(scraper, "_get", side_effect=ScraperBlocked("403", status_code=403)):
            with pytest.raises(ScraperBlocked):
                scraper.fetch_listings()

    def test_employer_portal_empty_but_valid_raises_blocked(self):
        """Page has SchoolSpring content markers but no rows → raise blocked,
        don't silently return []."""
        from scrapers.schoolspring import SchoolSpringScraper
        from scrapers.base import ScraperBlocked

        config = _make_config(
            "Quincy Public Schools",
            "https://employer.schoolspring.com/jobs/?employer=12141",
            "schoolspring",
        )
        scraper = SchoolSpringScraper(config, SCRAPING_SETTINGS)
        empty_html = (
            "<html><body><p>Welcome to SchoolSpring.</p>"
            "<p>jobdetail link goes here</p>"
            "<table></table></body></html>"
        )

        with patch.object(scraper, "_get", return_value=_mock_response(text=empty_html)):
            with pytest.raises(ScraperBlocked) as exc_info:
                scraper.fetch_listings()

        assert exc_info.value.status_code == 503


# ---------------------------------------------------------------------------
# JazzHR / Resumator tests
# ---------------------------------------------------------------------------

# Snippet mirrors the live HTML shape on kippcolorado.applytojob.com — two
# real-flavored job rows wrapped in a minimal page that includes the
# "resumator" content marker.
JAZZHR_HTML = """
<html><body>
<div id="resumator-job-list">
  <a class="job_title_link" href="/apply/jobs/details/abclx868Ix?&amp;">Affective Needs Social Worker at KNDLA (26/27 School Year)</a>
  <br /><span class="resumator_department">High School</span>

  <a class="job_title_link" href="/apply/jobs/details/QxEK89bb17?&amp;">Director of Multilingual Education (26/27 School Year)</a>
  <br /><span class="resumator_department">Home Office</span>
</div>
</body></html>
"""


class TestJazzHR:
    def _scraper(self):
        from scrapers.jazzhr import JazzHRScraper

        config = _make_config(
            "KIPP Colorado Public Schools",
            "https://kippcolorado.applytojob.com/apply/jobs/",
            "jazzhr",
        )
        return JazzHRScraper(config, SCRAPING_SETTINGS)

    def test_parse_jobs_html(self):
        scraper = self._scraper()

        with patch.object(scraper, "_get", return_value=_mock_response(text=JAZZHR_HTML)):
            listings = scraper.fetch_listings()

        assert len(listings) == 2

        by_title = {l.title: l for l in listings}
        social_worker = by_title["Affective Needs Social Worker at KNDLA (26/27 School Year)"]
        director = by_title["Director of Multilingual Education (26/27 School Year)"]

        # Department -> location
        assert social_worker.location == "High School"
        assert director.location == "Home Office"

        # Relative href resolved to absolute URL on the configured host
        assert social_worker.url == (
            "https://kippcolorado.applytojob.com/apply/jobs/details/abclx868Ix?&"
        )
        assert director.url.startswith("https://kippcolorado.applytojob.com/apply/jobs/details/")

        # District propagated through
        assert all(l.district == "KIPP Colorado Public Schools" for l in listings)

    def test_blocked_status_reraises(self):
        """403/429 from _get must bubble up as ScraperBlocked, not be swallowed."""
        from scrapers.base import ScraperBlocked

        scraper = self._scraper()

        with patch.object(scraper, "_get", side_effect=ScraperBlocked("403", status_code=403)):
            with pytest.raises(ScraperBlocked):
                scraper.fetch_listings()

    def test_empty_but_valid_html_raises_blocked(self):
        """Content-marker sniff: valid JazzHR page with 0 jobs => ScraperBlocked(503)."""
        from scrapers.base import ScraperBlocked

        empty_html = (
            "<html><body><div id='resumator-job-list'>"
            "<p>Powered by JazzHR</p>"
            "</div></body></html>"
        )

        scraper = self._scraper()

        with patch.object(scraper, "_get", return_value=_mock_response(text=empty_html)):
            with pytest.raises(ScraperBlocked) as exc_info:
                scraper.fetch_listings()

        assert exc_info.value.status_code == 503


# ---------------------------------------------------------------------------
# text_match categorization + exclusion tests
# ---------------------------------------------------------------------------

class TestTextMatch:
    @pytest.fixture(autouse=True)
    def load_titles(self):
        from utils.config_loader import load_job_titles

        config_path = str(Path(_PROJECT_ROOT) / "config" / "job_titles.txt")
        self.title_patterns = load_job_titles(config_path)

    def test_executive_match(self):
        from utils.text_match import matches_any_title

        assert matches_any_title("Superintendent", self.title_patterns) == "executive"
        assert matches_any_title("Assistant Superintendent of HR", self.title_patterns) == "executive"
        assert matches_any_title("PRESIDENT, EMILY GRIFFITH TECHNICAL COLLEGE", self.title_patterns) == "executive"

    def test_principal_always_school_admin(self):
        from utils.text_match import matches_any_title

        # Principals are always school_admin regardless of location
        result = matches_any_title("Principal", self.title_patterns, "Maple Elementary School")
        assert result == "school_admin"

    def test_assistant_principal_always_school_admin(self):
        from utils.text_match import matches_any_title

        result = matches_any_title("Assistant Principal", self.title_patterns, "Lincoln High School")
        assert result == "school_admin"

    def test_school_admin_no_level(self):
        from utils.text_match import matches_any_title

        result = matches_any_title("Principal", self.title_patterns, "")
        assert result == "school_admin"

    def test_instructional_coach_not_excluded(self):
        from utils.text_match import is_excluded

        assert not is_excluded("Instructional Coach", self.title_patterns)
        assert not is_excluded("Instructional Coaching Specialist", self.title_patterns)

    def test_instructional_coaching_categorized(self):
        from utils.text_match import matches_any_title

        assert matches_any_title("Instructional Coaching Specialist", self.title_patterns) == "instructional_coach"

    def test_coach_excluded(self):
        from utils.text_match import is_excluded

        assert is_excluded("Varsity Basketball Coach", self.title_patterns)
        assert is_excluded("Head Football Coach", self.title_patterns)

    def test_exclusion_reason(self):
        from utils.text_match import get_exclusion_reason

        reason = get_exclusion_reason("Bus Driver", self.title_patterns)
        assert reason == "bus driver"

    def test_sels_not_excluded(self):
        from utils.text_match import is_excluded, matches_any_title

        assert not is_excluded("Social Emotional Learning Specialist", self.title_patterns)
        assert matches_any_title("Social Emotional Learning Specialist", self.title_patterns) == "student_support"

    def test_building_engineer_excluded(self):
        from utils.text_match import is_excluded

        assert is_excluded("Building Engineer", self.title_patterns)

    def test_psychologist_intern_excluded(self):
        from utils.text_match import is_excluded

        assert is_excluded("School Psychologist Intern", self.title_patterns)
        assert is_excluded("Psychology Intern - Fall 2026", self.title_patterns)

    def test_psychologist_not_excluded(self):
        from utils.text_match import is_excluded

        assert not is_excluded("School Psychologist", self.title_patterns)

    def test_sped_match(self):
        from utils.text_match import matches_any_title

        assert matches_any_title("Special Education Teacher", self.title_patterns) == "sped/interventionist"

    def test_student_support_match(self):
        from utils.text_match import matches_any_title

        assert matches_any_title("School Counselor", self.title_patterns) == "student_support"
        assert matches_any_title("Speech Language Pathologist", self.title_patterns) == "student_support"

    def test_summer_school_match(self):
        from utils.text_match import matches_any_title

        assert matches_any_title("Summer School Teacher", self.title_patterns) == "summer_school"
        assert matches_any_title("K-5 CPS SUMMER Science TEACHER", self.title_patterns) == "summer_school"

    def test_student_support_liaison_match(self):
        from utils.text_match import matches_any_title

        assert matches_any_title("Liaison Title 1 Parent, Family, School Community", self.title_patterns) == "student_support"

    def test_no_match(self):
        from utils.text_match import matches_any_title

        assert matches_any_title("IT Systems Analyst", self.title_patterns) is None
        assert matches_any_title("Plumber III", self.title_patterns) is None
        assert matches_any_title("zzz_nonexistent_role_zzz", self.title_patterns) is None

    def test_location_based_elementary(self):
        from utils.text_match import matches_any_title

        result = matches_any_title("Teacher", self.title_patterns, "Maple Elementary School")
        assert result == "elementary"

    def test_location_based_secondary(self):
        from utils.text_match import matches_any_title

        result = matches_any_title("Teacher", self.title_patterns, "Lincoln High School")
        assert result == "secondary"

    def test_principal_wins_over_elementary_location(self):
        """Phase 1 title-only check (school_admin) should beat Phase 2 location."""
        from utils.text_match import matches_any_title

        result = matches_any_title("Principal", self.title_patterns, "Maple Elementary School")
        assert result == "school_admin"

    def test_executive_wins_over_everything(self):
        from utils.text_match import matches_any_title

        result = matches_any_title("Superintendent", self.title_patterns, "Elementary High School")
        assert result == "executive"

    def test_exclusion_via_location_text(self):
        from utils.text_match import is_excluded

        assert is_excluded("Worker", self.title_patterns, "Bus Driver Office")

    def test_allowlist_speech_language_pathologist(self):
        from utils.text_match import is_excluded

        assert not is_excluded("Speech Language Pathologist", self.title_patterns)

    def test_allowlist_preschool_facilitator(self):
        from utils.text_match import is_excluded

        assert not is_excluded("Facilitator, Preschool", self.title_patterns)
        assert not is_excluded("Preschool Facilitator", self.title_patterns)

    def test_early_childhood_match(self):
        from utils.text_match import matches_any_title

        assert matches_any_title("Pre-K Teacher", self.title_patterns) == "early_childhood"

    def test_exclusion_reason_returns_term(self):
        from utils.text_match import get_exclusion_reason

        reason = get_exclusion_reason("Varsity Basketball Coach", self.title_patterns)
        assert reason is not None
        assert "coach" in reason


# ---------------------------------------------------------------------------
# Self-healing scraper tests
# ---------------------------------------------------------------------------


class TestRedirectTracking:
    def test_redirect_detected_on_different_host(self):
        from scrapers.base import BaseScraper

        class DummyScraper(BaseScraper):
            def fetch_listings(self):
                return []

        config = _make_config("Test", "https://old.example.com/jobs", "test")
        scraper = DummyScraper(config, SCRAPING_SETTINGS)

        assert scraper._redirected_url is None
        scraper._check_redirect(
            "https://old.example.com/jobs",
            "https://new.example.com/jobs",
        )
        assert scraper._redirected_url == "https://new.example.com/jobs"

    def test_redirect_ignored_for_scheme_change(self):
        from scrapers.base import BaseScraper

        class DummyScraper(BaseScraper):
            def fetch_listings(self):
                return []

        config = _make_config("Test", "http://example.com/jobs", "test")
        scraper = DummyScraper(config, SCRAPING_SETTINGS)

        scraper._check_redirect(
            "http://example.com/jobs",
            "https://example.com/jobs",
        )
        assert scraper._redirected_url is None

    def test_redirect_detected_on_different_path(self):
        from scrapers.base import BaseScraper

        class DummyScraper(BaseScraper):
            def fetch_listings(self):
                return []

        config = _make_config("Test", "https://example.com/old-path", "test")
        scraper = DummyScraper(config, SCRAPING_SETTINGS)

        scraper._check_redirect(
            "https://example.com/old-path",
            "https://example.com/new-path",
        )
        assert scraper._redirected_url == "https://example.com/new-path"


class TestWorkdayFallback:
    def test_fallback_tried_when_primary_empty(self):
        from scrapers.workday import WorkdayScraper

        config = _make_config("DCSD", "https://dcsd.wd5.myworkdayjobs.com/DCSD", "workday")
        scraper = WorkdayScraper(config, SCRAPING_SETTINGS)

        empty_resp = _mock_response(json_data={"total": 0, "jobPostings": []})
        fallback_resp = _mock_response(json_data=WORKDAY_API_RESPONSE)

        call_count = 0
        def mock_post(url, **kwargs):
            nonlocal call_count
            call_count += 1
            payload = kwargs.get("json", {})
            # Primary site returns empty; fallback returns jobs
            if "/DCSD/jobs" in url:
                return empty_resp
            # Probe call (limit=1) and full fetch both return data
            return fallback_resp

        with patch.object(scraper, "_post", side_effect=mock_post):
            listings = scraper.fetch_listings()

        assert len(listings) == 2
        assert scraper._redirected_url is not None

    def test_no_fallback_when_primary_has_jobs(self):
        from scrapers.workday import WorkdayScraper

        config = _make_config("DCSD", "https://dcsd.wd5.myworkdayjobs.com/DCSD", "workday")
        scraper = WorkdayScraper(config, SCRAPING_SETTINGS)

        with patch.object(scraper, "_post", return_value=_mock_response(json_data=WORKDAY_API_RESPONSE)):
            listings = scraper.fetch_listings()

        assert len(listings) == 2
        assert scraper._redirected_url is None

    def test_fallback_probe_exception_skipped(self):
        """Probe calls that raise exceptions should be silently skipped."""
        from scrapers.workday import WorkdayScraper

        config = _make_config("DCSD", "https://dcsd.wd5.myworkdayjobs.com/DCSD", "workday")
        scraper = WorkdayScraper(config, SCRAPING_SETTINGS)

        empty_resp = _mock_response(json_data={"total": 0, "jobPostings": []})

        def mock_post(url, **kwargs):
            if "/DCSD/jobs" in url:
                return empty_resp
            raise Exception("probe failed")

        with patch.object(scraper, "_post", side_effect=mock_post):
            listings = scraper.fetch_listings()

        assert listings == []

    def test_no_external_path_uses_base_url(self):
        """When externalPath is absent, URL falls back to base_url."""
        from scrapers.workday import WorkdayScraper

        config = _make_config("DCSD", "https://dcsd.wd5.myworkdayjobs.com/DCSD", "workday")
        scraper = WorkdayScraper(config, SCRAPING_SETTINGS)

        resp_data = {
            "total": 1,
            "jobPostings": [
                {"title": "Math Teacher", "externalPath": "", "postedOn": "2025-01-01",
                 "locationsText": "Central HS"},
            ],
        }
        with patch.object(scraper, "_post", return_value=_mock_response(json_data=resp_data)):
            listings = scraper.fetch_listings()

        assert len(listings) == 1
        assert listings[0].url == "https://dcsd.wd5.myworkdayjobs.com/DCSD"

    def test_bullet_fields_days_ago(self):
        """Posted X Days Ago in bulletFields should be parsed to a date."""
        from scrapers.workday import WorkdayScraper

        config = _make_config("DCSD", "https://dcsd.wd5.myworkdayjobs.com/DCSD", "workday")
        scraper = WorkdayScraper(config, SCRAPING_SETTINGS)

        resp_data = {
            "total": 1,
            "jobPostings": [
                {"title": "English Teacher", "externalPath": "/job/1",
                 "postedOn": "",  # empty — fall through to bulletFields
                 "locationsText": "",
                 "bulletFields": ["Posted 3 Days Ago", "Full-time"]},
            ],
        }
        with patch.object(scraper, "_post", return_value=_mock_response(json_data=resp_data)):
            listings = scraper.fetch_listings()

        assert len(listings) == 1
        assert listings[0].posted_date != ""  # date was resolved from bulletFields

    def test_bullet_fields_today(self):
        """Posted Today in bulletFields should resolve to today's date."""
        from scrapers.workday import WorkdayScraper

        config = _make_config("DCSD", "https://dcsd.wd5.myworkdayjobs.com/DCSD", "workday")
        scraper = WorkdayScraper(config, SCRAPING_SETTINGS)

        from datetime import datetime, timezone
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        resp_data = {
            "total": 1,
            "jobPostings": [
                {"title": "Art Teacher", "externalPath": "/job/2",
                 "postedOn": "",
                 "locationsText": "",
                 "bulletFields": ["Posted Today"]},
            ],
        }
        with patch.object(scraper, "_post", return_value=_mock_response(json_data=resp_data)):
            listings = scraper.fetch_listings()

        assert listings[0].posted_date == today

    def test_bullet_fields_yesterday(self):
        """Posted Yesterday in bulletFields should resolve to yesterday's date."""
        from scrapers.workday import WorkdayScraper

        config = _make_config("DCSD", "https://dcsd.wd5.myworkdayjobs.com/DCSD", "workday")
        scraper = WorkdayScraper(config, SCRAPING_SETTINGS)

        from datetime import datetime, timedelta, timezone
        yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")

        resp_data = {
            "total": 1,
            "jobPostings": [
                {"title": "Math Teacher", "externalPath": "/job/3",
                 "postedOn": "",
                 "locationsText": "",
                 "bulletFields": ["Posted Yesterday"]},
            ],
        }
        with patch.object(scraper, "_post", return_value=_mock_response(json_data=resp_data)):
            listings = scraper.fetch_listings()

        assert listings[0].posted_date == yesterday

    def test_api_error_raises_instead_of_returning_partial_results(self):
        """If the API throws mid-pagination, the run fails, not a partial list.

        Deliberate (e10cffe, before the revival baseline 5ad7bae): a
        partial list returned as success would read as "these are all
        the openings" and overwrite the last good snapshot. The
        silent-truncation guard (BaseScraper._check_pagination_complete,
        partial="raise") raises ScraperBlocked when pagination ends
        early with listings collected. The old name and expectation
        (return page 1) predated that change and was already failing at
        5ad7bae.
        """
        from scrapers.base import ScraperBlocked
        from scrapers.workday import WorkdayScraper

        config = _make_config("DCSD", "https://dcsd.wd5.myworkdayjobs.com/DCSD", "workday")
        scraper = WorkdayScraper(config, SCRAPING_SETTINGS)

        page1 = _mock_response(json_data={
            "total": 40,
            "jobPostings": [
                {"title": "Teacher 1", "externalPath": "/job/1",
                 "postedOn": "2025-01-01", "locationsText": ""},
            ],
        })

        call_count = 0
        def mock_post(url, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return page1
            raise Exception("network error")

        with patch.object(scraper, "_post", side_effect=mock_post):
            with pytest.raises(ScraperBlocked) as exc_info:
                scraper.fetch_listings()

        assert "ended early" in str(exc_info.value)
        assert "1 of 40" in str(exc_info.value)


class TestOracleHCMFallback:
    def test_fallback_tried_when_primary_empty(self):
        from scrapers.oracle_hcm import OracleHCMScraper

        config = _make_config(
            "Test DPS",
            "https://esgj.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1",
            "oracle_hcm",
        )
        scraper = OracleHCMScraper(config, SCRAPING_SETTINGS)

        empty_resp = _mock_response(json_data={"items": []})
        fallback_resp = _mock_response(json_data=ORACLE_API_RESPONSE)

        def mock_get(url, **kwargs):
            params = kwargs.get("params", {})
            finder = params.get("finder", "")
            if "siteNumber=CX_1," in finder:
                return empty_resp
            return fallback_resp

        with patch.object(scraper, "_get", side_effect=mock_get):
            listings = scraper.fetch_listings()

        assert len(listings) == 2
        assert scraper._redirected_url is not None
