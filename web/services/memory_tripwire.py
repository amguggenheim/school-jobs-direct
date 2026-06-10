"""Memory usage monitoring with tripwire alerts.

Detects memory leaks early by checking process memory consumption at
regular intervals. Fires Slack alerts when thresholds are exceeded.

Thresholds (adjustable per environment):
  - Warning (1 GB): High memory condition that warrants monitoring
  - Critical (2 GB): Likely leak; immediate investigation recommended
  - Catastrophic (3 GB): About to OOM or already swapping heavily

Integration:
  - Registered as a cron job every 5 minutes (scheduler_jobs.py)
  - Only runs on worker process (SCHEDULER_ROLE='worker' or 'both')
  - Includes hostname and process type in Slack messages
  - Throttled per alert level to avoid Slack spam
"""
from __future__ import annotations

import logging
import os
import socket
from typing import Optional

logger = logging.getLogger(__name__)


def check_memory_usage() -> dict:
    """Check current process memory usage and fire alerts if thresholds exceeded.

    Returns a dict with:
      - memory_mb: Current RSS memory in MB
      - status: 'ok' | 'warning' | 'critical' | 'catastrophic'
      - alert_fired: True if a Slack alert was sent
    """
    try:
        import psutil
    except ImportError:
        logger.warning(
            "psutil not available — memory monitoring disabled. "
            "Install via: pip install psutil"
        )
        return {
            "memory_mb": None,
            "status": "unavailable",
            "alert_fired": False,
            "error": "psutil not installed",
        }

    try:
        process = psutil.Process()
        memory_info = process.memory_info()
        memory_mb = memory_info.rss / 1024 / 1024

        # Determine status and threshold
        status = "ok"
        threshold_mb = None
        if memory_mb > 3072:  # 3 GB
            status = "catastrophic"
            threshold_mb = 3072
        elif memory_mb > 2048:  # 2 GB
            status = "critical"
            threshold_mb = 2048
        elif memory_mb > 1024:  # 1 GB
            status = "warning"
            threshold_mb = 1024

        # Only fire alerts for warning or above
        alert_fired = False
        if status != "ok":
            alert_fired = _fire_memory_alert(
                memory_mb, status, threshold_mb
            )

        logger.info(
            "Memory check: %.0f MB (status=%s, alert_fired=%s)",
            memory_mb, status, alert_fired,
        )

        return {
            "memory_mb": memory_mb,
            "status": status,
            "alert_fired": alert_fired,
        }

    except Exception as exc:
        logger.exception("Memory check failed: %s", exc)
        return {
            "memory_mb": None,
            "status": "error",
            "alert_fired": False,
            "error": str(exc),
        }


def _fire_memory_alert(
    memory_mb: float, status: str, threshold_mb: int
) -> bool:
    """Send a Slack alert for memory threshold breach.

    Returns True if alert was sent, False if throttled.
    """
    try:
        from utils.tripwires import fire
    except ImportError:
        logger.warning("tripwires module not available")
        return False

    # Build a descriptive message
    hostname = socket.gethostname()
    process_type = os.environ.get("SCHEDULER_ROLE", "unknown")

    emoji_map = {
        "warning": "⚠️",
        "critical": "🔴",
        "catastrophic": "💥",
    }
    emoji = emoji_map.get(status, "⚠️")

    message = (
        f"{emoji} Memory {status.upper()}: "
        f"{memory_mb:.0f}MB on {hostname} ({process_type})"
    )

    # Throttle per level: warning every 1h, critical every 30m, catastrophic every 5m
    if status == "catastrophic":
        min_interval_s = 5 * 60
    elif status == "critical":
        min_interval_s = 30 * 60
    else:  # warning
        min_interval_s = 60 * 60

    key = f"memory_{status}"
    fired = fire(key, message, min_interval_s=min_interval_s)
    logger.info(
        "Memory alert (%s): fired=%s, msg=%r, interval=%ds",
        status, fired, message, min_interval_s,
    )
    return fired


def check_memory_by_process_type() -> dict:
    """Extended check that differentiates web vs worker process memory.

    Useful for diagnosing which process is leaking if both are running.

    Returns dict with process-type specific breakdowns (requires platform support).
    """
    result = check_memory_usage()

    try:
        import psutil
        process = psutil.Process()

        # Include additional process stats for diagnostics
        result["process_type"] = os.environ.get("SCHEDULER_ROLE", "unknown")
        result["num_threads"] = process.num_threads()
        result["num_fds"] = getattr(process, "num_fds", None)  # Linux only
        result["create_time"] = process.create_time()

        # Estimate uptime
        import time
        result["uptime_seconds"] = int(time.time() - process.create_time())

    except Exception as exc:
        result["extended_error"] = str(exc)

    return result
