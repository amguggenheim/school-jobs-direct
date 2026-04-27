"""Tests for under-covered admin endpoints in `web/routes/scrape_audit.py`.

Targets endpoints not exercised by `test_scrape_audit_routes.py`:
  - POST /api/admin/suggest-patterns
  - GET  /api/admin/manual-exclusions
  - POST /api/admin/review-queue/mark-reviewed
  - POST /api/admin/recent-categorizations/recategorize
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

_ADMIN_KEY = "test-admin-key-extra"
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


def _cursor_ctx(cur):
    ctx = MagicMock()
    ctx.__enter__ = lambda s: cur
    ctx.__exit__ = MagicMock(return_value=False)
    return ctx


# ── /api/admin/suggest-patterns ────────────────────────────────────────────

class TestSuggestPatterns:
    def test_no_scrape_data_returns_400(self, client):
        import web.app as app_mod
        with patch.object(app_mod, "_last_scrape_result", None):
            r = client.post("/api/admin/suggest-patterns", headers=HEADERS, json={})
        assert r.status_code == 400
        assert "No scrape data" in r.json().get("error", "")

    def test_no_uncategorized_returns_message(self, client):
        import web.app as app_mod
        fake = MagicMock()
        fake.excluded_jobs = [("X", "D", "matched something else")]
        with patch.object(app_mod, "_last_scrape_result", fake):
            r = client.post("/api/admin/suggest-patterns", headers=HEADERS, json={})
        assert r.status_code == 200
        body = r.json()
        assert body["suggestions"] == ""

    def test_missing_api_key_env_returns_500(self, client, monkeypatch):
        import web.app as app_mod
        fake = MagicMock()
        fake.excluded_jobs = [("Math Teacher 7th", "D", "no category match")]
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        with patch.object(app_mod, "_last_scrape_result", fake):
            r = client.post("/api/admin/suggest-patterns", headers=HEADERS, json={})
        assert r.status_code == 500
        assert "GOOGLE_API_KEY" in r.json().get("error", "")

    def test_gemini_budget_blocked_returns_503(self, client, monkeypatch):
        import web.app as app_mod
        fake = MagicMock()
        fake.excluded_jobs = [("Math 7", "D", "no category match")]
        monkeypatch.setenv("GOOGLE_API_KEY", "fake-key")
        with (
            patch.object(app_mod, "_last_scrape_result", fake),
            patch("web.services.gemini_budget.allow", return_value=False),
        ):
            r = client.post("/api/admin/suggest-patterns", headers=HEADERS, json={})
        assert r.status_code == 503
        assert "cap" in r.json().get("error", "").lower()


# ── /api/admin/manual-exclusions ───────────────────────────────────────────

class TestManualExclusions:
    def test_returns_rows(self, client):
        from datetime import datetime, timezone
        import web.app as app_mod
        cur = MagicMock()
        ts = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        cur.fetchall.return_value = [
            ("janitor", ts, ts, 7),
            ("plumber", ts, None, 1),
        ]
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.get("/api/admin/manual-exclusions?days=30", headers=HEADERS)
        assert r.status_code == 200
        body = r.json()
        assert body["total"] == 2
        assert body["days"] == 30
        assert body["items"][0]["title"] == "janitor"
        assert body["items"][0]["seen_count"] == 7
        # Second item has no marked_at
        assert body["items"][1]["marked_at"] is None

    def test_db_error_returns_500(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "_cursor", side_effect=RuntimeError("db down")):
            r = client.get("/api/admin/manual-exclusions", headers=HEADERS)
        assert r.status_code == 500
        assert "error" in r.json()


# ── /api/admin/review-queue/mark-reviewed ──────────────────────────────────

class TestReviewQueueMarkReviewed:
    def test_unauthenticated_returns_403(self, client):
        r = client.post("/api/admin/review-queue/mark-reviewed", json={"title_lower": "x"})
        assert r.status_code in (401, 403)

    def test_missing_title_returns_400(self, client):
        r = client.post("/api/admin/review-queue/mark-reviewed", headers=HEADERS, json={})
        assert r.status_code == 400
        assert "title_lower" in r.json().get("error", "")

    def test_empty_title_returns_400(self, client):
        r = client.post(
            "/api/admin/review-queue/mark-reviewed", headers=HEADERS,
            json={"title_lower": "   "},
        )
        assert r.status_code == 400

    def test_malformed_json_treated_as_empty_body(self, client):
        # Send non-JSON content; route catches the parse error and falls back to {}
        r = client.post(
            "/api/admin/review-queue/mark-reviewed",
            headers={**HEADERS, "Content-Type": "application/json"},
            content=b"not-json{",
        )
        assert r.status_code == 400  # treated as missing body → 400

    def test_valid_request_promotes_to_manual(self, client):
        import web.app as app_mod
        cur = MagicMock()
        cur.rowcount = 1
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post(
                "/api/admin/review-queue/mark-reviewed", headers=HEADERS,
                json={"title_lower": "math teacher 7"},
            )
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["rows_updated"] == 1
        # Check the SQL we ran promotes source → manual
        sql_used = cur.execute.call_args[0][0]
        assert "source = 'manual'" in sql_used
        assert "reviewed = TRUE" in sql_used

    def test_db_error_returns_500(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "_cursor", side_effect=RuntimeError("db dead")):
            r = client.post(
                "/api/admin/review-queue/mark-reviewed", headers=HEADERS,
                json={"title_lower": "math teacher"},
            )
        assert r.status_code == 500


# ── /api/admin/recent-categorizations/recategorize ─────────────────────────

class TestRecategorize:
    def test_missing_fields_returns_400(self, client):
        r = client.post(
            "/api/admin/recent-categorizations/recategorize", headers=HEADERS,
            json={"title_lower": ""},
        )
        assert r.status_code == 400

    def test_invalid_category_returns_400(self, client):
        r = client.post(
            "/api/admin/recent-categorizations/recategorize", headers=HEADERS,
            json={"title_lower": "math 7", "new_category": "BOGUS"},
        )
        assert r.status_code == 400
        body = r.json()
        assert "valid" in body
        assert "elementary" in body["valid"]

    def test_valid_recategorize(self, client):
        import web.app as app_mod
        cur = MagicMock()
        cur.rowcount = 3
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post(
                "/api/admin/recent-categorizations/recategorize", headers=HEADERS,
                json={"title_lower": "math teacher 7", "new_category": "secondary"},
            )
        assert r.status_code == 200
        # Should have executed at least one UPDATE
        assert cur.execute.called
        sql_calls = [c[0][0] for c in cur.execute.call_args_list]
        assert any("UPDATE title_categorizations" in s for s in sql_calls)
