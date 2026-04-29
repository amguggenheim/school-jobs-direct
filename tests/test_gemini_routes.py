"""
Tests for web/routes/gemini.py — Gemini extraction API routes.

Covers:
  POST  /api/admin/salary-wizard
  GET   /api/admin/salary-wizard/job/{job_id}
  GET   /api/admin/salary-wizard/pdf/{pdf_key}
  GET   /api/admin/cba/pdf/{cba_pdf_key}
  POST  /api/admin/cba/store-pdf
  POST  /api/admin/salary-wizard/store-pdf
  POST  /api/admin/cba-rules-extract
  PATCH /api/admin/salary-wizard/district/{district_name}/source-url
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

_ADMIN_KEY = "test-admin-key-gemini"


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
        patch("storage.postgres_db.PostgresDB.store_cba_pdf", return_value=None),
        patch("storage.postgres_db.PostgresDB.get_cba_pdf", return_value=None),
        patch("storage.postgres_db.PostgresDB.store_salary_pdf", return_value=None),
        patch("storage.postgres_db.PostgresDB.get_salary_pdf", return_value=None),
        patch("web.app.APScheduler", create=True),
        patch("apscheduler.schedulers.background.BackgroundScheduler", create=True),
        patch.dict(os.environ, env_patch),
    ):
        from web.app import app
        with TestClient(app, raise_server_exceptions=False) as c:
            yield c


@pytest.fixture(autouse=True)
def _clean_job_tracker():
    """Remove any jobs created during tests."""
    import web.app as app_mod
    old_cache = dict(app_mod.job_tracker._cache)
    old_meta = dict(app_mod.job_tracker._meta)
    yield
    app_mod.job_tracker._cache.clear()
    app_mod.job_tracker._cache.update(old_cache)
    app_mod.job_tracker._meta.clear()
    app_mod.job_tracker._meta.update(old_meta)


def _headers():
    return {"X-Admin-Key": _ADMIN_KEY}


# ---------------------------------------------------------------------------
# Helper: tiny valid PDF bytes (just enough magic bytes)
# ---------------------------------------------------------------------------
_TINY_PDF = b"%PDF-1.4 fake content for testing"


# ===================================================================
# POST /api/admin/salary-wizard
# ===================================================================

class TestSalaryWizardExtract:
    """POST /api/admin/salary-wizard"""

    def test_no_auth(self, client):
        resp = client.post(
            "/api/admin/salary-wizard",
            files={"file": ("test.pdf", _TINY_PDF, "application/pdf")},
        )
        assert resp.status_code == 403

    def test_non_pdf_rejected(self, client):
        resp = client.post(
            "/api/admin/salary-wizard",
            files={"file": ("test.txt", b"hello", "text/plain")},
            headers=_headers(),
        )
        assert resp.status_code == 400
        assert "PDF" in resp.json()["detail"]

    def test_oversized_pdf_rejected(self, client):
        big = b"%PDF" + b"\x00" * (21 * 1024 * 1024)
        resp = client.post(
            "/api/admin/salary-wizard",
            files={"file": ("big.pdf", big, "application/pdf")},
            headers=_headers(),
        )
        assert resp.status_code == 413

    def test_success_returns_job_id(self, client):
        import web.app as _app
        _app._WIZARD_PDF_DIR = Path("/tmp/test_wizard_pdfs_gemini")
        _app._WIZARD_PDF_DIR.mkdir(parents=True, exist_ok=True)
        resp = client.post(
            "/api/admin/salary-wizard",
            files={"file": ("schedule.pdf", _TINY_PDF, "application/pdf")},
            headers=_headers(),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "job_id" in data
        assert len(data["job_id"]) == 10


# ===================================================================
# GET /api/admin/salary-wizard/job/{job_id}
# ===================================================================

class TestSalaryWizardJobStatus:
    """GET /api/admin/salary-wizard/job/{job_id}"""

    def test_no_auth(self, client):
        resp = client.get("/api/admin/salary-wizard/job/abc123")
        assert resp.status_code == 403

    def test_job_not_found(self, client):
        resp = client.get(
            "/api/admin/salary-wizard/job/nonexistent99",
            headers=_headers(),
        )
        assert resp.status_code == 404
        assert "not found" in resp.json()["detail"].lower()

    def test_job_found(self, client):
        import web.app as _app
        job_id = "testjob001"
        _app.job_tracker.create(job_id, "extract", {
            "status": "done",
            "progress": "complete",
            "result": {"district_name": "Test"},
            "error": None,
        })
        resp = client.get(
            f"/api/admin/salary-wizard/job/{job_id}",
            headers=_headers(),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "done"


# ===================================================================
# GET /api/admin/salary-wizard/pdf/{pdf_key}
# ===================================================================

class TestSalaryWizardServePdf:
    """GET /api/admin/salary-wizard/pdf/{pdf_key}"""

    def test_no_auth(self, client):
        resp = client.get("/api/admin/salary-wizard/pdf/" + "a" * 32)
        assert resp.status_code == 403

    def test_query_param_auth(self, client):
        """Auth via ?key= query param should work."""
        resp = client.get(
            "/api/admin/salary-wizard/pdf/" + "b" * 32,
            params={"key": "wrong-key"},
        )
        assert resp.status_code == 403

    def test_invalid_key_format(self, client):
        resp = client.get(
            "/api/admin/salary-wizard/pdf/not-hex!",
            headers={"X-Admin-Key": _ADMIN_KEY},
        )
        assert resp.status_code == 400
        assert "Invalid PDF key" in resp.json()["detail"]

    def test_key_wrong_length(self, client):
        resp = client.get(
            "/api/admin/salary-wizard/pdf/abcdef",
            headers={"X-Admin-Key": _ADMIN_KEY},
        )
        assert resp.status_code == 400

    def test_pdf_not_found(self, client):
        import web.app as _app
        _app._WIZARD_PDF_DIR = Path("/tmp/test_wizard_pdfs_gemini_empty")
        _app._WIZARD_PDF_DIR.mkdir(parents=True, exist_ok=True)
        fake_key = "a" * 32
        resp = client.get(
            f"/api/admin/salary-wizard/pdf/{fake_key}",
            headers={"X-Admin-Key": _ADMIN_KEY},
        )
        assert resp.status_code == 404

    def test_pdf_served(self, client):
        import web.app as _app
        _app._WIZARD_PDF_DIR = Path("/tmp/test_wizard_pdfs_gemini_serve")
        _app._WIZARD_PDF_DIR.mkdir(parents=True, exist_ok=True)
        fake_key = "c" * 32
        pdf_path = _app._WIZARD_PDF_DIR / f"{fake_key}.pdf"
        pdf_path.write_bytes(_TINY_PDF)
        resp = client.get(
            f"/api/admin/salary-wizard/pdf/{fake_key}",
            headers={"X-Admin-Key": _ADMIN_KEY},
        )
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/pdf"

    def test_pdf_served_when_disk_unwritable(self, client):
        """Render's ephemeral filesystem can fail write_bytes. The route must
        still stream bytes from the DB blob instead of 500ing."""
        import web.app as _app
        _app._WIZARD_PDF_DIR = Path("/tmp/test_wizard_pdfs_gemini_unwritable")
        _app._WIZARD_PDF_DIR.mkdir(parents=True, exist_ok=True)
        fake_key = "c1" + "0" * 30
        with patch(
            "storage.postgres_db.PostgresDB.get_salary_pdf",
            return_value=(_TINY_PDF, "x.pdf"),
        ), patch.object(Path, "write_bytes", side_effect=OSError("read-only fs")):
            resp = client.get(
                f"/api/admin/salary-wizard/pdf/{fake_key}",
                headers={"X-Admin-Key": _ADMIN_KEY},
            )
        assert resp.status_code == 200
        assert resp.content == _TINY_PDF


# ===================================================================
# GET /api/admin/cba/pdf/{cba_pdf_key}
# ===================================================================

class TestCbaServePdf:
    """GET /api/admin/cba/pdf/{cba_pdf_key}"""

    def test_no_auth(self, client):
        resp = client.get("/api/admin/cba/pdf/" + "a" * 32)
        assert resp.status_code == 403

    def test_invalid_key(self, client):
        resp = client.get(
            "/api/admin/cba/pdf/xyz123",
            headers={"X-Admin-Key": _ADMIN_KEY},
        )
        assert resp.status_code == 400

    def test_not_found(self, client):
        import web.app as _app
        _app._WIZARD_PDF_DIR = Path("/tmp/test_wizard_pdfs_gemini_cba_empty")
        _app._WIZARD_PDF_DIR.mkdir(parents=True, exist_ok=True)
        resp = client.get(
            "/api/admin/cba/pdf/" + "d" * 32,
            headers={"X-Admin-Key": _ADMIN_KEY},
        )
        assert resp.status_code == 404

    def test_served(self, client):
        import web.app as _app
        _app._WIZARD_PDF_DIR = Path("/tmp/test_wizard_pdfs_gemini_cba_serve")
        _app._WIZARD_PDF_DIR.mkdir(parents=True, exist_ok=True)
        fake_key = "e" * 32
        pdf_path = _app._WIZARD_PDF_DIR / f"cba_{fake_key}.pdf"
        pdf_path.write_bytes(_TINY_PDF)
        resp = client.get(
            f"/api/admin/cba/pdf/{fake_key}",
            headers={"X-Admin-Key": _ADMIN_KEY},
        )
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/pdf"

    def test_served_when_disk_unwritable(self, client):
        """Disk-cache write failure must not surface as 500 — fall back to DB stream."""
        import web.app as _app
        _app._WIZARD_PDF_DIR = Path("/tmp/test_wizard_pdfs_gemini_cba_unwritable")
        _app._WIZARD_PDF_DIR.mkdir(parents=True, exist_ok=True)
        fake_key = "e1" + "0" * 30
        with patch(
            "storage.postgres_db.PostgresDB.get_cba_pdf",
            return_value=(_TINY_PDF, "x.pdf"),
        ), patch.object(Path, "write_bytes", side_effect=OSError("read-only fs")):
            resp = client.get(
                f"/api/admin/cba/pdf/{fake_key}",
                headers={"X-Admin-Key": _ADMIN_KEY},
            )
        assert resp.status_code == 200
        assert resp.content == _TINY_PDF


# ===================================================================
# POST /api/admin/cba/store-pdf
# ===================================================================

class TestCbaStorePdf:
    """POST /api/admin/cba/store-pdf"""

    def test_no_auth(self, client):
        resp = client.post(
            "/api/admin/cba/store-pdf",
            files={"file": ("cba.pdf", _TINY_PDF, "application/pdf")},
        )
        assert resp.status_code == 403

    def test_non_pdf_rejected(self, client):
        resp = client.post(
            "/api/admin/cba/store-pdf",
            files={"file": ("doc.docx", b"word", "application/octet-stream")},
            headers=_headers(),
        )
        assert resp.status_code == 400

    def test_oversized_rejected(self, client):
        big = b"%PDF" + b"\x00" * (51 * 1024 * 1024)
        resp = client.post(
            "/api/admin/cba/store-pdf",
            files={"file": ("big.pdf", big, "application/pdf")},
            headers=_headers(),
        )
        assert resp.status_code == 413

    def test_success(self, client):
        import web.app as _app
        _app._WIZARD_PDF_DIR = Path("/tmp/test_wizard_pdfs_gemini_cba_store")
        _app._WIZARD_PDF_DIR.mkdir(parents=True, exist_ok=True)
        resp = client.post(
            "/api/admin/cba/store-pdf",
            files={"file": ("my_cba.pdf", _TINY_PDF, "application/pdf")},
            headers=_headers(),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "cba_pdf_key" in data
        assert "url" in data
        assert data["filename"] == "my_cba.pdf"


# ===================================================================
# POST /api/admin/salary-wizard/store-pdf
# ===================================================================

class TestSalaryWizardStorePdf:
    """POST /api/admin/salary-wizard/store-pdf"""

    def test_no_auth(self, client):
        resp = client.post(
            "/api/admin/salary-wizard/store-pdf",
            files={"file": ("sal.pdf", _TINY_PDF, "application/pdf")},
        )
        assert resp.status_code == 403

    def test_non_pdf_rejected(self, client):
        resp = client.post(
            "/api/admin/salary-wizard/store-pdf",
            files={"file": ("data.csv", b"a,b,c", "text/csv")},
            headers=_headers(),
        )
        assert resp.status_code == 400

    def test_oversized_rejected(self, client):
        big = b"%PDF" + b"\x00" * (51 * 1024 * 1024)
        resp = client.post(
            "/api/admin/salary-wizard/store-pdf",
            files={"file": ("big.pdf", big, "application/pdf")},
            headers=_headers(),
        )
        assert resp.status_code == 413

    def test_success(self, client):
        import web.app as _app
        _app._WIZARD_PDF_DIR = Path("/tmp/test_wizard_pdfs_gemini_sal_store")
        _app._WIZARD_PDF_DIR.mkdir(parents=True, exist_ok=True)
        resp = client.post(
            "/api/admin/salary-wizard/store-pdf",
            files={"file": ("sal_sched.pdf", _TINY_PDF, "application/pdf")},
            headers=_headers(),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "pdf_key" in data
        assert "url" in data
        assert data["filename"] == "sal_sched.pdf"


# ===================================================================
# POST /api/admin/cba-rules-extract
# ===================================================================

class TestCbaRulesExtract:
    """POST /api/admin/cba-rules-extract"""

    def test_no_auth(self, client):
        resp = client.post(
            "/api/admin/cba-rules-extract",
            files={"file": ("cba.pdf", _TINY_PDF, "application/pdf")},
        )
        assert resp.status_code == 403

    def test_non_pdf_rejected(self, client):
        resp = client.post(
            "/api/admin/cba-rules-extract",
            files={"file": ("rules.txt", b"rules", "text/plain")},
            headers=_headers(),
        )
        assert resp.status_code == 400

    def test_oversized_rejected(self, client):
        big = b"%PDF" + b"\x00" * (51 * 1024 * 1024)
        resp = client.post(
            "/api/admin/cba-rules-extract",
            files={"file": ("huge.pdf", big, "application/pdf")},
            headers=_headers(),
        )
        assert resp.status_code == 413

    @patch("web.routes.gemini._run_cba_gemini")
    @patch("web.routes.gemini._format_cba_notes")
    def test_success(self, mock_format, mock_gemini, client):
        import web.app as _app
        _app._WIZARD_PDF_DIR = Path("/tmp/test_wizard_pdfs_gemini_cba_extract")
        _app._WIZARD_PDF_DIR.mkdir(parents=True, exist_ok=True)

        mock_gemini.return_value = {
            "meta": {"district": "Test SD"},
            "rules": {"max_entry_experience": 10},
            "extraction_confidence": {"overall": "high"},
        }
        mock_format.return_value = "Formatted notes"

        resp = client.post(
            "/api/admin/cba-rules-extract",
            files={"file": ("cba.pdf", _TINY_PDF, "application/pdf")},
            headers=_headers(),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "meta" in data
        assert "rules" in data
        assert "formatted_notes" in data
        assert data["formatted_notes"] == "Formatted notes"
        assert "cba_pdf_key" in data

    @patch("web.routes.gemini._run_cba_gemini")
    def test_gemini_failure(self, mock_gemini, client):
        import web.app as _app
        _app._WIZARD_PDF_DIR = Path("/tmp/test_wizard_pdfs_gemini_cba_fail")
        _app._WIZARD_PDF_DIR.mkdir(parents=True, exist_ok=True)

        mock_gemini.side_effect = RuntimeError("Gemini API unavailable")

        resp = client.post(
            "/api/admin/cba-rules-extract",
            files={"file": ("cba.pdf", _TINY_PDF, "application/pdf")},
            headers=_headers(),
        )
        assert resp.status_code == 500
        assert "extraction failed" in resp.json()["detail"].lower()


# ===================================================================
# PATCH /api/admin/salary-wizard/district/{district_name}/source-url
# ===================================================================

class TestPatchSourceUrl:
    """PATCH /api/admin/salary-wizard/district/{district_name}/source-url"""

    def test_no_auth(self, client):
        resp = client.patch(
            "/api/admin/salary-wizard/district/TestSD/source-url",
            json={"school_year": "2025-2026", "source_url": "https://example.com"},
        )
        assert resp.status_code == 403

    def test_missing_school_year(self, client):
        resp = client.patch(
            "/api/admin/salary-wizard/district/TestSD/source-url",
            json={"source_url": "https://example.com"},
            headers=_headers(),
        )
        assert resp.status_code == 400
        assert "school_year" in resp.json()["detail"].lower()

    def test_empty_school_year(self, client):
        resp = client.patch(
            "/api/admin/salary-wizard/district/TestSD/source-url",
            json={"school_year": "  ", "source_url": "https://example.com"},
            headers=_headers(),
        )
        assert resp.status_code == 400

    def test_success(self, client):
        import web.app as _app
        _app.db.update_source_url = MagicMock()
        resp = client.patch(
            "/api/admin/salary-wizard/district/TestSD/source-url",
            json={"school_year": "2025-2026", "source_url": "https://example.com/schedule.pdf"},
            headers=_headers(),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True
        assert data["district_name"] == "TestSD"
        assert data["school_year"] == "2025-2026"

    def test_db_error(self, client):
        import web.app as _app
        _app.db.update_source_url = MagicMock(side_effect=RuntimeError("DB connection lost"))
        resp = client.patch(
            "/api/admin/salary-wizard/district/TestSD/source-url",
            json={"school_year": "2025-2026", "source_url": "https://example.com"},
            headers=_headers(),
        )
        assert resp.status_code == 500
