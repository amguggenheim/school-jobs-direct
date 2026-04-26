"""Tests for `scripts.brevo_suppression_sync.sync_suppressions`.

Mocks `requests.get` so we don't hit the real Brevo API and mocks the
DB cursor so we don't need a live Postgres.
"""
from __future__ import annotations

import os
from unittest.mock import MagicMock, patch

from scripts import brevo_suppression_sync as bss


def _cursor_ctx(cur):
    ctx = MagicMock()
    ctx.__enter__ = lambda s: cur
    ctx.__exit__ = MagicMock(return_value=False)
    return ctx


def _fake_db(rowcount=0):
    db = MagicMock()
    cur = MagicMock()
    cur.rowcount = rowcount
    db._cursor.return_value = _cursor_ctx(cur)
    return db, cur


def _resp(status=200, json_data=None):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = json_data or {}
    r.text = ""
    return r


class TestSyncSuppressions:
    def test_skips_when_no_api_key(self):
        """Local dev without BREVO_API_KEY → no-op, no DB writes."""
        with patch.dict(os.environ, {}, clear=True):
            db, cur = _fake_db()
            result = bss.sync_suppressions(db)
        assert result["status"] == "skipped"
        assert result["synced"] == 0
        cur.execute.assert_not_called()

    def test_no_blocked_contacts_is_clean_noop(self):
        """Empty Brevo response → ok, no DB writes, no Slack."""
        with (
            patch.dict(os.environ, {"BREVO_API_KEY": "xxx"}),
            patch.object(bss.requests, "get", return_value=_resp(200, {"contacts": []})),
            patch.object(bss, "slack_notify") as slack,
        ):
            db, cur = _fake_db()
            result = bss.sync_suppressions(db)
        assert result["status"] == "ok"
        assert result["synced"] == 0
        assert result["newly_suppressed"] == 0
        cur.execute.assert_not_called()
        slack.assert_not_called()

    def test_parses_blocked_contacts_response(self):
        """Brevo returns {contacts: [{email: ...}, ...]} — emails are
        lowercased and passed to the UPDATE."""
        payload = {"contacts": [
            {"email": "Alice@EXAMPLE.com"},
            {"email": "bob@example.com"},
            {"email": ""},  # filtered out
        ]}
        with (
            patch.dict(os.environ, {"BREVO_API_KEY": "xxx"}),
            patch.object(bss.requests, "get", return_value=_resp(200, payload)),
            patch.object(bss, "slack_notify"),
        ):
            db, cur = _fake_db(rowcount=2)
            result = bss.sync_suppressions(db)
        assert result["synced"] == 2  # blanks dropped
        assert result["newly_suppressed"] == 2
        # Verify the UPDATE got lowercased emails as ANY(...) param
        call = cur.execute.call_args
        sql, params = call[0]
        assert "UPDATE subscribers" in sql
        assert "active = FALSE" in sql
        assert params[0] == ["alice@example.com", "bob@example.com"]

    def test_matching_subscribers_set_to_inactive(self):
        """rowcount > 0 indicates real subscribers were deactivated."""
        payload = {"contacts": [{"email": "x@y.com"}]}
        with (
            patch.dict(os.environ, {"BREVO_API_KEY": "xxx"}),
            patch.object(bss.requests, "get", return_value=_resp(200, payload)),
            patch.object(bss, "slack_notify") as slack,
        ):
            db, cur = _fake_db(rowcount=1)
            result = bss.sync_suppressions(db)
        assert result["newly_suppressed"] == 1
        slack.assert_called_once()  # any newly_suppressed > 0 → notify

    def test_no_matching_local_subscribers_no_slack(self):
        """Brevo says blocked, but no local subscribers matched
        (rowcount = 0) → don't fire Slack just to say 'we did nothing'."""
        payload = {"contacts": [{"email": "stranger@nowhere.com"}]}
        with (
            patch.dict(os.environ, {"BREVO_API_KEY": "xxx"}),
            patch.object(bss.requests, "get", return_value=_resp(200, payload)),
            patch.object(bss, "slack_notify") as slack,
        ):
            db, cur = _fake_db(rowcount=0)
            result = bss.sync_suppressions(db)
        assert result["newly_suppressed"] == 0
        slack.assert_not_called()

    def test_brevo_http_error_does_not_crash(self):
        """5xx / 4xx HTTP responses must not raise — graceful skip."""
        with (
            patch.dict(os.environ, {"BREVO_API_KEY": "xxx"}),
            patch.object(bss.requests, "get", return_value=_resp(500, {})),
            patch.object(bss, "slack_notify"),
        ):
            db, _ = _fake_db()
            result = bss.sync_suppressions(db)
        assert result["status"] == "ok"
        assert result["synced"] == 0

    def test_brevo_404_breaks_pagination_cleanly(self):
        with (
            patch.dict(os.environ, {"BREVO_API_KEY": "xxx"}),
            patch.object(bss.requests, "get", return_value=_resp(404, {})),
            patch.object(bss, "slack_notify"),
        ):
            db, _ = _fake_db()
            result = bss.sync_suppressions(db)
        assert result["synced"] == 0

    def test_request_exception_does_not_crash(self):
        """Connection errors / timeouts → log + skip, never raise."""
        with (
            patch.dict(os.environ, {"BREVO_API_KEY": "xxx"}),
            patch.object(bss.requests, "get", side_effect=RuntimeError("boom")),
            patch.object(bss, "slack_notify"),
        ):
            db, _ = _fake_db()
            result = bss.sync_suppressions(db)
        assert result["synced"] == 0
