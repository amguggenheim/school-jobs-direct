"""Hostile-input parser tests for Playwright-based scrapers (#7).

Tests RedRover, Oracle HCM, and PeopleSoft (BrowserScraper) scrapers
against hostile inputs using mocked Playwright Page/Browser objects.
No actual browser automation — all Page methods mocked via MagicMock.

Scrapers tested:
1. RedRover (redrover.py) — RSC parser + Playwright fallback
2. Oracle HCM (oracle_hcm.py) — REST API (NOT Playwright, included for completeness)
3. PeopleSoft (browser_scraper.py) — Playwright iframe navigation

Test strategy:
- Mock Playwright Page/Browser objects with MagicMock
- Create hostile inputs: truncated HTML, malformed JSON, missing elements
- Verify scrapers degrade gracefully: return [] or raise ScraperBlocked
- NO unhandled exceptions

Run with: pytest tests/test_scraper_hostile_inputs_playwright.py -v
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch, PropertyMock

import pytest

# Ensure project root is on path
_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from storage.models import JobListing
from scrapers.base import ScraperBlocked

# ---------------------------------------------------------------------------
# Test Helpers
# ---------------------------------------------------------------------------

SCRAPING_SETTINGS = {
    "request_delay_seconds": 0,
    "request_timeout_seconds": 5,
    "user_agent": "TestBot/1.0",
    "max_retries": 1,
}


def _make_config(name: str, url: str, **kwargs) -> dict:
    """Create a district config."""
    cfg = {"name": name, "url": url}
    cfg.update(kwargs)
    return cfg


def _mock_response(text: str = "", json_data=None, status_code: int = 200):
    """Create a mock HTTP response."""
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    resp.encoding = "utf-8"
    resp.url = "https://example.com/test"
    resp.headers = {"Content-Type": "application/json"}
    if json_data is not None:
        resp.json.return_value = json_data
    else:
        resp.json.return_value = {}
    return resp


# ---------------------------------------------------------------------------
# RedRover Playwright Fallback Tests
# ---------------------------------------------------------------------------

class TestRedRoverPlaywrightHostile:
    """Test RedRover's Playwright fallback against hostile page content."""

    @pytest.fixture
    def redrover_scraper(self):
        """Create a RedRover scraper instance."""
        from scrapers.redrover import RedRoverScraper
        config = _make_config("Test District", "https://redrover.example.com/jobs")
        return RedRoverScraper(config, SCRAPING_SETTINGS)

    def test_redrover_truncated_html_rsc_parsing(self, redrover_scraper):
        """Test that truncated HTML in RSC stream doesn't crash parser."""
        # Truncated mid-JSON escape sequence
        truncated_html = '<html><body><script>self.__next_f.push([0,"@1:[[' \
                         '"SimpleJobPosting","id","123","name","Math Teacher"]'

        with patch.object(redrover_scraper, '_get') as mock_get:
            mock_get.return_value = _mock_response(text=truncated_html)

            # Should handle gracefully — either return [] or dedup-caught exception
            with patch.object(redrover_scraper, '_extract_with_playwright', return_value=[]):
                result = redrover_scraper.fetch_listings()
                assert isinstance(result, list)
                # May be empty or partial, never crash
                assert all(isinstance(x, JobListing) for x in result)

    def test_redrover_malformed_json_in_rsc(self, redrover_scraper):
        """Test RSC parser with invalid JSON unicode escapes."""
        # Missing closing brace in JSON
        malformed_rsc = '<html><body><script>self.__next_f.push([0,"@1:[[' \
                        '"SimpleJobPosting","id","456","name":"Bad\\\\"Teacher]' \
                        '</script></body></html>'

        with patch.object(redrover_scraper, '_get') as mock_get:
            mock_get.return_value = _mock_response(text=malformed_rsc)

            with patch.object(redrover_scraper, '_extract_with_playwright', return_value=[]):
                result = redrover_scraper.fetch_listings()
                assert isinstance(result, list)
                assert all(isinstance(x, JobListing) for x in result)

    def test_redrover_empty_rsc_chunks(self, redrover_scraper):
        """Test RSC parser with empty chunks array."""
        empty_rsc = '<html><body><script>self.__next_f.push([])</script></body></html>'

        with patch.object(redrover_scraper, '_get') as mock_get:
            mock_get.return_value = _mock_response(text=empty_rsc)

            with patch.object(redrover_scraper, '_extract_with_playwright', return_value=[]):
                result = redrover_scraper.fetch_listings()
                assert isinstance(result, list)

    def test_redrover_missing_location_refs(self, redrover_scraper):
        """Test RSC parser when location references are missing."""
        # References $999 but no location definition for it
        orphan_ref_rsc = '<html><body><script>' \
                         'self.__next_f.push([0,"@1:[[' \
                         '"SimpleJobPosting","id","789","name","Coach","location","$999"' \
                         ']]"])' \
                         '</script></body></html>'

        with patch.object(redrover_scraper, '_get') as mock_get:
            mock_get.return_value = _mock_response(text=orphan_ref_rsc)

            with patch.object(redrover_scraper, '_extract_with_playwright', return_value=[]):
                result = redrover_scraper.fetch_listings()
                assert isinstance(result, list)

    def test_redrover_huge_title_field(self, redrover_scraper):
        """Test RSC parser with extremely long title (10KB)."""
        huge_title = "X" * 10000
        huge_rsc = ('<html><body><script>'
                   'self.__next_f.push([0,"@1:[['
                   '"SimpleJobPosting","id","111","name","' + huge_title + '"'
                   ']]"])</script></body></html>')

        with patch.object(redrover_scraper, '_get') as mock_get:
            mock_get.return_value = _mock_response(text=huge_rsc)

            with patch.object(redrover_scraper, '_extract_with_playwright', return_value=[]):
                result = redrover_scraper.fetch_listings()
                assert isinstance(result, list)

    @patch('scrapers.redrover.sync_playwright')
    def test_redrover_playwright_page_evaluate_fails(self, mock_sync_playwright, redrover_scraper):
        """Test Playwright fallback when page.evaluate() throws."""
        # Mock a browser context that fails on evaluate
        mock_page = MagicMock()
        mock_page.goto = MagicMock()
        mock_page.set_default_navigation_timeout = MagicMock()
        mock_page.set_default_timeout = MagicMock()
        mock_page.set_default_navigation_timeout = MagicMock()

        # page.evaluate raises TypeError
        mock_page.evaluate.side_effect = TypeError("Cannot read property 'length' of null")
        mock_page.inner_text.return_value = "Some page text without proper structure"

        mock_context = MagicMock()
        mock_context.new_page.return_value = mock_page

        mock_browser = MagicMock()
        mock_browser.new_context.return_value = mock_context

        with patch.object(redrover_scraper, '_get') as mock_get:
            # RSC parsing returns empty
            mock_get.return_value = _mock_response(text="<html>No RSC markers</html>")

            with patch.object(redrover_scraper, '_get_browser', return_value=mock_browser):
                result = redrover_scraper.fetch_listings()
                assert isinstance(result, list)

    @patch('scrapers.redrover.sync_playwright')
    def test_redrover_playwright_page_goto_timeout(self, mock_sync_playwright, redrover_scraper):
        """Test Playwright fallback when navigation times out."""
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        mock_page = MagicMock()
        # Navigation timeout
        mock_page.goto.side_effect = PlaywrightTimeoutError("Timeout navigating to page")

        mock_context = MagicMock()
        mock_context.new_page.return_value = mock_page

        mock_browser = MagicMock()
        mock_browser.new_context.return_value = mock_context

        with patch.object(redrover_scraper, '_get') as mock_get:
            mock_get.return_value = _mock_response(text="<html>No RSC</html>")

            with patch.object(redrover_scraper, '_get_browser', return_value=mock_browser):
                # Should degrade to empty list, not crash
                try:
                    result = redrover_scraper.fetch_listings()
                    assert isinstance(result, list)
                except Exception as e:
                    pytest.fail(f"Unexpected exception: {e}")


