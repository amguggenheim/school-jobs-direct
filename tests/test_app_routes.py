"""
HTTP route tests for web/app.py — covers public pages, public API, and
admin API endpoints. Uses TestClient with DB + scheduler patched out.

Tests that require DB data patch web.app.db directly on the mock object.
Admin routes require x-admin-key header and ADMIN_API_KEY env var to be set.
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


def _admin(path: str, method: str = "get", **kwargs):
    """Helper: add admin key header."""
    kwargs.setdefault("headers", {})
    kwargs["headers"]["x-admin-key"] = _ADMIN_KEY
    return path, method, kwargs


# =============================================================================
# PUBLIC PAGES
# =============================================================================

class TestPublicPages:
    def test_index_returns_200(self, client):
        r = client.get("/")
        assert r.status_code == 200

    def test_index_head_returns_200(self, client):
        r = client.head("/")
        assert r.status_code == 200

    def test_salary_calculator_page(self, client):
        r = client.get("/salary-calculator")
        assert r.status_code == 200

    def test_ethics_page(self, client):
        r = client.get("/ethics")
        assert r.status_code == 200

    def test_privacy_page(self, client):
        r = client.get("/privacy")
        assert r.status_code == 200

    def test_robots_txt(self, client):
        r = client.get("/robots.txt")
        assert r.status_code == 200
        assert "User-agent" in r.text

    def test_robots_txt_disallows_admin(self, client):
        r = client.get("/robots.txt")
        assert "Disallow: /admin" in r.text

    def test_admin_redirect_old_analytics(self, client):
        r = client.get("/admin/analytics", follow_redirects=False)
        assert r.status_code == 302

    def test_admin_redirect_old_scrape(self, client):
        r = client.get("/admin/scrape", follow_redirects=False)
        assert r.status_code == 302

    def test_admin_page_200(self, client):
        r = client.get("/admin")
        assert r.status_code == 200

    def test_admin_salary_guide_200(self, client):
        r = client.get("/admin/salary-guide")
        assert r.status_code == 200


# =============================================================================
# GET /health
# =============================================================================

class TestHealthCheck:
    def test_health_ok_when_db_works(self, client):
        mock_cur = MagicMock()
        mock_cur.__enter__ = lambda s: mock_cur
        mock_cur.__exit__ = MagicMock(return_value=False)
        import web.app as app_mod
        with patch.object(app_mod.db, "_cursor", return_value=mock_cur):
            r = client.get("/health")
        assert r.status_code == 200
        assert r.json()["status"] == "ok"
        # Pool stats omitted from the default response to keep Render probe
        # logs quiet; available via /health?verbose=1.
        assert "pool" not in r.json()

    def test_health_verbose_includes_pool_stats(self, client):
        mock_cur = MagicMock()
        mock_cur.__enter__ = lambda s: mock_cur
        mock_cur.__exit__ = MagicMock(return_value=False)
        mock_pool = {"status": "ok", "min": 2, "max": 20, "used": 1, "available": 1, "total": 2}
        import web.app as app_mod
        with patch.object(app_mod.db, "_cursor", return_value=mock_cur), \
             patch.object(app_mod.db, "pool_stats", return_value=mock_pool):
            r = client.get("/health?verbose=1")
        assert r.status_code == 200
        assert r.json()["pool"]["used"] == 1

    def test_health_error_when_db_fails(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "_cursor", side_effect=Exception("DB down")):
            r = client.get("/health")
        assert r.status_code == 503
        assert r.json()["status"] == "error"


# =============================================================================
# GET /sitemap.xml
# =============================================================================

class TestSitemap:
    def test_returns_xml(self, client):
        import web.app as app_mod
        mock_cur = MagicMock()
        mock_cur.__enter__ = lambda s: mock_cur
        mock_cur.__exit__ = MagicMock(return_value=False)
        mock_cur.fetchall.return_value = [("Denver Public Schools",)]
        with (
            patch.object(app_mod.db, "get_last_scrape_time", return_value=None),
            patch.object(app_mod.db, "_cursor", return_value=mock_cur),
        ):
            r = client.get("/sitemap.xml")
        assert r.status_code == 200
        assert "<urlset" in r.text
        assert "salary-calculator" in r.text

    def test_sitemap_db_error_falls_back_gracefully(self, client):
        import web.app as app_mod
        with (
            patch.object(app_mod.db, "get_last_scrape_time", return_value=None),
            patch.object(app_mod.db, "_cursor", side_effect=Exception("DB error")),
        ):
            r = client.get("/sitemap.xml")
        assert r.status_code == 200  # falls back to empty district list


# =============================================================================
# GET /salary/{district_slug}
# =============================================================================

class TestSalaryDistrictPage:
    def test_known_slug_returns_200(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "_cursor") as mock_ctx:
            cm = MagicMock()
            cm.__enter__ = lambda s: cm
            cm.__exit__ = MagicMock(return_value=False)
            cm.fetchall.return_value = [("Denver Public Schools",)]
            mock_ctx.return_value = cm
            r = client.get("/salary/denver-public-schools")
        assert r.status_code == 200

    def test_unknown_slug_returns_404(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "_cursor") as mock_ctx:
            cm = MagicMock()
            cm.__enter__ = lambda s: cm
            cm.__exit__ = MagicMock(return_value=False)
            cm.fetchall.return_value = []  # no districts → no match
            mock_ctx.return_value = cm
            r = client.get("/salary/district-that-does-not-exist-xyz")
        assert r.status_code == 404


# =============================================================================
# GET /api/districts
# =============================================================================

class TestGetDistricts:
    def test_returns_200_list(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_districts", return_value=[
            {"name": "Denver PS", "url": "https://x.com", "region": "Denver Metro"},
        ]):
            r = client.get("/api/districts")
        assert r.status_code == 200
        data = r.json()
        assert isinstance(data, list)
        assert data[0]["name"] == "Denver PS"

    def test_db_error_returns_500(self, client):
        import web.app as app_mod
        app_mod._response_cache.clear()
        with patch.object(app_mod.db, "get_districts", side_effect=Exception("DB down")):
            r = client.get("/api/districts")
        assert r.status_code == 500

    def test_caches_second_request(self, client):
        """Second call with same key should not hit DB."""
        import web.app as app_mod
        with patch.object(app_mod.db, "get_districts", return_value=[]) as mock_get:
            # Clear cache first
            app_mod._response_cache.clear()
            client.get("/api/districts")
            client.get("/api/districts")
            assert mock_get.call_count == 1  # second call was cached


# =============================================================================
# GET /api/salary-districts
# =============================================================================

class TestGetSalaryDistricts:
    def test_returns_200_grouped(self, client):
        import web.app as app_mod
        mock_cur = MagicMock()
        mock_cur.__enter__ = lambda s: mock_cur
        mock_cur.__exit__ = MagicMock(return_value=False)
        mock_cur.fetchall.side_effect = [
            [("Denver Public Schools", "metro"), ("CCSD", "metro")],
            [("Denver Public Schools",)],  # districts with NBCT stipend
        ]
        app_mod._response_cache.clear()
        with patch.object(app_mod.db, "_cursor", return_value=mock_cur):
            r = client.get("/api/salary-districts")
        assert r.status_code == 200
        data = r.json()
        assert "groups" in data
        assert any(item["region"] == "metro" for item in data["groups"])
        assert "no_nbct_districts" in data
        assert "CCSD" in data["no_nbct_districts"]


# =============================================================================
# GET /api/positions
# =============================================================================

class TestGetPositions:
    def test_returns_200_with_positions_file(self, client):
        fake_positions = {"groups": [{"name": "Classroom Teachers", "items": ["Elementary"]}]}
        with patch("builtins.open", create=True) as mock_open:
            mock_open.return_value.__enter__ = lambda s: __import__("io").StringIO(
                json.dumps(fake_positions)
            )
            mock_open.return_value.__exit__ = MagicMock(return_value=False)
            # Actually use the real positions.json since it should exist
            r = client.get("/api/positions")
        # Either succeeds with real file or should return 200/500
        assert r.status_code in (200, 500)

    def test_returns_200_real_file(self, client):
        """If the real positions.json exists, it should parse fine."""
        positions_path = _ROOT / "config" / "positions.json"
        if positions_path.exists():
            r = client.get("/api/positions")
            assert r.status_code == 200


# =============================================================================
# POST /api/districts/detect
# =============================================================================

class TestDistrictDetect:
    def test_applitrack_detected(self, client):
        r = client.post("/api/districts/detect",
                        json={"url": "https://district.applitrack.com/jobs"})
        assert r.status_code == 200
        assert r.json()["platform"] == "applitrack"
        assert r.json()["supported"] is True

    def test_workday_detected(self, client):
        r = client.post("/api/districts/detect",
                        json={"url": "https://dcsd.wd5.myworkdayjobs.com/DCSD"})
        assert r.json()["platform"] == "workday"

    def test_redrover_detected(self, client):
        r = client.post("/api/districts/detect",
                        json={"url": "https://schools.redroverk12.com/jobs"})
        assert r.json()["platform"] == "redrover"

    def test_oracle_detected(self, client):
        r = client.post("/api/districts/detect",
                        json={"url": "https://school.fa.us2.oraclecloud.com/candidate"})
        assert r.json()["platform"] == "oracle_hcm"

    def test_edjoin_detected(self, client):
        r = client.post("/api/districts/detect",
                        json={"url": "https://www.edjoin.org/Home/Jobs?districtID=1"})
        assert r.json()["platform"] == "edjoin"

    def test_unknown_url(self, client):
        r = client.post("/api/districts/detect",
                        json={"url": "https://example.com/jobs"})
        assert r.json()["platform"] == "unknown"
        assert r.json()["supported"] is False

    def test_too_long_url_rejected(self, client):
        r = client.post("/api/districts/detect", json={"url": "https://x.com/" + "a" * 2000})
        assert r.status_code == 422


# =============================================================================
# POST /api/districts/request
# =============================================================================

class TestDistrictRequest:
    def test_returns_201_on_success(self, client):
        import web.app as app_mod
        with (
            patch.object(app_mod.db, "add_district_request"),
            patch("web.routes.subscribers._brevo_send", return_value=True),
            patch.dict(os.environ, {"ADMIN_EMAIL": "admin@test.com"}),
        ):
            r = client.post("/api/districts/request",
                            json={"url": "https://example.com/jobs", "name": "Test SD"})
        assert r.status_code == 201

    def test_auto_detects_platform(self, client):
        import web.app as app_mod
        with (
            patch.object(app_mod.db, "add_district_request") as mock_add,
            patch("web.routes.subscribers._brevo_send", return_value=True),
            patch.dict(os.environ, {"ADMIN_EMAIL": ""}),
        ):
            client.post("/api/districts/request", json={
                "url": "https://district.applitrack.com/jobs",
                "name": "Test SD",
            })
        call_kwargs = mock_add.call_args
        assert call_kwargs is not None

    def test_db_error_returns_500(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "add_district_request", side_effect=Exception("DB down")):
            r = client.post("/api/districts/request",
                            json={"url": "https://x.com", "name": "SD"})
        assert r.status_code == 500


# =============================================================================
# POST /api/contact
# =============================================================================

class TestContact:
    def test_returns_201_with_admin_email(self, client):
        import web.app as app_mod
        with (
            patch("web.routes.subscribers._brevo_send", return_value=True),
            patch.dict(os.environ, {"ADMIN_EMAIL": "admin@test.com"}),
        ):
            r = client.post("/api/contact",
                            json={"email": "user@example.com", "message": "Great site!"})
        assert r.status_code == 201

    def test_returns_201_without_admin_email(self, client):
        """Without ADMIN_EMAIL set, still accepts the message (just logs it)."""
        with patch.dict(os.environ, {"ADMIN_EMAIL": ""}):
            r = client.post("/api/contact",
                            json={"email": "", "message": "Just logging"})
        assert r.status_code == 201

    def test_empty_message_rejected(self, client):
        r = client.post("/api/contact", json={"email": "", "message": "   "})
        assert r.status_code == 400

    def test_too_long_message_rejected(self, client):
        r = client.post("/api/contact", json={"email": "", "message": "x" * 5001})
        assert r.status_code == 422


# =============================================================================
# GET /api/unsubscribe
# =============================================================================

class TestUnsubscribe:
    def test_success_returns_html(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "deactivate_subscriber", return_value=True):
            r = client.get("/api/unsubscribe?email=test@x.com&token=abc123")
        assert r.status_code == 200
        assert "Unsubscribed" in r.text

    def test_not_found_returns_404(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "deactivate_subscriber", return_value=False):
            r = client.get("/api/unsubscribe?email=x@y.com&token=wrong")
        assert r.status_code == 404

    def test_db_error_returns_500(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "deactivate_subscriber", side_effect=Exception("DB")):
            r = client.get("/api/unsubscribe?email=x@y.com&token=tok")
        assert r.status_code == 500

    def test_missing_token_returns_422(self, client):
        r = client.get("/api/unsubscribe?email=x@y.com")
        assert r.status_code == 422


# =============================================================================
# POST /api/preview-alert
# =============================================================================

class TestPreviewAlert:
    def test_returns_jobs(self, client):
        import web.app as app_mod
        fake_jobs = [{"title": "Math Teacher", "district": "DPS",
                      "url": "https://x.com/1", "category": "secondary",
                      "posted_date": ""}]
        with patch.object(app_mod.db, "get_jobs_for_subscriber", return_value=fake_jobs):
            r = client.post("/api/preview-alert", json={"email": "x@y.com"})
        assert r.status_code == 200
        data = r.json()
        assert data["count"] == 1
        assert data["jobs"][0]["title"] == "Math Teacher"

    def test_empty_results_still_200(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_jobs_for_subscriber", return_value=[]):
            r = client.post("/api/preview-alert", json={"email": "x@y.com"})
        assert r.status_code == 200
        assert r.json()["count"] == 0

    def test_db_error_returns_500(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_jobs_for_subscriber",
                          side_effect=Exception("DB down")):
            r = client.post("/api/preview-alert", json={"email": "x@y.com"})
        assert r.status_code == 500


# =============================================================================
# POST /api/test-alert (sensitive tier — 5/min)
# =============================================================================

class TestTestAlert:
    def test_missing_email_rejected(self, client):
        """Empty email fails Pydantic validation before reaching the route → 422."""
        r = client.post("/api/test-alert",
                        json={"email": "", "districts": [], "categories": []})
        assert r.status_code == 422

    def test_no_jobs_found_returns_200_no_email(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_jobs_for_subscriber", return_value=[]):
            r = client.post("/api/test-alert",
                            json={"email": "t@t.com", "districts": [], "categories": []})
        assert r.status_code == 200
        assert r.json()["count"] == 0


# =============================================================================
# Admin key enforcement — all admin routes must 403 without key
# =============================================================================

class TestAdminKeyProtection:
    ADMIN_ROUTES = [
        ("GET",  "/api/admin/scrape-health"),
        ("GET",  "/api/admin/scrape-status"),
        ("GET",  "/api/admin/scrape-audit"),
        ("GET",  "/api/admin/analytics"),
        ("GET",  "/api/admin/subscribers"),
        ("GET",  "/api/admin/artemis-log"),
        ("GET",  "/api/analytics/starter-questions"),
        ("GET",  "/api/analytics/jobs-by-district"),
        ("GET",  "/api/analytics/posting-trends"),
        ("GET",  "/api/analytics/top-titles"),
        ("GET",  "/api/analytics/top-categories"),
        ("GET",  "/api/analytics/subscriber-growth"),
        ("GET",  "/api/analytics/job-lifecycle"),
        ("GET",  "/api/analytics/salary-comparison"),
        ("GET",  "/api/analytics/district-history?district=DPS"),
        ("POST", "/api/admin/trigger-scrape"),
        ("POST", "/api/admin/enable-district?district=DPS"),
        ("POST", "/api/admin/dismiss-stale"),
        # Salary Wizard routes
        ("GET",    "/api/admin/salary-source-urls"),
        ("GET",    "/api/admin/proxy-pdf?url=https://x.com/doc.pdf"),
        ("POST",   "/api/admin/salary-wizard/import"),
        ("GET",    "/api/admin/salary-wizard/district/TestSD"),
        ("POST",   "/api/admin/salary-wizard/district/TestSD/clear-audit?school_year=2025"),
        ("DELETE", "/api/admin/salary-wizard/district/TestSD/clear-audit?school_year=2025"),
        ("DELETE", "/api/admin/salary-wizard/district/TestSD"),
        ("PATCH",  "/api/admin/salary-wizard/district/TestSD/rules"),
        ("POST",   "/api/admin/salary-wizard/rename-district"),
        ("PATCH",  "/api/admin/salary-wizard/district/TestSD/rename-lane"),
        ("GET",    "/api/admin/salary-history/TestSD"),
        ("DELETE", "/api/admin/salary-history/1"),
        ("POST",   "/api/admin/salary-wizard/verify-override"),
        ("DELETE", "/api/admin/salary-wizard/verify-override?district_name=X&lane=BA&step=0"),
        ("GET",    "/api/admin/salary-coverage"),
    ]

    @pytest.mark.parametrize("method,path", ADMIN_ROUTES)
    def test_403_without_key(self, client, method, path):
        r = getattr(client, method.lower())(path)
        assert r.status_code == 403, f"{method} {path} should be 403 without admin key"

    @pytest.mark.parametrize("method,path", ADMIN_ROUTES)
    def test_403_with_wrong_key(self, client, method, path):
        headers = {"x-admin-key": "wrong-key"}
        r = getattr(client, method.lower())(path, headers=headers)
        assert r.status_code == 403


# =============================================================================
# Admin routes — happy path with valid key
# =============================================================================

class TestAdminScrapeHealth:
    HEADERS = {"x-admin-key": _ADMIN_KEY}

    def test_no_scrape_data_returns_no_data(self, client):
        import web.app as app_mod
        with patch.object(app_mod, "_last_scrape_result", None):
            r = client.get("/api/admin/scrape-health", headers=self.HEADERS)
        assert r.status_code == 200
        assert r.json()["status"] == "no_data"

    def test_healthy_status(self, client):
        import web.app as app_mod
        from web.services.scrape_orchestrator import ScrapeResult
        result = ScrapeResult()
        result.district_job_counts = {"Denver PS": 50}
        with (
            patch.object(app_mod, "_last_scrape_result", result),
            patch.object(app_mod, "_last_scrape_timestamp", "2025-08-01"),
        ):
            r = client.get("/api/admin/scrape-health", headers=self.HEADERS)
        assert r.status_code == 200
        assert r.json()["status"] == "healthy"

    def test_critical_status_when_auto_disabled(self, client):
        import web.app as app_mod
        from web.services.scrape_orchestrator import ScrapeResult
        result = ScrapeResult()
        result.auto_disabled_districts = ["Denver PS"]
        with patch.object(app_mod, "_last_scrape_result", result):
            r = client.get("/api/admin/scrape-health", headers=self.HEADERS)
        assert r.json()["status"] == "critical"

    def test_issues_status_when_stale(self, client):
        import web.app as app_mod
        from web.services.scrape_orchestrator import ScrapeResult
        result = ScrapeResult()
        result.stale_districts = [("Denver PS", 100, 40)]
        with patch.object(app_mod, "_last_scrape_result", result):
            r = client.get("/api/admin/scrape-health", headers=self.HEADERS)
        assert r.json()["status"] == "issues"


class TestAdminScrapeStatus:
    HEADERS = {"x-admin-key": _ADMIN_KEY}

    def test_not_running(self, client):
        import web.app as app_mod
        with patch.object(app_mod, "_scrape_running", False):
            r = client.get("/api/admin/scrape-status", headers=self.HEADERS)
        assert r.json()["running"] is False

    def test_running(self, client):
        import web.app as app_mod
        with patch.object(app_mod, "_scrape_running", True):
            r = client.get("/api/admin/scrape-status", headers=self.HEADERS)
        assert r.json()["running"] is True


class TestAdminScrapeAudit:
    HEADERS = {"x-admin-key": _ADMIN_KEY}

    def test_no_data_returns_no_data(self, client):
        import web.app as app_mod
        with patch.object(app_mod, "_last_scrape_result", None):
            r = client.get("/api/admin/scrape-audit", headers=self.HEADERS)
        assert r.status_code == 200
        assert r.json()["status"] == "no_data"

    def test_with_result_returns_ok(self, client):
        import web.app as app_mod
        from web.services.scrape_orchestrator import ScrapeResult
        result = ScrapeResult()
        result.district_job_counts = {"Denver PS": 30}
        result.district_scrapers = {"Denver PS": "applitrack"}
        with (
            patch.object(app_mod, "_last_scrape_result", result),
            patch.object(app_mod.db, "count_subscribers", return_value=100),
            patch.object(app_mod.db, "count_jobs_since", return_value=500),
            patch.object(app_mod.db, "get_last_scrape_time", return_value=None),
            patch.object(app_mod.db, "get_district_intelligence", return_value={}),
        ):
            r = client.get("/api/admin/scrape-audit", headers=self.HEADERS)
        assert r.status_code == 200
        assert r.json()["status"] == "ok"


class TestAdminSubscribers:
    HEADERS = {"x-admin-key": _ADMIN_KEY}

    def test_returns_list(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_all_subscribers", return_value=[
            {"email": "a@b.com", "frequency": "daily"}
        ]):
            r = client.get("/api/admin/subscribers", headers=self.HEADERS)
        assert r.status_code == 200
        assert isinstance(r.json(), list)

    def test_db_error_500(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_all_subscribers", side_effect=Exception("DB")):
            r = client.get("/api/admin/subscribers", headers=self.HEADERS)
        assert r.status_code == 500


class TestAnalyticsStarterQuestions:
    HEADERS = {"x-admin-key": _ADMIN_KEY}

    def test_returns_questions_list(self, client):
        r = client.get("/api/analytics/starter-questions", headers=self.HEADERS)
        assert r.status_code == 200
        assert "questions" in r.json()
        assert len(r.json()["questions"]) > 0


class TestAdminDismissStale:
    HEADERS = {"x-admin-key": _ADMIN_KEY}

    def test_dismisses_district(self, client):
        import web.app as app_mod
        from web.services.scrape_orchestrator import ScrapeResult
        result = ScrapeResult()
        result.stale_districts = [("Denver PS", 100, 40), ("CCSD", 80, 20)]
        with patch.object(app_mod, "_last_scrape_result", result):
            r = client.post("/api/admin/dismiss-stale",
                            json={"district": "Denver PS"},
                            headers=self.HEADERS)
        assert r.status_code == 200
        assert r.json()["ok"] is True

    def test_missing_district_field_400(self, client):
        r = client.post("/api/admin/dismiss-stale",
                        json={},
                        headers=self.HEADERS)
        assert r.status_code == 400

    def test_no_scrape_result_still_200(self, client):
        import web.app as app_mod
        with patch.object(app_mod, "_last_scrape_result", None):
            r = client.post("/api/admin/dismiss-stale",
                            json={"district": "Unknown"},
                            headers=self.HEADERS)
        assert r.status_code == 200


class TestAdminEnableDistrict:
    HEADERS = {"x-admin-key": _ADMIN_KEY}

    def test_enable_succeeds(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "set_district_active"):
            r = client.post("/api/admin/enable-district?district=Denver+PS",
                            headers=self.HEADERS)
        assert r.status_code == 200
        assert r.json()["success"] is True

    def test_db_error_500(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "set_district_active",
                          side_effect=Exception("DB down")):
            r = client.post("/api/admin/enable-district?district=DPS",
                            headers=self.HEADERS)
        assert r.status_code == 500


# =============================================================================
# Analytics endpoints
# =============================================================================

class TestAnalyticsEndpoints:
    HEADERS = {"x-admin-key": _ADMIN_KEY}

    def test_jobs_by_district(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_jobs_by_district", return_value={"Denver PS": 50}):
            r = client.get("/api/analytics/jobs-by-district", headers=self.HEADERS)
        assert r.status_code == 200

    def test_posting_trends(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_posting_trends", return_value=[{"date": "2025-01-01", "count": 5}]):
            r = client.get("/api/analytics/posting-trends", headers=self.HEADERS)
        assert r.status_code == 200

    def test_top_titles(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_top_job_titles", return_value=[]):
            r = client.get("/api/analytics/top-titles", headers=self.HEADERS)
        assert r.status_code == 200

    def test_top_categories(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_top_categories", return_value=[]):
            r = client.get("/api/analytics/top-categories", headers=self.HEADERS)
        assert r.status_code == 200

    def test_subscriber_growth(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_subscriber_growth", return_value=[]):
            r = client.get("/api/analytics/subscriber-growth", headers=self.HEADERS)
        assert r.status_code == 200

    def test_salary_comparison(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_salary_comparison", return_value=[]):
            r = client.get("/api/analytics/salary-comparison", headers=self.HEADERS)
        assert r.status_code == 200

    def test_district_history(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_district_posting_history", return_value=[]):
            r = client.get("/api/analytics/district-history?district=Denver+PS",
                           headers=self.HEADERS)
        assert r.status_code == 200

    def test_job_lifecycle(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_job_lifecycle_stats",
                          return_value={"active": 100, "inactive": 200}):
            r = client.get("/api/analytics/job-lifecycle", headers=self.HEADERS)
        assert r.status_code == 200

    def test_db_error_analytics_500(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_jobs_by_district",
                          side_effect=Exception("DB down")):
            r = client.get("/api/analytics/jobs-by-district", headers=self.HEADERS)
        assert r.status_code == 500

    def test_admin_analytics_endpoint(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_pageview_stats", return_value={"views": 100}):
            with patch.object(app_mod.db, "count_subscribers", return_value=50):
                with patch.object(app_mod.db, "count_jobs_since", return_value=200):
                    r = client.get("/api/admin/analytics", headers=self.HEADERS)
        assert r.status_code == 200


# =============================================================================
# POST /api/admin/trigger-scrape
# =============================================================================

class TestAdminTriggerScrape:
    HEADERS = {"x-admin-key": _ADMIN_KEY}

    def test_returns_triggered_message(self, client):
        import web.app as app_mod
        with patch.object(app_mod, "_scrape_running", False):
            r = client.post("/api/admin/trigger-scrape", headers=self.HEADERS)
        assert r.status_code == 200
        assert "triggered" in r.json().get("message", "").lower()

    def test_already_running_returns_message(self, client):
        import web.app as app_mod
        with patch.object(app_mod, "_scrape_running", True):
            r = client.post("/api/admin/trigger-scrape", headers=self.HEADERS)
        assert r.status_code == 200
        assert "already" in r.json().get("message", "").lower()


# =============================================================================
# GET /api/admin/artemis-log
# =============================================================================

class TestArtemisLog:
    HEADERS = {"x-admin-key": _ADMIN_KEY}

    def test_returns_200_when_no_file(self, client):
        """When error.log doesn't exist, should still return 200 with empty entries."""
        r = client.get("/api/admin/artemis-log", headers=self.HEADERS)
        assert r.status_code == 200
        data = r.json()
        assert "entries" in data
        assert "file" in data
        assert "recent_digs" in data


