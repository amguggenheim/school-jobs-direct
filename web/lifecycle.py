"""Background jobs, startup/shutdown, and district seeding.

Extracted from web/app.py. All functions operate on injected dependencies
(db, orchestrator, etc.) stored at module level via `init()`.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from utils.tripwires import fire as _fire_tripwire
from web.services.scrape_orchestrator import ScrapeResult

logger = logging.getLogger("school_jobs_direct")

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)

# ---------------------------------------------------------------------------
# Module-level state — initialized via init()
# ---------------------------------------------------------------------------
_db = None
_scrape_orchestrator = None
_email_service = None
_job_tracker = None

_last_scrape_result: Optional[ScrapeResult] = None
_last_scrape_timestamp: Optional[str] = None
_scrape_lock = threading.Lock()
_scrape_running = False
_scheduler = None

# APScheduler heartbeat. The scheduler writes _LAST_HEARTBEAT_AT every 5 min;
# an independent daemon thread reads it. Two threads so a dead scheduler
# can't silence its own alert.
_LAST_HEARTBEAT_AT: Optional[datetime] = None
_HEARTBEAT_STALE_THRESHOLD = timedelta(minutes=15)
_HEARTBEAT_CHECK_INTERVAL_S = 300


def init(db, scrape_orchestrator, email_service, job_tracker) -> None:
    """Inject dependencies. Called once from web/app.py at import time."""
    global _db, _scrape_orchestrator, _email_service, _job_tracker
    _db = db
    _scrape_orchestrator = scrape_orchestrator
    _email_service = email_service
    _job_tracker = job_tracker


# ---------------------------------------------------------------------------
# Scrape result serialization
# ---------------------------------------------------------------------------

def _scrape_result_to_dict(result: ScrapeResult, timestamp: Optional[str] = None) -> dict:
    """Serialize a ScrapeResult to a JSON-safe dict."""
    return {
        "timestamp": timestamp,
        "total_new_jobs": result.total_new_jobs,
        "excluded_jobs": [list(x) for x in result.excluded_jobs],
        "missing_location_jobs": [list(x) for x in result.missing_location_jobs],
        "zero_job_districts": result.zero_job_districts,
        "district_job_counts": result.district_job_counts,
        "district_scrapers": result.district_scrapers,
        "stale_districts": [list(x) for x in result.stale_districts],
        "auto_disabled_districts": result.auto_disabled_districts,
        "url_updated_districts": [list(x) for x in result.url_updated_districts],
        "prev_counts": result.prev_counts,
        "district_errors": result.district_errors,
        "skipped_districts": result.skipped_districts,
        "silent_exclusion_districts": [list(x) for x in getattr(result, "silent_exclusion_districts", [])],
        "missing_location_districts": [list(x) for x in getattr(result, "missing_location_districts", [])],
    }


def _dict_to_scrape_result(data: dict) -> ScrapeResult:
    """Reconstruct a ScrapeResult from a persisted dict."""
    result = ScrapeResult()
    result.total_new_jobs = data.get("total_new_jobs", 0)
    result.excluded_jobs = [tuple(x) for x in data.get("excluded_jobs", [])]
    result.missing_location_jobs = [tuple(x) for x in data.get("missing_location_jobs", [])]
    result.zero_job_districts = data.get("zero_job_districts", [])
    result.district_job_counts = data.get("district_job_counts", {})
    result.district_scrapers = data.get("district_scrapers", {})
    result.stale_districts = [tuple(x) for x in data.get("stale_districts", [])]
    result.auto_disabled_districts = data.get("auto_disabled_districts", [])
    result.url_updated_districts = [tuple(x) for x in data.get("url_updated_districts", [])]
    result.prev_counts = data.get("prev_counts", {})
    result.district_errors = data.get("district_errors", {})
    result.skipped_districts = data.get("skipped_districts", [])
    result.silent_exclusion_districts = [tuple(x) for x in data.get("silent_exclusion_districts", [])]
    result.missing_location_districts = [tuple(x) for x in data.get("missing_location_districts", [])]
    return result


# ---------------------------------------------------------------------------
# Seed districts from YAML on startup
# ---------------------------------------------------------------------------

def _load_artemis_csv() -> dict[str, dict]:
    """Load colorado_districts.csv into {lowercase_name: {domain, boarddocs_url, ...}}."""
    import csv as _csv
    csv_path = Path(_PROJECT_ROOT) / "data" / "colorado_districts.csv"
    if not csv_path.exists():
        return {}
    result: dict[str, dict] = {}
    with open(csv_path, newline="", encoding="utf-8") as f:
        for row in _csv.DictReader(f):
            name = (row.get("district") or "").strip()
            if not name:
                continue
            result[name.lower()] = {
                "domain": (row.get("domain") or "").strip(),
                "boarddocs_url": (row.get("boarddocs_url") or "").strip(),
                "diligent_url": (row.get("diligent_url") or "").strip(),
                "boardbook_url": (row.get("boardbook_url") or "").strip(),
                "website_url": (row.get("website_url") or "").strip(),
            }
    return result


from config.district_aliases import CSV_TO_YAML_NAME as _CSV_TO_YAML_NAME


def _match_csv_portal(name: str, csv_data: dict[str, dict]) -> dict:
    """Match a YAML district name to CSV portal data. Returns portal dict or empty."""
    nl = name.lower()
    if nl in csv_data:
        return csv_data[nl]
    for csv_lower, yaml_canonical in _CSV_TO_YAML_NAME.items():
        if yaml_canonical == name and csv_lower in csv_data:
            return csv_data[csv_lower]
    return {}


def _infer_portal_type(portal: dict) -> str:
    """Infer board meeting portal type from URLs."""
    if portal.get("boarddocs_url"):
        return "boarddocs"
    if portal.get("diligent_url"):
        return "diligent"
    if portal.get("boardbook_url"):
        return "boardbook"
    return ""


def seed_districts_from_yaml() -> None:
    """Load district_registry.yaml + colorado_districts.csv and upsert into Postgres."""
    from utils.config_loader import load_yaml

    config_dir = Path(_PROJECT_ROOT) / "config"
    registry_path = config_dir / "district_registry.yaml"
    if not registry_path.exists():
        logger.warning("No district_registry.yaml found; skipping seed.")
        return

    registry = load_yaml(str(registry_path))
    all_districts = registry.get("districts", {})

    csv_data = _load_artemis_csv()

    count = 0
    for name, info in all_districts.items():
        is_active = info.get("active", True)

        portal = _match_csv_portal(name, csv_data)

        added = _db.add_district(
            name=name,
            region=info.get("region", ""),
            url=info.get("url", ""),
            scraper=info.get("scraper", "generic_html"),
            notes=info.get("notes", ""),
            city_state=info.get("city_state", ""),
            domain=portal.get("domain", ""),
            boarddocs_url=portal.get("boarddocs_url", ""),
            diligent_url=portal.get("diligent_url", ""),
            boardbook_url=portal.get("boardbook_url", ""),
            website_url=portal.get("website_url", ""),
            portal_type=_infer_portal_type(portal),
        )
        if added:
            count += 1

        _db.set_district_active(name, is_active)

    if count:
        logger.info("Seeded %d new districts from YAML.", count)

    _validate_applitrack_urls(all_districts)


def _validate_applitrack_urls(all_districts: dict) -> None:
    """Warn on AppliTrack districts whose URL doesn't look like an AppliTrack endpoint."""
    _VALID_DOMAINS = {"applitrack.com", "generalasp.com", "phl.applitrack.com"}
    for name, info in all_districts.items():
        if info.get("scraper") != "applitrack":
            continue
        url = info.get("url", "")
        from urllib.parse import urlparse
        parsed = urlparse(url)
        domain = parsed.netloc.lower()
        if not any(domain == d or domain.endswith("." + d) for d in _VALID_DOMAINS):
            logger.warning(
                "MISCONFIGURED: %s has scraper=applitrack but URL '%s' "
                "doesn't point to an AppliTrack domain. Jobs will likely fail.",
                name, url,
            )


