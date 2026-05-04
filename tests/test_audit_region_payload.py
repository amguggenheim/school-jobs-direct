"""Region & pdf_recoveries attachment in scrape-audit + recent-categorizations.

Targets:
  - /api/admin/scrape-audit `excluded_jobs` list carries a `region` field
    pulled from the per-district region map (target #4).
  - /api/admin/scrape-audit `district_health` rows carry `pdf_recoveries`
    pulled from db.get_active_pdf_recoveries() (target #10 — minimal payload
    assertion since the visual rendering is hard to test headlessly).
  - /api/admin/recent-categorizations attaches a representative `region`
    via the title→district→region join, with sensible empty-string fallback
    when no active job / no region row exists (target #3).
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

_ADMIN_KEY = "test-admin-key-region-payload"


def _make_scrape_result(**overrides):
    r = MagicMock()
    r.total_new_jobs = overrides.get("total_new_jobs", 0)
    r.excluded_jobs = overrides.get("excluded_jobs", [])
    r.missing_location_jobs = overrides.get("missing_location_jobs", [])
    r.zero_job_districts = overrides.get("zero_job_districts", [])
    r.stale_districts = overrides.get("stale_districts", [])
    r.auto_disabled_districts = overrides.get("auto_disabled_districts", [])
    r.url_updated_districts = overrides.get("url_updated_districts", [])
    r.district_job_counts = overrides.get("district_job_counts", {})
    r.district_scrapers = overrides.get("district_scrapers", {})
    r.prev_counts = overrides.get("prev_counts", {})
    r.district_errors = overrides.get("district_errors", {})
    return r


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


# ---------------------------------------------------------------------------
# Excluded jobs region attachment (target #4)
# ---------------------------------------------------------------------------
class TestExcludedJobsRegion:
    def test_excluded_jobs_sourced_from_cache(self, client):
        """The Excluded Jobs panel now sources from title_categorizations
        (durable cache, distinct titles, 7-day window) instead of the
        in-memory result.excluded_jobs. Cache is not district-scoped, so
        district/region come back empty — that's intentional, the cache
        captures historical exclusions across many districts at once.
        Each row carries seen_count + last_seen_at for audit context.
        """
        import web.app as app_mod

        result = _make_scrape_result(
            excluded_jobs=[],
            district_job_counts={},
            prev_counts={},
        )
        mock_db = MagicMock()
        mock_db.count_subscribers.return_value = 0
        mock_db.count_jobs_since.return_value = 0
        mock_db.get_last_scrape_time.return_value = None
        mock_db.get_district_intelligence.return_value = {}
        mock_db.get_districts.return_value = []
        mock_db.get_active_pdf_recoveries.return_value = {}
        mock_db.get_dismissed_missing_locations.return_value = set()
        mock_db.get_excluded_titles_recent.return_value = [
            {
                "title": "paraprofessional - sped",
                "matched_pattern": "!paraprofessional",
                "decided_by_section": "exclusions",
                "seen_count": 47,
                "last_seen_at": "2026-05-03T14:00:00+00:00",
                "source": "regex",
                "region": "Denver Metro",  # most recent active title-match's region
            },
            {
                "title": "head custodian",
                "matched_pattern": "!custodian",
                "decided_by_section": "exclusions",
                "seen_count": 12,
                "last_seen_at": "2026-05-02T08:30:00+00:00",
                "source": "regex",
                "region": "",  # title not seen on any active job → blank
            },
        ]

        orig_result, orig_ts, orig_db = (
            app_mod._last_scrape_result,
            app_mod._last_scrape_timestamp,
            app_mod.db,
        )
        app_mod._last_scrape_result = result
        app_mod._last_scrape_timestamp = "2026-01-01T00:00:00"
        app_mod.db = mock_db
        try:
            r = client.get("/api/admin/scrape-audit", headers=_headers())
            assert r.status_code == 200
            payload = r.json()
            assert mock_db.get_excluded_titles_recent.called
            ej = payload["excluded_jobs"]
            assert len(ej) == 2
            by_title = {x["title"]: x for x in ej}
            para = by_title["paraprofessional - sped"]
            assert para["reason"] == "!paraprofessional"
            assert para["seen_count"] == 47
            assert para["district"] == ""   # cache is not district-scoped
            assert para["region"] == "Denver Metro"  # representative region propagated
            assert para["last_seen_at"] == "2026-05-03T14:00:00+00:00"
            # Title with no active job match → empty region (filter falls open)
            cust = by_title["head custodian"]
            assert cust["region"] == ""
        finally:
            app_mod._last_scrape_result = orig_result
            app_mod._last_scrape_timestamp = orig_ts
            app_mod.db = orig_db


# ---------------------------------------------------------------------------
# District health pdf_recoveries attachment (target #10)
# ---------------------------------------------------------------------------
class TestDistrictHealthPdfRecoveries:
    def test_pdf_recoveries_flow_through(self, client):
        import web.app as app_mod

        result = _make_scrape_result(
            district_job_counts={"Adams 12": 5, "Quiet SD": 3},
            prev_counts={"Adams 12": 5, "Quiet SD": 3},
            district_scrapers={"Adams 12": "applitrack", "Quiet SD": "generic"},
        )
        mock_db = MagicMock()
        mock_db.count_subscribers.return_value = 0
        mock_db.count_jobs_since.return_value = 0
        mock_db.get_last_scrape_time.return_value = None
        mock_db.get_district_intelligence.return_value = {}
        mock_db.get_districts.return_value = [
            {"name": "Adams 12", "region": "Denver Metro"},
            {"name": "Quiet SD", "region": "Denver Metro"},
        ]
        mock_db.get_active_pdf_recoveries.return_value = {
            "Adams 12": [{"id": 1, "url": "https://example.com/a.pdf"}],
        }
        mock_db.get_dismissed_missing_locations.return_value = set()

        orig_result, orig_db = app_mod._last_scrape_result, app_mod.db
        app_mod._last_scrape_result = result
        app_mod.db = mock_db
        try:
            r = client.get("/api/admin/scrape-audit", headers=_headers())
            assert r.status_code == 200
            health = {h["name"]: h for h in r.json()["district_health"]}
            assert health["Adams 12"]["pdf_recoveries"] == [
                {"id": 1, "url": "https://example.com/a.pdf"}
            ]
            # Districts without active recoveries get an empty list, not missing.
            assert health["Quiet SD"]["pdf_recoveries"] == []
        finally:
            app_mod._last_scrape_result = orig_result
            app_mod.db = orig_db

    def test_pdf_recovery_db_error_falls_back_to_empty(self, client):
        import web.app as app_mod

        result = _make_scrape_result(
            district_job_counts={"Adams 12": 5},
            prev_counts={"Adams 12": 5},
            district_scrapers={"Adams 12": "applitrack"},
        )
        mock_db = MagicMock()
        mock_db.count_subscribers.return_value = 0
        mock_db.count_jobs_since.return_value = 0
        mock_db.get_last_scrape_time.return_value = None
        mock_db.get_district_intelligence.return_value = {}
        mock_db.get_districts.return_value = [
            {"name": "Adams 12", "region": "Denver Metro"},
        ]
        mock_db.get_active_pdf_recoveries.side_effect = RuntimeError("db gone")
        mock_db.get_dismissed_missing_locations.return_value = set()

        orig_result, orig_db = app_mod._last_scrape_result, app_mod.db
        app_mod._last_scrape_result = result
        app_mod.db = mock_db
        try:
            r = client.get("/api/admin/scrape-audit", headers=_headers())
            assert r.status_code == 200
            health = r.json()["district_health"]
            assert health[0]["pdf_recoveries"] == []
        finally:
            app_mod._last_scrape_result = orig_result
            app_mod.db = orig_db


# ---------------------------------------------------------------------------
# Recent categorizations region join (target #3)
# ---------------------------------------------------------------------------
class TestRecentCategorizationsRegion:
    def _mock_cursor_returning(self, rows):
        """Build a cursor mock that yields `rows` from fetchall()."""
        cur = MagicMock()
        cur.__enter__ = MagicMock(return_value=cur)
        cur.__exit__ = MagicMock(return_value=False)
        cur.fetchall.return_value = rows
        return cur

    def test_region_attached_per_row(self, client):
        import web.app as app_mod

        decided_at = datetime(2026, 4, 20, tzinfo=timezone.utc)
        # Cursor row order matches the SELECT in the route:
        # title_lower, category, source, matched_pattern, decided_by_section,
        # decided_at, seen_count, region
        rows = [
            ("math teacher", "secondary", "regex", "math teacher", "secondary",
             decided_at, 12, "Denver Metro"),
            ("orphan title", "elementary", "regex", "elementary", "elementary",
             decided_at, 3, None),  # district has no region row → empty string
            ("no-jobs title", "sped/interventionist", "regex", "sped", "sped/interventionist",
             decided_at, 1, None),  # no active job → no rep district → region ""
        ]

        cur = self._mock_cursor_returning(rows)
        mock_db = MagicMock()
        mock_db._cursor.return_value = cur

        orig_db = app_mod.db
        app_mod.db = mock_db
        try:
            r = client.get("/api/admin/recent-categorizations", headers=_headers())
            assert r.status_code == 200
            payload = r.json()
            assert payload["total"] == 3
            # Flatten back to a single list to check region attachment.
            all_titles = [t for cat in payload["categories"] for t in cat["titles"]]
            by_title = {t["title"]: t for t in all_titles}
            assert by_title["math teacher"]["region"] == "Denver Metro"
            # NULL region from DB should surface as "" (not "null", not None).
            assert by_title["orphan title"]["region"] == ""
            assert by_title["no-jobs title"]["region"] == ""
        finally:
            app_mod.db = orig_db

    def test_db_error_returns_500_with_error(self, client):
        import web.app as app_mod

        mock_db = MagicMock()
        mock_db._cursor.side_effect = RuntimeError("query died")
        orig_db = app_mod.db
        app_mod.db = mock_db
        try:
            r = client.get("/api/admin/recent-categorizations", headers=_headers())
            assert r.status_code == 500
            assert "error" in r.json()
        finally:
            app_mod.db = orig_db
