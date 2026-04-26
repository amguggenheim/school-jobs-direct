"""
Tests for web/routes/scrape_audit.py — scrape audit admin API routes.

Covers all endpoints:
  - GET  /api/admin/scrape-health
  - GET  /api/admin/scrape-audit
  - GET  /api/admin/scrape-status
  - POST /api/admin/trigger-scrape
  - POST /api/admin/rescrape
  - GET  /api/admin/rescrape/{job_id}
  - POST /api/admin/dismiss-stale
  - POST /api/admin/dismiss-zero
  - POST /api/admin/enable-district
  - POST /api/admin/clear-repair
  - GET  /api/admin/scraper-health
"""
from __future__ import annotations

import os
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

_ADMIN_KEY = "test-admin-key-scrape-audit"


# ---------------------------------------------------------------------------
# Helper: build a fake ScrapeResult
# ---------------------------------------------------------------------------
def _make_scrape_result(**overrides):
    r = MagicMock()
    r.total_new_jobs = overrides.get("total_new_jobs", 5)
    r.excluded_jobs = overrides.get("excluded_jobs", [("Sub Teacher", "D1", "excluded")])
    r.missing_location_jobs = overrides.get("missing_location_jobs", [("Teacher", "D1")])
    r.zero_job_districts = overrides.get("zero_job_districts", ["EmptySD"])
    r.stale_districts = overrides.get("stale_districts", [("StaleSD", 10, 5)])
    r.auto_disabled_districts = overrides.get("auto_disabled_districts", [])
    r.url_updated_districts = overrides.get("url_updated_districts", [])
    r.district_job_counts = overrides.get("district_job_counts", {"TestSD": 10, "StaleSD": 5})
    r.district_scrapers = overrides.get("district_scrapers", {"TestSD": "applitrack", "StaleSD": "generic"})
    r.prev_counts = overrides.get("prev_counts", {"TestSD": 8, "StaleSD": 10})
    r.district_errors = overrides.get("district_errors", {})
    return r


# ---------------------------------------------------------------------------
# Module-scoped client fixture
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


def _headers():
    return {"x-admin-key": _ADMIN_KEY}


# =============================================================================
# Auth: all endpoints reject missing/wrong admin key
# =============================================================================
class TestAdminKeyRequired:
    @pytest.mark.parametrize("method,path", [
        ("get", "/api/admin/scrape-health"),
        ("get", "/api/admin/scrape-audit"),
        ("get", "/api/admin/scrape-status"),
        ("post", "/api/admin/trigger-scrape"),
        ("post", "/api/admin/rescrape?district=Test"),
        ("get", "/api/admin/rescrape/fake123"),
        ("post", "/api/admin/dismiss-stale"),
        ("post", "/api/admin/dismiss-zero"),
        ("post", "/api/admin/enable-district?district=Test"),
        ("post", "/api/admin/clear-repair"),
        ("get", "/api/admin/scraper-health"),
    ])
    def test_rejects_no_key(self, client, method, path):
        r = getattr(client, method)(path)
        assert r.status_code == 403

    @pytest.mark.parametrize("method,path", [
        ("get", "/api/admin/scrape-health"),
        ("post", "/api/admin/trigger-scrape"),
    ])
    def test_rejects_wrong_key(self, client, method, path):
        r = getattr(client, method)(path, headers={"x-admin-key": "wrong-key"})
        assert r.status_code == 403


