"""Centralized APScheduler job registration.

Both the web service (`web/lifecycle.py`) and the standalone worker
(`scripts/run_scheduler.py`) call into this module. Which jobs get
registered is controlled by the `SCHEDULER_ROLE` env var:

    web    → no scheduler jobs (web is HTTP-only)
    worker → all scheduler jobs (the dedicated background worker)
    both   → all scheduler jobs (legacy / local-dev default)

The split lets us run a single small web instance for HTTP traffic and
a separate worker for cron + queue work, so a slow scrape can't cause
user-facing 502s.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

logger = logging.getLogger("school_jobs_direct")


VALID_ROLES = ("web", "worker", "both")


def get_role() -> str:
    """Return the SCHEDULER_ROLE env var, normalized + validated.

    Default: 'both' so local dev / unset envs keep current behavior.
    Production web service explicitly sets SCHEDULER_ROLE=web; the
    worker service sets SCHEDULER_ROLE=worker.
    """
    raw = (os.environ.get("SCHEDULER_ROLE") or "both").strip().lower()
    if raw not in VALID_ROLES:
        logger.warning(
            "Invalid SCHEDULER_ROLE=%r; falling back to 'both'.", raw,
        )
        return "both"
    return raw


def should_register_jobs(role: Optional[str] = None) -> bool:
    """True if the current process should register scheduler jobs."""
    role = role or get_role()
    return role in ("worker", "both")


def register_jobs(
    *,
    db,
    scheduler,
    run_scrape: Callable[..., None],
    job_tracker,
    heartbeat_tick: Callable[[], None],
    pool_monitor_tick: Callable[[], None],
    auto_repair_probe: Callable[[], None],
    role: Optional[str] = None,
) -> int:
    """Register all background jobs onto `scheduler`.

    Parameters are passed in (rather than imported) so this module has
    no dependency on web.lifecycle and can be reused by the worker
    entrypoint without importing the FastAPI app.

    Returns the number of jobs registered.
    """
    role = role or get_role()
    if role == "web":
        logger.info("SCHEDULER_ROLE=web — skipping all scheduler job registration.")
        return 0

    from web.services.email_cron import (
        send_subscriber_emails,
        send_daily_stats_email,
        _send_personal_slack_alerts,
        _send_carla_charter_alert,
    )

    n = 0

    scrape_times_raw = os.environ.get("SCRAPE_TIMES", "") or os.environ.get("SCRAPE_TIME", "08:00")
    scrape_entries = [t.strip() for t in scrape_times_raw.split(",") if t.strip()]
    if not scrape_entries:
        scrape_entries = ["08:00"]

    # Lightweight (HTTP) scrapers at configured times.
    for idx, entry in enumerate(scrape_entries):
        try:
            hour, minute = (int(part) for part in entry.split(":"))
        except ValueError:
            logger.warning("Invalid scrape time '%s'; skipping.", entry)
            continue
        scheduler.add_job(
            run_scrape, "cron", hour=hour, minute=minute,
            kwargs={"lightweight_only": True},
            id=f"scrape_light_{idx}",
        )
        n += 1
        logger.info("Scheduled lightweight scrape at %02d:%02d UTC.", hour, minute)

    # Silent-zero rescue pass — fires 15 min after each lightweight scrape.
    # Drains silent_zero_queue sequentially with 45s gaps so we don't
    # re-create the burst that caused the silent-zero in the first place.
    # Kill switch: SILENT_ZERO_RESCUE_DISABLED=1 (default: enabled).
    _silent_zero_disabled = os.environ.get(
        "SILENT_ZERO_RESCUE_DISABLED", "",
    ).lower() in ("true", "1", "yes")

    def _run_silent_zero_rescue():
        try:
            from web.services import silent_zero_rescue
            from web import lifecycle
            orch = getattr(lifecycle, "_scrape_orchestrator", None)
            if orch is None:
                logger.warning(
                    "silent_zero_rescue tick: orchestrator not initialized; skipping."
                )
                return
            summary = silent_zero_rescue.run_rescue_pass(db, orch)
            silent_zero_rescue.purge_resolved(db, older_than_hours=24)
            logger.info("silent_zero_rescue tick: %s", summary)
        except Exception as exc:
            logger.exception("silent_zero_rescue tick failed: %s", exc)

    if not _silent_zero_disabled:
        for idx, entry in enumerate(scrape_entries):
            try:
                hour, minute = (int(part) for part in entry.split(":"))
            except ValueError:
                continue
            r_minute = (minute + 15) % 60
            r_hour = (hour + ((minute + 15) // 60)) % 24
            scheduler.add_job(
                _run_silent_zero_rescue, "cron",
                hour=r_hour, minute=r_minute,
                id=f"silent_zero_rescue_{idx}",
                max_instances=1,
                coalesce=True,
            )
            n += 1
            logger.info(
                "Scheduled silent-zero rescue at %02d:%02d UTC (15m after light scrape).",
                r_hour, r_minute,
            )
    else:
        logger.warning(
            "SILENT_ZERO_RESCUE_DISABLED env var set — skipping silent-zero rescue ticks."
        )

    # Heavyweight (Playwright) scrapers offset by 2 hours.
    for idx, entry in enumerate(scrape_entries):
        try:
            hour, minute = (int(part) for part in entry.split(":"))
        except ValueError:
            continue
        hw_hour = (hour + 2) % 24
        scheduler.add_job(
            run_scrape, "cron", hour=hw_hour, minute=minute,
            kwargs={"heavyweight_only": True},
            id=f"scrape_heavy_{idx}",
        )
        n += 1
        logger.info("Scheduled heavyweight scrape at %02d:%02d UTC.", hw_hour, minute)

    # Brevo suppression sync — daily 04:30 UTC, before the 07:00 stats email.
    def _run_brevo_suppression_sync():
        try:
            from scripts.brevo_suppression_sync import sync_suppressions
            sync_suppressions(db)
        except Exception as exc:
            logger.error("brevo_suppression_sync failed: %s", exc)
    scheduler.add_job(
        _run_brevo_suppression_sync, "cron",
        hour=4, minute=30, id="brevo_suppression_sync",
    )
    n += 1

    scheduler.add_job(send_daily_stats_email, "cron", hour=7, minute=0, id="daily_stats")
    scheduler.add_job(send_subscriber_emails, "cron", hour=8, minute=30, id="daily_subscriber_emails")
    # Personal Slack ELA/ELD alert: 8 AM Mountain = 14:00 UTC. Once daily
    # (the original 4 PM ping was tuned for an active admin hunt; ELA/ELD
    # listings don't post that frequently to justify two checks).
    scheduler.add_job(_send_personal_slack_alerts, "cron", hour=14, minute=0, id="slack_alerts_morning")
    # Carla's daily charter ELA/ELD email — same 8 AM Mountain slot,
    # 1 minute after the slack alert so they're roughly synchronized.
    scheduler.add_job(_send_carla_charter_alert, "cron", hour=14, minute=1, id="carla_charter_alert")
    scheduler.add_job(job_tracker.purge_old, "interval", hours=6, args=[48], id="purge_job_tracking")
    scheduler.add_job(auto_repair_probe, "cron", hour=3, minute=0, id="auto_repair_probe")
    n += 6

    # WAYBACK_DISABLED kill-switch — see lifecycle history. Setting this
    # env var on the worker service skips the three Wayback jobs without
    # disturbing anything else.
    _wayback_disabled = os.environ.get("WAYBACK_DISABLED", "").lower() in ("true", "1", "yes")
    if _wayback_disabled:
        logger.warning(
            "WAYBACK_DISABLED env var set — skipping wayback_queue_drain, "
            "wayback_stager, and wayback_progress_report APScheduler jobs."
        )

    # Wayback queue drain.
    def _run_wayback_queue_drain():
        try:
            try:
                db.reclaim_abandoned_wayback_jobs(stale_hours=1)
                db.requeue_throttled_jobs(cooldown_minutes=60)
            except Exception:
                pass
            from scripts.wayback_worker import run as _worker_run
            _worker_run(max_jobs=3, continuous=False)
        except Exception as exc:
            logger.exception("wayback_queue_drain tick failed: %s", exc)
    if not _wayback_disabled:
        scheduler.add_job(
            _run_wayback_queue_drain, "interval",
            minutes=10,
            id="wayback_queue_drain",
            max_instances=1,
            coalesce=True,
        )
        n += 1

    # Wayback → wizard staging.
    def _run_wayback_stager():
        try:
            from scripts.wayback_stager import stage_next
            results = stage_next(db, max_pdfs=2)
            if results:
                logger.info("wayback_stager tick: %s", results)
        except Exception as exc:
            logger.exception("wayback_stager tick failed: %s", exc)
    if not _wayback_disabled:
        scheduler.add_job(
            _run_wayback_stager, "interval",
            minutes=15,
            id="wayback_stager",
            max_instances=1,
            coalesce=True,
        )
        n += 1

    # Hourly wayback progress report → Slack.
    def _run_wayback_progress_report():
        try:
            from utils.slack import notify
            with db._cursor() as cur:
                cur.execute(
                    "SELECT status, COUNT(*) FROM wayback_queue GROUP BY status"
                )
                status_counts = {r[0]: int(r[1]) for r in cur.fetchall()}
                cur.execute(
                    """SELECT district, target_year, candidate_count
                         FROM wayback_queue
                        WHERE status='done' AND completed_at > NOW() - INTERVAL '60 minutes'
                          AND candidate_count > 0
                        ORDER BY candidate_count DESC LIMIT 5"""
                )
                top_recent = cur.fetchall()
                cur.execute(
                    """SELECT district, target_year, staging_result
                         FROM wayback_queue
                        WHERE staged_at > NOW() - INTERVAL '60 minutes'
                          AND staging_result LIKE 'staged:%'
                        ORDER BY staged_at DESC"""
                )
                staged_recent = cur.fetchall()
                cur.execute(
                    "SELECT COUNT(*) FROM wayback_queue WHERE staging_result LIKE 'staged:%'"
                )
                staged_total = int(cur.fetchone()[0])

            lines = [":hourglass: *Wayback drain progress*"]
            queue_str = "  ".join(
                f"{k}={v}" for k, v in sorted(status_counts.items())
            ) or "(empty)"
            lines.append(f"Queue: {queue_str}")
            if top_recent:
                lines.append("Top hits last hr:")
                for d, y, c in top_recent:
                    lines.append(f"  • {d} {y} — {c} cands")
            if staged_recent:
                lines.append(f"Staged this hr: {len(staged_recent)}")
                for d, y, _r in staged_recent[:5]:
                    lines.append(f"  ✓ {d} {y}")
            else:
                lines.append("Staged this hr: 0")
            lines.append(f"Total staged so far: {staged_total}")

            pending = status_counts.get("pending", 0) + status_counts.get("in_progress", 0)
            if pending == 0 and not top_recent and not staged_recent:
                return  # quiet idle
            notify("\n".join(lines))
        except Exception as exc:
            logger.exception("wayback progress report failed: %s", exc)
    if not _wayback_disabled:
        scheduler.add_job(
            _run_wayback_progress_report, "interval",
            minutes=60,
            id="wayback_progress_report",
            max_instances=1,
            coalesce=True,
        )
        n += 1

    # Zombie job sweep — daily at 03:30 UTC.
    def _run_zombie_sweep():
        try:
            result = db.deactivate_zombie_jobs(days=90)
            total = result.get("total", 0)
            recent = result.get("recent", 0)
            logger.info("Zombie sweep deactivated %d job(s) (recent=%d)", total, recent)
            from utils.slack import notify
            if recent >= 25:
                notify(
                    f":rotating_light: Zombie sweep killed {recent} job(s) "
                    f"that were first seen in the last 14 days "
                    f"(of {total} total). This usually means a posted_date "
                    f"parser regression — check utils/dates.py and the recent "
                    f"posted_date format diversity in jobs."
                )
            elif total >= 250:
                notify(
                    f":warning: Zombie sweep deactivated {total} jobs in one run "
                    f"(threshold: 250). Recent-job kills: {recent}. "
                    f"Likely legitimate cleanup but worth a glance."
                )
        except Exception as exc:
            logger.exception("Zombie sweep failed: %s", exc)
    scheduler.add_job(
        _run_zombie_sweep, "cron",
        hour=3, minute=30,
        id="zombie_job_sweep",
    )
    n += 1

    # PDF vault integrity check — daily 05:00 UTC.
    def _run_pdf_vault_check():
        try:
            from scripts.pdf_vault_check import check_pdf_vault
            summary = check_pdf_vault(db)
            logger.info("PDF vault check: %s", {k: v for k, v in summary.items() if k != "orphans"})
        except Exception as exc:
            logger.exception("PDF vault check failed: %s", exc)
    scheduler.add_job(
        _run_pdf_vault_check, "cron",
        hour=5, minute=0,
        id="pdf_vault_check",
    )
    n += 1

    scheduler.add_job(heartbeat_tick, "interval", minutes=5, id="heartbeat")
    scheduler.add_job(pool_monitor_tick, "interval", minutes=5, id="pool_monitor")
    n += 2

    # LLM categorization monitor — Mondays 06:00 UTC.
    def _run_llm_monitor():
        try:
            from scripts.llm_categorization_monitor import run_monitor
            summary = run_monitor(db)
            logger.info("LLM categorization monitor: %s", summary)
        except Exception as exc:
            logger.exception("LLM categorization monitor failed: %s", exc)
    scheduler.add_job(
        _run_llm_monitor, "cron",
        day_of_week="mon", hour=6, minute=0,
        id="llm_categorization_monitor",
    )
    n += 1

    # Exclusion rollup coverage — Mondays 06:30 UTC.
    def _run_exclusion_coverage():
        try:
            from scripts.exclusion_coverage_check import check_exclusion_coverage
            summary = check_exclusion_coverage(db)
            logger.info("Exclusion rollup coverage: %s", summary)
        except Exception as exc:
            logger.exception("Exclusion rollup coverage check failed: %s", exc)
    scheduler.add_job(
        _run_exclusion_coverage, "cron",
        day_of_week="mon", hour=6, minute=30,
        id="exclusion_coverage_check",
    )
    n += 1

    # Salary calculator drift detection — Mondays 07:30 UTC.
    # Runs after the daily stats email (07:00) so drift is flagged early.
    def _run_salary_tripwire():
        try:
            from web.services.salary_tripwire import detect_drift
            from utils.tripwires import fire

            events = detect_drift(db)
            if not events:
                logger.info("Salary tripwire: no drift detected")
                return

            # Format events into a readable Slack message
            lines = [f":warning: *Salary calculator drift* ({len(events)} events)"]
            lines.append("")

            # Group events by district for readability
            by_district: dict[str, list] = {}
            for evt in events:
                if evt.district not in by_district:
                    by_district[evt.district] = []
                by_district[evt.district].append(evt)

            for district in sorted(by_district.keys()):
                evts = by_district[district]
                lines.append(f"*{district}*")
                for evt in evts[:3]:  # Show first 3 events per district
                    status = "BELOW" if evt.drift_kind == "below_range" else "ABOVE"
                    lines.append(
                        f"  • {evt.title}: "
                        f"posted ${evt.posted_low:,}–${evt.posted_high:,}, "
                        f"calc ${evt.calc_value:,} ({status} {abs(evt.diff_pct):.1f}%)"
                    )
                if len(evts) > 3:
                    lines.append(f"  … +{len(evts) - 3} more events")
                lines.append("")

            message = "\n".join(lines)
            fired = fire("salary_calc_drift", message, min_interval_s=24 * 3600)
            if fired:
                logger.info("Salary tripwire fired: %d events", len(events))
            else:
                logger.info("Salary tripwire throttled (recent alert exists)")
        except Exception as exc:
            logger.exception("Salary tripwire failed: %s", exc)

    scheduler.add_job(
        _run_salary_tripwire, "cron",
        day_of_week="mon", hour=7, minute=30,
        id="salary_tripwire",
    )
    n += 1

    # Uncertainty cluster flagger — Tuesdays 06:00 UTC.
    def _run_cluster_flagger():
        try:
            from scripts.uncertainty_cluster_flagger import run_flagger
            summary = run_flagger(db)
            logger.info("Uncertainty cluster flagger: %s", summary)
        except Exception as exc:
            logger.exception("Uncertainty cluster flagger failed: %s", exc)
    scheduler.add_job(
        _run_cluster_flagger, "cron",
        day_of_week="tue", hour=6, minute=0,
        id="uncertainty_cluster_flagger",
    )
    n += 1

    # Active board sweeper — Wednesdays 06:00 UTC.
    def _run_board_sweeper():
        try:
            from scripts.active_board_sweeper import run_sweeper
            summary = run_sweeper(db)
            logger.info("Active board sweeper: %s", summary)
        except Exception as exc:
            logger.exception("Active board sweeper failed: %s", exc)
    scheduler.add_job(
        _run_board_sweeper, "cron",
        day_of_week="wed", hour=6, minute=0,
        id="active_board_sweeper",
    )
    n += 1

    # Cross-process heartbeat — used by /api/admin/worker-status.
    # Worker writes its role + timestamp every minute; web reads it.
    def _run_scheduler_heartbeat():
        try:
            db.scheduler_heartbeat_update(role)
        except Exception as exc:
            logger.warning("scheduler_heartbeat update failed: %s", exc)
    scheduler.add_job(
        _run_scheduler_heartbeat, "interval",
        minutes=1, id="scheduler_heartbeat",
    )
    # Fire one immediately so /api/admin/worker-status doesn't show
    # "never seen" for the first minute after boot.
    try:
        _run_scheduler_heartbeat()
    except Exception:  # noqa: BLE001
        pass
    n += 1

    # Baseline the in-process heartbeat before its watcher starts so we
    # don't trip immediately on boot while APScheduler is warming up.
    heartbeat_tick()

    # Startup scrape — lightweight only (quick, no Chromium).
    scheduler.add_job(
        run_scrape,
        "date",
        run_date=datetime.now(timezone.utc) + timedelta(seconds=30),
        kwargs={"lightweight_only": True},
        id="startup_scrape",
    )
    n += 1

    logger.info(
        "Registered %d scheduler jobs (role=%s, scrape_entries=%d).",
        n, role, len(scrape_entries),
    )
    return n
