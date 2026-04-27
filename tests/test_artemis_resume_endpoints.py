"""Tests for Artemis bulk-dig resume + interrupted-digs endpoints.

Targets the validation/business-logic branches that the existing
`test_artemis_routes.py` doesn't cover. The actual `_run` worker is
integration-territory and exercised live in production.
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

_ADMIN_KEY = "test-admin-key-art"
HEADERS = {"x-admin-key": _ADMIN_KEY}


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


# ── /api/admin/bulk-dig/{job_id}/resume ────────────────────────────────────

class TestBulkDigResume:
    def test_unauthenticated_returns_403(self, client):
        r = client.post("/api/admin/bulk-dig/abc123/resume")
        assert r.status_code in (401, 403)

    def test_unknown_job_returns_404(self, client):
        import web.app as app_mod
        with patch.object(app_mod.job_tracker, "get", return_value=None):
            r = client.post("/api/admin/bulk-dig/nope/resume", headers=HEADERS)
        assert r.status_code == 404

    def test_running_job_cannot_be_resumed(self, client):
        import web.app as app_mod
        with patch.object(app_mod.job_tracker, "get", return_value={"status": "running"}):
            r = client.post("/api/admin/bulk-dig/abc/resume", headers=HEADERS)
        assert r.status_code == 400
        assert "running" in r.json().get("detail", "").lower()

    def test_done_job_cannot_be_resumed(self, client):
        import web.app as app_mod
        with patch.object(app_mod.job_tracker, "get", return_value={"status": "done"}):
            r = client.post("/api/admin/bulk-dig/abc/resume", headers=HEADERS)
        assert r.status_code == 400

    def test_no_remaining_districts_returns_400(self, client):
        """If districts_completed covers everything, can't resume."""
        import web.app as app_mod
        old_job = {
            "status": "interrupted",
            "districts": [{"district": "DistA"}, {"district": "DistB"}],
            "districts_completed": ["DistA", "DistB"],
            "summary": {},
            "auto_submit": False,
        }
        with patch.object(app_mod.job_tracker, "get", return_value=old_job):
            r = client.post("/api/admin/bulk-dig/abc/resume", headers=HEADERS)
        assert r.status_code == 400
        assert "already" in r.json().get("detail", "").lower()

    def test_summary_keys_count_as_completed_backward_compat(self, client):
        """Older jobs tracked completion via summary keys, not districts_completed."""
        import web.app as app_mod
        old_job = {
            "status": "interrupted",
            "districts": [{"district": "DistA"}, {"district": "DistB"}],
            "districts_completed": [],
            "summary": {"DistA": {"total": 0}, "DistB": {"total": 0}},
            "auto_submit": False,
        }
        with patch.object(app_mod.job_tracker, "get", return_value=old_job):
            r = client.post("/api/admin/bulk-dig/abc/resume", headers=HEADERS)
        assert r.status_code == 400  # all completed via summary

    def test_resume_creates_new_job_with_remaining(self, client):
        import web.app as app_mod
        old_job = {
            "status": "interrupted",
            "districts": [
                {"district": "DistA"},
                {"district": "DistB"},
                {"district": "DistC"},
            ],
            "districts_completed": ["DistA"],
            "summary": {"DistA": {"total": 5}},
            "auto_submit": True,
        }
        created_job_kwargs = {}

        def _fake_create(jid, jtype, payload):
            created_job_kwargs["jid"] = jid
            created_job_kwargs["payload"] = payload

        with (
            patch.object(app_mod.job_tracker, "get", return_value=old_job),
            patch.object(app_mod.job_tracker, "create", side_effect=_fake_create),
        ):
            r = client.post("/api/admin/bulk-dig/origjob/resume", headers=HEADERS)
        assert r.status_code == 200
        body = r.json()
        assert body["resumed_from"] == "origjob"
        # 3 districts total, 1 completed → 2 remaining
        assert body["remaining"] == 2

        # New job should carry forward old summary
        assert created_job_kwargs["payload"]["resumed_from"] == "origjob"
        assert created_job_kwargs["payload"]["auto_submit"] is True
        assert created_job_kwargs["payload"]["summary"] == {"DistA": {"total": 5}}
        assert created_job_kwargs["payload"]["districts_done"] == 1


# ── /api/admin/interrupted-digs ────────────────────────────────────────────

class TestInterruptedDigs:
    def test_returns_only_interrupted_with_remaining(self, client):
        import web.app as app_mod
        all_digs = [
            ("j-running", {"status": "running", "districts": ["A"], "districts_completed": []}),
            ("j-done", {"status": "done", "districts": ["A"], "districts_completed": ["A"]}),
            ("j-int-allcomplete", {
                "status": "interrupted",
                "districts": ["A"],
                "districts_completed": ["A"],
            }),
            ("j-int-remaining", {
                "status": "interrupted",
                "districts": ["A", "B", "C"],
                "districts_completed": ["A"],
                "summary": {},
                "started_at": 12345.0,
                "auto_submit": False,
            }),
            ("j-error-remaining", {
                "status": "error",
                "districts": ["A", "B"],
                "districts_completed": [],
                "summary": {},
                "started_at": 678.0,
            }),
        ]
        with patch.object(app_mod.job_tracker, "list_by_type", return_value=all_digs):
            r = client.get("/api/admin/interrupted-digs", headers=HEADERS)
        assert r.status_code == 200
        body = r.json()
        ids = [d["job_id"] for d in body["interrupted"]]
        assert "j-running" not in ids
        assert "j-done" not in ids
        assert "j-int-allcomplete" not in ids
        assert "j-int-remaining" in ids
        assert "j-error-remaining" in ids
        # Sanity-check counts
        rem = next(d for d in body["interrupted"] if d["job_id"] == "j-int-remaining")
        assert rem["districts_done"] == 1
        assert rem["districts_total"] == 3
        assert rem["districts_remaining"] == 2

    def test_empty_when_no_jobs(self, client):
        import web.app as app_mod
        with patch.object(app_mod.job_tracker, "list_by_type", return_value=[]):
            r = client.get("/api/admin/interrupted-digs", headers=HEADERS)
        assert r.status_code == 200
        assert r.json() == {"interrupted": []}

    def test_unauthenticated_returns_403(self, client):
        r = client.get("/api/admin/interrupted-digs")
        assert r.status_code in (401, 403)


# ── /api/admin/bulk-discover (start) — validation paths ────────────────────

class TestBulkDiscoverStart:
    def test_no_districts_returns_400(self, client):
        r = client.post("/api/admin/bulk-discover", headers=HEADERS, json={})
        assert r.status_code == 400
        assert "districts" in r.json().get("detail", "").lower()

    def test_years_back_clamped_to_default(self, client):
        """years_back outside [1,7] is silently clamped to 3."""
        import web.app as app_mod
        captured = {}

        def _fake_create(jid, jtype, payload):
            captured["payload"] = payload

        with (
            patch.object(app_mod.job_tracker, "create", side_effect=_fake_create),
        ):
            r = client.post(
                "/api/admin/bulk-discover", headers=HEADERS,
                json={"districts": ["DistA"], "years_back": 99},
            )
        assert r.status_code == 200
        assert captured["payload"]["years_back"] == 3
