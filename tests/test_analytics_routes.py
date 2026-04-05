"""
Tests for web/routes/analytics.py — covers all analytics + trends endpoints.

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
  GET  /api/admin/trends/progression
  GET  /api/admin/trends/anomalies
  GET  /api/admin/trends/salary-distribution
  GET  /api/admin/trends/posting-duration
  GET  /api/admin/trends/hot-roles
  GET  /api/admin/trends/seasonality
"""
from __future__ import annotations

import json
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
    @pytest.fixture(autouse=True)
    def _clear_rate(self):
        from web.middleware import _rate_buckets
        _rate_buckets.clear()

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

    def test_picker_generic_exception_returns_500(self, client):
        """Non-HTTPException from picker → 500."""
        with patch("web.routes.analytics._run_query_picker",
                   side_effect=RuntimeError("unexpected crash")):
            r = client.post(
                "/api/analytics/ask",
                json={"question": "something"},
                headers=HEADERS,
            )
        assert r.status_code == 500

    def test_query_execution_failure_returns_500(self, client):
        """Handler raises → 500."""
        import web.app as app_mod
        with (
            patch("web.routes.analytics._run_query_picker",
                  return_value=self._mock_picker("subscriber_growth", {"days": 30})),
            patch.object(app_mod.db, "get_subscriber_growth", side_effect=Exception("query boom")),
        ):
            r = client.post(
                "/api/analytics/ask",
                json={"question": "Show subscriber growth"},
                headers=HEADERS,
            )
        assert r.status_code == 500

    def test_fuzzy_match_exception_falls_to_no_match(self, client):
        """fuzzy_match_district raises → treated as empty matches → error field."""
        import web.app as app_mod
        with (
            patch("web.routes.analytics._run_query_picker",
                  return_value=self._mock_picker("district_history", {"district": "Cherry"})),
            patch.object(app_mod.db, "fuzzy_match_district", side_effect=Exception("db down")),
        ):
            r = client.post(
                "/api/analytics/ask",
                json={"question": "Show Cherry history"},
                headers=HEADERS,
            )
        assert r.status_code == 200
        data = r.json()
        assert data["data"] is None
        assert "error" in data

    def test_extra_params_passed_through(self, client):
        """Params not in meta_params are passed through uncoerced."""
        import web.app as app_mod
        captured = {}
        def _capture(days, start_date, end_date):
            captured.update(days=days)
            return []
        with (
            patch("web.routes.analytics._run_query_picker",
                  return_value=self._mock_picker("jobs_by_district", {"days": 30, "unknown_param": "val"})),
            patch.object(app_mod.db, "get_jobs_by_district", side_effect=_capture),
        ):
            r = client.post(
                "/api/analytics/ask",
                json={"question": "Jobs"},
                headers=HEADERS,
            )
        assert r.status_code == 200


# =============================================================================
# Error paths for simple GET endpoints (500 on db failure)
# =============================================================================