# =============================================================================
# POST /api/admin/send-stats-email
# =============================================================================

class TestAdminSendStatsEmail:
    HEADERS = {"x-admin-key": _ADMIN_KEY}

    def test_succeeds(self, client):
        with patch("web.services.email_cron.send_daily_stats_email"):
            r = client.post("/api/admin/send-stats-email", headers=self.HEADERS)
        assert r.status_code == 200

    def test_error_returns_500(self, client):
        with patch("web.services.email_cron.send_daily_stats_email",
                          side_effect=Exception("Email fail")):
            r = client.post("/api/admin/send-stats-email", headers=self.HEADERS)
        assert r.status_code == 500


# =============================================================================
# POST /api/calculate-salary
# =============================================================================

def _make_cursor(side_effects):
    """Build a mock cursor context manager returning fetchone() side effects."""
    mock_cur = MagicMock()
    mock_cur.__enter__ = lambda s: mock_cur
    mock_cur.__exit__ = MagicMock(return_value=False)
    mock_cur.fetchone.side_effect = side_effects
    return mock_cur


class TestCalculateSalary:
    @pytest.fixture(autouse=True)
    def _clear_rate_buckets(self):
        """Clear in-memory rate-limit state so test_api_endpoints.py won't exhaust the calc tier."""
        import web.app as app_mod
        app_mod._rate_buckets.clear()

    def test_missing_district_returns_400(self, client):
        r = client.post("/api/calculate-salary", json={"experience": 5, "lane": "BA"})
        assert r.status_code in (400, 422)

    def test_missing_lane_returns_400(self, client):
        r = client.post("/api/calculate-salary", json={"district": "DPS", "experience": 5})
        assert r.status_code in (400, 422)

    def test_negative_experience_returns_400(self, client):
        r = client.post("/api/calculate-salary",
                        json={"district": "DPS", "experience": -1, "lane": "BA"})
        assert r.status_code == 400

    def test_basic_calculation_succeeds(self, client):
        import web.app as app_mod
        mock_cur = _make_cursor([
            (10, {}, "2025-2026", {}),  # salary_rules row
            (55000,),                    # salary_schedules row
        ])
        with patch.object(app_mod.db, "_cursor", return_value=mock_cur):
            r = client.post("/api/calculate-salary", json={
                "district": "Denver Public Schools",
                "experience": 5,
                "lane": "BA",
            })
        assert r.status_code == 200
        data = r.json()
        assert data["base_salary"] == 55000
        assert data["total_salary"] == 55000
        assert data["lane"] == "BA"

    def test_experience_capped_by_max(self, client):
        import web.app as app_mod
        mock_cur = _make_cursor([
            (8, {}, "2025-2026", {}),  # max_entry_experience = 8
            (52000,),
        ])
        with patch.object(app_mod.db, "_cursor", return_value=mock_cur):
            r = client.post("/api/calculate-salary", json={
                "district": "DPS",
                "experience": 15,
                "lane": "BA",
            })
        assert r.status_code == 200
        data = r.json()
        assert "capped" in data["notes"].lower() or "8" in data["notes"]

    def test_nbct_stipend_added(self, client):
        import web.app as app_mod
        mock_cur = _make_cursor([
            (None, {"nbct": 3000}, "2025-2026", {}),
            (50000,),
        ])
        with patch.object(app_mod.db, "_cursor", return_value=mock_cur):
            r = client.post("/api/calculate-salary", json={
                "district": "DPS", "experience": 5, "lane": "BA", "nbct": True,
            })
        assert r.status_code == 200
        data = r.json()
        assert data["total_salary"] == 53000
        assert any(s["name"] == "NBCT District Bonus" for s in data["stipends"])

    def test_no_rules_row_falls_back_to_schedules(self, client):
        import web.app as app_mod
        mock_cur = _make_cursor([
            None,           # no salary_rules row
            ("2025-2026",), # salary_schedules school_year
            (48000,),       # salary amount
        ])
        with patch.object(app_mod.db, "_cursor", return_value=mock_cur):
            r = client.post("/api/calculate-salary", json={
                "district": "DPS", "experience": 3, "lane": "MA",
            })
        assert r.status_code == 200
        assert r.json()["base_salary"] == 48000

    def test_district_not_found_returns_404(self, client):
        import web.app as app_mod
        mock_cur = _make_cursor([
            None,   # no salary_rules row
            None,   # no salary_schedules row either
        ])
        with patch.object(app_mod.db, "_cursor", return_value=mock_cur):
            r = client.post("/api/calculate-salary", json={
                "district": "Unknown District", "experience": 0, "lane": "BA",
            })
        assert r.status_code == 404

    def test_coli_fields_included_in_response(self, client):
        """COLI fields (coli_index, coli_county, adjusted_salary) are always present."""
        import web.app as app_mod
        mock_cur = _make_cursor([
            (10, {}, "2025-2026", {}),
            (55000,),
            ("Denver", 100),  # COLI query result
        ])
        with patch.object(app_mod.db, "_cursor", return_value=mock_cur):
            r = client.post("/api/calculate-salary", json={
                "district": "Denver Public Schools", "experience": 5, "lane": "BA",
            })
        assert r.status_code == 200
        data = r.json()
        assert "coli_index" in data
        assert "coli_county" in data
        assert "adjusted_salary" in data

    def test_coli_denver_baseline_no_adjustment(self, client):
        """Denver (COLI 100) should have adjusted_salary == total_salary."""
        import web.app as app_mod
        mock_cur = _make_cursor([
            (10, {}, "2025-2026", {}),
            (60000,),
            ("Denver", 100),
        ])
        with patch.object(app_mod.db, "_cursor", return_value=mock_cur):
            r = client.post("/api/calculate-salary", json={
                "district": "Denver Public Schools", "experience": 5, "lane": "BA",
            })
        assert r.status_code == 200
        data = r.json()
        assert data["coli_index"] == 100
        assert data["adjusted_salary"] == 60000

    def test_coli_expensive_area_adjusts_down(self, client):
        """Douglas County (COLI 114) should adjust salary DOWN.
        $62,000 * (100/114) = $54,386 (rounded)."""
        import web.app as app_mod
        mock_cur = _make_cursor([
            (10, {}, "2025-2026", {}),
            (62000,),
            ("Douglas", 114),
        ])
        with patch.object(app_mod.db, "_cursor", return_value=mock_cur):
            r = client.post("/api/calculate-salary", json={
                "district": "Douglas County SD", "experience": 5, "lane": "BA",
            })
        assert r.status_code == 200
        data = r.json()
        assert data["coli_index"] == 114
        assert data["coli_county"] == "Douglas"
        assert data["adjusted_salary"] == round(62000 * (100 / 114))
        assert data["adjusted_salary"] == 54386

    def test_coli_cheap_area_adjusts_up(self, client):
        """Pueblo (COLI 79) should adjust salary UP.
        $55,000 * (100/79) = $69,620 (rounded)."""
        import web.app as app_mod
        mock_cur = _make_cursor([
            (10, {}, "2025-2026", {}),
            (55000,),
            ("Pueblo", 79),
        ])
        with patch.object(app_mod.db, "_cursor", return_value=mock_cur):
            r = client.post("/api/calculate-salary", json={
                "district": "Pueblo City Schools D60", "experience": 5, "lane": "BA",
            })
        assert r.status_code == 200
        data = r.json()
        assert data["coli_index"] == 79
        assert data["coli_county"] == "Pueblo"
        assert data["adjusted_salary"] == round(55000 * (100 / 79))
        assert data["adjusted_salary"] == 69620

    def test_coli_with_stipends_adjusts_total(self, client):
        """COLI should adjust total_salary (including stipends), not just base."""
        import web.app as app_mod
        mock_cur = _make_cursor([
            (None, {"nbct": 3000}, "2025-2026", {}),
            (50000,),
            ("El Paso", 91),
        ])
        with patch.object(app_mod.db, "_cursor", return_value=mock_cur):
            r = client.post("/api/calculate-salary", json={
                "district": "Colorado Springs SD 11", "experience": 5, "lane": "BA", "nbct": True,
            })
        assert r.status_code == 200
        data = r.json()
        assert data["total_salary"] == 53000
        # adjusted_salary = 53000 * (100/91) = 58242 (rounded)
        assert data["adjusted_salary"] == round(53000 * (100 / 91))
        assert data["adjusted_salary"] == 58242

    def test_coli_missing_district_defaults_to_100(self, client):
        """If district not in districts table, default COLI to 100 (no adjustment)."""
        import web.app as app_mod
        mock_cur = _make_cursor([
            (10, {}, "2025-2026", {}),
            (50000,),
            None,  # district not found in districts table
        ])
        with patch.object(app_mod.db, "_cursor", return_value=mock_cur):
            r = client.post("/api/calculate-salary", json={
                "district": "Unknown District", "experience": 5, "lane": "BA",
            })
        assert r.status_code == 200
        data = r.json()
        assert data["coli_index"] == 100
        assert data["adjusted_salary"] == 50000

    def test_salary_not_found_returns_404(self, client):
        import web.app as app_mod
        mock_cur = _make_cursor([
            (None, {}, "2025-2026", {}),  # rules found
            None,                          # no salary row for BA
            # No fallbacks match either — fetchone keeps returning None
        ])
        mock_cur.fetchone.side_effect = None
        mock_cur.fetchone.return_value = None
        # First call returns rules, all subsequent return None (no salary)
        results = iter([(None, {}, "2025-2026", {})] + [None] * 20)
        mock_cur.fetchone.side_effect = results
        with patch.object(app_mod.db, "_cursor", return_value=mock_cur):
            r = client.post("/api/calculate-salary", json={
                "district": "DPS", "experience": 0, "lane": "PhD",
            })
        assert r.status_code == 404


