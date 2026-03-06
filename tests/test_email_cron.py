"""Tests for web/services/email_cron.py — subscriber alerts and daily stats."""
from __future__ import annotations

import logging
from unittest.mock import MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# 1. send_subscriber_emails — no subscribers → early return
# ---------------------------------------------------------------------------
@patch("web.services.email_cron._brevo_send")
@patch("web.services.email_cron._get_app")
def test_subscriber_emails_no_subscribers(mock_get_app, mock_send, caplog):
    from web.services.email_cron import send_subscriber_emails

    app = MagicMock()
    app.db.get_active_subscribers.return_value = []
    mock_get_app.return_value = app

    with caplog.at_level(logging.INFO, logger="school_jobs_direct"):
        send_subscriber_emails()

    assert "No active subscribers" in caplog.text
    mock_send.assert_not_called()


# ---------------------------------------------------------------------------
# 2. send_subscriber_emails — subscribers with matching jobs → emails sent
# ---------------------------------------------------------------------------
@patch("web.services.email_cron._brevo_send", return_value=True)
@patch("web.services.email_cron._get_app")
def test_subscriber_emails_with_matching_jobs(mock_get_app, mock_send, caplog):
    from web.services.email_cron import send_subscriber_emails

    app = MagicMock()
    app.BASE_URL = "https://oneboardk12.com"
    app._build_email_html.return_value = "<html>jobs</html>"
    sub = {"email": "teacher@example.com", "unsubscribe_token": "tok123"}
    app.db.get_active_subscribers.return_value = [sub]
    app.db.get_jobs_for_subscriber.return_value = [
        {"title": "Math Teacher", "district": "Denver"},
        {"title": "Science Teacher", "district": "Aurora"},
    ]
    mock_get_app.return_value = app

    with caplog.at_level(logging.INFO, logger="school_jobs_direct"):
        send_subscriber_emails()

    mock_send.assert_called_once()
    call_args = mock_send.call_args
    assert call_args[0][0] == "teacher@example.com"
    assert "2 new job listings" in call_args[0][1]
    assert "Sent notification email" in caplog.text


# ---------------------------------------------------------------------------
# 3. send_subscriber_emails — subscriber with no matching jobs → skipped
# ---------------------------------------------------------------------------
@patch("web.services.email_cron._brevo_send")
@patch("web.services.email_cron._get_app")
def test_subscriber_emails_no_matching_jobs(mock_get_app, mock_send):
    from web.services.email_cron import send_subscriber_emails

    app = MagicMock()
    sub = {"email": "nojobs@example.com", "unsubscribe_token": "tok"}
    app.db.get_active_subscribers.return_value = [sub]
    app.db.get_jobs_for_subscriber.return_value = []
    mock_get_app.return_value = app

    send_subscriber_emails()

    mock_send.assert_not_called()


# ---------------------------------------------------------------------------
# 4. send_subscriber_emails — exception loading subscribers → logs error
# ---------------------------------------------------------------------------
@patch("web.services.email_cron._brevo_send")
@patch("web.services.email_cron._get_app")
def test_subscriber_emails_load_exception(mock_get_app, mock_send, caplog):
    from web.services.email_cron import send_subscriber_emails

    app = MagicMock()
    app.db.get_active_subscribers.side_effect = RuntimeError("DB down")
    mock_get_app.return_value = app

    with caplog.at_level(logging.ERROR, logger="school_jobs_direct"):
        send_subscriber_emails()

    assert "Could not load subscribers" in caplog.text
    mock_send.assert_not_called()


# ---------------------------------------------------------------------------
# 5. send_subscriber_emails — exception sending individual email → continues
# ---------------------------------------------------------------------------
@patch("web.services.email_cron._brevo_send")
@patch("web.services.email_cron._get_app")
def test_subscriber_emails_send_exception_continues(mock_get_app, mock_send, caplog):
    from web.services.email_cron import send_subscriber_emails

    app = MagicMock()
    app.BASE_URL = "https://oneboardk12.com"
    app._build_email_html.side_effect = RuntimeError("template broken")
    sub1 = {"email": "fail@example.com", "unsubscribe_token": "t1"}
    sub2 = {"email": "ok@example.com", "unsubscribe_token": "t2"}
    app.db.get_active_subscribers.return_value = [sub1, sub2]
    app.db.get_jobs_for_subscriber.return_value = [{"title": "Teacher"}]
    mock_get_app.return_value = app

    with caplog.at_level(logging.ERROR, logger="school_jobs_direct"):
        send_subscriber_emails()

    assert "Failed to send email to fail@example.com" in caplog.text
    assert "Failed to send email to ok@example.com" in caplog.text
    mock_send.assert_not_called()


# ---------------------------------------------------------------------------
# 6. send_daily_stats_email — no ADMIN_EMAIL → early return
# ---------------------------------------------------------------------------
@patch.dict("os.environ", {}, clear=True)
@patch("web.services.email_cron._brevo_send")
@patch("web.services.email_cron._get_app")
def test_daily_stats_no_admin_email(mock_get_app, mock_send, caplog):
    from web.services.email_cron import send_daily_stats_email

    # Ensure ADMIN_EMAIL is absent
    import os
    os.environ.pop("ADMIN_EMAIL", None)

    with caplog.at_level(logging.WARNING, logger="school_jobs_direct"):
        send_daily_stats_email()

    assert "ADMIN_EMAIL not configured" in caplog.text
    mock_send.assert_not_called()


