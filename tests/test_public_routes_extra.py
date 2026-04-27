"""Tests for `web/routes/public.py` endpoints not exercised elsewhere.

Covers /health verbose mode, /sitemap.xml, /api/data-coverage, /our-data
redirect, and /salary/{slug} ghost pages.
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

_ADMIN_KEY = "test-admin-public-x"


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


def _ctx(cur):
    ctx = MagicMock()
    ctx.__enter__ = lambda s: cur
    ctx.__exit__ = MagicMock(return_value=False)
    return ctx


# ── /health ────────────────────────────────────────────────────────────────

class TestHealth:
    def test_basic_returns_simple_ok(self, client):
        import web.app as app_mod
        cur = MagicMock()
        cur.fetchone.return_value = (1,)
        with patch.object(app_mod.db, "_cursor", return_value=_ctx(cur)):
            r = client.get("/health")
        assert r.status_code == 200
        assert r.json() == {"status": "ok"}

    def test_verbose_includes_pool_stats(self, client):
        import web.app as app_mod
        cur = MagicMock()
        cur.fetchone.return_value = (1,)
        with (
            patch.object(app_mod.db, "_cursor", return_value=_ctx(cur)),
            patch.object(app_mod.db, "pool_stats", return_value={"used": 1, "max": 20, "status": "ok"}),
        ):
            r = client.get("/health?verbose=1")
        assert r.status_code == 200
        assert "pool" in r.json()

    def test_returns_503_when_db_query_fails(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "_cursor", side_effect=RuntimeError("dead")):
            r = client.get("/health")
        assert r.status_code == 503


# ── /robots.txt ────────────────────────────────────────────────────────────

def test_robots_txt(client):
    r = client.get("/robots.txt")
    assert r.status_code == 200
    assert "User-agent: *" in r.text
    assert "Sitemap:" in r.text
    assert "Disallow: /admin" in r.text


# ── /google verification ───────────────────────────────────────────────────

def test_google_verification_endpoint(client):
    r = client.get("/google788cae1bbc37be1c.html")
    assert r.status_code == 200
    assert "google-site-verification" in r.text


# ── /sitemap.xml ───────────────────────────────────────────────────────────

class TestSitemap:
    def test_returns_xml(self, client):
        import web.app as app_mod
        cur = MagicMock()
        cur.fetchall.return_value = [("Adams 12",), ("Boulder Valley",)]
        with (
            patch.object(app_mod.db, "_cursor", return_value=_ctx(cur)),
            patch.object(app_mod.db, "get_last_scrape_time",
                         return_value=datetime(2026, 1, 15, tzinfo=timezone.utc)),
        ):
            r = client.get("/sitemap.xml")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("application/xml")
        assert "<urlset" in r.text
        # Standard URLs always present
        assert "/salary-calculator" in r.text


# ── /our-data redirect ─────────────────────────────────────────────────────

def test_our_data_redirect(client):
    r = client.get("/our-data", follow_redirects=False)
    assert r.status_code == 301
    assert r.headers["location"].endswith("/#data")


# ── /ethics, /privacy redirects ────────────────────────────────────────────

@pytest.mark.parametrize("path", ["/ethics", "/privacy"])
def test_legacy_static_pages_redirect(path, client):
    r = client.get(path, follow_redirects=False)
    assert r.status_code in (301, 302, 308)


# ── /salary-calculator ─────────────────────────────────────────────────────

def test_salary_calculator_page_renders(client):
    """Static template page should return 200 with HTML."""
    r = client.get("/salary-calculator")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")


# ── /api/data-coverage ─────────────────────────────────────────────────────

class TestDataCoverage:
    def test_returns_aggregated_stats(self, client):
        import web.app as app_mod

        # Build a sequence of cursor results matching the 5 SQL calls
        # 1) DISTINCT district_name → districts list
        # 2) COUNT district-years
        # 3) COUNT data_points
        # 4) DISTINCT active rules
        # 5) GROUP BY years per district
        cur1 = MagicMock(); cur1.fetchall.return_value = [("Denver Public Schools",), ("Aspen SD 1",)]
        cur2 = MagicMock(); cur2.fetchone.return_value = (5,)
        cur3 = MagicMock(); cur3.fetchone.return_value = (123,)
        cur4 = MagicMock(); cur4.fetchall.return_value = [("Denver Public Schools",)]
        cur5 = MagicMock(); cur5.fetchall.return_value = [("Denver Public Schools", 3), ("Aspen SD 1", 2)]
        cursors = [_ctx(cur1)]

        # All five calls happen inside the SAME _cursor() context manager — so
        # the easiest mock is a single context whose execute() updates the
        # cursor's fetch* return values via call order.
        master_cur = MagicMock()
        execute_order = {"n": 0}
        fetchall_seq = [
            [("Denver Public Schools",), ("Aspen SD 1",)],
            [],  # placeholder for COUNT
            [],  # placeholder for COUNT
            [("Denver Public Schools",)],
            [("Denver Public Schools", 3), ("Aspen SD 1", 2)],
        ]
        fetchone_seq = [None, (5,), (123,), None, None]

        def _execute(*a, **kw):
            execute_order["n"] += 1
            idx = execute_order["n"] - 1
            master_cur.fetchall.return_value = fetchall_seq[idx]
            master_cur.fetchone.return_value = fetchone_seq[idx]

        master_cur.execute.side_effect = _execute
        with patch.object(app_mod.db, "_cursor", return_value=_ctx(master_cur)):
            r = client.get("/api/data-coverage")

        assert r.status_code == 200
        body = r.json()
        # Sanity-check: presence of the keys that make this useful for the UI
        assert "districts" in body
        assert isinstance(body["districts"], list)
        assert any(d["name"] == "Denver Public Schools" for d in body["districts"])
        assert body["stats"]["district_years"] == 5
        assert body["stats"]["data_points"] == 123

    def test_db_error_returns_500(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "_cursor", side_effect=RuntimeError("db dead")):
            r = client.get("/api/data-coverage")
        assert r.status_code == 500
