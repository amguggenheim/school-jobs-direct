"""Per-number audit provenance tests for Comp Lab analyses.

Each analysis must return an `audit: dict[str, str]` mapping every
formatted dollar/percent string it cites in the narrative to a
human-readable explanation. The frontend renderer surfaces these as
tooltips on `.audit-num` spans, so:

  1. Every analysis result includes an `audit` key (a dict).
  2. Audit keys appear verbatim in the rendered narrative.
  3. Audit values are non-empty strings.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from web.services import comp_lab  # noqa: E402


# ---------------------------------------------------------------------------
# Fixture: stub out DB-touching helpers so analyses run with synthetic data
# ---------------------------------------------------------------------------

def _fake_salary_at(district: str, sy, exp: int, lane: str) -> int:
    """Deterministic salary: $40k base + $1k/exp + lane bump."""
    lane_bump = {"BA": 0, "MA": 4000, "MA+30": 6000, "PhD": 8000}.get(lane, 2000)
    district_bump = {"Denver Public Schools": 5000}.get(district, 0)
    return 40_000 + exp * 1_000 + lane_bump + district_bump


@pytest.fixture
def patched(monkeypatch):
    """Stub the DB lookup helpers with synthetic, deterministic responses.

    Each analysis only sees these helpers, so we don't need a real DB.
    """
    # School year always resolves to a stable string.
    monkeypatch.setattr(
        comp_lab, "_find_school_year",
        lambda db, name, hint=None: "2024-2025",
    )
    # All districts have 6 years of history (so growth analysis triggers
    # 5-year window).
    monkeypatch.setattr(
        comp_lab, "_all_school_years_for",
        lambda db, name: [
            "2019-2020", "2020-2021", "2021-2022",
            "2022-2023", "2023-2024", "2024-2025",
        ],
    )
    # Salary lookup. Returns (amount, district, sy, lane) — same shape as real fn.
    monkeypatch.setattr(
        comp_lab, "_get_salary_at",
        lambda db, name, sy, exp, lane: (
            _fake_salary_at(name, sy, exp, lane), name, sy or "2024-2025", lane,
        ),
    )
    monkeypatch.setattr(
        comp_lab, "_max_salary_for",
        lambda db, name, sy, lane=None: _fake_salary_at(name, sy, 25, lane or "MA"),
    )
    monkeypatch.setattr(
        comp_lab, "_get_source_url",
        lambda db, name, sy: f"https://example.com/{name.replace(' ', '_')}.pdf",
    )
    monkeypatch.setattr(
        comp_lab, "_get_district_meta",
        lambda db, name: {
            "name": name, "county": "Denver",
            "coli_index": 110 if "Denver" in name else 100, "region": "metro",
        },
    )
    monkeypatch.setattr(
        comp_lab, "_get_stipends",
        lambda db, name, sy: {"nbct": 3000, "bilingual": 1500, "sped": 2500},
    )
    # Lifetime projection — return a flat 30-year list per district.
    monkeypatch.setattr(
        comp_lab, "_project_lifetime",
        lambda db, name, sy, exp_start, lane, horizon=30: [
            _fake_salary_at(name, sy, min(exp_start + i, 25), lane)
            for i in range(horizon)
        ],
    )
    # Stub helpers used by new analyses (time_to_top, step_value_stagnation).
    # Both reach into salary_schedules through their own paths; for the audit
    # tests we just need a non-None response.
    monkeypatch.setattr(
        comp_lab, "_years_to_top_for",
        lambda db, name, sy, lane: 22,
    )
    monkeypatch.setattr(
        comp_lab, "_lane_schedule",
        lambda db, name, sy, lane: {
            yr: _fake_salary_at(name, sy, yr, lane) for yr in range(0, 26)
        },
    )
    # _correlate_job_postings would hit the DB; stub to no-op so audit tests
    # don't blow up. The dedicated correlation test re-stubs this.
    monkeypatch.setattr(
        comp_lab, "_correlate_job_postings",
        lambda db, district, category: None,
    )
    return MagicMock()  # the returned object stands in for the db handle


def _all_analysis_calls(db) -> list[tuple[str, dict]]:
    """Yield (analysis_id, result) for every registered analysis with sane defaults."""
    district = "Denver Public Schools"
    peers = ["Jefferson County Public Schools", "Cherry Creek Schools"]
    out: list[tuple[str, dict]] = []
    for aid, runner in comp_lab.ANALYSIS_RUNNERS.items():
        # Skip alias to avoid duplicate work; semantics are identical.
        if aid == "cagr_vs_peers":
            continue
        kwargs = dict(
            district=district, peers=peers,
            sample_exp=5, sample_lane="MA", year=None, real_wage=False,
        )
        result = runner(db, **kwargs)
        out.append((aid, result))
    return out


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_every_analysis_has_audit_dict(patched):
    """All ten analyses (plus the alias) must include an `audit` dict in their result."""
    for aid, result in _all_analysis_calls(patched):
        assert "audit" in result, f"{aid} missing 'audit' key"
        assert isinstance(result["audit"], dict), \
            f"{aid} 'audit' is not a dict (got {type(result['audit']).__name__})"


def test_audit_keys_appear_in_narrative(patched):
    """Each audit key must appear verbatim somewhere in the narrative text.

    If an audit entry is for a number we never actually cite, the tooltip
    can't fire — kill those entries before they ship.
    """
    for aid, result in _all_analysis_calls(patched):
        if not result.get("data_sufficient", True):
            continue
        narrative = (result.get("narrative_district") or "") + " " + (result.get("narrative_union") or "")
        for key in result["audit"].keys():
            assert key in narrative, (
                f"{aid}: audit key {key!r} does not appear in narrative text. "
                f"Either fix the formatting (must match _fmt_money / _fmt_pct exactly) "
                f"or drop the audit entry."
            )


def test_audit_values_are_nonempty_strings(patched):
    """A blank explanation gives the user nothing — disallow empty values."""
    for aid, result in _all_analysis_calls(patched):
        for key, val in result["audit"].items():
            assert isinstance(val, str), \
                f"{aid}: audit[{key!r}] is {type(val).__name__}, expected str"
            assert val.strip(), f"{aid}: audit[{key!r}] is empty"
