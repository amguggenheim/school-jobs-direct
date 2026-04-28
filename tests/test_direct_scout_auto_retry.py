"""Tests for `_direct_scout_with_auto_url_retry` in artemis/main.py.

When direct_crawl returns no candidates above MIN_DOWNLOAD_SCORE for a
given hr_salary_url AND the URL isn't just the homepage, we ask
discover_district.find_salary_page() to find a better URL on the same
domain and retry once. The retry URL is used for THIS run only.

Auto-fixes the Aurora/Montrose-class failure mode where the CSV
hr_salary_url points at the wrong page on a live domain.
"""
from __future__ import annotations

from unittest.mock import patch

from artemis.main import _direct_scout_with_auto_url_retry
from artemis.config import MIN_DOWNLOAD_SCORE


def _passing_candidate(url="https://x.org/teacher_salary_2025.pdf"):
    """Build a candidate that scores >= MIN_DOWNLOAD_SCORE."""
    return {
        "url": url,
        "title": "Teacher Salary Schedule 2024-2025",
        "snippet": "Salary Schedules",
        "year": "2025",
        "source": "direct",
    }


def _failing_candidate(url="https://x.org/random.pdf"):
    """Build a candidate that scores below the gate (no salary keyword)."""
    return {
        "url": url,
        "title": "Bus Routes",
        "snippet": "",
        "year": "",
        "source": "direct",
    }


def test_returns_initial_when_passing_candidates_found():
    with patch("artemis.main._run_scout") as mock_scout:
        mock_scout.return_value = [_passing_candidate()]
        result = _direct_scout_with_auto_url_retry(
            "X", "https://x.org", None, "https://x.org/hr/salary",
        )
    assert len(result) == 1
    assert result[0]["title"] == "Teacher Salary Schedule 2024-2025"
    assert mock_scout.call_count == 1  # no retry


def test_skips_retry_when_hr_url_equals_website_url():
    """No alternate URL to try if we're already on the homepage."""
    with patch("artemis.main._run_scout") as mock_scout:
        mock_scout.return_value = [_failing_candidate()]
        result = _direct_scout_with_auto_url_retry(
            "X", "https://x.org", None, "https://x.org",  # same URL
        )
    assert mock_scout.call_count == 1  # no retry
    assert result == [_failing_candidate()]


def test_skips_retry_when_hr_url_empty():
    with patch("artemis.main._run_scout") as mock_scout:
        mock_scout.return_value = [_failing_candidate()]
        result = _direct_scout_with_auto_url_retry(
            "X", "https://x.org", None, "",
        )
    assert mock_scout.call_count == 1


def test_retries_when_no_passing_candidates_and_finds_better_url():
    """Aurora-class case: configured URL bombs, discover finds a better one."""
    initial = [_failing_candidate("https://x.org/careers/random.pdf")]
    retry = [_passing_candidate("https://x.org/hr/teacher_salary.pdf")]
    with patch("artemis.main._run_scout") as mock_scout, \
         patch("scripts.discover_district.find_salary_page") as mock_find, \
         patch("scripts.discover_district._make_session"), \
         patch("scripts.discover_district._Cache"):
        mock_scout.side_effect = [initial, retry]
        mock_find.return_value = "https://x.org/hr/compensation"
        result = _direct_scout_with_auto_url_retry(
            "X", "https://x.org", None, "https://x.org/careers",
        )
    assert mock_scout.call_count == 2
    assert result == retry
    # Confirm the retry was called with the discovered URL, not the original
    second_call_args = mock_scout.call_args_list[1].args
    # _run_scout signature: (district, name, fn, *args). args[3:] are the fn args.
    assert "https://x.org/hr/compensation" in second_call_args


def test_keeps_initial_when_discover_returns_nothing():
    initial = [_failing_candidate()]
    with patch("artemis.main._run_scout") as mock_scout, \
         patch("scripts.discover_district.find_salary_page") as mock_find, \
         patch("scripts.discover_district._make_session"), \
         patch("scripts.discover_district._Cache"):
        mock_scout.return_value = initial
        mock_find.return_value = ""
        result = _direct_scout_with_auto_url_retry(
            "X", "https://x.org", None, "https://x.org/careers",
        )
    assert result == initial
    assert mock_scout.call_count == 1  # no retry actually executed


def test_keeps_initial_when_discover_returns_same_url():
    initial = [_failing_candidate()]
    with patch("artemis.main._run_scout") as mock_scout, \
         patch("scripts.discover_district.find_salary_page") as mock_find, \
         patch("scripts.discover_district._make_session"), \
         patch("scripts.discover_district._Cache"):
        mock_scout.return_value = initial
        mock_find.return_value = "https://x.org/careers"  # same as input
        result = _direct_scout_with_auto_url_retry(
            "X", "https://x.org", None, "https://x.org/careers",
        )
    assert result == initial
    assert mock_scout.call_count == 1


def test_keeps_initial_when_retry_also_fails():
    """If the discovered URL is also a dud, keep the initial (don't make it worse)."""
    initial = [_failing_candidate("https://x.org/careers/random.pdf")]
    retry = [_failing_candidate("https://x.org/staff/notes.pdf")]
    with patch("artemis.main._run_scout") as mock_scout, \
         patch("scripts.discover_district.find_salary_page") as mock_find, \
         patch("scripts.discover_district._make_session"), \
         patch("scripts.discover_district._Cache"):
        mock_scout.side_effect = [initial, retry]
        mock_find.return_value = "https://x.org/staff"
        result = _direct_scout_with_auto_url_retry(
            "X", "https://x.org", None, "https://x.org/careers",
        )
    assert result == initial  # neither passes; keep first


def test_handles_discover_exception():
    initial = [_failing_candidate()]
    with patch("artemis.main._run_scout") as mock_scout, \
         patch("scripts.discover_district.find_salary_page",
               side_effect=RuntimeError("boom")):
        mock_scout.return_value = initial
        result = _direct_scout_with_auto_url_retry(
            "X", "https://x.org", None, "https://x.org/careers",
        )
    assert result == initial