# =============================================================================
# GET /api/admin/scrape-health
# =============================================================================
class TestScrapeHealth:
    def test_no_data(self, client):
        import web.app as app_mod
        orig = app_mod._last_scrape_result
        app_mod._last_scrape_result = None
        try:
            r = client.get("/api/admin/scrape-health", headers=_headers())
            assert r.status_code == 200
            data = r.json()
            assert data["status"] == "no_data"
            assert data["timestamp"] is None
        finally:
            app_mod._last_scrape_result = orig

    def test_healthy(self, client):
        import web.app as app_mod
        result = _make_scrape_result(auto_disabled_districts=[], stale_districts=[], zero_job_districts=[])
        orig_result = app_mod._last_scrape_result
        orig_ts = app_mod._last_scrape_timestamp
        app_mod._last_scrape_result = result
        app_mod._last_scrape_timestamp = "2026-01-01T00:00:00"
        try:
            r = client.get("/api/admin/scrape-health", headers=_headers())
            assert r.status_code == 200
            data = r.json()
            assert data["status"] == "healthy"
            assert data["counts"]["auto_disabled"] == 0
        finally:
            app_mod._last_scrape_result = orig_result
            app_mod._last_scrape_timestamp = orig_ts

    def test_critical_when_auto_disabled(self, client):
        import web.app as app_mod
        result = _make_scrape_result(auto_disabled_districts=["BadSD"])
        orig = app_mod._last_scrape_result
        app_mod._last_scrape_result = result
        try:
            r = client.get("/api/admin/scrape-health", headers=_headers())
            data = r.json()
            assert data["status"] == "critical"
            assert data["counts"]["auto_disabled"] == 1
        finally:
            app_mod._last_scrape_result = orig

    def test_issues_when_stale(self, client):
        import web.app as app_mod
        result = _make_scrape_result(auto_disabled_districts=[], stale_districts=[("X", 5, 2)])
        orig = app_mod._last_scrape_result
        app_mod._last_scrape_result = result
        try:
            r = client.get("/api/admin/scrape-health", headers=_headers())
            data = r.json()
            assert data["status"] == "issues"
        finally:
            app_mod._last_scrape_result = orig


