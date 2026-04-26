"""
Tests for web/services/scraper_diagnostics.py — mocked Gemini + email + HTTP.

No real API calls or network requests. All external dependencies are mocked.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch, call
import pytest

from web.services.scraper_diagnostics import (
    diagnose_district,
    _fetch_html_sample,
    _get_recent_errors,
    _call_gemini,
    _record_diagnosis,
)


# ---------------------------------------------------------------------------
# _fetch_html_sample
# ---------------------------------------------------------------------------

class TestFetchHtmlSample:
    @patch("web.services.scraper_diagnostics.requests.get")
    def test_returns_status_and_body(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = "<html><body>Jobs here</body></html>"
        mock_get.return_value = mock_resp

        result = _fetch_html_sample("https://example.com/jobs")
        assert result.startswith("HTTP 200")
        assert "Jobs here" in result

    @patch("web.services.scraper_diagnostics.requests.get")
    def test_truncates_to_max_bytes(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = "x" * 50_000
        mock_get.return_value = mock_resp

        result = _fetch_html_sample("https://example.com")
        # 10_000 chars of body + "HTTP 200\n" prefix
        assert len(result) <= 10_010

    @patch("web.services.scraper_diagnostics.requests.get")
    def test_returns_error_on_timeout(self, mock_get):
        mock_get.side_effect = Exception("Connection timed out")

        result = _fetch_html_sample("https://example.com")
        assert "Failed to fetch URL" in result
        assert "Connection timed out" in result

    @patch("web.services.scraper_diagnostics.requests.get")
    def test_returns_403_status(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.status_code = 403
        mock_resp.text = "Forbidden"
        mock_get.return_value = mock_resp

        result = _fetch_html_sample("https://example.com")
        assert "HTTP 403" in result


# ---------------------------------------------------------------------------
# _get_recent_errors
# ---------------------------------------------------------------------------

class TestGetRecentErrors:
    def test_returns_formatted_errors(self):
        mock_db = MagicMock()
        mock_cur = MagicMock()
        mock_cur.fetchall.return_value = [
            ("Connection reset", "2026-03-20 04:00:00"),
            ("Timeout after 30s", "2026-03-19 04:00:00"),
        ]
        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_cur)
        mock_ctx.__exit__ = MagicMock(return_value=False)
        mock_db._cursor.return_value = mock_ctx

        result = _get_recent_errors(mock_db, "Test District")
        assert "Connection reset" in result
        assert "Timeout after 30s" in result
        assert "2026-03-20" in result

    def test_returns_message_when_no_errors(self):
        mock_db = MagicMock()
        mock_cur = MagicMock()
        mock_cur.fetchall.return_value = []
        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_cur)
        mock_ctx.__exit__ = MagicMock(return_value=False)
        mock_db._cursor.return_value = mock_ctx

        result = _get_recent_errors(mock_db, "Test District")
        assert "No recent error messages" in result

    def test_returns_message_on_db_error(self):
        mock_db = MagicMock()
        mock_db._cursor.side_effect = Exception("DB connection lost")

        result = _get_recent_errors(mock_db, "Test District")
        assert "Could not retrieve error history" in result


# ---------------------------------------------------------------------------
# _call_gemini
# ---------------------------------------------------------------------------

class TestCallGemini:
    @patch.dict("os.environ", {"GOOGLE_API_KEY": ""}, clear=False)
    def test_returns_empty_without_api_key(self):
        with patch.dict("os.environ", {"GOOGLE_API_KEY": "", "GEMINI_API_KEY": ""}, clear=False):
            result = _call_gemini("District", "https://x.com", "applitrack", "html", "errors")
            assert result == ""

    @patch.dict("os.environ", {"GOOGLE_API_KEY": "fake-key"}, clear=False)
    @patch("web.services.scraper_diagnostics.genai", create=True)
    def test_returns_diagnosis_text(self, mock_genai_module):
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.text = "The site has migrated to Workday."
        mock_client.models.generate_content.return_value = mock_resp

        with patch("google.genai.Client", return_value=mock_client):
            result = _call_gemini("DPS", "https://dps.org", "applitrack", "<html>", "timeout error")

        assert "migrated to Workday" in result

    @patch.dict("os.environ", {"GOOGLE_API_KEY": "fake-key"}, clear=False)
    def test_returns_empty_on_gemini_error(self):
        with patch("google.genai.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client.models.generate_content.side_effect = Exception("API quota exceeded")
            mock_client_cls.return_value = mock_client

            result = _call_gemini("DPS", "https://dps.org", "applitrack", "<html>", "errors")
            assert result == ""

    @patch.dict("os.environ", {"GOOGLE_API_KEY": "fake-key"}, clear=False)
    def test_returns_empty_when_gemini_returns_none(self):
        with patch("google.genai.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_resp = MagicMock()
            mock_resp.text = None
            mock_client.models.generate_content.return_value = mock_resp
            mock_client_cls.return_value = mock_client

            result = _call_gemini("DPS", "https://dps.org", "applitrack", "<html>", "errors")
            assert result == ""


# ---------------------------------------------------------------------------
# _record_diagnosis
# ---------------------------------------------------------------------------

class TestEmailDiagnosis:
    @patch.dict("os.environ", {"ADMIN_EMAIL": ""}, clear=False)
    def test_skips_when_no_admin_email(self):
        with patch("web.services.scraper_diagnostics.send_email", create=True) as mock_send:
            _record_diagnosis("DPS", "https://dps.org", "applitrack", "Site changed")
            mock_send.assert_not_called()

    @patch.dict("os.environ", {"ADMIN_EMAIL": "admin@test.com"}, clear=False)
    def test_sends_email_with_diagnosis(self, caplog):
        """Diagnoses no longer ping Slack/email in real-time — they're stored on
        the district row and surfaced via the morning daily-pulse digest. The
        helper just logs an INFO line for traceability."""
        import logging
        with caplog.at_level(logging.INFO, logger="school_jobs_direct"):
            _record_diagnosis("DPS", "https://dps.org", "applitrack", "Bot detection enabled")
        assert "AI diagnosis recorded for DPS" in caplog.text
        assert "Bot detection enabled" in caplog.text

    @patch.dict("os.environ", {"ADMIN_EMAIL": "admin@test.com"}, clear=False)
    @patch("utils.sender.send_email", side_effect=Exception("SMTP error"))
    def test_handles_email_failure_gracefully(self, mock_send):
        # Should not raise
        _record_diagnosis("DPS", "https://dps.org", "applitrack", "diagnosis text")


# ---------------------------------------------------------------------------
# diagnose_district (integration — all helpers mocked)
# ---------------------------------------------------------------------------

class TestDiagnoseDistrict:
    @patch("web.services.scraper_diagnostics._record_diagnosis")
    @patch("web.services.scraper_diagnostics._call_gemini", return_value="Site migrated to Workday")
    @patch("web.services.scraper_diagnostics._get_recent_errors", return_value="timeout error")
    @patch("web.services.scraper_diagnostics._fetch_html_sample", return_value="HTTP 200\n<html>")
    def test_full_flow(self, mock_fetch, mock_errors, mock_gemini, mock_email):
        mock_db = MagicMock()

        diagnose_district(mock_db, "DPS", "https://dps.org", "applitrack")

        mock_fetch.assert_called_once_with("https://dps.org")
        mock_errors.assert_called_once_with(mock_db, "DPS")
        mock_gemini.assert_called_once()
        mock_db.set_district_diagnosis.assert_called_once_with("DPS", "Site migrated to Workday")
        mock_email.assert_called_once_with("DPS", "https://dps.org", "applitrack", "Site migrated to Workday")

    @patch("web.services.scraper_diagnostics._record_diagnosis")
    @patch("web.services.scraper_diagnostics._call_gemini", return_value="")
    @patch("web.services.scraper_diagnostics._get_recent_errors", return_value="")
    @patch("web.services.scraper_diagnostics._fetch_html_sample", return_value="HTTP 200")
    def test_skips_when_gemini_returns_empty(self, mock_fetch, mock_errors, mock_gemini, mock_email):
        mock_db = MagicMock()

        diagnose_district(mock_db, "DPS", "https://dps.org", "applitrack")

        mock_db.set_district_diagnosis.assert_not_called()
        mock_email.assert_not_called()

    @patch("web.services.scraper_diagnostics._record_diagnosis")
    @patch("web.services.scraper_diagnostics._call_gemini", return_value="diagnosis text")
    @patch("web.services.scraper_diagnostics._get_recent_errors", return_value="")
    @patch("web.services.scraper_diagnostics._fetch_html_sample", return_value="HTTP 200")
    def test_handles_db_store_failure(self, mock_fetch, mock_errors, mock_gemini, mock_email):
        mock_db = MagicMock()
        mock_db.set_district_diagnosis.side_effect = Exception("DB write failed")

        # Should not raise — logs warning and continues to email
        diagnose_district(mock_db, "DPS", "https://dps.org", "applitrack")

        mock_email.assert_called_once()
