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
# 6. send_daily_stats_email — no SLACK_WEBHOOK_URL → digest builds but slack
# helper is a no-op. The job no longer hard-depends on ADMIN_EMAIL since the
# admin pulse migrated from Brevo to Slack.
# ---------------------------------------------------------------------------
@patch.dict("os.environ", {}, clear=True)
@patch("utils.slack.notify")
@patch("web.services.email_cron._get_app")
def test_daily_stats_no_admin_email(mock_get_app, mock_slack, caplog):
    from web.services.email_cron import send_daily_stats_email

    app = MagicMock()
    db = app.db
    db.count_jobs_since.return_value = 0
    db.count_active_districts.return_value = 0
    db.count_subscribers.return_value = 0
    db.get_pageview_stats.return_value = {"total_pageviews": 0, "unique_visitors": 0}
    mock_cursor = MagicMock()
    mock_cursor.__enter__ = MagicMock(return_value=mock_cursor)
    mock_cursor.__exit__ = MagicMock(return_value=False)
    mock_cursor.fetchone.return_value = (0,)
    mock_cursor.fetchall.return_value = []
    db._cursor.return_value = mock_cursor
    db.get_district_intelligence.return_value = {}
    db.get_districts.return_value = []
    db.get_zombie_repair_districts.return_value = []
    db.find_near_duplicate_jobs.return_value = []
    app._last_scrape_result = None
    app._last_scrape_timestamp = None
    mock_get_app.return_value = app

    send_daily_stats_email()

    # Slack digest is the new delivery path — even with no ADMIN_EMAIL the
    # daily pulse should still post.
    mock_slack.assert_called_once()
    body = mock_slack.call_args.args[0]
    assert "OneBoard Daily Pulse" in body


# ---------------------------------------------------------------------------
# 7. send_daily_stats_email — successful send posts the consolidated Slack
# digest with stats, anomalies, and AI diagnoses.
# ---------------------------------------------------------------------------
@patch.dict("os.environ", {"ADMIN_EMAIL": "admin@example.com"})
@patch("utils.slack.notify")
@patch("web.services.email_cron._get_app")
def test_daily_stats_successful_send(mock_get_app, mock_slack, caplog):
    from web.services.email_cron import send_daily_stats_email

    app = MagicMock()
    db = app.db
    db.count_jobs_since.return_value = 100
    db.count_active_districts.return_value = 50
    db.count_subscribers.return_value = 25
    db.get_pageview_stats.return_value = {"total_pageviews": 5000, "unique_visitors": 1200}

    # Mock cursor — new signups query AND the diagnosis query inside the digest.
    mock_cursor = MagicMock()
    mock_cursor.__enter__ = MagicMock(return_value=mock_cursor)
    mock_cursor.__exit__ = MagicMock(return_value=False)
    mock_cursor.fetchone.return_value = (3,)
    mock_cursor.fetchall.return_value = []
    db._cursor.return_value = mock_cursor

    # Scraper health — no errors
    db.get_district_intelligence.return_value = {}
    db.get_zombie_repair_districts.return_value = []
    db.find_near_duplicate_jobs.return_value = []
    app._last_scrape_result = MagicMock()
    app._last_scrape_result.district_errors = {}

    # Districts list
    db.get_districts.return_value = [
        {"name": "Denver", "scraper": "applitrack", "active": True},
        {"name": "Aurora", "scraper": "redrover", "active": False},
    ]

    mock_get_app.return_value = app

    send_daily_stats_email()

    mock_slack.assert_called_once()
    body = mock_slack.call_args.args[0]
    assert "OneBoard Daily Pulse" in body
    # Stats line carries jobs / districts / subs counts
    assert "100 total" in body
    assert "50 districts" in body
    assert "25 subs" in body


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

    # Production logs "Failed to build daily stats summary" when stat
    # gathering blows up before the digest can be assembled.
    assert "Failed to build daily stats summary" in caplog.text
    mock_send.assert_not_called()


