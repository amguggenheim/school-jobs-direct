"""Tests for scraper hardening modules: scrape_anomaly, task_resumption, scrape_orchestrator.

Covers:
  - scrape_anomaly.py: anomaly detection, webhook alerting, listing validation
  - task_resumption.py: interrupted job resumption, mark-not-resumable
  - scrape_orchestrator.py: Phase 1/2 split, circuit breaker, thread-safe ScrapeResult

Run with: pytest tests/test_scraper_hardening.py -v
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Tuple
from unittest.mock import MagicMock, patch, PropertyMock

import pytest

from web.services.scrape_orchestrator import (
    DistrictScraper,
    _scraper_requires_browser,
    ScrapeOrchestrator,
    ScrapeResult,
)


# ---------------------------------------------------------------------------
# Shared helpers (same patterns as test_orchestrator_flow.py)
# ---------------------------------------------------------------------------

def _make_db():
    db = MagicMock()
    db.get_previous_scrape_counts.return_value = {}
    db.get_consecutive_zero_runs.return_value = 0
    db.get_7day_rolling_avg.return_value = 0
    db.log_scrape_run.return_value = None
    db.log_scrape_run_cur.return_value = None
    db.upsert_job_cur.return_value = False
    db.deactivate_missing_jobs.return_value = None
    db.update_district_url.return_value = None
    db.set_district_needs_repair.return_value = None
    db.get_interrupted_jobs.return_value = []
    db.get_districts_needing_repair.return_value = []
    db.get_all_district_base_delays.return_value = {}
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


_LISTING_COUNTER = 0

def _make_listing(title=None, url="https://example.com/job/1", location="Denver"):
    """Build a mock listing with title, url, location attributes."""
    global _LISTING_COUNTER
    lst = MagicMock()
    if title is None:
        _LISTING_COUNTER += 1
        lst.title = f"Job Title {_LISTING_COUNTER}"
    else:
        lst.title = title
    lst.url = url
    lst.location = location
    return lst


# ===========================================================================
# scrape_anomaly.py tests
# ===========================================================================

class TestCheckAnomaliesSuccess:
    """check_anomalies() returns 'success' when no anomalies are detected."""

    def test_returns_success_with_healthy_scrape(self):
        """Protects against: normal scrape runs being incorrectly flagged as anomalous,
        triggering false-alarm webhooks to Discord/Slack."""
        from web.services.scrape_anomaly import check_anomalies

        db = _make_db()
        db.get_consecutive_zero_runs.return_value = 0
        db.get_7day_rolling_avg.return_value = 50

        listings = [_make_listing() for _ in range(45)]  # within 10% of avg

        result = check_anomalies(db, "Denver", jobs_found=45, raw_listings=listings)

        assert result == "success"

    def test_returns_success_when_no_rolling_avg(self):
        """Protects against: new districts with no 7-day avg being flagged."""
        from web.services.scrape_anomaly import check_anomalies

        db = _make_db()
        db.get_consecutive_zero_runs.return_value = 0
        db.get_7day_rolling_avg.return_value = None

        result = check_anomalies(db, "New District", jobs_found=10, raw_listings=[_make_listing()])

        assert result == "success"


class TestCheckAnomaliesConsecutiveZeros:
    """check_anomalies() detects consecutive zero-job runs (silent failure)."""

    def test_three_consecutive_zeros_returns_anomaly(self):
        """Protects against: a scraper silently returning 0 jobs for multiple days
        without admin notification, leaving a district's job listings stale."""
        from web.services.scrape_anomaly import check_anomalies

        db = _make_db()
        db.get_consecutive_zero_runs.return_value = 2  # +1 for current = 3
        db.get_7day_rolling_avg.return_value = 0

        with patch("web.services.scrape_anomaly._fire_webhook") as mock_wh:
            result = check_anomalies(db, "Broken District", jobs_found=0, raw_listings=[])

        assert result == "anomaly"
        db.set_district_needs_repair.assert_called_once_with("Broken District", True)
        mock_wh.assert_called_once()

    def test_two_zeros_not_enough(self):
        """Protects against: premature circuit breaker activation after only 2 zero runs."""
        from web.services.scrape_anomaly import check_anomalies

        db = _make_db()
        db.get_consecutive_zero_runs.return_value = 1  # +1 for current = 2
        db.get_7day_rolling_avg.return_value = 0

        result = check_anomalies(db, "Flaky District", jobs_found=0, raw_listings=[])

        assert result == "success"
        db.set_district_needs_repair.assert_not_called()

    def test_nonzero_current_run_resets_count(self):
        """Protects against: a successful scrape (jobs_found > 0) still triggering
        the consecutive zero alert because the +1 logic fires incorrectly."""
        from web.services.scrape_anomaly import check_anomalies

        db = _make_db()
        db.get_consecutive_zero_runs.return_value = 2  # but current run has jobs
        db.get_7day_rolling_avg.return_value = 50

        listings = [_make_listing() for _ in range(40)]
        result = check_anomalies(db, "Recovering", jobs_found=40, raw_listings=listings)

        assert result == "success"
        db.set_district_needs_repair.assert_not_called()


