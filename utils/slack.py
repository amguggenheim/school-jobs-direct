"""Shared Slack incoming-webhook helper.

Reads SLACK_WEBHOOK_URL from the environment. If unset, all calls are
no-ops. Used by scrape_anomaly, gemini_budget, scraper_diagnostics,
and anywhere else that needs to ping admin.
"""
from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)


def notify(text: str) -> None:
    """Post a message to the configured Slack webhook. No-op if unset.

    Suppressed in staging (STAGING=true) — otherwise staging deploys would
    double-post every alert into the shared production Slack channel.
    """
    if os.environ.get("STAGING", "").lower() in ("true", "1"):
        logger.info("[STAGING] Slack notify suppressed: %s", text[:120])
        return
    url = os.environ.get("SLACK_WEBHOOK_URL", "")
    if not url:
        return
    try:
        import requests
        resp = requests.post(url, json={"text": text}, timeout=10)
        if resp.status_code >= 300:
            logger.warning("Slack webhook returned %d", resp.status_code)
    except Exception as exc:
        logger.warning("Slack webhook failed: %s", exc)