# ---------------------------------------------------------------------------
# 9. send_daily_stats_email — scraper health with errors and silent failures
# ---------------------------------------------------------------------------
@patch.dict("os.environ", {"ADMIN_EMAIL": "admin@example.com"})
@patch("utils.slack.notify")
@patch("web.services.email_cron._get_app")
def test_daily_stats_scraper_health_issues(mock_get_app, mock_slack):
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
    mock_cursor.fetchall.return_value = []
    db._cursor.return_value = mock_cursor

    # District intelligence with a silent failure
    db.get_district_intelligence.return_value = {
        "Broken District": {"silent_failure": False},
        "Silent District": {"silent_failure": True},
        "Good District": {"silent_failure": False},
    }
    db.get_zombie_repair_districts.return_value = []
    db.find_near_duplicate_jobs.return_value = []

    # _last_scrape_result with an error for "Broken District"
    scrape_result = MagicMock()
    scrape_result.district_errors = {"Broken District": "Timeout after 30s"}
    app._last_scrape_result = scrape_result

    db.get_districts.return_value = [{"name": "Broken District", "scraper": "applitrack", "active": True}]
    mock_get_app.return_value = app

    send_daily_stats_email()

    mock_slack.assert_called_once()
    body = mock_slack.call_args.args[0]
    # Health summary surfaces the "scraper errors" tag in the digest header
    assert "scraper errors" in body


# ---------------------------------------------------------------------------
# _send_personal_slack_alerts — cross-session regression guards
# ---------------------------------------------------------------------------
# These tests lock in the fixes landed in this branch:
#   - posted_date as datetime object no longer crashes _fmt_job
#   - mixed date formats sort chronologically, not lexicographically
#   - no SLACK_WEBHOOK_URL → early return, no DB work
#   - categories are paginated into separate Slack messages when large


@patch("os.environ", {"SLACK_WEBHOOK_URL": ""})
@patch("web.services.email_cron._get_app")
def test_personal_slack_no_webhook_early_return(mock_get_app):
    from web.services.email_cron import _send_personal_slack_alerts

    app = MagicMock()
    mock_get_app.return_value = app

    _send_personal_slack_alerts()

    # Nothing touches the DB when the webhook is unset
    app.db.get_districts.assert_not_called()


@patch.dict("os.environ", {"SLACK_WEBHOOK_URL": "https://hooks.example.com/x"})
@patch("utils.slack.notify")
@patch("web.services.email_cron._get_app")
def test_personal_slack_handles_datetime_posted_date(mock_get_app, mock_slack):
    """posted_date as a datetime object must not crash _fmt_job."""
    from datetime import datetime, timezone
    from web.services.email_cron import _send_personal_slack_alerts

    app = MagicMock()
    db = app.db
    db.get_districts.return_value = [{"name": "Denver Public Schools", "region": "Denver Metro"}]
    db.get_all_jobs.return_value = [
        {
            "title": "ELA Teacher",
            "district": "Denver Public Schools",
            "url": "https://example.com/1",
            "posted_date": datetime(2026, 4, 15, tzinfo=timezone.utc),
        },
    ]
    mock_get_app.return_value = app

    _send_personal_slack_alerts()

    assert mock_slack.called
    body = mock_slack.call_args.args[0]
    assert "ELA Teacher" in body
    assert "2026-04-15" in body


@patch.dict("os.environ", {"SLACK_WEBHOOK_URL": "https://hooks.example.com/x"})
@patch("utils.slack.notify")
@patch("web.services.email_cron._get_app")
def test_personal_slack_sorts_mixed_date_formats(mock_get_app, mock_slack):
    """ISO ('2026-04-15') and US ('4/17/2026') dates must sort chronologically."""
    from web.services.email_cron import _send_personal_slack_alerts

    app = MagicMock()
    db = app.db
    db.get_districts.return_value = [{"name": "DPS", "region": "Denver Metro"}]
    # ELA + 3 synonyms + 3 admin cats + 1 coach = 8 get_all_jobs calls
    db.get_all_jobs.side_effect = [
        [
            {"title": "OLDEST", "district": "DPS", "url": "u1", "posted_date": "2026-04-10"},
            {"title": "NEWEST", "district": "DPS", "url": "u2", "posted_date": "4/17/2026"},
            {"title": "MIDDLE", "district": "DPS", "url": "u3", "posted_date": "2026-04-14"},
        ],
        [], [], [],      # synonyms
        [], [], [],      # admin cats
        [],              # coach
    ]
    mock_get_app.return_value = app

    _send_personal_slack_alerts()

    body = mock_slack.call_args_list[0].args[0]
    newest_pos = body.index("NEWEST")
    middle_pos = body.index("MIDDLE")
    oldest_pos = body.index("OLDEST")
    assert newest_pos < middle_pos < oldest_pos, "dates should be sorted newest-first"


