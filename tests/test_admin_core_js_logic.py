"""Python re-implementations of admin_core.js rendering logic, parametrized.

Source of truth lives in `web/static/admin_core.js` (`_rollupFor`,
`_stateForRegion`, `_activeStatesFromData`, the coverage % computation, and
the "Top untriaged exclusion reasons" panel counting). Re-implementing here
keeps the JS straightforward (no Node test runner needed) while still
protecting against regressions in the routing / coverage math the page
relies on.

If the JS gets edited, mirror the change here. Existing technician/llm-manual
router tests live in tests/test_exclusion_rollups.py.
"""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import pytest

from tests.test_exclusion_rollups import llm_manual_bucket, technician_bucket

REPO_ROOT = Path(__file__).resolve().parent.parent
ROLLUPS_JSON = REPO_ROOT / "config" / "exclusion_rollups.json"


def _load_rollups() -> list[dict]:
    return json.loads(ROLLUPS_JSON.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# _rollupFor — Python mirror of admin_core.js
# ---------------------------------------------------------------------------
def rollup_for(reason: str, title: str, rollups: list[dict]) -> str | None:
    r = (reason or "").lower().strip()
    if r in {"technician", "technicians"}:
        return technician_bucket(title)
    if r in {"llm excluded", "manual excluded"}:
        return llm_manual_bucket(title)
    for ru in rollups:
        if r in (ru.get("exact") or []):
            return ru["label"]
        if any(s and s in r for s in (ru.get("contains") or [])):
            return ru["label"]
    return None


class TestRollupFor:
    def setup_method(self):
        self.rollups = _load_rollups()

    def test_technician_routes_via_title(self):
        assert (
            rollup_for("technician", "Behavior Technician", self.rollups)
            == "Health"
        )
        assert (
            rollup_for("Technicians", "HVAC Technician", self.rollups)
            == "Facilities, Trades, Security & Transportation"
        )

    def test_llm_excluded_routes_via_title(self):
        assert (
            rollup_for("llm excluded", "Swimming Coach", self.rollups)
            == "Athletics & Coaching"
        )
        assert (
            rollup_for("manual excluded", "Bus Driver", self.rollups)
            == "Facilities, Trades, Security & Transportation"
        )

    def test_exact_match_against_rollup_config(self):
        # 'coach' is in the Athletics rollup's exact list
        assert rollup_for("coach", "Football Coach", self.rollups) == "Athletics & Coaching"

    def test_unmatched_reason_returns_none(self):
        # 'totally-unknown-pattern-xyz' shouldn't match any rollup
        assert rollup_for("totally-unknown-pattern-xyz", "Any Title", self.rollups) is None

    def test_empty_reason_returns_none(self):
        assert rollup_for("", "", self.rollups) is None

    def test_reason_is_case_insensitive_and_trimmed(self):
        # 'COACH ' → 'coach' → Athletics
        assert rollup_for("  COACH  ", "Anything", self.rollups) == "Athletics & Coaching"


# ---------------------------------------------------------------------------
# _stateForRegion / _activeStatesFromData — region chip derivation
# ---------------------------------------------------------------------------
COLORADO_REGIONS = {
    "Denver Metro", "Northern Colorado", "Pikes Peak",
    "Western Slope", "Southern Colorado", "Central Mountains", "Southwest",
}
CHICAGO_REGIONS = {"Chicago Suburbs"}
BOSTON_REGIONS = {"Boston Metro"}


def state_for_region(region: str) -> str:
    r = region or ""
    if r in COLORADO_REGIONS:
        return "Colorado"
    if r in CHICAGO_REGIONS:
        return "Chicago"
    if r in BOSTON_REGIONS:
        return "Boston"
    return r  # unmapped → its own state group


def active_states_from_data(excluded_rows: list[dict], wins: dict | None) -> list[str]:
    states: set[str] = set()
    for j in excluded_rows or []:
        s = state_for_region(j.get("region", ""))
        if s:
            states.add(s)
    if wins and isinstance(wins.get("categories"), list):
        for cat in wins["categories"]:
            for t in cat.get("titles") or []:
                s = state_for_region(t.get("region", ""))
                if s:
                    states.add(s)
    known = ["Colorado", "Chicago", "Boston"]
    result = [s for s in known if s in states]
    extras = sorted(s for s in states if s not in known)
    return result + extras


class TestStateForRegion:
    @pytest.mark.parametrize("region,expected", [
        ("Denver Metro", "Colorado"),
        ("Pikes Peak", "Colorado"),
        ("Chicago Suburbs", "Chicago"),
        ("Boston Metro", "Boston"),
        ("", ""),
    ])
    def test_known_regions_map_to_state(self, region, expected):
        assert state_for_region(region) == expected

    def test_unknown_region_falls_back_to_itself(self):
        # Critical invariant: a brand-new region label should appear as its own
        # chip (not get dropped silently).
        assert state_for_region("NYC Metro") == "NYC Metro"


class TestActiveStatesFromData:
    def test_known_states_first_then_extras_alpha(self):
        excluded = [
            {"region": "Denver Metro"},
            {"region": "Boston Metro"},
            {"region": "Chicago Suburbs"},
            {"region": "NYC Metro"},
            {"region": "Atlanta Metro"},
        ]
        out = active_states_from_data(excluded, None)
        # Colorado/Chicago/Boston in fixed order, then alpha for unknowns
        assert out == ["Colorado", "Chicago", "Boston", "Atlanta Metro", "NYC Metro"]

    def test_pulls_from_wins_categories(self):
        wins = {"categories": [
            {"titles": [{"region": "Denver Metro"}, {"region": "Boston Metro"}]}
        ]}
        out = active_states_from_data([], wins)
        assert "Colorado" in out and "Boston" in out

    def test_empty_data_returns_empty_list(self):
        assert active_states_from_data([], None) == []

    def test_unknown_region_appears_as_own_chip(self):
        # Regression guard: don't silently drop a new region label.
        out = active_states_from_data([{"region": "Phoenix Metro"}], None)
        assert "Phoenix Metro" in out


# ---------------------------------------------------------------------------
# Coverage % math — Python mirror
# ---------------------------------------------------------------------------
def coverage_pct_and_band(in_rollup: int, total: int) -> tuple[int, str]:
    pct = round((in_rollup / total) * 100) if total else 100
    if pct >= 85:
        band = "green"
    elif pct >= 70:
        band = "amber"
    else:
        band = "red"
    return pct, band


class TestCoverageMath:
    @pytest.mark.parametrize("in_rollup,total,exp_pct,exp_band", [
        (0, 0, 100, "green"),    # vacuously full coverage when nothing to bucket
        (85, 100, 85, "green"),  # exact green cutoff
        (84, 100, 84, "amber"),
        (70, 100, 70, "amber"),  # exact amber cutoff
        (69, 100, 69, "red"),
        (0, 50, 0, "red"),
        (50, 50, 100, "green"),
    ])
    def test_band_thresholds(self, in_rollup, total, exp_pct, exp_band):
        pct, band = coverage_pct_and_band(in_rollup, total)
        assert pct == exp_pct
        assert band == exp_band


# ---------------------------------------------------------------------------
# Auto-suggester "Top untriaged" — Python mirror
# ---------------------------------------------------------------------------
def top_untriaged_reasons(rows: list[dict], top_n: int = 10) -> list[tuple[str, int]]:
    counts: Counter[str] = Counter()
    for j in rows:
        k = (j.get("_reason") or "").strip()
        if not k:
            continue
        counts[k] += 1
    # Same order semantics as JS: descending by count, take top_n
    return sorted(counts.items(), key=lambda kv: -kv[1])[:top_n]


class TestTopUntriagedReasons:
    def test_counts_grouped_and_sorted(self):
        rows = [
            {"_reason": "registrar"},
            {"_reason": "registrar"},
            {"_reason": "graphic designer"},
            {"_reason": "registrar"},
            {"_reason": "graphic designer"},
            {"_reason": "ombudsperson"},
        ]
        out = top_untriaged_reasons(rows)
        # 'registrar' x3, 'graphic designer' x2, 'ombudsperson' x1
        assert out[0] == ("registrar", 3)
        assert out[1] == ("graphic designer", 2)
        assert out[2] == ("ombudsperson", 1)

    def test_blank_reasons_skipped(self):
        rows = [{"_reason": ""}, {"_reason": "   "}, {"_reason": None}, {"_reason": "real"}]
        out = top_untriaged_reasons(rows)
        assert out == [("real", 1)]

    def test_top_n_cap(self):
        rows = [{"_reason": f"r{i}"} for i in range(15)]
        out = top_untriaged_reasons(rows, top_n=10)
        assert len(out) == 10
