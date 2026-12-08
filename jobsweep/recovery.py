"""Failure recovery: one retry for failed districts, and last-good carry-forward.

Why this exists: a weekly sweep on a laptop sometimes loses districts to sleep
or host throttling (one test run lost 12 North Shore boards that way). Before
this module, a failed district's openings simply vanished from that week's
page. Now:

1. :func:`retry_failed` gives every failed or abandoned district one more,
   strictly sequential attempt after the main sweep (gentle on the hosts that
   just throttled us).
2. :func:`save_snapshots` writes each successfully scraped district's postings
   to ``data/jobsweep/snapshots/<slug>.json`` (atomic: temp file + fsync +
   os.replace, like the seen-state store).
3. :func:`carry_forward` loads the last good snapshot for every district that
   still failed and returns those postings marked ``stale_since`` (the
   snapshot's timestamp). The page tags them "stale" and the run.py caller
   keeps them out of the seen-state commit, so a stale repeat can never
   consume or fake a posting's "new" status.

A district that scraped cleanly but returned zero postings is a success here:
its empty snapshot replaces the old one. Carrying old postings forward for a
board that really emptied would show closed jobs as open.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from storage.models import JobListing

from .config import REPO_ROOT
from .scrape import SweepResult, scrape_district

logger = logging.getLogger(__name__)

SNAPSHOT_DIR = REPO_ROOT / "data" / "jobsweep" / "snapshots"
# Snapshots older than this are not carried forward: a posting last seen a
# quarter ago is more likely closed than open.
#
# Was 21 days. Raised to 90 (2026-12-07) on Aaron's rule that a posting
# older than 60 days still belongs in the results: a district whose scrape
# fails for weeks must not silently lose its last-good postings after three
# weeks, and 90 days covers the 60-day rule with a month of margin. The
# cap stays — a snapshot from a year ago is stale data, not a live board —
# and a board that scrapes cleanly with zero postings still replaces its
# snapshot with an empty one, so a district that genuinely emptied never
# resurrects old jobs.
MAX_SNAPSHOT_AGE_DAYS = 90


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-") or "district"


def _job_to_dict(job: Any) -> dict:
    if dataclasses.is_dataclass(job):
        raw = dataclasses.asdict(job)
    elif isinstance(job, dict):
        raw = dict(job)
    else:
        raw = dict(getattr(job, "__dict__", {}))
    raw.pop("stale_since", None)
    return {k: (v if isinstance(v, (str, int, float, bool)) or v is None else str(v))
            for k, v in raw.items()}


def _write_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(payload, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _failed_name(entry: Any) -> str:
    """Name from a districts_failed entry, whatever its shape."""
    if isinstance(entry, (list, tuple)) and entry:
        return str(entry[0])
    if isinstance(entry, dict):
        return str(entry.get("district") or entry.get("name") or "")
    return str(entry)


def retry_failed(result: SweepResult, districts: list[dict], scraping_settings: dict,
                 timeout_seconds: float) -> list[str]:
    """Retry each failed / abandoned district once, sequentially. Mutates ``result``.

    Returns the names that recovered.
    """
    failed_names = {_failed_name(e) for e in (result.districts_failed or [])} | {
        str(n) for n in (result.abandoned or [])}
    if not failed_names:
        return []
    recovered: list[str] = []
    for district in districts:
        name = str(district.get("name", "")).strip()
        if name not in failed_names:
            continue
        logger.info("[%s] retrying once after failure...", name)
        outcome = scrape_district(district, scraping_settings, timeout_seconds)
        if outcome.diag:
            result.district_diag[name] = outcome.diag
        if outcome.error:
            logger.warning("[%s] retry failed too: %s", name, outcome.error)
            continue
        recovered.append(name)
        result.districts_failed = [e for e in result.districts_failed if _failed_name(e) != name]
        result.abandoned = [n for n in result.abandoned if str(n) != name]
        result.districts_ok += 1
        if not outcome.jobs:
            result.districts_zero.append(name)
        result.jobs.extend(outcome.jobs)
        result.jobs_by_district[name] = list(outcome.jobs)
    if recovered:
        result.notes.append(
            f"Recovered on retry: {', '.join(recovered)} (failed in the main pass, "
            f"succeeded on a second, sequential attempt).")
    return recovered


def save_snapshots(result: SweepResult, snapshot_dir: Path = SNAPSHOT_DIR) -> int:
    """Write a last-good snapshot for every successfully scraped district."""
    now = datetime.now(timezone.utc).isoformat()
    written = 0
    for name, jobs in (result.jobs_by_district or {}).items():
        try:
            _write_atomic(snapshot_dir / f"{_slug(name)}.json", {
                "district": name, "fetched_at": now,
                "postings": [_job_to_dict(j) for j in jobs],
            })
            written += 1
        except Exception as exc:  # a snapshot failure must never fail the run
            logger.error("[%s] could not write snapshot: %r", name, exc)
    return written


def _listing_from(raw: dict) -> Any:
    fields = {f.name for f in dataclasses.fields(JobListing)}
    try:
        return JobListing(**{k: v for k, v in raw.items() if k in fields})
    except Exception:
        return dict(raw)


def carry_forward(result: SweepResult, snapshot_dir: Path = SNAPSHOT_DIR,
                  now: datetime | None = None) -> dict[str, int]:
    """Append last-good postings for every still-failed district. Mutates ``result``.

    Returns {district: postings carried}. Each carried posting has a
    ``stale_since`` attribute (ISO timestamp of the snapshot).
    """
    now = now or datetime.now(timezone.utc)
    still_failed = [_failed_name(e) for e in (result.districts_failed or [])]
    carried: dict[str, int] = {}
    for name in still_failed:
        path = snapshot_dir / f"{_slug(name)}.json"
        try:
            snap = json.loads(path.read_text())
        except FileNotFoundError:
            continue
        except Exception as exc:
            logger.error("[%s] unreadable snapshot %s: %r", name, path, exc)
            continue
        fetched = str(snap.get("fetched_at") or "")
        try:
            age_days = (now - datetime.fromisoformat(fetched)).total_seconds() / 86400
        except ValueError:
            continue
        if age_days > MAX_SNAPSHOT_AGE_DAYS:
            result.notes.append(
                f"{name}: last good snapshot is {age_days:.0f} days old; not carried forward.")
            continue
        jobs = []
        for raw in snap.get("postings") or []:
            if not isinstance(raw, dict):
                continue
            job = _listing_from(raw)
            if not isinstance(job, dict):
                try:
                    setattr(job, "stale_since", fetched)
                except Exception:
                    # Never drop a carried posting over bookkeeping: fall back
                    # to the plain dict, which the pipeline also accepts.
                    job = dict(raw)
            if isinstance(job, dict):
                job["stale_since"] = fetched
            jobs.append(job)
        if jobs:
            result.jobs.extend(jobs)
            carried[name] = len(jobs)
        else:
            result.notes.append(
                f"{name}: failed this run; its last good sweep ({fetched[:10]}) had no "
                f"postings, so nothing is carried forward.")
    if carried:
        result.notes.append(
            "Carried forward from the last good sweep (marked stale on the page): "
            + ", ".join(f"{n} ({c})" for n, c in carried.items()) + ".")
    return carried
