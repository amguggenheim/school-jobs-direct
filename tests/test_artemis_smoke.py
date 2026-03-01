"""
Smoke tests for Artemis endpoints — locks behaviour before route extraction.

Endpoints covered:
  GET  /api/admin/artemis-log            (error log reader)
  POST /api/admin/artemis-calibrate      (tuner calibration)
  POST /api/admin/artemis-run            (single-district live scrape)
  GET  /api/admin/artemis-log/{jid}      (poll running artemis job)
  POST /api/admin/bulk-dig               (bulk historical dig)
  GET  /api/admin/bulk-dig/{jid}         (poll bulk dig job)
  POST /api/admin/bulk-discover          (multi-district discovery)
  GET  /api/admin/bulk-discover/{jid}    (poll bulk discover job)
"""
from __future__ import annotations

import os
import sys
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


HEADERS = {"x-admin-key": _ADMIN_KEY}
NO_HEADERS: dict[str, str] = {}


# =============================================================================
# GET /api/admin/artemis-log  (error log reader)
# =============================================================================

class TestArtemisErrorLog:

    def test_returns_200_empty_when_no_file(self, client):
        fake = Path("/tmp/_artemis_smoke_nonexistent")
        with patch("web.routes.artemis.Path.home", return_value=fake):
            r = client.get("/api/admin/artemis-log", headers=HEADERS)
        assert r.status_code == 200
        data = r.json()
        assert data["entries"] == []
        assert data["summary"] == {}

    def test_requires_admin_key(self, client):
        r = client.get("/api/admin/artemis-log", headers=NO_HEADERS)
        assert r.status_code == 403

    def test_includes_recent_digs(self, client):
        from web.app import job_tracker
        job_tracker.create("smoke-dig-1", "dig", {
            "status": "done",
            "districts_done": 1,
            "total_districts": 1,
            "log": ["line1"],
        })
        try:
            r = client.get("/api/admin/artemis-log", headers=HEADERS)
            assert r.status_code == 200
            digs = r.json()["recent_digs"]
            assert any(d["job_id"] == "smoke-dig-1" for d in digs)
        finally:
            job_tracker._cache.pop("smoke-dig-1", None)
            job_tracker._meta.pop("smoke-dig-1", None)


# =============================================================================
# POST /api/admin/artemis-calibrate
# =============================================================================

class TestArtemisCalibrate:

    def test_returns_empty_report_no_data(self, client):
        fake = Path("/tmp/_artemis_smoke_nonexistent")
        with patch("web.routes.artemis.Path.home", return_value=fake):
            r = client.post("/api/admin/artemis-calibrate", headers=HEADERS)
        assert r.status_code == 200
        data = r.json()
        assert data["summary"]["total_discarded_noise"] == 0

    def test_requires_admin_key(self, client):
        r = client.post("/api/admin/artemis-calibrate", headers=NO_HEADERS)
        assert r.status_code == 403


# =============================================================================
# POST /api/admin/artemis-run  (single-district live search)
# =============================================================================

class TestArtemisRun:

    def test_returns_job_id(self, client):
        with (
            patch("artemis.main.load_districts", return_value=[{"district": "Test SD", "portal_type": "web-only"}]),
            patch("artemis.main.run_district_for_web", return_value={"total_candidates": 0, "scored_candidates": 0, "best_score": 0}),
        ):
            r = client.post(
                "/api/admin/artemis-run",
                json={"district": "Test SD"},
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert "job_id" in r.json()

    def test_requires_district(self, client):
        r = client.post(
            "/api/admin/artemis-run",
            json={"district": ""},
            headers=HEADERS,
        )
        assert r.status_code == 422

    def test_requires_admin_key(self, client):
        r = client.post(
            "/api/admin/artemis-run",
            json={"district": "Test SD"},
            headers=NO_HEADERS,
        )
        assert r.status_code == 403


# =============================================================================
# GET /api/admin/artemis-log/{job_id}  (poll running job)
# =============================================================================

class TestArtemisLogPoll:

    def test_unknown_job_returns_404(self, client):
        r = client.get("/api/admin/artemis-log/nonexistent", headers=HEADERS)
        assert r.status_code == 404

    def test_requires_admin_key(self, client):
        r = client.get("/api/admin/artemis-log/nonexistent", headers=NO_HEADERS)
        assert r.status_code == 403


# =============================================================================
# POST /api/admin/bulk-dig
# =============================================================================

class TestBulkDig:

    def test_requires_districts(self, client):
        r = client.post(
            "/api/admin/bulk-dig",
            json={"districts": []},
            headers=HEADERS,
        )
        assert r.status_code == 400

    def test_requires_admin_key(self, client):
        r = client.post(
            "/api/admin/bulk-dig",
            json={"districts": [{"district": "Test SD"}]},
            headers=NO_HEADERS,
        )
        assert r.status_code == 403


# =============================================================================
# GET /api/admin/bulk-dig/{job_id}  (poll dig job)
# =============================================================================

class TestBulkDigPoll:

    def test_unknown_job_returns_404(self, client):
        r = client.get("/api/admin/bulk-dig/nonexistent", headers=HEADERS)
        assert r.status_code == 404

    def test_requires_admin_key(self, client):
        r = client.get("/api/admin/bulk-dig/nonexistent", headers=NO_HEADERS)
        assert r.status_code == 403


# =============================================================================
# POST /api/admin/bulk-discover  (multi-district discovery)
# =============================================================================

class TestBulkDiscover:

    def test_requires_admin_key(self, client):
        r = client.post(
            "/api/admin/bulk-discover",
            json={"districts": ["Denver Public Schools"]},
            headers=NO_HEADERS,
        )
        assert r.status_code == 403

    def test_requires_districts(self, client):
        r = client.post(
            "/api/admin/bulk-discover",
            json={"districts": []},
            headers=HEADERS,
        )
        assert r.status_code == 400

    def test_returns_job_id(self, client):
        with (
            patch("artemis.main.load_districts", return_value=[{"district": "Test SD", "name": "Test SD", "portal_type": "web-only"}]),
            patch("artemis.main.run_district_for_web", return_value={"total_candidates": 0, "scored_candidates": 0, "best_score": 0}),
        ):
            r = client.post(
                "/api/admin/bulk-discover",
                json={"districts": ["Test SD"]},
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert "job_id" in r.json()


# =============================================================================
# GET /api/admin/bulk-discover/{job_id}  (poll bulk discover job)
# =============================================================================

class TestBulkDiscoverPoll:

    def test_unknown_job_returns_404(self, client):
        r = client.get("/api/admin/bulk-discover/nonexistent", headers=HEADERS)
        assert r.status_code == 404

    def test_requires_admin_key(self, client):
        r = client.get("/api/admin/bulk-discover/nonexistent", headers=NO_HEADERS)
        assert r.status_code == 403
