"""
Unit tests for email services.

Run with: pytest tests/test_email_services.py
"""
import pytest
from unittest.mock import MagicMock, patch
from web.services.email_report_builder import EmailReportBuilder
from web.services.email_service import EmailConfig, EmailService


class TestEmailReportBuilder:
    """Test HTML email report building."""

    def test_empty_builder(self):
        """Empty builder should produce empty HTML."""
        builder = EmailReportBuilder()
        html = builder.build()
        assert html == ""

    def test_auto_disabled_section(self):
        """Should build auto-disabled districts section."""
        builder = EmailReportBuilder()
        districts = ["District A", "District B"]
        builder.add_auto_disabled_section(districts)
        html = builder.build()

        assert "Auto-Disabled" in html
        assert "2 District(s)" in html
        assert "District A" in html
        assert "District B" in html

    def test_auto_disabled_section_empty(self):
        """Should skip empty auto-disabled section."""
        builder = EmailReportBuilder()
        builder.add_auto_disabled_section([])
        html = builder.build()

        assert html == ""

    def test_url_updates_section(self):
        """Should build URL updates section."""
        builder = EmailReportBuilder()
        updates = [
            ("District A", "http://old.com", "http://new.com"),
            ("District B", "http://old2.com", "http://new2.com"),
        ]
        builder.add_url_updates_section(updates)
        html = builder.build()

        assert "URL Updates" in html
        assert "2 Redirect(s)" in html
        assert "District A" in html
        assert "http://old.com" in html
        assert "http://new.com" in html

    def test_zero_jobs_section(self):
        """Should build zero jobs health section."""
        builder = EmailReportBuilder()
        districts = ["District A", "District B", "District C"]
        builder.add_zero_jobs_section(districts)
        html = builder.build()

        assert "Scraper Health" in html
        assert "3 Districts Returned 0 Jobs" in html
        assert "District A" in html

    def test_staleness_section(self):
        """Should build staleness alert section."""
        builder = EmailReportBuilder()
        stale = [
            ("District A", 100, 30),  # 70% drop
            ("District B", 50, 20),   # 60% drop
        ]
        builder.add_staleness_section(stale)
        html = builder.build()

        assert "Staleness Alert" in html
        assert "2 Districts With Large Drop" in html
        assert "District A" in html
        assert "-70%" in html
        assert "District B" in html

    def test_health_dashboard_section(self):
        """Should build health dashboard with color-coded status."""
        builder = EmailReportBuilder()
        district_job_counts = {
            "Healthy District": 50,
            "Zero Jobs District": 0,
            "Disabled District": 0,
        }
        district_scrapers = {
            "Healthy District": "api",
            "Zero Jobs District": "browser",
            "Disabled District": "api",
        }
        prev_counts = {"Healthy District": 45}
        zero_job_districts = ["Zero Jobs District"]
        stale_districts = []
        auto_disabled_districts = ["Disabled District"]

        builder.add_health_dashboard_section(
            district_job_counts,
            district_scrapers,
            prev_counts,
            zero_job_districts,
            stale_districts,
            auto_disabled_districts,
        )
        html = builder.build()

        assert "Scraper Health" in html
        assert "50 Total Jobs" in html
        assert "Healthy District" in html
        assert "50 jobs (+5)" in html
        assert "Zero Jobs District" in html
        assert "Disabled District" in html

    def test_exclusion_section(self):
        """Should build exclusion audit table."""
        builder = EmailReportBuilder()
        excluded_jobs = [
            ("Custodian", "District A", "custodian"),
            ("Bus Driver", "District B", "driver"),
        ]
        builder.add_exclusion_section(excluded_jobs)
        html = builder.build()

        assert "Exclusion Audit" in html
        assert "2 Jobs Excluded" in html
        assert "Custodian" in html
        assert "District A" in html
        assert "custodian" in html

    def test_missing_locations_section(self):
        """Should build missing locations table."""
        builder = EmailReportBuilder()
        missing_jobs = [
            ("Teacher", "District A"),
            ("Principal", "District B"),
        ]
        builder.add_missing_locations_section(missing_jobs)
        html = builder.build()

        assert "Missing Locations" in html
        assert "2 Jobs" in html
        assert "Teacher" in html
        assert "District A" in html

    def test_aged_out_section(self):
        """Should build aged-out jobs table."""
        builder = EmailReportBuilder()
        aged_out_jobs = [
            {"title": "Teacher", "district": "District A", "date": "2025-01-01"},
            {"title": "Principal", "district": "District A", "date": "2025-01-02"},
        ]
        builder.add_aged_out_section(aged_out_jobs)
        html = builder.build()

        assert "Aged Out" in html
        assert "2 Job(s) Hidden" in html
        assert "Teacher" in html
        assert "2025-01-01" in html

    def test_subscribers_section(self):
        """Should build subscriber snapshot table."""
        builder = EmailReportBuilder()
        subscribers = [
            {"email": "user1@example.com", "frequency": "daily", "created_at": "2025-01-01"},
            {"email": "user2@example.com", "frequency": "weekly", "created_at": "2025-01-15"},
        ]
        builder.add_subscribers_section(subscribers)
        html = builder.build()

        assert "Subscriber Snapshot" in html
        assert "2 Active" in html
        assert "user1@example.com" in html
        assert "daily" in html

    def test_build_subject(self):
        """Should build dynamic subject line."""
        builder = EmailReportBuilder()
        subject = builder.build_subject(
            auto_disabled=["A"],
            url_updated=[("B", "old", "new")],
            zero_jobs=["C", "D"],
            stale=[("E", 100, 40)],
            excluded=[("F", "G", "H")],
            missing_locs=[("I", "J")],
            aged_out=[{"title": "K"}],
        )

        assert "OneBoard - Scrape Audit" in subject
        assert "1 auto-disabled" in subject
        assert "1 URL updated" in subject
        assert "2 scrapers down" in subject
        assert "1 stale" in subject
        assert "1 excluded" in subject
        assert "1 missing location" in subject
        assert "1 aged out" in subject

    def test_build_subject_all_clear(self):
        """Should return 'All Clear' when no issues."""
        builder = EmailReportBuilder()
        subject = builder.build_subject(
            auto_disabled=[],
            url_updated=[],
            zero_jobs=[],
            stale=[],
            excluded=[],
            missing_locs=[],
            aged_out=[],
        )

        assert subject == "OneBoard - Scrape Audit (All Clear)"

    def test_chaining(self):
        """Should support method chaining."""
        builder = EmailReportBuilder()
        html = (
            builder
            .add_auto_disabled_section(["District A"])
            .add_zero_jobs_section(["District B"])
            .add_exclusion_section([("Job", "District", "term")])
            .build()
        )

        assert "Auto-Disabled" in html
        assert "0 Jobs" in html
        assert "Exclusion Audit" in html

    # ------------------------------------------------------------------
    # Empty-guard branches: passing [] returns self without adding section
    # ------------------------------------------------------------------

    def test_url_updates_empty_no_section(self):
        builder = EmailReportBuilder()
        builder.add_url_updates_section([])
        assert builder.build() == ""

    def test_zero_jobs_empty_no_section(self):
        builder = EmailReportBuilder()
        builder.add_zero_jobs_section([])
        assert builder.build() == ""

    def test_staleness_empty_no_section(self):
        builder = EmailReportBuilder()
        builder.add_staleness_section([])
        assert builder.build() == ""

    def test_health_dashboard_empty_no_section(self):
        builder = EmailReportBuilder()
        builder.add_health_dashboard_section({}, {}, {}, [], [], [])
        assert builder.build() == ""

    def test_exclusion_empty_no_section(self):
        builder = EmailReportBuilder()
        builder.add_exclusion_section([])
        assert builder.build() == ""

    def test_missing_locations_empty_no_section(self):
        builder = EmailReportBuilder()
        builder.add_missing_locations_section([])
        assert builder.build() == ""

    def test_aged_out_empty_no_section(self):
        builder = EmailReportBuilder()
        builder.add_aged_out_section([])
        assert builder.build() == ""

    def test_subscribers_empty_no_section(self):
        builder = EmailReportBuilder()
        builder.add_subscribers_section([])
        assert builder.build() == ""

    def test_health_dashboard_stale_yellow_status(self):
        """Stale district should show yellow status with drop percentage."""
        builder = EmailReportBuilder()
        builder.add_health_dashboard_section(
            district_job_counts={"Stale District": 40},
            district_scrapers={"Stale District": "api"},
            prev_counts={"Stale District": 100},
            zero_job_districts=[],
            stale_districts=[("Stale District", 100, 40)],
            auto_disabled_districts=[],
        )
        html = builder.build()
        assert "Stale District" in html
        assert "40 jobs (-60%)" in html


