"""Tests for `web.services.salary_tripwire`.

Mock-based — never touches a live DB. Coverage focuses on the regex
parser (lots of format edge cases CO districts use) and the drift
evaluation logic.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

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


# ── Gemini waterfall fallback ──────────────────────────────────────────────

class TestGeminiFallback:
    def setup_method(self):
        # Reset the in-process cache so tests don't bleed
        st._GEMINI_CACHE.clear()

    def test_fallback_returns_none_for_short_text(self, monkeypatch):
        monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
        # 49 chars — under the 50-char minimum
        assert st._gemini_fallback("$50,000 to $80,000") is None

    def test_fallback_returns_none_when_no_api_key(self, monkeypatch):
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        text = "x" * 100  # long enough to pass the length gate
        assert st._gemini_fallback(text) is None

    def test_fallback_caches_results(self, monkeypatch):
        """Second call with the same text shouldn't re-invoke Gemini."""
        monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
        text = (
            "Position: 3rd Grade Teacher. Salary information is available upon "
            "request from HR — please contact the district directly. " * 3
        )
        # Force an explicit None into the cache and verify Gemini isn't
        # called on the second invocation.
        from unittest.mock import patch
        with patch("google.genai.Client") as mock_cls:
            mock_cls.return_value.models.generate_content.return_value.text = "none"
            st._gemini_fallback(text)
            st._gemini_fallback(text)  # cached
        assert mock_cls.call_count <= 1

    def test_fallback_parses_gemini_output(self, monkeypatch):
        monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
        text = "Compensation details available — see HR for placement on schedule. " * 3
        from unittest.mock import patch, MagicMock
        with patch("google.genai.Client") as mock_cls:
            resp = MagicMock()
            resp.text = "55000-95000"
            mock_cls.return_value.models.generate_content.return_value = resp
            rng = st._gemini_fallback(text)
        assert rng is not None
        assert rng.low == 55_000
        assert rng.high == 95_000
        assert "gemini" in rng.raw

    def test_fallback_returns_none_on_unparseable(self, monkeypatch):
        monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
        text = "x" * 100
        from unittest.mock import patch, MagicMock
        with patch("google.genai.Client") as mock_cls:
            resp = MagicMock()
            resp.text = "I think the range is somewhere between fifty and eighty thousand dollars"
            mock_cls.return_value.models.generate_content.return_value = resp
            rng = st._gemini_fallback(text)
        assert rng is None

    def test_fallback_rejects_out_of_band_range(self, monkeypatch):
        """Gemini might return a non-teacher-salary range; reject it."""
        monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
        text = "x" * 100
        from unittest.mock import patch, MagicMock
        with patch("google.genai.Client") as mock_cls:
            resp = MagicMock()
            resp.text = "5000-15000"  # below teacher-salary minimum
            mock_cls.return_value.models.generate_content.return_value = resp
            rng = st._gemini_fallback(text)
        assert rng is None

    def test_waterfall_uses_regex_first(self, monkeypatch):
        """When regex matches cleanly, Gemini should NOT be invoked."""
        from unittest.mock import patch
        with patch("google.genai.Client") as mock_cls:
            rng = st.parse_salary_range_with_fallback(
                "Salary: $50,000 to $80,000 annually"
            )
        assert rng is not None
        assert rng.low == 50_000
        # google.genai.Client should not have been instantiated
        assert mock_cls.call_count == 0

    def test_waterfall_falls_through_to_gemini(self, monkeypatch):
        """When regex returns None, Gemini is invoked."""
        monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
        from unittest.mock import patch, MagicMock
        with patch("google.genai.Client") as mock_cls:
            resp = MagicMock()
            resp.text = "60000-100000"
            mock_cls.return_value.models.generate_content.return_value = resp
            text = (
                "Compensation details: starting at competitive rates, "
                "see CBA for placement on lane and step. " * 3
            )
            rng = st.parse_salary_range_with_fallback(text)
        assert rng is not None
        assert rng.low == 60_000


# ── detect_drift (bulk scanner) ────────────────────────────────────────────

def test_detect_drift_returns_empty_when_no_db():
    """Null DB gracefully returns empty list."""
    assert st.detect_drift(None) == []


def test_detect_drift_returns_empty_for_empty_district_list():
    """When get_districts() returns [], no events are collected."""
    db = MagicMock()
    db.get_districts.return_value = []
    events = st.detect_drift(db)
    assert events == []
    db.get_districts.assert_called_once_with(active_only=True)


def test_detect_drift_collects_events_from_multiple_districts():
    """detect_drift iterates all active districts and collects all events."""
    db = MagicMock()
    # Two active districts
    db.get_districts.return_value = [
        {"name": "Denver Public Schools"},
        {"name": "Jefferson County SD"},
    ]

    # Mock check_district to return different events per district
    with patch.object(st, "check_district") as mock_check:
        mock_check.side_effect = [
            [st.TripwireEvent(
                district="Denver Public Schools",
                title="3rd Grade Teacher",
                posted_low=60_000,
                posted_high=80_000,
                calc_value=50_000,
                drift_kind="below_range",
                diff_pct=-16.67,
            )],
            [
                st.TripwireEvent(
                    district="Jefferson County SD",
                    title="Math Teacher",
                    posted_low=55_000,
                    posted_high=85_000,
                    calc_value=95_000,
                    drift_kind="above_range",
                    diff_pct=11.76,
                ),
                st.TripwireEvent(
                    district="Jefferson County SD",
                    title="Science Teacher",
                    posted_low=50_000,
                    posted_high=75_000,
                    calc_value=40_000,
                    drift_kind="below_range",
                    diff_pct=-20.0,
                ),
            ],
        ]
        events = st.detect_drift(db)

    # Should have 3 total events (1 + 2)
    assert len(events) == 3
    assert events[0].district == "Denver Public Schools"
    assert events[1].district == "Jefferson County SD"
    assert events[2].district == "Jefferson County SD"


def test_detect_drift_gracefully_handles_check_district_failures():
    """If check_district raises for one district, others still run."""
    db = MagicMock()
    db.get_districts.return_value = [
        {"name": "District A"},
        {"name": "District B"},
        {"name": "District C"},
    ]

    with patch.object(st, "check_district") as mock_check:
        # District A succeeds with no drift, B fails, C succeeds with drift
        mock_check.side_effect = [
            [],  # District A: no drift
            RuntimeError("DB connection lost"),  # District B: fails
            [st.TripwireEvent(
                district="District C",
                title="Teacher",
                posted_low=55_000,
                posted_high=75_000,
                calc_value=45_000,
                drift_kind="below_range",
                diff_pct=-18.18,
            )],
        ]
        events = st.detect_drift(db)

    # Should have 1 event from C (A had no drift, B failed and was skipped)
    assert len(events) == 1
    assert events[0].district == "District C"


def test_detect_drift_skips_districts_with_no_name():
    """Districts without a 'name' key are skipped."""
    db = MagicMock()
    db.get_districts.return_value = [
        {"name": "Real District"},
        {},  # No name
        {"name": "Another District"},
    ]

    with patch.object(st, "check_district") as mock_check:
        mock_check.side_effect = [
            [],  # Real District
            [],  # Another District
        ]
        events = st.detect_drift(db)

    # check_district should only be called twice (skipping the empty dict)
    assert mock_check.call_count == 2
