#!/usr/bin/env python3
"""Dead-man's switch — fires a Slack alert when the app goes silent.

Runs as a separate Render Cron Job (not APScheduler inside the web app),
so it still fires when the main app process has crashed. Checks:

  1. The public /health endpoint returns 200.
  2. The most recent scrape_runs.run_time is within the staleness window.

If either check fails, posts to SLACK_WEBHOOK_URL. Silent on success —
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


def main() -> int:
    alerts = [a for a in (check_health(), check_scrape_freshness()) if a]
    if alerts:
        slack("*OneBoard dead-man's switch tripped:*\n" + "\n".join(alerts))
        for a in alerts:
            print(a)
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