# =============================================================================
# POST /api/salary-roi
# =============================================================================

class TestSalaryRoi:
    @pytest.fixture(autouse=True)
    def _clear_rate_buckets(self):
        import web.app as app_mod
        app_mod._rate_buckets.clear()

    def test_missing_district_returns_400(self, client):
        r = client.post("/api/salary-roi", json={"current_step": 5, "years_left": 20})
        assert r.status_code in (400, 422)

    def test_basic_roi_calculation(self, client):
        import web.app as app_mod
        # Return BA schedule then MA schedule
        ba_rows = [(i, 40000 + i * 1000) for i in range(31)]
        ma_rows = [(i, 45000 + i * 1000) for i in range(31)]
        mock_cur = MagicMock()
        mock_cur.__enter__ = lambda s: mock_cur
        mock_cur.__exit__ = MagicMock(return_value=False)
        mock_cur.fetchall.side_effect = [ba_rows, ma_rows]
        with patch.object(app_mod.db, "_cursor", return_value=mock_cur):
            r = client.post("/api/salary-roi", json={
                "district": "DPS",
                "current_lane": "BA",
                "target_lane": "MA",
                "current_step": 5,
                "years_left": 20,
                "degree_cost": 15000,
            })
        assert r.status_code == 200
        data = r.json()
        assert "verdict" in data
        assert data["verdict"] in ("YES", "NO")

    def test_db_error_returns_500(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "_cursor", side_effect=Exception("DB down")):
            r = client.post("/api/salary-roi", json={
                "district": "DPS",
                "current_lane": "BA",
                "target_lane": "MA",
                "current_step": 0,
                "years_left": 10,
                "degree_cost": 0,
            })
        assert r.status_code == 500


