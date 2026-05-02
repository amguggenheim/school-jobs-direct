"""Wayback queue worker — drains the wayback_queue table.

Distributed-Wayback Tier 2 worker. The same script runs locally, on
Render cron, and on GitHub Actions. Each worker:
  1. Claims the oldest pending job atomically
  2. Runs the CDX query for (district, year, domain)
  3. Stores the candidate count + marks done
  4. On Wayback throttle (403/429), marks throttled so a different
     worker IP can retry after the cooldown

Run:
  # One-shot (process N jobs then exit — for cron)
  python -m scripts.wayback_worker --max-jobs 10

  # Continuous (until queue empty + sleep, repeat)
  python -m scripts.wayback_worker --continuous --idle-sleep 300

The worker is single-threaded inside one process — Postgres FOR UPDATE
SKIP LOCKED handles cross-worker concurrency.

Worker ID is `${HOSTNAME}-${PID}` by default; override via
ARTEMIS_WORKER_ID env var so the admin can attribute claimed jobs to
specific runners (e.g. "render-cron" vs "gha-runner-3").
"""
from __future__ import annotations

import argparse
import logging
import os
import socket
import sys
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

logger = logging.getLogger("wayback_worker")


def _worker_id() -> str:
    return os.environ.get(
        "ARTEMIS_WORKER_ID",
        f"{socket.gethostname()}-{os.getpid()}",
    )


def _is_throttle_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(s in msg for s in ("403", "429", "throttle", "rate", "ip block"))


def _process_one_job(db, job: dict) -> str:
    """Run a single (district, target_year, domain) job. Returns one of
    'done', 'throttled', or 'failed'."""
    from artemis.scrapers import wayback as wb

    if wb._batch_backoff_active():
        # This worker's IP is already cooling down — back off without
        # doing the call. The job stays claimed; reclaim_abandoned_jobs
        # will release it after the stale_hours window.
        logger.warning(
            "[%s/%d] worker IP cooling down — releasing back to pending",
            job["district"], job["target_year"],
        )
        db.fail_wayback_job(job["id"], "worker IP throttle cooldown active",
                            throttled=True)
        return "throttled"

    try:
        candidates = wb.discover(
            job["district"], job["domain"],
            target_year=int(job["target_year"]),
        )
    except Exception as exc:
        if _is_throttle_error(exc):
            logger.warning(
                "[%s/%d] throttled: %s",
                job["district"], job["target_year"], exc,
            )
            db.fail_wayback_job(job["id"], str(exc)[:500], throttled=True)
            return "throttled"
        logger.error(
            "[%s/%d] failed: %s",
            job["district"], job["target_year"], exc,
        )
        db.fail_wayback_job(job["id"], str(exc)[:500], throttled=False)
        return "failed"

    candidate_count = len(candidates or [])
    db.complete_wayback_job(job["id"], candidate_count, candidates=candidates)
    # Log the top candidate's score for at-a-glance signal in the worker
    # output — districts where wayback found something actually worth
    # downloading should be visible without separate inspection.
    top_score = 0
    if candidates:
        try:
            top_score = max(int(c.get("score", 0) or 0) for c in candidates if isinstance(c, dict))
        except ValueError:
            pass
    logger.info(
        "[%s/%d] done — %d candidates (top score %d)",
        job["district"], job["target_year"], candidate_count, top_score,
    )
    return "done"


def run(max_jobs: int = 10, continuous: bool = False, idle_sleep: int = 300) -> None:
    """Drain the queue. Returns when:
      - max_jobs processed (one-shot mode)
      - queue empty and not continuous
      - SIGINT
    """
    from storage.postgres_db import PostgresDB

    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        sys.exit("DATABASE_URL not set — wayback_worker requires DB access.")

    db = PostgresDB(db_url)
    wid = _worker_id()
    logger.info("worker_id=%s", wid)

    # Belt-and-suspenders: sweep stale in_progress and re-pending throttled
    try:
        sweep_stale = db.reclaim_abandoned_wayback_jobs(stale_hours=1)
        sweep_throttle = db.requeue_throttled_jobs(cooldown_minutes=240)
        if sweep_stale or sweep_throttle:
            logger.info(
                "queue swept: %d abandoned-in-progress, %d throttled-cooled",
                sweep_stale, sweep_throttle,
            )
    except Exception as exc:
        logger.warning("queue sweep failed: %s", exc)

    processed = 0
    while True:
        if not continuous and processed >= max_jobs:
            logger.info("reached --max-jobs=%d, exiting", max_jobs)
            break

        try:
            job = db.claim_wayback_job(wid)
        except Exception as exc:
            logger.error("claim failed: %s", exc)
            time.sleep(10)
            continue

        if job is None:
            if continuous:
                logger.info("queue empty, sleeping %ds", idle_sleep)
                time.sleep(idle_sleep)
                continue
            logger.info("queue empty, exiting (one-shot mode)")
            break

        _process_one_job(db, job)
        processed += 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-jobs", type=int, default=10,
                        help="One-shot: process at most this many jobs and exit")
    parser.add_argument("--continuous", action="store_true",
                        help="Keep claiming until SIGINT; sleep when idle")
    parser.add_argument("--idle-sleep", type=int, default=300,
                        help="Seconds to sleep between idle polls in continuous mode")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run(max_jobs=args.max_jobs, continuous=args.continuous, idle_sleep=args.idle_sleep)


if __name__ == "__main__":
    main()