# =============================================================================
# GET /api/admin/scrape-audit
# =============================================================================
class TestScrapeAudit:
    def test_no_data(self, client):
        import web.app as app_mod
        orig = app_mod._last_scrape_result
        app_mod._last_scrape_result = None
        try:
            r = client.get("/api/admin/scrape-audit", headers=_headers())
            assert r.status_code == 200
            data = r.json()
            assert data["status"] == "no_data"
        finally:
            app_mod._last_scrape_result = orig

    def test_full_audit_data(self, client):
        import web.app as app_mod
        result = _make_scrape_result()
        orig = app_mod._last_scrape_result
        orig_ts = app_mod._last_scrape_timestamp
        app_mod._last_scrape_result = result
        app_mod._last_scrape_timestamp = "2026-01-01T00:00:00"

        mock_db = MagicMock()
        mock_db.count_subscribers.return_value = 42
        mock_db.count_jobs_since.return_value = 100
        mock_db.get_last_scrape_time.return_value = datetime(2026, 1, 1, tzinfo=timezone.utc)
        mock_db.get_district_intelligence.return_value = {}
        orig_db = app_mod.db
        app_mod.db = mock_db
        try:
            r = client.get("/api/admin/scrape-audit", headers=_headers())
            assert r.status_code == 200
            data = r.json()
            assert data["status"] == "ok"
            assert data["summary"]["new_jobs"] == 5
            assert data["db"]["total_subscribers"] == 42
            assert data["db"]["total_active_jobs"] == 100
            assert len(data["district_health"]) == 2
        finally:
            app_mod._last_scrape_result = orig
            app_mod._last_scrape_timestamp = orig_ts
            app_mod.db = orig_db

    def test_audit_db_error_fallback(self, client):
        """When DB calls fail, audit should still return with zeroed DB stats."""
        import web.app as app_mod
        result = _make_scrape_result(district_job_counts={"A": 1}, prev_counts={})
        orig = app_mod._last_scrape_result
        app_mod._last_scrape_result = result
        mock_db = MagicMock()
        mock_db.count_subscribers.side_effect = Exception("db down")
        mock_db.get_district_intelligence.return_value = {}
        orig_db = app_mod.db
        app_mod.db = mock_db
        try:
            r = client.get("/api/admin/scrape-audit", headers=_headers())
            assert r.status_code == 200
            data = r.json()
            assert data["db"]["total_subscribers"] == 0
            assert data["db"]["total_active_jobs"] == 0
            assert data["db"]["last_scrape_time"] is None
        finally:
            app_mod._last_scrape_result = orig
            app_mod.db = orig_db

    def test_audit_intelligence_error_fallback(self, client):
        """When get_district_intelligence fails, audit still works."""
        import web.app as app_mod
        result = _make_scrape_result(district_job_counts={"A": 3}, prev_counts={"A": 3})
        orig = app_mod._last_scrape_result
        app_mod._last_scrape_result = result
        mock_db = MagicMock()
        mock_db.count_subscribers.return_value = 0
        mock_db.count_jobs_since.return_value = 0
        mock_db.get_last_scrape_time.return_value = None
        mock_db.get_district_intelligence.side_effect = Exception("intel error")
        orig_db = app_mod.db
        app_mod.db = mock_db
        try:
            r = client.get("/api/admin/scrape-audit", headers=_headers())
            assert r.status_code == 200
            data = r.json()
            assert data["status"] == "ok"
        finally:
            app_mod._last_scrape_result = orig
            app_mod.db = orig_db

    def test_audit_district_health_with_intelligence(self, client):
        """District health includes intelligence fields when available."""
        import web.app as app_mod
        result = _make_scrape_result(
            district_job_counts={"TestSD": 10},
            prev_counts={"TestSD": 8},
            district_scrapers={"TestSD": "applitrack"},
            stale_districts=[],
            auto_disabled_districts=[],
            district_errors={},
        )
        orig = app_mod._last_scrape_result
        app_mod._last_scrape_result = result

        intel = {
            "TestSD": {
                "last_new_job_found": datetime(2026, 1, 1, tzinfo=timezone.utc),
                "last_error_at": None,
                "first_run_at": datetime(2025, 6, 1, tzinfo=timezone.utc),
                "silent_failure": False,
                "new_24h": 3,
                "new_prev_24h": 2,
            }
        }
        mock_db = MagicMock()
        mock_db.count_subscribers.return_value = 0
        mock_db.count_jobs_since.return_value = 0
        mock_db.get_last_scrape_time.return_value = None
        mock_db.get_district_intelligence.return_value = intel
        orig_db = app_mod.db
        app_mod.db = mock_db
        try:
            r = client.get("/api/admin/scrape-audit", headers=_headers())
            data = r.json()
            dh = data["district_health"][0]
            assert dh["name"] == "TestSD"
            assert dh["new_24h"] == 3
            assert dh["last_new_job"] is not None
            assert dh["uptime_days"] is not None
        finally:
            app_mod._last_scrape_result = orig
            app_mod.db = orig_db

    def test_audit_district_with_last_error(self, client):
        """Uptime uses last_error_at when present."""
        import web.app as app_mod
        result = _make_scrape_result(
            district_job_counts={"ErrSD": 5},
            prev_counts={},
            district_scrapers={},
            stale_districts=[],
            auto_disabled_districts=[],
            district_errors={"ErrSD": "timeout"},
        )
        orig = app_mod._last_scrape_result
        app_mod._last_scrape_result = result

        intel = {
            "ErrSD": {
                "last_new_job_found": None,
                "last_error_at": datetime(2026, 3, 1, tzinfo=timezone.utc),
                "first_run_at": datetime(2025, 1, 1, tzinfo=timezone.utc),
                "silent_failure": True,
                "new_24h": 0,
                "new_prev_24h": 0,
            }
        }
        mock_db = MagicMock()
        mock_db.count_subscribers.return_value = 0
        mock_db.count_jobs_since.return_value = 0
        mock_db.get_last_scrape_time.return_value = None
        mock_db.get_district_intelligence.return_value = intel
        orig_db = app_mod.db
        app_mod.db = mock_db
        try:
            r = client.get("/api/admin/scrape-audit", headers=_headers())
            data = r.json()
            dh = data["district_health"][0]
            assert dh["silent_failure"] is True
            assert dh["uptime_days"] is not None
            assert dh["error"] == "timeout"
        finally:
            app_mod._last_scrape_result = orig
            app_mod.db = orig_db


