"""Tests for `web.services.salary_tripwire`.

Mock-based — never touches a live DB. Coverage focuses on the regex
parser (lots of format edge cases CO districts use) and the drift
evaluation logic.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from web.services import salary_tripwire as st


# ── parse_salary_range ────────────────────────────────────────────────────

def test_parse_basic_dollar_range():
    out = st.parse_salary_range("Salary range: $50,000 - $80,000 annually")
    assert out is not None
    assert out.low == 50_000
    assert out.high == 80_000


def test_parse_em_dash_range():
    out = st.parse_salary_range("$50,000 — $80,000")
    assert out is not None
    assert out.low == 50_000


def test_parse_en_dash_range():
    out = st.parse_salary_range("$50,000 – $80,000")
    assert out is not None
    assert out.low == 50_000


def test_parse_to_keyword_range():
    out = st.parse_salary_range("$50,000 to $80,000")
    assert out is not None
    assert out.low == 50_000


def test_parse_k_suffix():
    out = st.parse_salary_range("$50K to $80K")
    assert out is not None
    assert out.low == 50_000
    assert out.high == 80_000


def test_parse_k_suffix_lowercase():
    out = st.parse_salary_range("$50k - $80k")
    assert out is not None
    assert out.low == 50_000


def test_parse_no_dollar_on_high_side():
    """Some postings only put the $ on the first number: '$50,000 - 80,000'."""
    out = st.parse_salary_range("$50,000 - 80,000")
    assert out is not None
    assert out.low == 50_000
    assert out.high == 80_000


def test_parse_decimal_amounts():
    out = st.parse_salary_range("$50,000.00 - $80,000.50")
    assert out is not None
    assert out.low == 50_000
    assert out.high == 80_000


def test_parse_returns_none_for_no_match():
    assert st.parse_salary_range("No salary information here.") is None


def test_parse_returns_none_for_empty_input():
    assert st.parse_salary_range("") is None
    assert st.parse_salary_range(None) is None


def test_parse_rejects_below_minimum():
    """A range starting below the min teacher salary is suspicious — likely
    parsed an unrelated $ amount."""
    out = st.parse_salary_range("Application fee: $10 to $25")
    assert out is None


def test_parse_rejects_above_maximum():
    """Above-max ranges (admin salaries, etc.) shouldn't match."""
    out = st.parse_salary_range("$250,000 to $400,000")
    assert out is None


def test_parse_rejects_unordered_range():
    """High < low is malformed — drop it rather than swap."""
    out = st.parse_salary_range("$80,000 - $50,000")  # weird order
    assert out is None


def test_parse_rejects_suspiciously_wide_range():
    """A 100K+ spread is almost certainly two unrelated $ amounts."""
    out = st.parse_salary_range("$30,000 to $180,000")
    assert out is None


def test_parse_picks_first_valid_range_when_multiple():
    """A description with two ranges (e.g. salary + benefits cap) returns
    the first valid one — matches the practical pattern (range comes first)."""
    out = st.parse_salary_range("Salary $50,000 to $80,000. Stipend $1,000 to $5,000.")
    assert out is not None
    assert out.low == 50_000


# ── evaluate_drift ────────────────────────────────────────────────────────

def test_drift_within_range():
    posted = st.PostedRange(low=50_000, high=80_000, raw="$50K-$80K")
    kind, diff = st.evaluate_drift(posted, 65_000)
    assert kind == "within"
    assert diff == 0.0


def test_drift_below_range():
    posted = st.PostedRange(low=50_000, high=80_000, raw="$50K-$80K")
    kind, diff = st.evaluate_drift(posted, 45_000)
    assert kind == "below_range"
    # 45K vs 50K low is -10%
    assert diff == -10.0


def test_drift_above_range():
    posted = st.PostedRange(low=50_000, high=80_000, raw="$50K-$80K")
    kind, diff = st.evaluate_drift(posted, 90_000)
    assert kind == "above_range"
    # 90K vs 80K high is +12.5%
    assert diff == 12.5


