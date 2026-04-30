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
        with patch.object(app_mod.db, "upsert_salary_rules"), \
             patch.object(app_mod.db, "get_salary_rules", return_value=None):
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
        """Soft-delete (trash) with school_year."""
        import web.app as app_mod
        with patch.object(app_mod.db, "set_salary_status"):
            r = client.delete(
                "/api/admin/salary-wizard/district/Test%20SD?school_year=2025-2026",
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert r.json()["ok"] is True
        assert r.json()["trashed"] is True

    def test_permanent_delete_returns_200(self, client):
        """Permanent delete with permanent=true."""
        import web.app as app_mod
        with patch.object(app_mod.db, "wipe_district_salary_data", return_value={"schedules": 10, "rules": 1}):
            r = client.delete(
                "/api/admin/salary-wizard/district/Test%20SD?permanent=true",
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
            patch("web.cache._response_cache", {}),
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
            patch("web.cache._response_cache", {}),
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


# =============================================================================
# NEW TESTS — Error branches, proxy-pdf, coverage details, import edge cases
# =============================================================================

class TestSourceUrlsErrors:
    """Cover line 51-52: get_source_urls exception."""

    def test_get_source_urls_db_error_returns_500(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_source_urls", side_effect=RuntimeError("db down")):
            r = client.get("/api/admin/salary-source-urls", headers=HEADERS)
        assert r.status_code == 500


class TestProxyPdf:
    """Cover lines 73-110: the entire proxy-pdf endpoint."""

    def test_bad_scheme_returns_400(self, client):
        r = client.get(
            "/api/admin/proxy-pdf?url=ftp://evil.com/file.pdf",
            headers=HEADERS,
        )
        assert r.status_code == 400

    def test_fetch_failure_returns_502(self, client):
        import requests as _req
        with patch.object(_req, "get", side_effect=ConnectionError("nope")):
            r = client.get(
                "/api/admin/proxy-pdf?url=https://example.com/file.pdf",
                headers=HEADERS,
            )
        assert r.status_code == 502

    def test_non_pdf_returns_415(self, client):
        import requests as _req
        mock_resp = MagicMock()
        mock_resp.headers = {"Content-Type": "text/html"}
        mock_resp.content = b"<html>not a pdf</html>"
        mock_resp.raise_for_status = MagicMock()
        with patch.object(_req, "get", return_value=mock_resp):
            r = client.get(
                "/api/admin/proxy-pdf?url=https://example.com/page.html",
                headers=HEADERS,
            )
        assert r.status_code == 415

    def test_valid_pdf_by_magic_bytes(self, client):
        import requests as _req
        mock_resp = MagicMock()
        mock_resp.headers = {"Content-Type": "application/octet-stream"}
        mock_resp.content = b"%PDF-1.4 fake pdf content"
        mock_resp.raise_for_status = MagicMock()
        with patch.object(_req, "get", return_value=mock_resp):
            r = client.get(
                "/api/admin/proxy-pdf?url=https://example.com/path/my-doc.pdf",
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert r.headers["content-type"] == "application/pdf"
        assert "my-doc.pdf" in r.headers["content-disposition"]

    def test_valid_pdf_by_content_type(self, client):
        import requests as _req
        mock_resp = MagicMock()
        mock_resp.headers = {"Content-Type": "application/pdf"}
        mock_resp.content = b"not real pdf bytes"
        mock_resp.raise_for_status = MagicMock()
        with patch.object(_req, "get", return_value=mock_resp):
            r = client.get(
                "/api/admin/proxy-pdf?url=https://example.com/",
                headers=HEADERS,
            )
        assert r.status_code == 200
        # URL path is "/", so filename falls back to "document.pdf"
        assert "document.pdf" in r.headers["content-disposition"]


class TestImportEdgeCases:
    """Cover lines 132, 175-179, 190-191, 201-212, 232-241, 247-249, 259, 269, 294-296, 306-308."""

    _SCHEDULE = [
        {"experience_years": 0, "education_lane": "BA", "salary_amount": 40000},
        {"experience_years": 1, "education_lane": "BA", "salary_amount": 41000},
    ]

    def test_import_normalization_log(self, client):
        """Line 132: district_name normalised differently from raw_name."""
        import web.app as app_mod
        with (
            patch.object(app_mod.db, "replace_salary_schedule", return_value=2),
            patch.object(app_mod.db, "upsert_salary_rules"),
            patch.object(app_mod.db, "get_salary_schedule", return_value=[]),
            patch.object(app_mod.db, "get_salary_rules", return_value=None),
            patch.object(app_mod.db, "prune_audit_overrides", return_value=0),
            patch.object(app_mod, "_normalize_district_name_with_method",
                         return_value=("Normalized SD", "substring")),
            patch.object(app_mod, "_normalize_district_name", return_value="Normalized SD"),
            patch.object(app_mod, "_normalize_lane_name", side_effect=lambda x: x),
        ):
            r = client.post(
                "/api/admin/salary-wizard/import",
                json={
                    "district_name": "raw sd",
                    "school_year": "2025-2026",
                    "schedule": self._SCHEDULE,
                    "rules": {},
                },
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert r.json()["district_name"] == "Normalized SD"

    def test_import_wizard_import_error(self, client):
        """Lines 175-179: ImportError when wizard module is missing."""
        import web.app as app_mod
        with (
            patch.object(app_mod.db, "replace_salary_schedule", return_value=2),
            patch.object(app_mod.db, "upsert_salary_rules"),
            patch.object(app_mod.db, "get_salary_schedule", return_value=[]),
            patch.object(app_mod.db, "get_salary_rules", return_value=None),
            patch.object(app_mod.db, "prune_audit_overrides", return_value=0),
            patch.object(app_mod, "_normalize_district_name", return_value="Test SD"),
            patch.object(app_mod, "_normalize_lane_name", side_effect=lambda x: x),
            patch.dict("sys.modules", {"wizard": None}),
        ):
            r = client.post(
                "/api/admin/salary-wizard/import",
                json={
                    "district_name": "Test SD",
                    "school_year": "2025-2026",
                    "schedule": self._SCHEDULE,
                    "rules": {},
                },
                headers=HEADERS,
            )
        # Should still succeed even if wizard import fails
        assert r.status_code == 200

    def test_import_replace_schedule_error(self, client):
        """Lines 247-249: replace_salary_schedule raises."""
        import web.app as app_mod
        with (
            patch.object(app_mod.db, "replace_salary_schedule", side_effect=RuntimeError("db fail")),
            patch.object(app_mod.db, "get_salary_schedule", return_value=[]),
            patch.object(app_mod.db, "get_salary_rules", return_value=None),
            patch.object(app_mod, "_normalize_district_name", return_value="Test SD"),
            patch.object(app_mod, "_normalize_lane_name", side_effect=lambda x: x),
        ):
            r = client.post(
                "/api/admin/salary-wizard/import",
                json={
                    "district_name": "Test SD",
                    "school_year": "2025-2026",
                    "schedule": self._SCHEDULE,
                    "rules": {},
                },
                headers=HEADERS,
            )
        assert r.status_code == 500

    def test_import_upsert_rules_error(self, client):
        """Lines 294-296: upsert_salary_rules raises."""
        import web.app as app_mod
        with (
            patch.object(app_mod.db, "replace_salary_schedule", return_value=2),
            patch.object(app_mod.db, "upsert_salary_rules", side_effect=RuntimeError("rules fail")),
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
                    "schedule": self._SCHEDULE,
                    "rules": {"max_entry_experience": 10},
                },
                headers=HEADERS,
            )
        assert r.status_code == 500

    def test_import_prune_overrides_error_still_succeeds(self, client):
        """Lines 306-308: prune_audit_overrides raises but import still succeeds."""
        import web.app as app_mod
        with (
            patch.object(app_mod.db, "replace_salary_schedule", return_value=2),
            patch.object(app_mod.db, "upsert_salary_rules"),
            patch.object(app_mod.db, "get_salary_schedule", return_value=[]),
            patch.object(app_mod.db, "get_salary_rules", return_value=None),
            patch.object(app_mod.db, "prune_audit_overrides", side_effect=RuntimeError("prune fail")),
            patch.object(app_mod, "_normalize_district_name", return_value="Test SD"),
            patch.object(app_mod, "_normalize_lane_name", side_effect=lambda x: x),
        ):
            r = client.post(
                "/api/admin/salary-wizard/import",
                json={
                    "district_name": "Test SD",
                    "school_year": "2025-2026",
                    "schedule": self._SCHEDULE,
                    "rules": {"max_entry_experience": 10},
                },
                headers=HEADERS,
            )
        assert r.status_code == 200

    def test_import_with_existing_rows_saves_snapshot(self, client):
        """Lines 232-241: existing_rows triggers save_salary_history_snapshot."""
        import web.app as app_mod
        existing = [{"district_name": "Test SD", "experience_years": 0, "education_lane": "BA", "salary_amount": 39000}]
        existing_rules = {"school_year": "2024-2025"}
        with (
            patch.object(app_mod.db, "replace_salary_schedule", return_value=2),
            patch.object(app_mod.db, "upsert_salary_rules"),
            patch.object(app_mod.db, "get_salary_schedule", return_value=existing),
            patch.object(app_mod.db, "get_salary_rules", return_value=existing_rules),
            patch.object(app_mod.db, "save_salary_history_snapshot") as mock_snap,
            patch.object(app_mod.db, "prune_audit_overrides", return_value=0),
            patch.object(app_mod, "_normalize_district_name", return_value="Test SD"),
            patch.object(app_mod, "_normalize_lane_name", side_effect=lambda x: x),
        ):
            r = client.post(
                "/api/admin/salary-wizard/import",
                json={
                    "district_name": "Test SD",
                    "school_year": "2025-2026",
                    "schedule": self._SCHEDULE,
                    "rules": {"max_entry_experience": 10},
                },
                headers=HEADERS,
            )
        assert r.status_code == 200
        mock_snap.assert_called_once()

    def test_import_pdf_reimport_updates_technical(self, client):
        """Lines 259, 269: pdf_key present + existing rules → update_salary_rules_technical."""
        import web.app as app_mod
        existing_rules = {"school_year": "2025-2026", "notes": "existing notes"}
        with (
            patch.object(app_mod.db, "replace_salary_schedule", return_value=2),
            patch.object(app_mod.db, "get_salary_schedule", return_value=[]),
            patch.object(app_mod.db, "get_salary_rules", return_value=existing_rules),
            patch.object(app_mod.db, "update_salary_rules_technical") as mock_tech,
            patch.object(app_mod.db, "save_salary_history_snapshot"),
            patch.object(app_mod.db, "prune_audit_overrides", return_value=0),
            patch.object(app_mod, "_normalize_district_name", return_value="Test SD"),
            patch.object(app_mod, "_normalize_lane_name", side_effect=lambda x: x),
        ):
            r = client.post(
                "/api/admin/salary-wizard/import",
                json={
                    "district_name": "Test SD",
                    "school_year": "2025-2026",
                    "schedule": self._SCHEDULE,
                    "rules": {"max_entry_experience": 10},
                    "pdf_key": "abc123",
                },
                headers=HEADERS,
            )
        assert r.status_code == 200
        mock_tech.assert_called_once()


class TestGetDistrict:
    """Cover lines 326-348: salary-wizard get district endpoint."""

    def test_returns_annotated_schedule(self, client):
        import web.app as app_mod
        schedule = [
            {"district_name": "Test SD", "school_year": "2025-2026",
             "experience_years": 0, "education_lane": "BA", "salary_amount": 40000},
            {"district_name": "Test SD", "school_year": "2025-2026",
             "experience_years": 1, "education_lane": "BA", "salary_amount": 41000},
        ]
        data = {
            "schedule": schedule,
            "rules": {"max_entry_experience": 10},
            "overrides": {},
        }
        with patch.object(app_mod.db, "get_district_salary_full", return_value=data):
            r = client.get(
                "/api/admin/salary-wizard/district/Test%20SD",
                headers=HEADERS,
            )
        assert r.status_code == 200
        body = r.json()
        assert body["district_name"] == "Test SD"
        assert "schedule" in body
        assert "lanes" in body
        assert "experiences" in body
        assert "audit_summary" in body

    def test_empty_schedule_returns_404(self, client):
        import web.app as app_mod
        data = {"schedule": [], "rules": {}, "overrides": {}}
        with patch.object(app_mod.db, "get_district_salary_full", return_value=data):
            r = client.get(
                "/api/admin/salary-wizard/district/NoData%20SD",
                headers=HEADERS,
            )
        assert r.status_code == 404

    def test_db_error_returns_500(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_district_salary_full", side_effect=RuntimeError("db err")):
            r = client.get(
                "/api/admin/salary-wizard/district/Test%20SD",
                headers=HEADERS,
            )
        assert r.status_code == 500

    def test_with_school_year_query(self, client):
        import web.app as app_mod
        schedule = [
            {"district_name": "Test SD", "school_year": "2024-2025",
             "experience_years": 0, "education_lane": "MA", "salary_amount": 50000},
        ]
        data = {
            "schedule": schedule,
            "rules": {},
            "overrides": {"BA_0": {"note": "verified"}},
        }
        with patch.object(app_mod.db, "get_district_salary_full", return_value=data):
            r = client.get(
                "/api/admin/salary-wizard/district/Test%20SD?school_year=2024-2025",
                headers=HEADERS,
            )
        assert r.status_code == 200


class TestClearAuditErrors:
    """Cover lines 377-378, 393-394: exception paths for clear/unclear audit."""

    def test_clear_audit_error_returns_500(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "set_audit_cleared", side_effect=RuntimeError("fail")):
            r = client.post(
                "/api/admin/salary-wizard/district/Test%20SD/clear-audit?school_year=2025-2026",
                headers=HEADERS,
            )
        assert r.status_code == 500

    def test_unclear_audit_error_returns_500(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "set_audit_cleared", side_effect=RuntimeError("fail")):
            r = client.delete(
                "/api/admin/salary-wizard/district/Test%20SD/clear-audit?school_year=2025-2026",
                headers=HEADERS,
            )
        assert r.status_code == 500


class TestDeleteDistrictEdgeCases:
    """Cover lines 410, 413-415: delete with school_year, exception path."""

    def test_delete_with_school_year(self, client):
        """Soft-delete with school_year moves to trash."""
        import web.app as app_mod
        with patch.object(app_mod.db, "set_salary_status"):
            r = client.delete(
                "/api/admin/salary-wizard/district/Test%20SD?school_year=2025-2026",
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert r.json()["trashed"] is True

    def test_delete_without_school_year_returns_400(self, client):
        """Soft-delete without school_year is rejected."""
        r = client.delete(
            "/api/admin/salary-wizard/district/Test%20SD",
            headers=HEADERS,
        )
        assert r.status_code == 400

    def test_delete_db_error_returns_500(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "set_salary_status", side_effect=RuntimeError("fail")):
            r = client.delete(
                "/api/admin/salary-wizard/district/Test%20SD?school_year=2025-2026",
                headers=HEADERS,
            )
        assert r.status_code == 500


class TestPatchRulesEdgeCases:
    """Cover lines 430-431, 464-466: _pi ValueError, exception path."""

    def test_invalid_stipend_value_ignored(self, client):
        """Line 430-431: _pi returns None for non-numeric."""
        import web.app as app_mod
        with patch.object(app_mod.db, "upsert_salary_rules") as mock_upsert, \
             patch.object(app_mod.db, "get_salary_rules", return_value=None):
            r = client.patch(
                "/api/admin/salary-wizard/district/Test%20SD/rules",
                json={
                    "school_year": "2025-2026",
                    "rules": {
                        "stipends": {"nbct": "not-a-number", "bilingual": "5000"},
                    },
                },
                headers=HEADERS,
            )
        assert r.status_code == 200
        # Only "bilingual" should be in stipends (nbct is invalid)
        call_args = mock_upsert.call_args
        stipends_arg = call_args[0][4]  # 5th positional arg
        assert "bilingual" in stipends_arg
        assert "nbct" not in stipends_arg

    def test_patch_rules_db_error_returns_500(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "upsert_salary_rules", side_effect=RuntimeError("fail")):
            r = client.patch(
                "/api/admin/salary-wizard/district/Test%20SD/rules",
                json={"school_year": "2025-2026", "rules": {}},
                headers=HEADERS,
            )
        assert r.status_code == 500


class TestRenameDistrictErrors:
    """Cover lines 498-500: rename exception path."""

    def test_rename_db_error_returns_500(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "transaction", side_effect=RuntimeError("fail")):
            r = client.post(
                "/api/admin/salary-wizard/rename-district",
                json={"old_name": "Old SD", "new_name": "New SD"},
                headers=HEADERS,
            )
        assert r.status_code == 500


class TestRenameLaneErrors:
    """Cover lines 524-526: rename lane exception path."""

    def test_rename_lane_db_error_returns_500(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "rename_salary_lane", side_effect=RuntimeError("fail")):
            r = client.patch(
                "/api/admin/salary-wizard/district/Test%20SD/rename-lane",
                json={"school_year": "2025-2026", "old_lane": "BA", "new_lane": "BS"},
                headers=HEADERS,
            )
        assert r.status_code == 500


class TestHistoryListErrors:
    """Cover lines 542-544: history list exception path."""

    def test_history_list_db_error_returns_500(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "get_salary_history_snapshots", side_effect=RuntimeError("fail")):
            r = client.get(
                "/api/admin/salary-history/Test%20SD",
                headers=HEADERS,
            )
        assert r.status_code == 500


class TestHistoryDeleteErrors:
    """Cover lines 559-561: history delete exception path."""

    def test_history_delete_db_error_returns_500(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "delete_salary_history_snapshot", side_effect=RuntimeError("fail")):
            r = client.delete(
                "/api/admin/salary-history/1",
                headers=HEADERS,
            )
        assert r.status_code == 500


class TestVerifyOverrideEdgeCases:
    """Cover lines 588-589, 593-595: invalid step, db error."""

    def test_invalid_step_returns_400(self, client):
        r = client.post(
            "/api/admin/salary-wizard/verify-override",
            json={"district_name": "Test SD", "lane": "BA", "step": "not-int"},
            headers=HEADERS,
        )
        assert r.status_code == 400

    def test_set_override_db_error_returns_500(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "set_audit_override", side_effect=RuntimeError("fail")):
            r = client.post(
                "/api/admin/salary-wizard/verify-override",
                json={"district_name": "Test SD", "lane": "BA", "step": 5, "note": "ok"},
                headers=HEADERS,
            )
        assert r.status_code == 500


class TestDeleteOverrideErrors:
    """Cover lines 613-615: delete override db error."""

    def test_delete_override_db_error_returns_500(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "delete_audit_override", side_effect=RuntimeError("fail")):
            r = client.delete(
                "/api/admin/salary-wizard/verify-override?district_name=Test+SD&lane=BA&step=5",
                headers=HEADERS,
            )
        assert r.status_code == 500


class TestSalaryCoverageEdgeCases:
    """Cover lines 631-633, 639, 647-650, 656-658, 662-680."""

    @pytest.fixture(autouse=True)
    def _clear_coverage_cache(self):
        from web.routes.salary_wizard import _coverage_cache
        _coverage_cache["data"] = None
        _coverage_cache["ts"] = 0

    def test_coverage_db_error_returns_500(self, client):
        """Lines 631-633."""
        import web.app as app_mod
        with patch.object(app_mod.db, "get_salary_coverage", side_effect=RuntimeError("fail")):
            r = client.get("/api/admin/salary-coverage", headers=HEADERS)
        assert r.status_code == 500

    def test_coverage_with_district_data_and_updated_at(self, client):
        """Lines 639, 647-650, 662-680: full coverage result with updated_at timezone conversion."""
        import web.app as app_mod
        from datetime import datetime, timezone

        summary_rows = [{
            "district_name": "Test SD",
            "school_year": "2025-2026",
            "row_count": 10,
            "lane_count": 3,
            "max_experience": 30,
            "min_salary": 40000,
            "max_salary": 90000,
            "has_rules": True,
            "max_entry_experience": 10,
            "notes": "some notes",
            "updated_at": datetime(2025, 6, 15, 18, 30, 0, tzinfo=timezone.utc),
            "audit_overrides": {"audit_cleared_at": "2025-06-01"},
        }]
        schedule_rows = [
            {"district_name": "Test SD", "experience_years": 0, "education_lane": "BA", "salary_amount": 40000},
        ]
        mock_cur = MagicMock()
        mock_cur.__enter__ = lambda s: mock_cur
        mock_cur.__exit__ = MagicMock(return_value=False)
        mock_cur.fetchall.return_value = [("Test SD", "Front Range")]
        with (
            patch.object(app_mod.db, "get_salary_coverage", return_value=summary_rows),
            patch.object(app_mod.db, "get_all_salary_schedules", return_value=schedule_rows),
            patch.object(app_mod.db, "count_salary_districts", return_value=1),
            patch.object(app_mod.db, "_cursor", return_value=mock_cur),
            patch.object(app_mod.db, "get_all_audit_overrides", return_value={}),
            patch("web.routes.salary_wizard._audit_salary_rows", return_value={
                "status": "OK", "issues": [], "issue_objects": [], "warnings": [],
            }),
        ):
            r = client.get("/api/admin/salary-coverage", headers=HEADERS)
        assert r.status_code == 200
        body = r.json()
        assert body["district_count"] == 1
        assert len(body["districts"]) == 1
        d = body["districts"][0]
        assert d["district_name"] == "Test SD"
        assert d["updated_at"]  # Should have a formatted string
        assert "MT" in d["updated_at"]

    def test_coverage_with_naive_updated_at(self, client):
        """Lines 673-675: updated_at without tzinfo (naive datetime)."""
        import web.app as app_mod
        from datetime import datetime

        summary_rows = [{
            "district_name": "Test SD",
            "school_year": "2025-2026",
            "row_count": 5,
            "lane_count": 2,
            "max_experience": 20,
            "min_salary": 40000,
            "max_salary": 80000,
            "has_rules": False,
            "max_entry_experience": None,
            "notes": "",
            "updated_at": datetime(2025, 6, 15, 18, 30, 0),  # naive
            "audit_overrides": None,
        }]
        mock_cur = MagicMock()
        mock_cur.__enter__ = lambda s: mock_cur
        mock_cur.__exit__ = MagicMock(return_value=False)
        mock_cur.fetchall.return_value = []
        with (
            patch.object(app_mod.db, "get_salary_coverage", return_value=summary_rows),
            patch.object(app_mod.db, "get_all_salary_schedules", return_value=[]),
            patch.object(app_mod.db, "count_salary_districts", return_value=1),
            patch.object(app_mod.db, "_cursor", return_value=mock_cur),
            patch.object(app_mod.db, "get_all_audit_overrides", return_value={}),
            patch("web.routes.salary_wizard._audit_salary_rows", return_value={
                "status": "OK", "issues": [], "issue_objects": [], "warnings": [],
            }),
        ):
            r = client.get("/api/admin/salary-coverage", headers=HEADERS)
        assert r.status_code == 200
        d = r.json()["districts"][0]
        assert "MT" in d["updated_at"]

    def test_coverage_with_null_updated_at(self, client):
        """Line 678-679: updated_at is None → empty string."""
        import web.app as app_mod
        from web.routes.salary_wizard import _coverage_cache
        _coverage_cache["data"] = None
        _coverage_cache["ts"] = 0

        summary_rows = [{
            "district_name": "Test SD",
            "school_year": "2025-2026",
            "row_count": 5,
            "lane_count": 2,
            "max_experience": 20,
            "min_salary": 40000,
            "max_salary": 80000,
            "has_rules": False,
            "max_entry_experience": None,
            "notes": "",
            "updated_at": None,
            "audit_overrides": None,
        }]
        mock_cur = MagicMock()
        mock_cur.__enter__ = lambda s: mock_cur
        mock_cur.__exit__ = MagicMock(return_value=False)
        mock_cur.fetchall.return_value = []
        with (
            patch.object(app_mod.db, "get_salary_coverage", return_value=summary_rows),
            patch.object(app_mod.db, "get_all_salary_schedules", return_value=[]),
            patch.object(app_mod.db, "count_salary_districts", return_value=1),
            patch.object(app_mod.db, "_cursor", return_value=mock_cur),
            patch.object(app_mod.db, "get_all_audit_overrides", return_value={}),
            patch("web.routes.salary_wizard._audit_salary_rows", return_value={
                "status": "OK", "issues": [], "issue_objects": [], "warnings": [],
            }),
        ):
            r = client.get("/api/admin/salary-coverage", headers=HEADERS)
        assert r.status_code == 200
        d = r.json()["districts"][0]
        assert d["updated_at"] == ""

    def test_coverage_region_load_fails_gracefully(self, client):
        """Lines 647-650: district region query fails but coverage still works."""
        import web.app as app_mod

        mock_cur = MagicMock()
        mock_cur.__enter__ = lambda s: mock_cur
        mock_cur.__exit__ = MagicMock(return_value=False)
        mock_cur.execute.side_effect = RuntimeError("region query fail")
        with (
            patch.object(app_mod.db, "get_salary_coverage", return_value=[]),
            patch.object(app_mod.db, "get_all_salary_schedules", return_value=[]),
            patch.object(app_mod.db, "count_salary_districts", return_value=0),
            patch.object(app_mod.db, "_cursor", return_value=mock_cur),
            patch.object(app_mod.db, "get_all_audit_overrides", return_value={}),
        ):
            r = client.get("/api/admin/salary-coverage", headers=HEADERS)
        assert r.status_code == 200

    def test_coverage_audit_overrides_load_fails_gracefully(self, client):
        """Lines 656-658: get_all_audit_overrides fails but coverage still works."""
        import web.app as app_mod
        from web.routes.salary_wizard import _coverage_cache

        # Clear the coverage cache so this test doesn't read stale data
        _coverage_cache["data"] = None
        _coverage_cache["ts"] = 0

        mock_cur = MagicMock()
        mock_cur.__enter__ = lambda s: mock_cur
        mock_cur.__exit__ = MagicMock(return_value=False)
        mock_cur.fetchall.return_value = []
        with (
            patch.object(app_mod.db, "get_salary_coverage", return_value=[]),
            patch.object(app_mod.db, "get_all_salary_schedules", return_value=[]),
            patch.object(app_mod.db, "count_salary_districts", return_value=0),
            patch.object(app_mod.db, "_cursor", return_value=mock_cur),
            patch.object(app_mod.db, "get_all_audit_overrides", side_effect=RuntimeError("fail")),
            patch.object(app_mod.db, "get_archive_folders", return_value=[]),
        ):
            r = client.get("/api/admin/salary-coverage", headers=HEADERS)
        assert r.status_code == 200


# =============================================================================
# NEW TESTS — Tighter coverage of recent salary_wizard.py features
# =============================================================================

_SCHEDULE = [
    {"experience_years": 0, "education_lane": "BA", "salary_amount": 40000},
    {"experience_years": 1, "education_lane": "BA", "salary_amount": 41000},
]


class TestImportPreservesStatus:
    """Import preserves pre-existing status: archived stays archived, not reset to 'staged'."""

    def test_archived_stays_archived_on_reimport(self, client):
        import web.app as app_mod
        # Simulate existing rules with status="archived"
        existing_rules = {"school_year": "2025-2026", "status": "archived"}
        with (
            patch.object(app_mod.db, "replace_salary_schedule", return_value=2),
            patch.object(app_mod.db, "upsert_salary_rules"),
            patch.object(app_mod.db, "get_salary_schedule", return_value=[]),
            patch.object(app_mod.db, "get_salary_rules", return_value=existing_rules),
            patch.object(app_mod.db, "prune_audit_overrides", return_value=0),
            patch.object(app_mod.db, "set_salary_status") as mock_status,
            patch.object(app_mod, "_normalize_district_name", return_value="Test SD"),
            patch.object(app_mod, "_normalize_lane_name", side_effect=lambda x: x),
        ):
            r = client.post(
                "/api/admin/salary-wizard/import",
                json={
                    "district_name": "Test SD",
                    "school_year": "2025-2026",
                    "schedule": _SCHEDULE,
                    "rules": {"max_entry_experience": 10},
                },
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert r.json()["status"] == "archived"
        mock_status.assert_called_once_with("Test SD", "2025-2026", "archived")

    def test_new_import_gets_staged(self, client):
        """Brand-new district (no pre-existing rules) lands in 'staged'."""
        import web.app as app_mod
        with (
            patch.object(app_mod.db, "replace_salary_schedule", return_value=2),
            patch.object(app_mod.db, "upsert_salary_rules"),
            patch.object(app_mod.db, "get_salary_schedule", return_value=[]),
            patch.object(app_mod.db, "get_salary_rules", return_value=None),
            patch.object(app_mod.db, "prune_audit_overrides", return_value=0),
            patch.object(app_mod.db, "set_salary_status") as mock_status,
            patch.object(app_mod, "_normalize_district_name", return_value="New SD"),
            patch.object(app_mod, "_normalize_lane_name", side_effect=lambda x: x),
        ):
            r = client.post(
                "/api/admin/salary-wizard/import",
                json={
                    "district_name": "New SD",
                    "school_year": "2025-2026",
                    "schedule": _SCHEDULE,
                    "rules": {},
                },
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert r.json()["status"] == "staged"
        mock_status.assert_called_once_with("New SD", "2025-2026", "staged")

    def test_trashed_resets_to_staged(self, client):
        """Previously trashed data resets to 'staged' on reimport."""
        import web.app as app_mod
        existing_rules = {"school_year": "2025-2026", "status": "trashed"}
        with (
            patch.object(app_mod.db, "replace_salary_schedule", return_value=2),
            patch.object(app_mod.db, "upsert_salary_rules"),
            patch.object(app_mod.db, "get_salary_schedule", return_value=[]),
            patch.object(app_mod.db, "get_salary_rules", return_value=existing_rules),
            patch.object(app_mod.db, "prune_audit_overrides", return_value=0),
            patch.object(app_mod.db, "set_salary_status") as mock_status,
            patch.object(app_mod, "_normalize_district_name", return_value="Test SD"),
            patch.object(app_mod, "_normalize_lane_name", side_effect=lambda x: x),
        ):
            r = client.post(
                "/api/admin/salary-wizard/import",
                json={
                    "district_name": "Test SD",
                    "school_year": "2025-2026",
                    "schedule": _SCHEDULE,
                    "rules": {},
                },
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert r.json()["status"] == "staged"
        mock_status.assert_called_once_with("Test SD", "2025-2026", "staged")


class TestImportRejectsNANames:
    """Import rejects N/A, NA, UNKNOWN, TBD as district names."""

    @pytest.mark.parametrize("bad_name", ["N/A", "NA", "UNKNOWN", "TBD", "n/a", "tbd"])
    def test_na_district_rejected(self, client, bad_name):
        r = client.post(
            "/api/admin/salary-wizard/import",
            json={
                "district_name": bad_name,
                "school_year": "2025-2026",
                "schedule": _SCHEDULE,
            },
            headers=HEADERS,
        )
        assert r.status_code == 400
        assert "Invalid district name" in r.json()["detail"]

    def test_empty_name_rejected(self, client):
        r = client.post(
            "/api/admin/salary-wizard/import",
            json={
                "district_name": "  ",
                "school_year": "2025-2026",
                "schedule": _SCHEDULE,
            },
            headers=HEADERS,
        )
        assert r.status_code == 400


class TestPatchRulesNormalizesName:
    """PATCH rules normalizes district name via _normalize_district_name."""

    def test_name_is_normalized(self, client):
        import web.app as app_mod
        with (
            patch.object(app_mod.db, "upsert_salary_rules") as mock_upsert,
            patch.object(app_mod.db, "get_salary_rules", return_value=None),
            patch.object(app_mod, "_normalize_district_name", return_value="Denver PS"),
        ):
            r = client.patch(
                "/api/admin/salary-wizard/district/denver%20ps/rules",
                json={"school_year": "2025-2026", "rules": {"max_entry_experience": 10}},
                headers=HEADERS,
            )
        assert r.status_code == 200
        assert r.json()["district_name"] == "Denver PS"
        # The upsert should have been called with the normalized name
        assert mock_upsert.call_args[0][0] == "Denver PS"


class TestPatchRulesPercentStipends:
    """PATCH rules preserves percentage stipends (keys ending in _pct parsed as float)."""

    def test_pct_stipend_parsed_as_float(self, client):
        import web.app as app_mod
        with (
            patch.object(app_mod.db, "upsert_salary_rules") as mock_upsert,
            patch.object(app_mod.db, "get_salary_rules", return_value=None),
        ):
            r = client.patch(
                "/api/admin/salary-wizard/district/Test%20SD/rules",
                json={
                    "school_year": "2025-2026",
                    "rules": {
                        "stipends": {
                            "nbct": "5000",
                            "bilingual_pct": "3.5",
                        },
                    },
                },
                headers=HEADERS,
            )
        assert r.status_code == 200
        stipends_arg = mock_upsert.call_args[0][4]
        assert stipends_arg["nbct"] == 5000  # int for flat amount
        assert stipends_arg["bilingual_pct"] == 3.5  # float for pct key


class TestRenameMergesBehavior:
    """Rename merges instead of destructively deleting target data."""

    def test_rename_uses_merge_sql(self, client):
        """Verify the rename does a merge (UPDATE ... NOT IN) not a blind overwrite."""
        import web.app as app_mod
        mock_cur = MagicMock()
        mock_cur.__enter__ = lambda s: mock_cur
        mock_cur.__exit__ = MagicMock(return_value=False)
        mock_cur.rowcount = 3
        mock_cur.fetchone.return_value = ("active",)

        with patch.object(app_mod.db, "transaction", return_value=mock_cur):
            r = client.post(
                "/api/admin/salary-wizard/rename-district",
                json={"old_name": "Old SD", "new_name": "New SD"},
                headers=HEADERS,
            )
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        # Check that execute was called with merge-style SQL (NOT IN subquery)
        sql_calls = [str(call) for call in mock_cur.execute.call_args_list]
        merge_found = any("NOT IN" in s for s in sql_calls)
        assert merge_found, "Rename should use merge-style SQL with NOT IN subquery"


class TestChangeYearCopiesMetadata:
    """Change-year copies hidden_from_calc and audit_overrides via copy_salary_schedule."""

    def test_change_year_returns_200(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "copy_salary_schedule", return_value=10) as mock_copy:
            r = client.patch(
                "/api/admin/salary-wizard/district/Test%20SD/change-year",
                json={"old_school_year": "2024-2025", "new_school_year": "2025-2026"},
                headers=HEADERS,
            )
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["rows_copied"] == 10
        mock_copy.assert_called_once_with("Test SD", "2024-2025", "2025-2026")

    def test_change_year_same_year_returns_400(self, client):
        r = client.patch(
            "/api/admin/salary-wizard/district/Test%20SD/change-year",
            json={"old_school_year": "2025-2026", "new_school_year": "2025-2026"},
            headers=HEADERS,
        )
        assert r.status_code == 400

    def test_change_year_missing_fields_returns_400(self, client):
        r = client.patch(
            "/api/admin/salary-wizard/district/Test%20SD/change-year",
            json={"old_school_year": "2025-2026"},
            headers=HEADERS,
        )
        assert r.status_code == 400

    def test_change_year_db_error_returns_500(self, client):
        import web.app as app_mod
        with patch.object(app_mod.db, "copy_salary_schedule", side_effect=RuntimeError("fail")):
            r = client.patch(
                "/api/admin/salary-wizard/district/Test%20SD/change-year",
                json={"old_school_year": "2024-2025", "new_school_year": "2025-2026"},
                headers=HEADERS,
            )
        assert r.status_code == 500


class TestIsNonUnionRoundTrip:
    """is_non_union persists through import and patch-rules."""

    def test_import_passes_is_non_union(self, client):
        import web.app as app_mod
        with (
            patch.object(app_mod.db, "replace_salary_schedule", return_value=2),
            patch.object(app_mod.db, "upsert_salary_rules") as mock_upsert,
            patch.object(app_mod.db, "get_salary_schedule", return_value=[]),
            patch.object(app_mod.db, "get_salary_rules", return_value=None),
            patch.object(app_mod.db, "prune_audit_overrides", return_value=0),
            patch.object(app_mod.db, "set_salary_status"),
            patch.object(app_mod, "_normalize_district_name", return_value="Test SD"),
            patch.object(app_mod, "_normalize_lane_name", side_effect=lambda x: x),
        ):
            r = client.post(
                "/api/admin/salary-wizard/import",
                json={
                    "district_name": "Test SD",
                    "school_year": "2025-2026",
                    "schedule": _SCHEDULE,
                    "rules": {"is_non_union": True},
                },
                headers=HEADERS,
            )
        assert r.status_code == 200
        # is_non_union is the last positional arg to upsert_salary_rules
        call_args = mock_upsert.call_args
        assert call_args[0][-1] is True  # is_non_union=True

    def test_patch_rules_passes_is_non_union(self, client):
        import web.app as app_mod
        with (
            patch.object(app_mod.db, "upsert_salary_rules") as mock_upsert,
            patch.object(app_mod.db, "get_salary_rules", return_value=None),
        ):
            r = client.patch(
                "/api/admin/salary-wizard/district/Test%20SD/rules",
                json={
                    "school_year": "2025-2026",
                    "rules": {"is_non_union": True},
                },
                headers=HEADERS,
            )
        assert r.status_code == 200
        call_args = mock_upsert.call_args
        assert call_args[0][-1] is True  # is_non_union=True

    def test_import_is_non_union_defaults_false(self, client):
        """When is_non_union is not provided in rules, it defaults to False."""
        import web.app as app_mod
        with (
            patch.object(app_mod.db, "replace_salary_schedule", return_value=2),
            patch.object(app_mod.db, "upsert_salary_rules") as mock_upsert,
            patch.object(app_mod.db, "get_salary_schedule", return_value=[]),
            patch.object(app_mod.db, "get_salary_rules", return_value=None),
            patch.object(app_mod.db, "prune_audit_overrides", return_value=0),
            patch.object(app_mod.db, "set_salary_status"),
            patch.object(app_mod, "_normalize_district_name", return_value="Test SD"),
            patch.object(app_mod, "_normalize_lane_name", side_effect=lambda x: x),
        ):
            r = client.post(
                "/api/admin/salary-wizard/import",
                json={
                    "district_name": "Test SD",
                    "school_year": "2025-2026",
                    "schedule": _SCHEDULE,
                    "rules": {"notes": "some note"},  # truthy rules, no is_non_union
                },
                headers=HEADERS,
            )
        assert r.status_code == 200
        call_args = mock_upsert.call_args
        assert call_args[0][-1] is False  # is_non_union defaults to False
