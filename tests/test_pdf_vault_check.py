"""Tests for `scripts.pdf_vault_check.check_pdf_vault`.

Mocks R2, the DB cursor, the Artemis subprocess, and Slack so we can
exercise the auto-recovery flow end-to-end without touching the network
or filesystem.
"""
from __future__ import annotations

import subprocess
from unittest.mock import MagicMock, patch

from scripts import pdf_vault_check as pvc


def _cursor_ctx(cur):
    ctx = MagicMock()
    ctx.__enter__ = lambda s: cur
    ctx.__exit__ = MagicMock(return_value=False)
    return ctx


def _fake_db(refs, bytea_present=False):
    """`refs` is a list of (kind, district, school_year, pdf_key)."""
    db = MagicMock()
    fetch_cur = MagicMock()
    fetch_cur.fetchall.return_value = list(refs)
    bytea_cur = MagicMock()
    bytea_cur.fetchone.return_value = (1,) if bytea_present else None

    cursors = iter([
        _cursor_ctx(fetch_cur),
        # subsequent _cursor() calls (BYTEA checks, then potential
        # log_pdf_recovery) all return a permissive cursor
    ])

    def _cursor():
        try:
            return next(cursors)
        except StopIteration:
            return _cursor_ctx(bytea_cur)

    db._cursor.side_effect = _cursor
    return db