# =============================================================================
# GET /api/admin/scrape-status
# =============================================================================
class TestScrapeStatus:
    def test_not_running(self, client):
        import web.app as app_mod
        orig = app_mod._scrape_running
        app_mod._scrape_running = False
        try:
            r = client.get("/api/admin/scrape-status", headers=_headers())
            assert r.status_code == 200
            assert r.json()["running"] is False
        finally:
            app_mod._scrape_running = orig

    def test_running(self, client):
        import web.app as app_mod
        orig = app_mod._scrape_running
        app_mod._scrape_running = True
        try:
            r = client.get("/api/admin/scrape-status", headers=_headers())
            assert r.status_code == 200
            assert r.json()["running"] is True
        finally:
            app_mod._scrape_running = orig


# =============================================================================
# POST /api/admin/trigger-scrape
# =============================================================================
class TestTriggerScrape:
    def test_trigger_when_not_running(self, client):
        import web.app as app_mod
        orig = app_mod._scrape_running
        app_mod._scrape_running = False
        try:
            r = client.post("/api/admin/trigger-scrape", headers=_headers())
            assert r.status_code == 200
            assert "triggered" in r.json()["message"].lower()
        finally:
            app_mod._scrape_running = orig

    def test_trigger_when_already_running(self, client):
        import web.app as app_mod
        orig = app_mod._scrape_running
        app_mod._scrape_running = True
        try:
            r = client.post("/api/admin/trigger-scrape", headers=_headers())
            assert r.status_code == 200
            assert "already" in r.json()["message"].lower()
        finally:
            app_mod._scrape_running = orig


# =============================================================================
# POST /api/admin/rescrape + GET /api/admin/rescrape/{job_id}
# =============================================================================
class TestRescrape:
    def test_rescrape_returns_job_id(self, client):
        import web.app as app_mod
        mock_tracker = MagicMock()
        orig_tracker = app_mod.job_tracker
        app_mod.job_tracker = mock_tracker
        try:
            r = client.post("/api/admin/rescrape?district=TestSD", headers=_headers())
            assert r.status_code == 200
            data = r.json()
            assert "job_id" in data
            assert len(data["job_id"]) == 10
            mock_tracker.create.assert_called_once()
        finally:
            app_mod.job_tracker = orig_tracker

    def test_rescrape_status_found(self, client):
        import web.app as app_mod
        mock_tracker = MagicMock()
        mock_tracker.get.return_value = {"status": "done", "result": {"district": "TestSD", "jobs": 5}}
        orig_tracker = app_mod.job_tracker
        app_mod.job_tracker = mock_tracker
        try:
            r = client.get("/api/admin/rescrape/abc123", headers=_headers())
            assert r.status_code == 200
            data = r.json()
            assert data["status"] == "done"
        finally:
            app_mod.job_tracker = orig_tracker

    def test_rescrape_status_not_found(self, client):
        import web.app as app_mod
        mock_tracker = MagicMock()
        mock_tracker.get.return_value = None
        orig_tracker = app_mod.job_tracker
        app_mod.job_tracker = mock_tracker
        try:
            r = client.get("/api/admin/rescrape/nonexistent", headers=_headers())
            assert r.status_code == 404
        finally:
            app_mod.job_tracker = orig_tracker