# ---------------------------------------------------------------------------
# Background scraper
# ---------------------------------------------------------------------------

def purge_excluded_jobs() -> None:
    """Delete any existing jobs that match current exclusion terms."""
    from utils.config_loader import load_job_titles
    from utils.text_match import _ALLOWLIST

    config_dir = Path(_PROJECT_ROOT) / "config"
    title_patterns = load_job_titles(str(config_dir / "job_titles.txt"))
    exclusions = title_patterns.get("_exclusions", [])

    if not exclusions:
        return

    excl_clauses = []
    params = []
    for term in exclusions:
        excl_clauses.append("LOWER(title) LIKE %s")
        params.append(f"%{term}%")

    allow_clauses = []
    for phrase in _ALLOWLIST:
        allow_clauses.append("LOWER(title) NOT LIKE %s")
        params.append(f"%{phrase}%")

    where = f"({' OR '.join(excl_clauses)})"
    if allow_clauses:
        where += f" AND ({' AND '.join(allow_clauses)})"

    sql = f"DELETE FROM jobs WHERE {where};"

    with _db._cursor() as cur:
        cur.execute(sql, params)
        deleted = cur.rowcount

    if deleted:
        logger.info("Purged %d jobs matching exclusion terms.", deleted)


def run_scrape(heavyweight_only: bool = False, lightweight_only: bool = False) -> None:
    """Execute a scrape cycle. Can be split into lightweight-only or heavyweight-only."""
    global _scrape_running, _last_scrape_result, _last_scrape_timestamp
    with _scrape_lock:
        if _scrape_running:
            logger.info("Scrape already in progress — skipping.")
            return
        _scrape_running = True

    result = None
    try:
        result = _scrape_orchestrator.run_scrape(
            heavyweight_only=heavyweight_only,
            lightweight_only=lightweight_only,
        )
    finally:
        with _scrape_lock:
            _scrape_running = False

    if result is not None:
        # For partial runs (lightweight_only / heavyweight_only), merge into the
        # existing result instead of replacing — otherwise the dashboard only shows
        # districts from the most recent partial run.
        if (lightweight_only or heavyweight_only) and _last_scrape_result is not None:
            prev = _last_scrape_result
            # Districts THIS partial run actually touched (successful + errored).
            # For these, we replace any stale prev data with fresh data. For
            # districts NOT in this run, we keep prev data so the dashboard
            # still shows combined light+heavy coverage.
            this_run = set(result.district_job_counts.keys()) | set(result.district_errors.keys())

            # Merge district-level data: prev for districts not in this run,
            # new data for districts that were scraped
            merged_counts = {k: v for k, v in prev.district_job_counts.items() if k not in this_run}
            merged_counts.update(result.district_job_counts)
            result.district_job_counts = merged_counts

            merged_scrapers = {k: v for k, v in prev.district_scrapers.items() if k not in this_run}
            merged_scrapers.update(result.district_scrapers)
            result.district_scrapers = merged_scrapers

            merged_errors = {k: v for k, v in prev.district_errors.items() if k not in this_run}
            merged_errors.update(result.district_errors)
            result.district_errors = merged_errors

            merged_prev = {k: v for k, v in prev.prev_counts.items() if k not in this_run}
            merged_prev.update(result.prev_counts)
            result.prev_counts = merged_prev

            # Issue lists: drop prev entries for districts touched this run
            # (they had a fresh chance to surface the issue) and keep prev
            # entries for untouched districts. This was previously a blind
            # union, which caused stale exclusions/missing-locs to accumulate
            # forever across partial runs.
            result.excluded_jobs = [
                (t, d, r) for t, d, r in prev.excluded_jobs if d not in this_run
            ] + list(result.excluded_jobs)
            result.missing_location_jobs = [
                (t, d) for t, d in prev.missing_location_jobs if d not in this_run
            ] + list(result.missing_location_jobs)
            result.stale_districts = [
                (n, p, c) for n, p, c in prev.stale_districts if n not in this_run
            ] + list(result.stale_districts)
            result.zero_job_districts = [
                d for d in prev.zero_job_districts if d not in this_run
            ] + list(result.zero_job_districts)
            result.auto_disabled_districts = [
                d for d in prev.auto_disabled_districts if d not in this_run
            ] + list(result.auto_disabled_districts)
            if hasattr(result, "silent_exclusion_districts") and hasattr(prev, "silent_exclusion_districts"):
                result.silent_exclusion_districts = [
                    (n, u, t) for n, u, t in prev.silent_exclusion_districts if n not in this_run
                ] + list(result.silent_exclusion_districts)
            if hasattr(result, "missing_location_districts") and hasattr(prev, "missing_location_districts"):
                result.missing_location_districts = [
                    (n, m, t) for n, m, t in prev.missing_location_districts if n not in this_run
                ] + list(result.missing_location_districts)
            result.total_new_jobs = prev.total_new_jobs + result.total_new_jobs

        _last_scrape_result = result
        _last_scrape_timestamp = datetime.now(timezone.utc).isoformat()
        try:
            _db.save_scrape_summary(_scrape_result_to_dict(result, _last_scrape_timestamp))
        except Exception as exc:
            logger.warning("Failed to persist scrape summary: %s", exc)

    from web.cache import _cache_clear
    _cache_clear()

    if result is not None:
        aged_out_jobs: list[dict] = []
        try:
            aged_out_jobs = _db.get_aged_out_jobs()
        except Exception as exc:
            logger.error("Failed to query aged-out jobs: %s", exc)

        subscribers_snapshot: list[dict] = []
        try:
            subscribers_snapshot = _db.get_all_subscribers()
        except Exception as exc:
            logger.error("Failed to query subscribers for audit: %s", exc)

        try:
            _email_service.send_scrape_audit_email(
                excluded_jobs=result.excluded_jobs,
                missing_location_jobs=result.missing_location_jobs,
                zero_job_districts=result.zero_job_districts,
                district_job_counts=result.district_job_counts,
                stale_districts=result.stale_districts,
                auto_disabled_districts=result.auto_disabled_districts,
                url_updated_districts=result.url_updated_districts,
                district_scrapers=result.district_scrapers,
                prev_counts=result.prev_counts,
                aged_out_jobs=aged_out_jobs,
                subscribers=subscribers_snapshot,
            )
        except Exception as exc:
            logger.error("Failed to send exclusion audit email: %s", exc)

        # Auto-retry districts that errored on this run, 30 minutes from now.
        # Most "Re-scrape" button clicks succeed on the first retry — they're
        # transient timeouts, brief ATS rate-limits, etc. Doing this in-process
        # via APScheduler avoids the user having to manually clear the error
        # board after every flaky run.
        _schedule_auto_retry(result)


