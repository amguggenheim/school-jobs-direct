"""Resilience tests for the scrape orchestrator.

Verifies that _scrape_district handles every failure mode gracefully:
- FuturesTimeoutError (district website too slow)
- ScraperBlocked (rate-limited / IP blocked)
- Generic Exception (404, connection error, parse failure)
- Zero-job result (website up but returns nothing)
- URL redirect detected

In every failure case the orchestrator must:
1. Record the error in result.district_errors
2. Log the scrape run (db.log_scrape_run called)
3. NOT crash — other districts continue running

Also covers: auto-disable after consecutive zero-job runs,
staleness detection, and missing-location tracking.

Run with: pytest tests/test_scraper_resilience.py
"""
import pytest
from pathlib import Path
from unittest.mock import MagicMock, patch
from concurrent.futures import TimeoutError as FuturesTimeoutError

from scrapers.base import ScraperBlocked
from web.services.scrape_orchestrator import (
    ScrapeOrchestrator,
    ScrapeResult,
    DistrictScraper,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _make_orchestrator():
    db = MagicMock()
    db.transaction.return_value.__enter__ = MagicMock(return_value=MagicMock())
    db.transaction.return_value.__exit__ = MagicMock(return_value=False)
    db.upsert_job_cur.return_value = True
    db.log_scrape_run_cur.return_value = None
    db.log_scrape_run.return_value = None
    db.deactivate_missing_jobs.return_value = None
    db.get_consecutive_zero_runs.return_value = 0
    db.get_staleness_info.return_value = None
    return ScrapeOrchestrator(db, Path("/fake/project"))


def _make_scraper(name="Test District", url="https://example.com", scraper_type="api",
                  title_patterns=None):
    """Build a minimal DistrictScraper-like mock."""
    mock = MagicMock(spec=DistrictScraper)
    mock.name = name
    mock.url = url
    mock.scraper_type = scraper_type
    mock.title_patterns = title_patterns or {}
    return mock


def _make_listing(title="Math Teacher", district="Test District", location="Main Campus", url="https://example.com/job/1"):
    return MagicMock(
        title=title,
        district=district,
        location=location,
        url=url,
    )


# ---------------------------------------------------------------------------
# FuturesTimeoutError — district website too slow
# ---------------------------------------------------------------------------

class TestDistrictTimeout:

    def test_timeout_recorded_in_errors(self):
        orch = _make_orchestrator()
        result = ScrapeResult()
        scraper = _make_scraper("Slow District")
        scraper.scrape_with_retry.side_effect = FuturesTimeoutError()

        orch._scrape_district(scraper, result)

        assert "Slow District" in result.district_errors
        assert "timed out" in result.district_errors["Slow District"].lower()

    def test_timeout_logs_scrape_run(self):
        orch = _make_orchestrator()
        result = ScrapeResult()
        scraper = _make_scraper("Slow District")
        scraper.scrape_with_retry.side_effect = FuturesTimeoutError()

        orch._scrape_district(scraper, result)

        orch.db.log_scrape_run.assert_called_once()
        call_kwargs = orch.db.log_scrape_run.call_args[1]
        assert call_kwargs["district"] == "Slow District"
        assert call_kwargs["errors"] is not None

    def test_timeout_does_not_crash(self):
        orch = _make_orchestrator()
        result = ScrapeResult()
        scraper = _make_scraper("Slow District")
        scraper.scrape_with_retry.side_effect = FuturesTimeoutError()

        # Must not raise
        orch._scrape_district(scraper, result)

    def test_timeout_does_not_add_jobs(self):
        orch = _make_orchestrator()
        result = ScrapeResult()
        scraper = _make_scraper("Slow District")
        scraper.scrape_with_retry.side_effect = FuturesTimeoutError()

        orch._scrape_district(scraper, result)

        assert result.total_new_jobs == 0


# ---------------------------------------------------------------------------
# ScraperBlocked — IP blocked / rate limited
# ---------------------------------------------------------------------------

class TestScraperBlocked:

    def test_blocked_recorded_in_errors(self):
        orch = _make_orchestrator()
        result = ScrapeResult()
        scraper = _make_scraper("Blocked District")
        scraper.scrape_with_retry.side_effect = ScraperBlocked("403 Forbidden")

        orch._scrape_district(scraper, result)

        assert "Blocked District" in result.district_errors
        assert "Blocked" in result.district_errors["Blocked District"]

    def test_blocked_logs_scrape_run(self):
        orch = _make_orchestrator()
        result = ScrapeResult()
        scraper = _make_scraper("Blocked District")
        scraper.scrape_with_retry.side_effect = ScraperBlocked("Rate limited")

        orch._scrape_district(scraper, result)

        orch.db.log_scrape_run.assert_called_once()

    def test_blocked_does_not_crash(self):
        orch = _make_orchestrator()
        result = ScrapeResult()
        scraper = _make_scraper("Blocked District")
        scraper.scrape_with_retry.side_effect = ScraperBlocked("IP banned")

        orch._scrape_district(scraper, result)  # must not raise

    def test_blocked_does_not_add_jobs(self):
        orch = _make_orchestrator()
        result = ScrapeResult()
        scraper = _make_scraper("Blocked District")
        scraper.scrape_with_retry.side_effect = ScraperBlocked("blocked")

        orch._scrape_district(scraper, result)

        assert result.total_new_jobs == 0


# ---------------------------------------------------------------------------
# Generic Exception — 404, connection error, HTML parse failure
# ---------------------------------------------------------------------------

class TestGenericScraperError:

    def test_404_recorded_in_errors(self):
        orch = _make_orchestrator()
        result = ScrapeResult()
        scraper = _make_scraper("Down District")
        scraper.scrape_with_retry.side_effect = Exception("404 Not Found")

        orch._scrape_district(scraper, result)

        assert "Down District" in result.district_errors
        assert "404" in result.district_errors["Down District"]

    def test_connection_error_recorded(self):
        orch = _make_orchestrator()
        result = ScrapeResult()
        scraper = _make_scraper("Unreachable District")
        scraper.scrape_with_retry.side_effect = ConnectionError("Connection refused")

        orch._scrape_district(scraper, result)

        assert "Unreachable District" in result.district_errors

    def test_ssl_error_does_not_crash(self):
        orch = _make_orchestrator()
        result = ScrapeResult()
        scraper = _make_scraper("SSL District")
        scraper.scrape_with_retry.side_effect = Exception("SSL certificate verify failed")

        orch._scrape_district(scraper, result)  # must not raise

    def test_error_logs_scrape_run(self):
        orch = _make_orchestrator()
        result = ScrapeResult()
        scraper = _make_scraper("Down District")
        scraper.scrape_with_retry.side_effect = Exception("Connection timeout")

        orch._scrape_district(scraper, result)

        orch.db.log_scrape_run.assert_called_once()

    def test_parse_error_recorded(self):
        orch = _make_orchestrator()
        result = ScrapeResult()
        scraper = _make_scraper("Broken HTML District")
        scraper.scrape_with_retry.side_effect = ValueError("Could not parse HTML")

        orch._scrape_district(scraper, result)

        assert "Broken HTML District" in result.district_errors

    def test_multiple_districts_error_independently(self):
        """When two districts fail, both errors are recorded and run continues."""
        orch = _make_orchestrator()
        result = ScrapeResult()

        d1 = _make_scraper("District One")
        d1.scrape_with_retry.side_effect = Exception("Error one")

        d2 = _make_scraper("District Two")
        d2.scrape_with_retry.side_effect = FuturesTimeoutError()

        orch._scrape_district(d1, result)
        orch._scrape_district(d2, result)

        assert "District One" in result.district_errors
        assert "District Two" in result.district_errors
        assert result.total_new_jobs == 0


# ---------------------------------------------------------------------------
# Zero-job result — website up but empty
# ---------------------------------------------------------------------------

class TestZeroJobResult:

    def test_zero_jobs_added_to_zero_job_districts(self):
        orch = _make_orchestrator()
        result = ScrapeResult()
        scraper = _make_scraper("Empty District")
        # Returns empty listings successfully
        scraper.scrape_with_retry.return_value = (MagicMock(), [], 1.5)

        orch._scrape_district(scraper, result)

        assert "Empty District" in result.zero_job_districts

    def test_zero_jobs_does_not_add_to_errors(self):
        orch = _make_orchestrator()
        result = ScrapeResult()
        scraper = _make_scraper("Empty District")
        scraper.scrape_with_retry.return_value = (MagicMock(), [], 1.5)

        orch._scrape_district(scraper, result)

        assert "Empty District" not in result.district_errors

    def test_auto_disable_after_threshold(self):
        """Pinned to a non-summer month so the EOY (May-July) bypass added on
        2026-05-07 doesn't short-circuit the threshold logic under test —
        without the pin this test fails every May through July."""
        orch = _make_orchestrator()
        result = ScrapeResult()
        scraper = _make_scraper("Silent District")
        scraper.scrape_with_retry.return_value = (MagicMock(), [], 1.0)

        # Simulate already having N-1 consecutive zeros in DB
        orch.db.get_consecutive_zero_runs.return_value = 2  # 2 + 1 current = 3

        from datetime import datetime as _real_dt
        with patch("web.services.scrape_orchestrator.AUTO_DISABLE_THRESHOLD", return_value=3), \
             patch("web.services.scrape_orchestrator.datetime") as mock_dt:
            mock_dt.utcnow.return_value = _real_dt(2026, 2, 15)
            mock_dt.side_effect = lambda *a, **kw: _real_dt(*a, **kw)
            orch._scrape_district(scraper, result)

        orch.db.set_district_active.assert_called_with("Silent District", False)
        assert "Silent District" in result.auto_disabled_districts

    def test_no_auto_disable_below_threshold(self):
        """Month pinned for the same reason as above — during May-July the EOY
        guard returns before the threshold check, making this pass vacuously."""
        orch = _make_orchestrator()
        result = ScrapeResult()
        scraper = _make_scraper("Quiet District")
        scraper.scrape_with_retry.return_value = (MagicMock(), [], 1.0)
        orch.db.get_consecutive_zero_runs.return_value = 0  # only 1st zero run

        from datetime import datetime as _real_dt
        with patch("web.services.scrape_orchestrator.AUTO_DISABLE_THRESHOLD", return_value=3), \
             patch("web.services.scrape_orchestrator.datetime") as mock_dt:
            mock_dt.utcnow.return_value = _real_dt(2026, 2, 15)
            mock_dt.side_effect = lambda *a, **kw: _real_dt(*a, **kw)
            orch._scrape_district(scraper, result)

        orch.db.set_district_active.assert_not_called()
        assert "Quiet District" not in result.auto_disabled_districts


# ---------------------------------------------------------------------------
# Successful scrape — new jobs counted correctly
# ---------------------------------------------------------------------------

class TestSuccessfulScrape:

    def test_new_jobs_no_error(self):
        """Successful (empty) scrape does not add to district_errors."""
        orch = _make_orchestrator()
        result = ScrapeResult()
        scraper = _make_scraper("Good District")
        scraper_obj = MagicMock()
        scraper_obj._redirected_url = None
        # Empty listings to avoid _categorize_jobs complexity
        scraper.scrape_with_retry.return_value = (scraper_obj, [], 2.0)

        orch._scrape_district(scraper, result)

        assert "Good District" not in result.district_errors

    def test_district_job_count_recorded(self):
        """_clean_title is stubbed because the real implementation lazily
        imports web.app (module-level DB init) — fine in full-suite order
        where an earlier test already imported it with mocks, but standalone
        the import raises "No database URL provided" and the district lands
        in district_errors instead of district_job_counts."""
        orch = _make_orchestrator()
        result = ScrapeResult()
        scraper = _make_scraper("Count District")
        listings = [_make_listing() for _ in range(3)]
        scraper_obj = MagicMock()
        scraper_obj._redirected_url = None
        scraper.scrape_with_retry.return_value = (scraper_obj, listings, 1.0)

        with patch("utils.text_match.matches_any_title", return_value="elementary"), \
             patch("utils.text_match.get_exclusion_reason", return_value=None), \
             patch.object(ScrapeOrchestrator, "_clean_title", side_effect=lambda t: t):
            orch._scrape_district(scraper, result)

        assert result.district_job_counts["Count District"] == 3

    def test_url_redirect_detected_and_saved(self):
        orch = _make_orchestrator()
        result = ScrapeResult()
        scraper = _make_scraper("Redirect District", url="https://old.example.com")
        scraper_obj = MagicMock()
        scraper_obj._redirected_url = "https://new.example.com"
        scraper.scrape_with_retry.return_value = (scraper_obj, [], 1.0)

        orch._scrape_district(scraper, result)

        orch.db.update_district_url.assert_called_with("Redirect District", "https://new.example.com")
        assert ("Redirect District", "https://old.example.com", "https://new.example.com") in result.url_updated_districts

    def test_url_redirect_not_saved_if_same_url(self):
        """If redirected URL equals original, no DB update."""
        orch = _make_orchestrator()
        result = ScrapeResult()
        scraper = _make_scraper("Same URL District", url="https://example.com")
        scraper_obj = MagicMock()
        scraper_obj._redirected_url = "https://example.com"  # same as original
        scraper.scrape_with_retry.return_value = (scraper_obj, [], 1.0)

        orch._scrape_district(scraper, result)

        orch.db.update_district_url.assert_not_called()