# ---------------------------------------------------------------------------
# Oracle HCM REST API Tests (JSON parser hardening)
# ---------------------------------------------------------------------------

class TestOracleHCMHostile:
    """Test Oracle HCM scraper against hostile JSON responses."""

    @pytest.fixture
    def oracle_scraper(self):
        """Create an Oracle HCM scraper instance."""
        from scrapers.oracle_hcm import OracleHCMScraper
        config = _make_config(
            "Denver Public Schools",
            "https://careers.dpsk12.org/jobs"
        )
        return OracleHCMScraper(config, SCRAPING_SETTINGS)

    def test_oracle_truncated_json_response(self, oracle_scraper):
        """Test parser with truncated JSON (cut mid-object)."""
        truncated_json = '{"items":[{"Id":"123","Title":"Math Teacher","workLocation":[{"LocationName":"Central'

        with patch.object(oracle_scraper, '_get') as mock_get:
            mock_get.return_value = _mock_response(json_data=None, status_code=200)
            mock_get.return_value.json.side_effect = json.JSONDecodeError("Truncated", "", 0)

            # Parser should handle gracefully
            result = oracle_scraper.fetch_listings()
            assert isinstance(result, list)

    def test_oracle_empty_items_array(self, oracle_scraper):
        """Test response with empty items array (end of pagination)."""
        empty_json = {"items": []}

        with patch.object(oracle_scraper, '_get') as mock_get:
            mock_get.return_value = _mock_response(json_data=empty_json)

            result = oracle_scraper.fetch_listings()
            assert isinstance(result, list)
            assert len(result) == 0

    def test_oracle_missing_title_field(self, oracle_scraper):
        """Test items with missing Title field (degradation, not crash)."""
        bad_json = {
            "items": [{
                "TotalJobsCount": 2,
                "requisitionList": [
                    {"Id": "1001", "workLocation": []},  # Missing Title
                    {"Id": "1002", "Title": "", "workLocation": []},  # Empty Title
                    {"Id": "1003", "Title": "Valid Job", "workLocation": []},
                ]
            }]
        }

        with patch.object(oracle_scraper, '_get') as mock_get:
            mock_get.return_value = _mock_response(json_data=bad_json)

            result = oracle_scraper.fetch_listings()
            assert isinstance(result, list)
            # Should skip missing titles and include valid ones
            assert all(isinstance(x, JobListing) for x in result)

    def test_oracle_null_requisition_list(self, oracle_scraper):
        """Test when requisitionList is null instead of array."""
        null_reqs = {
            "items": [{
                "TotalJobsCount": 5,
                "requisitionList": None
            }]
        }

        with patch.object(oracle_scraper, '_get') as mock_get:
            mock_get.return_value = _mock_response(json_data=null_reqs)

            result = oracle_scraper.fetch_listings()
            assert isinstance(result, list)

    def test_oracle_extremely_large_title(self, oracle_scraper):
        """Test item with Title field containing 50KB string."""
        huge_title = "A" * 50000
        huge_json = {
            "items": [{
                "TotalJobsCount": 1,
                "requisitionList": [
                    {"Id": "5001", "Title": huge_title, "workLocation": []}
                ]
            }]
        }

        with patch.object(oracle_scraper, '_get') as mock_get:
            mock_get.return_value = _mock_response(json_data=huge_json)

            result = oracle_scraper.fetch_listings()
            assert isinstance(result, list)

    def test_oracle_malformed_json_on_fallback_probe(self, oracle_scraper):
        """Test fallback site-number probe with malformed JSON."""
        # Primary fetch returns empty, fallback probe gets bad JSON
        empty_json = {"items": []}

        with patch.object(oracle_scraper, '_get') as mock_get:
            # First call (primary): empty
            # Fallback probes return malformed
            def side_effect(*args, **kwargs):
                resp = _mock_response(json_data=empty_json)
                resp.json.side_effect = json.JSONDecodeError("Bad", "", 0)
                return resp

            mock_get.side_effect = [
                _mock_response(json_data=empty_json),  # Primary
                side_effect(),  # Fallback probe 1
            ]

            result = oracle_scraper.fetch_listings()
            assert isinstance(result, list)

    def test_oracle_missing_work_location_field(self, oracle_scraper):
        """Test item missing workLocation (uses fallback location fields)."""
        no_loc_json = {
            "items": [{
                "TotalJobsCount": 1,
                "requisitionList": [
                    {
                        "Id": "7001",
                        "Title": "Principal",
                        "PrimaryLocation": "Downtown Elementary",
                        # no workLocation
                    }
                ]
            }]
        }

        with patch.object(oracle_scraper, '_get') as mock_get:
            mock_get.return_value = _mock_response(json_data=no_loc_json)

            result = oracle_scraper.fetch_listings()
            assert isinstance(result, list)
            assert len(result) == 1
            assert result[0].location == "Downtown Elementary"