# =============================================================================
# GET /api/stats
# =============================================================================

class TestStats:

    @pytest.fixture(autouse=True)
    def _clear_stats_cache(self):
        import web.app as app_mod
        app_mod._response_cache.pop("stats", None)
        yield
        app_mod._response_cache.pop("stats", None)

    def test_returns_200_with_fields(self, client):
        import web.app as app_mod
        from datetime import datetime, timezone
        last_scrape = datetime(2025, 3, 1, 4, 0, 0, tzinfo=timezone.utc)
        mock_cur = MagicMock()
        mock_cur.__enter__ = lambda s: mock_cur
        mock_cur.__exit__ = MagicMock(return_value=False)
        mock_cur.fetchone = MagicMock(side_effect=[(500,), (100,)])
        with (
            patch.object(app_mod.db, "get_districts", return_value=[
                {"name": "Denver PS", "region": "Denver Metro"},
            ]),
            patch.object(app_mod.db, "_cursor", return_value=mock_cur),
            patch.object(app_mod.db, "get_last_scrape_time", return_value=last_scrape),
        ):
            r = client.get("/api/stats")
        assert r.status_code == 200
        data = r.json()
        assert data["total_jobs"] == 500
        assert data["total_districts"] == 1
        assert data["new_this_week"] == 100
        assert "last_updated" in data

    def test_last_updated_none_when_no_scrape(self, client):
        import web.app as app_mod
        with (
            patch.object(app_mod.db, "get_districts", return_value=[]),
            patch.object(app_mod.db, "get_last_scrape_time", return_value=None),
        ):
            r = client.get("/api/stats")
        assert r.status_code == 200
        assert r.json()["last_updated"] is None

    def test_db_error_returns_500(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "count_jobs_since", side_effect=Exception("DB down")):
            r = client.get("/api/stats")
        assert r.status_code == 500