class TestCheckAnomaliesRollingAvgDrop:
    """check_anomalies() detects >50% drop from 7-day rolling average."""

    def test_large_drop_returns_anomaly(self):
        """Protects against: a district going from 100 jobs to 10 without alerting
        admins, indicating a likely ATS change or scraper breakage.

        Rolling-avg drift is now digest-only — no real-time Slack webhook,
        but the event is recorded to the 24h ring buffer for the morning
        pulse and the run still returns 'anomaly'."""
        from web.services.scrape_anomaly import check_anomalies, get_recent_events

        db = _make_db()
        db.get_consecutive_zero_runs.return_value = 0
        db.get_7day_rolling_avg.return_value = 100

        listings = [_make_listing() for _ in range(10)]

        with patch("web.services.scrape_anomaly._fire_webhook") as mock_wh:
            result = check_anomalies(db, "Dropping", jobs_found=10, raw_listings=listings)

        assert result == "anomaly"
        mock_wh.assert_not_called()
        events = [e for e in get_recent_events() if e["district"] == "Dropping"]
        assert events, "rolling-avg drop should be recorded for daily digest"
        assert events[-1]["severity"] == "info"

    def test_small_drop_not_flagged(self):
        """Protects against: normal fluctuations (30% drop) triggering false alarms."""
        from web.services.scrape_anomaly import check_anomalies

        db = _make_db()
        db.get_consecutive_zero_runs.return_value = 0
        db.get_7day_rolling_avg.return_value = 100

        listings = [_make_listing() for _ in range(60)]  # 40% drop

        result = check_anomalies(db, "Normal", jobs_found=60, raw_listings=listings)

        assert result == "success"

    def test_low_avg_not_flagged(self):
        """Protects against: tiny districts (avg <= 2) triggering rolling avg alerts."""
        from web.services.scrape_anomaly import check_anomalies

        db = _make_db()
        db.get_consecutive_zero_runs.return_value = 0
        db.get_7day_rolling_avg.return_value = 2  # at threshold, not above

        listings = [_make_listing()]

        result = check_anomalies(db, "Tiny", jobs_found=1, raw_listings=listings)

        assert result == "success"


