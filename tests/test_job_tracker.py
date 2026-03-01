"""Tests for web.services.job_tracker.JobTracker."""
from __future__ import annotations

import collections
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from web.services.job_tracker import JobTracker


def _make_db_mock():
    """Create a mock DB with sensible defaults for all job_tracking methods."""
    db = MagicMock()
    db.mark_interrupted_jobs.return_value = 0
    db.list_job_tracking.return_value = []
    db.get_job_tracking.return_value = None
    db.upsert_job_tracking.return_value = None
    db.purge_job_tracking.return_value = 0
    return db


class TestCreateAndGet:
    def test_create_stores_in_cache_and_calls_db(self):
        db = _make_db_mock()
        tracker = JobTracker(db)
        payload = {"status": "running", "progress": "Starting"}
        tracker.create("j1", "extract", payload)

        assert tracker.get("j1") is payload
        db.upsert_job_tracking.assert_called_once_with("j1", "extract", "running", payload)

    def test_create_returns_payload(self):
        db = _make_db_mock()
        tracker = JobTracker(db)
        payload = {"status": "running"}
        result = tracker.create("j1", "extract", payload)
        assert result is payload


class TestGetFallsBackToDB:
    def test_cache_miss_loads_from_db(self):
        db = _make_db_mock()
        tracker = JobTracker(db)

        db.get_job_tracking.return_value = {
            "job_id": "j2",
            "job_type": "dig",
            "status": "done",
            "payload": {"status": "done", "log": ["line1"]},
            "created_at": datetime.now(timezone.utc),
            "updated_at": datetime.now(timezone.utc),
        }

        job = tracker.get("j2")
        assert job is not None
        assert job["status"] == "done"
        db.get_job_tracking.assert_called_with("j2")

    def test_returns_none_if_not_in_db(self):
        db = _make_db_mock()
        tracker = JobTracker(db)
        assert tracker.get("nonexistent") is None


class TestGetRef:
    def test_returns_mutable_reference(self):
        db = _make_db_mock()
        tracker = JobTracker(db)
        tracker.create("j1", "extract", {"status": "running", "progress": "0%"})

        ref = tracker.get_ref("j1")
        ref["progress"] = "50%"

        assert tracker.get("j1")["progress"] == "50%"

    def test_returns_none_for_missing(self):
        db = _make_db_mock()
        tracker = JobTracker(db)
        assert tracker.get_ref("missing") is None


class TestFlush:
    def test_flush_writes_to_db(self):
        db = _make_db_mock()
        tracker = JobTracker(db)
        tracker.create("j1", "extract", {"status": "running"})
        db.upsert_job_tracking.reset_mock()

        ref = tracker.get_ref("j1")
        ref["status"] = "done"
        ref["result"] = {"data": "test"}

        tracker.flush("j1")
        db.upsert_job_tracking.assert_called_once()
        call_args = db.upsert_job_tracking.call_args
        assert call_args[0][0] == "j1"
        assert call_args[0][2] == "done"  # status

    def test_flush_noop_for_missing_job(self):
        db = _make_db_mock()
        tracker = JobTracker(db)
        tracker.flush("nonexistent")  # should not raise


class TestDequeSerialisation:
    def test_deque_survives_roundtrip(self):
        db = _make_db_mock()
        tracker = JobTracker(db)
        payload = {
            "status": "running",
            "log_lines": collections.deque(["a", "b", "c"], maxlen=500),
        }
        tracker.create("j1", "artemis", payload)

        # Simulate DB roundtrip: DB stores list, get() reconstructs deque
        db.get_job_tracking.return_value = {
            "job_id": "j1",
            "job_type": "artemis",
            "status": "running",
            "payload": {"status": "running", "log_lines": ["a", "b", "c"]},
            "created_at": datetime.now(timezone.utc),
            "updated_at": datetime.now(timezone.utc),
        }

        # Clear cache to force DB load
        tracker._cache.pop("j1")
        tracker._meta.pop("j1")

        job = tracker.get("j1")
        assert isinstance(job["log_lines"], collections.deque)
        assert list(job["log_lines"]) == ["a", "b", "c"]


class TestMarkInterruptedOnStartup:
    def test_calls_mark_interrupted(self):
        db = _make_db_mock()
        db.mark_interrupted_jobs.return_value = 3
        tracker = JobTracker(db)
        db.mark_interrupted_jobs.assert_called_once()

    def test_loads_recent_jobs(self):
        db = _make_db_mock()
        db.list_job_tracking.return_value = [
            {
                "job_id": "old1",
                "job_type": "extract",
                "status": "done",
                "payload": {"status": "done", "result": {}},
                "created_at": datetime.now(timezone.utc),
                "updated_at": datetime.now(timezone.utc),
            },
        ]
        tracker = JobTracker(db)
        assert tracker.get("old1") is not None


class TestPurgeOld:
    def test_removes_expired_from_cache(self):
        db = _make_db_mock()
        db.purge_job_tracking.return_value = 1
        tracker = JobTracker(db)

        # Insert with old created_at
        tracker.create("old1", "extract", {"status": "done"})
        tracker._meta["old1"]["created_at"] = datetime.now(timezone.utc) - timedelta(hours=72)

        purged = tracker.purge_old(48)
        assert purged >= 1
        assert tracker.get("old1") is None  # gone from cache
        db.purge_job_tracking.assert_called_with(48)


class TestListByType:
    def test_filters_by_type(self):
        db = _make_db_mock()
        tracker = JobTracker(db)
        tracker.create("e1", "extract", {"status": "done"})
        tracker.create("d1", "dig", {"status": "done"})
        tracker.create("e2", "extract", {"status": "running"})

        results = tracker.list_by_type("extract")
        ids = [jid for jid, _ in results]
        assert "e1" in ids
        assert "e2" in ids
        assert "d1" not in ids

    def test_respects_limit(self):
        db = _make_db_mock()
        tracker = JobTracker(db)
        for i in range(10):
            tracker.create(f"e{i}", "extract", {"status": "done"})
        results = tracker.list_by_type("extract", limit=3)
        assert len(results) == 3


class TestDBFailureGraceful:
    def test_create_survives_db_error(self):
        db = _make_db_mock()
        db.upsert_job_tracking.side_effect = Exception("DB down")
        tracker = JobTracker(db)
        payload = {"status": "running"}
        result = tracker.create("j1", "extract", payload)
        assert result is payload
        assert tracker.get("j1") is payload  # still in cache

    def test_flush_survives_db_error(self):
        db = _make_db_mock()
        tracker = JobTracker(db)
        tracker.create("j1", "extract", {"status": "running"})
        db.upsert_job_tracking.side_effect = Exception("DB down")
        tracker.flush("j1")  # should not raise

    def test_startup_survives_db_error(self):
        db = _make_db_mock()
        db.mark_interrupted_jobs.side_effect = Exception("DB down")
        db.list_job_tracking.side_effect = Exception("DB down")
        tracker = JobTracker(db)  # should not raise
        assert tracker._cache == {}
