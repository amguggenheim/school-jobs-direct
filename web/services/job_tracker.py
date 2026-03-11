"""Hybrid in-memory + database job tracker.

Provides fast in-memory reads with write-through to PostgreSQL so that
background job state survives server restarts / deploys.
"""
from __future__ import annotations

import collections
import logging
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("school_jobs_direct")


class JobTracker:
    """Track async background jobs with an in-memory cache backed by Postgres.

    Usage::

        tracker = JobTracker(db)
        tracker.create("abc123", "extract", {"status": "running", ...})
        job = tracker.get_ref("abc123")   # mutable cache reference
        job["progress"] = "50%"           # in-place mutation
        tracker.flush("abc123")           # persist to DB
    """

    def __init__(self, db: Any) -> None:
        self._db = db
        self._lock = threading.Lock()
        self._cache: Dict[str, dict] = {}       # job_id → payload
        self._meta: Dict[str, dict] = {}         # job_id → {job_type, created_at}
        self._dirty: set = set()                 # job_ids needing DB flush
        self._startup()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def create(self, job_id: str, job_type: str, payload: dict) -> dict:
        """Create a new tracked job. Writes to cache AND DB immediately."""
        with self._lock:
            self._cache[job_id] = payload
            self._meta[job_id] = {
                "job_type": job_type,
                "created_at": datetime.now(timezone.utc),
            }
            self._dirty.discard(job_id)
        try:
            status = payload.get("status", "running")
            self._db.upsert_job_tracking(job_id, job_type, status, payload)
        except Exception as exc:
            logger.warning("JobTracker: DB write failed for create(%s): %s", job_id, exc)
        return payload

    def get(self, job_id: str) -> Optional[dict]:
        """Get a job payload. Cache-first, falls back to DB."""
        with self._lock:
            if job_id in self._cache:
                return self._cache[job_id]
        # DB fallback
        try:
            row = self._db.get_job_tracking(job_id)
            if row:
                payload = row["payload"]
                # Reconstruct deque for log_lines if present
                if "log_lines" in payload:
                    ll = payload["log_lines"]
                    if isinstance(ll, str):
                        ll = ll.splitlines()
                    if isinstance(ll, list):
                        payload["log_lines"] = collections.deque(ll, maxlen=500)
                # Ensure 'log' is always a list (bulk dig uses this field)
                if "log" in payload and isinstance(payload["log"], str):
                    payload["log"] = payload["log"].splitlines()
                with self._lock:
                    self._cache[job_id] = payload
                    self._meta[job_id] = {
                        "job_type": row["job_type"],
                        "created_at": row["created_at"],
                    }
                return payload
        except Exception as exc:
            logger.warning("JobTracker: DB read failed for get(%s): %s", job_id, exc)
        return None

    def get_ref(self, job_id: str) -> Optional[dict]:
        """Return the actual cached dict reference for in-place mutation.

        Callers can mutate the returned dict directly. Call flush() later
        to persist changes to DB.
        """
        with self._lock:
            if job_id in self._cache:
                return self._cache[job_id]
        # Try loading from DB first
        return self.get(job_id)

    def update(self, job_id: str, **fields: Any) -> None:
        """Update fields on a cached job. Marks dirty (call flush() to persist)."""
        with self._lock:
            if job_id in self._cache:
                self._cache[job_id].update(fields)
                self._dirty.add(job_id)

    def flush(self, job_id: str) -> None:
        """Persist a cached job to the database."""
        if job_id not in self._cache:
            return
        payload = self._cache[job_id]
        meta = self._meta.get(job_id, {})
        job_type = meta.get("job_type", "unknown")
        status = payload.get("status", "running")
        try:
            self._db.upsert_job_tracking(job_id, job_type, status, payload)
            self._dirty.discard(job_id)
        except Exception as exc:
            logger.warning("JobTracker: DB flush failed for %s: %s", job_id, exc)

    def list_by_type(self, job_type: str, limit: int = 50) -> List[Tuple[str, dict]]:
        """Return [(job_id, payload), ...] for a given job type.

        Merges cache entries with DB results (cache wins on conflict).
        """
        # Gather from cache first
        result_map: Dict[str, dict] = {}
        for jid, payload in self._cache.items():
            meta = self._meta.get(jid, {})
            if meta.get("job_type") == job_type:
                result_map[jid] = payload

        # Fill from DB if we don't have enough
        if len(result_map) < limit:
            try:
                db_rows = self._db.list_job_tracking(job_type=job_type, limit=limit)
                for row in db_rows:
                    jid = row["job_id"]
                    if jid not in result_map:
                        result_map[jid] = row["payload"]
            except Exception as exc:
                logger.warning("JobTracker: DB list failed for type=%s: %s", job_type, exc)

        items = list(result_map.items())[:limit]
        return items

    def purge_old(self, max_age_hours: int = 48) -> int:
        """Remove jobs older than max_age_hours from cache and DB."""
        now = datetime.now(timezone.utc)
        with self._lock:
            expired = []
            for jid, meta in list(self._meta.items()):
                created = meta.get("created_at")
                if created:
                    # Ensure timezone-aware for comparison
                    if created.tzinfo is None:
                        created = created.replace(tzinfo=timezone.utc)
                if created and (now - created).total_seconds() > max_age_hours * 3600:
                    expired.append(jid)
            for jid in expired:
                self._cache.pop(jid, None)
                self._meta.pop(jid, None)
                self._dirty.discard(jid)

        db_purged = 0
        try:
            db_purged = self._db.purge_job_tracking(max_age_hours)
        except Exception as exc:
            logger.warning("JobTracker: DB purge failed: %s", exc)
        return max(len(expired), db_purged)

    # ------------------------------------------------------------------
    # Startup
    # ------------------------------------------------------------------

    def _startup(self) -> None:
        """Mark orphaned running jobs as interrupted and load recent jobs."""
        try:
            interrupted = self._db.mark_interrupted_jobs()
            if interrupted:
                logger.info("JobTracker: marked %d orphaned jobs as interrupted.", interrupted)
        except Exception as exc:
            logger.warning("JobTracker: mark_interrupted failed (OK in tests): %s", exc)

        try:
            recent = self._db.list_job_tracking(limit=100)
            for row in recent:
                jid = row["job_id"]
                payload = row["payload"]
                # Reconstruct deque for log_lines if present
                if "log_lines" in payload:
                    ll = payload["log_lines"]
                    if isinstance(ll, str):
                        ll = ll.splitlines()
                    if isinstance(ll, list):
                        payload["log_lines"] = collections.deque(ll, maxlen=500)
                # Ensure 'log' is always a list
                if "log" in payload and isinstance(payload["log"], str):
                    payload["log"] = payload["log"].splitlines()
                self._cache[jid] = payload
                self._meta[jid] = {
                    "job_type": row["job_type"],
                    "created_at": row["created_at"],
                }
            if recent:
                logger.info("JobTracker: loaded %d recent jobs from DB.", len(recent))
        except Exception as exc:
            logger.warning("JobTracker: load recent failed (OK in tests): %s", exc)