# ---------------------------------------------------------------------------
# PeopleSoft BrowserScraper Playwright Tests
# ---------------------------------------------------------------------------

class TestBrowserScraperPlaywrightHostile:
    """Test PeopleSoft browser scraper against hostile page states."""

    @pytest.fixture
    def browser_scraper(self):
        """Create a BrowserScraper instance."""
        from scrapers.browser_scraper import BrowserScraper
        config = _make_config(
            "Jefferson County Public Schools",
            "https://careers.jeffco.k12.co.us/psc/careers"
        )
        return BrowserScraper(config, SCRAPING_SETTINGS)

    def test_browser_scraper_page_goto_fails(self, browser_scraper):
        """Test when page.goto() fails (network error, timeout)."""
        mock_page = MagicMock()
        mock_page.goto.side_effect = Exception("Network connection lost")
        mock_page.inner_text.return_value = ""

        mock_context = MagicMock()
        mock_context.new_page.return_value = mock_page

        mock_browser = MagicMock()
        mock_browser.new_context.return_value = mock_context

        with patch.object(browser_scraper, '_get_browser', return_value=mock_browser):
            result = browser_scraper.fetch_listings()
            assert isinstance(result, list)

    def test_browser_scraper_missing_iframe(self, browser_scraper):
        """Test behavior when PeopleSoft iframe is missing (content in main frame)."""
        mock_page = MagicMock()
        mock_page.goto = MagicMock()
        mock_page.set_default_navigation_timeout = MagicMock()
        mock_page.set_default_timeout = MagicMock()

        # Simulate iframe_locator that fails to find frame
        mock_iframe_locator = MagicMock()
        mock_iframe_locator.locator.side_effect = Exception("Iframe not found")

        mock_page.frame_locator.return_value = mock_iframe_locator

        # Fallback to main frame
        mock_page.inner_text.return_value = "Job Title\nMath Teacher\nJob ID\n12345"
        mock_page.content.return_value = "<html><body>Job Title content</body></html>"
        mock_page.frames = [mock_page]  # Only main frame
        mock_page.url = "https://careers.jeffco.k12.co.us/psc/careers/page"

        mock_context = MagicMock()
        mock_context.new_page.return_value = mock_page

        mock_browser = MagicMock()
        mock_browser.new_context.return_value = mock_context

        with patch.object(browser_scraper, '_get_browser', return_value=mock_browser):
            result = browser_scraper.fetch_listings()
            assert isinstance(result, list)

    def test_browser_scraper_empty_page_text(self, browser_scraper):
        """Test parser with empty/whitespace-only page text."""
        mock_page = MagicMock()
        mock_page.goto = MagicMock()
        mock_page.set_default_navigation_timeout = MagicMock()
        mock_page.set_default_timeout = MagicMock()
        mock_page.inner_text.return_value = ""  # Empty
        mock_page.content.return_value = "<html></html>"
        mock_page.frames = [mock_page]
        mock_page.url = "https://careers.jeffco.k12.co.us/psc/careers"
        mock_page.locator.return_value = MagicMock()
        mock_page.frame_locator.return_value = mock_page  # Fallback

        mock_context = MagicMock()
        mock_context.new_page.return_value = mock_page

        mock_browser = MagicMock()
        mock_browser.new_context.return_value = mock_context

        with patch.object(browser_scraper, '_get_browser', return_value=mock_browser):
            result = browser_scraper.fetch_listings()
            assert isinstance(result, list)

    def test_browser_scraper_error_page(self, browser_scraper):
        """Test detection of PeopleSoft maintenance/error pages."""
        error_page_text = """
        <html><body>
        <h1>System Unavailable</h1>
        <p>The system is currently unavailable for scheduled maintenance.</p>
        </body></html>
        """

        mock_page = MagicMock()
        mock_page.goto = MagicMock()
        mock_page.set_default_navigation_timeout = MagicMock()
        mock_page.set_default_timeout = MagicMock()
        mock_page.inner_text.return_value = error_page_text
        mock_page.content.return_value = error_page_text
        mock_page.frames = [mock_page]
        mock_page.url = "https://careers.jeffco.k12.co.us/psc/careers"

        mock_context = MagicMock()
        mock_context.new_page.return_value = mock_page

        mock_browser = MagicMock()
        mock_browser.new_context.return_value = mock_context

        with patch.object(browser_scraper, '_get_browser', return_value=mock_browser):
            result = browser_scraper.fetch_listings()
            # Should detect error and return empty gracefully
            assert isinstance(result, list)

    def test_browser_scraper_malformed_job_id(self, browser_scraper):
        """Test parser skips jobs with non-numeric IDs."""
        # PeopleSoft expects 3-7 digit numeric IDs
        bad_text = """
        Job Title
        Data Analyst
        Job ID
        ABC-123
        Location
        Denver Office
        """

        mock_page = MagicMock()
        mock_page.goto = MagicMock()
        mock_page.set_default_navigation_timeout = MagicMock()
        mock_page.set_default_timeout = MagicMock()
        mock_page.inner_text.return_value = bad_text
        mock_page.content.return_value = f"<html><body>{bad_text}</body></html>"
        mock_page.frames = [mock_page]
        mock_page.url = "https://careers.jeffco.k12.co.us/psc/careers"
        mock_page.locator.return_value = MagicMock()

        mock_context = MagicMock()
        mock_context.new_page.return_value = mock_page

        mock_browser = MagicMock()
        mock_browser.new_context.return_value = mock_context

        with patch.object(browser_scraper, '_get_browser', return_value=mock_browser):
            result = browser_scraper.fetch_listings()
            # Non-numeric job ID should be skipped
            assert isinstance(result, list)
            # Parser should gracefully handle and return empty
            assert len(result) == 0

    def test_browser_scraper_truncated_page_text(self, browser_scraper):
        """Test parser with incomplete/truncated job label-value pairs."""
        truncated = """
        Job Title
        Principal
        Job ID
        45678
        Location
        """  # Location label with no value

        mock_page = MagicMock()
        mock_page.goto = MagicMock()
        mock_page.set_default_navigation_timeout = MagicMock()
        mock_page.set_default_timeout = MagicMock()
        mock_page.inner_text.return_value = truncated
        mock_page.content.return_value = f"<html><body>{truncated}</body></html>"
        mock_page.frames = [mock_page]
        mock_page.url = "https://careers.jeffco.k12.co.us/psc/careers"
        mock_page.locator.return_value = MagicMock()

        mock_context = MagicMock()
        mock_context.new_page.return_value = mock_page

        mock_browser = MagicMock()
        mock_browser.new_context.return_value = mock_context

        with patch.object(browser_scraper, '_get_browser', return_value=mock_browser):
            result = browser_scraper.fetch_listings()
            assert isinstance(result, list)
            # Should parse the job with missing location gracefully
            if len(result) > 0:
                assert result[0].title == "Principal"

    def test_browser_scraper_huge_page_text(self, browser_scraper):
        """Test parser with massive page text (5MB, many jobs)."""
        # Build a large page text with 1000 jobs
        job_block = """
        Job Title
        Teacher
        Job ID
        {job_num}
        Location
        School District
        """
        huge_text = "\n".join(job_block.format(job_num=i) for i in range(1000, 2000))

        mock_page = MagicMock()
        mock_page.goto = MagicMock()
        mock_page.set_default_navigation_timeout = MagicMock()
        mock_page.set_default_timeout = MagicMock()
        mock_page.inner_text.return_value = huge_text
        mock_page.content.return_value = f"<html><body>{huge_text}</body></html>"
        mock_page.frames = [mock_page]
        mock_page.url = "https://careers.jeffco.k12.co.us/psc/careers"
        mock_page.locator.return_value = MagicMock()

        mock_context = MagicMock()
        mock_context.new_page.return_value = mock_page

        mock_browser = MagicMock()
        mock_browser.new_context.return_value = mock_context

        with patch.object(browser_scraper, '_get_browser', return_value=mock_browser):
            result = browser_scraper.fetch_listings()
            assert isinstance(result, list)
            # Should parse at least some jobs
            assert all(isinstance(x, JobListing) for x in result)

    def test_browser_scraper_button_click_fails(self, browser_scraper):
        """Test when button clicking for pagination fails."""
        mock_page = MagicMock()
        mock_page.goto = MagicMock()
        mock_page.set_default_navigation_timeout = MagicMock()
        mock_page.set_default_timeout = MagicMock()
        mock_page.inner_text.return_value = "Job Title\nReading Specialist\nJob ID\n9999"
        mock_page.content.return_value = "<html><body>Job Title</body></html>"
        mock_page.frames = [mock_page]
        mock_page.url = "https://careers.jeffco.k12.co.us/psc/careers"

        # Button click raises
        mock_locator = MagicMock()
        mock_locator.click.side_effect = Exception("Button not clickable")
        mock_page.locator.return_value = mock_locator

        mock_frame_locator = MagicMock()
        mock_frame_locator.locator.return_value = mock_locator
        mock_page.frame_locator.return_value = mock_frame_locator

        mock_context = MagicMock()
        mock_context.new_page.return_value = mock_page

        mock_browser = MagicMock()
        mock_browser.new_context.return_value = mock_context

        with patch.object(browser_scraper, '_get_browser', return_value=mock_browser):
            # Should handle gracefully even if button clicks fail
            result = browser_scraper.fetch_listings()
            assert isinstance(result, list)

    def test_browser_scraper_evaluate_script_fails(self, browser_scraper):
        """Test when page.evaluate() for job parsing fails."""
        mock_page = MagicMock()
        mock_page.goto = MagicMock()
        mock_page.set_default_navigation_timeout = MagicMock()
        mock_page.set_default_timeout = MagicMock()
        mock_page.inner_text.return_value = "Job Title\nSchool Counselor\nJob ID\n8888"
        mock_page.content.return_value = "<html><body>Job Title</body></html>"
        mock_page.frames = [mock_page]
        mock_page.url = "https://careers.jeffco.k12.co.us/psc/careers"

        # evaluate() raises ReferenceError
        mock_page.evaluate.side_effect = ReferenceError("document is not defined")
        mock_page.locator.return_value = MagicMock()

        mock_context = MagicMock()
        mock_context.new_page.return_value = mock_page

        mock_browser = MagicMock()
        mock_browser.new_context.return_value = mock_context

        with patch.object(browser_scraper, '_get_browser', return_value=mock_browser):
            result = browser_scraper.fetch_listings()
            # Should not crash even when JS evaluation fails
            assert isinstance(result, list)