class TestCheckAnomaliesDegraded:
    """check_anomalies() returns 'degraded' when >20% of listings are malformed."""

    def test_high_malformed_rate_returns_degraded(self):
        """Protects against: scraped data with mostly broken listings (no title/url)
        being committed to DB, polluting the job board with blank entries."""
        from web.services.scrape_anomaly import check_anomalies

        db = _make_db()
        db.get_consecutive_zero_runs.return_value = 0
        db.get_7day_rolling_avg.return_value = 0

        # 3 out of 10 malformed = 30% > 20% threshold
        good = [_make_listing() for _ in range(7)]
        bad = [_make_listing(title="", url="") for _ in range(3)]
        listings = good + bad

        with patch("web.services.scrape_anomaly._fire_webhook") as mock_wh:
            result = check_anomalies(db, "Messy", jobs_found=10, raw_listings=listings)

        assert result == "degraded"
        mock_wh.assert_called_once()

    def test_low_malformed_rate_not_degraded(self):
        """Protects against: a single bad listing out of 100 triggering degraded status."""
        from web.services.scrape_anomaly import check_anomalies

        db = _make_db()
        db.get_consecutive_zero_runs.return_value = 0
        db.get_7day_rolling_avg.return_value = 0

        good = [_make_listing() for _ in range(99)]
        bad = [_make_listing(title="", url="")]
        listings = good + bad

        result = check_anomalies(db, "MostlyGood", jobs_found=100, raw_listings=listings)

        assert result == "success"


class TestValidateListings:
    """validate_listings() correctly counts malformed listings."""

    def test_counts_missing_title(self):
        """Protects against: listings with blank titles passing validation."""
        from web.services.scrape_anomaly import validate_listings

        listings = [
            _make_listing(title="", url="https://x.com"),
            _make_listing(title="Good Title", url="https://x.com"),
        ]
        assert validate_listings(listings) == 1

    def test_counts_missing_url(self):
        """Protects against: listings with blank URLs passing validation."""
        from web.services.scrape_anomaly import validate_listings

        listings = [
            _make_listing(title="Teacher", url=""),
            _make_listing(title="Principal", url="https://x.com"),
        ]
        assert validate_listings(listings) == 1

    def test_counts_both_missing(self):
        """A listing missing both title and URL counts as one malformed entry."""
        from web.services.scrape_anomaly import validate_listings

        listings = [_make_listing(title="", url="")]
        assert validate_listings(listings) == 1

    def test_whitespace_only_counts_as_missing(self):
        """Protects against: '   ' being treated as a valid title or URL."""
        from web.services.scrape_anomaly import validate_listings

        listings = [_make_listing(title="   ", url="   ")]
        assert validate_listings(listings) == 1

    def test_none_values_counted(self):
        """Protects against: None title/url raising AttributeError."""
        from web.services.scrape_anomaly import validate_listings

        listings = [_make_listing(title=None, url=None)]
        # title/url are set as attributes; getattr fallback handles None
        lst = MagicMock()
        lst.title = None
        lst.url = None
        assert validate_listings([lst]) == 1

    def test_all_valid_returns_zero(self):
        """Protects against: valid listings being incorrectly flagged."""
        from web.services.scrape_anomaly import validate_listings

        listings = [
            _make_listing(title="Teacher", url="https://a.com"),
            _make_listing(title="Principal", url="https://b.com"),
        ]
        assert validate_listings(listings) == 0

    def test_empty_list_returns_zero(self):
        """Protects against: empty list raising on iteration."""
        from web.services.scrape_anomaly import validate_listings

        assert validate_listings([]) == 0


