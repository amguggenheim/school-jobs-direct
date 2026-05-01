"""Tests for `artemis.utils.gap_hunter`."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from artemis.utils import gap_hunter as gh


def _fake_db_with_years(years: list[str]):
    """Build a MagicMock db whose salary_rules query returns one row per
    school_year string in the input list."""
    cur = MagicMock()
    cur.fetchall.return_value = [(y,) for y in years]
    ctx = MagicMock()
    ctx.__enter__ = lambda s: cur
    ctx.__exit__ = MagicMock(return_value=False)
    db = MagicMock()
    db._cursor.return_value = ctx
    return db


# ── _parse_school_year_start ───────────────────────────────────────────────

@pytest.mark.parametrize("school_year,expected", [
    ("2024-2025", 2024),
    ("2024-25", 2024),
    ("2024",     2024),
    ("",         None),
    (None,       None),
    ("garbage",  None),
])
def test_parse_school_year_start(school_year, expected):
    assert gh._parse_school_year_start(school_year) == expected


# ── find_year_gaps_for_district ────────────────────────────────────────────

def test_no_gaps_when_consecutive():
    db = _fake_db_with_years(["2019-2020", "2020-2021", "2021-2022", "2022-2023"])
    assert gh.find_year_gaps_for_district(db, "X") == []


def test_single_internal_gap():
    db = _fake_db_with_years(["2019-2020", "2021-2022", "2022-2023"])
    assert gh.find_year_gaps_for_district(db, "X") == [2020]


def test_multiple_internal_gaps():
    db = _fake_db_with_years(["2019-2020", "2021-2022", "2023-2024"])
    assert gh.find_year_gaps_for_district(db, "X") == [2020, 2022]


def test_only_one_year_no_gaps():
    """A single covered year has no internal gaps to fill."""
    db = _fake_db_with_years(["2024-2025"])
    assert gh.find_year_gaps_for_district(db, "X") == []


def test_empty_district_returns_empty():
    """Districts with no salary_rules rows are an initial-acquisition
    case, not a gap-fill case — return []."""
    db = _fake_db_with_years([])
    assert gh.find_year_gaps_for_district(db, "X") == []


def test_blank_district_name_returns_empty():
    assert gh.find_year_gaps_for_district(MagicMock(), "") == []


def test_none_db_returns_empty():
    assert gh.find_year_gaps_for_district(None, "X") == []


def test_gaps_capped_at_max():
    """Districts with many gaps shouldn't blow up the per-year wayback
    iteration count — cap to _MAX_GAPS_PER_DISTRICT."""
    # Cover only the bookend years across 2018-2026 → many internal gaps
    db = _fake_db_with_years(["2018-2019", "2025-2026"])
    gaps = gh.find_year_gaps_for_district(db, "X")
    assert len(gaps) <= gh._MAX_GAPS_PER_DISTRICT


def test_gaps_only_internal_not_future():
    """If a district has 2020 + 2022 covered, the gap is 2021 only —
    NOT future years like 2023, 2024 (those are 'next acquisition'
    territory, not gap-fill)."""
    db = _fake_db_with_years(["2020-2021", "2022-2023"])
    gaps = gh.find_year_gaps_for_district(db, "X")
    assert gaps == [2021]


def test_handles_db_exception():
    db = MagicMock()
    db._cursor.side_effect = Exception("connection refused")
    assert gh.find_year_gaps_for_district(db, "X") == []


def test_floor_year_respected():
    """Pre-2018 covered years aren't surfaced as part of the gap range."""
    db = _fake_db_with_years(["2010-2011", "2024-2025"])
    gaps = gh.find_year_gaps_for_district(db, "X")
    # Only gaps from 2018+ surface (2010 is below floor)
    assert all(y >= gh._FLOOR_YEAR for y in gaps)


# ── gap_aware_target_years ─────────────────────────────────────────────────

def test_gap_aware_includes_recent_years_by_default():
    db = _fake_db_with_years(["2019-2020", "2020-2021"])
    years = gh.gap_aware_target_years(db, "X")
    cy = gh._current_year()
    assert cy in years or (cy - 1) in years


def test_gap_aware_excludes_recent_when_flag_off():
    db = _fake_db_with_years(["2019-2020", "2020-2021"])
    years = gh.gap_aware_target_years(db, "X", include_recent=False)
    cy = gh._current_year()
    # Just gaps, no recent injection
    assert cy not in years
    assert (cy - 1) not in years


def test_gap_aware_returns_sorted_unique():
    db = _fake_db_with_years(["2019-2020", "2021-2022", "2023-2024"])
    years = gh.gap_aware_target_years(db, "X")
    assert years == sorted(set(years))


def test_gap_aware_combines_internal_gaps_and_recent():
    db = _fake_db_with_years(["2019-2020", "2021-2022"])
    years = gh.gap_aware_target_years(db, "X")
    assert 2020 in years  # internal gap
    cy = gh._current_year()
    assert cy in years    # recent
