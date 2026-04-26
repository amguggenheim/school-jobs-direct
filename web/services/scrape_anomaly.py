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
import threading
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger("school_jobs_direct")

# Env var for Discord webhook (Slack uses shared utils/slack.py)
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")

# Thresholds
CONSECUTIVE_ZERO_THRESHOLD = 3
ROLLING_AVG_DROP_THRESHOLD = 0.50  # >50% drop from 7-day average
MALFORMED_THRESHOLD = 0.20  # >20% of results missing title or url
UNCATEGORIZED_THRESHOLD = 0.40  # >40% of listings uncategorized → likely format drift
UNCATEGORIZED_MIN_COUNT = 5     # Need at least 5 uncategorized to flag (avoid small-N noise)
MISSING_LOCATION_THRESHOLD = 0.40  # >40% of listings missing location → scraper drift
MISSING_LOCATION_MIN_COUNT = 5     # Need at least 5 to flag (avoid small-N noise)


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
    alerts: List[str] = []          # urgent — fire to webhook now
    info_alerts: List[str] = []     # informational — recorded for daily digest only

    # Check 1: Consecutive zero-job runs (URGENT — circuit breaker = outage)
    try:
        consecutive_zeros = db.get_consecutive_zero_runs(district)
        # +1 for current run if it's also zero
        total_zeros = consecutive_zeros + (1 if jobs_found == 0 else 0)
        if total_zeros >= CONSECUTIVE_ZERO_THRESHOLD:
            msg = (
                f"**{district}**: {total_zeros} consecutive zero-job runs "
                f"(silent failure)"
            )
            alerts.append(msg)
            _record_event(district, "urgent", msg)
            # Circuit breaker: mark for repair so orchestrator skips it
            try:
                db.set_district_needs_repair(district, True)
                cb_msg = f"**{district}**: marked NEEDS_REPAIR (circuit breaker)"
                alerts.append(cb_msg)
                _record_event(district, "urgent", cb_msg)
                # Launch AI diagnosis in background thread
                _launch_diagnosis(db, district)
            except Exception as exc2:
                logger.warning("Failed to set needs_repair for %s: %s", district, exc2)
    except Exception as exc:
        logger.warning("Anomaly check (zeros) failed for %s: %s", district, exc)

    # Check 2: Rolling average drop (INFORMATIONAL — drift, not outage)
    try:
        avg_7d = db.get_7day_rolling_avg(district)
        if avg_7d and avg_7d > 2 and jobs_found > 0:
            drop_pct = 1 - (jobs_found / avg_7d)
            if drop_pct > ROLLING_AVG_DROP_THRESHOLD:
                msg = (
                    f"**{district}**: {jobs_found} jobs found vs "
                    f"{avg_7d:.0f} 7-day avg ({drop_pct:.0%} drop)"
                )
                info_alerts.append(msg)
                _record_event(district, "info", msg)
    except Exception as exc:
        logger.warning("Anomaly check (rolling avg) failed for %s: %s", district, exc)

    # Check 3: Malformed results (Pydantic validation)
    malformed_count = 0
    if raw_listings:
        malformed_count = validate_listings(raw_listings)
        malformed_pct = malformed_count / len(raw_listings) if raw_listings else 0
        if malformed_pct > MALFORMED_THRESHOLD:
            msg = (
                f"**{district}**: {malformed_count}/{len(raw_listings)} results "
                f"malformed ({malformed_pct:.0%}) — run marked as degraded"
            )
            alerts.append(msg)
            _record_event(district, "urgent", msg)
            _fire_webhook(alerts)
            return "degraded"

    # Check 4: Title diversity (catches "Loading..." or template injection)
    if raw_listings and len(raw_listings) >= 5:
        titles = [getattr(l, "title", "") for l in raw_listings]
        unique_count = len(set(titles))
        unique_ratio = unique_count / len(titles)
        if unique_ratio < 0.3:
            most_common = max(set(titles), key=titles.count)
            msg = (
                f"**{district}**: {len(raw_listings)} listings but only "
                f"{unique_count} unique titles ({unique_ratio:.0%}) — "
                f"most common: '{most_common[:50]}'"
            )
            alerts.append(msg)
            _record_event(district, "urgent", msg)
            _fire_webhook(alerts)
            return "degraded"

    if alerts:
        _fire_webhook(alerts)
        return "anomaly"
    if info_alerts:
        # Informational drift — recorded for the daily digest, not real-time.
        for m in info_alerts:
            logger.info("ANOMALY (digest-only): %s", m)
        return "anomaly"

    return "success"


def check_missing_locations(
    district: str,
    raw_count: int,
    missing_count: int,
) -> bool:
    """Flag districts where a large fraction of scraped jobs have no location.

    Catches scraper drift where the source site changed its location field
    structure and our scraper is no longer extracting it.

    Returns True if an anomaly was detected (webhook fired).
    """
    if raw_count < MISSING_LOCATION_MIN_COUNT or missing_count < MISSING_LOCATION_MIN_COUNT:
        return False
    rate = missing_count / raw_count
    if rate >= MISSING_LOCATION_THRESHOLD:
        alert = (
            f"**{district}**: {missing_count}/{raw_count} listings missing location "
            f"({rate:.0%}) — scraper location extraction may be broken"
        )
        # Informational drift — record for daily digest, not real-time.
        logger.warning("ANOMALY (digest-only): %s", alert)
        _record_event(district, "info", alert)
        return True
    return False


