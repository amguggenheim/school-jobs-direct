"""Tests for `PostgresDB.deactivate_zombie_jobs`.

We don't spin up a real Postgres for this — the test suite is mock-based
elsewhere too. Instead we patch `_cursor()`, capture the SQL + params, and
assert on the structure: the WHERE clause uses the date-coalesce fragment
(posted_date with first_seen fallback), only flips already-active rows,
and stamps `last_active = NOW()`.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from storage.postgres_db import PostgresDB, _DATE_COALESCE_SQL


def _cursor_ctx(cur):
    ctx = MagicMock()
    ctx.__enter__ = lambda s: cur
    ctx.__exit__ = MagicMock(return_value=False)
    return ctx


def _make_db() -> PostgresDB:
    """A PostgresDB whose __init__ is bypassed so we don't need a live DB."""
    with patch.object(PostgresDB, "__init__", return_value=None):
        return PostgresDB()


class TestDeactivateZombieJobs:
    def test_returns_total_and_recent(self):
        db = _make_db()
        cur = MagicMock()
        cur.fetchone.return_value = (7, 2)
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            result = db.deactivate_zombie_jobs(days=90)
        assert result == {"total": 7, "recent": 2}

    def test_zero_when_nothing_to_deactivate(self):
        db = _make_db()
        cur = MagicMock()
        cur.fetchone.return_value = (0, 0)
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            result = db.deactivate_zombie_jobs(days=90)
        assert result == {"total": 0, "recent": 0}

    def test_handles_none_fetchone(self):
        """Defensive: if fetchone returns None for any reason, return zeroes
        rather than blowing up."""
        db = _make_db()
        cur = MagicMock()
        cur.fetchone.return_value = None
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            result = db.deactivate_zombie_jobs(days=90)
        assert result == {"total": 0, "recent": 0}

    def test_only_touches_active_rows(self):
        """The UPDATE must filter `is_active = TRUE` so already-inactive
        rows aren't re-touched (which would corrupt last_active)."""
        db = _make_db()
        cur = MagicMock()
        cur.fetchone.return_value = (0, 0)
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            db.deactivate_zombie_jobs(days=90)
        sql = cur.execute.call_args[0][0]
        assert "is_active = TRUE" in sql

    def test_stamps_last_active_on_deactivation(self):
        db = _make_db()
        cur = MagicMock()
        cur.fetchone.return_value = (1, 0)
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            db.deactivate_zombie_jobs(days=90)
        sql = cur.execute.call_args[0][0]
        assert "last_active = NOW()" in sql
        assert "is_active = FALSE" in sql

    def test_falls_back_to_first_seen(self):
        """SQL must use the date-coalesce fragment so rows with NULL
        posted_date use first_seen instead."""
        db = _make_db()
        cur = MagicMock()
        cur.fetchone.return_value = (0, 0)
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            db.deactivate_zombie_jobs(days=90)
        sql = cur.execute.call_args[0][0]
        # The coalesce fragment is what implements "posted_date else first_seen"
        assert "first_seen" in sql
        assert "COALESCE" in sql.upper() or "first_seen" in _DATE_COALESCE_SQL

    def test_recent_window_in_sql(self):
        """The CTE must compute a `recent` count using a 14-day first_seen
        window — that's the regression-detection signal the alert relies on."""
        db = _make_db()
        cur = MagicMock()
        cur.fetchone.return_value = (0, 0)
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            db.deactivate_zombie_jobs(days=90)
        sql = cur.execute.call_args[0][0]
        assert "INTERVAL '14 days'" in sql
        assert "FILTER" in sql.upper()

    def test_cutoff_passed_as_param(self):
        """The cutoff date is the only bound param — never interpolated
        into the SQL string (SQL-injection guard)."""
        db = _make_db()
        cur = MagicMock()
        cur.fetchone.return_value = (0, 0)
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            db.deactivate_zombie_jobs(days=30)
        args = cur.execute.call_args
        params = args[0][1]
        assert isinstance(params, tuple) and len(params) == 1
        cutoff_str = params[0]
        # Should be a YYYY-MM-DD string
        cutoff = datetime.strptime(cutoff_str, "%Y-%m-%d").date()
        # ~30 days ago, allow a 1-day clock-slop
        expected = (datetime.now(timezone.utc) - timedelta(days=30)).date()
        assert abs((expected - cutoff).days) <= 1

    def test_days_arg_changes_cutoff(self):
        """Larger `days` produces an earlier cutoff date."""
        db = _make_db()
        cur = MagicMock()
        cur.fetchone.return_value = (0, 0)
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            db.deactivate_zombie_jobs(days=10)
            cutoff_10 = cur.execute.call_args[0][1][0]
            db.deactivate_zombie_jobs(days=180)
            cutoff_180 = cur.execute.call_args[0][1][0]
        assert cutoff_180 < cutoff_10  # ISO strings sort lexically as dates

    def test_uses_parameterized_query(self):
        """Cutoff must go through %s, never f-string interpolation."""
        db = _make_db()
        cur = MagicMock()
        cur.fetchone.return_value = (0, 0)
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            db.deactivate_zombie_jobs(days=90)
        sql = cur.execute.call_args[0][0]
        assert "%s" in sql
