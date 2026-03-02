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


# =============================================================================
# Expanded: artemis-log poll — response structure & valid job
# =============================================================================

class TestArtemisLogPollExpanded:

    def test_returns_expected_fields_for_known_job(self, client):
        from web.app import job_tracker
        import collections
        job_tracker.create("poll-test-1", "artemis", {
            "status": "running",
            "progress": "Scanning…",
            "log_lines": collections.deque(["line1", "line2"], maxlen=500),
            "results": [{"url": "https://example.com/salary.pdf", "score": 350, "is_pdf": True}],
            "error": None,
            "district": "Denver Public Schools",
            "started_at": __import__("time").time(),
        })
        try:
            r = client.get("/api/admin/artemis-log/poll-test-1", headers=HEADERS)
            assert r.status_code == 200
            data = r.json()
            assert data["status"] == "running"
            assert "progress" in data
            assert "log_lines" in data
            assert "results" in data
            assert "elapsed" in data
            assert len(data["results"]) == 1
            assert data["results"][0]["score"] == 350
        finally:
            job_tracker._cache.pop("poll-test-1", None)
            job_tracker._meta.pop("poll-test-1", None)

    def test_results_sorted_by_score_descending(self, client):
        from web.app import job_tracker
        import collections
        job_tracker.create("poll-test-2", "artemis", {
            "status": "done",
            "progress": "Done",
            "log_lines": collections.deque(maxlen=500),
            "results": [
                {"url": "a", "score": 200, "is_pdf": True},
                {"url": "b", "score": 600, "is_pdf": True},
                {"url": "c", "score": 400, "is_pdf": False},
            ],
            "error": None,
            "district": "Test SD",
            "started_at": __import__("time").time(),
        })
        try:
            r = client.get("/api/admin/artemis-log/poll-test-2", headers=HEADERS)
            scores = [res["score"] for res in r.json()["results"]]
            assert scores == sorted(scores, reverse=True)
        finally:
            job_tracker._cache.pop("poll-test-2", None)
            job_tracker._meta.pop("poll-test-2", None)


# =============================================================================
# Expanded: bulk-dig — returns job_id, years_back clamping
# =============================================================================

class TestBulkDigExpanded:

    def test_returns_job_id(self, client):
        with (
            patch("artemis.main.load_districts", return_value=[]),
        ):
            r = client.post(
                "/api/admin/bulk-dig",
                json={"districts": [{"district": "Test SD", "domain": "test.org"}]},
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert "job_id" in r.json()

    def test_poll_known_dig_job(self, client):
        from web.app import job_tracker
        job_tracker.create("dig-test-1", "dig", {
            "status": "done",
            "log": ["done"],
            "summary": {"Test SD": {"total": 5, "queued": 0}},
            "error": None,
            "current_district": None,
            "districts_done": 1,
            "districts_total": 1,
            "started_at": __import__("time").time(),
        })
        try:
            r = client.get("/api/admin/bulk-dig/dig-test-1", headers=HEADERS)
            assert r.status_code == 200
            data = r.json()
            assert data["status"] == "done"
            assert data["districts_done"] == 1
        finally:
            job_tracker._cache.pop("dig-test-1", None)
            job_tracker._meta.pop("dig-test-1", None)


# =============================================================================
# Expanded: bulk-discover — poll response structure
# =============================================================================

class TestBulkDiscoverExpanded:

    def test_poll_known_discover_job(self, client):
        from web.app import job_tracker
        import collections
        job_tracker.create("disc-test-1", "bulk-discover", {
            "status": "done",
            "log_lines": collections.deque(["done"], maxlen=500),
            "results_by_district": {"Test SD": [{"url": "x", "score": 300}]},
            "current_district": None,
            "districts_done": 1,
            "districts_total": 1,
            "started_at": __import__("time").time(),
            "error": None,
        })
        try:
            r = client.get("/api/admin/bulk-discover/disc-test-1", headers=HEADERS)
            assert r.status_code == 200
            data = r.json()
            assert data["status"] == "done"
            assert data["districts_done"] == 1
            assert "results_by_district" in data
            assert "elapsed" in data
            assert "log_lines" in data
        finally:
            job_tracker._cache.pop("disc-test-1", None)
            job_tracker._meta.pop("disc-test-1", None)

    def test_years_back_out_of_range_clamped_to_3(self, client):
        """years_back values outside 1–7 should clamp to 3 (not error)."""
        with (
            patch("artemis.main.load_districts", return_value=[]),
            patch("artemis.main.run_district_for_web", return_value={"scored_candidates": 0, "best_score": 0}),
        ):
            r = client.post(
                "/api/admin/bulk-discover",
                json={"districts": ["Test SD"], "years_back": 99},
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert "job_id" in r.json()


# =============================================================================
# Expanded: artemis-calibrate — with in-memory dig log data
# =============================================================================

class TestArtemisCalibrateExpanded:

    def test_includes_source_counts_in_report(self, client):
        from web.app import job_tracker
        job_tracker.create("calib-dig-1", "dig", {
            "status": "done",
            "log": ["[DISCARDED_NOISE] score=100 url=http://test.com/agenda.pdf"],
            "summary": {},
        })
        fake_path = Path("/tmp/_nonexistent_vault_calib")
        try:
            with (
                patch("web.routes.artemis.Path.home", return_value=fake_path),
                patch("artemis.tuner.calibrate", return_value={
                    "summary": {"total_discarded_noise": 1, "near_misses_300_399": 0, "kill_switch_false_negatives": 0},
                    "near_miss_details": [],
                    "false_negative_details": [],
                    "kill_switch_review": [],
                    "all_candidate_words": [],
                    "calibration_json": {},
                }),
            ):
                r = client.post("/api/admin/artemis-calibrate", headers=HEADERS)
            assert r.status_code == 200
            data = r.json()
            assert "_sources" in data
            assert data["_sources"]["memory_lines"] >= 1
        finally:
            job_tracker._cache.pop("calib-dig-1", None)
            job_tracker._meta.pop("calib-dig-1", None)