_UNCATEGORIZED_BASELINE_MIN = 5
_UNCATEGORIZED_BASELINE_MAX = 14
_uncategorized_baseline: Dict[str, List[float]] = {}
_uncategorized_baseline_lock = threading.Lock()


def check_silent_exclusion(
    district: str,
    raw_count: int,
    uncategorized_count: int,
) -> bool:
    """Flag districts where a large fraction of scraped jobs fail categorization.

    This catches the case where a scraper is working fine (returning jobs) but
    the district changed their title format and our patterns no longer match —
    e.g. BVSD switching to "Teacher-Language Arts" instead of "Language Arts Teacher".

    Fires when the current uncategorized rate spikes relative to the district's
    own 7-day rolling baseline (10-pt absolute or 50% relative, floored at 15%).
    Falls back to the absolute 40% threshold during warm-up.

    Returns True if an anomaly was detected (webhook fired).
    """
    if raw_count < UNCATEGORIZED_MIN_COUNT or uncategorized_count < UNCATEGORIZED_MIN_COUNT:
        return False
    rate = uncategorized_count / raw_count

    with _uncategorized_baseline_lock:
        history = list(_uncategorized_baseline.get(district, []))

    fired = False
    message: Optional[str] = None
    if len(history) < _UNCATEGORIZED_BASELINE_MIN:
        if rate >= UNCATEGORIZED_THRESHOLD:
            message = (
                f"{district}: {uncategorized_count}/{raw_count} listings uncategorized "
                f"({rate:.0%}) — likely title format change"
            )
            fired = True
    else:
        baseline = sum(history) / len(history)
        absolute_trip = rate >= baseline + 0.10
        relative_trip = rate >= max(baseline * 1.5, 0.15)
        if absolute_trip or relative_trip:
            message = (
                f"{district}: {uncategorized_count}/{raw_count} listings uncategorized "
                f"({rate:.0%}, baseline {baseline:.0%}) — likely title format change"
            )
            fired = True

    with _uncategorized_baseline_lock:
        series = _uncategorized_baseline.setdefault(district, [])
        series.append(rate)
        if len(series) > _UNCATEGORIZED_BASELINE_MAX:
            del series[: len(series) - _UNCATEGORIZED_BASELINE_MAX]

    if fired and message:
        _record_event(district, "info", message)
        # Title-format drift — log it but do NOT fire real-time Slack;
        # surfaced in the daily digest instead.
        logger.warning("ANOMALY (digest-only): %s", message)
        return True
    return False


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


_WEBHOOK_COOLDOWN_S = 300  # 5 min between webhook batches
_last_webhook_time = 0.0
_suppressed_count = 0

# 24h ring buffer of anomaly events for the daily digest. Tuples of
# (unix_ts, district, severity, message). Severity is "urgent" or "info".
_recent_events: List[tuple] = []
_recent_events_lock = threading.Lock()
_RECENT_WINDOW_S = 24 * 3600


def _record_event(district: str, severity: str, message: str) -> None:
    """Append an anomaly event to the 24h ring buffer."""
    now = time.time()
    with _recent_events_lock:
        _recent_events.append((now, district, severity, message))
        cutoff = now - _RECENT_WINDOW_S
        # Trim front
        while _recent_events and _recent_events[0][0] < cutoff:
            _recent_events.pop(0)


def get_recent_events(window_s: int = _RECENT_WINDOW_S) -> List[Dict[str, Any]]:
    """Return anomaly events from the last `window_s` seconds (default 24h)."""
    cutoff = time.time() - window_s
    with _recent_events_lock:
        return [
            {"ts": ts, "district": d, "severity": sev, "message": msg}
            for (ts, d, sev, msg) in _recent_events
            if ts >= cutoff
        ]


def _fire_webhook(alerts: List[str]) -> None:
    """Send anomaly alerts to Discord and/or Slack webhooks.

    Rate-limited: at most one webhook batch per 5 minutes.
    Suppressed alerts are still logged.
    """
    global _last_webhook_time, _suppressed_count
    if not alerts:
        return

    # Always log regardless of rate limiting
    for alert in alerts:
        logger.warning("ANOMALY: %s", alert)

    now = time.time()
    if now - _last_webhook_time < _WEBHOOK_COOLDOWN_S:
        _suppressed_count += len(alerts)
        logger.debug("Webhook rate-limited: %d alerts suppressed this cycle", _suppressed_count)
        return

    _last_webhook_time = now
    suffix = ""
    if _suppressed_count:
        suffix = f"\n_(+{_suppressed_count} alerts suppressed since last batch)_"
        _suppressed_count = 0

    message = "**Scraper Anomaly Alert**\n" + "\n".join(f"- {a}" for a in alerts) + suffix

    if DISCORD_WEBHOOK_URL:
        _send_discord(message)
    from utils.slack import notify as _slack_notify
    _slack_notify(message)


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
