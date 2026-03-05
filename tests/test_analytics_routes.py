"""
Tests for web/routes/analytics.py — covers all 12 analytics endpoints.

Endpoints covered:
  GET  /api/admin/analytics
  GET  /api/analytics/jobs-by-district
  GET  /api/analytics/posting-trends
  GET  /api/analytics/top-titles
  GET  /api/analytics/top-categories
  GET  /api/analytics/district-history
  GET  /api/admin/subscribers
  GET  /api/analytics/subscriber-growth
  GET  /api/analytics/salary-comparison
  GET  /api/analytics/job-lifecycle
  POST /api/analytics/ask
  GET  /api/analytics/starter-questions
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
HEADERS = {"x-admin-key": _ADMIN_KEY}
NO_HEADERS: dict[str, str] = {}


# ---------------------------------------------------------------------------
# Module-scoped client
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


# =============================================================================
# GET /api/admin/analytics
# =============================================================================

class TestAdminAnalytics:

    def test_requires_admin_key(self, client):
        r = client.get("/api/admin/analytics", headers=NO_HEADERS)
        assert r.status_code == 403

    def test_returns_200_with_stats(self, client):
        import web.app as app_mod
        with (
            patch.object(app_mod.db, "get_pageview_stats", return_value={"daily": [], "total_views": 0}),
            patch.object(app_mod.db, "count_subscribers", return_value=42),
            patch.object(app_mod.db, "count_jobs_since", return_value=100),
        ):
            r = client.get("/api/admin/analytics?days=30", headers=HEADERS)
        assert r.status_code == 200
        data = r.json()
        assert "total_subscribers" in data
        assert data["total_subscribers"] == 42
        assert "active_jobs" in data
        assert data["active_jobs"] == 100

    def test_subscriber_count_failure_defaults_to_zero(self, client):
        import web.app as app_mod
        with (
            patch.object(app_mod.db, "get_pageview_stats", return_value={}),
            patch.object(app_mod.db, "count_subscribers", side_effect=Exception("DB error")),
            patch.object(app_mod.db, "count_jobs_since", return_value=0),
        ):
            r = client.get("/api/admin/analytics", headers=HEADERS)
        assert r.status_code == 200
        assert r.json()["total_subscribers"] == 0


# =============================================================================
# GET /api/analytics/jobs-by-district
# =============================================================================

class TestJobsByDistrict:

    def test_requires_admin_key(self, client):
        r = client.get("/api/analytics/jobs-by-district", headers=NO_HEADERS)
        assert r.status_code == 403

    def test_returns_200(self, client):
        import web.app as app_mod
        payload = [{"district": "Denver Public Schools", "count": 15}]
        with patch.object(app_mod.db, "get_jobs_by_district", return_value=payload):
            r = client.get("/api/analytics/jobs-by-district?days=90", headers=HEADERS)
        assert r.status_code == 200
        assert r.json() == payload

    def test_passes_date_range_params(self, client):
        import web.app as app_mod
        captured = {}
        def _capture(days, start_date, end_date):
            captured.update(days=days, start_date=start_date, end_date=end_date)
            return []
        with patch.object(app_mod.db, "get_jobs_by_district", side_effect=_capture):
            client.get(
                "/api/analytics/jobs-by-district?start_date=2024-07-01&end_date=2025-07-01",
                headers=HEADERS,
            )
        assert captured["start_date"] == "2024-07-01"
        assert captured["end_date"] == "2025-07-01"

    def test_days_param_out_of_range_rejected(self, client):
        r = client.get("/api/analytics/jobs-by-district?days=9999", headers=HEADERS)
        assert r.status_code == 422


# =============================================================================
# GET /api/analytics/posting-trends
# =============================================================================

class TestPostingTrends:

    def test_requires_admin_key(self, client):
        r = client.get("/api/analytics/posting-trends", headers=NO_HEADERS)
        assert r.status_code == 403

    def test_returns_200(self, client):
        import web.app as app_mod
        payload = [{"date": "2025-01-01", "count": 5}]
        with patch.object(app_mod.db, "get_posting_trends", return_value=payload):
            r = client.get("/api/analytics/posting-trends", headers=HEADERS)
        assert r.status_code == 200
        assert r.json() == payload

    def test_date_range_params_forwarded(self, client):
        import web.app as app_mod
        captured = {}
        def _capture(days, start_date, end_date, district=None):
            captured.update(start=start_date, end=end_date)
            return []
        with patch.object(app_mod.db, "get_posting_trends", side_effect=_capture):
            client.get(
                "/api/analytics/posting-trends?start_date=2024-08-01&end_date=2025-06-01",
                headers=HEADERS,
            )
        assert captured["start"] == "2024-08-01"
        assert captured["end"] == "2025-06-01"


# =============================================================================
# GET /api/analytics/top-titles
# =============================================================================

class TestTopTitles:

    def test_requires_admin_key(self, client):
        r = client.get("/api/analytics/top-titles", headers=NO_HEADERS)
        assert r.status_code == 403

    def test_returns_200(self, client):
        import web.app as app_mod
        payload = [{"title": "Elementary Teacher", "count": 30}]
        with patch.object(app_mod.db, "get_top_job_titles", return_value=payload):
            r = client.get("/api/analytics/top-titles", headers=HEADERS)
        assert r.status_code == 200
        assert r.json() == payload

    def test_limit_param_forwarded(self, client):
        import web.app as app_mod
        captured = {}
        def _capture(days, limit, start_date, end_date):
            captured["limit"] = limit
            return []
        with patch.object(app_mod.db, "get_top_job_titles", side_effect=_capture):
            client.get("/api/analytics/top-titles?limit=5", headers=HEADERS)
        assert captured["limit"] == 5

    def test_limit_out_of_range_rejected(self, client):
        r = client.get("/api/analytics/top-titles?limit=999", headers=HEADERS)
        assert r.status_code == 422


# =============================================================================
# GET /api/analytics/top-categories
# =============================================================================

class TestTopCategories:

    def test_requires_admin_key(self, client):
        r = client.get("/api/analytics/top-categories", headers=NO_HEADERS)
        assert r.status_code == 403

    def test_returns_200(self, client):
        import web.app as app_mod
        payload = [{"category": "elementary", "count": 40}]
        with patch.object(app_mod.db, "get_top_categories", return_value=payload):
            r = client.get("/api/analytics/top-categories", headers=HEADERS)
        assert r.status_code == 200
        assert r.json() == payload


# =============================================================================
# GET /api/analytics/district-history
# =============================================================================

class TestDistrictHistory:

    def test_requires_admin_key(self, client):
        r = client.get(
            "/api/analytics/district-history?district=Denver",
            headers=NO_HEADERS,
        )
        assert r.status_code == 403

    def test_district_param_required(self, client):
        r = client.get("/api/analytics/district-history", headers=HEADERS)
        assert r.status_code == 422

    def test_returns_200(self, client):
        import web.app as app_mod
        payload = [{"month": "2025-01", "count": 8}]
        with patch.object(app_mod.db, "get_district_posting_history", return_value=payload):
            r = client.get(
                "/api/analytics/district-history?district=Denver&months=6",
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert r.json() == payload

    def test_months_param_forwarded(self, client):
        import web.app as app_mod
        captured = {}
        def _capture(district, months):
            captured["months"] = months
            return []
        with patch.object(app_mod.db, "get_district_posting_history", side_effect=_capture):
            client.get(
                "/api/analytics/district-history?district=Denver&months=24",
                headers=HEADERS,
            )
        assert captured["months"] == 24


# =============================================================================
# GET /api/admin/subscribers
# =============================================================================

class TestAdminSubscribers:

    def test_requires_admin_key(self, client):
        r = client.get("/api/admin/subscribers", headers=NO_HEADERS)
        assert r.status_code == 403

    def test_returns_list(self, client):
        import web.app as app_mod
        rows = [{"email": "test@example.com", "created_at": None}]
        with patch.object(app_mod.db, "get_all_subscribers", return_value=rows):
            r = client.get("/api/admin/subscribers", headers=HEADERS)
        assert r.status_code == 200
        assert r.json()[0]["email"] == "test@example.com"

    def test_datetime_fields_serialized_to_string(self, client):
        from datetime import datetime, timezone
        import web.app as app_mod
        dt = datetime(2025, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
        rows = [{"email": "a@b.com", "created_at": dt}]
        with patch.object(app_mod.db, "get_all_subscribers", return_value=rows):
            r = client.get("/api/admin/subscribers", headers=HEADERS)
        assert r.status_code == 200
        data = r.json()
        assert isinstance(data[0]["created_at"], str)

    def test_empty_list(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_all_subscribers", return_value=[]):
            r = client.get("/api/admin/subscribers", headers=HEADERS)
        assert r.status_code == 200
        assert r.json() == []


# =============================================================================
# GET /api/analytics/subscriber-growth
# =============================================================================

class TestSubscriberGrowth:

    def test_requires_admin_key(self, client):
        r = client.get("/api/analytics/subscriber-growth", headers=NO_HEADERS)
        assert r.status_code == 403

    def test_returns_200(self, client):
        import web.app as app_mod
        payload = [{"date": "2025-01-01", "signups": 3}]
        with patch.object(app_mod.db, "get_subscriber_growth", return_value=payload):
            r = client.get("/api/analytics/subscriber-growth?days=30", headers=HEADERS)
        assert r.status_code == 200
        assert r.json() == payload

    def test_days_out_of_range_rejected(self, client):
        r = client.get("/api/analytics/subscriber-growth?days=10000", headers=HEADERS)
        assert r.status_code == 422


# =============================================================================
# GET /api/analytics/salary-comparison
# =============================================================================

class TestSalaryComparison:

    def test_requires_admin_key(self, client):
        r = client.get("/api/analytics/salary-comparison", headers=NO_HEADERS)
        assert r.status_code == 403

    def test_returns_200(self, client):
        import web.app as app_mod
        payload = [{"district": "Denver Public Schools", "salary": 42000}]
        with patch.object(app_mod.db, "get_salary_comparison", return_value=payload):
            r = client.get("/api/analytics/salary-comparison?lane=BA&experience=0", headers=HEADERS)
        assert r.status_code == 200
        assert r.json() == payload

    def test_defaults_applied(self, client):
        import web.app as app_mod
        captured = {}
        def _capture(lane, experience, *a):
            captured.update(lane=lane, experience=experience)
            return []
        with patch.object(app_mod.db, "get_salary_comparison", side_effect=_capture):
            client.get("/api/analytics/salary-comparison", headers=HEADERS)
        assert captured["lane"] == "BA"
        assert captured["experience"] == 0

    def test_experience_out_of_range_rejected(self, client):
        r = client.get("/api/analytics/salary-comparison?experience=99", headers=HEADERS)
        assert r.status_code == 422


# =============================================================================
# GET /api/analytics/job-lifecycle
# =============================================================================

class TestJobLifecycle:

    def test_requires_admin_key(self, client):
        r = client.get("/api/analytics/job-lifecycle", headers=NO_HEADERS)
        assert r.status_code == 403

    def test_returns_200_all_districts(self, client):
        import web.app as app_mod
        payload = {"active": 500, "inactive": 1200, "avg_days": 14.5}
        with patch.object(app_mod.db, "get_job_lifecycle_stats", return_value=payload):
            r = client.get("/api/analytics/job-lifecycle", headers=HEADERS)
        assert r.status_code == 200
        assert r.json() == payload

    def test_district_param_forwarded(self, client):
        import web.app as app_mod
        captured = {}
        def _capture(district):
            captured["district"] = district
            return {}
        with patch.object(app_mod.db, "get_job_lifecycle_stats", side_effect=_capture):
            client.get(
                "/api/analytics/job-lifecycle?district=Aurora",
                headers=HEADERS,
            )
        assert captured["district"] == "Aurora"


# =============================================================================
# GET /api/analytics/starter-questions
# =============================================================================

class TestStarterQuestions:

    def test_requires_admin_key(self, client):
        r = client.get("/api/analytics/starter-questions", headers=NO_HEADERS)
        assert r.status_code == 403

    def test_returns_list_of_strings(self, client):
        r = client.get("/api/analytics/starter-questions", headers=HEADERS)
        assert r.status_code == 200
        data = r.json()
        assert "questions" in data
        assert isinstance(data["questions"], list)
        assert len(data["questions"]) > 0
        assert all(isinstance(q, str) for q in data["questions"])


# =============================================================================
# POST /api/analytics/ask
# =============================================================================

class TestAnalyticsAsk:

    def _mock_picker(self, query_id="jobs_by_district", params=None):
        return {"query_id": query_id, "params": params or {}, "explanation": "Test explanation"}

    def test_requires_admin_key(self, client):
        r = client.post(
            "/api/analytics/ask",
            json={"question": "How many jobs?"},
            headers=NO_HEADERS,
        )
        assert r.status_code == 403

    def test_requires_question(self, client):
        r = client.post(
            "/api/analytics/ask",
            json={"question": ""},
            headers=HEADERS,
        )
        assert r.status_code == 400

    def test_question_too_long_rejected(self, client):
        r = client.post(
            "/api/analytics/ask",
            json={"question": "x" * 501},
            headers=HEADERS,
        )
        assert r.status_code == 400

    def test_returns_query_result(self, client):
        import web.app as app_mod
        db_result = [{"district": "Denver", "count": 10}]
        with (
            patch("web.routes.analytics._run_query_picker",
                  return_value=self._mock_picker("jobs_by_district")),
            patch.object(app_mod.db, "get_jobs_by_district", return_value=db_result),
        ):
            r = client.post(
                "/api/analytics/ask",
                json={"question": "Which districts posted the most jobs?"},
                headers=HEADERS,
            )
        assert r.status_code == 200
        data = r.json()
        assert data["query_id"] == "jobs_by_district"
        assert data["data"] == db_result
        assert "starter_questions" in data
        assert "explanation" in data

    def test_unknown_query_id_returns_422(self, client):
        with patch("web.routes.analytics._run_query_picker",
                   return_value={"query_id": "totally_fake_query", "params": {}, "explanation": ""}):
            r = client.post(
                "/api/analytics/ask",
                json={"question": "something"},
                headers=HEADERS,
            )
        assert r.status_code == 422

    def test_params_coerced_to_expected_types(self, client):
        import web.app as app_mod
        captured = {}
        def _capture(days, start_date, end_date):
            captured["days"] = days
            return []
        with (
            patch("web.routes.analytics._run_query_picker",
                  return_value=self._mock_picker("jobs_by_district", {"days": "60"})),
            patch.object(app_mod.db, "get_jobs_by_district", side_effect=_capture),
        ):
            client.post(
                "/api/analytics/ask",
                json={"question": "Jobs last 60 days"},
                headers=HEADERS,
            )
        assert captured["days"] == 60  # coerced from str "60" to int 60

    def test_district_disambiguation_returned_on_multiple_matches(self, client):
        import web.app as app_mod
        with (
            patch("web.routes.analytics._run_query_picker",
                  return_value=self._mock_picker("district_history", {"district": "cherry"})),
            patch.object(app_mod.db, "fuzzy_match_district",
                         return_value=["Cherry Creek Schools", "Cherry Hills Village"]),
        ):
            r = client.post(
                "/api/analytics/ask",
                json={"question": "Show cherry posting history"},
                headers=HEADERS,
            )
        assert r.status_code == 200
        data = r.json()
        assert "disambiguation" in data
        assert data["data"] is None

    def test_district_no_match_returns_error_field(self, client):
        import web.app as app_mod
        with (
            patch("web.routes.analytics._run_query_picker",
                  return_value=self._mock_picker("district_history", {"district": "xyznonexistent"})),
            patch.object(app_mod.db, "fuzzy_match_district", return_value=[]),
        ):
            r = client.post(
                "/api/analytics/ask",
                json={"question": "Show xyznonexistent history"},
                headers=HEADERS,
            )
        assert r.status_code == 200
        data = r.json()
        assert "error" in data
        assert data["data"] is None

    def test_district_single_match_resolved_silently(self, client):
        import web.app as app_mod
        captured = {}
        def _capture(district, months):
            captured["district"] = district
            return []
        with (
            patch("web.routes.analytics._run_query_picker",
                  return_value=self._mock_picker("district_history", {"district": "cherry"})),
            patch.object(app_mod.db, "fuzzy_match_district", return_value=["Cherry Creek Schools"]),
            patch.object(app_mod.db, "get_district_posting_history", side_effect=_capture),
        ):
            r = client.post(
                "/api/analytics/ask",
                json={"question": "Show cherry posting history"},
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert captured["district"] == "Cherry Creek Schools"
        assert "disambiguation" not in r.json()

    def test_gemini_unavailable_returns_502(self, client):
        from fastapi import HTTPException
        with patch("web.routes.analytics._run_query_picker",
                   side_effect=HTTPException(status_code=502, detail="Analytics query service unavailable.")):
            r = client.post(
                "/api/analytics/ask",
                json={"question": "How many jobs?"},
                headers=HEADERS,
            )
        assert r.status_code == 502
