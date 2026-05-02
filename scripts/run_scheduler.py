"""Standalone scheduler entrypoint for the Render worker service.

Boots the same APScheduler jobs that web/lifecycle.py would otherwise run
in-process, but using a BlockingScheduler so the process stays alive
without an HTTP server. Designed to run as a Render `worker` service so
scrape cron, Wayback queue drain, and email jobs can't OOM-cycle the
user-facing web service.

Run locally:
    SCHEDULER_ROLE=worker python -m scripts.run_scheduler

Render:
    services:
      - type: worker
        dockerCommand: python -m scripts.run_scheduler
        env: SCHEDULER_ROLE=worker
"""
from __future__ import annotations

import logging
import os
import signal
import sys
from pathlib import Path

# Make sibling packages importable when run as a script.
_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("school_jobs_worker")


# In-process heartbeat — used by the scheduler-silent tripwire watcher.
# We delegate to web.lifecycle._heartbeat_tick so its watcher thread (which
# reads lifecycle._LAST_HEARTBEAT_AT) sees the same ticks the worker produces.


def main() -> int:
    role = (os.environ.get("SCHEDULER_ROLE") or "worker").strip().lower()
    if role == "web":
        logger.error(
            "SCHEDULER_ROLE=web is invalid for the worker entrypoint — "
            "set SCHEDULER_ROLE=worker (or unset)."
        )
        return 2

    # Force role to 'worker' for register_jobs(), regardless of caller.
    os.environ["SCHEDULER_ROLE"] = "worker"

    from apscheduler.schedulers.blocking import BlockingScheduler

    from storage.postgres_db import PostgresDB
    from web.services.job_tracker import JobTracker
    from web.services.scrape_orchestrator import ScrapeOrchestrator
    from web.services.email_service import EmailService
    from web.services import gemini_budget
    from web.services.scheduler_jobs import register_jobs

    DATABASE_URL = os.environ.get("DATABASE_URL", "")
    if not DATABASE_URL:
        logger.error("DATABASE_URL is required.")
        return 2

    db = PostgresDB(DATABASE_URL)
    gemini_budget.set_db(db)
    job_tracker = JobTracker(db)
    orchestrator = ScrapeOrchestrator(db, Path(_PROJECT_ROOT))
    email_service = EmailService()

    # Inject deps into web.lifecycle so its run_scrape / auto_repair_probe
    # helpers (which the registered jobs reference) work without a FastAPI
    # app being constructed.
    import web.lifecycle as _lifecycle
    _lifecycle.init(db, orchestrator, email_service, job_tracker)
    _lifecycle._restore_scrape_state()

    # Reuse lifecycle's tick functions so the scheduler-silent watcher
    # thread (started below) reads the same _LAST_HEARTBEAT_AT it expects.
    heartbeat_tick = _lifecycle._heartbeat_tick
    pool_monitor_tick = _lifecycle._pool_monitor_tick
    run_scrape = _lifecycle.run_scrape
    auto_repair_probe = _lifecycle.auto_repair_probe

    scheduler = BlockingScheduler()
    # The scheduler also gets a reference inside lifecycle so auto-retry
    # can hang one-shot jobs off it.
    _lifecycle._scheduler = scheduler

    n = register_jobs(
        db=db,
        scheduler=scheduler,
        run_scrape=run_scrape,
        job_tracker=job_tracker,
        heartbeat_tick=heartbeat_tick,
        pool_monitor_tick=pool_monitor_tick,
        auto_repair_probe=auto_repair_probe,
        role="worker",
    )
    # Spawn the silent-scheduler watcher (daemon thread) so a stuck
    # APScheduler tripwires Slack/email even though we have no HTTP plane.
    _lifecycle._start_heartbeat_watcher()
    logger.info("Worker scheduler primed with %d job(s).", n)

    def _handle_signal(signum, _frame):
        logger.info("Received signal %s — shutting down scheduler.", signum)
        try:
            scheduler.shutdown(wait=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("scheduler.shutdown raised: %s", exc)

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    logger.info("Worker scheduler starting (role=worker).")
    try:
        scheduler.start()  # blocks until shutdown
    except (KeyboardInterrupt, SystemExit):
        logger.info("Worker scheduler interrupted.")
    logger.info("Worker scheduler stopped cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
