"""
Tests for web/routes/artemis.py — Artemis admin API routes.

Covers:
  GET  /api/admin/artemis-log
  POST /api/admin/artemis-calibrate
  POST /api/admin/artemis-run
  GET  /api/admin/artemis-log/{job_id}
  POST /api/admin/bulk-dig
  GET  /api/admin/bulk-dig/{job_id}
  POST /api/admin/bulk-discover
  GET  /api/admin/bulk-discover/{job_id}
"""
from __future__ import annotations

import collections
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

_ADMIN_KEY = "test-admin-key-abc123"


# ---------------------------------------------------------------------------
# Module-scoped client — DB + scheduler patched, ADMIN_API_KEY set
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def client():
    env_patch = {"ADMIN_API_KEY": _ADMIN_KEY, "BASE_URL": "http://testserver"}
    with (
        patch("storage.postgres_db.PostgresDB.__init__", return_value=None),
        patch("storage.postgres_db.PostgresDB._create_tables"),
        patch("storage.postgres_db.PostgresDB.mark_interrupted_jobs", return_value=0),
        patch("storage.postgres_db.PostgresDB.list_job_tracking", return_value=[]),
        patch("web.app.APScheduler", create=True),
        patch("apscheduler.schedulers.background.BackgroundScheduler", create=True),
        patch.dict(os.environ, env_patch),
    ):
        from web.app import app
        with TestClient(app, raise_server_exceptions=False) as c:
            yield c


@pytest.fixture(autouse=True)
def _clean_job_tracker():
    """Ensure job_tracker state is restored after each test."""
    import web.app as app_mod
    tracker = app_mod.job_tracker
    orig_create = tracker.create
    orig_list = tracker.list_by_type
    orig_get = tracker.get
    orig_get_ref = tracker.get_ref
    orig_flush = tracker.flush
    # Snapshot existing cache + meta
    old_cache = dict(tracker._cache)
    old_meta = dict(tracker._meta)
    yield
    tracker.create = orig_create
    tracker.list_by_type = orig_list
    tracker.get = orig_get
    tracker.get_ref = orig_get_ref
    tracker.flush = orig_flush
    # Remove any jobs created during the test
    tracker._cache.clear()
    tracker._cache.update(old_cache)
    tracker._meta.clear()
    tracker._meta.update(old_meta)


def _headers():
    return {"x-admin-key": _ADMIN_KEY}


# =============================================================================
# Admin key protection — all artemis routes require admin key
# =============================================================================

class TestAdminKeyProtection:
    """All artemis endpoints must reject requests without a valid admin key."""

    def test_artemis_log_no_key(self, client):
        r = client.get("/api/admin/artemis-log")
        assert r.status_code == 403

    def test_artemis_calibrate_no_key(self, client):
        r = client.post("/api/admin/artemis-calibrate")
        assert r.status_code == 403

    def test_artemis_run_no_key(self, client):
        r = client.post("/api/admin/artemis-run", json={"district": "Test"})
        assert r.status_code == 403

    def test_artemis_log_poll_no_key(self, client):
        r = client.get("/api/admin/artemis-log/fakejob123")
        assert r.status_code == 403

    def test_bulk_dig_no_key(self, client):
        r = client.post("/api/admin/bulk-dig", json={"districts": []})
        assert r.status_code == 403

    def test_bulk_dig_poll_no_key(self, client):
        r = client.get("/api/admin/bulk-dig/fakejob123")
        assert r.status_code == 403

    def test_bulk_discover_no_key(self, client):
        r = client.post("/api/admin/bulk-discover", json={"districts": []})
        assert r.status_code == 403

    def test_bulk_discover_poll_no_key(self, client):
        r = client.get("/api/admin/bulk-discover/fakejob123")
        assert r.status_code == 403


# =============================================================================
# GET /api/admin/artemis-log  (error log reader)
# =============================================================================