# =============================================================================
# POST /api/admin/dismiss-stale
# =============================================================================
class TestDismissStale:
    def test_dismiss_stale_success(self, client):
        import web.app as app_mod
        result = _make_scrape_result(stale_districts=[("StaleSD", 10, 5)])
        orig = app_mod._last_scrape_result
        app_mod._last_scrape_result = result
        try:
            r = client.post(
                "/api/admin/dismiss-stale",
                headers=_headers(),
                json={"district": "StaleSD"},
            )
            assert r.status_code == 200
            data = r.json()
            assert data["ok"] is True
            assert data["district"] == "StaleSD"
            # Verify it was removed
            assert all(s[0] != "StaleSD" for s in result.stale_districts)
        finally:
            app_mod._last_scrape_result = orig

    def test_dismiss_stale_missing_district(self, client):
        r = client.post(
            "/api/admin/dismiss-stale",
            headers=_headers(),
            json={"district": ""},
        )
        assert r.status_code == 400

    def test_dismiss_stale_no_scrape_result(self, client):
        import web.app as app_mod
        orig = app_mod._last_scrape_result
        app_mod._last_scrape_result = None
        try:
            r = client.post(
                "/api/admin/dismiss-stale",
                headers=_headers(),
                json={"district": "Whatever"},
            )
            assert r.status_code == 200
            assert r.json()["ok"] is True
        finally:
            app_mod._last_scrape_result = orig


# =============================================================================
# POST /api/admin/dismiss-zero
# =============================================================================
class TestDismissZero:
    def test_dismiss_zero_success(self, client):
        import web.app as app_mod
        result = _make_scrape_result(zero_job_districts=["EmptySD", "OtherSD"])
        orig = app_mod._last_scrape_result
        app_mod._last_scrape_result = result
        try:
            r = client.post(
                "/api/admin/dismiss-zero",
                headers=_headers(),
                json={"district": "EmptySD"},
            )
            assert r.status_code == 200
            data = r.json()
            assert data["ok"] is True
            assert "EmptySD" not in result.zero_job_districts
        finally:
            app_mod._last_scrape_result = orig

    def test_dismiss_zero_missing_district(self, client):
        r = client.post(
            "/api/admin/dismiss-zero",
            headers=_headers(),
            json={"district": "  "},
        )
        assert r.status_code == 400

    def test_dismiss_zero_no_scrape_result(self, client):
        import web.app as app_mod
        orig = app_mod._last_scrape_result
        app_mod._last_scrape_result = None
        try:
            r = client.post(
                "/api/admin/dismiss-zero",
                headers=_headers(),
                json={"district": "X"},
            )
            assert r.status_code == 200
            assert r.json()["ok"] is True
        finally:
            app_mod._last_scrape_result = orig


# =============================================================================
# POST /api/admin/dismiss-missing-location-alert
# =============================================================================
class TestDismissMissingLocationAlert:
    def test_dismiss_alert_success(self, client):
        """Dismissing the district-level banner removes it AND auto-dismisses
        every per-job missing-location entry for that district."""
        import web.app as app_mod
        result = _make_scrape_result(
            missing_location_jobs=[
                ("Teacher A", "NoisyHSD"),
                ("Teacher B", "NoisyHSD"),
                ("Teacher C", "OtherSD"),
            ],
        )
        # These aren't part of _make_scrape_result defaults; attach directly.
        result.missing_location_districts = [("NoisyHSD", 2, 10), ("OtherSD", 1, 10)]
        orig = app_mod._last_scrape_result
        orig_db = app_mod.db
        mock_db = MagicMock()
        app_mod._last_scrape_result = result
        app_mod.db = mock_db
        try:
            r = client.post(
                "/api/admin/dismiss-missing-location-alert",
                headers=_headers(),
                json={"district": "NoisyHSD"},
            )
            assert r.status_code == 200
            assert r.json() == {"ok": True, "district": "NoisyHSD"}
            # Banner entry removed for that district only
            names = [m[0] for m in result.missing_location_districts]
            assert names == ["OtherSD"]
            # Each NoisyHSD per-job entry was dismissed via db
            calls = [c.args for c in mock_db.dismiss_missing_location.call_args_list]
            assert ("NoisyHSD", "Teacher A") in calls
            assert ("NoisyHSD", "Teacher B") in calls
            assert ("OtherSD", "Teacher C") not in calls
        finally:
            app_mod._last_scrape_result = orig
            app_mod.db = orig_db

    def test_dismiss_alert_missing_district(self, client):
        r = client.post(
            "/api/admin/dismiss-missing-location-alert",
            headers=_headers(),
            json={"district": ""},
        )
        assert r.status_code == 400

    def test_dismiss_alert_no_scrape_result(self, client):
        import web.app as app_mod
        orig = app_mod._last_scrape_result
        app_mod._last_scrape_result = None
        try:
            r = client.post(
                "/api/admin/dismiss-missing-location-alert",
                headers=_headers(),
                json={"district": "Whatever"},
            )
            assert r.status_code == 200
            assert r.json()["ok"] is True
        finally:
            app_mod._last_scrape_result = orig