class TestFireWebhook:
    """_fire_webhook() calls Discord and Slack when env vars are set."""

    def setup_method(self):
        """Reset webhook rate limiter before each test."""
        import web.services.scrape_anomaly as _mod
        _mod._last_webhook_time = 0.0
        _mod._suppressed_count = 0

    @patch("web.services.scrape_anomaly.DISCORD_WEBHOOK_URL", "https://discord.com/webhook")
    @patch("utils.slack.notify")
    @patch("web.services.scrape_anomaly._send_discord")
    def test_fires_both_when_env_set(self, mock_discord, mock_slack):
        """Protects against: webhook dispatch not calling both services when both
        env vars are configured."""
        from web.services.scrape_anomaly import _fire_webhook

        _fire_webhook(["Test alert 1", "Test alert 2"])

        mock_discord.assert_called_once()
        mock_slack.assert_called_once()
        # Check the message format
        msg = mock_discord.call_args[0][0]
        assert "Scraper Anomaly Alert" in msg
        assert "Test alert 1" in msg

    @patch("web.services.scrape_anomaly.DISCORD_WEBHOOK_URL", "")
    @patch("utils.slack.notify")
    @patch("web.services.scrape_anomaly._send_discord")
    def test_noop_when_env_empty(self, mock_discord, mock_slack):
        """Protects against: _fire_webhook crashing or attempting HTTP requests
        when no webhook URLs are configured."""
        from web.services.scrape_anomaly import _fire_webhook

        _fire_webhook(["Alert without webhook"])

        mock_discord.assert_not_called()
        # Slack notify is always called (it checks env internally)
        mock_slack.assert_called_once()

    @patch("web.services.scrape_anomaly.DISCORD_WEBHOOK_URL", "")
    @patch("utils.slack.notify")
    @patch("web.services.scrape_anomaly._send_discord")
    def test_noop_when_alerts_empty(self, mock_discord, mock_slack):
        """Protects against: empty alert list triggering webhook calls."""
        from web.services.scrape_anomaly import _fire_webhook

        _fire_webhook([])

        mock_discord.assert_not_called()
        mock_slack.assert_not_called()

    @patch("web.services.scrape_anomaly.DISCORD_WEBHOOK_URL", "https://discord.com/webhook")
    @patch("utils.slack.notify")
    @patch("web.services.scrape_anomaly._send_discord")
    def test_fires_only_discord_when_slack_empty(self, mock_discord, mock_slack):
        """Protects against: missing Slack URL causing Discord to also be skipped."""
        from web.services.scrape_anomaly import _fire_webhook

        _fire_webhook(["Alert"])

        mock_discord.assert_called_once()
        # Slack notify is always called (no-ops internally if no URL)
        mock_slack.assert_called_once()


# ===========================================================================
# task_resumption.py tests
# ===========================================================================

class TestResumeInterruptedTasksEmpty:
    """resume_interrupted_tasks() returns 0 when no interrupted jobs."""

    def test_no_interrupted_jobs_returns_zero(self):
        """Protects against: startup resumption logic crashing or returning
        non-zero when the DB has no interrupted jobs."""
        from web.services.task_resumption import resume_interrupted_tasks

        app_module = MagicMock()
        app_module.db.get_interrupted_jobs.return_value = []
        app_module.job_tracker = MagicMock()

        result = resume_interrupted_tasks(app_module)

        assert result == 0

    def test_db_exception_returns_zero(self):
        """Protects against: a DB failure during startup crashing the entire app
        instead of gracefully skipping resumption."""
        from web.services.task_resumption import resume_interrupted_tasks

        app_module = MagicMock()
        app_module.db.get_interrupted_jobs.side_effect = Exception("DB down")
        app_module.job_tracker = MagicMock()

        result = resume_interrupted_tasks(app_module)

        assert result == 0