# ---------------------------------------------------------------------------
# 7. send_daily_stats_email — successful send with all stats
# ---------------------------------------------------------------------------
@patch.dict("os.environ", {"ADMIN_EMAIL": "admin@example.com"})
@patch("web.services.email_cron._brevo_send", return_value=True)
@patch("web.services.email_cron._get_app")
def test_daily_stats_successful_send(mock_get_app, mock_send, caplog):
    from web.services.email_cron import send_daily_stats_email

    app = MagicMock()
    db = app.db
    db.count_jobs_since.return_value = 100
    db.count_active_districts.return_value = 50
    db.count_subscribers.return_value = 25
    db.get_pageview_stats.return_value = {"total_pageviews": 5000, "unique_visitors": 1200}

    # Mock cursor for new signups query
    mock_cursor = MagicMock()
    mock_cursor.__enter__ = MagicMock(return_value=mock_cursor)
    mock_cursor.__exit__ = MagicMock(return_value=False)
    mock_cursor.fetchone.return_value = (3,)
    db._cursor.return_value = mock_cursor

    # Scraper health — no errors
    db.get_district_intelligence.return_value = {}
    app._last_scrape_result = MagicMock()
    app._last_scrape_result.district_errors = {}

    # Districts list
    db.get_districts.return_value = [
        {"name": "Denver", "scraper": "applitrack", "active": True},
        {"name": "Aurora", "scraper": "redrover", "active": False},
    ]

    mock_get_app.return_value = app

    with caplog.at_level(logging.INFO, logger="school_jobs_direct"):
        send_daily_stats_email()

    mock_send.assert_called_once()
    call_args = mock_send.call_args[0]
    assert call_args[0] == "admin@example.com"
    assert "OneBoard Daily Stats" in call_args[1]
    html = call_args[2]
    assert "5000" in html  # total pageviews
    assert "1200" in html  # unique visitors
    assert "Denver" in html
    assert "Aurora" in html
    assert "Disabled" in html
    assert "Sent daily stats email" in caplog.text


# ---------------------------------------------------------------------------
# 8. send_daily_stats_email — exception during stats gathering → logs error
# ---------------------------------------------------------------------------
@patch.dict("os.environ", {"ADMIN_EMAIL": "admin@example.com"})
@patch("web.services.email_cron._brevo_send")
@patch("web.services.email_cron._get_app")
def test_daily_stats_exception(mock_get_app, mock_send, caplog):
    from web.services.email_cron import send_daily_stats_email

    app = MagicMock()
    app.db.count_jobs_since.side_effect = RuntimeError("DB error")
    mock_get_app.return_value = app

    with caplog.at_level(logging.ERROR, logger="school_jobs_direct"):
        send_daily_stats_email()

    assert "Failed to send daily stats email" in caplog.text
    mock_send.assert_not_called()


# ---------------------------------------------------------------------------
# 9. send_daily_stats_email — scraper health with errors and silent failures
# ---------------------------------------------------------------------------
@patch.dict("os.environ", {"ADMIN_EMAIL": "admin@example.com"})
@patch("web.services.email_cron._brevo_send", return_value=True)
@patch("web.services.email_cron._get_app")
def test_daily_stats_scraper_health_issues(mock_get_app, mock_send):
    from web.services.email_cron import send_daily_stats_email

    app = MagicMock()
    db = app.db
    db.count_jobs_since.return_value = 50
    db.count_active_districts.return_value = 10
    db.count_subscribers.return_value = 5
    db.get_pageview_stats.return_value = {"total_pageviews": 100, "unique_visitors": 40}

    mock_cursor = MagicMock()
    mock_cursor.__enter__ = MagicMock(return_value=mock_cursor)
    mock_cursor.__exit__ = MagicMock(return_value=False)
    mock_cursor.fetchone.return_value = (0,)
    db._cursor.return_value = mock_cursor

    # District intelligence with a silent failure
    db.get_district_intelligence.return_value = {
        "Broken District": {"silent_failure": False},
        "Silent District": {"silent_failure": True},
        "Good District": {"silent_failure": False},
    }

    # _last_scrape_result with an error for "Broken District"
    scrape_result = MagicMock()
    scrape_result.district_errors = {"Broken District": "Timeout after 30s"}
    app._last_scrape_result = scrape_result

    db.get_districts.return_value = [{"name": "Broken District", "scraper": "applitrack", "active": True}]
    mock_get_app.return_value = app

    send_daily_stats_email()

    mock_send.assert_called_once()
    call_args = mock_send.call_args[0]
    subject = call_args[1]
    html = call_args[2]

    # Subject should have warning emoji prefix due to errors
    assert subject.startswith("\u26a0\ufe0f ")

    # HTML should contain scraper issues section
    assert "Scraper Issues" in html
    assert "Broken District" in html
    assert "Timeout after 30s" in html
    assert "Silent District" in html
    assert "Silent failure" in html
