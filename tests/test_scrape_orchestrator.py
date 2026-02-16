"""
Unit tests for scrape orchestration service.

Run with: pytest tests/test_scrape_orchestrator.py
"""
import pytest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch
from web.services.scrape_orchestrator import (
    ScrapeOrchestrator,
    ScrapeResult,
    PlaywrightContext,
    DistrictScraper
)


class TestScrapeResult:
    """Test ScrapeResult data container."""

    def test_initial_state(self):
        """ScrapeResult should initialize with empty collections."""
        result = ScrapeResult()
        assert result.total_new_jobs == 0
        assert result.excluded_jobs == []
        assert result.missing_location_jobs == []
        assert result.zero_job_districts == []
        assert result.district_job_counts == {}
        assert result.district_scrapers == {}
        assert result.stale_districts == []
        assert result.auto_disabled_districts == []
        assert result.url_updated_districts == []
        assert result.prev_counts == {}


class TestPlaywrightContext:
    """Test Playwright browser lifecycle management."""

    @patch("playwright.sync_api.sync_playwright")
    def test_context_manager_success(self, mock_playwright_factory):
        """Context manager should launch and close browser."""
        mock_pw = MagicMock()
        mock_browser = MagicMock()
        mock_playwright_factory.return_value.start.return_value = mock_pw
        mock_pw.chromium.launch.return_value = mock_browser

        with PlaywrightContext() as browser:
            assert browser == mock_browser

        # Verify cleanup
        mock_browser.close.assert_called_once()
        mock_pw.stop.assert_called_once()

    @patch("playwright.sync_api.sync_playwright")
    def test_context_manager_import_error(self, mock_playwright_factory):
        """Context manager should handle missing Playwright gracefully."""
        mock_playwright_factory.side_effect = ImportError("playwright not installed")

        with PlaywrightContext() as browser:
            assert browser is None

    @patch("playwright.sync_api.sync_playwright")
    def test_cleanup_errors_ignored(self, mock_playwright_factory):
        """Context manager should ignore cleanup errors."""
        mock_pw = MagicMock()
        mock_browser = MagicMock()
        mock_playwright_factory.return_value.start.return_value = mock_pw
        mock_pw.chromium.launch.return_value = mock_browser
        mock_browser.close.side_effect = Exception("Cleanup error")

        # Should not raise
        with PlaywrightContext():
            pass


class TestDistrictScraper:
    """Test individual district scraping with retry logic."""

    def test_successful_scrape_first_attempt(self):
        """Should succeed on first attempt."""
        mock_db = MagicMock()
        district_config = {
            "name": "Test District",
            "scraper": "api",
            "url": "https://example.com/api"
        }
        scraping_settings = {}
        title_patterns = []

        scraper = DistrictScraper(district_config, scraping_settings, mock_db, title_patterns)

        # Mock successful scrape
        with patch("scrapers.registry.get_scraper") as mock_get:
            mock_scraper_instance = MagicMock()
            mock_scraper_instance.fetch_listings.return_value = ["job1", "job2"]
            mock_get.return_value = mock_scraper_instance

            result_scraper, listings, duration = scraper.scrape_with_retry()

            assert listings == ["job1", "job2"]
            assert duration >= 0
            mock_get.assert_called_once()

    @patch("web.services.scrape_orchestrator.ThreadPoolExecutor")
    @patch("web.services.scrape_orchestrator.MAX_RETRIES")
    def test_timeout_with_retry(self, mock_max_retries, mock_executor):
        """Should retry on timeout up to MAX_RETRIES."""
        mock_max_retries.return_value = 2
        mock_db = MagicMock()
        district_config = {
            "name": "Test District",
            "scraper": "api",
            "url": "https://example.com/api"
        }

        scraper = DistrictScraper(district_config, {}, mock_db, [])

        # Mock timeout on both attempts
        from concurrent.futures import TimeoutError as FuturesTimeoutError
        mock_future = MagicMock()
        mock_future.result.side_effect = FuturesTimeoutError()
        mock_executor.return_value.__enter__.return_value.submit.return_value = mock_future

        with pytest.raises(FuturesTimeoutError):
            scraper.scrape_with_retry()


class TestScrapeOrchestrator:
    """Test scrape orchestration logic."""

    def test_orchestrator_initialization(self):
        """Should initialize with database and project root."""
        mock_db = MagicMock()
        project_root = Path("/fake/path")

        orchestrator = ScrapeOrchestrator(mock_db, project_root)

        assert orchestrator.db == mock_db
        assert orchestrator.project_root == project_root

    @patch("web.services.scrape_orchestrator.load_job_titles")
    @patch("web.services.scrape_orchestrator.PlaywrightContext")
    def test_run_scrape_no_districts(self, mock_pw_context, mock_load_titles):
        """Should handle zero active districts gracefully."""
        mock_db = MagicMock()
        mock_db.get_districts.return_value = []
        mock_db.get_previous_scrape_counts.return_value = {}
        mock_load_titles.return_value = []

        orchestrator = ScrapeOrchestrator(mock_db, Path("/fake"))
        result = orchestrator.run_scrape()

        assert result.total_new_jobs == 0
        assert result.district_job_counts == {}

    @patch("web.services.scrape_orchestrator.load_job_titles")
    @patch("web.services.scrape_orchestrator.PlaywrightContext")
    def test_run_scrape_fatal_error(self, mock_pw_context, mock_load_titles):
        """Should handle fatal errors gracefully."""
        mock_db = MagicMock()
        mock_db.get_districts.side_effect = Exception("Database error")
        mock_load_titles.return_value = []

        orchestrator = ScrapeOrchestrator(mock_db, Path("/fake"))
        result = orchestrator.run_scrape()

        # Should return empty result rather than crash
        assert result.total_new_jobs == 0
