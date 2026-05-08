"""Scheduled email jobs — subscriber alerts and daily stats.

Extracted from web/app.py — no logic changes, just moved to its own module.

Functions:
  send_subscriber_emails()  — daily subscriber alert emails (08:30 UTC)
  send_daily_stats_email()  — daily admin stats digest (07:00 UTC)
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from utils.sender import send_email as _brevo_send

logger = logging.getLogger("school_jobs_direct")


def _get_app():
    """Late import to avoid circular dependency. Returns web.app module."""
    import web.app as _app
    return _app


def send_subscriber_emails() -> None:
    """Send email notifications to active subscribers with matching jobs.

    Always records one row in `email_send_runs` per invocation — this is the
    signal the dead-man's switch reads to detect a silently-broken cron.
    """
    app = _get_app()
    started_at = datetime.now(timezone.utc)
    subscribers_total = 0
    sent = 0
    failed = 0
    error_message = ""

    try:
        try:
            subscribers = app.db.get_active_subscribers()
        except Exception as exc:
            error_message = f"get_active_subscribers failed: {exc}"
            logger.error("Could not load subscribers: %s", exc)
            return

        if not subscribers:
            logger.info("No active subscribers to notify.")
            return

        # Suppress alerts for the admin's own email — they read everything via
        # Slack already and don't want a duplicate inbox copy. Case-insensitive
        # because Brevo and signup forms normalize differently.
        admin_email = (os.environ.get("ADMIN_EMAIL") or "").strip().lower()
        if admin_email:
            before = len(subscribers)
            subscribers = [s for s in subscribers
                           if (s.get("email") or "").strip().lower() != admin_email]
            suppressed = before - len(subscribers)
            if suppressed:
                logger.info("Suppressed %d ADMIN_EMAIL subscriber(s) from daily blast.", suppressed)

        subscribers_total = len(subscribers)

        # Pre-fetch CO district names so "All Districts" subscribers get CO-only jobs
        from web.routes.jobs import _CO_REGIONS
        all_districts = app.db.get_districts(active_only=True)
        co_names = [d["name"] for d in all_districts if d.get("region", "") in _CO_REGIONS]

        for sub in subscribers:
            try:
                # Scope to Colorado districts when subscriber selected "All Districts"
                if not sub.get("districts"):
                    sub = dict(sub)
                    sub["districts"] = co_names
                matching_jobs = app.db.get_jobs_for_subscriber(sub)

                if not matching_jobs:
                    continue

                email_addr = sub["email"]
                token = sub.get("unsubscribe_token", "")
                unsub_link = f"{app.BASE_URL}/api/unsubscribe?email={quote(email_addr)}&token={quote(token)}"

                html_body = app._build_email_html(
                    title="Your Job Listings",
                    intro="Here are today's job listings matching your alert.",
                    jobs=matching_jobs,
                    unsub_link=unsub_link,
                )

                subject = f"OneBoard \u2014 {len(matching_jobs)} new job listings"
                if _brevo_send(email_addr, subject, html_body):
                    sent += 1
                    logger.info("Sent notification email to %s (%d jobs).", email_addr, len(matching_jobs))
                else:
                    failed += 1
            except Exception as exc:
                failed += 1
                logger.error("Failed to send email to %s: %s", sub.get("email"), exc)
    finally:
        try:
            app.db.record_email_send_run(
                job_name="subscriber_alerts",
                run_started_at=started_at,
                run_finished_at=datetime.now(timezone.utc),
                subscribers_total=subscribers_total,
                emails_sent=sent,
                emails_failed=failed,
                error_message=error_message,
            )
        except Exception as record_exc:
            # Never let telemetry failure mask the actual job result.
            logger.error("Failed to record email_send_run: %s", record_exc)



def _send_personal_slack_alerts() -> None:
    """Slack-only job alerts: ELA + ELD/multilingual roles in Denver Metro.

    Runs after subscriber emails. Hardcoded to a couple of personal hunts
    (originally Aaron's admin search; now scoped to ELA/ELD since that
    role landed). Not a subscriber-facing feature.

    Pulls secondary + elementary because ELD specialists span both bands.
    Charter-network postings sometimes flow through their authorizer's
    Frontline (DPS, Aurora) so this surfaces them even before non-PERA
    charters are wired in as their own districts.
    """
    try:
        from utils.slack import notify as _slack
        if not os.environ.get("SLACK_WEBHOOK_URL"):
            return

        app = _get_app()
        db = app.db

        # Get Denver Metro district names
        all_districts = db.get_districts(active_only=True)
        metro_districts = [d["name"] for d in all_districts if d.get("region") == "Denver Metro"]
        if not metro_districts:
            return

        # Find jobs from the last 5 days (shorter window keeps each Slack
        # message scannable; longer histories produced wall-of-text alerts).
        cutoff = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()

        # Combined search: ELA + ELD/multilingual terms across secondary +
        # elementary. Dedup by job_id since one role can match several
        # search terms (e.g. "ELD English Teacher"). Falls back to
        # (title, url) tuple when job_id missing so test fixtures and
        # legacy rows still dedup correctly.
        ela_jobs: list = []
        seen_ids: set = set()
        for term in ["english", "language arts", "ela", "literacy",
                     "eld", "esl", "tesol", "multilingual",
                     "english language", "english learner"]:
            extra = db.get_all_jobs(
                categories=["secondary", "elementary"],
                search=term,
                region_districts=metro_districts,
                since=cutoff,
            )
            for j in extra:
                jid = (j.get("job_id") or j.get("id")
                       or (j.get("title"), j.get("url")))
                if jid in seen_ids:
                    continue
                seen_ids.add(jid)
                ela_jobs.append(j)

        logger.info(
            "Personal Slack alert query: %d ELA/ELD jobs (5d, Denver Metro).",
            len(ela_jobs),
        )

        if not ela_jobs:
            return

        from utils.dates import normalize_posted_date, parse_posted_date
        _EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

        def _fmt_job(j):
            title = j.get("title", "?")
            dist = j.get("district", "?")
            url = j.get("url", "")
            posted = normalize_posted_date(
                j.get("posted_date") or j.get("first_seen") or ""
            )
            if posted:
                return f"  • <{url}|{title}> — {dist} ({posted})"
            return f"  • <{url}|{title}> — {dist}"

        def _sort_key(j):
            raw = j.get("posted_date") or j.get("first_seen") or ""
            return parse_posted_date(raw) or _EPOCH

        # Slack truncates a single `text` payload around 4000 chars. Send each
        # category as one-or-more paginated messages (CHUNK rows per message)
        # so nothing gets dropped even when categories exceed the single-post
        # size limit.
        CHUNK = 15

        def _send_section(label: str, jobs: list, emoji: str) -> None:
            if not jobs:
                return
            jobs_sorted = sorted(jobs, key=_sort_key, reverse=True)
            total = len(jobs_sorted)
            pages = (total + CHUNK - 1) // CHUNK
            for page_idx in range(pages):
                chunk = jobs_sorted[page_idx * CHUNK:(page_idx + 1) * CHUNK]
                if pages > 1:
                    header = f"{emoji} *{label} ({total}) — Denver Metro 5d — pt {page_idx + 1}/{pages}*"
                else:
                    header = f"{emoji} *{label} ({total}) — Denver Metro 5d*"
                lines = [header] + [_fmt_job(j) for j in chunk]
                _slack("\n".join(lines))

        _send_section("ELA / ELD", ela_jobs, ":books:")
    except Exception as exc:
        # Alert on its own failure — a silent job alert is indistinguishable from
        # "no matching jobs today", which is exactly the signal loss we're
        # trying to prevent.
        from utils.tripwires import fire as _tripwire_fire
        _tripwire_fire(
            "personal_slack_alert_failed",
            f"Personal Slack job alert crashed: {exc!r}",
            min_interval_s=3600,
        )


# Hardcoded recipient — same shape as _send_personal_slack_alerts (one
# person's hunt, not a subscriber feature). When this expands beyond a
# single recipient it should move into a proper subscriber row with
# preferences in the DB.
_CARLA_RECIPIENT = "carla1139@gmail.com"
_CARLA_FIRST_NAME = "Carla"
_CHARTER_DISTRICTS = [
    "DSST Public Schools",
    "KIPP Colorado",
    "Rocky Mountain Prep",
]
_CHARTER_ELA_TERMS = [
    "english", "language arts", "ela", "literacy", "eld", "esl",
    "tesol", "multilingual", "english language", "english learner",
]


def _send_carla_charter_alert() -> None:
    """Daily email to Carla — ELA/ELD postings at the three non-PERA
    Denver charter networks (DSST, KIPP Colorado, Rocky Mountain Prep).

    Pulls from the DB (populated by the 04:00/20:00 UTC scrape), filters
    to last 14 days + ELA/ELD search terms across secondary + elementary
    categories, groups by district, renders the bespoke charter-alert
    template, sends via Brevo.

    Skips the send when 0 ELA/ELD postings turn up — a daily empty email
    would just be noise. Tripwires on its own failure so a silent crash
    looks different from a quiet day.
    """
    try:
        if not os.environ.get("BREVO_API_KEY"):
            logger.info("Carla charter alert: BREVO_API_KEY missing, skipping.")
            return

        from web.services.charter_alert_email import build_charter_alert_html
        from utils.dates import normalize_posted_date, parse_posted_date

        app = _get_app()
        db = app.db

        cutoff = (datetime.now(timezone.utc) - timedelta(days=14)).isoformat()
        per_district: dict[str, list[dict]] = {d: [] for d in _CHARTER_DISTRICTS}
        seen: set = set()

        for term in _CHARTER_ELA_TERMS:
            rows = db.get_all_jobs(
                categories=["secondary", "elementary"],
                search=term,
                region_districts=_CHARTER_DISTRICTS,
                since=cutoff,
            )
            for j in rows:
                jid = j.get("job_id") or j.get("id") or (
                    j.get("title"), j.get("url"),
                )
                if jid in seen:
                    continue
                seen.add(jid)
                d = j.get("district")
                if d in per_district:
                    per_district[d].append(j)

        _EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

        def _row_date(j: dict):
            raw = j.get("posted_date") or j.get("first_seen") or ""
            return parse_posted_date(raw) or _EPOCH

        # Newest-first within each district section
        for d in per_district:
            per_district[d].sort(key=_row_date, reverse=True)

        districts: list[tuple[str, list[dict]]] = []
        total = 0
        for name in _CHARTER_DISTRICTS:
            jobs_fmt = []
            for j in per_district[name]:
                norm = normalize_posted_date(
                    j.get("posted_date") or j.get("first_seen") or ""
                )
                disp = ""
                if norm and len(norm) >= 10:
                    try:
                        dt = datetime.strptime(norm[:10], "%Y-%m-%d")
                        disp = dt.strftime("%b %-d, %Y")
                    except Exception:
                        disp = norm
                jobs_fmt.append({
                    "title": j.get("title", ""),
                    "url": j.get("url", "#"),
                    "location": j.get("location", "") or "",
                    "posted_date": disp,
                })
            districts.append((name, jobs_fmt))
            total += len(jobs_fmt)

        if total == 0:
            logger.info(
                "Carla charter alert: 0 ELA/ELD jobs across the 3 networks — "
                "skipping daily send."
            )
            return

        html = build_charter_alert_html(
            recipient_first_name=_CARLA_FIRST_NAME,
            districts=districts,
            unsub_link=(
                "mailto:aaron.guggenheim@gmail.com"
                "?subject=Stop%20charter%20alerts"
            ),
        )
        subject = (
            f"OneBoard — {total} ELA/ELD postings at non-PERA Denver charters"
        )
        if _brevo_send(_CARLA_RECIPIENT, subject, html):
            logger.info(
                "Carla charter alert sent to %s (%d jobs across %d districts).",
                _CARLA_RECIPIENT, total, len(districts),
            )
        else:
            logger.error(
                "Carla charter alert: Brevo refused send to %s.",
                _CARLA_RECIPIENT,
            )
    except Exception as exc:
        from utils.tripwires import fire as _tripwire_fire
        _tripwire_fire(
            "carla_charter_alert_failed",
            f"Carla charter alert crashed: {exc!r}",
            min_interval_s=3600,
        )


def send_daily_stats_email() -> None:
    """Post a daily summary to Slack with key metrics.

    Name kept for scheduler compatibility — admin pulse now goes to Slack
    instead of Brevo. Subscriber alerts still email via Brevo (separate path).
    """
    app = _get_app()

    try:
        db = app.db
        ninety_days_ago = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
        one_week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        one_day_ago = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()

        total_jobs = db.count_jobs_since(ninety_days_ago)
        new_this_week = db.count_jobs_since(one_week_ago)
        new_today = db.count_jobs_since(one_day_ago)
        total_districts = db.count_active_districts()
        total_subscribers = db.count_subscribers()

        # Analytics stats
        analytics = db.get_pageview_stats(days=30)
        total_pageviews = analytics.get('total_pageviews', 0)
        unique_visitors = analytics.get('unique_visitors', 0)

        # New signups in last 24 hours
        with db._cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM subscribers WHERE created_at >= NOW() - INTERVAL '1 day'"
            )
            new_signups_today = cur.fetchone()[0]

        # ── Silent-issue monitors (catch failures that don't fire other alerts) ──
        silent_issues_rows = ""

        # Monitor 1: Cron death — last successful scrape older than 36h
        last_ts_str = getattr(app, "_last_scrape_timestamp", None)
        if last_ts_str:
            try:
                last_ts = datetime.fromisoformat(last_ts_str.replace("Z", "+00:00"))
                hours_since = (datetime.now(timezone.utc) - last_ts).total_seconds() / 3600
                if hours_since > 36:
                    silent_issues_rows += (
                        f"<tr><td style='padding:6px 10px;border-bottom:1px solid #eee;font-weight:600;color:#c53030;'>Scrape cron stale</td>"
                        f"<td style='padding:6px 10px;border-bottom:1px solid #eee;color:#c53030;'>Last scrape {hours_since:.0f}h ago — APScheduler may have died</td></tr>"
                    )
            except Exception as exc:
                logger.warning("Could not parse last_scrape_timestamp: %s", exc)
        else:
            silent_issues_rows += (
                f"<tr><td style='padding:6px 10px;border-bottom:1px solid #eee;font-weight:600;color:#c53030;'>Scrape cron stale</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #eee;color:#c53030;'>No scrape has run since server start</td></tr>"
            )

        # Monitor 2: Zombie circuit-breaker districts (stuck >30 days)
        try:
            zombies = db.get_zombie_repair_districts(stuck_days=30)
        except Exception as exc:
            logger.warning("Zombie repair check failed: %s", exc)
            zombies = []
        for z in zombies:
            silent_issues_rows += (
                f"<tr><td style='padding:6px 10px;border-bottom:1px solid #eee;font-weight:600;color:#c53030;'>{z['name']}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #eee;color:#6b5c4d;'>Stuck in needs_repair since {(z['diagnosed_at'] or '?')[:10]} — manual intervention needed</td></tr>"
            )

        # Monitor 3: Email delivery failures in the last 24h window
        try:
            from utils.sender import get_send_stats
            send_stats = get_send_stats()
        except Exception:
            send_stats = {"failed": 0, "last_failure_reason": "", "sent": 0}
        if send_stats.get("failed", 0) > 0:
            silent_issues_rows += (
                f"<tr><td style='padding:6px 10px;border-bottom:1px solid #eee;font-weight:600;color:#c53030;'>Email delivery</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #eee;color:#c53030;'>"
                f"{send_stats['failed']} failed / {send_stats['sent']} sent. "
                f"Last: {send_stats.get('last_failure_reason', '')[:120]}</td></tr>"
            )

        # Monitor 4.5: Gemini daily cap usage (not technically silent but useful signal)
        try:
            from web.services.gemini_categorizer import get_usage_stats
            gem = get_usage_stats()
            # Only surface if we hit >50% of daily cap (early warning)
            if gem.get("count", 0) > gem.get("daily_cap", 5000) * 0.5:
                silent_issues_rows += (
                    f"<tr><td style='padding:6px 10px;border-bottom:1px solid #eee;font-weight:600;color:#b7791f;'>Gemini usage</td>"
                    f"<td style='padding:6px 10px;border-bottom:1px solid #eee;color:#6b5c4d;'>"
                    f"{gem['count']}/{gem['daily_cap']} titles today — approaching cap</td></tr>"
                )
        except Exception:
            pass

        # Monitor 4: Near-duplicate active jobs (likely same job indexed twice)
        try:
            dupes = db.find_near_duplicate_jobs(similarity_threshold=0.92)
        except Exception as exc:
            logger.warning("Near-duplicate check failed: %s", exc)
            dupes = []
        if dupes:
            # Summarize by district rather than listing each pair
            by_district = {}
            for d in dupes:
                by_district[d["district"]] = by_district.get(d["district"], 0) + 1
            dup_summary = ", ".join(f"{k} ({v})" for k, v in sorted(by_district.items(), key=lambda x: -x[1])[:5])
            silent_issues_rows += (
                f"<tr><td style='padding:6px 10px;border-bottom:1px solid #eee;font-weight:600;color:#b7791f;'>Near-duplicate jobs</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #eee;color:#6b5c4d;'>"
                f"{len(dupes)} pairs found (&geq;92% similar). Top: {dup_summary}</td></tr>"
            )

        silent_issues_section = ""
        if silent_issues_rows:
            silent_issues_section = (
                f"<h3 style='color:#c53030;margin-top:20px;'>🔕 Silent Issues</h3>"
                f"<p style='color:#666;font-size:13px;margin:4px 0 10px;'>Failures that don't fire other alerts.</p>"
                f"<table style='border-collapse:collapse;width:100%;margin-bottom:24px;'>"
                f"<tr style='background:#fff5f5;'>"
                f"<th style='padding:6px 10px;text-align:left;'>Issue</th>"
                f"<th style='padding:6px 10px;text-align:left;'>Detail</th>"
                f"</tr>"
                f"{silent_issues_rows}"
                f"</table>"
            )

        # Scraper health — errors and silent failures from recent runs
        intel = db.get_district_intelligence()
        error_rows = ""
        for name, info in sorted(intel.items()):
            err = (getattr(app._last_scrape_result, "district_errors", {}) or {}).get(name, "")
            silent = info.get("silent_failure", False)
            if err:
                error_rows += (
                    f"<tr>"
                    f"<td style='padding:6px 10px;border-bottom:1px solid #eee;font-weight:600;color:#c53030;'>{name}</td>"
                    f"<td style='padding:6px 10px;border-bottom:1px solid #eee;font-family:monospace;font-size:12px;color:#c53030;'>{err}</td>"
                    f"</tr>"
                )
            elif silent:
                error_rows += (
                    f"<tr>"
                    f"<td style='padding:6px 10px;border-bottom:1px solid #eee;font-weight:600;color:#b7791f;'>{name}</td>"
                    f"<td style='padding:6px 10px;border-bottom:1px solid #eee;font-size:12px;color:#b7791f;'>Silent failure — 3 successful runs returning 0 jobs</td>"
                    f"</tr>"
                )

        scraper_health_section = ""
        if error_rows:
            scraper_health_section = (
                f"<h3 style='color:#c53030;margin-top:20px;'>⚠️ Scraper Issues</h3>"
                f"<table style='border-collapse:collapse;width:100%;margin-bottom:24px;'>"
                f"<tr style='background:#fff5f5;'>"
                f"<th style='padding:6px 10px;text-align:left;'>District</th>"
                f"<th style='padding:6px 10px;text-align:left;'>Error</th>"
                f"</tr>"
                f"{error_rows}"
                f"</table>"
            )

        # Scrape Audit Alerts — zero-job, stale, silent-exclusion, missing-location
        audit_alerts_section = ""
        result = getattr(app, "_last_scrape_result", None)
        if result is not None:
            zero = list(getattr(result, "zero_job_districts", []) or [])
            stale = list(getattr(result, "stale_districts", []) or [])
            silent = list(getattr(result, "silent_exclusion_districts", []) or [])
            missing = list(getattr(result, "missing_location_districts", []) or [])

            alerts_rows = ""
            for d in zero:
                alerts_rows += (
                    f"<tr><td style='padding:6px 10px;border-bottom:1px solid #eee;font-weight:600;color:#c53030;'>{d}</td>"
                    f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>Zero jobs</td>"
                    f"<td style='padding:6px 10px;border-bottom:1px solid #eee;color:#6b5c4d;'>Scraper blocked or site down</td></tr>"
                )
            for n, prev, curr in stale:
                pct = round((1 - curr / prev) * 100) if prev else 0
                alerts_rows += (
                    f"<tr><td style='padding:6px 10px;border-bottom:1px solid #eee;font-weight:600;color:#b7791f;'>{n}</td>"
                    f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>Stale ({prev}→{curr}, -{pct}%)</td>"
                    f"<td style='padding:6px 10px;border-bottom:1px solid #eee;color:#6b5c4d;'>Large drop since last run</td></tr>"
                )
            for n, uncat, total in silent:
                pct = round(uncat / total * 100) if total else 0
                alerts_rows += (
                    f"<tr><td style='padding:6px 10px;border-bottom:1px solid #eee;font-weight:600;color:#c53030;'>{n}</td>"
                    f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>Silent exclusion ({uncat}/{total}, {pct}%)</td>"
                    f"<td style='padding:6px 10px;border-bottom:1px solid #eee;color:#6b5c4d;'>Title format drift — patterns need update</td></tr>"
                )
            for n, miss, total in missing:
                pct = round(miss / total * 100) if total else 0
                alerts_rows += (
                    f"<tr><td style='padding:6px 10px;border-bottom:1px solid #eee;font-weight:600;color:#c53030;'>{n}</td>"
                    f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>Missing locations ({miss}/{total}, {pct}%)</td>"
                    f"<td style='padding:6px 10px;border-bottom:1px solid #eee;color:#6b5c4d;'>Location extraction may be broken</td></tr>"
                )
            if alerts_rows:
                audit_alerts_section = (
                    f"<h3 style='color:#c53030;margin-top:20px;'>⚠️ Scrape Audit Alerts</h3>"
                    f"<table style='border-collapse:collapse;width:100%;margin-bottom:24px;'>"
                    f"<tr style='background:#fff5f5;'>"
                    f"<th style='padding:6px 10px;text-align:left;'>District</th>"
                    f"<th style='padding:6px 10px;text-align:left;'>Issue</th>"
                    f"<th style='padding:6px 10px;text-align:left;'>Likely Cause</th>"
                    f"</tr>"
                    f"{alerts_rows}"
                    f"</table>"
                )

        # Per-district breakdown
        districts = db.get_districts()
        district_rows = ""
        for d in sorted(districts, key=lambda x: x.get("name", "")):
            name = d.get("name", "Unknown")
            scraper = d.get("scraper", "?")
            active = "Active" if d.get("active", True) else "Disabled"
            district_rows += (
                f"<tr>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>{name}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>{scraper}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>{active}</td>"
                f"</tr>"
            )

        today_str = datetime.now(timezone.utc).strftime("%B %d, %Y")

        # Consolidated Slack digest — single morning pulse covering the past 24h.
        # Folds in: stats, anomalies (24h ring buffer), AI diagnoses (24h).
        try:
            from utils.slack import notify as _slack
            from web.services.gemini_budget import get_status as _gem_status
            gem = _gem_status()
            issues = []
            if error_rows:
                issues.append("scraper errors")
            if silent_issues_rows:
                issues.append("silent issues")
            if audit_alerts_section:
                issues.append("audit anomalies")
            health = " | ".join(issues) if issues else "all clear"
            base_url = getattr(app, "BASE_URL", "") or os.environ.get("BASE_URL", "")
            admin_link = f"{base_url}/admin" if base_url else "/admin"

            # ── Past-24h anomalies from scrape_anomaly ring buffer ──
            try:
                from web.services.scrape_anomaly import get_recent_events
                recent_anoms = get_recent_events(window_s=24 * 3600)
            except Exception as exc:
                logger.warning("Could not load recent anomaly events: %s", exc)
                recent_anoms = []

            # Dedup per (district, severity) — show one line each, with count.
            anom_lines = []
            if recent_anoms:
                seen: dict = {}
                for ev in recent_anoms:
                    key = (ev["district"], ev["severity"])
                    seen.setdefault(key, []).append(ev["message"])
                for (dist, sev), msgs in sorted(seen.items()):
                    badge = "!" if sev == "urgent" else "·"
                    sample = msgs[-1].replace("**", "")
                    if len(sample) > 140:
                        sample = sample[:140].rstrip() + "..."
                    suffix = f" (x{len(msgs)})" if len(msgs) > 1 else ""
                    anom_lines.append(f"  {badge} {dist}{suffix}: {sample}")

            # ── Past-24h AI diagnoses from districts.diagnosis ──
            diag_lines = []
            try:
                with db._cursor() as cur:
                    cur.execute(
                        """
                        SELECT name, diagnosis, diagnosed_at
                        FROM districts
                        WHERE diagnosed_at IS NOT NULL
                          AND diagnosed_at >= NOW() - INTERVAL '24 hours'
                          AND diagnosis IS NOT NULL AND diagnosis != ''
                        ORDER BY diagnosed_at DESC
                        """
                    )
                    for row in cur.fetchall():
                        name = row[0]
                        diag = (row[1] or "").strip().replace("\n", " ")
                        if len(diag) > 180:
                            diag = diag[:180].rstrip() + "..."
                        diag_lines.append(f"  · {name}: {diag}")
            except Exception as exc:
                logger.warning("Could not load recent diagnoses: %s", exc)

            anom_block = (
                "\n".join(anom_lines) if anom_lines else "  none"
            )
            diag_block = (
                "\n".join(diag_lines) if diag_lines else "  none"
            )

            digest = (
                f"*OneBoard Daily Pulse — {today_str}*\n"
                f"\n"
                f":bar_chart: *Stats:* {new_today} new jobs | "
                f"{total_jobs} total (90d) | {total_districts} districts | "
                f"{total_subscribers} subs | "
                f"Gemini ${gem['usd']:.2f}/${gem['cap_usd']:.0f} | "
                f"{health}\n"
                f"\n"
                f":rotating_light: *Anomalies (24h):*\n{anom_block}\n"
                f"\n"
                f":wrench: *AI Diagnoses (24h):*\n{diag_block}\n"
                f"\n"
                f"Details: {admin_link}"
            )
            _slack(digest)
        except Exception as exc:
            logger.warning("Slack daily summary failed: %s", exc)
    except Exception as exc:
        logger.error("Failed to build daily stats summary: %s", exc)
