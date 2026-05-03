"""Future-SY title detection — filters stale "next school year" listings.

`is_future_school_year(title, today)` returns True if the title references
a school year whose start year is later than the current SY's start.

These tests pin a fixed `today` so the fixture survives calendar rollover.
"""

from __future__ import annotations

from datetime import date

import pytest

from utils.text_match import is_future_school_year


# May 2026 → current SY = 2025-2026, start_year = 2025.
TODAY = date(2026, 5, 2)


@pytest.mark.parametrize("title", [
    "Teacher, Bilingual Spanish Required, Pooled - 2026-2027 SY",
    "Teacher - Science 2026-2027 School Year",
    "7th Grade Science Teacher 2026-2027",
    "Teacher - Art School Year 2026 2027",
    "Special Education Program Director (SY26-27)",
    "Math Teacher - Boston International HS (SY26-27)",
    "Teacher (SY2627)",
    "Teacher SY 26-27",
    "Teacher - Music (SY27-28)",  # two SYs out
    "Spanish Teacher 2027-2028",
    "Teacher - History School Year 2026 - 2027",
])
def test_future_sy_detected(title: str) -> None:
    assert is_future_school_year(title, today=TODAY) is True


@pytest.mark.parametrize("title", [
    "Math Teacher",
    "3rd Grade Teacher",
    "Teacher - Bilingual Spanish 2025-2026 SY",   # current SY
    "Teacher 2024-2025 SY",                       # past SY (descriptive)
    "Teacher (SY25-26)",                          # current SY two-digit form
    "Teacher (SY24-25)",                          # past SY two-digit form
    "Teacher 2023-2024",                          # past
    "",                                           # empty
    "Teacher 1999-2000",                          # implausible past
])
def test_not_future_sy(title: str) -> None:
    assert is_future_school_year(title, today=TODAY) is False


def test_aug_rollover() -> None:
    """In August, the current SY rolls forward.

    today = 2026-08-15 → current SY start = 2026 → "2026-2027 SY" is now CURRENT.
    """
    aug = date(2026, 8, 15)
    assert is_future_school_year("Teacher 2026-2027 SY", today=aug) is False
    assert is_future_school_year("Teacher 2027-2028 SY", today=aug) is True


def test_jul_still_previous_sy() -> None:
    """In July, we're still in last year's SY (it ends end of June/July).

    today = 2026-07-30 → current SY start = 2025 → "2026-2027 SY" is FUTURE.
    """
    jul = date(2026, 7, 30)
    assert is_future_school_year("Teacher 2026-2027 SY", today=jul) is True


def test_real_dpsk_complaint() -> None:
    """The literal title that triggered this work."""
    assert (
        is_future_school_year(
            "Teacher, Bilingual Spanish Required, Pooled - 2026-2027 SY",
            today=TODAY,
        )
        is True
    )


def test_records_request_excluded() -> None:
    """A1: Coordinator, Records Request must be excluded by !records request."""
    from utils.config_loader import load_job_titles
    from utils.text_match import get_exclusion_reason

    cats = load_job_titles("config/job_titles.txt")
    reason = get_exclusion_reason("Coordinator, Records Request", cats, "")
    assert reason is not None
    assert "records request" in reason
