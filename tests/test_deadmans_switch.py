"""Tests for scripts/deadmans_switch.py — staleness checks for scrape + email."""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch

import pytest


def _mock_conn(rows):
    """Helper: build a fake psycopg2 connection whose cursor returns `rows` in
    sequence on consecutive fetchone() calls."""
    cursor = MagicMock()
    cursor.fetchone.side_effect = rows
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cursor
    return conn


@patch("scripts.deadmans_switch.psycopg2.connect")
def test_email_freshness_table_missing_no_alert(mock_connect, monkeypatch):
    """First deploy after this feature: table doesn't exist yet. Don't false-alert."""
    monkeypatch.setenv("DATABASE_URL", "postgres://x")
    from scripts import deadmans_switch
    mock_connect.return_value = _mock_conn([(None,)])  # to_regclass → NULL
    assert deadmans_switch.check_email_freshness() is None


@patch("scripts.deadmans_switch.psycopg2.connect")
def test_email_freshness_no_rows_alerts(mock_connect, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgres://x")
    from scripts import deadmans_switch
    mock_connect.return_value = _mock_conn([("email_send_runs",), (None,)])
    msg = deadmans_switch.check_email_freshness()
    assert msg is not None and "no subscriber_alerts row" in msg


@patch("scripts.deadmans_switch.psycopg2.connect")
def test_email_freshness_recent_run_no_alert(mock_connect, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgres://x")
    from scripts import deadmans_switch
    recent = datetime.now(timezone.utc) - timedelta(hours=1)
    mock_connect.return_value = _mock_conn([("email_send_runs",), (recent,)])
    assert deadmans_switch.check_email_freshness() is None


@patch("scripts.deadmans_switch.psycopg2.connect")
def test_email_freshness_stale_alerts(mock_connect, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgres://x")
    from scripts import deadmans_switch
    stale = datetime.now(timezone.utc) - timedelta(hours=30)
    mock_connect.return_value = _mock_conn([("email_send_runs",), (stale,)])
    msg = deadmans_switch.check_email_freshness()
    assert msg is not None and "No subscriber email cron in" in msg


@patch("scripts.deadmans_switch.psycopg2.connect")
def test_email_freshness_db_unreachable_silent(mock_connect, monkeypatch):
    """If DB is unreachable, the scrape-freshness check already alerts; this one
    stays silent to avoid duplicate Slack noise."""
    monkeypatch.setenv("DATABASE_URL", "postgres://x")
    from scripts import deadmans_switch
    mock_connect.side_effect = Exception("dns fail")
    assert deadmans_switch.check_email_freshness() is None


def test_email_freshness_no_db_url_silent(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    from scripts import deadmans_switch
    assert deadmans_switch.check_email_freshness() is None


@patch("scripts.deadmans_switch.psycopg2.connect")
def test_unsubscribe_tokens_all_present_no_alert(mock_connect, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgres://x")
    from scripts import deadmans_switch
    mock_connect.return_value = _mock_conn([(0,)])
    assert deadmans_switch.check_unsubscribe_tokens() is None


@patch("scripts.deadmans_switch.psycopg2.connect")
def test_unsubscribe_tokens_some_missing_alerts(mock_connect, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgres://x")
    from scripts import deadmans_switch
    mock_connect.return_value = _mock_conn([(3,)])
    msg = deadmans_switch.check_unsubscribe_tokens()
    assert msg is not None and "3 active subscriber" in msg


@patch("scripts.deadmans_switch.psycopg2.connect")
def test_unsubscribe_tokens_db_unreachable_silent(mock_connect, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgres://x")
    from scripts import deadmans_switch
    mock_connect.side_effect = Exception("dns fail")
    assert deadmans_switch.check_unsubscribe_tokens() is None
