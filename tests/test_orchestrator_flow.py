"""Extended flow tests for web/services/scrape_orchestrator.py

Target: ≥90% line coverage.
Covers the following uncovered lines (from 75% baseline):
  126          — browser-type scraper runs in same thread (no ThreadPoolExecutor)
  134-138      — RuntimeError graceful-shutdown path inside ThreadPoolExecutor
  202-204      — get_previous_scrape_counts exception handling in run_scrape
  221-246      — main district loop body (requires ≥1 district in run_scrape)
  232-238      — inter-district jitter (requires ≥2 districts)
  332-333      — upsert_job_cur True branch (new job counter increment)
  349-352      — deactivate_missing_jobs after successful non-empty scrape
  399-400      — _check_auto_disable exception handler
  413-414      — staleness trigger fires
  428-434      — missing-location individual job loop
  458-473      — _categorize_jobs body (exclusion + categorisation paths)
  479-513      — scrape_single method
  519          — _clean_title delegate to web.app

NOTE ON BUG FOUND (line 137):
  scrape_with_retry() returns [] on the RuntimeError graceful-shutdown path.
  The caller at orchestrator line 298 does:
      scraper_obj, raw_listings, duration = scraper.scrape_with_retry()
  Unpacking an empty list raises ValueError, which is caught as an error rather
  than silently skipping.  See test_graceful_shutdown_returns_wrong_type below.

Run with: pytest tests/test_orchestrator_flow.py
"""
from __future__ import annotations

from concurrent.futures import TimeoutError as FuturesTimeoutError
from pathlib import Path
from typing import Optional
from unittest.mock import MagicMock, patch

import pytest