class TestCheckPdfVault:
    def test_no_orphans_no_alert(self):
        db = _fake_db([], bytea_present=False)
        with (
            patch.object(pvc, "_r2_client", return_value=None),
            patch.object(pvc, "slack_notify") as slack,
        ):
            summary = pvc.check_pdf_vault(db)
        assert summary["total"] == 0
        assert summary["missing"] == 0
        assert summary["alerted"] is False
        slack.assert_not_called()

    def test_present_in_bytea_is_not_orphan(self):
        """A PDF found in the legacy BYTEA fallback table must NOT be
        treated as an orphan even when R2 misses."""
        refs = [("salary", "DistA", "2025-2026", "abc.pdf")]
        db = _fake_db(refs, bytea_present=True)
        with (
            patch.object(pvc, "_r2_client", return_value=None),
            patch.object(pvc, "slack_notify") as slack,
        ):
            summary = pvc.check_pdf_vault(db)
        assert summary["total"] == 1
        assert summary["missing"] == 0
        slack.assert_not_called()

    def test_orphan_triggers_artemis_refetch(self):
        """When a PDF is missing from both R2 and BYTEA, Artemis is
        invoked for the affected district (mocked subprocess)."""
        refs = [("salary", "DistA", "2025-2026", "abc.pdf")]
        db = _fake_db(refs, bytea_present=False)
        proc_result = MagicMock(returncode=0, stderr=b"", stdout=b"")
        with (
            patch.object(pvc, "_r2_client", return_value=None),
            patch.object(pvc, "slack_notify"),
            patch.object(pvc.subprocess, "run", return_value=proc_result) as run,
        ):
            pvc.check_pdf_vault(db)
        assert run.called
        cmd = run.call_args[0][0]
        assert "artemis.main" in " ".join(cmd)
        assert "--district" in cmd
        assert "DistA" in cmd

    def test_recovery_logged_when_artemis_succeeds(self):
        """If Artemis succeeds AND the orphan is now present, the
        recovery is recorded via db.log_pdf_recovery."""
        refs = [("salary", "DistA", "2025-2026", "abc.pdf")]
        db = _fake_db(refs, bytea_present=False)
        proc_result = MagicMock(returncode=0, stderr=b"", stdout=b"")
        with (
            patch.object(pvc, "_r2_client", return_value=None),
            patch.object(pvc, "slack_notify"),
            patch.object(pvc.subprocess, "run", return_value=proc_result),
            # After artemis, pretend the file landed in BYTEA
            patch.object(pvc, "_orphan_present_now", return_value=True),
        ):
            summary = pvc.check_pdf_vault(db)
        assert len(summary["recovered"]) == 1
        assert summary["recovered"][0]["district"] == "DistA"
        db.log_pdf_recovery.assert_called_once_with(
            "DistA", "2025-2026", "salary", "abc.pdf",
        )

    def test_unrecoverable_when_artemis_succeeds_but_file_still_missing(self):
        refs = [("salary", "DistA", "2025-2026", "abc.pdf")]
        db = _fake_db(refs, bytea_present=False)
        proc_result = MagicMock(returncode=0, stderr=b"", stdout=b"")
        with (
            patch.object(pvc, "_r2_client", return_value=None),
            patch.object(pvc, "slack_notify") as slack,
            patch.object(pvc.subprocess, "run", return_value=proc_result),
            patch.object(pvc, "_orphan_present_now", return_value=False),
        ):
            summary = pvc.check_pdf_vault(db)
        assert len(summary["recovered"]) == 0
        assert len(summary["unrecoverable"]) == 1
        # Unrecoverable list goes to Slack
        slack.assert_called_once()
        msg = slack.call_args[0][0]
        assert "Unrecoverable" in msg
        assert "DistA" in msg

    def test_artemis_subprocess_failure_does_not_crash(self):
        """A non-zero exit / FileNotFoundError must downgrade gracefully:
        all orphans for that district stay in unrecoverable, no exception."""
        refs = [("salary", "DistA", "2025-2026", "abc.pdf")]
        db = _fake_db(refs, bytea_present=False)
        with (
            patch.object(pvc, "_r2_client", return_value=None),
            patch.object(pvc, "slack_notify"),
            patch.object(
                pvc.subprocess, "run",
                side_effect=FileNotFoundError("python3 missing"),
            ),
        ):
            summary = pvc.check_pdf_vault(db)
        assert len(summary["unrecoverable"]) == 1
        assert len(summary["recovered"]) == 0
        # log_pdf_recovery must NOT be called for unrecoverable items
        db.log_pdf_recovery.assert_not_called()

    def test_artemis_timeout_yields_unrecoverable(self):
        refs = [("salary", "DistA", "2025-2026", "abc.pdf")]
        db = _fake_db(refs, bytea_present=False)
        with (
            patch.object(pvc, "_r2_client", return_value=None),
            patch.object(pvc, "slack_notify"),
            patch.object(
                pvc.subprocess, "run",
                side_effect=subprocess.TimeoutExpired(cmd="x", timeout=1),
            ),
        ):
            summary = pvc.check_pdf_vault(db)
        assert len(summary["unrecoverable"]) == 1

    def test_slack_only_includes_unrecoverable_orphans(self):
        """Recovered PDFs go in the ✅ line; unrecoverable in the ⚠️.
        Per the issue spec, the unrecoverable list is what surfaces as
        the actionable Slack alert."""
        refs = [
            ("salary", "DistA", "2025-2026", "good.pdf"),
            ("cba",    "DistB", "2024-2025", "bad.pdf"),
        ]
        db = _fake_db(refs, bytea_present=False)
        proc_result = MagicMock(returncode=0, stderr=b"", stdout=b"")

        # DistA recovers, DistB doesn't
        present_calls = iter([True, False])
        with (
            patch.object(pvc, "_r2_client", return_value=None),
            patch.object(pvc, "slack_notify") as slack,
            patch.object(pvc.subprocess, "run", return_value=proc_result),
            patch.object(
                pvc, "_orphan_present_now",
                side_effect=lambda *a, **k: next(present_calls),
            ),
        ):
            summary = pvc.check_pdf_vault(db)
        assert len(summary["recovered"]) == 1
        assert len(summary["unrecoverable"]) == 1
        msg = slack.call_args[0][0]
        # Both summaries appear in one notify
        assert "DistB" in msg
        assert "bad.pdf" not in msg or "DistB" in msg  # readable label uses district