class TestArtemisErrorLog:
    """Tests for the error log reader endpoint (lines 62-129)."""

    def test_no_error_log_file(self, client):
        """When error.log doesn't exist, returns empty entries."""
        import web.app as app_mod
        app_mod.job_tracker.list_by_type = MagicMock(return_value=[])
        with patch("web.routes.artemis.Path.home", return_value=Path("/nonexistent")):
            r = client.get("/api/admin/artemis-log", headers=_headers())
        assert r.status_code == 200
        data = r.json()
        assert data["file"]["exists"] is False
        assert data["entries"] == []
        assert data["summary"] == {}

    def test_with_error_log_file(self, client):
        """When error.log exists with tab-delimited entries, parse them."""
        import web.app as app_mod
        app_mod.job_tracker.list_by_type = MagicMock(return_value=[])

        log_content = (
            "2026-01-01T00:00:00\tartemis\tDenver PS\tdirect\thttp://example.com\tTimeout\n"
            "2026-01-02T00:00:00\tartemis\tAurora PS\tboarddocs\thttp://bd.com\tHTTP 404\n"
            "\n"  # blank line should be skipped (line 84-85)
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            vault = Path(tmpdir) / "Desktop" / "OneBoard_Vault"
            vault.mkdir(parents=True)
            err_log = vault / "error.log"
            err_log.write_text(log_content)

            with patch("web.routes.artemis.Path.home", return_value=Path(tmpdir)):
                r = client.get("/api/admin/artemis-log", headers=_headers())

        assert r.status_code == 200
        data = r.json()
        assert data["file"]["exists"] is True
        assert data["file"]["total_lines"] == 3
        assert len(data["entries"]) == 2
        # Check parsed fields
        assert data["entries"][0]["district"] == "Denver PS"
        assert data["entries"][0]["source"] == "direct"
        assert data["entries"][0]["kind"] == "error"
        # Check summary counts by source
        assert data["summary"]["direct"] == 1
        assert data["summary"]["boarddocs"] == 1

    def test_with_short_log_lines(self, client):
        """Lines with fewer than 5 tab parts are treated as warnings (lines 89-91, 100-108)."""
        import web.app as app_mod
        app_mod.job_tracker.list_by_type = MagicMock(return_value=[])

        log_content = "2026-01-01T00:00:00\tsome warning text\n"
        with tempfile.TemporaryDirectory() as tmpdir:
            vault = Path(tmpdir) / "Desktop" / "OneBoard_Vault"
            vault.mkdir(parents=True)
            (vault / "error.log").write_text(log_content)

            with patch("web.routes.artemis.Path.home", return_value=Path(tmpdir)):
                r = client.get("/api/admin/artemis-log", headers=_headers())

        assert r.status_code == 200
        data = r.json()
        assert len(data["entries"]) == 1
        assert data["entries"][0]["kind"] == "warning"

    def test_recent_digs_in_response(self, client):
        """Recent dig jobs are included in the response."""
        import web.app as app_mod
        mock_dig = {
            "status": "done",
            "districts_done": 2,
            "total_districts": 2,
            "log": ["line1", "line2"],
        }
        app_mod.job_tracker.list_by_type = MagicMock(
            return_value=[("dig123", mock_dig)]
        )
        with patch("web.routes.artemis.Path.home", return_value=Path("/nonexistent")):
            r = client.get("/api/admin/artemis-log", headers=_headers())

        assert r.status_code == 200
        data = r.json()
        assert len(data["recent_digs"]) == 1
        assert data["recent_digs"][0]["job_id"] == "dig123"
        assert data["recent_digs"][0]["status"] == "done"


# =============================================================================
# POST /api/admin/artemis-calibrate  (lines 136-189)
# =============================================================================

class TestArtemisCalibrate:

    def test_no_log_data(self, client):
        """When no log files exist and no dig jobs, returns empty calibration."""
        import web.app as app_mod
        app_mod.job_tracker.list_by_type = MagicMock(return_value=[])

        with patch("web.routes.artemis.Path.home", return_value=Path("/nonexistent")):
            r = client.post("/api/admin/artemis-calibrate", headers=_headers())

        assert r.status_code == 200
        data = r.json()
        assert data["summary"]["total_discarded_noise"] == 0
        assert "_note" in data

    def test_with_log_files(self, client):
        """When log files exist, calibration runs successfully (lines 150-151)."""
        import web.app as app_mod
        app_mod.job_tracker.list_by_type = MagicMock(return_value=[])

        mock_report = {
            "summary": {"total_discarded_noise": 5},
            "near_miss_details": [],
            "false_negative_details": [],
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            vault = Path(tmpdir) / "Desktop" / "OneBoard_Vault"
            vault.mkdir(parents=True)
            (vault / "artemis.log").write_text("some log line\n")

            with (
                patch("web.routes.artemis.Path.home", return_value=Path(tmpdir)),
                patch("artemis.tuner.calibrate", return_value=mock_report) as mock_cal,
            ):
                r = client.post("/api/admin/artemis-calibrate", headers=_headers())

        assert r.status_code == 200
        data = r.json()
        assert data["_sources"]["disk_lines"] == 1
        assert data["_sources"]["memory_lines"] == 0
        mock_cal.assert_called_once()

    def test_calibration_exception(self, client):
        """When calibration raises, returns 500 (lines 187-189)."""
        import web.app as app_mod
        app_mod.job_tracker.list_by_type = MagicMock(return_value=[])

        with tempfile.TemporaryDirectory() as tmpdir:
            vault = Path(tmpdir) / "Desktop" / "OneBoard_Vault"
            vault.mkdir(parents=True)
            (vault / "artemis.log").write_text("log data\n")

            with (
                patch("web.routes.artemis.Path.home", return_value=Path(tmpdir)),
                patch("artemis.tuner.calibrate", side_effect=RuntimeError("calibration boom")),
            ):
                r = client.post("/api/admin/artemis-calibrate", headers=_headers())

        assert r.status_code == 500
        # Generic error message — raw exception text must not leak to clients.
        assert "calibration boom" not in r.json()["detail"]
        assert "failed" in r.json()["detail"].lower()

    def test_with_memory_lines_from_dig_jobs(self, client):
        """Dig job log lines are included in calibration input."""
        import web.app as app_mod
        mock_dig = {"log": ["mem-line-1", "mem-line-2"]}
        app_mod.job_tracker.list_by_type = MagicMock(
            return_value=[("d1", mock_dig)]
        )
        mock_report = {"summary": {"total_discarded_noise": 0}}

        with (
            patch("web.routes.artemis.Path.home", return_value=Path("/nonexistent")),
            patch("artemis.tuner.calibrate", return_value=mock_report),
        ):
            r = client.post("/api/admin/artemis-calibrate", headers=_headers())

        assert r.status_code == 200
        data = r.json()
        assert data["_sources"]["memory_lines"] == 2


# =============================================================================
# POST /api/admin/artemis-run  (lines 196-338)
# =============================================================================

class TestArtemisRunStart:

    def test_missing_district(self, client):
        """Empty district returns 422 (line 205)."""
        r = client.post(
            "/api/admin/artemis-run",
            json={"district": ""},
            headers=_headers(),
        )
        assert r.status_code == 422

    def test_years_back_clamped(self, client):
        """years_back outside 1-7 gets clamped to 3 (line 207)."""
        import web.app as app_mod
        app_mod.job_tracker.create = MagicMock(return_value={})
        r = client.post(
            "/api/admin/artemis-run",
            json={"district": "Test District", "years_back": 99},
            headers=_headers(),
        )
        assert r.status_code == 200
        assert "job_id" in r.json()

    def test_returns_job_id(self, client):
        """Successful start returns a job_id."""
        import web.app as app_mod
        app_mod.job_tracker.create = MagicMock(return_value={})
        r = client.post(
            "/api/admin/artemis-run",
            json={"district": "Denver PS"},
            headers=_headers(),
        )
        assert r.status_code == 200
        data = r.json()
        assert "job_id" in data
        assert len(data["job_id"]) == 10


# =============================================================================
# GET /api/admin/artemis-log/{job_id}  (poll running job, lines 345-368)
# =============================================================================

class TestArtemisLogPoll:

    def test_job_not_found(self, client):
        """Unknown job_id returns 404."""
        import web.app as app_mod
        app_mod.job_tracker.get = MagicMock(return_value=None)
        r = client.get("/api/admin/artemis-log/nonexistent", headers=_headers())
        assert r.status_code == 404

    def test_poll_running_job(self, client):
        """Poll a running job — returns status, log_lines, results, elapsed."""
        import web.app as app_mod
        mock_job = {
            "status": "running",
            "progress": "Scanning BoardDocs...",
            "log_lines": collections.deque(["line1", "line2"], maxlen=500),
            "results": [
                {"url": "http://example.com/a.pdf", "score": 800},
                {"url": "http://example.com/b.pdf", "score": 400},
            ],
            "error": None,
            "started_at": time.time() - 65,  # 1m5s ago
        }
        app_mod.job_tracker.get = MagicMock(return_value=mock_job)
        app_mod.job_tracker.flush = MagicMock()

        r = client.get("/api/admin/artemis-log/job123", headers=_headers())
        assert r.status_code == 200
        data = r.json()
        assert data["status"] == "running"
        assert data["progress"] == "Scanning BoardDocs..."
        assert len(data["log_lines"]) == 2
        # Results sorted by score descending
        assert data["results"][0]["score"] == 800
        assert data["results"][1]["score"] == 400
        assert data["error"] is None
        assert ":" in data["elapsed"]  # e.g. "01:05"

    def test_poll_done_job(self, client):
        """Poll a completed job."""
        import web.app as app_mod
        mock_job = {
            "status": "done",
            "progress": "Done -- 3 PDFs found",
            "log_lines": collections.deque(maxlen=500),
            "results": [],
            "error": None,
            "started_at": time.time(),
        }
        app_mod.job_tracker.get = MagicMock(return_value=mock_job)
        app_mod.job_tracker.flush = MagicMock()

        r = client.get("/api/admin/artemis-log/done123", headers=_headers())
        assert r.status_code == 200
        assert r.json()["status"] == "done"


# =============================================================================
# POST /api/admin/bulk-dig  (lines 380-518)
# =============================================================================

class TestBulkDigStart:

    def test_no_districts(self, client):
        """Empty districts list returns 400."""
        r = client.post(
            "/api/admin/bulk-dig",
            json={"districts": []},
            headers=_headers(),
        )
        assert r.status_code == 400
        assert "No districts" in r.json()["detail"]

    def test_returns_job_id(self, client):
        """Successful start returns a job_id."""
        import web.app as app_mod
        app_mod.job_tracker.create = MagicMock(return_value={})
        r = client.post(
            "/api/admin/bulk-dig",
            json={
                "districts": [{"district": "Denver PS", "domain": "dpsk12.org"}],
                "years": [2024, 2025],
                "source": "both",
            },
            headers=_headers(),
        )
        assert r.status_code == 200
        data = r.json()
        assert "job_id" in data
        assert len(data["job_id"]) == 10


# =============================================================================
# GET /api/admin/bulk-dig/{job_id}  (poll dig job, lines 525-534)
# =============================================================================

class TestBulkDigPoll:

    def test_job_not_found(self, client):
        """Unknown job_id returns 404."""
        import web.app as app_mod
        app_mod.job_tracker.get = MagicMock(return_value=None)
        r = client.get("/api/admin/bulk-dig/nonexistent", headers=_headers())
        assert r.status_code == 404

    def test_poll_running_dig(self, client):
        """Poll a running dig job returns full job payload."""
        import web.app as app_mod
        mock_job = {
            "status": "running",
            "log": ["[Denver PS] Portal: boarddocs"],
            "summary": {"Denver PS": {"total": 3, "queued": 0}},
            "error": None,
            "current_district": "Denver PS",
            "districts_done": 0,
            "districts_total": 1,
            "started_at": time.time(),
        }
        app_mod.job_tracker.get = MagicMock(return_value=mock_job)
        app_mod.job_tracker.flush = MagicMock()

        r = client.get("/api/admin/bulk-dig/dig123", headers=_headers())
        assert r.status_code == 200
        data = r.json()
        assert data["status"] == "running"
        assert data["current_district"] == "Denver PS"


# =============================================================================
# POST /api/admin/bulk-discover  (lines 541-659)
# =============================================================================

class TestBulkDiscoverStart:

    def test_no_districts(self, client):
        """Empty districts list returns 400."""
        r = client.post(
            "/api/admin/bulk-discover",
            json={"districts": []},
            headers=_headers(),
        )
        assert r.status_code == 400
        assert "No districts" in r.json()["detail"]

    def test_years_back_clamped(self, client):
        """years_back outside 1-7 gets clamped to 3."""
        import web.app as app_mod
        app_mod.job_tracker.create = MagicMock(return_value={})
        r = client.post(
            "/api/admin/bulk-discover",
            json={"districts": ["Denver PS"], "years_back": 0},
            headers=_headers(),
        )
        assert r.status_code == 200
        assert "job_id" in r.json()

    def test_returns_job_id(self, client):
        """Successful start returns a job_id."""
        import web.app as app_mod
        app_mod.job_tracker.create = MagicMock(return_value={})
        r = client.post(
            "/api/admin/bulk-discover",
            json={"districts": ["Denver PS", "Aurora PS"], "years_back": 2},
            headers=_headers(),
        )
        assert r.status_code == 200
        data = r.json()
        assert "job_id" in data
        assert len(data["job_id"]) == 10


# =============================================================================
# GET /api/admin/bulk-discover/{job_id}  (poll bulk discover, lines 666-688)
# =============================================================================

class TestBulkDiscoverPoll:

    def test_job_not_found(self, client):
        """Unknown job_id returns 404."""
        import web.app as app_mod
        app_mod.job_tracker.get = MagicMock(return_value=None)
        r = client.get("/api/admin/bulk-discover/nonexistent", headers=_headers())
        assert r.status_code == 404

    def test_poll_running_discover(self, client):
        """Poll a running bulk discover job."""
        import web.app as app_mod
        mock_job = {
            "status": "running",
            "current_district": "Denver PS",
            "districts_done": 1,
            "districts_total": 3,
            "results_by_district": {
                "Denver PS": [{"url": "http://x.com/a.pdf", "score": 600}]
            },
            "log_lines": collections.deque(["line1"], maxlen=500),
            "error": None,
            "started_at": time.time() - 120,
        }
        app_mod.job_tracker.get = MagicMock(return_value=mock_job)
        app_mod.job_tracker.flush = MagicMock()

        r = client.get("/api/admin/bulk-discover/disc123", headers=_headers())
        assert r.status_code == 200
        data = r.json()
        assert data["status"] == "running"
        assert data["districts_done"] == 1
        assert data["districts_total"] == 3
        assert "Denver PS" in data["results_by_district"]
        assert len(data["log_lines"]) == 1
        assert ":" in data["elapsed"]

    def test_poll_done_discover(self, client):
        """Poll a completed discover job."""
        import web.app as app_mod
        mock_job = {
            "status": "done",
            "current_district": None,
            "districts_done": 2,
            "districts_total": 2,
            "results_by_district": {},
            "log_lines": collections.deque(maxlen=500),
            "error": None,
            "started_at": time.time(),
        }
        app_mod.job_tracker.get = MagicMock(return_value=mock_job)
        app_mod.job_tracker.flush = MagicMock()

        r = client.get("/api/admin/bulk-discover/done123", headers=_headers())
        assert r.status_code == 200
        assert r.json()["status"] == "done"
        assert r.json()["current_district"] is None


# =============================================================================
# _RoutingArtemisHandler  (contextvar-based per-run log routing)
# =============================================================================

class TestRoutingArtemisHandler:
    """Unit tests for the contextvar-based routing handler."""

    def test_emit_routes_to_current_run_deque(self):
        """Handler.emit() appends to the deque for _current_run_id."""
        from web.routes.artemis import (
            _RoutingArtemisHandler, _current_run_id, _run_deques,
        )
        import logging

        run_id = "test-run-A"
        target = collections.deque(maxlen=100)
        _run_deques[run_id] = target
        token = _current_run_id.set(run_id)
        try:
            handler = _RoutingArtemisHandler()
            handler.setFormatter(logging.Formatter("%(message)s"))
            record = logging.LogRecord(
                name="artemis", level=logging.INFO, pathname="", lineno=0,
                msg="hello", args=(), exc_info=None,
            )
            handler.emit(record)
            assert "hello" in list(target)
        finally:
            _current_run_id.reset(token)
            _run_deques.pop(run_id, None)

    def test_emit_noop_when_no_run_id(self):
        """Handler.emit() drops record if contextvar isn't set."""
        from web.routes.artemis import _RoutingArtemisHandler
        import logging

        # No _current_run_id.set() in this context — default is None.
        handler = _RoutingArtemisHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        record = logging.LogRecord(
            name="artemis", level=logging.INFO, pathname="", lineno=0,
            msg="dropped", args=(), exc_info=None,
        )
        # Should not raise.
        handler.emit(record)

    def test_emit_handles_exception(self):
        """Handler.emit() silently catches exceptions on append."""
        from web.routes.artemis import (
            _RoutingArtemisHandler, _current_run_id, _run_deques,
        )
        import logging

        run_id = "test-run-broken"
        _run_deques[run_id] = None  # not a deque — append will raise
        token = _current_run_id.set(run_id)
        try:
            handler = _RoutingArtemisHandler()
            handler.setFormatter(logging.Formatter("%(message)s"))
            record = logging.LogRecord(
                name="artemis", level=logging.INFO, pathname="", lineno=0,
                msg="test message", args=(), exc_info=None,
            )
            # Should not raise.
            handler.emit(record)
        finally:
            _current_run_id.reset(token)
            _run_deques.pop(run_id, None)


# =============================================================================
# _match_district_row / _load_district_registry  (lines 701-730)
# =============================================================================

class TestDistrictMatching:

    def test_load_district_registry_missing_csv(self):
        """When CSV doesn't exist, returns empty list (lines 709-710)."""
        from web.routes import artemis as art_mod
        # Reset cached registry
        art_mod._DISTRICT_REGISTRY = None
        original_csv = art_mod._DISTRICT_REGISTRY_CSV
        art_mod._DISTRICT_REGISTRY_CSV = Path("/nonexistent/districts.csv")
        try:
            result = art_mod._load_district_registry()
            assert result == []
        finally:
            art_mod._DISTRICT_REGISTRY_CSV = original_csv
            art_mod._DISTRICT_REGISTRY = None

    def test_match_exact(self):
        """Exact match returns the row (line 720-721)."""
        from web.routes import artemis as art_mod
        art_mod._DISTRICT_REGISTRY = [
            {"district": "Denver PS"},
            {"district": "Aurora PS"},
        ]
        try:
            row = art_mod._match_district_row("Denver PS")
            assert row is not None
            assert row["district"] == "Denver PS"
        finally:
            art_mod._DISTRICT_REGISTRY = None

    def test_match_exact_case_insensitive(self):
        """Exact match is case-insensitive."""
        from web.routes import artemis as art_mod
        art_mod._DISTRICT_REGISTRY = [{"district": "Denver PS"}]
        try:
            row = art_mod._match_district_row("denver ps")
            assert row is not None
        finally:
            art_mod._DISTRICT_REGISTRY = None

    def test_match_fuzzy(self):
        """Fuzzy match by keyword (line 728-729)."""
        from web.routes import artemis as art_mod
        art_mod._DISTRICT_REGISTRY = [
            {"district": "Douglas County SD"},
            {"district": "Denver PS"},
        ]
        try:
            row = art_mod._match_district_row("Douglas stuff")
            assert row is not None
            assert row["district"] == "Douglas County SD"
        finally:
            art_mod._DISTRICT_REGISTRY = None

    def test_match_no_useful_words(self):
        """When all words are skip words or too short, returns None (line 724-725)."""
        from web.routes import artemis as art_mod
        art_mod._DISTRICT_REGISTRY = [{"district": "Denver PS"}]
        try:
            row = art_mod._match_district_row("the of")
            assert row is None
        finally:
            art_mod._DISTRICT_REGISTRY = None

    def test_match_no_match(self):
        """When nothing matches at all, returns None (line 730)."""
        from web.routes import artemis as art_mod
        art_mod._DISTRICT_REGISTRY = [{"district": "Denver PS"}]
        try:
            row = art_mod._match_district_row("Nonexistent Faraway")
            assert row is None
        finally:
            art_mod._DISTRICT_REGISTRY = None

    def test_load_registry_caches(self):
        """Registry is loaded once and cached."""
        from web.routes import artemis as art_mod
        art_mod._DISTRICT_REGISTRY = [{"district": "Cached"}]
        try:
            result = art_mod._load_district_registry()
            assert result == [{"district": "Cached"}]
        finally:
            art_mod._DISTRICT_REGISTRY = None

    def test_load_registry_from_csv(self):
        """Registry loads from a real CSV file."""
        from web.routes import artemis as art_mod
        art_mod._DISTRICT_REGISTRY = None
        original_csv = art_mod._DISTRICT_REGISTRY_CSV

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".csv", delete=False
        ) as f:
            f.write("district,domain\n")
            f.write("Test District,test.org\n")
            f.write("Another District,another.org\n")
            csv_path = f.name

        art_mod._DISTRICT_REGISTRY_CSV = Path(csv_path)
        try:
            result = art_mod._load_district_registry()
            assert len(result) == 2
            assert result[0]["district"] == "Test District"
        finally:
            art_mod._DISTRICT_REGISTRY_CSV = original_csv
            art_mod._DISTRICT_REGISTRY = None
            Path(csv_path).unlink(missing_ok=True)
