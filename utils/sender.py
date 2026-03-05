"""Brevo transactional email sender (HTTP API)."""

import logging
import os

import requests

logger = logging.getLogger(__name__)

_BREVO_API_URL = "https://api.brevo.com/v3/smtp/email"
_FROM_NAME = "OneBoard Alerts"
_FROM_ADDRESS = os.environ.get("EMAIL_FROM", "alerts@oneboardk12.com")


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
        return False

    if not to_address:
        logger.error("send_email called with empty to_address.")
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
            return True
        else:
            logger.error(
                "Brevo API error sending to %s: %s %s",
                to_address, resp.status_code, resp.text,
            )
            return False
    except Exception as exc:
        logger.error("Failed to send email to %s: %s", to_address, exc)
        return False