def _schedule_auto_retry(result) -> None:
    """Schedule a one-shot retry of any district that errored on this run."""
    errored = list(getattr(result, "district_errors", {}).keys())
    # The scrape_audit / reset endpoint stores synthetic 'error' rows for
    # circuit-broken districts; those have their own self-heal pass and
    # shouldn't be retried here.
    errored = [d for d in errored if not d.startswith("__")]
    if not errored:
        return
    if _scheduler is None:
        return
    retry_at = datetime.now(timezone.utc) + timedelta(minutes=30)

    def _retry():
        for district in errored:
            try:
                logger.info("auto_retry: re-scraping %s after 30m delay", district)
                _scrape_orchestrator.scrape_single(district)
            except Exception as exc:
                logger.warning("auto_retry: %s failed on retry: %s", district, exc)

    try:
        _scheduler.add_job(
            _retry,
            "date",
            run_date=retry_at,
            id=f"auto_retry_{retry_at.timestamp():.0f}",
            replace_existing=False,
        )
        logger.info(
            "auto_retry: scheduled retry of %d errored district(s) at %s: %s",
            len(errored), retry_at.isoformat(), ", ".join(errored[:5]) + ("…" if len(errored) > 5 else ""),
        )
    except Exception as exc:
        logger.warning("auto_retry: failed to schedule retry: %s", exc)


