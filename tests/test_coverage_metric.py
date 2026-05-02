"""Tests for `web.services.coverage_metric`.

Mock-based — never hits a live DB. Exercises each tier-promotion rule
plus the per-state aggregator.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from web.services import coverage_metric as cm


def _fake_db(salary_rules_rows: list[tuple], schedule_year_count: int = 0):
    """Build a MagicMock db where:
      - the first _cursor() returns salary_rules rows
      - the second _cursor() returns schedule year count
    """
    cur = MagicMock()
    state = {"call": 0}

    def _execute(sql, params=()):
        if "salary_rules" in sql:
            state["call"] = "rules"
        elif "salary_schedules" in sql:
            state["call"] = "schedules"

    def _fetchall():
        if state["call"] == "rules":
            return salary_rules_rows
        return []

    def _fetchone():
        if state["call"] == "schedules":
            return (schedule_year_count,)
        return None

    cur.execute.side_effect = _execute
    cur.fetchall.side_effect = _fetchall
    cur.fetchone.side_effect = _fetchone

    ctx = MagicMock()
    ctx.__enter__ = lambda s: cur
    ctx.__exit__ = MagicMock(return_value=False)
    db = MagicMock()
    db._cursor.return_value = ctx
    return db


# ── compute_district_coverage — tier promotion ─────────────────────────────

def test_l0_blocked_when_no_website():
    db = _fake_db([])
    cov = cm.compute_district_coverage(db, {
        "name": "X", "website_url": "", "active": True, "region": "Denver Metro",
    })
    assert cov.tier == ""  # didn't even hit L0
    assert any("L0" in b for b in cov.blockers)
    assert cov.has_registry is False


def test_l0_reached_with_website_and_active():
    db = _fake_db([])  # no salary rules
    cov = cm.compute_district_coverage(db, {
        "name": "X", "website_url": "https://x.org", "active": True, "region": "Denver Metro",
    })
    # L0 reached, L1 blocked because no salary_rules
    assert cov.tier == cm.TIER_L0_REGISTRY
    assert cov.has_registry is True
    assert any("L1" in b for b in cov.blockers)


def test_l0_blocked_when_inactive():
    db = _fake_db([])
    cov = cm.compute_district_coverage(db, {
        "name": "X", "website_url": "https://x.org", "active": False, "region": "Denver Metro",
    })
    assert cov.tier == ""
    assert any("L0" in b for b in cov.blockers)


def test_l1_reached_with_active_salary_pdf():
    # One active row with source_url populated
    rules = [("2024-2025", "active", "https://x.org/salary.pdf", "", "")]
    db = _fake_db(rules, schedule_year_count=0)
    cov = cm.compute_district_coverage(db, {
        "name": "X", "website_url": "https://x.org", "active": True, "region": "Denver Metro",
    })
    assert cov.has_salary_pdf is True
    # L1 hit; L2 blocked (no CBA) but L3 also blocked (no schedules)
    # Tier should be L1 since L2 is independent and L3 needs schedules
    assert cov.tier == cm.TIER_L1_SALARY


def test_l1_blocked_when_no_active_rows():
    """staged/archived rows don't count toward L1."""
    rules = [("2024-2025", "staged", "https://x.org/salary.pdf", "", "")]
    db = _fake_db(rules, schedule_year_count=0)
    cov = cm.compute_district_coverage(db, {
        "name": "X", "website_url": "https://x.org", "active": True, "region": "Denver Metro",
    })
    assert cov.tier == cm.TIER_L0_REGISTRY
    assert cov.has_salary_pdf is False


def test_l2_reached_via_top_level_cba_pdf_key():
    rules = [("2024-2025", "active", "https://x.org/salary.pdf", "abc123", "")]
    db = _fake_db(rules, schedule_year_count=0)
    cov = cm.compute_district_coverage(db, {
        "name": "X", "website_url": "https://x.org", "active": True, "region": "Denver Metro",
    })
    # L2 hit but L3 blocked (no schedules), so tier reports L2
    assert cov.has_cba_pdf is True
    assert cov.tier == cm.TIER_L2_CBA


def test_l2_reached_via_extra_rules_cba_pdf_key():
    """The CBA can live in extra_rules JSONB; we accept either column."""
    rules = [("2024-2025", "active", "https://x.org/salary.pdf", "", "extra-cba-key")]
    db = _fake_db(rules, schedule_year_count=0)
    cov = cm.compute_district_coverage(db, {
        "name": "X", "website_url": "https://x.org", "active": True, "region": "Denver Metro",
    })
    assert cov.has_cba_pdf is True


def test_l3_reached_when_schedules_present():
    """L3 (calculator works) is independent of L2 (CBA acquired)."""
    rules = [("2024-2025", "active", "https://x.org/salary.pdf", "", "")]
    db = _fake_db(rules, schedule_year_count=1)  # at least 1 schedule year
    cov = cm.compute_district_coverage(db, {
        "name": "X", "website_url": "https://x.org", "active": True, "region": "Denver Metro",
    })
    assert cov.has_schedule_rows is True
    # L3 promotes even without L2 (CBA)
    assert cov.tier == cm.TIER_L3_CALC_WORKS


