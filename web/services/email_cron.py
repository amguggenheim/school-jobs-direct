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
    """Send email notifications to active subscribers with matching jobs."""
    app = _get_app()
    try:
        subscribers = app.db.get_active_subscribers()
    except Exception as exc:
        logger.error("Could not load subscribers: %s", exc)
        return

    if not subscribers:
        logger.info("No active subscribers to notify.")
        return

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
                logger.info("Sent notification email to %s (%d jobs).", email_addr, len(matching_jobs))
        except Exception as exc:
            logger.error("Failed to send email to %s: %s", sub.get("email"), exc)


def send_daily_stats_email() -> None:
    """Send a daily summary email to the admin with key metrics."""
    app = _get_app()
    admin_email = os.environ.get("ADMIN_EMAIL")
    if not admin_email:
        logger.warning("ADMIN_EMAIL not configured; skipping daily stats email.")
        return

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
        html_body = (
            f"<html><body style='font-family:sans-serif;color:#333;'>"
            f"<h2 style='color:#1e3a5f;'>OneBoard Daily Stats &mdash; {today_str}</h2>"
            f"<h3 style='color:#2c5282;margin-top:20px;'>Site Analytics (30 days)</h3>"
            f"<table style='border-collapse:collapse;margin-bottom:24px;'>"
            f"<tr><td style='padding:8px 16px;font-weight:600;'>Total Pageviews</td>"
            f"<td style='padding:8px 16px;'>{total_pageviews}</td></tr>"
            f"<tr><td style='padding:8px 16px;font-weight:600;'>Unique Visitors</td>"
            f"<td style='padding:8px 16px;'>{unique_visitors}</td></tr>"
            f"<tr><td style='padding:8px 16px;font-weight:600;'>New Signups Today</td>"
            f"<td style='padding:8px 16px;'>{new_signups_today}</td></tr>"
            f"<tr><td style='padding:8px 16px;font-weight:600;'>Total Subscribers</td>"
            f"<td style='padding:8px 16px;'>{total_subscribers}</td></tr>"
            f"</table>"
            f"<h3 style='color:#2c5282;margin-top:20px;'>Job Listings</h3>"
            f"<table style='border-collapse:collapse;margin-bottom:24px;'>"
            f"<tr><td style='padding:8px 16px;font-weight:600;'>Total Jobs (90d)</td>"
            f"<td style='padding:8px 16px;'>{total_jobs}</td></tr>"
            f"<tr><td style='padding:8px 16px;font-weight:600;'>New Today</td>"
            f"<td style='padding:8px 16px;'>{new_today}</td></tr>"
            f"<tr><td style='padding:8px 16px;font-weight:600;'>New This Week</td>"
            f"<td style='padding:8px 16px;'>{new_this_week}</td></tr>"
            f"<tr><td style='padding:8px 16px;font-weight:600;'>Active Districts</td>"
            f"<td style='padding:8px 16px;'>{total_districts}</td></tr>"
            f"</table>"
            f"{audit_alerts_section}"
            f"{scraper_health_section}"
            f"<h3 style='color:#1e3a5f;'>Districts ({len(districts)})</h3>"
            f"<table style='border-collapse:collapse;width:100%;'>"
            f"<tr style='background:#f5f5f5;'>"
            f"<th style='padding:6px 10px;text-align:left;'>District</th>"
            f"<th style='padding:6px 10px;text-align:left;'>Platform</th>"
            f"<th style='padding:6px 10px;text-align:left;'>Status</th>"
            f"</tr>"
            f"{district_rows}"
            f"</table>"
            f"</body></html>"
        )

        subject = f"{'⚠️ ' if error_rows or audit_alerts_section else ''}OneBoard Daily Stats - {today_str}"
        if _brevo_send(admin_email, subject, html_body):
            logger.info("Sent daily stats email to %s.", admin_email)
    except Exception as exc:
        logger.error("Failed to send daily stats email: %s", exc)