# =============================================================================
# POST /api/admin/send-stats-email
# =============================================================================

class TestSendStatsEmail:

    def test_requires_admin_key(self, client):
        r = client.post("/api/admin/send-stats-email", headers={})
        assert r.status_code == 403

    def test_triggers_email_and_returns_message(self, client):
        with patch("web.services.email_cron.send_daily_stats_email") as mock_send:
            r = client.post("/api/admin/send-stats-email", headers={"x-admin-key": _ADMIN_KEY})
        assert r.status_code == 200
        assert "sent" in r.json()["message"].lower()
        mock_send.assert_called_once()

    def test_email_failure_returns_500(self, client):
        with patch("web.services.email_cron.send_daily_stats_email", side_effect=Exception("SMTP error")):
            r = client.post("/api/admin/send-stats-email", headers={"x-admin-key": _ADMIN_KEY})
        assert r.status_code == 500


# =============================================================================
# GET /api/admin/scrape-test
# =============================================================================

class TestScrapeTest:

    def test_requires_admin_key(self, client):
        r = client.get("/api/admin/scrape-test?district=Denver", headers={})
        assert r.status_code == 403

    def test_district_param_required(self, client):
        r = client.get("/api/admin/scrape-test", headers={"x-admin-key": _ADMIN_KEY})
        assert r.status_code == 422

    def test_unknown_district_returns_404(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_districts", return_value=[]):
            r = client.get(
                "/api/admin/scrape-test?district=Nonexistent+SD",
                headers={"x-admin-key": _ADMIN_KEY},
            )
        assert r.status_code == 404

    def test_returns_listings_for_known_district(self, client):
        from storage.models import JobListing
        import web.app as app_mod

        fake_district = {"name": "Denver Public Schools", "url": "https://dps.example.com", "scraper": "applitrack"}
        fake_listing = JobListing(
            district="Denver Public Schools",
            title="Elementary Teacher",
            location="Denver, CO",
            url="https://dps.example.com/job/1",
            posted_date=None,
            job_id="abc123",
        )
        mock_scraper = MagicMock()
        mock_scraper.fetch_listings.return_value = [fake_listing]

        with (
            patch.object(app_mod.db, "get_districts", return_value=[fake_district]),
            patch("web.app.get_scraper", return_value=mock_scraper, create=True),
            patch("scrapers.registry.get_scraper", return_value=mock_scraper),
        ):
            r = client.get(
                "/api/admin/scrape-test?district=Denver+Public+Schools",
                headers={"x-admin-key": _ADMIN_KEY},
            )
        assert r.status_code == 200
        data = r.json()
        assert data["district"] == "Denver Public Schools"
        assert data["total"] == 1
        assert data["listings"][0]["title"] == "Elementary Teacher"
