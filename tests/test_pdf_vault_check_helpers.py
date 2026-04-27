"""Helper-level tests for `scripts.pdf_vault_check`.

Covers branches not exercised by `test_pdf_vault_check.py`:
- `_r2_client` boto3 ImportError + boto3 raises
- `_r2_exists` head_object happy path + 404
- `_orphan_present_now` r2-hit and bytea-hit shortcuts
- `_try_artemis_refetch` non-zero returncode + generic Exception
- `_format_orphan_short` with missing fields
- `log_pdf_recovery` raise inside the recovery loop
- `main()` without DATABASE_URL
- Slack message truncation when >10 items
"""
from __future__ import annotations

import subprocess
import sys
from unittest.mock import MagicMock, patch

from scripts import pdf_vault_check as pvc


# ── _r2_client ─────────────────────────────────────────────────────────────

def test_r2_client_returns_none_when_boto3_missing():
    """If boto3 isn't importable we should log + return None, not raise."""
    real_import = __builtins__["__import__"] if isinstance(__builtins__, dict) else __builtins__.__import__

    def fake_import(name, *a, **k):
        if name == "boto3":
            raise ImportError("not installed")
        return real_import(name, *a, **k)

    with patch("builtins.__import__", side_effect=fake_import):
        assert pvc._r2_client() is None


def test_r2_client_returns_none_when_boto3_raises():
    fake_boto3 = MagicMock()
    fake_boto3.client.side_effect = RuntimeError("bad creds")
    with patch.dict(sys.modules, {"boto3": fake_boto3}):
        assert pvc._r2_client() is None


# ── _r2_exists ─────────────────────────────────────────────────────────────

def test_r2_exists_false_when_client_none():
    assert pvc._r2_exists(None, "salary", "k") is False


def test_r2_exists_true_when_head_object_succeeds():
    client = MagicMock()
    client.head_object.return_value = {"ContentLength": 1234}
    assert pvc._r2_exists(client, "salary", "k") is True
    client.head_object.assert_called_once_with(Bucket="oneboard", Key="salary/k")


def test_r2_exists_false_when_head_object_raises():
    client = MagicMock()
    client.head_object.side_effect = Exception("404")
    assert pvc._r2_exists(client, "cba", "missing") is False


# ── _orphan_present_now ────────────────────────────────────────────────────

def test_orphan_present_now_short_circuits_on_r2_hit():
    db = MagicMock()
    orphan = {"kind": "salary", "pdf_key": "k"}
    with patch.object(pvc, "_r2_exists", return_value=True):
        assert pvc._orphan_present_now(db, MagicMock(), orphan) is True
    db._cursor.assert_not_called()


def test_orphan_present_now_falls_through_to_bytea():
    db = MagicMock()
    cur = MagicMock()
    cur.fetchone.return_value = (1,)
    ctx = MagicMock()
    ctx.__enter__ = lambda s: cur
    ctx.__exit__ = MagicMock(return_value=False)
    db._cursor.return_value = ctx
    with patch.object(pvc, "_r2_exists", return_value=False):
        assert pvc._orphan_present_now(db, None, {"kind": "cba", "pdf_key": "k"}) is True


def test_orphan_present_now_returns_false_when_neither_r2_nor_bytea():
    db = MagicMock()
    cur = MagicMock()
    cur.fetchone.return_value = None
    ctx = MagicMock()
    ctx.__enter__ = lambda s: cur
    ctx.__exit__ = MagicMock(return_value=False)
    db._cursor.return_value = ctx
    with patch.object(pvc, "_r2_exists", return_value=False):
        assert pvc._orphan_present_now(db, None, {"kind": "salary", "pdf_key": "k"}) is False


# ── _try_artemis_refetch ───────────────────────────────────────────────────

def test_try_artemis_refetch_nonzero_returncode_returns_false():
    proc_result = MagicMock(returncode=2, stderr=b"oops", stdout=b"")
    with patch.object(pvc.subprocess, "run", return_value=proc_result):
        assert pvc._try_artemis_refetch("DistA") is False


def test_try_artemis_refetch_generic_exception_returns_false():
    with patch.object(pvc.subprocess, "run", side_effect=RuntimeError("explode")):
        assert pvc._try_artemis_refetch("DistA") is False


def test_try_artemis_refetch_timeout_returns_false():
    with patch.object(
        pvc.subprocess, "run",
        side_effect=subprocess.TimeoutExpired(cmd="x", timeout=1),
    ):
        assert pvc._try_artemis_refetch("DistA") is False