def auto_repair_probe() -> None:
    """Daily probe of NEEDS_REPAIR districts."""
    try:
        repair_list = _db.get_districts_needing_repair()
    except Exception as exc:
        logger.warning("auto_repair_probe: failed to query repair list: %s", exc)
        return

    if not repair_list:
        return

    logger.info("auto_repair_probe: probing %d broken districts: %s",
                len(repair_list), ", ".join(repair_list))

    for district_name in repair_list:
        try:
            result = _scrape_orchestrator.scrape_single(district_name)
            jobs = result.district_job_counts.get(district_name, 0)
            error = result.district_errors.get(district_name, "")

            if jobs > 0 and not error:
                _db.set_district_needs_repair(district_name, False)
                _db.set_district_active(district_name, True)
                logger.info("auto_repair_probe: %s recovered (%d jobs) — cleared NEEDS_REPAIR",
                            district_name, jobs)
            else:
                logger.info("auto_repair_probe: %s still broken (jobs=%d, error=%s)",
                            district_name, jobs, error[:80] if error else "none")
        except Exception as exc:
            logger.warning("auto_repair_probe: %s probe failed: %s", district_name, exc)


# ---------------------------------------------------------------------------
# Startup / shutdown
# ---------------------------------------------------------------------------

from web.services.email_cron import send_subscriber_emails, send_daily_stats_email, _send_personal_slack_alerts  # noqa: E402


