"""Brevo SMTP email sender."""

import logging
import os
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

logger = logging.getLogger(__name__)

_BREVO_SMTP_HOST = "smtp-relay.sendinblue.com"
_BREVO_SMTP_PORT = 587
_FROM_NAME = "OneBoard Alerts"
_FROM_ADDRESS = os.environ.get("EMAIL_FROM", "alerts@oneboardk12.com")


def send_email(
    to_address: str,
    subject: str,
    html_body: str,
) -> bool:
    """Send an HTML email via Brevo SMTP relay.

    Reads BREVO_SMTP_USER and BREVO_SMTP_KEY from the environment.
    Returns True on success, False otherwise.
    """
    brevo_user = os.environ.get("BREVO_SMTP_USER")
    brevo_key = os.environ.get("BREVO_SMTP_KEY")
    if not brevo_user or not brevo_key:
        logger.error(
            "Brevo credentials not configured. Set BREVO_SMTP_USER and BREVO_SMTP_KEY."
        )
        return False

    if not to_address:
        logger.error("send_email called with empty to_address.")
        return False

    msg = MIMEMultipart("alternative")
    msg["From"] = f"{_FROM_NAME} <{_FROM_ADDRESS}>"
    msg["To"] = to_address
    msg["Subject"] = subject
    msg.attach(MIMEText(html_body, "html"))

    try:
        with smtplib.SMTP(_BREVO_SMTP_HOST, _BREVO_SMTP_PORT) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(brevo_user, brevo_key)
            server.sendmail(_FROM_ADDRESS, to_address, msg.as_string())

        logger.info("Email sent to %s", to_address)
        return True

    except smtplib.SMTPAuthenticationError:
        logger.error(
            "Brevo SMTP authentication failed. Check BREVO_SMTP_USER and BREVO_SMTP_KEY."
        )
        return False
    except Exception as exc:
        logger.error("Failed to send email to %s: %s", to_address, exc)
        return False