class TestResumeExtractJobs:
    """resume_interrupted_tasks() resumes extract jobs when PDF exists on disk."""

    def test_extract_resumed_when_pdf_exists(self):
        """Protects against: extract jobs not being re-queued after deploy when
        the source PDF is still on disk, leaving salary data incomplete."""
        from web.services.task_resumption import resume_interrupted_tasks

        app_module = MagicMock()
        tracker = MagicMock()
        app_module.job_tracker = tracker
        tracker.get_ref.return_value = {}

        app_module.db.get_interrupted_jobs.return_value = [
            {
                "job_id": "ext-123",
                "job_type": "extract",
                "payload": {"source_file": "test.pdf", "pdf_key": "abc"},
            }
        ]

        with patch("web.services.task_resumption._resume_extract") as mock_resume:
            result = resume_interrupted_tasks(app_module)

        assert result == 1
        mock_resume.assert_called_once()

    def test_extract_not_resumable_when_pdf_gone(self):
        """Protects against: extract jobs being re-queued when the PDF has been
        cleaned up, leading to a file-not-found crash in Gemini extraction."""
        from web.services.task_resumption import _resume_extract

        tracker = MagicMock()
        tracker.get_ref.return_value = {}
        app_module = MagicMock()
        payload = {"source_file": "gone.pdf", "pdf_key": "xyz"}

        # Ensure the candidate path does not exist
        with patch("web.services.task_resumption.Path") as mock_path_cls:
            mock_file = MagicMock()
            mock_file.resolve.return_value.parent.parent.parent = Path("/fake")

            # Make all path constructions return non-existent paths
            mock_pdf_dir = MagicMock()
            mock_candidate = MagicMock()
            mock_candidate.exists.return_value = False
            mock_pdf_dir.__truediv__ = MagicMock(return_value=mock_candidate)
            mock_pdf_dir.iterdir.return_value = []

            # Chain: Path(__file__).resolve().parent.parent.parent / "data" / "wizard_pdfs"
            mock_path_cls.return_value.resolve.return_value.parent.parent.parent.__truediv__ = MagicMock(
                return_value=MagicMock(__truediv__=MagicMock(return_value=mock_pdf_dir))
            )

            with patch("web.services.task_resumption._mark_not_resumable") as mock_mark:
                _resume_extract(app_module, tracker, "ext-456", payload)

        mock_mark.assert_called_once()
        assert "no longer on disk" in mock_mark.call_args[0][3].lower()


class TestResumeArtemisJobs:
    """resume_interrupted_tasks() resumes artemis jobs with stored district name."""

    @patch("threading.Thread")
    def test_artemis_resumed_with_district(self, mock_thread):
        """Protects against: Artemis jobs not being re-queued after deploy, leaving
        a district's CBA hunt incomplete."""
        from web.services.task_resumption import _resume_artemis

        tracker = MagicMock()
        tracker.get_ref.return_value = {}
        app_module = MagicMock()
        payload = {"district": "Denver", "status": "running"}

        _resume_artemis(app_module, tracker, "art-789", payload)

        # Thread should be started
        mock_thread.assert_called_once()
        mock_thread.return_value.start.assert_called_once()

        # Payload should be updated
        assert payload["status"] == "running"
        assert payload["progress"] == "Resuming after deploy..."

    def test_artemis_not_resumable_without_district(self):
        """Protects against: an artemis job with missing district in payload being
        re-queued and crashing when it tries to load an empty district name."""
        from web.services.task_resumption import _resume_artemis

        tracker = MagicMock()
        app_module = MagicMock()
        payload = {"district": "", "status": "running"}

        with patch("web.services.task_resumption._mark_not_resumable") as mock_mark:
            _resume_artemis(app_module, tracker, "art-000", payload)

        mock_mark.assert_called_once()
        assert "no district" in mock_mark.call_args[0][3].lower()