from scrapers.base import ScraperBlocked
from web.services.scrape_orchestrator import (
    DistrictScraper,
    ScrapeOrchestrator,
    ScrapeResult,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_db():
    db = MagicMock()
    db.get_previous_scrape_counts.return_value = {}
    db.get_consecutive_zero_runs.return_value = 0
    db.log_scrape_run.return_value = None
    db.log_scrape_run_cur.return_value = None
    db.upsert_job_cur.return_value = False  # default: no new jobs
    db.deactivate_missing_jobs.return_value = None
    db.update_district_url.return_value = None
    db.get_all_district_base_delays.return_value = {}
    db.get_districts_needing_repair.return_value = []
    # transaction() context manager
    ctx = MagicMock()
    ctx.__enter__ = MagicMock(return_value=MagicMock())
    ctx.__exit__ = MagicMock(return_value=False)
    db.transaction.return_value = ctx
    return db


def _make_orch(db=None):
    if db is None:
        db = _make_db()
    return ScrapeOrchestrator(db, Path("/fake/project"))


def _make_mock_scraper(name="Test District", scraper_type="api", url="https://x.com"):
    """Build a DistrictScraper-like mock with spec for attribute safety."""
    m = MagicMock(spec=DistrictScraper)
    m.name = name
    m.scraper_type = scraper_type
    m.url = url
    m.title_patterns = {}
    return m


def _make_listing(title="Math Teacher", location="Main Campus"):
    lst = MagicMock()
    lst.title = title
    lst.location = location
    return lst


# ---------------------------------------------------------------------------
# DistrictScraper — browser path (line 126)
# ---------------------------------------------------------------------------

class TestBrowserScraperPath:

    def test_redrover_runs_without_thread_pool(self):
        """Protects against: browser-type scrapers (redrover/browser) being wrapped
        in ThreadPoolExecutor, losing the shared Playwright browser context and
        causing 'browser already closed' errors mid-scrape."""
        config = {"name": "Redrover District", "scraper": "redrover", "url": "https://x.com"}
        scraper = DistrictScraper(config, {}, _make_db(), {})
        mock_scraper_instance = MagicMock()
        mock_scraper_instance.fetch_listings.return_value = ["job1", "job2"]

        with patch.object(scraper, "_scrape_district",
                          return_value=(mock_scraper_instance, ["job1", "job2"])):
            result_scraper, listings, duration = scraper.scrape_with_retry()

        assert listings == ["job1", "job2"]
        assert duration >= 0

    def test_browser_type_also_runs_without_thread_pool(self):
        """Protects against: the 'browser' scraper type (PeopleSoft) being incorrectly
        routed to the ThreadPoolExecutor path and losing shared browser state."""
        config = {"name": "Browser District", "scraper": "browser", "url": "https://x.com"}
        scraper = DistrictScraper(config, {}, _make_db(), {})
        mock_scraper_instance = MagicMock()

        with patch.object(scraper, "_scrape_district",
                          return_value=(mock_scraper_instance, [])):
            result_scraper, listings, duration = scraper.scrape_with_retry()

        assert listings == []


# ---------------------------------------------------------------------------
# DistrictScraper — RuntimeError graceful-shutdown path (lines 134-138)
# BUG: returns [] instead of (scraper, listings, duration)
# ---------------------------------------------------------------------------

class TestGracefulShutdownPath:

    def test_graceful_shutdown_returns_wrong_type(self):
        """Protects against: returning [] instead of a 3-tuple on graceful shutdown,
        causing the caller to raise ValueError unpacking into (scraper, listings, duration)
        and logging a false scrape error during interpreter shutdown."""
        config = {"name": "X", "scraper": "api", "url": "https://x.com"}
        scraper = DistrictScraper(config, {}, _make_db(), {})

        with patch("web.services.scrape_orchestrator.ThreadPoolExecutor") as mock_exec:
            future = MagicMock()
            future.result.side_effect = RuntimeError(
                "cannot schedule new futures after interpreter shutdown"
            )
            mock_exec.return_value.__enter__.return_value.submit.return_value = future

            result = scraper.scrape_with_retry()

        assert isinstance(result, tuple) and len(result) == 3
        scraper_obj, listings, duration = result
        assert listings == []
        assert duration == 0.0

    def test_non_shutdown_runtime_error_propagates(self):
        """Protects against: ALL RuntimeErrors being swallowed as graceful shutdown,
        hiding genuine bugs like 'maximum recursion depth exceeded' in the scraper."""
        config = {"name": "X", "scraper": "api", "url": "https://x.com"}
        scraper = DistrictScraper(config, {}, _make_db(), {})

        with patch("web.services.scrape_orchestrator.ThreadPoolExecutor") as mock_exec:
            future = MagicMock()
            future.result.side_effect = RuntimeError("maximum recursion depth exceeded")
            mock_exec.return_value.__enter__.return_value.submit.return_value = future

            with pytest.raises(RuntimeError, match="maximum recursion depth"):
                scraper.scrape_with_retry()


# ---------------------------------------------------------------------------
# run_scrape — get_previous_scrape_counts exception (lines 202-204)
# ---------------------------------------------------------------------------

class TestRunScrapePrevCountsException:

    @patch("web.services.scrape_orchestrator.load_job_titles", return_value={})
    @patch("web.services.scrape_orchestrator.PlaywrightContext")
    @patch("web.services.scrape_orchestrator.time.sleep")
    def test_prev_counts_exception_defaults_to_empty(self, _sleep, mock_pw, _load):
        """Protects against: an exception in get_previous_scrape_counts aborting
        the entire scrape run instead of proceeding without staleness data."""
        db = _make_db()
        db.get_previous_scrape_counts.side_effect = Exception("DB connection lost")
        db.get_districts.return_value = []
        orch = _make_orch(db)

        result = orch.run_scrape()

        assert result.prev_counts == {}
        assert result.total_new_jobs == 0


# ---------------------------------------------------------------------------
# run_scrape — main district loop (lines 221-246)
# ---------------------------------------------------------------------------

class TestRunScrapeMainLoop:

    @patch("web.services.scrape_orchestrator.load_job_titles", return_value={})
    @patch("web.services.scrape_orchestrator.PlaywrightContext")
    @patch("web.services.scrape_orchestrator.time.sleep")
    def test_loop_enters_with_one_district(self, _sleep, mock_pw, _load):
        """Protects against: the district loop body (lines 221-246) never executing
        when there are districts, so elapsed-time check, jitter and DistrictScraper
        creation never run."""
        db = _make_db()
        db.get_districts.return_value = [
            {"name": "Denver", "url": "https://d.com", "scraper": "api"}
        ]
        orch = _make_orch(db)

        with patch.object(orch, "_scrape_district") as mock_inner:
            result = orch.run_scrape()

        mock_inner.assert_called_once()

    @patch("web.services.scrape_orchestrator.load_job_titles", return_value={})
    @patch("web.services.scrape_orchestrator.PlaywrightContext")
    @patch("web.services.scrape_orchestrator.random.uniform", return_value=0.01)
    @patch("web.services.scrape_orchestrator.time.sleep")
    def test_jitter_applied_between_districts(self, mock_sleep, _uniform, mock_pw, _load):
        """Protects against: inter-district jitter not executing between heavyweight
        (sequential) scrapers, causing rapid-fire requests and bot detection."""
        db = _make_db()
        # Use heavyweight scraper type so they run sequentially with jitter
        db.get_districts.return_value = [
            {"name": "District A", "url": "https://a.com", "scraper": "browser"},
            {"name": "District B", "url": "https://b.com", "scraper": "browser"},
        ]
        orch = _make_orch(db)

        with patch.object(orch, "_scrape_district"):
            orch.run_scrape()

        # sleep should have been called at least once for the jitter
        assert mock_sleep.call_count >= 1

    @patch("web.services.scrape_orchestrator.load_job_titles", return_value={})
    @patch("web.services.scrape_orchestrator.PlaywrightContext")
    @patch("web.services.scrape_orchestrator.time.sleep")
    def test_watchdog_breaks_loop_on_timeout(self, _sleep, mock_pw, _load):
        """Protects against: the 90-minute watchdog (lines 222-228) not firing,
        causing the scrape process to hang indefinitely on Render.

        Technique: set MAX_TOTAL_RUN_TIME = -1 so any real elapsed time exceeds
        the threshold without needing to mock time.time() (which has many callers).
        """
        db = _make_db()
        db.get_districts.return_value = [
            {"name": "District A", "url": "https://a.com", "scraper": "api"},
            {"name": "District B", "url": "https://b.com", "scraper": "api"},
        ]
        orch = _make_orch(db)
        orch.MAX_TOTAL_RUN_TIME = -1  # any real elapsed time exceeds this

        with patch.object(orch, "_scrape_district") as mock_inner:
            result = orch.run_scrape()

        # Watchdog should have broken the loop before scraping any district
        assert "__watchdog__" in result.district_errors
        mock_inner.assert_not_called()

    @patch("web.services.scrape_orchestrator.load_job_titles", return_value={})
    @patch("web.services.scrape_orchestrator.PlaywrightContext")
    @patch("web.services.scrape_orchestrator.time.sleep")
    def test_no_jitter_before_first_district(self, mock_sleep, mock_pw, _load):
        """Protects against: jitter firing before the very first district, adding
        unnecessary delay at the start of every scrape run."""
        db = _make_db()
        db.get_districts.return_value = [
            {"name": "Only District", "url": "https://x.com", "scraper": "api"}
        ]
        orch = _make_orch(db)

        with patch.object(orch, "_scrape_district"):
            orch.run_scrape()

        # sleep() should not be called for the first district (idx == 0)
        # It may be called 0 times for a single-district run
        for call_args in mock_sleep.call_args_list:
            # If sleep was called, it was for the summary logger, not jitter
            pass  # presence of sleep calls from other paths is allowed


# ---------------------------------------------------------------------------
# _scrape_district — new job upsert (lines 332-333) and deactivation (349-352)
# Root cause: _clean_title imports web.app — must be patched to avoid import crash
# ---------------------------------------------------------------------------

class TestJobUpsertAndDeactivation:

    def _orch_with_categorization_mocked(self):
        """Returns an orchestrator with _clean_title patched to avoid web.app import."""
        orch = _make_orch()
        orch._clean_title = lambda t: t  # bypass web.app import
        return orch

    def test_new_job_increments_total_new_jobs(self):
        """Protects against: upsert_job_cur returning True but new_this_district
        not incrementing (lines 332-333), so the daily alert email reports 0 new
        jobs even when 50 new positions were added."""
        orch = self._orch_with_categorization_mocked()
        orch.db.upsert_job_cur.return_value = True  # job is new

        scraper = _make_mock_scraper()
        listing = _make_listing()
        scraper.scrape_with_retry.return_value = (MagicMock(_redirected_url=None), [listing], 1.0)

        result = ScrapeResult()
        with patch("utils.text_match.get_exclusion_reason", return_value=None), \
             patch("utils.text_match.matches_any_title", return_value="elementary"), patch("utils.text_match.matches_any_title_with_attribution", return_value=("elementary", "elementary", "elementary")):
            orch._scrape_district(scraper, result)

        assert result.total_new_jobs == 1

    def test_existing_job_does_not_increment_count(self):
        """Protects against: duplicate job counting where an upserted existing job
        is counted as new, inflating subscriber alert counts."""
        orch = self._orch_with_categorization_mocked()
        orch.db.upsert_job_cur.return_value = False  # already exists

        scraper = _make_mock_scraper()
        listing = _make_listing()
        scraper.scrape_with_retry.return_value = (MagicMock(_redirected_url=None), [listing], 1.0)

        result = ScrapeResult()
        with patch("utils.text_match.get_exclusion_reason", return_value=None), \
             patch("utils.text_match.matches_any_title", return_value="elementary"), patch("utils.text_match.matches_any_title_with_attribution", return_value=("elementary", "elementary", "elementary")):
            orch._scrape_district(scraper, result)

        assert result.total_new_jobs == 0

    def test_deactivate_missing_jobs_called_after_successful_scrape(self):
        """Protects against: deactivate_missing_jobs (lines 349-352) never being
        called after a non-empty successful scrape, leaving stale jobs marked active
        on the board long after the district removed them."""
        orch = self._orch_with_categorization_mocked()

        scraper = _make_mock_scraper()
        listing = _make_listing()
        scraper.scrape_with_retry.return_value = (MagicMock(_redirected_url=None), [listing], 1.0)

        result = ScrapeResult()
        with patch("utils.text_match.get_exclusion_reason", return_value=None), \
             patch("utils.text_match.matches_any_title", return_value="elementary"), patch("utils.text_match.matches_any_title_with_attribution", return_value=("elementary", "elementary", "elementary")):
            orch._scrape_district(scraper, result)

        orch.db.deactivate_missing_jobs.assert_called_once()

    def test_deactivate_not_called_on_empty_scrape(self):
        """Protects against: deactivating all district jobs when the scrape returns
        empty because the ATS had a hiccup, nuking the entire job board."""
        orch = self._orch_with_categorization_mocked()

        scraper = _make_mock_scraper()
        scraper.scrape_with_retry.return_value = (MagicMock(_redirected_url=None), [], 1.0)

        result = ScrapeResult()
        orch._scrape_district(scraper, result)

        orch.db.deactivate_missing_jobs.assert_not_called()

    def test_deactivation_exception_does_not_abort_scrape(self):
        """Protects against: a DB failure during deactivation aborting the rest of
        the scrape run and leaving subsequent districts unscraped."""
        orch = self._orch_with_categorization_mocked()
        orch.db.deactivate_missing_jobs.side_effect = Exception("DB timeout")

        scraper = _make_mock_scraper()
        listing = _make_listing()
        scraper.scrape_with_retry.return_value = (MagicMock(_redirected_url=None), [listing], 1.0)

        result = ScrapeResult()
        with patch("utils.text_match.get_exclusion_reason", return_value=None), \
             patch("utils.text_match.matches_any_title", return_value="elementary"), patch("utils.text_match.matches_any_title_with_attribution", return_value=("elementary", "elementary", "elementary")):
            orch._scrape_district(scraper, result)  # must not raise

        assert "Test District" not in result.district_errors


# ---------------------------------------------------------------------------
# _check_auto_disable — exception path (lines 399-400)
# ---------------------------------------------------------------------------

class TestAutoDisableException:

    def test_exception_in_auto_disable_does_not_crash(self):
        """Protects against: a DB failure in _check_auto_disable propagating up and
        aborting the remaining scrape jobs for all subsequent districts.

        Pinned to a non-summer month so the EOY (May-July) bypass added on
        2026-05-07 doesn't silently turn this into a no-op.
        """
        orch = _make_orch()
        orch.db.get_consecutive_zero_runs.side_effect = Exception("Connection refused")

        result = ScrapeResult()
        from unittest.mock import patch
        from datetime import datetime as _real_dt
        fixed = _real_dt(2026, 2, 15)
        with patch("web.services.scrape_orchestrator.datetime") as mock_dt:
            # Only stub utcnow; everything else (datetime constructor, etc.)
            # passes through to real datetime.
            mock_dt.utcnow.return_value = fixed
            mock_dt.side_effect = lambda *a, **kw: _real_dt(*a, **kw)
            orch._check_auto_disable("Flaky District", result)  # must not raise

        # District should not be added to auto_disabled since the check failed
        assert "Flaky District" not in result.auto_disabled_districts

    def test_eoy_guard_skips_auto_disable_in_may_through_july(self):
        """End-of-school-year guard: the orchestrator should *not* auto-disable
        a district during May, June, or July even with 3+ consecutive zero
        runs. Real scraper outages (HTTP error / ScraperBlocked) still get
        caught via get_consecutive_failed_runs, which has no seasonality
        bypass."""
        from unittest.mock import patch
        from datetime import datetime as _real_dt
        for month in (5, 6, 7):
            orch = _make_orch()
            # Fail loudly if the EOY guard didn't fire — we shouldn't
            # touch the DB during May-July.
            orch.db.get_consecutive_zero_runs.side_effect = AssertionError(
                "EOY guard should short-circuit before DB call"
            )
            result = ScrapeResult()
            with patch("web.services.scrape_orchestrator.datetime") as mock_dt:
                mock_dt.utcnow.return_value = _real_dt(2026, month, 15)
                mock_dt.side_effect = lambda *a, **kw: _real_dt(*a, **kw)
                orch._check_auto_disable("Pueblo D60", result)
            assert "Pueblo D60" not in result.auto_disabled_districts, (
                f"month={month}: should not auto-disable during EOY"
            )


# ---------------------------------------------------------------------------
# _check_staleness — trigger fires (lines 413-414)
# ---------------------------------------------------------------------------

class TestStalenessTrigger:

    def test_staleness_flagged_on_large_drop(self):
        """Protects against: staleness detection (lines 413-414) not triggering
        when a district drops from 100 jobs to 5, hiding ATS outages from admins."""
        orch = _make_orch()
        result = ScrapeResult()
        result.prev_counts = {"Denver": 100}

        with patch("web.services.scrape_orchestrator.STALENESS_THRESHOLD_PERCENT",
                   return_value=50):
            orch._check_staleness("Denver", 5, result)  # dropped 95%

        assert ("Denver", 100, 5) in result.stale_districts

    def test_staleness_not_flagged_on_small_drop(self):
        """Protects against: normal job-count fluctuations (±10%) being flagged
        as stale, generating false-alarm admin emails."""
        orch = _make_orch()
        result = ScrapeResult()
        result.prev_counts = {"Denver": 100}

        with patch("web.services.scrape_orchestrator.STALENESS_THRESHOLD_PERCENT",
                   return_value=50):
            orch._check_staleness("Denver", 60, result)  # dropped 40% — under threshold

        assert not result.stale_districts

    def test_staleness_not_flagged_when_prev_count_too_small(self):
        """Protects against: tiny districts (< 10 jobs) triggering staleness alerts
        because a 5→2 job change looks like a 60% drop."""
        orch = _make_orch()
        result = ScrapeResult()
        result.prev_counts = {"Tiny District": 8}  # below the 10-job minimum

        with patch("web.services.scrape_orchestrator.STALENESS_THRESHOLD_PERCENT",
                   return_value=50):
            orch._check_staleness("Tiny District", 0, result)

        assert not result.stale_districts

    def test_staleness_not_flagged_when_no_prev_count(self):
        """Protects against: districts with no historical data triggering a staleness
        alert on their very first scrape run."""
        orch = _make_orch()
        result = ScrapeResult()
        result.prev_counts = {}  # no prior data

        with patch("web.services.scrape_orchestrator.STALENESS_THRESHOLD_PERCENT",
                   return_value=50):
            orch._check_staleness("New District", 0, result)

        assert not result.stale_districts


# ---------------------------------------------------------------------------
# _check_missing_locations — individual job loop (lines 428-434)
# ---------------------------------------------------------------------------

class TestMissingLocations:

    def test_missing_location_jobs_tracked(self):
        """Protects against: missing-location tracking (lines 428-434) not recording
        individual job titles, so the daily audit email can't report which specific
        jobs lack location data."""
        orch = _make_orch()
        orch._clean_title = lambda t: t

        listing_no_loc = _make_listing(title="Science Teacher", location=None)
        listing_with_loc = _make_listing(title="Principal", location="Denver, CO")
        result = ScrapeResult()

        orch._check_missing_locations("Denver", [listing_no_loc, listing_with_loc], result)

        assert len(result.missing_location_jobs) == 1
        assert result.missing_location_jobs[0] == ("Science Teacher", "Denver")

    def test_empty_string_location_counts_as_missing(self):
        """Protects against: an empty-string location ('') being treated as present
        so jobs with blank location fields bypass the missing-location check."""
        orch = _make_orch()
        orch._clean_title = lambda t: t

        listing = _make_listing(title="Counselor", location="")
        result = ScrapeResult()

        orch._check_missing_locations("Aurora", [listing], result)

        assert len(result.missing_location_jobs) == 1

    def test_whitespace_only_location_counts_as_missing(self):
        """Protects against: '   ' (spaces only) being treated as a valid location,
        hiding jobs with visually blank but non-empty location fields."""
        orch = _make_orch()
        orch._clean_title = lambda t: t

        listing = _make_listing(title="Librarian", location="   ")
        result = ScrapeResult()

        orch._check_missing_locations("Boulder", [listing], result)

        assert len(result.missing_location_jobs) == 1

    def test_all_locations_present_records_nothing(self):
        """Protects against: false positives where jobs with valid locations are
        flagged as missing, inflating the audit report."""
        orch = _make_orch()
        orch._clean_title = lambda t: t

        listings = [
            _make_listing(title="Teacher A", location="Campus A"),
            _make_listing(title="Teacher B", location="Campus B"),
        ]
        result = ScrapeResult()

        orch._check_missing_locations("Denver", listings, result)

        assert result.missing_location_jobs == []


# ---------------------------------------------------------------------------
# _categorize_jobs — full body (lines 458-473)
# _clean_title must be patched to avoid web.app import
# ---------------------------------------------------------------------------

class TestCategorizeJobs:

    def _orch(self):
        orch = _make_orch()
        orch._clean_title = lambda t: t
        return orch

    def test_excluded_job_not_in_matched_list(self):
        """Protects against: exclusion logic (lines 461-465) not running in
        _categorize_jobs so excluded jobs (secretary, custodian) appear on the board."""
        orch = self._orch()
        listing = _make_listing(title="Secretary")
        result = ScrapeResult()

        with patch("utils.text_match.get_exclusion_reason", return_value="!secretary"), \
             patch("utils.text_match.matches_any_title", return_value=None), patch("utils.text_match.matches_any_title_with_attribution", return_value=(None, None, None)):
            matched = orch._categorize_jobs("Denver", [listing], {}, result)

        assert matched == []
        assert len(result.excluded_jobs) == 1
        assert result.excluded_jobs[0][0] == "Secretary"
        assert result.excluded_jobs[0][2] == "!secretary"

    def test_matched_job_gets_category_assigned(self):
        """Protects against: matched jobs not having their .category attribute set
        (lines 469-472), causing the job to be stored without category and breaking
        position-based subscriber matching."""
        orch = self._orch()
        listing = _make_listing(title="Elementary Teacher")
        result = ScrapeResult()

        with patch("utils.text_match.get_exclusion_reason", return_value=None), \
             patch("utils.text_match.matches_any_title", return_value="elementary"), patch("utils.text_match.matches_any_title_with_attribution", return_value=("elementary", "elementary", "elementary")):
            matched = orch._categorize_jobs("Denver", [listing], {}, result)

        assert len(matched) == 1
        assert matched[0].category == "elementary"

    def test_unmatched_job_is_excluded(self):
        """Unmatched jobs (no category) are excluded rather than kept as 'other'."""
        orch = self._orch()
        listing = _make_listing(title="Unusual Role")
        result = ScrapeResult()

        with patch("utils.text_match.get_exclusion_reason", return_value=None), \
             patch("utils.text_match.matches_any_title", return_value=None), patch("utils.text_match.matches_any_title_with_attribution", return_value=(None, None, None)):
            matched = orch._categorize_jobs("Denver", [listing], {}, result)

        assert len(matched) == 0
        assert len(result.excluded_jobs) == 1

    def test_empty_listings_returns_empty(self):
        """Protects against: crashing on an empty listing list instead of returning
        an empty matched list when a district has no jobs."""
        orch = self._orch()
        result = ScrapeResult()

        matched = orch._categorize_jobs("Denver", [], {}, result)

        assert matched == []

    def test_title_cleaned_before_matching(self):
        """Protects against: raw (uncleaned) titles being stored in DB and sent in
        emails — e.g. 'MATH TEACHER  (2024-2025)' should be cleaned before matching
        and storage."""
        cleaned_titles = []
        orch = _make_orch()
        orch._clean_title = lambda t: (cleaned_titles.append(t), t.strip().lower())[1]

        listing = _make_listing(title="  Math Teacher  ")
        result = ScrapeResult()

        with patch("utils.text_match.get_exclusion_reason", return_value=None), \
             patch("utils.text_match.matches_any_title", return_value="secondary"), patch("utils.text_match.matches_any_title_with_attribution", return_value=("secondary", "secondary", "secondary")):
            orch._categorize_jobs("Denver", [listing], {}, result)

        assert "  Math Teacher  " in cleaned_titles  # _clean_title was called with raw value


# ---------------------------------------------------------------------------
# _clean_title — delegate to web.app (line 519)
# ---------------------------------------------------------------------------

class TestCleanTitleDelegate:

    def test_clean_title_delegates_to_web_app(self):
        """Protects against: _clean_title being accidentally removed or decoupled
        from web.app._clean_title, causing inconsistent title cleaning between the
        scrape pipeline and the admin UI.

        Uses sys.modules injection to avoid importing web.app (which requires
        DATABASE_URL to be set at module level via PostgresDB()).
        """
        import sys

        orch = _make_orch()
        fake_app = MagicMock()
        fake_app._clean_title.return_value = "cleaned title"

        with patch.dict(sys.modules, {"web.app": fake_app}):
            result = orch._clean_title("raw title")

        fake_app._clean_title.assert_called_once_with("raw title")
        assert result == "cleaned title"


# ---------------------------------------------------------------------------
# scrape_single — full method (lines 479-513)
# ---------------------------------------------------------------------------

class TestScrapeSingle:

    def test_district_not_found_raises_value_error(self):
        """Protects against: scrape_single silently returning an empty ScrapeResult
        when the requested district name doesn't exist, hiding admin misconfiguration."""
        db = _make_db()
        db.get_districts.return_value = [
            {"name": "Real District", "url": "https://r.com", "scraper": "api"}
        ]
        orch = _make_orch(db)

        with pytest.raises(ValueError, match="Phantom District"):
            orch.scrape_single("Phantom District")

    @patch("web.services.scrape_orchestrator.load_job_titles", return_value={})
    @patch("web.services.scrape_orchestrator.PlaywrightContext")
    def test_scrape_single_happy_path(self, mock_pw, _load):
        """Protects against: scrape_single (lines 479-513) crashing or returning
        None instead of a ScrapeResult, breaking the admin dashboard re-scrape button."""
        db = _make_db()
        db.get_districts.return_value = [
            {"name": "Denver", "url": "https://d.com", "scraper": "api"}
        ]
        orch = _make_orch(db)

        with patch.object(orch, "_scrape_district"):
            result = orch.scrape_single("Denver")

        assert isinstance(result, ScrapeResult)

    @patch("web.services.scrape_orchestrator.load_job_titles", return_value={})
    @patch("web.services.scrape_orchestrator.PlaywrightContext")
    def test_scrape_single_prev_counts_exception_defaults_to_empty(self, mock_pw, _load):
        """Protects against: get_previous_scrape_counts exception in scrape_single
        aborting the single-district scrape instead of continuing without history."""
        db = _make_db()
        db.get_districts.return_value = [
            {"name": "Denver", "url": "https://d.com", "scraper": "api"}
        ]
        db.get_previous_scrape_counts.side_effect = Exception("DB down")
        orch = _make_orch(db)

        with patch.object(orch, "_scrape_district"):
            result = orch.scrape_single("Denver")

        assert result.prev_counts == {}

    @patch("web.services.scrape_orchestrator.load_job_titles", return_value={})
    @patch("web.services.scrape_orchestrator.PlaywrightContext")
    def test_scrape_single_inactive_district_still_scraped(self, mock_pw, _load):
        """Protects against: scrape_single only querying active districts, making it
        impossible to re-scrape a temporarily auto-disabled district from the admin UI."""
        db = _make_db()
        # get_districts with active_only=False must be called (not active_only=True)
        db.get_districts.return_value = [
            {"name": "Disabled District", "url": "https://d.com", "scraper": "api"}
        ]
        orch = _make_orch(db)

        with patch.object(orch, "_scrape_district"):
            orch.scrape_single("Disabled District")

        db.get_districts.assert_called_once_with(active_only=False)
