"""Scrape anomaly detection and webhook alerting.

Checks each district's scrape results for anomalies:
  1. Three consecutive zero-job runs (silent failure)
  2. >50% drop from the 7-day rolling average
  3. >20% malformed results (missing title/url) → degraded

When anomalies are detected, fires a webhook to Discord/Slack.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional

logger = logging.getLogger("school_jobs_direct")

# Env vars for webhook URLs (set one or both)
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")
SLACK_WEBHOOK_URL = os.environ.get("SLACK_WEBHOOK_URL", "")

# Thresholds
CONSECUTIVE_ZERO_THRESHOLD = 3
ROLLING_AVG_DROP_THRESHOLD = 0.50  # >50% drop from 7-day average
MALFORMED_THRESHOLD = 0.20  # >20% of results missing title or url


def check_anomalies(
    db: Any,
    district: str,
    jobs_found: int,
    raw_listings: list,
) -> str:
    """Run anomaly checks for a single district after scraping.

    Returns the run status: 'success', 'anomaly', or 'degraded'.
    Fires webhook alerts for anomaly/degraded.
    """
    alerts: List[str] = []

    # Check 1: Consecutive zero-job runs
    try:
        consecutive_zeros = db.get_consecutive_zero_runs(district)
        # +1 for current run if it's also zero
        total_zeros = consecutive_zeros + (1 if jobs_found == 0 else 0)
        if total_zeros >= CONSECUTIVE_ZERO_THRESHOLD:
            alerts.append(
                f"**{district}**: {total_zeros} consecutive zero-job runs "
                f"(silent failure)"
            )
            # Circuit breaker: mark for repair so orchestrator skips it
            try:
                db.set_district_needs_repair(district, True)
                alerts.append(f"**{district}**: marked NEEDS_REPAIR (circuit breaker)")
                # Launch AI diagnosis in background thread
                _launch_diagnosis(db, district)
            except Exception as exc2:
                logger.warning("Failed to set needs_repair for %s: %s", district, exc2)
    except Exception as exc:
        logger.warning("Anomaly check (zeros) failed for %s: %s", district, exc)

    # Check 2: Rolling average drop
    try:
        avg_7d = db.get_7day_rolling_avg(district)
        if avg_7d and avg_7d > 5 and jobs_found > 0:
            drop_pct = 1 - (jobs_found / avg_7d)
            if drop_pct > ROLLING_AVG_DROP_THRESHOLD:
                alerts.append(
                    f"**{district}**: {jobs_found} jobs found vs "
                    f"{avg_7d:.0f} 7-day avg ({drop_pct:.0%} drop)"
                )
    except Exception as exc:
        logger.warning("Anomaly check (rolling avg) failed for %s: %s", district, exc)

    # Check 3: Malformed results (Pydantic validation)
    malformed_count = 0
    if raw_listings:
        malformed_count = validate_listings(raw_listings)
        malformed_pct = malformed_count / len(raw_listings) if raw_listings else 0
        if malformed_pct > MALFORMED_THRESHOLD:
            alerts.append(
                f"**{district}**: {malformed_count}/{len(raw_listings)} results "
                f"malformed ({malformed_pct:.0%}) — run marked as degraded"
            )
            _fire_webhook(alerts)
            return "degraded"

    if alerts:
        _fire_webhook(alerts)
        return "anomaly"

    return "success"


def validate_listings(listings: list) -> int:
    """Validate that mandatory fields (title, url) are present on each listing.

    Returns the count of malformed listings.
    """
    malformed = 0
    for listing in listings:
        title = getattr(listing, "title", None) or ""
        url = getattr(listing, "url", None) or ""
        if not title.strip() or not url.strip():
            malformed += 1
    return malformed


def _fire_webhook(alerts: List[str]) -> None:
    """Send anomaly alerts to Discord and/or Slack webhooks."""
    if not alerts:
        return

    message = "**Scraper Anomaly Alert**\n" + "\n".join(f"- {a}" for a in alerts)

    if DISCORD_WEBHOOK_URL:
        _send_discord(message)
    if SLACK_WEBHOOK_URL:
        _send_slack(message)

    # Always log regardless of webhook config
    for alert in alerts:
        logger.warning("ANOMALY: %s", alert)


def _send_discord(message: str) -> None:
    """Post to Discord webhook."""
    try:
        import requests
        resp = requests.post(
            DISCORD_WEBHOOK_URL,
            json={"content": message},
            timeout=10,
        )
        if resp.status_code >= 300:
            logger.warning("Discord webhook returned %d", resp.status_code)
    except Exception as exc:
        logger.warning("Discord webhook failed: %s", exc)


def _send_slack(message: str) -> None:
    """Post to Slack incoming webhook."""
    try:
        import requests
        resp = requests.post(
            SLACK_WEBHOOK_URL,
            json={"text": message},
            timeout=10,
        )
        if resp.status_code >= 300:
            logger.warning("Slack webhook returned %d", resp.status_code)
    except Exception as exc:
        logger.warning("Slack webhook failed: %s", exc)


def _launch_diagnosis(db: Any, district: str) -> None:
    """Launch AI diagnosis for a circuit-broken district in a background thread."""
    import threading

    def _run():
        try:
            # Look up district URL and scraper type
            districts = db.get_districts(active_only=False)
            info = next((d for d in districts if d["name"] == district), None)
            if not info:
                logger.warning("Diagnosis skipped — district %s not found", district)
                return
            from web.services.scraper_diagnostics import diagnose_district
            diagnose_district(db, district, info["url"], info["scraper"])
        except Exception as exc:
            logger.warning("Diagnosis failed for %s: %s", district, exc)

    threading.Thread(target=_run, daemon=True).start()
