"""Tests for the peak-baseline drift tracker.

Layer 3 (soft) — for scrapers without a truth source. We track a rolling
90-day peak per district. If a current scrape comes in well below the
peak, we Slack a soft alert. The peak decays after 90 days so districts
can rotate seasonally.

These tests use the same mock-cursor pattern as
tests/test_postgres_db_zombie_sweep.py — patch ``_cursor()``, capture
SQL + params, assert on the structure.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from storage.postgres_db import PostgresDB


def _cursor_ctx(cur):
    ctx = MagicMock()
    ctx.__enter__ = lambda s: cur
    ctx.__exit__ = MagicMock(return_value=False)
    return ctx


def _make_db() -> PostgresDB:
    """A PostgresDB whose __init__ is bypassed."""
    with patch.object(PostgresDB, "__init__", return_value=None):
        return PostgresDB()


class TestUpdatePeakIfHigher:
    def test_updates_when_current_exceeds_peak(self):
        db = _make_db()
        cur = MagicMock()
        # First execute = SELECT, returning peak_count=10, peak_at=NOW
        cur.fetchone.return_value = (10, datetime.now(timezone.utc))
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            res = db.update_peak_if_higher("Test District", 25)
        assert res == {"updated": True, "new_peak": 25}
        # Two execute calls: SELECT then UPDATE
        assert cur.execute.call_count == 2
        update_sql, update_params = cur.execute.call_args_list[1][0]
        assert "UPDATE districts" in update_sql
        assert "peak_jobs_count" in update_sql
        assert "peak_jobs_at = NOW()" in update_sql
        assert update_params == (25, "Test District")

    def test_decays_after_90_days(self):
        """If peak is older than 90 days, reset to current — even if current
        is lower. Districts rotate seasonally, so we don't want a stale peak
        permanently floor-locking the alert."""
        db = _make_db()
        cur = MagicMock()
        old_peak_at = datetime.now(timezone.utc) - timedelta(days=120)
        cur.fetchone.return_value = (50, old_peak_at)
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            res = db.update_peak_if_higher("Test District", 12)
        assert res == {"updated": True, "new_peak": 12}
        assert cur.execute.call_count == 2
        _, update_params = cur.execute.call_args_list[1][0]
        assert update_params == (12, "Test District")

    def test_noop_when_current_below_peak_within_window(self):
        db = _make_db()
        cur = MagicMock()
        recent_peak_at = datetime.now(timezone.utc) - timedelta(days=10)
        cur.fetchone.return_value = (40, recent_peak_at)
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            res = db.update_peak_if_higher("Test District", 35)
        assert res == {"updated": False, "new_peak": 40}
        # Only the SELECT runs — no UPDATE.
        assert cur.execute.call_count == 1

    def test_returns_zero_when_district_not_found(self):
        db = _make_db()
        cur = MagicMock()
        cur.fetchone.return_value = None
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            res = db.update_peak_if_higher("Ghost District", 100)
        assert res == {"updated": False, "new_peak": 0}
        assert cur.execute.call_count == 1


class TestCheckPeakDrift:
    def test_returns_none_when_peak_below_minimum(self):
        """Peaks below 20 aren't useful baselines — too small to alert on."""
        db = _make_db()
        cur = MagicMock()
        cur.fetchone.return_value = (15, datetime.now(timezone.utc))
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            res = db.check_peak_drift("Test District", 5)
        assert res is None

    def test_returns_none_when_peak_at_is_null(self):
        db = _make_db()
        cur = MagicMock()
        cur.fetchone.return_value = (50, None)
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            res = db.check_peak_drift("Test District", 10)
        assert res is None

    def test_returns_none_when_current_at_or_above_75pct(self):
        db = _make_db()
        cur = MagicMock()
        cur.fetchone.return_value = (40, datetime.now(timezone.utc))
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            # 30 / 40 = 75% exactly → not drift
            res = db.check_peak_drift("Test District", 30)
        assert res is None

    def test_returns_dict_when_drift_below_75pct(self):
        db = _make_db()
        cur = MagicMock()
        peak_at = datetime.now(timezone.utc) - timedelta(days=14)
        cur.fetchone.return_value = (40, peak_at)
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            res = db.check_peak_drift("Test District", 20)
        assert res is not None
        assert res["district"] == "Test District"
        assert res["peak"] == 40
        assert res["current"] == 20
        # ISO 8601 string round-trip
        assert isinstance(res["peak_at"], str)
        datetime.fromisoformat(res["peak_at"])

    def test_returns_none_when_district_not_found(self):
        db = _make_db()
        cur = MagicMock()
        cur.fetchone.return_value = None
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            res = db.check_peak_drift("Ghost District", 5)
        assert res is None


class TestShouldAlertPeakDrift:
    def test_true_when_never_alerted(self):
        db = _make_db()
        cur = MagicMock()
        cur.fetchone.return_value = (None,)
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            assert db.should_alert_peak_drift("Test District") is True

    def test_false_within_cooldown(self):
        db = _make_db()
        cur = MagicMock()
        cur.fetchone.return_value = (datetime.now(timezone.utc) - timedelta(hours=2),)
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            assert db.should_alert_peak_drift("Test District", cooldown_hours=24) is False

    def test_true_after_cooldown(self):
        db = _make_db()
        cur = MagicMock()
        cur.fetchone.return_value = (datetime.now(timezone.utc) - timedelta(hours=48),)
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            assert db.should_alert_peak_drift("Test District", cooldown_hours=24) is True