class TestBulkJobsResumable:
    """resume_interrupted_tasks() resumes bulk dig/discover with remaining districts."""

    def test_dig_resumed_with_districts(self):
        """Bulk dig with district list in payload is resumed after deploy."""
        from web.services.task_resumption import resume_interrupted_tasks

        app_module = MagicMock()
        tracker = MagicMock()
        payload = {"districts": [{"district": "A"}, {"district": "B"}], "summary": {}, "log": []}
        tracker.get_ref.return_value = payload
        app_module.job_tracker = tracker

        app_module.db.get_interrupted_jobs.return_value = [
            {"job_id": "dig-001", "job_type": "dig", "payload": payload}
        ]

        result = resume_interrupted_tasks(app_module)
        assert result == 1

    def test_dig_not_resumable_without_districts(self):
        """Bulk dig without district list falls back to not-resumable."""
        from web.services.task_resumption import resume_interrupted_tasks

        app_module = MagicMock()
        tracker = MagicMock()
        app_module.job_tracker = tracker

        app_module.db.get_interrupted_jobs.return_value = [
            {"job_id": "dig-001", "job_type": "dig", "payload": {"log": []}}
        ]

        result = resume_interrupted_tasks(app_module)
        assert result == 0

    def test_bulk_discover_resumed_with_districts(self):
        """Bulk discover with district list is resumed after deploy."""
        from web.services.task_resumption import resume_interrupted_tasks

        app_module = MagicMock()
        tracker = MagicMock()
        payload = {"districts": ["X", "Y"], "results_by_district": {}, "log_lines": []}
        tracker.get_ref.return_value = payload
        app_module.job_tracker = tracker

        app_module.db.get_interrupted_jobs.return_value = [
            {"job_id": "disc-002", "job_type": "bulk-discover", "payload": payload}
        ]

        result = resume_interrupted_tasks(app_module)
        assert result == 1

    def test_bulk_discover_not_resumable_without_districts(self):
        """Bulk discover without district list falls back to not-resumable."""
        from web.services.task_resumption import resume_interrupted_tasks

        app_module = MagicMock()
        tracker = MagicMock()
        app_module.job_tracker = tracker

        app_module.db.get_interrupted_jobs.return_value = [
            {"job_id": "disc-002", "job_type": "bulk-discover", "payload": {}}
        ]

        result = resume_interrupted_tasks(app_module)
        assert result == 0


class TestMarkNotResumable:
    """_mark_not_resumable() sets status and error on the payload and tracker."""

    def test_sets_status_and_error(self):
        """Protects against: _mark_not_resumable not properly updating both the
        in-memory payload and the persistent tracker, causing stale job status."""
        from web.services.task_resumption import _mark_not_resumable

        tracker = MagicMock()
        payload = {"status": "running", "progress": "50%"}

        _mark_not_resumable(tracker, "job-123", payload, "PDF deleted")

        assert payload["status"] == "error"
        assert payload["error"] == "PDF deleted"
        tracker.update.assert_called_once_with("job-123", status="error", error="PDF deleted")
        tracker.flush.assert_called_once_with("job-123")


# ===========================================================================
# scrape_orchestrator.py tests (new behaviors)
# ===========================================================================

class TestScraperClassification:
    """Heavyweight classification is derived from BaseScraper.requires_browser."""

    def test_browser_scraper_is_heavyweight(self):
        """Protects against: BrowserScraper (Playwright) running in parallel pool, OOM."""
        assert _scraper_requires_browser("browser") is True

    def test_redrover_is_lightweight(self):
        """RedRover uses HTTP+RSC primary path — Playwright is fallback only."""
        assert _scraper_requires_browser("redrover") is False

    def test_oracle_hcm_is_lightweight(self):
        """Oracle HCM uses REST API only — should NOT be classified as heavyweight."""
        assert _scraper_requires_browser("oracle_hcm") is False

    def test_applitrack_is_lightweight(self):
        """Protects against: API scrapers being routed to sequential execution."""
        assert _scraper_requires_browser("applitrack") is False

    def test_unknown_scraper_is_lightweight(self):
        """Unknown scraper types default to lightweight (no browser requirement)."""
        assert _scraper_requires_browser("nonexistent_scraper") is False

    def test_district_scraper_is_heavyweight_property(self):
        """Protects against: is_heavyweight property not using requires_browser metadata."""
        config = {"name": "Test", "scraper": "browser", "url": "https://x.com"}
        ds = DistrictScraper(config, {}, _make_db(), {})
        assert ds.is_heavyweight is True

    def test_district_scraper_lightweight_not_heavyweight(self):
        """Protects against: lightweight scrapers being routed to sequential execution."""
        for scraper_type in ("applitrack", "workday", "edjoin", "oracle_hcm"):
            config = {"name": "Test", "scraper": scraper_type, "url": "https://x.com"}
            ds = DistrictScraper(config, {}, _make_db(), {})
            assert ds.is_heavyweight is False, f"{scraper_type} should not be heavyweight"