def test_drift_at_low_bound_is_within():
    posted = st.PostedRange(low=50_000, high=80_000, raw="$50K-$80K")
    kind, _ = st.evaluate_drift(posted, 50_000)
    assert kind == "within"


def test_drift_at_high_bound_is_within():
    posted = st.PostedRange(low=50_000, high=80_000, raw="$50K-$80K")
    kind, _ = st.evaluate_drift(posted, 80_000)
    assert kind == "within"


def test_drift_zero_calc_returns_below_range():
    """A 0 calc value should surface as below_range so it shows up in
    reports rather than slipping through a "within" bucket."""
    posted = st.PostedRange(low=50_000, high=80_000, raw="$50K-$80K")
    kind, diff = st.evaluate_drift(posted, 0)
    assert kind == "below_range"
    assert diff == -100.0


# ── _looks_classroom_teacher ──────────────────────────────────────────────

def test_classroom_teacher_accepts_teacher_titles():
    assert st._looks_classroom_teacher("3rd Grade Teacher") is True
    assert st._looks_classroom_teacher("Certified Math Teacher") is True
    assert st._looks_classroom_teacher("Licensed Special Ed Teacher") is True


def test_classroom_teacher_rejects_admin():
    assert st._looks_classroom_teacher("Elementary Principal") is False
    assert st._looks_classroom_teacher("Director of Curriculum") is False


def test_classroom_teacher_rejects_specialist():
    """Specialist roles often have different salary structures."""
    assert st._looks_classroom_teacher("Reading Specialist") is False


def test_classroom_teacher_rejects_substitute():
    assert st._looks_classroom_teacher("Substitute Teacher") is False


def test_classroom_teacher_rejects_blank():
    assert st._looks_classroom_teacher("") is False
    assert st._looks_classroom_teacher(None) is False


# ── check_district (integration) ──────────────────────────────────────────

def _fake_db_cursor(rows):
    """Build a MagicMock db whose _cursor() yields a cursor with `rows`."""
    cur = MagicMock()
    cur.fetchall.return_value = rows
    cur.fetchone.return_value = ("2024-2025",)
    ctx = MagicMock()
    ctx.__enter__ = lambda s: cur
    ctx.__exit__ = MagicMock(return_value=False)
    db = MagicMock()
    db._cursor.return_value = ctx
    return db, cur


def test_check_district_returns_empty_when_no_jobs():
    db, _ = _fake_db_cursor([])
    events = st.check_district(db, "Denver Public Schools")
    assert events == []


def test_check_district_returns_empty_for_blank_inputs():
    assert st.check_district(None, "X") == []
    assert st.check_district(MagicMock(), "") == []


def test_check_district_skips_non_teacher_titles():
    db, cur = _fake_db_cursor([
        ("Director of Curriculum", "Salary $90,000 to $130,000"),
        ("Substitute Teacher",     "Salary $15K to $25K"),
    ])
    # _calc_sample_value will be called next via cur.fetchone — provide a
    # plausible salary
    cur.fetchone.return_value = (60_000,)
    events = st.check_district(db, "Denver Public Schools")
    assert events == []


def test_check_district_flags_drift_when_calc_below_posted():
    """Posted $60-80K, calc says $45K → flagged below_range."""
    db, cur = _fake_db_cursor([
        ("3rd Grade Teacher", "Salary range: $60,000 to $80,000 annually"),
    ])
    # First _cursor() returns the jobs query, second returns school_year,
    # third returns the calc value. fetchone is called twice (year + calc).
    cur.fetchone.side_effect = [
        ("2024-2025",),  # most recent active year
        (45_000,),       # calc result
    ]
    events = st.check_district(db, "Denver Public Schools")
    assert len(events) == 1
    assert events[0].drift_kind == "below_range"
    assert events[0].calc_value == 45_000
    assert events[0].posted_low == 60_000
