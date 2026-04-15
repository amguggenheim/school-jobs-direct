"""Brevo transactional email sender (HTTP API)."""

import logging
import os
import threading
from collections import deque
from datetime import datetime, timezone

import requests

logger = logging.getLogger(__name__)

_BREVO_API_URL = "https://api.brevo.com/v3/smtp/email"
_FROM_NAME = "OneBoard Alerts"
_FROM_ADDRESS = os.environ.get("EMAIL_FROM", "alerts@oneboardk12.com")

# In-process tracking of delivery outcomes so the daily stats email can
# surface silent email failures. Reset implicitly each deploy (in-memory).
_stats_lock = threading.Lock()
_send_stats = {
    "sent": 0,
    "failed": 0,
    "last_failure_reason": "",
    "last_failure_at": "",
    "recent_failures": deque(maxlen=10),  # (timestamp, to_address, reason)
}


def get_send_stats() -> dict:
    """Return a snapshot of send-stats for admin dashboards / daily email."""
    with _stats_lock:
        return {
            "sent": _send_stats["sent"],
            "failed": _send_stats["failed"],
            "last_failure_reason": _send_stats["last_failure_reason"],
            "last_failure_at": _send_stats["last_failure_at"],
            "recent_failures": list(_send_stats["recent_failures"]),
        }


def reset_send_stats() -> None:
    """Reset counters — called at start of daily stats job if we want a window."""
    with _stats_lock:
        _send_stats["sent"] = 0
        _send_stats["failed"] = 0
        _send_stats["last_failure_reason"] = ""
        _send_stats["last_failure_at"] = ""
        _send_stats["recent_failures"].clear()


def _record_success() -> None:
    with _stats_lock:
        _send_stats["sent"] += 1


def _record_failure(to_address: str, reason: str) -> None:
    with _stats_lock:
        _send_stats["failed"] += 1
        _send_stats["last_failure_reason"] = reason
        ts = datetime.now(timezone.utc).isoformat()
        _send_stats["last_failure_at"] = ts
        _send_stats["recent_failures"].append((ts, to_address, reason))


def send_email(
    to_address: str,
    subject: str,
    html_body: str,
) -> bool:
    """Send an HTML email via the Brevo transactional email API.

    Reads BREVO_API_KEY from the environment.
    Returns True on success, False otherwise.
    """
    if os.environ.get("STAGING", "").lower() in ("true", "1"):
        logger.info("[STAGING] Email suppressed to %s: %s", to_address, subject)
        return True

    api_key = os.environ.get("BREVO_API_KEY")
    if not api_key:
        logger.error("Brevo API key not configured. Set BREVO_API_KEY.")
        _record_failure(to_address, "BREVO_API_KEY not configured")
        return False

    if not to_address:
        logger.error("send_email called with empty to_address.")
        _record_failure(to_address or "(empty)", "empty to_address")
        return False

    payload = {
        "sender": {"name": _FROM_NAME, "email": _FROM_ADDRESS},
        "to": [{"email": to_address}],
        "subject": subject,
        "htmlContent": html_body,
    }

    try:
        resp = requests.post(
            _BREVO_API_URL,
            json=payload,
            headers={
                "api-key": api_key,
                "Content-Type": "application/json",
            },
            timeout=15,
        )
        if resp.status_code in (200, 201):
            logger.info("Email sent to %s", to_address)
            _record_success()
            return True
        else:
            reason = f"HTTP {resp.status_code}: {resp.text[:200]}"
            logger.error(
                "Brevo API error sending to %s: %s",
                to_address, reason,
            )
            _record_failure(to_address, reason)
            return False
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
        logger.error("Failed to send email to %s: %s", to_address, reason)
        _record_failure(to_address, reason)
        return False