class TestCircuitBreaker:
    """Districts with needs_repair=True are skipped by the circuit breaker."""

    @patch("web.services.scrape_orchestrator.load_job_titles", return_value={})
    @patch("web.services.scrape_orchestrator.PlaywrightContext")
    @patch("web.services.scrape_orchestrator.time.sleep")
    def test_repair_districts_skipped(self, _sleep, mock_pw, _load):
        """Protects against: broken districts (marked needs_repair) being scraped
        repeatedly, wasting time and generating noise in logs/alerts."""
        db = _make_db()
        db.get_districts.return_value = [
            {"name": "Healthy", "url": "https://h.com", "scraper": "applitrack"},
            {"name": "Broken", "url": "https://b.com", "scraper": "applitrack"},
        ]
        db.get_districts_needing_repair.return_value = ["Broken"]
        orch = _make_orch(db)

        with patch.object(orch, "_scrape_district") as mock_inner:
            result = orch.run_scrape()

        # Only Healthy should be scraped, not Broken
        assert mock_inner.call_count == 1
        scraped_name = mock_inner.call_args[0][0].name
        assert scraped_name == "Healthy"

    @patch("web.services.scrape_orchestrator.load_job_titles", return_value={})
    @patch("web.services.scrape_orchestrator.PlaywrightContext")
    @patch("web.services.scrape_orchestrator.time.sleep")
    def test_circuit_breaker_db_failure_proceeds_with_all(self, _sleep, mock_pw, _load):
        """Protects against: a DB failure in get_districts_needing_repair causing
        the entire scrape to abort instead of proceeding with all districts."""
        db = _make_db()
        db.get_districts.return_value = [
            {"name": "A", "url": "https://a.com", "scraper": "applitrack"},
            {"name": "B", "url": "https://b.com", "scraper": "applitrack"},
        ]
        db.get_districts_needing_repair.side_effect = Exception("DB timeout")
        orch = _make_orch(db)

        with patch.object(orch, "_scrape_district") as mock_inner:
            result = orch.run_scrape()

        # Both districts should be scraped when circuit breaker check fails
        assert mock_inner.call_count == 2


class TestScrapeResultThreadSafety:
    """ScrapeResult._lock exists and is a threading.Lock."""

    def test_lock_exists(self):
        """Protects against: _lock being removed or renamed, breaking thread-safe
        mutations during parallel Phase 1 scraping."""
        result = ScrapeResult()
        assert hasattr(result, "_lock")
        assert isinstance(result._lock, type(threading.Lock()))

    def test_lock_is_acquirable(self):
        """Protects against: _lock being a non-functional placeholder."""
        result = ScrapeResult()
        acquired = result._lock.acquire(timeout=1)
        assert acquired
        result._lock.release()