def _restore_scrape_state() -> None:
    """Restore last scrape result from DB so admin dashboard isn't blank after restart."""
    global _last_scrape_result, _last_scrape_timestamp
    try:
        saved = _db.load_scrape_summary()
        if saved:
            _last_scrape_result = _dict_to_scrape_result(saved)
            _last_scrape_timestamp = saved.get("timestamp")
            logger.info("Restored scrape summary from DB (timestamp: %s)", _last_scrape_timestamp)
    except Exception as exc:
        logger.warning("Could not restore scrape summary from DB: %s", exc)


def _cleanup_database() -> None:
    """Run startup DB maintenance: clean titles, purge exclusions/old records."""
    try:
        with _db._cursor() as cur:
            cur.execute(
                "UPDATE jobs SET title = regexp_replace(title, E'\\'\\);\\s*document\\.write\\(\\'', ' ', 'gi') "
                "WHERE title LIKE '%document.write%';"
            )
            cur.execute(
                "UPDATE jobs SET title = regexp_replace(title, E'\\s{2,}', ' ', 'g') "
                "WHERE title LIKE '%  %';"
            )
            cleaned = cur.rowcount
            if cleaned:
                logger.info("Cleaned %d corrupted job titles.", cleaned)
    except Exception as exc:
        logger.error("Failed to clean corrupted titles: %s", exc)

    try:
        purge_excluded_jobs()
    except Exception as exc:
        logger.error("Failed to purge excluded jobs: %s", exc)

    try:
        deleted = _db.purge_old_records(days=90)
        if deleted:
            logger.info("Purged %d jobs older than 90 days.", deleted)
    except Exception as exc:
        logger.error("Failed to purge old records: %s", exc)

    try:
        purged = _job_tracker.purge_old(48)
        if purged:
            logger.info("Purged %d old job tracking records.", purged)
    except Exception as exc:
        logger.error("Failed to purge job tracking: %s", exc)


def _resume_background_tasks() -> None:
    """Resume interrupted background tasks (extractions, Artemis runs) after deploy."""
    try:
        import web.app as _self_module
        from web.services.task_resumption import resume_interrupted_tasks
        resumed = resume_interrupted_tasks(_self_module)
        if resumed:
            logger.info("Resumed %d interrupted background tasks.", resumed)
    except Exception as exc:
        logger.warning("Task resumption failed (non-fatal): %s", exc)


def _heartbeat_tick() -> None:
    """Write the current UTC time to the shared heartbeat slot."""
    global _LAST_HEARTBEAT_AT
    _LAST_HEARTBEAT_AT = datetime.now(timezone.utc)


def _pool_monitor_tick() -> None:
    """Fire a tripwire if DB pool usage crosses the 80% saturation line."""
    try:
        stats = _db.pool_stats()
    except Exception as exc:
        logger.warning("pool_monitor_tick: pool_stats() failed: %s", exc)
        return

    if stats.get("status") != "ok":
        return

    used = stats.get("used", 0)
    max_ = stats.get("max", 0)
    if not max_:
        return

    if used >= max_ * 0.8:
        pct = used / max_
        _fire_tripwire(
            "db_pool_high",
            f"DB pool at {used}/{max_} ({pct:.0%}) — risk of exhaustion",
        )


def _start_heartbeat_watcher() -> None:
    """Spawn a daemon thread that alerts if APScheduler stops ticking."""
    def _watch() -> None:
        while True:
            time.sleep(_HEARTBEAT_CHECK_INTERVAL_S)
            last = _LAST_HEARTBEAT_AT
            if last is None:
                continue
            delta = datetime.now(timezone.utc) - last
            if delta > _HEARTBEAT_STALE_THRESHOLD:
                _fire_tripwire(
                    "scheduler_silent",
                    f"APScheduler heartbeat stale for {int(delta.total_seconds())}s "
                    "— scheduled jobs may be dead",
                )

    t = threading.Thread(target=_watch, name="heartbeat-watcher", daemon=True)
    t.start()


