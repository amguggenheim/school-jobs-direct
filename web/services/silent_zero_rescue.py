"""Silent-zero rescue pass.

When the main parallel scrape returns 0 jobs for a district that previously
had >5 (and the run was sub-5s with no errors), the orchestrator flags it
into ``silent_zero_queue`` instead of retrying inline. Retrying inline just
re-runs against the same burst and gets the same throttled response.

This module is the sequential drain. APScheduler fires ``run_rescue_pass``
~15 minutes after each main scrape; we pull pending rows, scrape each
district one at a time with a 45s gap between them, and mark the row
resolved if jobs come back.

Design points:
  - Sequential. Never use ThreadPoolExecutor here. The whole point of the
    delay is to avoid the burst that caused the silent-zero in the first
    place.
  - Bounded retries. ``max_attempts=3`` then we surface the district like
    any other broken scraper (admin diagnostics path).
  - Stale guard. Flags older than ~6h are ignored — by then the next main
    scrape has already retried in normal flow, so the rescue would just
    add noise.
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)


# Sequential drain spacing. The whole reason a silent zero happened is
# that we slammed the ATS in parallel during the main scrape; if we drain
# the queue back-to-back we re-create the burst. 45s is empirically the
# point past which AppliTrack/Frontline stops 0-returning.
DELAY_BETWEEN_DISTRICTS_SECONDS = 45.0

# Max retries before we give up on a district. Same number as the
# circuit-breaker auto-retry budget so the two systems don't disagree.
MAX_ATTEMPTS = 3

# Don't try to rescue flags older than this — the next main scrape has
# almost certainly run by then and either fixed or re-flagged the row.
STALE_FLAG_HOURS = 6

# A rescue counts as "succeeded" only if we got back enough jobs to clear
# the silent-zero hypothesis. A single job from a district that had 50
# yesterday is still suspect; we want to see the scraper meaningfully
# recover before resolving the row.
RESCUE_SUCCESS_THRESHOLD = 5


def is_disabled() -> bool:
    """Kill switch — set SILENT_ZERO_RESCUE_DISABLED=1 in the worker env
    to skip the rescue pass without redeploying. Mirrors WAYBACK_DISABLED."""
    return os.environ.get("SILENT_ZERO_RESCUE_DISABLED", "").lower() in (
        "true", "1", "yes",
    )


def flag_for_rescue(db, district_name: str) -> None:
    """Public wrapper around ``db.flag_silent_zero`` so callers don't have
    to know which DB method to use. Kept thin so tests can patch this
    module instead of the DB class."""
    if not district_name:
        return
    try:
        db.flag_silent_zero(district_name)
    except Exception as exc:
        logger.warning(
            "flag_for_rescue: db.flag_silent_zero(%s) failed: %s",
            district_name, exc,
        )


def run_rescue_pass(
    db,
    orchestrator: Any,
    *,
    max_attempts: int = MAX_ATTEMPTS,
    delay_seconds: float = DELAY_BETWEEN_DISTRICTS_SECONDS,
    sleep_fn=time.sleep,
) -> dict:
    """Drain pending silent-zero rescues one district at a time.

    Args:
        db: PostgresDB instance (provides get_pending_rescues + mark_rescue_attempt).
        orchestrator: ScrapeOrchestrator with a ``scrape_single(name)`` method.
        max_attempts: caps per-district retries.
        delay_seconds: gap between sequential scrapes.
        sleep_fn: injectable for tests (so we don't actually sleep 45s).

    Returns: ``{"processed": N, "resolved": N, "still_failing": N, "skipped": N}``
    """
    if is_disabled():
        logger.info("Silent-zero rescue pass disabled via env — skipping.")
        return {"processed": 0, "resolved": 0, "still_failing": 0, "skipped": 0}

    try:
        pending = db.get_pending_rescues(
            max_attempts=max_attempts, stale_hours=STALE_FLAG_HOURS,
        )
    except Exception as exc:
        logger.error("Silent-zero rescue: get_pending_rescues failed: %s", exc)
        return {"processed": 0, "resolved": 0, "still_failing": 0, "skipped": 0}

    if not pending:
        logger.info("Silent-zero rescue: queue empty.")
        return {"processed": 0, "resolved": 0, "still_failing": 0, "skipped": 0}

    logger.info(
        "Silent-zero rescue: starting drain — %d district(s) pending.",
        len(pending),
    )

    processed = 0
    resolved = 0
    still_failing = 0

    for idx, row in enumerate(pending):
        district = row.get("district") if isinstance(row, dict) else row[0]
        if not district:
            continue

        # Sequential pacing — 45s between each district to let the ATS
        # forget about us. First district runs immediately.
        if idx > 0:
            try:
                sleep_fn(delay_seconds)
            except Exception:  # noqa: BLE001 — sleep is interruptible in shutdown
                logger.info("Rescue drain sleep interrupted; aborting remaining.")
                break

        processed += 1
        logger.info(
            "Silent-zero rescue [%d/%d]: scraping %s (attempt %d)",
            idx + 1, len(pending), district,
            (row.get("attempts", 0) if isinstance(row, dict) else 0) + 1,
        )

        try:
            result = orchestrator.scrape_single(district)
            jobs_found = (
                result.district_job_counts.get(district, 0)
                if result is not None else 0
            )
            had_error = bool(
                result and result.district_errors.get(district)
            )
            succeeded = jobs_found >= RESCUE_SUCCESS_THRESHOLD and not had_error
            outcome = (
                f"jobs={jobs_found}"
                + (f" err={result.district_errors[district]}" if had_error else "")
            )
        except Exception as exc:
            succeeded = False
            outcome = f"exception: {exc}"
            logger.error(
                "Silent-zero rescue: %s raised during scrape_single: %s",
                district, exc,
            )

        try:
            db.mark_rescue_attempt(district, outcome[:500], succeeded)
        except Exception as exc:
            logger.warning(
                "Silent-zero rescue: mark_rescue_attempt(%s) failed: %s",
                district, exc,
            )

        if succeeded:
            resolved += 1
            logger.info(
                "Silent-zero rescue: %s recovered (%s) — marked resolved.",
                district, outcome,
            )
        else:
            still_failing += 1
            logger.warning(
                "Silent-zero rescue: %s still failing (%s).",
                district, outcome,
            )

    logger.info(
        "Silent-zero rescue: drain complete — processed=%d resolved=%d still=%d",
        processed, resolved, still_failing,
    )
    return {
        "processed": processed,
        "resolved": resolved,
        "still_failing": still_failing,
        "skipped": 0,
    }


def purge_resolved(db, older_than_hours: int = 24) -> int:
    """Delete resolved rescue rows older than *older_than_hours*.
    Returns the number of rows removed."""
    try:
        return int(db.purge_resolved_rescues(older_than_hours))
    except Exception as exc:
        logger.warning("purge_resolved failed: %s", exc)
        return 0