# =============================================================================
# POST /api/admin/dismiss-excluded
# =============================================================================
class TestDismissExcluded:
    def _fixture(self):
        return [
            ("Hourly ISF Assistant", "Cherry Creek", "no category match"),
            ("ELL Teacher", "Suburban Cook County", "no category match"),
            ("Custodian", "DPS", "!custodian"),
        ]

    def test_dismiss_by_reason_clears_bucket(self, client):
        import web.app as app_mod
        result = _make_scrape_result(excluded_jobs=self._fixture())
        orig = app_mod._last_scrape_result
        app_mod._last_scrape_result = result
        try:
            r = client.post(
                "/api/admin/dismiss-excluded",
                headers=_headers(),
                json={"reason": "no category match"},
            )
            assert r.status_code == 200
            assert r.json() == {"ok": True, "removed": 2}
            remaining = result.excluded_jobs
            assert len(remaining) == 1
            assert remaining[0][2] == "!custodian"
        finally:
            app_mod._last_scrape_result = orig

    def test_dismiss_one_by_district_and_title(self, client):
        import web.app as app_mod
        result = _make_scrape_result(excluded_jobs=self._fixture())
        orig = app_mod._last_scrape_result
        app_mod._last_scrape_result = result
        try:
            r = client.post(
                "/api/admin/dismiss-excluded",
                headers=_headers(),
                json={"district": "DPS", "title": "Custodian"},
            )
            assert r.status_code == 200
            assert r.json()["removed"] == 1
            assert all(d != "DPS" for _, d, _ in result.excluded_jobs)
        finally:
            app_mod._last_scrape_result = orig

    def test_dismiss_all(self, client):
        import web.app as app_mod
        result = _make_scrape_result(excluded_jobs=self._fixture())
        orig = app_mod._last_scrape_result
        app_mod._last_scrape_result = result
        try:
            r = client.post(
                "/api/admin/dismiss-excluded",
                headers=_headers(),
                json={"all": True},
            )
            assert r.status_code == 200
            assert r.json()["removed"] == 3
            assert result.excluded_jobs == []
        finally:
            app_mod._last_scrape_result = orig

    def test_dismiss_excluded_no_args_returns_400(self, client):
        r = client.post(
            "/api/admin/dismiss-excluded",
            headers=_headers(),
            json={},
        )
        assert r.status_code == 400

    def test_dismiss_excluded_no_scrape_result(self, client):
        import web.app as app_mod
        orig = app_mod._last_scrape_result
        app_mod._last_scrape_result = None
        try:
            r = client.post(
                "/api/admin/dismiss-excluded",
                headers=_headers(),
                json={"all": True},
            )
            assert r.status_code == 200
            assert r.json() == {"ok": True, "removed": 0}
        finally:
            app_mod._last_scrape_result = orig


