"""Smoke + happy-path tests for `web/routes/reports.py`.

We don't validate HTML/PDF byte content — we just exercise the route
flow with mocked DB so all the SQL helpers run end-to-end. PDFs are
mocked at `_html_to_pdf` to skip Playwright/WeasyPrint.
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

_ADMIN_KEY = "test-admin-key-reports"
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


def _ctx(cur):
    ctx = MagicMock()
    ctx.__enter__ = lambda s: cur
    ctx.__exit__ = MagicMock(return_value=False)
    return ctx


def _multi_response_db(responses):
    """Build a fake `db` whose `_cursor()` cycles through preset fetch responses.

    `responses` is a list of (fetchall, fetchone) per cursor invocation.
    """
    db = MagicMock()
    cursors = []
    for fa, fo in responses:
        cur = MagicMock()
        cur.fetchall.return_value = fa
        cur.fetchone.return_value = fo
        cursors.append(_ctx(cur))
    iterator = iter(cursors)

    def _cursor():
        try:
            return next(iterator)
        except StopIteration:
            # Default permissive cursor for any extra calls
            cur = MagicMock()
            cur.fetchall.return_value = []
            cur.fetchone.return_value = None
            return _ctx(cur)

    db._cursor.side_effect = _cursor
    return db


# ── /api/admin/reports/regions ─────────────────────────────────────────────

class TestRegionsEndpoint:
    def test_returns_distinct_regions(self, client):
        import web.app as app_mod
        cur = MagicMock()
        cur.fetchall.return_value = [("Denver Metro",), ("Northern CO",)]
        with patch.object(app_mod.db, "_cursor", return_value=_ctx(cur)):
            r = client.get("/api/admin/reports/regions", headers=HEADERS)
        assert r.status_code == 200
        body = r.json()
        assert "regions" in body
        assert "Denver Metro" in body["regions"]

    def test_unauthenticated_returns_403(self, client):
        r = client.get("/api/admin/reports/regions")
        assert r.status_code in (401, 403)


# ── /api/admin/reports/metro-jobs (HTML + PDF) ─────────────────────────────

class TestMetroJobsReport:
    def test_no_districts_returns_simple_html(self, client):
        """Region with no districts returns a 'no districts found' HTML stub."""
        import web.app as app_mod
        # Single fake DB where region lookup returns []
        cur = MagicMock()
        cur.fetchall.return_value = []
        with patch.object(app_mod.db, "_cursor", return_value=_ctx(cur)):
            r = client.get(
                "/api/admin/reports/metro-jobs?region=Imaginary",
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert "No districts found" in r.text

    def test_full_report_html(self, client):
        import web.app as app_mod
        # Cursor sequence inside _generate_jobs_report:
        #   1) _get_region_districts → districts list
        #   2) _jobs_active_by_district → [(district, count), ...]
        #   3) _jobs_top_categories → [(cat, count), ...]
        #   4) _jobs_velocity → row(week, month)
        #   5) _jobs_fill_rate → row(removed_30, still_open)
        responses = [
            ([("DistA",), ("DistB",)], None),               # regions
            ([("DistA", 7), ("DistB", 3)], None),           # active by district
            ([("elementary", 5), ("secondary", 5)], None),  # top categories
            ([], (4, 12)),                                  # velocity
            ([], (8, 10)),                                  # fill rate
        ]
        fake_db = _multi_response_db(responses)
        with patch.object(app_mod, "db", fake_db):
            r = client.get(
                "/api/admin/reports/metro-jobs?region=Denver Metro",
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert "State of the Metro" in r.text
        assert "DistA" in r.text
        assert "elementary" in r.text

    def test_pdf_endpoint(self, client):
        """PDF route should return a StreamingResponse with PDF bytes."""
        import web.app as app_mod
        responses = [
            ([("DistA",)], None),
            ([("DistA", 1)], None),
            ([("elementary", 1)], None),
            ([], (0, 0)),
            ([], (0, 0)),
        ]
        fake_db = _multi_response_db(responses)
        with (
            patch.object(app_mod, "db", fake_db),
            patch("web.routes.reports._html_to_pdf", return_value=b"%PDF-1.4 fake"),
        ):
            r = client.get(
                "/api/admin/reports/metro-jobs/pdf?region=Denver Metro",
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert r.headers["content-type"] == "application/pdf"
        assert r.content.startswith(b"%PDF")


# ── /api/admin/reports/metro-salary (HTML + PDF) ───────────────────────────

class TestMetroSalaryReport:
    def test_no_districts_returns_stub(self, client):
        import web.app as app_mod
        cur = MagicMock()
        cur.fetchall.return_value = []
        with patch.object(app_mod.db, "_cursor", return_value=_ctx(cur)):
            r = client.get(
                "/api/admin/reports/metro-salary?region=NoneSuch",
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert "No districts found" in r.text


# ── /api/admin/reports/state-of-metro (legacy) ─────────────────────────────

class TestLegacyStateOfMetro:
    def test_returns_pdf(self, client):
        with (
            patch("web.routes.reports._generate_metro_report", return_value="<html></html>"),
            patch("web.routes.reports._html_to_pdf", return_value=b"%PDF-1.4 x"),
        ):
            r = client.get("/api/admin/reports/state-of-metro", headers=HEADERS)
        assert r.status_code == 200
        assert r.headers["content-type"] == "application/pdf"

    def test_500_on_generation_error(self, client):
        with patch(
            "web.routes.reports._generate_metro_report",
            side_effect=RuntimeError("template missing"),
        ):
            r = client.get("/api/admin/reports/state-of-metro", headers=HEADERS)
        assert r.status_code == 500


# ── /api/admin/reports/salary-longitudinal ─────────────────────────────────

class TestSalaryLongitudinal:
    def test_html_endpoint_handles_generation_failure(self, client):
        with patch(
            "web.routes.reports._generate_longitudinal_report",
            side_effect=RuntimeError("data missing"),
        ):
            r = client.get(
                "/api/admin/reports/salary-longitudinal",
                headers=HEADERS,
            )
        assert r.status_code == 500


# ── /api/admin/reports/custom-salary ───────────────────────────────────────

class TestCustomSalary:
    def test_unauthenticated_returns_403(self, client):
        r = client.post("/api/admin/reports/custom-salary", json={})
        assert r.status_code in (401, 403)

    def test_missing_districts_returns_400(self, client):
        r = client.post(
            "/api/admin/reports/custom-salary",
            headers=HEADERS,
            json={"districts": [], "year_from": 2020, "year_to": 2025},
        )
        # Implementation may return 400 or 422 for empty input
        assert r.status_code in (400, 422)


class TestCustomJobs:
    def test_unauthenticated_returns_403(self, client):
        r = client.post("/api/admin/reports/custom-jobs", json={})
        assert r.status_code in (401, 403)


# ── /api/admin/reports/salary-years ────────────────────────────────────────

class TestSalaryYears:
    def test_unauthenticated_returns_403(self, client):
        r = client.get("/api/admin/reports/salary-years")
        assert r.status_code in (401, 403)
