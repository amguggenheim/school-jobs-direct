"""
Tests for salary wizard admin API routes (web/routes/salary_wizard.py).

Covers permission gates, CRUD operations, rename, audit, history,
overrides, and coverage endpoints. Uses the same module-scoped client
fixture pattern as test_app_routes.py.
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


# =============================================================================
# Rename district
# =============================================================================

class TestRenameDistrict:
    def test_valid_rename_returns_200(self, client):
        import web.app as app_mod
        mock_cur = MagicMock()
        mock_cur.__enter__ = lambda s: mock_cur
        mock_cur.__exit__ = MagicMock(return_value=False)
        mock_cur.rowcount = 2
        with patch.object(app_mod.db, "transaction", return_value=mock_cur):
            r = client.post(
                "/api/admin/salary-wizard/rename-district",
                json={"old_name": "Old SD", "new_name": "New SD"},
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert r.json()["ok"] is True

    def test_missing_fields_returns_400(self, client):
        r = client.post(
            "/api/admin/salary-wizard/rename-district",
            json={"old_name": "Old SD"},
            headers=HEADERS,
        )
        assert r.status_code == 400

    def test_same_name_returns_400(self, client):
        r = client.post(
            "/api/admin/salary-wizard/rename-district",
            json={"old_name": "Same SD", "new_name": "Same SD"},
            headers=HEADERS,
        )
        assert r.status_code == 400


# =============================================================================
# Rename lane
# =============================================================================

class TestRenameLane:
    def test_valid_rename_returns_200(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "rename_salary_lane", return_value=5):
            r = client.patch(
                "/api/admin/salary-wizard/district/Test%20SD/rename-lane",
                json={"school_year": "2025-2026", "old_lane": "BA", "new_lane": "BS"},
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert r.json()["rows_updated"] == 5

    def test_missing_fields_returns_400(self, client):
        r = client.patch(
            "/api/admin/salary-wizard/district/Test%20SD/rename-lane",
            json={"old_lane": "BA"},
            headers=HEADERS,
        )
        assert r.status_code == 400

    def test_same_lane_returns_400(self, client):
        r = client.patch(
            "/api/admin/salary-wizard/district/Test%20SD/rename-lane",
            json={"school_year": "2025-2026", "old_lane": "BA", "new_lane": "BA"},
            headers=HEADERS,
        )
        assert r.status_code == 400


# =============================================================================
# Patch rules
# =============================================================================

class TestPatchRules:
    def test_valid_patch_returns_200(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "upsert_salary_rules"):
            r = client.patch(
                "/api/admin/salary-wizard/district/Test%20SD/rules",
                json={"school_year": "2025-2026", "rules": {"max_entry_experience": 10}},
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert r.json()["ok"] is True


# =============================================================================
# Import
# =============================================================================

class TestImport:
    def test_valid_import_returns_200(self, client):
        import web.app as app_mod
        with (
            patch.object(app_mod.db, "replace_salary_schedule", return_value=3),
            patch.object(app_mod.db, "upsert_salary_rules"),
            patch.object(app_mod.db, "get_salary_schedule", return_value=[]),
            patch.object(app_mod.db, "get_salary_rules", return_value=None),
            patch.object(app_mod.db, "prune_audit_overrides", return_value=0),
            patch.object(app_mod, "_normalize_district_name", return_value="Test SD"),
            patch.object(app_mod, "_normalize_lane_name", side_effect=lambda x: x),
        ):
            r = client.post(
                "/api/admin/salary-wizard/import",
                json={
                    "district_name": "Test SD",
                    "school_year": "2025-2026",
                    "schedule": [
                        {"experience_years": 0, "education_lane": "BA", "salary_amount": 40000},
                        {"experience_years": 1, "education_lane": "BA", "salary_amount": 41000},
                        {"experience_years": 0, "education_lane": "MA", "salary_amount": 45000},
                    ],
                    "rules": {"max_entry_experience": 10},
                },
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert r.json()["imported"] == 3

    def test_empty_schedule_returns_400(self, client):
        r = client.post(
            "/api/admin/salary-wizard/import",
            json={"district_name": "Test SD", "schedule": []},
            headers=HEADERS,
        )
        assert r.status_code == 400


# =============================================================================
# Delete district
# =============================================================================

class TestDeleteDistrict:
    def test_valid_delete_returns_200(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "wipe_district_salary_data", return_value={"schedules": 10, "rules": 1}):
            r = client.delete(
                "/api/admin/salary-wizard/district/Test%20SD",
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert r.json()["ok"] is True


# =============================================================================
# Verify override
# =============================================================================

class TestVerifyOverride:
    def test_valid_override_returns_200(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "set_audit_override"):
            r = client.post(
                "/api/admin/salary-wizard/verify-override",
                json={"district_name": "Test SD", "lane": "BA", "step": 5, "note": "Verified"},
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert r.json()["ok"] is True

    def test_missing_fields_returns_400(self, client):
        r = client.post(
            "/api/admin/salary-wizard/verify-override",
            json={"district_name": "Test SD"},
            headers=HEADERS,
        )
        assert r.status_code == 400


# =============================================================================
# Delete override
# =============================================================================

class TestDeleteOverride:
    def test_valid_delete_returns_200(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "delete_audit_override"):
            r = client.delete(
                "/api/admin/salary-wizard/verify-override?district_name=Test+SD&lane=BA&step=5",
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert r.json()["ok"] is True


# =============================================================================
# History list
# =============================================================================

class TestHistoryList:
    def test_returns_200_with_snapshots(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_salary_history_snapshots", return_value=[
            {"id": 1, "school_year": "2024-2025", "created_at": "2025-01-01"},
        ]):
            r = client.get(
                "/api/admin/salary-history/Test%20SD",
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert "snapshots" in r.json()


# =============================================================================
# History delete
# =============================================================================

class TestHistoryDelete:
    def test_found_returns_200(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "delete_salary_history_snapshot", return_value=True):
            r = client.delete(
                "/api/admin/salary-history/1",
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert r.json()["ok"] is True

    def test_not_found_returns_404(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "delete_salary_history_snapshot", return_value=False):
            r = client.delete(
                "/api/admin/salary-history/999",
                headers=HEADERS,
            )
        assert r.status_code == 404


# =============================================================================
# Clear / unclear audit
# =============================================================================

class TestClearAudit:
    def test_clear_returns_200(self, client):
        import web.app as app_mod
        with (
            patch.object(app_mod.db, "set_audit_cleared"),
            patch.object(app_mod, "_response_cache", {}),
        ):
            r = client.post(
                "/api/admin/salary-wizard/district/Test%20SD/clear-audit?school_year=2025-2026",
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert r.json()["ok"] is True

    def test_unclear_returns_200(self, client):
        import web.app as app_mod
        with (
            patch.object(app_mod.db, "set_audit_cleared"),
            patch.object(app_mod, "_response_cache", {}),
        ):
            r = client.delete(
                "/api/admin/salary-wizard/district/Test%20SD/clear-audit?school_year=2025-2026",
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert r.json()["ok"] is True


# =============================================================================
# Source URLs
# =============================================================================

class TestSourceUrls:
    def test_returns_200_with_source_urls(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_source_urls", return_value=[
            {"district_name": "DPS", "school_year": "2025-2026", "source_url": "https://x.com/doc.pdf"},
        ]):
            r = client.get("/api/admin/salary-source-urls", headers=HEADERS)
        assert r.status_code == 200
        assert "source_urls" in r.json()


# =============================================================================
# Salary coverage
# =============================================================================

class TestSalaryCoverage:
    def test_returns_200_with_districts(self, client):
        import web.app as app_mod
        mock_cur = MagicMock()
        mock_cur.__enter__ = lambda s: mock_cur
        mock_cur.__exit__ = MagicMock(return_value=False)
        mock_cur.fetchall.return_value = []
        with (
            patch.object(app_mod.db, "get_salary_coverage", return_value=[]),
            patch.object(app_mod.db, "get_all_salary_schedules", return_value=[]),
            patch.object(app_mod.db, "count_salary_districts", return_value=0),
            patch.object(app_mod.db, "_cursor", return_value=mock_cur),
            patch.object(app_mod.db, "get_all_audit_overrides", return_value={}),
        ):
            r = client.get("/api/admin/salary-coverage", headers=HEADERS)
        assert r.status_code == 200
        assert "districts" in r.json()