def test_try_artemis_refetch_filenotfound_returns_false():
    with patch.object(pvc.subprocess, "run", side_effect=FileNotFoundError("no python")):
        assert pvc._try_artemis_refetch("DistA") is False


def test_try_artemis_refetch_zero_returncode_returns_true():
    proc_result = MagicMock(returncode=0, stderr=b"", stdout=b"")
    with patch.object(pvc.subprocess, "run", return_value=proc_result):
        assert pvc._try_artemis_refetch("DistA") is True


# ── _format_orphan_short ───────────────────────────────────────────────────

def test_format_orphan_short_with_year_and_kind():
    o = {"district": "Adams 12", "school_year": "2025-2026", "kind": "salary"}
    assert pvc._format_orphan_short(o) == "Adams 12 (2025-2026 salary)"


def test_format_orphan_short_with_district_only():
    o = {"district": "Lone", "school_year": "", "kind": ""}
    assert pvc._format_orphan_short(o) == "Lone"


def test_format_orphan_short_year_only():
    o = {"district": "X", "school_year": "2024", "kind": ""}
    assert pvc._format_orphan_short(o) == "X (2024)"


# ── log_pdf_recovery raises inside the loop ────────────────────────────────

def _cursor_ctx(cur):
    ctx = MagicMock()
    ctx.__enter__ = lambda s: cur
    ctx.__exit__ = MagicMock(return_value=False)
    return ctx


def _fake_db_with_refs(refs):
    db = MagicMock()
    fetch_cur = MagicMock()
    fetch_cur.fetchall.return_value = list(refs)

    bytea_cur = MagicMock()
    bytea_cur.fetchone.return_value = None  # nothing in BYTEA

    cursors = [_cursor_ctx(fetch_cur)]

    def _cursor():
        if cursors:
            return cursors.pop(0)
        return _cursor_ctx(bytea_cur)

    db._cursor.side_effect = _cursor
    return db


def test_log_pdf_recovery_failure_does_not_break_recovery_loop():
    """A DB write failure on log_pdf_recovery is logged + swallowed; the
    orphan still ends up in `recovered`."""
    refs = [("salary", "DistA", "2025-2026", "abc.pdf")]
    db = _fake_db_with_refs(refs)
    db.log_pdf_recovery.side_effect = RuntimeError("db down")

    proc_result = MagicMock(returncode=0, stderr=b"", stdout=b"")
    with (
        patch.object(pvc, "_r2_client", return_value=None),
        patch.object(pvc, "slack_notify"),
        patch.object(pvc.subprocess, "run", return_value=proc_result),
        patch.object(pvc, "_orphan_present_now", return_value=True),
    ):
        summary = pvc.check_pdf_vault(db)
    assert len(summary["recovered"]) == 1
    assert summary["unrecoverable"] == []


# ── Slack truncation when >10 items ────────────────────────────────────────

def test_slack_truncates_at_10_with_more_suffix():
    refs = [("salary", f"D{i}", "2025", f"k{i}") for i in range(15)]
    db = _fake_db_with_refs(refs)

    proc_result = MagicMock(returncode=0, stderr=b"", stdout=b"")
    with (
        patch.object(pvc, "_r2_client", return_value=None),
        patch.object(pvc, "slack_notify") as slack,
        patch.object(pvc.subprocess, "run", return_value=proc_result),
        # All unrecoverable so we get the longer list
        patch.object(pvc, "_orphan_present_now", return_value=False),
    ):
        pvc.check_pdf_vault(db)
    msg = slack.call_args[0][0]
    assert "+5 more" in msg


# ── main() ─────────────────────────────────────────────────────────────────

def test_main_fails_when_database_url_unset(monkeypatch, capsys):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    rc = pvc.main()
    assert rc == 1
    err = capsys.readouterr().err
    assert "DATABASE_URL" in err


def test_main_invokes_check_when_database_url_set(monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", "postgresql://fake/none")
    fake_db = MagicMock()
    summary = {"total": 0, "missing": 0, "recovered": [], "unrecoverable": [], "alerted": False}
    with (
        patch.object(pvc, "PostgresDB", return_value=fake_db) as PDB,
        patch.object(pvc, "check_pdf_vault", return_value=summary) as chk,
    ):
        rc = pvc.main()
    assert rc == 0
    PDB.assert_called_once_with("postgresql://fake/none")
    chk.assert_called_once_with(fake_db)
    assert "total" in capsys.readouterr().out