def test_l4_reached_with_3_plus_historical_years():
    rules = [("2024-2025", "active", "https://x.org/salary.pdf", "abc", "")]
    db = _fake_db(rules, schedule_year_count=3)
    cov = cm.compute_district_coverage(db, {
        "name": "X", "website_url": "https://x.org", "active": True, "region": "Denver Metro",
    })
    assert cov.tier == cm.TIER_L4_HISTORICAL
    assert cov.historical_years == 3


def test_l4_blocked_with_only_2_years():
    rules = [("2024-2025", "active", "https://x.org/salary.pdf", "abc", "")]
    db = _fake_db(rules, schedule_year_count=2)
    cov = cm.compute_district_coverage(db, {
        "name": "X", "website_url": "https://x.org", "active": True, "region": "Denver Metro",
    })
    assert cov.tier == cm.TIER_L3_CALC_WORKS
    assert any("L4" in b for b in cov.blockers)


def test_l5_blocked_until_bargaining_unit_populated():
    """L5 placeholder — currently every L4 district stops at L4 because
    bargaining_unit_type isn't populated yet."""
    rules = [("2024-2025", "active", "https://x.org/salary.pdf", "abc", "")]
    db = _fake_db(rules, schedule_year_count=5)
    cov = cm.compute_district_coverage(db, {
        "name": "X", "website_url": "https://x.org", "active": True, "region": "Denver Metro",
    })
    assert cov.tier == cm.TIER_L4_HISTORICAL
    assert any("L5" in b for b in cov.blockers)


def test_handles_db_exception_gracefully():
    db = MagicMock()
    db._cursor.side_effect = Exception("connection refused")
    cov = cm.compute_district_coverage(db, {
        "name": "X", "website_url": "https://x.org", "active": True, "region": "Denver Metro",
    })
    # Got past L0 but L1 query failed
    assert cov.tier == cm.TIER_L0_REGISTRY
    assert any("query failed" in b.lower() for b in cov.blockers)


# ── _state_from_region ─────────────────────────────────────────────────────

@pytest.mark.parametrize("region,expected", [
    ("Denver Metro",        "Colorado"),
    ("Northern Colorado",   "Colorado"),
    ("Boston Metro",        "Massachusetts"),
    ("Chicago Suburbs",     "Illinois"),
    ("Delaware",            "Delaware"),
    ("",                    ""),
    ("Mars",                ""),  # unknown region
])
def test_state_from_region(region, expected):
    assert cm._state_from_region(region) == expected


# ── _median_tier ───────────────────────────────────────────────────────────

def test_median_tier_picks_middle():
    tiers = [cm.TIER_L0_REGISTRY, cm.TIER_L1_SALARY, cm.TIER_L3_CALC_WORKS]
    assert cm._median_tier(tiers) == cm.TIER_L1_SALARY


def test_median_tier_empty_returns_blank():
    assert cm._median_tier([]) == ""


# ── compute_state_coverage ─────────────────────────────────────────────────

def test_state_coverage_filters_by_region():
    db = MagicMock()
    db.get_districts.return_value = [
        {"name": "A", "website_url": "https://a.org", "active": True, "region": "Denver Metro"},
        {"name": "B", "website_url": "https://b.org", "active": True, "region": "Boston Metro"},
        {"name": "C", "website_url": "https://c.org", "active": True, "region": "Denver Metro"},
    ]
    # Stub out the per-district queries to return empty so all stop at L0
    cur = MagicMock()
    cur.fetchall.return_value = []
    cur.fetchone.return_value = (0,)
    ctx = MagicMock()
    ctx.__enter__ = lambda s: cur
    ctx.__exit__ = MagicMock(return_value=False)
    db._cursor.return_value = ctx

    out = cm.compute_state_coverage(db, state="Colorado")
    # Only A and C (Denver Metro) come through
    names = {d["name"] for d in out["districts"]}
    assert names == {"A", "C"}
    assert out["summary"]["total"] == 2


def test_state_coverage_summary_counts_per_tier():
    db = MagicMock()
    db.get_districts.return_value = [
        {"name": "A", "website_url": "https://a.org", "active": True, "region": "Denver Metro"},
        {"name": "B", "website_url": "https://b.org", "active": True, "region": "Denver Metro"},
        {"name": "C", "website_url": "",              "active": True, "region": "Denver Metro"},
    ]
    cur = MagicMock()
    cur.fetchall.return_value = []
    cur.fetchone.return_value = (0,)
    ctx = MagicMock()
    ctx.__enter__ = lambda s: cur
    ctx.__exit__ = MagicMock(return_value=False)
    db._cursor.return_value = ctx

    out = cm.compute_state_coverage(db, state="Colorado")
    summary = out["summary"]
    assert summary["total"] == 3
    # A + B reach L0; C blocked at "" (no website)
    assert summary[f"count_{cm.TIER_L0_REGISTRY}"] == 2


def test_state_coverage_empty_when_no_districts():
    db = MagicMock()
    db.get_districts.return_value = []
    out = cm.compute_state_coverage(db, state="Colorado")
    assert out["districts"] == []
    assert out["summary"]["total"] == 0
