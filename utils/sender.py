"""Gmail SMTP email sender."""

import logging
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

logger = logging.getLogger(__name__)


def send_email(
    smtp_server: str,
    smtp_port: int,
    from_address: str,
    from_password: str,
    to_address: str,
    subject: str,
    html_body: str,
) -> bool:
    """Send an HTML email via Gmail SMTP.

    Returns True if sent successfully, False otherwise.
    """
    if not from_address or not from_password:
        logger.error(
            "Email credentials not configured. Set GMAIL_ADDRESS and "
            "GMAIL_APP_PASSWORD environment variables."
        )
        return False

    if not to_address:
        to_address = from_address

    msg = MIMEMultipart("alternative")
    msg["From"] = from_address
    msg["To"] = to_address
    msg["Subject"] = subject

    # Attach HTML content
    msg.attach(MIMEText(html_body, "html"))

    try:
        with smtplib.SMTP(smtp_server, smtp_port) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(from_address, from_password)
            server.send_message(msg)

        logger.info(f"Email sent successfully to {to_address}")
        return True

    except smtplib.SMTPAuthenticationError:
        logger.error(
            "Gmail authentication failed. Make sure you're using a Gmail "
            "App Password (not your regular password). See: "
            "https://support.google.com/accounts/answer/185833"
        )
        return False
    except Exception as e:
        logger.error(f"Failed to send email: {e}")
        return False
