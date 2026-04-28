#!/usr/bin/env python3
"""GPS-staleness checker for the CO district CSV.

Walks `data/colorado_districts.csv` and HEAD-pings every URL column
(`website_url`, `hr_salary_url`, `boarddocs_url`, `diligent_url`,
`boardbook_url`, `cba_url`). Anything returning 4xx/5xx or a connection
error gets reported to Slack.

Runs as a separate Render Cron Job — same pattern as deadmans_switch.py
so it still fires when the main app is down.

Schedule on Render: Cron Jobs → New Cron Job →
  "0 14 * * 2" (Tuesday 14:00 UTC = early morning Mountain),
  command: python3 scripts/csv_url_health.py

Reuses SLACK_WEBHOOK_URL env var. Silent when everything is healthy.

Goals:
  - Catch dead URLs BEFORE the next Artemis run silently scrapes nothing.
  - Distinguish "domain dead" (Elizabeth-class) from "URL is wrong page"
    (Aurora/Montrose-class) by reporting only 4xx/5xx + connection
    errors. A 200 means the URL responds; whether the response is the
    *right page* is a separate problem (handled by direct_crawl's
    auto-URL-retry).
"""
from __future__ import annotations

import csv
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Optional

import requests


# Columns we want to health-check.
_URL_COLUMNS = (
    "website_url",
    "hr_salary_url",
    "boarddocs_url",
    "diligent_url",
    "boardbook_url",
    "cba_url",
)
_HEAD_TIMEOUT_S = 8
_GET_TIMEOUT_S = 10
_USER_AGENT = (
    "Mozilla/5.0 (compatible; OneBoardK12-Health/1.0; "
    "+https://oneboardk12.com)"
)
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_CSV_PATH = _PROJECT_ROOT / "data" / "colorado_districts.csv"


def slack(text: str) -> None:
    url = os.environ.get("SLACK_WEBHOOK_URL")
    if not url:
        print(f"[csv-health] SLACK_WEBHOOK_URL not set, would have sent:\n{text}")
        return
    try:
        requests.post(url, json={"text": text}, timeout=10)
    except Exception as exc:
        print(f"[csv-health] Slack post failed: {exc}", file=sys.stderr)


def _check_one(url: str) -> Optional[str]:
    """HEAD-then-GET-fallback a URL.

    Returns None if healthy (2xx/3xx). Returns a short failure reason
    string otherwise. Some sites return 4xx/5xx for HEAD but 200 for GET,
    so a HEAD failure triggers a GET retry before we conclude the URL is
    broken.
    """
    if not url:
        return None
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    headers = {"User-Agent": _USER_AGENT}
    try:
        resp = requests.head(url, timeout=_HEAD_TIMEOUT_S,
                             allow_redirects=True, headers=headers)
        if 200 <= resp.status_code < 400:
            return None
        # Some servers return 405/403 for HEAD but 200 for GET.
        if resp.status_code in (403, 405):
            try:
                gresp = requests.get(url, timeout=_GET_TIMEOUT_S,
                                     allow_redirects=True, headers=headers,
                                     stream=True)
                gresp.close()
                if 200 <= gresp.status_code < 400:
                    return None
                return f"HTTP {gresp.status_code}"
            except Exception as exc:
                return f"GET fallback failed: {type(exc).__name__}"
        return f"HTTP {resp.status_code}"
    except Exception as exc:
        return f"{type(exc).__name__}"


def _walk_csv(csv_path: Path) -> list[tuple[str, str, str, str]]:
    """Yield (district, column, url, failure_reason) tuples for every
    URL that fails the health check."""
    failures: list[tuple[str, str, str, str]] = []
    if not csv_path.exists():
        return [("?", "csv_path", str(csv_path), "FileNotFoundError")]

    with csv_path.open("r", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))

    # Build the work list first, then check in parallel — 50 districts × 6
    # columns = up to 300 URLs to check. Sequential at 8s timeout each is
    # 40 minutes worst case; parallel with a small pool finishes in ~30s.
    jobs: list[tuple[str, str, str]] = []
    for row in rows:
        district = row.get("district", "?")
        for col in _URL_COLUMNS:
            url = (row.get(col) or "").strip()
            if url:
                jobs.append((district, col, url))

    with ThreadPoolExecutor(max_workers=12) as pool:
        futures = {pool.submit(_check_one, url): (district, col, url)
                   for district, col, url in jobs}
        for fut in as_completed(futures):
            district, col, url = futures[fut]
            try:
                reason = fut.result()
            except Exception as exc:
                reason = f"unexpected: {type(exc).__name__}"
            if reason:
                failures.append((district, col, url, reason))

    failures.sort(key=lambda t: (t[0], t[1]))
    return failures


def main() -> int:
    failures = _walk_csv(_CSV_PATH)
    if not failures:
        print("OK — all CSV URLs reachable")
        return 0

    # Group by district for readable Slack output.
    grouped: dict[str, list[tuple[str, str, str]]] = {}
    for district, col, url, reason in failures:
        grouped.setdefault(district, []).append((col, url, reason))

    lines = [
        f"*CSV URL health check — {len(failures)} dead URL(s) "
        f"across {len(grouped)} district(s):*"
    ]
    for district in sorted(grouped):
        lines.append(f"\n*{district}*")
        for col, url, reason in grouped[district]:
            lines.append(f"  • `{col}` → {reason}: {url}")

    msg = "\n".join(lines)
    slack(msg)
    print(msg)
    return 1


if __name__ == "__main__":
    sys.exit(main())