# =============================================================================
# POST /api/admin/enable-district
# =============================================================================
class TestEnableDistrict:
    def test_enable_success(self, client):
        import web.app as app_mod
        mock_db = MagicMock()
        mock_db.set_district_active.return_value = None
        orig_db = app_mod.db
        app_mod.db = mock_db
        try:
            r = client.post(
                "/api/admin/enable-district?district=DisabledSD",
                headers=_headers(),
            )
            assert r.status_code == 200
            data = r.json()
            assert data["success"] is True
            assert data["district"] == "DisabledSD"
            mock_db.set_district_active.assert_called_once_with("DisabledSD", True)
        finally:
            app_mod.db = orig_db

    def test_enable_db_error(self, client):
        import web.app as app_mod
        mock_db = MagicMock()
        mock_db.set_district_active.side_effect = Exception("DB error")
        orig_db = app_mod.db
        app_mod.db = mock_db
        try:
            r = client.post(
                "/api/admin/enable-district?district=DisabledSD",
                headers=_headers(),
            )
            assert r.status_code == 500
        finally:
            app_mod.db = orig_db


# =============================================================================
# POST /api/admin/clear-repair
# =============================================================================
class TestClearRepair:
    def test_clear_repair_success(self, client):
        import web.app as app_mod
        mock_db = MagicMock()
        mock_db.set_district_needs_repair.return_value = None
        orig_db = app_mod.db
        app_mod.db = mock_db
        try:
            r = client.post(
                "/api/admin/clear-repair",
                headers=_headers(),
                json={"district": "BrokenSD"},
            )
            assert r.status_code == 200
            data = r.json()
            assert data["success"] is True
            mock_db.set_district_needs_repair.assert_called_once_with("BrokenSD", False)
        finally:
            app_mod.db = orig_db

    def test_clear_repair_missing_district(self, client):
        r = client.post(
            "/api/admin/clear-repair",
            headers=_headers(),
            json={"district": ""},
        )
        assert r.status_code == 422

    def test_clear_repair_db_error(self, client):
        import web.app as app_mod
        mock_db = MagicMock()
        mock_db.set_district_needs_repair.side_effect = Exception("DB error")
        orig_db = app_mod.db
        app_mod.db = mock_db
        try:
            r = client.post(
                "/api/admin/clear-repair",
                headers=_headers(),
                json={"district": "BrokenSD"},
            )
            assert r.status_code == 500
        finally:
            app_mod.db = orig_db


# =============================================================================
# GET /api/admin/scraper-health
# =============================================================================
class TestScraperHealth:
    def _mock_cursor(self, fetchall_results=None, fetchone_result=None):
        """Create a mock db with _cursor context manager."""
        mock_db = MagicMock()
        mock_cur = MagicMock()
        if fetchall_results is not None:
            mock_cur.fetchall.return_value = fetchall_results
        if fetchone_result is not None:
            mock_cur.fetchone.return_value = fetchone_result

        @contextmanager
        def _cursor():
            yield mock_cur

        mock_db._cursor = _cursor
        return mock_db

    def test_scraper_health_all_ok(self, client):
        import web.app as app_mod
        mock_db = self._mock_cursor(
            fetchall_results=[("TestSD", 12.5, 5)],
            fetchone_result=(10, 5),
        )
        mock_db.get_districts_needing_repair.return_value = ["BrokenSD"]
        orig_db = app_mod.db
        app_mod.db = mock_db
        try:
            r = client.get("/api/admin/scraper-health", headers=_headers())
            assert r.status_code == 200
            data = r.json()
            assert "slowest_scrapers" in data
            assert "needs_repair" in data
            assert "stale_districts" in data
            assert "job_volume" in data
            assert data["needs_repair"] == ["BrokenSD"]
        finally:
            app_mod.db = orig_db

    def test_scraper_health_db_errors_graceful(self, client):
        """When all DB calls fail, endpoint returns empty defaults."""
        import web.app as app_mod
        mock_db = MagicMock()
        # Make _cursor raise on every call
        mock_db._cursor.side_effect = Exception("DB down")
        mock_db.get_districts_needing_repair.side_effect = Exception("DB down")
        orig_db = app_mod.db
        app_mod.db = mock_db
        try:
            r = client.get("/api/admin/scraper-health", headers=_headers())
            assert r.status_code == 200
            data = r.json()
            assert data["slowest_scrapers"] == []
            assert data["needs_repair"] == []
            assert data["stale_districts"] == []
            assert data["job_volume"] == {"last_24h": 0, "prev_24h": 0, "delta": 0}
        finally:
            app_mod.db = orig_db

    def test_scraper_health_with_stale_districts(self, client):
        import web.app as app_mod

        call_count = [0]
        stale_data = [("StaleSD", datetime(2026, 2, 1, tzinfo=timezone.utc))]
        volume_data = (15, 8)

        mock_db = MagicMock()

        @contextmanager
        def _cursor():
            cur = MagicMock()
            call_count[0] += 1
            if call_count[0] == 1:
                # slowest scrapers
                cur.fetchall.return_value = []
            elif call_count[0] == 2:
                # stale districts
                cur.fetchall.return_value = stale_data
            elif call_count[0] == 3:
                # job volume
                cur.fetchone.return_value = volume_data
            yield cur

        mock_db._cursor = _cursor
        mock_db.get_districts_needing_repair.return_value = []
        orig_db = app_mod.db
        app_mod.db = mock_db
        try:
            r = client.get("/api/admin/scraper-health", headers=_headers())
            assert r.status_code == 200
            data = r.json()
            assert len(data["stale_districts"]) == 1
            assert data["stale_districts"][0]["district"] == "StaleSD"
            assert data["job_volume"]["last_24h"] == 15
            assert data["job_volume"]["delta"] == 7
        finally:
            app_mod.db = orig_db