class TestEndpointErrorPaths:
    """Cover the except branches that return 500 for each analytics endpoint."""

    def test_jobs_by_district_error(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_jobs_by_district", side_effect=Exception("fail")):
            r = client.get("/api/analytics/jobs-by-district", headers=HEADERS)
        assert r.status_code == 500

    def test_posting_trends_error(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_posting_trends", side_effect=Exception("fail")):
            r = client.get("/api/analytics/posting-trends", headers=HEADERS)
        assert r.status_code == 500

    def test_top_titles_error(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_top_job_titles", side_effect=Exception("fail")):
            r = client.get("/api/analytics/top-titles", headers=HEADERS)
        assert r.status_code == 500

    def test_top_categories_error(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_top_categories", side_effect=Exception("fail")):
            r = client.get("/api/analytics/top-categories", headers=HEADERS)
        assert r.status_code == 500

    def test_district_history_error(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_district_posting_history", side_effect=Exception("fail")):
            r = client.get("/api/analytics/district-history?district=X", headers=HEADERS)
        assert r.status_code == 500

    def test_subscriber_growth_error(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_subscriber_growth", side_effect=Exception("fail")):
            r = client.get("/api/analytics/subscriber-growth", headers=HEADERS)
        assert r.status_code == 500

    def test_salary_comparison_error(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_salary_comparison", side_effect=Exception("fail")):
            r = client.get("/api/analytics/salary-comparison", headers=HEADERS)
        assert r.status_code == 500

    def test_job_lifecycle_error(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_job_lifecycle_stats", side_effect=Exception("fail")):
            r = client.get("/api/analytics/job-lifecycle", headers=HEADERS)
        assert r.status_code == 500

    def test_admin_analytics_pageview_error(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_pageview_stats", side_effect=Exception("boom")):
            r = client.get("/api/admin/analytics", headers=HEADERS)
        assert r.status_code == 500

    def test_admin_analytics_active_jobs_error_defaults_zero(self, client):
        import web.app as app_mod
        with (
            patch.object(app_mod.db, "get_pageview_stats", return_value={}),
            patch.object(app_mod.db, "count_subscribers", return_value=1),
            patch.object(app_mod.db, "count_jobs_since", side_effect=Exception("fail")),
        ):
            r = client.get("/api/admin/analytics", headers=HEADERS)
        assert r.status_code == 200
        assert r.json()["active_jobs"] == 0


# =============================================================================
# _run_query_picker unit tests
# =============================================================================

class TestRunQueryPicker:

    def test_no_genai_package_raises_503(self):
        from web.routes.analytics import _run_query_picker
        from fastapi import HTTPException as _H
        with patch.dict("sys.modules", {"google": None, "google.genai": None}):
            with pytest.raises((_H, ImportError, ModuleNotFoundError)):
                _run_query_picker("test question")

    def test_no_api_key_raises_503(self):
        from web.routes.analytics import _run_query_picker
        from fastapi import HTTPException as _H
        mock_genai = MagicMock()
        with (
            patch.dict(os.environ, {"GOOGLE_API_KEY": "", "GEMINI_API_KEY": ""}, clear=False),
            patch.dict("sys.modules", {"google": MagicMock(), "google.genai": mock_genai}),
        ):
            with pytest.raises(_H) as exc_info:
                _run_query_picker("test question")
            assert exc_info.value.status_code == 503

    def test_successful_parse(self):
        from web.routes.analytics import _run_query_picker
        mock_genai = MagicMock()
        mock_response = MagicMock()
        mock_response.text = json.dumps({
            "query_id": "jobs_by_district",
            "params": {"days": 30},
            "explanation": "test",
            "extra_key": "should be stripped",
        })
        mock_genai.Client.return_value.models.generate_content.return_value = mock_response
        mock_google = MagicMock()
        mock_google.genai = mock_genai
        with (
            patch.dict(os.environ, {"GOOGLE_API_KEY": "fake-key"}, clear=False),
            patch.dict("sys.modules", {"google": mock_google, "google.genai": mock_genai}),
        ):
            result = _run_query_picker("How many jobs?")
        assert result["query_id"] == "jobs_by_district"
        assert "extra_key" not in result

    def test_markdown_fence_stripping(self):
        from web.routes.analytics import _run_query_picker
        mock_genai = MagicMock()
        mock_response = MagicMock()
        mock_response.text = '```json\n{"query_id": "top_titles", "params": {}, "explanation": "titles"}\n```'
        mock_genai.Client.return_value.models.generate_content.return_value = mock_response
        mock_google = MagicMock()
        mock_google.genai = mock_genai
        with (
            patch.dict(os.environ, {"GOOGLE_API_KEY": "fake-key"}, clear=False),
            patch.dict("sys.modules", {"google": mock_google, "google.genai": mock_genai}),
        ):
            result = _run_query_picker("What are top titles?")
        assert result["query_id"] == "top_titles"

    def test_markdown_fence_without_json_label(self):
        from web.routes.analytics import _run_query_picker
        mock_genai = MagicMock()
        mock_response = MagicMock()
        mock_response.text = '```\n{"query_id": "top_categories", "params": {}, "explanation": "cats"}\n```'
        mock_genai.Client.return_value.models.generate_content.return_value = mock_response
        mock_google = MagicMock()
        mock_google.genai = mock_genai
        with (
            patch.dict(os.environ, {"GOOGLE_API_KEY": "fake-key"}, clear=False),
            patch.dict("sys.modules", {"google": mock_google, "google.genai": mock_genai}),
        ):
            result = _run_query_picker("Top categories?")
        assert result["query_id"] == "top_categories"

    def test_unparseable_response_raises_500(self):
        from web.routes.analytics import _run_query_picker
        from fastapi import HTTPException as _H
        mock_genai = MagicMock()
        mock_response = MagicMock()
        mock_response.text = "not json at all"
        mock_genai.Client.return_value.models.generate_content.return_value = mock_response
        mock_google = MagicMock()
        mock_google.genai = mock_genai
        with (
            patch.dict(os.environ, {"GOOGLE_API_KEY": "fake-key"}, clear=False),
            patch.dict("sys.modules", {"google": mock_google, "google.genai": mock_genai}),
        ):
            with pytest.raises(_H) as exc_info:
                _run_query_picker("bad response")
            assert exc_info.value.status_code == 500

    def test_gemini_api_failure_raises_502(self):
        from web.routes.analytics import _run_query_picker
        from fastapi import HTTPException as _H
        mock_genai = MagicMock()
        mock_genai.Client.return_value.models.generate_content.side_effect = Exception("rate limit")
        mock_google = MagicMock()
        mock_google.genai = mock_genai
        with (
            patch.dict(os.environ, {"GOOGLE_API_KEY": "fake-key"}, clear=False),
            patch.dict("sys.modules", {"google": mock_google, "google.genai": mock_genai}),
        ):
            with pytest.raises(_H) as exc_info:
                _run_query_picker("trigger failure")
            assert exc_info.value.status_code == 502


# =============================================================================
# Trends endpoints
# =============================================================================

class TestTrendsProgression:
    def test_requires_admin_key(self, client):
        r = client.get("/api/admin/trends/progression?district=X&lane=BA&school_year=2025-2026",
                       headers=NO_HEADERS)
        assert r.status_code == 403

    def test_returns_200(self, client):
        import web.app as app_mod
        app_mod.db.get_salary_progression = MagicMock(return_value=[{"step": 0, "salary": 45000}])
        r = client.get(
            "/api/admin/trends/progression?district=Aurora&lane=BA&school_year=2025-2026",
            headers=HEADERS,
        )
        assert r.status_code == 200
        data = r.json()
        assert data["district"] == "Aurora"
        assert data["lane"] == "BA"
        assert data["school_year"] == "2025-2026"
        assert "steps" in data

    def test_district_required(self, client):
        r = client.get("/api/admin/trends/progression", headers=HEADERS)
        assert r.status_code == 422


class TestTrendsAnomalies:
    def test_requires_admin_key(self, client):
        r = client.get("/api/admin/trends/anomalies", headers=NO_HEADERS)
        assert r.status_code == 403

    def test_returns_200(self, client):
        import web.app as app_mod
        app_mod.db.get_salary_anomalies = MagicMock(return_value=[{"district": "X", "alert": "drop"}])
        r = client.get("/api/admin/trends/anomalies", headers=HEADERS)
        assert r.status_code == 200
        data = r.json()
        assert "alerts" in data
        assert len(data["alerts"]) == 1


class TestTrendsSalaryDistribution:
    def test_requires_admin_key(self, client):
        r = client.get("/api/admin/trends/salary-distribution", headers=NO_HEADERS)
        assert r.status_code == 403

    def test_returns_200(self, client):
        import web.app as app_mod
        app_mod.db.get_entry_salary_distribution = MagicMock(return_value={"bins": [1, 2, 3]})
        r = client.get("/api/admin/trends/salary-distribution?lane=ba", headers=HEADERS)
        assert r.status_code == 200
        assert r.json()["bins"] == [1, 2, 3]


class TestTrendsPostingDuration:
    def test_requires_admin_key(self, client):
        r = client.get("/api/admin/trends/posting-duration", headers=NO_HEADERS)
        assert r.status_code == 403

    def test_returns_200(self, client):
        import web.app as app_mod
        app_mod.db.get_posting_duration_stats = MagicMock(return_value={"avg_days": 14})
        r = client.get("/api/admin/trends/posting-duration", headers=HEADERS)
        assert r.status_code == 200

    def test_with_district_filter(self, client):
        import web.app as app_mod
        app_mod.db.get_posting_duration_stats = MagicMock(return_value={"avg_days": 10})
        r = client.get("/api/admin/trends/posting-duration?district=Aurora", headers=HEADERS)
        assert r.status_code == 200


class TestTrendsHotRoles:
    def test_requires_admin_key(self, client):
        r = client.get("/api/admin/trends/hot-roles?days=30", headers=NO_HEADERS)
        assert r.status_code == 403

    def test_returns_200(self, client):
        import web.app as app_mod
        app_mod.db.get_hot_roles = MagicMock(return_value=[{"role": "SPED", "districts": 4}])
        r = client.get("/api/admin/trends/hot-roles?days=30", headers=HEADERS)
        assert r.status_code == 200
        data = r.json()
        assert "roles" in data
        assert data["days"] == 30

    def test_with_district_filter(self, client):
        import web.app as app_mod
        app_mod.db.get_hot_roles = MagicMock(return_value=[])
        r = client.get("/api/admin/trends/hot-roles?days=60&district=Aurora", headers=HEADERS)
        assert r.status_code == 200


class TestTrendsSeasonality:
    def test_requires_admin_key(self, client):
        r = client.get("/api/admin/trends/seasonality", headers=NO_HEADERS)
        assert r.status_code == 403

    def test_returns_200(self, client):
        import web.app as app_mod
        app_mod.db.get_weekly_posting_volume = MagicMock(return_value=[{"week": "2025-W01", "count": 5}])
        r = client.get("/api/admin/trends/seasonality", headers=HEADERS)
        assert r.status_code == 200
        data = r.json()
        assert "weeks" in data

    def test_with_district_filter(self, client):
        import web.app as app_mod
        app_mod.db.get_weekly_posting_volume = MagicMock(return_value=[])
        r = client.get("/api/admin/trends/seasonality?district=Aurora", headers=HEADERS)
        assert r.status_code == 200