# ---------------------------------------------------------------------------
# Integration: All Playwright Scrapers Against Common Hostile States
# ---------------------------------------------------------------------------

class TestPlaywrightScrapersCommonHostileStates:
    """Test that all Playwright scrapers handle common failure modes."""

    def test_browser_unavailable_playwright_not_installed(self):
        """Test graceful fallback when Playwright module is unavailable."""
        from scrapers.browser_scraper import BrowserScraper

        config = _make_config(
            "Test District",
            "https://example.com/careers"
        )
        scraper = BrowserScraper(config, SCRAPING_SETTINGS)

        with patch.dict('sys.modules', {'playwright.sync_api': None}):
            with patch.object(scraper, '_get_browser', return_value=None):
                result = scraper.fetch_listings()
                # Should return empty list, not raise ImportError
                assert isinstance(result, list)

    def test_shared_browser_initialization_fails(self):
        """Test when shared browser cannot be created."""
        from scrapers.browser_scraper import BrowserScraper

        config = _make_config(
            "Test District",
            "https://example.com/careers"
        )
        scraper = BrowserScraper(config, SCRAPING_SETTINGS)

        with patch('scrapers.browser_scraper.sync_playwright') as mock_pw:
            mock_pw.return_value.__enter__.return_value.chromium.launch.side_effect = \
                RuntimeError("Chrome executable not found")

            with patch.object(scraper, '_get_browser', return_value=None):
                result = scraper.fetch_listings()
                assert isinstance(result, list)
