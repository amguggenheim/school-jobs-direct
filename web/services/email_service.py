"""
Email service - handles SMTP communication and email sending.

Separated from HTML building and business logic for clean separation of concerns.
"""
import logging
import os
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any, Dict, List, Optional, Tuple

from .email_report_builder import EmailReportBuilder

logger = logging.getLogger(__name__)


class EmailConfig:
    """Email configuration from environment variables."""

    def __init__(self):
        self.gmail_address = os.environ.get("GMAIL_ADDRESS")
        self.gmail_password = os.environ.get("GMAIL_APP_PASSWORD")
        self.admin_email = os.environ.get("ADMIN_EMAIL", self.gmail_address)

    def is_configured(self) -> bool:
        """Check if email credentials are properly configured."""
        return bool(self.gmail_address and self.gmail_password)


class EmailService:
    """
    Handles email sending via Gmail SMTP.

    Responsibilities:
    - Configure SMTP connection
    - Send HTML emails
    - Format sender address
    - Handle connection errors
    """

    def __init__(self, config: Optional[EmailConfig] = None):
        self.config = config or EmailConfig()

    def send_html_email(
        self,
        subject: str,
        html_body: str,
        to_address: Optional[str] = None
    ) -> bool:
        """
        Send an HTML email via Gmail SMTP.

        Args:
            subject: Email subject line
            html_body: HTML email body
            to_address: Recipient (defaults to admin email)

        Returns:
            True if sent successfully, False otherwise
        """
        if not self.config.is_configured():
            logger.warning("Gmail credentials not configured; skipping email.")
            return False

        to_address = to_address or self.config.admin_email

        try:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            msg["From"] = self._format_from_address(self.config.gmail_address)
            msg["To"] = to_address
            msg.attach(MIMEText(html_body, "html"))

            with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
                server.login(self.config.gmail_address, self.config.gmail_password)
                server.sendmail(
                    self.config.gmail_address,
                    to_address,
                    msg.as_string()
                )

            logger.info("Sent email to %s: %s", to_address, subject)
            return True

        except Exception as exc:
            logger.error("Failed to send email: %s", exc)
            return False

    def send_scrape_audit_email(
        self,
        excluded_jobs: List[Tuple[str, str, str]],
        missing_location_jobs: Optional[List[Tuple[str, str]]] = None,
        zero_job_districts: Optional[List[str]] = None,
        district_job_counts: Optional[Dict[str, int]] = None,
        stale_districts: Optional[List[Tuple[str, int, int]]] = None,
        auto_disabled_districts: Optional[List[str]] = None,
        url_updated_districts: Optional[List[Tuple[str, str, str]]] = None,
        district_scrapers: Optional[Dict[str, str]] = None,
        prev_counts: Optional[Dict[str, int]] = None,
        aged_out_jobs: Optional[List[Dict]] = None,
        subscribers: Optional[List[Dict]] = None,
    ) -> bool:
        """
        Send comprehensive scrape audit email to admin.

        Uses EmailReportBuilder to construct HTML sections,
        then sends via SMTP.
        """
        # Audit emails temporarily disabled
        logger.info("Audit emails disabled — skipping.")
        return False

        # Normalize None to empty collections
        missing_location_jobs = missing_location_jobs or []
        zero_job_districts = zero_job_districts or []
        district_job_counts = district_job_counts or {}
        stale_districts = stale_districts or []
        auto_disabled_districts = auto_disabled_districts or []
        url_updated_districts = url_updated_districts or []
        district_scrapers = district_scrapers or {}
        prev_counts = prev_counts or {}
        aged_out_jobs = aged_out_jobs or []
        subscribers = subscribers or []

        # Check if there's anything to report
        has_content = (
            excluded_jobs
            or missing_location_jobs
            or zero_job_districts
            or district_job_counts
            or stale_districts
            or auto_disabled_districts
            or url_updated_districts
            or aged_out_jobs
        )

        if not has_content:
            logger.info("No audit content to report — skipping email.")
            return False

        # Build HTML report using EmailReportBuilder
        builder = EmailReportBuilder()
        builder.add_auto_disabled_section(auto_disabled_districts)
        builder.add_url_updates_section(url_updated_districts)
        builder.add_zero_jobs_section(zero_job_districts)
        builder.add_staleness_section(stale_districts)
        builder.add_health_dashboard_section(
            district_job_counts,
            district_scrapers,
            prev_counts,
            zero_job_districts,
            stale_districts,
            auto_disabled_districts,
        )
        builder.add_exclusion_section(excluded_jobs)
        builder.add_missing_locations_section(missing_location_jobs)
        builder.add_aged_out_section(aged_out_jobs)
        builder.add_subscribers_section(subscribers)

        html_body = builder.build()
        subject = builder.build_subject(
            auto_disabled_districts,
            url_updated_districts,
            zero_job_districts,
            stale_districts,
            excluded_jobs,
            missing_location_jobs,
            aged_out_jobs,
        )

        return self.send_html_email(subject, html_body)

    @staticmethod
    def _format_from_address(email: str) -> str:
        """Format sender address with friendly name."""
        return f"OneBoard K12 <{email}>"
