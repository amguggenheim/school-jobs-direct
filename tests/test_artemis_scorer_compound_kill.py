"""Compound kill-word rescue: holy-grail / strong-match keywords in the
same URL as a kill word should soften the kill from -1000 to -100 so that
genuine relevance can win.

Post-2026-05-01 (URL-tier-to-filter refactor): URL alone no longer adds
positive points. The compound-rescue still works — it softens the URL kill
from -1000 to -80 — but rich-tier (filename + title + snippet) needs to
contribute the positive signal that overcomes the softened kill. In every
real call site, filename is derived from the URL basename; we mirror that
here by passing filename explicitly.
"""
from __future__ import annotations

import pytest

from artemis.utils.scorer import score


def _basename(url: str) -> str:
    """Mirror score_url's filename extraction so tests use the same
    rich-tier signal that production callers do."""
    path = url.split("?", 1)[0].rstrip("/")
    return path.rsplit("/", 1)[-1] if "/" in path else path


@pytest.mark.parametrize(
    "url, expect_positive",
    [
        # Compound: "bus" kill rescued by "salary" strong-match.
        ("https://example.com/files/bus_driver_salary_schedule.pdf", True),
        # Pure noise: kill word with no positive signal — relevance gate
        # returns 0 (no salary keyword).
        ("https://example.com/files/bus_route_2024.pdf", False),
        # No relevance keyword anywhere — relevance gate returns 0.
        ("https://example.com/files/personnel_report.pdf", False),
    ],
)
def test_compound_kill_rescue(url, expect_positive):
    s = score(url=url, filename=_basename(url), year="2024")
    if expect_positive:
        assert s > 0, f"expected positive, got {s} for {url}"
    else:
        assert s <= 0, f"expected non-positive, got {s} for {url}"


def test_personnel_report_scores_zero_not_negative():
    """No kill, no relevance — gate should return exactly 0."""
    url = "https://example.com/files/personnel_report.pdf"
    s = score(url=url, filename=_basename(url), year="2024")
    assert s == 0


def test_bus_route_with_relevance_still_killed_hard():
    """A bus URL that DOES somehow contain a relevance keyword in
    rich-text but has NO holy/strong-match in the URL itself should
    retain the full -1000 URL kill."""
    # 'teacher' in rich snippet passes relevance gate; URL kill is "bus".
    # URL has no holy-grail or strong-match → full hard kill applies.
    url = "https://example.com/files/bus_route_2024.pdf"
    s = score(
        url=url,
        filename=_basename(url),
        snippet="teacher transportation notice",
        year="2024",
    )
    assert s < -300


def test_bus_driver_salary_compound_strong_positive():
    """Concrete sanity check on the rescue case."""
    url = "https://example.com/files/bus_driver_salary_schedule.pdf"
    s = score(
        url=url,
        filename=_basename(url),
        year="2024",
    )
    assert s > 0


@pytest.mark.parametrize(
    "url,title,year,expect",
    [
        # Case 1: URL-only mental — rich tier empty, URL kill should hold
        ("https://example.com/files/certified_mental_salary.pdf", "", "2024", "below_gate"),
        # Case 2: NASTY — rich title with year + doc-type, kill must still hold
        ("https://example.com/files/certified_mental_salary.pdf",
         "Certified Mental Salary Schedule 2024-2025", "2024", "below_gate"),
        # Case 3: Bus driver URL with no rich text — legitimate niche doc, must score > 0
        ("https://example.com/files/bus_driver_salary_schedule.pdf", "", "2024", "positive"),
        # Case 4: mental in title with stipend phrasing — auditor says we don't want these
        ("https://example.com/files/mental_health_stipend_2024.pdf",
         "Teacher Mental Health Stipend Schedule", "2024", "below_gate"),
    ],
    ids=["url_mental_only", "rich_mental_nasty", "bus_driver_url_only", "mental_in_title"],
)
def test_compound_kill_full_scorer_parametrized(url, title, year, expect):
    from artemis.config import MIN_DOWNLOAD_SCORE
    from artemis.utils.scorer import score
    s = score(url=url, filename=_basename(url), title=title, year=year)
    if expect == "below_gate":
        assert s < MIN_DOWNLOAD_SCORE, f"{url!r} title={title!r}: expected <{MIN_DOWNLOAD_SCORE}, got {s}"
    elif expect == "positive":
        assert s > 0, f"{url!r}: expected >0, got {s}"