class TestCategorizeJobsThreadSafety:
    """_categorize_jobs collects exclusions locally then merges under lock."""

    def test_exclusions_merged_under_lock(self):
        """Protects against: parallel threads appending to excluded_jobs without
        synchronization, causing list corruption or lost exclusion records."""
        orch = _make_orch()
        orch._clean_title = lambda t: t

        listing = _make_listing(title="Custodian")
        result = ScrapeResult()

        with patch("utils.text_match.get_exclusion_reason", return_value="!custodian"), \
             patch("utils.text_match.matches_any_title", return_value=None):
            matched = orch._categorize_jobs("Denver", [listing], {}, result)

        assert matched == []
        assert len(result.excluded_jobs) == 1
        assert result.excluded_jobs[0] == ("Custodian", "Denver", "!custodian")

    def test_mixed_exclusion_and_match(self):
        """Protects against: exclusion logic short-circuiting matched job processing."""
        orch = _make_orch()
        orch._clean_title = lambda t: t

        excluded_listing = _make_listing(title="Secretary")
        matched_listing = _make_listing(title="Teacher")
        result = ScrapeResult()

        def mock_exclusion(title, patterns, location):
            if "Secretary" in title:
                return "!secretary"
            return None

        with patch("utils.text_match.get_exclusion_reason", side_effect=mock_exclusion), \
             patch("utils.text_match.matches_any_title", return_value="elementary"), \
             patch("utils.text_match.matches_any_title_with_attribution",
                   return_value=("elementary", "primary teacher", "elementary")):
            matched = orch._categorize_jobs(
                "Denver", [excluded_listing, matched_listing], {}, result
            )

        assert len(matched) == 1
        assert matched[0].category == "elementary"
        assert len(result.excluded_jobs) == 1

    def test_concurrent_categorize_no_corruption(self):
        """Protects against: parallel _categorize_jobs calls corrupting the shared
        excluded_jobs list by writing without lock protection.

        Mocks are entered ONCE before spawning threads — `patch` mutates a module
        attribute, so per-thread `with patch()` blocks race each other's
        save/restore and can leave the global mocked for later tests.
        """
        orch = _make_orch()
        orch._clean_title = lambda t: t
        result = ScrapeResult()

        def run_categorize(district_name):
            listings = [_make_listing(title=f"Job-{district_name}-{i}") for i in range(50)]
            orch._categorize_jobs(district_name, listings, {}, result)

        with patch("utils.text_match.get_exclusion_reason", return_value="!excluded"), \
             patch("utils.text_match.matches_any_title", return_value=None):
            threads = [
                threading.Thread(target=run_categorize, args=(f"District-{i}",))
                for i in range(10)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        # 10 districts x 50 listings each = 500 total exclusions
        assert len(result.excluded_jobs) == 500


class TestPhase1Phase2Split:
    """run_scrape splits districts into lightweight (parallel) and heavyweight (sequential)."""

    @patch("web.services.scrape_orchestrator.load_job_titles", return_value={})
    @patch("web.services.scrape_orchestrator.PlaywrightContext")
    @patch("web.services.scrape_orchestrator.time.sleep")
    def test_mixed_districts_split_correctly(self, _sleep, mock_pw, _load):
        """Protects against: all districts being run sequentially (losing parallelism)
        or all in parallel (causing OOM with browser scrapers)."""
        db = _make_db()
        db.get_districts.return_value = [
            {"name": "API District", "url": "https://a.com", "scraper": "applitrack"},
            {"name": "Browser District", "url": "https://b.com", "scraper": "browser"},
            {"name": "Workday District", "url": "https://w.com", "scraper": "workday"},
        ]
        orch = _make_orch(db)

        scraped_names = []

        def track_scrape(ds, result):
            scraped_names.append(ds.name)

        with patch.object(orch, "_scrape_district", side_effect=track_scrape):
            orch.run_scrape()

        # All three districts should be scraped
        assert set(scraped_names) == {"API District", "Browser District", "Workday District"}

    @patch("web.services.scrape_orchestrator.load_job_titles", return_value={})
    @patch("web.services.scrape_orchestrator.PlaywrightContext")
    @patch("web.services.scrape_orchestrator.time.sleep")
    def test_only_lightweight_no_playwright(self, _sleep, mock_pw, _load):
        """Protects against: Playwright being launched when there are no heavyweight
        scrapers, wasting RAM on Render's free tier."""
        db = _make_db()
        db.get_districts.return_value = [
            {"name": "API Only", "url": "https://a.com", "scraper": "applitrack"},
        ]
        orch = _make_orch(db)

        with patch.object(orch, "_scrape_district"):
            orch.run_scrape()

        # PlaywrightContext should not have been entered (no heavyweight districts)
        # The __enter__ on the mock tells us if it was used as context manager
        # Since heavyweight list is empty, the `if heavyweight:` block is skipped
        mock_pw.return_value.__enter__.assert_not_called()
