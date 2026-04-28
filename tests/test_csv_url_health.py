"""Tests for scripts/csv_url_health.py — the GPS staleness checker."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

from scripts.csv_url_health import _check_one, _walk_csv, main


# ---------------------------------------------------------------------------
# _check_one — per-URL health probe
# ---------------------------------------------------------------------------

def test_check_one_returns_none_on_200():
    with patch("scripts.csv_url_health.requests.head") as mock_head:
        mock_head.return_value.status_code = 200
        assert _check_one("https://x.org") is None


def test_check_one_returns_none_on_redirect():
    with patch("scripts.csv_url_health.requests.head") as mock_head:
        mock_head.return_value.status_code = 301
        assert _check_one("https://x.org") is None


def test_check_one_reports_404():
    with patch("scripts.csv_url_health.requests.head") as mock_head:
        mock_head.return_value.status_code = 404
        result = _check_one("https://x.org/dead")
    assert result == "HTTP 404"


def test_check_one_reports_500():
    with patch("scripts.csv_url_health.requests.head") as mock_head:
        mock_head.return_value.status_code = 503
        result = _check_one("https://x.org")
    assert result == "HTTP 503"


def test_check_one_falls_back_to_get_on_405():
    """Some servers reject HEAD with 405 but serve GET fine."""
    with patch("scripts.csv_url_health.requests.head") as mock_head, \
         patch("scripts.csv_url_health.requests.get") as mock_get:
        mock_head.return_value.status_code = 405
        mock_get_resp = MagicMock()
        mock_get_resp.status_code = 200
        mock_get.return_value = mock_get_resp
        assert _check_one("https://x.org") is None


def test_check_one_falls_back_to_get_on_403():
    with patch("scripts.csv_url_health.requests.head") as mock_head, \
         patch("scripts.csv_url_health.requests.get") as mock_get:
        mock_head.return_value.status_code = 403
        mock_get_resp = MagicMock()
        mock_get_resp.status_code = 200
        mock_get.return_value = mock_get_resp
        assert _check_one("https://x.org") is None


def test_check_one_reports_get_fallback_failure():
    with patch("scripts.csv_url_health.requests.head") as mock_head, \
         patch("scripts.csv_url_health.requests.get") as mock_get:
        mock_head.return_value.status_code = 405
        mock_get_resp = MagicMock()
        mock_get_resp.status_code = 404
        mock_get.return_value = mock_get_resp
        result = _check_one("https://x.org")
    assert result == "HTTP 404"


def test_check_one_handles_connection_error():
    with patch("scripts.csv_url_health.requests.head",
               side_effect=ConnectionError("dns")):
        result = _check_one("https://dead.example.com")
    assert "ConnectionError" in result


def test_check_one_handles_timeout():
    import requests
    with patch("scripts.csv_url_health.requests.head",
               side_effect=requests.exceptions.Timeout("slow")):
        result = _check_one("https://slow.example.com")
    assert "Timeout" in result


def test_check_one_empty_returns_none():
    """Empty URL → not a failure (it's just an unset CSV cell)."""
    assert _check_one("") is None


def test_check_one_adds_https_scheme():
    """Bare-domain entries get scheme prepended."""
    with patch("scripts.csv_url_health.requests.head") as mock_head:
        mock_head.return_value.status_code = 200
        _check_one("x.org")
    call_url = mock_head.call_args.args[0]
    assert call_url.startswith("https://")


# ---------------------------------------------------------------------------
# _walk_csv — full sweep
# ---------------------------------------------------------------------------

def test_walk_csv_missing_file(tmp_path):
    fake = tmp_path / "nonexistent.csv"
    failures = _walk_csv(fake)
    assert len(failures) == 1
    assert failures[0][3] == "FileNotFoundError"


def test_walk_csv_empty_csv_returns_empty(tmp_path):
    csv_file = tmp_path / "empty.csv"
    csv_file.write_text("district,domain,website_url,hr_salary_url\n")
    with patch("scripts.csv_url_health._check_one", return_value=None):
        assert _walk_csv(csv_file) == []


def test_walk_csv_skips_empty_url_cells(tmp_path):
    csv_file = tmp_path / "csv.csv"
    csv_file.write_text(
        "district,domain,website_url,hr_salary_url,boarddocs_url,"
        "diligent_url,boardbook_url\n"
        "Test District,x.org,https://x.org,,,,\n"
    )
    calls = []
    def fake_check(url):
        calls.append(url)
        return None
    with patch("scripts.csv_url_health._check_one", side_effect=fake_check):
        _walk_csv(csv_file)
    # Only `website_url` was populated → exactly 1 check
    assert calls == ["https://x.org"]


def test_walk_csv_collects_all_failures(tmp_path):
    csv_file = tmp_path / "csv.csv"
    csv_file.write_text(
        "district,domain,website_url,hr_salary_url,boarddocs_url,"
        "diligent_url,boardbook_url\n"
        "A,a.org,https://a.org,https://a.org/hr,,,\n"
        "B,b.org,https://b.org,,,,\n"
    )
    def fake_check(url):
        if "a.org/hr" in url:
            return "HTTP 404"
        if "b.org" in url:
            return "ConnectionError"
        return None
    with patch("scripts.csv_url_health._check_one", side_effect=fake_check):
        failures = _walk_csv(csv_file)
    reasons = {(f[0], f[1], f[3]) for f in failures}
    assert ("A", "hr_salary_url", "HTTP 404") in reasons
    assert ("B", "website_url", "ConnectionError") in reasons


# ---------------------------------------------------------------------------
# main — end-to-end exit code + Slack
# ---------------------------------------------------------------------------

def test_main_returns_0_when_clean():
    with patch("scripts.csv_url_health._walk_csv", return_value=[]), \
         patch("scripts.csv_url_health.slack") as mock_slack:
        rc = main()
    assert rc == 0
    mock_slack.assert_not_called()


def test_main_returns_1_and_slacks_when_failures():
    failures = [("Aurora", "hr_salary_url", "https://aurora.org/careers", "HTTP 404")]
    with patch("scripts.csv_url_health._walk_csv", return_value=failures), \
         patch("scripts.csv_url_health.slack") as mock_slack:
        rc = main()
    assert rc == 1
    mock_slack.assert_called_once()
    msg = mock_slack.call_args.args[0]
    assert "Aurora" in msg
    assert "404" in msg
    assert "https://aurora.org/careers" in msg