def _configure_scheduler() -> None:
    """Set up APScheduler with scrape cron, email cron, and maintenance jobs."""
    from apscheduler.schedulers.background import BackgroundScheduler

    global _scheduler
    scrape_times_raw = os.environ.get("SCRAPE_TIMES", "") or os.environ.get("SCRAPE_TIME", "08:00")
    scrape_entries = [t.strip() for t in scrape_times_raw.split(",") if t.strip()]
    if not scrape_entries:
        scrape_entries = ["08:00"]

    _scheduler = BackgroundScheduler()
    scheduler = _scheduler
    # Schedule lightweight (HTTP) scrapers at configured times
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
        logger.info("Scheduled lightweight scrape at %02d:%02d UTC.", hour, minute)

    # Schedule heavyweight (Playwright) scrapers offset by 2 hours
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
        logger.info("Scheduled heavyweight scrape at %02d:%02d UTC.", hw_hour, minute)

    # Brevo suppression sync — daily at 04:30 UTC, before the 07:00
    # admin stats email so reach numbers reflect any newly-suppressed
    # bounces/unsubscribes/spam complaints. No-op if BREVO_API_KEY unset.
    def _run_brevo_suppression_sync():
        try:
            from scripts.brevo_suppression_sync import sync_suppressions
            sync_suppressions(_db)
        except Exception as exc:
            logger.error("brevo_suppression_sync failed: %s", exc)
    scheduler.add_job(
        _run_brevo_suppression_sync, "cron",
        hour=4, minute=30, id="brevo_suppression_sync",
    )

    scheduler.add_job(send_daily_stats_email, "cron", hour=7, minute=0, id="daily_stats")
    scheduler.add_job(send_subscriber_emails, "cron", hour=8, minute=30, id="daily_subscriber_emails")
    # Personal Slack job alerts: 8 AM + 4 PM Mountain = 14:00 + 22:00 UTC
    scheduler.add_job(_send_personal_slack_alerts, "cron", hour=14, minute=0, id="slack_alerts_morning")
    scheduler.add_job(_send_personal_slack_alerts, "cron", hour=22, minute=0, id="slack_alerts_afternoon")
    scheduler.add_job(_job_tracker.purge_old, "interval", hours=6, args=[48], id="purge_job_tracking")
    scheduler.add_job(auto_repair_probe, "cron", hour=3, minute=0, id="auto_repair_probe")

    # Wayback work can be paused entirely with WAYBACK_DISABLED=true on
    # Render — useful when the single-worker instance is OOM-cycling and
    # the wayback drain + stager + progress report are pulling memory
    # away from web requests. Skipping all three add_job calls keeps the
    # scheduler clean (no job to disable later).
    _wayback_disabled = os.environ.get("WAYBACK_DISABLED", "").lower() in ("true", "1", "yes")
    if _wayback_disabled:
        logger.warning(
            "WAYBACK_DISABLED env var set — skipping wayback_queue_drain, "
            "wayback_stager, and wayback_progress_report APScheduler jobs."
        )

    # Wayback queue drain (Tier 2, 2026-05-01) — every 5 min, claim up
    # to 8 jobs from the wayback_queue and run their CDX fetches. Self-
    # perpetuating so the user doesn't need to keep their laptop open
    # to poll the /drain endpoint. 8-jobs-per-tick keeps each invocation
    # under ~10 min so we don't starve other APScheduler jobs.
    def _run_wayback_queue_drain():
        try:
            # Light sweep first: release abandoned in-progress + cooldown.
            # 60-min throttle cooldown — empirically Wayback clears
            # residential IPs in ~30-60 min, not the conservative 4 hr.
            try:
                _db.reclaim_abandoned_wayback_jobs(stale_hours=1)
                _db.requeue_throttled_jobs(cooldown_minutes=60)
            except Exception:
                pass
            # Process up to 3 jobs per tick. Lowered from 8 after the
            # 2026-05-01 incident: Render IP got 403'd in batch when
            # we ran 8 jobs / 5 min × 12 = 96/hr. Wayback's threshold
            # for anon CDX is closer to 15-20/hr per IP. 3 jobs / 10 min
            # = 18/hr stays under that.
            from scripts.wayback_worker import run as _worker_run
            _worker_run(max_jobs=3, continuous=False)
        except Exception as exc:
            logger.exception("wayback_queue_drain tick failed: %s", exc)
    if not _wayback_disabled:
        scheduler.add_job(
            _run_wayback_queue_drain, "interval",
            minutes=10,        # was 5 — politer cadence
            id="wayback_queue_drain",
            max_instances=1,   # never two ticks running concurrently
            coalesce=True,     # if a tick is missed, only run one
        )

    # Wayback → wizard staging (Tier 2, 2026-05-01) — runs every 15 min,
    # picks up to 2 high-confidence CO candidates from wayback_queue and
    # auto-stages them: download → content-verify → Gemini extract →
    # wizard import (status='staged', not active). Closes the loop so
    # the drain isn't just data sitting in candidates_json — it lands
    # in the admin's review queue. 2-per-tick keeps Gemini cost bounded
    # and doesn't starve other APScheduler jobs.
    def _run_wayback_stager():
        try:
            from scripts.wayback_stager import stage_next
            results = stage_next(_db, max_pdfs=2)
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

    # Hourly progress report → Slack (Tier 2, 2026-05-01).
    # While the queue is grinding overnight, post a single summary every
    # hour with: queue state, top hits in the last hour, staged this hour,
    # cumulative staged. Sized to fit one Slack message and not produce
    # noise when there's no progress.
    def _run_wayback_progress_report():
        try:
            from utils.slack import notify
            with _db._cursor() as cur:
                # Queue status snapshot
                cur.execute(
                    "SELECT status, COUNT(*) FROM wayback_queue GROUP BY status"
                )
                status_counts = {r[0]: int(r[1]) for r in cur.fetchall()}
                # Hits in last 60 min — district + year + count
                cur.execute(
                    """SELECT district, target_year, candidate_count
                         FROM wayback_queue
                        WHERE status='done' AND completed_at > NOW() - INTERVAL '60 minutes'
                          AND candidate_count > 0
                        ORDER BY candidate_count DESC LIMIT 5"""
                )
                top_recent = cur.fetchall()
                # Staged in last 60 min
                cur.execute(
                    """SELECT district, target_year, staging_result
                         FROM wayback_queue
                        WHERE staged_at > NOW() - INTERVAL '60 minutes'
                          AND staging_result LIKE 'staged:%'
                        ORDER BY staged_at DESC"""
                )
                staged_recent = cur.fetchall()
                # Cumulative staged
                cur.execute(
                    "SELECT COUNT(*) FROM wayback_queue WHERE staging_result LIKE 'staged:%'"
                )
                staged_total = int(cur.fetchone()[0])

            lines = [":hourglass: *Wayback drain progress*"]
            queue_str = "  ".join(
                f"{k}={v}"
                for k, v in sorted(status_counts.items())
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

            # Skip the report when the queue is fully drained AND no recent
            # activity — avoids hourly empty pings forever.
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

    # Zombie job sweep — daily at 03:30 UTC. Marks jobs is_active=FALSE
    # when their effective posted date is older than 90 days, regardless
    # of whether scrapers still see them. Without this, a posting a
    # district forgot to take down (or one stuck behind a circuit-broken
    # scraper) would stay on the public board forever as a "posted 18
    # months ago" zombie.
    #
    # Two-tier alert:
    #   recent ≥ 25  → likely posted_date parser regression (we scraped a
    #                  job within 14 days and the sweep killed it). Page
    #                  loudly because this points at a code bug.
    #   total ≥ 250  → unusually large legitimate cleanup. Quieter alert,
    #                  for visibility only. The 121-deactivation event on
    #                  2026-04-29 was a one-time consequence of the
    #                  relative-date parser fix landing — once those
    #                  newly-parseable old strings flushed out the steady
    #                  state should be far below 250/day.
    def _run_zombie_sweep():
        try:
            result = _db.deactivate_zombie_jobs(days=90)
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

    # PDF vault integrity check — daily at 05:00 UTC, after the overnight
    # scrapes / zombie sweep and before the 07:00 daily stats email. Walks
    # every salary_history.pdf_key and salary_rules.cba_pdf_key, confirms
    # the blob still exists in R2 (or the legacy BYTEA fallback), and
    # Slacks if any references are orphaned. Catches deleted R2 objects
    # and corrupted/empty BYTEA rows before an admin clicks the link.
    def _run_pdf_vault_check():
        try:
            from scripts.pdf_vault_check import check_pdf_vault
            summary = check_pdf_vault(_db)
            logger.info("PDF vault check: %s", {k: v for k, v in summary.items() if k != "orphans"})
        except Exception as exc:
            logger.exception("PDF vault check failed: %s", exc)
    scheduler.add_job(
        _run_pdf_vault_check, "cron",
        hour=5, minute=0,
        id="pdf_vault_check",
    )

    scheduler.add_job(_heartbeat_tick, "interval", minutes=5, id="heartbeat")
    scheduler.add_job(_pool_monitor_tick, "interval", minutes=5, id="pool_monitor")

    # LLM categorization monitor — weekly QA pass on cached decisions.
    # Mondays 06:00 UTC (Sunday 23:00 / 00:00 Mountain). One Gemini call,
    # ~75 sampled titles, mismatches surface in /admin/review-queue.
    def _run_llm_monitor():
        try:
            from scripts.llm_categorization_monitor import run_monitor
            summary = run_monitor(_db)
            logger.info("LLM categorization monitor: %s", summary)
        except Exception as exc:
            logger.exception("LLM categorization monitor failed: %s", exc)
    scheduler.add_job(
        _run_llm_monitor, "cron",
        day_of_week="mon", hour=6, minute=0,
        id="llm_categorization_monitor",
    )

    # Exclusion rollup coverage — weekly check that recently excluded
    # jobs still map to named rollup buckets. Slacks an alert when
    # coverage drops below 85% on a sample of >= 50 titles. Mondays
    # 06:30 UTC, right after the LLM monitor.
    def _run_exclusion_coverage():
        try:
            from scripts.exclusion_coverage_check import check_exclusion_coverage
            summary = check_exclusion_coverage(_db)
            logger.info("Exclusion rollup coverage: %s", summary)
        except Exception as exc:
            logger.exception("Exclusion rollup coverage check failed: %s", exc)
    scheduler.add_job(
        _run_exclusion_coverage, "cron",
        day_of_week="mon", hour=6, minute=30,
        id="exclusion_coverage_check",
    )

    # Uncertainty cluster flagger — weekly identification of systematic
    # confusion patterns (signatures that the system is repeatedly
    # uncertain about). Tuesdays 06:00 UTC, complements the Monday LLM
    # monitor by surfacing structural rather than per-row issues.
    def _run_cluster_flagger():
        try:
            from scripts.uncertainty_cluster_flagger import run_flagger
            summary = run_flagger(_db)
            logger.info("Uncertainty cluster flagger: %s", summary)
        except Exception as exc:
            logger.exception("Uncertainty cluster flagger failed: %s", exc)
    scheduler.add_job(
        _run_cluster_flagger, "cron",
        day_of_week="tue", hour=6, minute=0,
        id="uncertainty_cluster_flagger",
    )

    # Active board sweeper — weekly Gemini pass over every active job to
    # spot anything currently on the public board that shouldn't be there
    # (or is in the wrong category). Wednesdays 06:00 UTC, ~$1-2/year.
    def _run_board_sweeper():
        try:
            from scripts.active_board_sweeper import run_sweeper
            summary = run_sweeper(_db)
            logger.info("Active board sweeper: %s", summary)
        except Exception as exc:
            logger.exception("Active board sweeper failed: %s", exc)
    scheduler.add_job(
        _run_board_sweeper, "cron",
        day_of_week="wed", hour=6, minute=0,
        id="active_board_sweeper",
    )

    # Baseline the heartbeat before the watcher thread starts so it doesn't
    # trip immediately on boot while APScheduler is warming up.
    _heartbeat_tick()

    # Startup scrape — lightweight only (quick, no Chromium)
    scheduler.add_job(
        run_scrape,
        "date",
        run_date=datetime.now(timezone.utc) + timedelta(seconds=30),
        kwargs={"lightweight_only": True},
        id="startup_scrape",
    )
    scheduler.start()
    _start_heartbeat_watcher()
    logger.info(
        "Background scraper scheduled: %d daily lightweight + %d daily heavyweight runs.",
        len(scrape_entries), len(scrape_entries),
        len(scrape_entries),
    )


async def startup_event() -> None:
    """Seed districts, clean DB, resume tasks, and start the background scraper."""
    try:
        seed_districts_from_yaml()
    except Exception as exc:
        logger.error("Failed to seed districts: %s", exc)

    _restore_scrape_state()
    _cleanup_database()
    _resume_background_tasks()

    if os.environ.get("RUN_SCRAPER", "").lower() != "true":
        logger.info("RUN_SCRAPER is not enabled; background scraper will not run.")
        return

    _configure_scheduler()


async def shutdown_event() -> None:
    """Gracefully shutdown the background scraper."""
    global _scheduler
    if _scheduler:
        logger.info("Shutting down background scraper...")
        _scheduler.shutdown(wait=False)
        logger.info("Background scraper stopped.")
