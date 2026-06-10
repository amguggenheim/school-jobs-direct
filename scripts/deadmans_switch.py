#!/usr/bin/env python3
"""Dead-man's switch — fires a Slack alert when the app goes silent.

Runs as a separate Render Cron Job (not APScheduler inside the web app),
so it still fires when the main app process has crashed. Checks:

  1. The public /health endpoint returns 200.
  2. The most recent scrape_runs.run_time is within the staleness window.
  3. The most recent email_send_runs.run_finished_at is within window.

If any check fails, posts to SLACK_WEBHOOK_URL. Silent on success —
no Slack spam when everything is healthy.

Schedule on Render: Cron Jobs → New Cron Job → "0 * * * *" (hourly),
command: python3 scripts/deadmans_switch.py
Reuses the same DATABASE_URL / SLACK_WEBHOOK_URL / BASE_URL env vars as
the web service.
"""
import os
import sys
from datetime import datetime, timezone, timedelta

import psycopg2
import requests

# Max gap we tolerate between scrape_runs entries. Scrapes default to
# 04:00 + 20:00 UTC → longest healthy gap is 16h. 20h gives a 4h grace
# for slow runs before we page.
MAX_SCRAPE_STALENESS = timedelta(hours=20)
# Subscriber email cron runs daily at 08:30 UTC. 25h gives a 30-min grace
# for slow runs before we page.
MAX_EMAIL_STALENESS = timedelta(hours=25)
# Worker heartbeat is upserted every minute. 15 min grace catches silent
# APScheduler deaths faster than waiting for scrape_runs staleness (20h).
MAX_HEARTBEAT_STALENESS = timedelta(minutes=15)
HEALTH_TIMEOUT = 10
DB_TIMEOUT = 10


def slack(text: str) -> None:
    url = os.environ.get("SLACK_WEBHOOK_URL")
    if not url:
        print(f"[deadmans] SLACK_WEBHOOK_URL not set, would have sent: {text}")
        return
    try:
        requests.post(url, json={"text": text}, timeout=10)
    except Exception as exc:
        print(f"[deadmans] Slack post failed: {exc}", file=sys.stderr)


def check_health() -> str | None:
    base = os.environ.get("BASE_URL", "https://oneboardk12.com")
    url = f"{base.rstrip('/')}/health"
    try:
        resp = requests.get(url, timeout=HEALTH_TIMEOUT)
    except Exception as exc:
        return f":rotating_light: /health unreachable ({url}): {exc}"
    if resp.status_code != 200:
        return f":rotating_light: /health returned {resp.status_code} ({url})"
    return None


def check_scrape_freshness() -> str | None:
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        return ":rotating_light: DATABASE_URL not set — cannot check scrape freshness"
    try:
        conn = psycopg2.connect(db_url, connect_timeout=DB_TIMEOUT)
    except Exception as exc:
        return f":rotating_light: DB connect failed: {exc}"
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT MAX(run_time) FROM scrape_runs")
            row = cur.fetchone()
    finally:
        conn.close()

    if not row or not row[0]:
        return ":rotating_light: scrape_runs table is empty — scheduler never ran?"

    last = row[0]
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    age = datetime.now(timezone.utc) - last
    if age > MAX_SCRAPE_STALENESS:
        hours = age.total_seconds() / 3600
        return (
            f":rotating_light: No scrape_runs in {hours:.1f}h "
            f"(last: {last.isoformat()}). Scheduler may be dead."
        )
    return None


def check_email_freshness() -> str | None:
    """Alert if subscriber-alerts email cron hasn't run in MAX_EMAIL_STALENESS.

    Tolerates the email_send_runs table not yet existing (first deploy after
    this feature) — silent in that case rather than spamming false positives.
    """
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        return None  # already alerted by check_scrape_freshness
    try:
        conn = psycopg2.connect(db_url, connect_timeout=DB_TIMEOUT)
    except Exception:
        return None  # already alerted by check_scrape_freshness
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT to_regclass('public.email_send_runs')
            """)
            exists = cur.fetchone()[0]
            if not exists:
                # Table not migrated yet — don't false-alert.
                return None
            cur.execute("""
                SELECT MAX(run_finished_at)
                FROM email_send_runs
                WHERE job_name = 'subscriber_alerts'
            """)
            row = cur.fetchone()
    finally:
        conn.close()

    if not row or not row[0]:
        return ":rotating_light: email_send_runs has no subscriber_alerts row — cron never ran?"

    last = row[0]
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    age = datetime.now(timezone.utc) - last
    if age > MAX_EMAIL_STALENESS:
        hours = age.total_seconds() / 3600
        return (
            f":rotating_light: No subscriber email cron in {hours:.1f}h "
            f"(last: {last.isoformat()}). APScheduler may be dead."
        )
    return None


def check_unsubscribe_tokens() -> str | None:
    """Alert if any active subscriber has a missing unsubscribe_token.

    A subscriber with no token can't unsubscribe — the link in their email
    would 404. CAN-SPAM exposure if not caught.
    """
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        return None
    try:
        conn = psycopg2.connect(db_url, connect_timeout=DB_TIMEOUT)
    except Exception:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT COUNT(*) FROM subscribers
                WHERE active = TRUE
                  AND (unsubscribe_token IS NULL OR unsubscribe_token = '')
            """)
            row = cur.fetchone()
    finally:
        conn.close()

    broken = (row[0] if row else 0) or 0
    if broken > 0:
        return (
            f":rotating_light: {broken} active subscriber(s) have no "
            f"unsubscribe_token — their unsubscribe links will 404."
        )
    return None


def check_scheduler_heartbeat() -> str | None:
    """Alert if the worker heartbeat is stale.

    Worker heartbeats every minute to scheduler_heartbeat table. If the
    most recent heartbeat is >15 min old, APScheduler is likely dead.
    """
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        return None
    try:
        conn = psycopg2.connect(db_url, connect_timeout=DB_TIMEOUT)
    except Exception:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT to_regclass('public.scheduler_heartbeat')
            """)
            exists = cur.fetchone()[0]
            if not exists:
                # Table not migrated yet — don't false-alert.
                return None
            cur.execute("""
                SELECT MAX(last_seen) FROM scheduler_heartbeat
                WHERE role = 'worker'
            """)
            row = cur.fetchone()
    finally:
        conn.close()

    if not row or not row[0]:
        return ":rotating_light: scheduler_heartbeat has no worker row — worker never started?"

    last = row[0]
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    age = datetime.now(timezone.utc) - last
    if age > MAX_HEARTBEAT_STALENESS:
        minutes = age.total_seconds() / 60
        return (
            f":rotating_light: Worker heartbeat stale {minutes:.1f}m "
            f"(last: {last.isoformat()}). APScheduler may be dead."
        )
    return None


def main() -> int:
    alerts = [a for a in (
        check_health(),
        check_scrape_freshness(),
        check_email_freshness(),
        check_unsubscribe_tokens(),
        check_scheduler_heartbeat(),
    ) if a]
    if alerts:
        slack("*OneBoard dead-man's switch tripped:*\n" + "\n".join(alerts))
        for a in alerts:
            print(a)
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