@patch.dict("os.environ", {"SLACK_WEBHOOK_URL": "https://hooks.example.com/x"})
@patch("utils.slack.notify")
@patch("web.services.email_cron._get_app")
def test_personal_slack_paginates_large_category(mock_get_app, mock_slack):
    """Admin category with >15 jobs must paginate into multiple messages."""
    from web.services.email_cron import _send_personal_slack_alerts

    app = MagicMock()
    db = app.db
    db.get_districts.return_value = [{"name": "DPS", "region": "Denver Metro"}]
    admin_jobs = [
        {"title": f"Admin {i}", "district": "DPS", "url": f"u{i}", "posted_date": "2026-04-10"}
        for i in range(20)
    ]
    db.get_all_jobs.side_effect = [
        [], [], [], [],
        admin_jobs, [], [],
        [],
    ]
    mock_get_app.return_value = app

    _send_personal_slack_alerts()

    admin_calls = [c for c in mock_slack.call_args_list if "Admin" in c.args[0]]
    assert len(admin_calls) >= 2, "should post at least two Admin messages for 20 jobs"
    assert any("pt 1/" in c.args[0] for c in admin_calls)


@patch.dict("os.environ", {"SLACK_WEBHOOK_URL": "https://hooks.example.com/x"})
@patch("web.services.email_cron._get_app")
def test_personal_slack_exception_fires_tripwire(mock_get_app):
    """A crash inside the alert must fire the tripwire, not go silent."""
    from web.services.email_cron import _send_personal_slack_alerts

    app = MagicMock()
    app.db.get_districts.side_effect = RuntimeError("db down")
    mock_get_app.return_value = app

    with patch("utils.tripwires.fire") as mock_fire:
        _send_personal_slack_alerts()

    assert mock_fire.called
    assert mock_fire.call_args.args[0] == "personal_slack_alert_failed"


# ---------------------------------------------------------------------------
# Tripwire telemetry — record_email_send_run is called on every invocation
# ---------------------------------------------------------------------------
@patch("web.services.email_cron._brevo_send", return_value=True)
@patch("web.services.email_cron._get_app")
def test_subscriber_emails_records_telemetry_on_success(mock_get_app, mock_send):
    from web.services.email_cron import send_subscriber_emails

    app = MagicMock()
    app.BASE_URL = "https://oneboardk12.com"
    app._build_email_html.return_value = "<html>jobs</html>"
    app.db.get_active_subscribers.return_value = [
        {"email": "a@x.com", "unsubscribe_token": "t1"},
        {"email": "b@x.com", "unsubscribe_token": "t2"},
    ]
    app.db.get_jobs_for_subscriber.return_value = [{"title": "T", "district": "D"}]
    mock_get_app.return_value = app

    send_subscriber_emails()

    app.db.record_email_send_run.assert_called_once()
    kwargs = app.db.record_email_send_run.call_args.kwargs
    assert kwargs["job_name"] == "subscriber_alerts"
    assert kwargs["subscribers_total"] == 2
    assert kwargs["emails_sent"] == 2
    assert kwargs["emails_failed"] == 0
    assert kwargs["error_message"] == ""


@patch("web.services.email_cron._brevo_send")
@patch("web.services.email_cron._get_app")
def test_subscriber_emails_records_telemetry_when_db_fails(mock_get_app, mock_send):
    from web.services.email_cron import send_subscriber_emails

    app = MagicMock()
    app.db.get_active_subscribers.side_effect = RuntimeError("boom")
    mock_get_app.return_value = app

    send_subscriber_emails()

    # The telemetry write must still fire even though subscribers couldn't load.
    app.db.record_email_send_run.assert_called_once()
    kwargs = app.db.record_email_send_run.call_args.kwargs
    assert kwargs["emails_sent"] == 0
    assert kwargs["subscribers_total"] == 0
    assert "boom" in kwargs["error_message"]


@patch("web.services.email_cron._brevo_send", return_value=False)
@patch("web.services.email_cron._get_app")
def test_subscriber_emails_records_failed_count(mock_get_app, mock_send):
    from web.services.email_cron import send_subscriber_emails

    app = MagicMock()
    app.BASE_URL = "https://oneboardk12.com"
    app._build_email_html.return_value = "<html>jobs</html>"
    app.db.get_active_subscribers.return_value = [
        {"email": "a@x.com", "unsubscribe_token": "t1"},
    ]
    app.db.get_jobs_for_subscriber.return_value = [{"title": "T", "district": "D"}]
    mock_get_app.return_value = app

    send_subscriber_emails()

    kwargs = app.db.record_email_send_run.call_args.kwargs
    assert kwargs["emails_sent"] == 0
    assert kwargs["emails_failed"] == 1
