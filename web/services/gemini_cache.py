"""Gemini extraction job-state disk cache.

Daemon threads spawned for Gemini extraction are killed instantly on Render
redeploys. The in-memory `JobTracker` loses the job ref. This module persists
extraction progress to ``data/gemini_cache/{job_id}.json`` after each step so
the next process can SEE what was in flight and an admin can manually
retrigger or delete.

The cache is intentionally minimal — it's a breadcrumb trail, not a job queue.
Resume logic lives elsewhere; this module only writes/reads/lists.

Atomic writes via ``write-then-rename`` guard against torn reads if the
process is killed mid-write.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger("school_jobs_direct")

CACHE_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "gemini_cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

_TERMINAL_STATUSES = {"completed", "errored"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def cache_path(job_id: str) -> Path:
    """Return the canonical on-disk cache path for ``job_id``."""
    return CACHE_DIR / f"{job_id}.json"


def read_cache(job_id: str) -> dict | None:
    """Return the cached state for ``job_id`` or ``None`` if absent/corrupt.

    Torn ``.tmp`` files are deliberately ignored — only the final renamed
    ``.json`` is ever read.
    """
    p = cache_path(job_id)
    if not p.exists():
        return None
    try:
        with p.open("r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("[gemini_cache] failed to read %s: %s", p, exc)
        return None


def write_cache(job_id: str, **fields: Any) -> None:
    """Merge ``fields`` into the cache for ``job_id``, atomically.

    - Reads any existing cache so partial updates don't drop earlier fields.
    - Always stamps ``job_id`` and ``last_updated_at``.
    - Stamps ``started_at`` on first write.
    - Writes to ``{job_id}.json.tmp`` then ``os.replace`` to final path.
    """
    p = cache_path(job_id)
    existing = read_cache(job_id) or {}
    merged = dict(existing)
    merged.update(fields)
    merged["job_id"] = job_id
    merged["last_updated_at"] = _now_iso()
    if "started_at" not in merged:
        merged["started_at"] = merged["last_updated_at"]

    tmp = p.with_suffix(p.suffix + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(merged, f, default=str)
        os.replace(tmp, p)
    except OSError as exc:
        logger.warning("[gemini_cache] failed to write %s: %s", p, exc)
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def append_completed_step(job_id: str, step: str) -> None:
    """Append ``step`` to the cache's ``completed_steps`` list (idempotent)."""
    existing = read_cache(job_id) or {}
    steps = list(existing.get("completed_steps") or [])
    if step not in steps:
        steps.append(step)
    write_cache(job_id, completed_steps=steps)


def delete_cache(job_id: str) -> None:
    """Remove the cache file for ``job_id``. Idempotent — no error if absent."""
    p = cache_path(job_id)
    try:
        p.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("[gemini_cache] failed to delete %s: %s", p, exc)


def list_incomplete() -> list[dict]:
    """Return all caches whose status is not in {completed, errored}.

    Includes ``running`` and ``interrupted`` (and any other non-terminal
    status). Caches that fail to parse are silently skipped.
    """
    out: list[dict] = []
    if not CACHE_DIR.exists():
        return out
    for p in sorted(CACHE_DIR.glob("*.json")):
        try:
            with p.open("r", encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError):
            continue
        if data.get("status") not in _TERMINAL_STATUSES:
            out.append(data)
    return out