class TestEmailConfig:
    """Test email configuration from environment."""

    @patch.dict("os.environ", {
        "GMAIL_ADDRESS": "test@gmail.com",
        "GMAIL_APP_PASSWORD": "password123",
        "ADMIN_EMAIL": "admin@example.com"
    })
    def test_configured(self):
        """Should load from environment variables."""
        config = EmailConfig()
        assert config.gmail_address == "test@gmail.com"
        assert config.gmail_password == "password123"
        assert config.admin_email == "admin@example.com"
        assert config.is_configured() is True

    @patch.dict("os.environ", {}, clear=True)
    def test_not_configured(self):
        """Should detect missing credentials."""
        config = EmailConfig()
        assert config.is_configured() is False

    @patch.dict("os.environ", {
        "GMAIL_ADDRESS": "test@gmail.com",
        "GMAIL_APP_PASSWORD": "password123",
    }, clear=True)
    def test_default_admin_email(self):
        """Should default admin email to gmail address when ADMIN_EMAIL is not set."""
        config = EmailConfig()
        assert config.admin_email == "test@gmail.com"


class TestEmailService:
    """Test email sending service."""

    def test_send_email_not_configured(self):
        """Should skip sending when credentials missing."""
        config = EmailConfig()
        config.gmail_address = None
        service = EmailService(config)

        result = service.send_html_email("Test", "<html>Test</html>")
        assert result is False

    @patch("web.services.email_service.smtplib.SMTP_SSL")
    @patch.dict("os.environ", {
        "GMAIL_ADDRESS": "test@gmail.com",
        "GMAIL_APP_PASSWORD": "password123"
    })
    def test_send_email_success(self, mock_smtp):
        """Should send email successfully."""
        mock_server = MagicMock()
        mock_smtp.return_value.__enter__.return_value = mock_server

        service = EmailService()
        result = service.send_html_email("Test Subject", "<html>Body</html>")

        assert result is True
        mock_server.login.assert_called_once()
        mock_server.sendmail.assert_called_once()

    @patch("web.services.email_service.smtplib.SMTP_SSL")
    @patch.dict("os.environ", {
        "GMAIL_ADDRESS": "test@gmail.com",
        "GMAIL_APP_PASSWORD": "password123"
    })
    def test_send_email_smtp_error(self, mock_smtp):
        """Should handle SMTP errors gracefully."""
        mock_smtp.return_value.__enter__.side_effect = Exception("SMTP error")

        service = EmailService()
        result = service.send_html_email("Test", "<html>Test</html>")

        assert result is False

    @patch("web.services.email_service.smtplib.SMTP_SSL")
    @patch.dict("os.environ", {
        "GMAIL_ADDRESS": "test@gmail.com",
        "GMAIL_APP_PASSWORD": "password123"
    })
    def test_send_scrape_audit_email_no_content(self, mock_smtp):
        """Should skip audit email when no content."""
        service = EmailService()
        result = service.send_scrape_audit_email(
            excluded_jobs=[],
            missing_location_jobs=[],
            zero_job_districts=[],
            district_job_counts={},
        )

        assert result is False
        mock_smtp.assert_not_called()

    @patch("web.services.email_service.smtplib.SMTP_SSL")
    @patch.dict("os.environ", {
        "GMAIL_ADDRESS": "test@gmail.com",
        "GMAIL_APP_PASSWORD": "password123"
    })
    def test_send_scrape_audit_email_with_content(self, mock_smtp):
        """Audit emails are temporarily disabled — should return False."""
        mock_server = MagicMock()
        mock_smtp.return_value.__enter__.return_value = mock_server

        service = EmailService()
        result = service.send_scrape_audit_email(
            excluded_jobs=[("Job", "District", "term")],
        )

        assert result is False
        mock_server.sendmail.assert_not_called()

    def test_format_from_address(self):
        """Should format sender with friendly name."""
        formatted = EmailService._format_from_address("test@gmail.com")
        assert formatted == "OneBoard K12 <test@gmail.com>"