# =============================================================================
# POST /api/admin/districts/{name}/clear-pdf-recoveries
# =============================================================================
class TestClearPdfRecoveries:
    """Admin endpoint to clear pdf_recovery_log entries after visual confirm."""

    def test_rejects_no_admin_key(self, client):
        r = client.post("/api/admin/districts/Adams%2012/clear-pdf-recoveries")
        assert r.status_code == 403

    def test_rejects_wrong_admin_key(self, client):
        r = client.post(
            "/api/admin/districts/Adams%2012/clear-pdf-recoveries",
            headers={"x-admin-key": "wrong"},
        )
        assert r.status_code == 403

    def test_clears_and_returns_count(self, client):
        import web.app as app_mod
        mock_db = MagicMock()
        mock_db.clear_pdf_recoveries.return_value = 3
        orig_db = app_mod.db
        app_mod.db = mock_db
        try:
            r = client.post(
                "/api/admin/districts/Adams%2012/clear-pdf-recoveries",
                headers=_headers(),
            )
            assert r.status_code == 200
            body = r.json()
            assert body["success"] is True
            assert body["district"] == "Adams 12"
            assert body["cleared"] == 3
            mock_db.clear_pdf_recoveries.assert_called_once_with("Adams 12")
        finally:
            app_mod.db = orig_db

    def test_zero_cleared_is_still_success(self, client):
        """No active recoveries to clear → cleared=0, success=True."""
        import web.app as app_mod
        mock_db = MagicMock()
        mock_db.clear_pdf_recoveries.return_value = 0
        orig_db = app_mod.db
        app_mod.db = mock_db
        try:
            r = client.post(
                "/api/admin/districts/Quiet%20SD/clear-pdf-recoveries",
                headers=_headers(),
            )
            assert r.status_code == 200
            assert r.json()["cleared"] == 0
        finally:
            app_mod.db = orig_db

    def test_db_error_returns_500(self, client):
        import web.app as app_mod
        mock_db = MagicMock()
        mock_db.clear_pdf_recoveries.side_effect = RuntimeError("db gone")
        orig_db = app_mod.db
        app_mod.db = mock_db
        try:
            r = client.post(
                "/api/admin/districts/X/clear-pdf-recoveries",
                headers=_headers(),
            )
            assert r.status_code == 500
        finally:
            app_mod.db = orig_db
