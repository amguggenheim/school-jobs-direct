"""Tests for the distributed Wayback queue helpers in PostgresDB.

Mock-based — patches the cursor at the boundary so we don't need a live
Postgres. Asserts query shape (FOR UPDATE SKIP LOCKED, UNIQUE collision
handling, throttled→pending reset) rather than DB behavior.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

from storage.postgres_db import PostgresDB


def _cursor_ctx(cur):
    ctx = MagicMock()
    ctx.__enter__ = lambda s: cur
    ctx.__exit__ = MagicMock(return_value=False)
    return ctx


def _make_db() -> PostgresDB:
    with patch.object(PostgresDB, "__init__", return_value=None):
        return PostgresDB()


# ── enqueue_wayback_job ────────────────────────────────────────────────────

def test_enqueue_uses_on_conflict_do_nothing():
    db = _make_db()
    cur = MagicMock()
    cur.rowcount = 1
    with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
        ok = db.enqueue_wayback_job("Denver", 2024, "dpsk12.org")
    sql = cur.execute.call_args[0][0]
    assert "ON CONFLICT" in sql
    assert "DO NOTHING" in sql
    assert ok is True


def test_enqueue_returns_false_on_duplicate():
    db = _make_db()
    cur = MagicMock()
    cur.rowcount = 0  # ON CONFLICT skipped
    with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
        ok = db.enqueue_wayback_job("Denver", 2024, "dpsk12.org")
    assert ok is False


# ── claim_wayback_job ──────────────────────────────────────────────────────

def test_claim_uses_skip_locked():
    """Atomic claim must use FOR UPDATE SKIP LOCKED so concurrent workers
    don't block on each other."""
    db = _make_db()
    cur = MagicMock()
    cur.fetchone.return_value = None
    with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
        db.claim_wayback_job("worker-1")
    sql = cur.execute.call_args[0][0]
    assert "FOR UPDATE" in sql
    assert "SKIP LOCKED" in sql


def test_claim_returns_none_when_queue_empty():
    db = _make_db()
    cur = MagicMock()
    cur.fetchone.return_value = None
    with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
        result = db.claim_wayback_job("worker-1")
    assert result is None


def test_claim_returns_dict_with_job_fields():
    db = _make_db()
    cur = MagicMock()
    cur.fetchone.return_value = (42, "Denver", 2024, "dpsk12.org", 0)
    with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
        result = db.claim_wayback_job("worker-1")
    assert result == {
        "id": 42,
        "district": "Denver",
        "target_year": 2024,
        "domain": "dpsk12.org",
        "retry_count": 0,
    }


def test_claim_oldest_first():
    """The query should ORDER BY enqueued_at so the oldest pending job
    is claimed first."""
    db = _make_db()
    cur = MagicMock()
    cur.fetchone.return_value = None
    with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
        db.claim_wayback_job("worker-1")
    sql = cur.execute.call_args[0][0]
    assert "ORDER BY enqueued_at" in sql


# ── complete_wayback_job ───────────────────────────────────────────────────

def test_complete_marks_done_with_count():
    db = _make_db()
    cur = MagicMock()
    with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
        db.complete_wayback_job(42, candidate_count=15)
    sql, params = cur.execute.call_args[0]
    assert "status = 'done'" in sql
    assert "completed_at = NOW()" in sql
    assert params == (15, 42)


# ── fail_wayback_job ───────────────────────────────────────────────────────

def test_fail_default_status_is_failed():
    db = _make_db()
    cur = MagicMock()
    with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
        db.fail_wayback_job(42, "domain timeout")
    sql, params = cur.execute.call_args[0]
    assert params[0] == "failed"
    assert "retry_count = retry_count + 1" in sql


def test_fail_with_throttled_flag():
    db = _make_db()
    cur = MagicMock()
    with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
        db.fail_wayback_job(42, "Wayback CDX 403", throttled=True)
    params = cur.execute.call_args[0][1]
    assert params[0] == "throttled"


def test_fail_truncates_long_error_msg():
    """Error messages can be huge tracebacks — truncate to keep table
    rows lean."""
    db = _make_db()
    cur = MagicMock()
    big = "x" * 1000
    with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
        db.fail_wayback_job(42, big, throttled=False)
    params = cur.execute.call_args[0][1]
    assert len(params[1]) <= 500


# ── requeue_throttled_jobs ─────────────────────────────────────────────────

def test_requeue_throttled_resets_to_pending():
    db = _make_db()
    cur = MagicMock()
    cur.rowcount = 3
    with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
        n = db.requeue_throttled_jobs(cooldown_minutes=240)
    sql = cur.execute.call_args[0][0]
    assert "status = 'pending'" in sql
    assert "throttled" in sql.lower()
    assert "retry_count < 5" in sql  # don't retry forever
    assert n == 3


def test_requeue_throttled_respects_cooldown():
    db = _make_db()
    cur = MagicMock()
    cur.rowcount = 0
    with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
        db.requeue_throttled_jobs(cooldown_minutes=120)
    sql, params = cur.execute.call_args[0]
    assert "INTERVAL" in sql
    assert "120" in str(params[0])


# ── reclaim_abandoned_wayback_jobs ─────────────────────────────────────────

def test_reclaim_abandoned_releases_stale_in_progress():
    db = _make_db()
    cur = MagicMock()
    cur.rowcount = 2
    with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
        n = db.reclaim_abandoned_wayback_jobs(stale_hours=1)
    sql = cur.execute.call_args[0][0]
    assert "in_progress" in sql
    assert "claimed_at = NULL" in sql
    assert n == 2


# ── wayback_queue_status ───────────────────────────────────────────────────

def test_queue_status_returns_counts_per_status():
    db = _make_db()
    cur = MagicMock()
    cur.fetchall.return_value = [
        ("pending", 12),
        ("in_progress", 2),
        ("done", 305),
        ("throttled", 1),
    ]
    with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
        status = db.wayback_queue_status()
    assert status == {
        "pending": 12,
        "in_progress": 2,
        "done": 305,
        "throttled": 1,
    }
