"""Throttled Slack tripwire helpers.

A tripwire is a Slack ping fired on a specific failure mode — scheduler
silence, DB pool saturation, empty PDF extraction, salary-calc validation
failure, chatbot param-extraction anomalies, etc.

All tripwires share one concern: a recurring fault shouldn't spam Slack.
`fire(key, message, min_interval_s)` drops repeats of the same `key` that
arrive within `min_interval_s`. The full message is always logged at
WARNING level so rate-limited alerts still leave a server-side trail.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Dict

from utils.slack import notify as _slack_notify

logger = logging.getLogger(__name__)

_HOUR = 3600.0

# Per-key last-fired timestamp. Simple in-memory dedup — fine for a
# single-process FastAPI app. If we ever scale horizontally, move to DB.
_last_fired: Dict[str, float] = {}
_lock = threading.Lock()


def fire(key: str, message: str, min_interval_s: float = _HOUR) -> bool:
    """Fire a Slack alert for `key` if one hasn't fired recently.

    Returns True if the alert was sent, False if throttled.
    The message is always logged regardless of throttling so we never
    lose signal.
    """
    logger.warning("TRIPWIRE[%s]: %s", key, message)

    now = time.time()
    with _lock:
        last = _last_fired.get(key, 0.0)
        if now - last < min_interval_s:
            return False
        _last_fired[key] = now

    try:
        _slack_notify(f":rotating_light: {message}")
    except Exception as exc:
        logger.warning("Tripwire Slack notify failed: %s", exc)
    return True


def reset(key: str) -> None:
    """Clear the throttle for a key — used in tests."""
    with _lock:
        _last_fired.pop(key, None)


def reset_all() -> None:
    """Clear all throttle state — used in tests."""
    with _lock:
        _last_fired.clear()
