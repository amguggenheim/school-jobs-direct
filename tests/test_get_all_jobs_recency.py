"""Tests for `PostgresDB.get_all_jobs` recency_days filter.

Front page (no filters, default sort) caps the result set to jobs whose
effective date (posted_date when parseable, else first_seen) is within the
last N days. These tests assert the SQL produced contains the right WHERE
clause when `recency_days` is set, and is omitted when it isn't.
"""
from __future__ import annotations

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


class TestRecencyDaysFilter:
    def test_recency_days_added_when_set(self):
        db = _make_db()
        cur = MagicMock()
        cur.fetchall.return_value = []
        cur.description = []
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            db.get_all_jobs(recency_days=2)
        sql, params = cur.execute.call_args[0]
        assert _DATE_COALESCE_SQL in sql
        assert "(CURRENT_DATE - %s::int)" in sql
        assert 2 in params

    def test_recency_days_omitted_when_none(self):
        db = _make_db()
        cur = MagicMock()
        cur.fetchall.return_value = []
        cur.description = []
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            db.get_all_jobs(recency_days=None)
        sql, _params = cur.execute.call_args[0]
        assert "CURRENT_DATE - %s::int" not in sql

    def test_recency_days_zero_treated_as_off(self):
        """recency_days=0 should NOT add the filter — that would return
        zero rows and is almost certainly a caller bug, not the intent."""
        db = _make_db()
        cur = MagicMock()
        cur.fetchall.return_value = []
        cur.description = []
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            db.get_all_jobs(recency_days=0)
        sql, _params = cur.execute.call_args[0]
        assert "CURRENT_DATE - %s::int" not in sql

    def test_recency_days_combines_with_other_filters(self):
        db = _make_db()
        cur = MagicMock()
        cur.fetchall.return_value = []
        cur.description = []
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            db.get_all_jobs(
                district="Denver Public Schools",
                recency_days=3,
            )
        sql, params = cur.execute.call_args[0]
        # district filter still present
        assert "LOWER(district) = LOWER(%s)" in sql
        # recency filter present
        assert "CURRENT_DATE - %s::int" in sql
        # both params passed
        assert "Denver Public Schools" in params
        assert 3 in params
