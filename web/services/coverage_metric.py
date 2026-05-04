"""Coverage metric — turns Artemis acquisition stats into a defensible
infrastructure metric.

Reviewer-3's framing (2026-05-01 LLM review): "Did we find it?" is the
wrong question. The right question is "Did we fail correctly to find
it?" — provable absence vs missing data.

Six tiers, ascending in product value:

  L0  Registry        — district has a verified website + active=True
  L1  Salary acquired — current-year salary PDF in salary_rules.source_url
  L2  CBA acquired    — current-year CBA in cba_pdf_key OR extra_rules
  L3  Calc works      — salary_schedules has rows for current school year
                         (the calculator actually returns a number for this
                          district)
  L4  Historical depth — salary_schedules has 3+ distinct school years
                         (year-over-year trend works)
  L5  Multi-unit      — covered for ≥2 bargaining units (teacher + classified
                         OR teacher + admin etc.) — placeholder until
                         bargaining_unit_type is populated

For each district we compute the highest tier achieved and the reason
each next tier is blocked. Per-state summary aggregates: count at each
tier + median tier + percent that hit L3 (= calculator works).

Defensibility: L1/L2 are scraper metrics ("we have the PDF"); L3 is
where the product becomes useful (calculator gives a number). L4 is
where it becomes hard to replicate (3 years of historical depth means
3 acquisition cycles, can't be redone in a weekend). The published
coverage metric should report L3 as headline, with L4 as the moat.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Optional

logger = logging.getLogger(__name__)


# Public constants — also used by tests + admin UI
TIER_L0_REGISTRY     = "L0_registry"
TIER_L1_SALARY       = "L1_salary"
TIER_L2_CBA          = "L2_cba"
TIER_L3_CALC_WORKS   = "L3_calc_works"
TIER_L4_HISTORICAL   = "L4_historical"
TIER_L5_MULTI_UNIT   = "L5_multi_unit"

_TIER_ORDER = [
    TIER_L0_REGISTRY, TIER_L1_SALARY, TIER_L2_CBA,
    TIER_L3_CALC_WORKS, TIER_L4_HISTORICAL, TIER_L5_MULTI_UNIT,
]

# Minimum number of distinct school_years in salary_schedules for L4.
_L4_HISTORICAL_YEARS = 3


@dataclass
class DistrictCoverage:
    name: str
    region: str = ""
    state: str = ""
    tier: str = ""           # highest tier achieved (e.g. "L3_calc_works")
    blockers: list[str] = field(default_factory=list)
    # Diagnostic fields (helpful for the admin UI drill-down)
    has_registry:    bool = False
    has_salary_pdf:  bool = False
    has_cba_pdf:     bool = False
    has_schedule_rows: bool = False
    historical_years: int = 0
    bargaining_units: int = 0  # placeholder — counts distinct types

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "region": self.region,
            "state": self.state,
            "tier": self.tier,
            "blockers": self.blockers,
            "has_registry":    self.has_registry,
            "has_salary_pdf":  self.has_salary_pdf,
            "has_cba_pdf":     self.has_cba_pdf,
            "has_schedule_rows": self.has_schedule_rows,
            "historical_years": self.historical_years,
            "bargaining_units": self.bargaining_units,
        }


def _is_present(v) -> bool:
    return bool(v) and str(v).strip() != ""


def _name_variants(name: str) -> list[str]:
    """Return likely name variants used across districts/salary_rules tables.

    Drift happens because the districts table tends to use full formal
    names ("Boulder Valley School District") while salary_rules tends to
    use short forms ("Boulder Valley SD"). Try a curated set of
    transformations so the coverage metric finds the same district under
    either spelling.
    """
    if not name:
        return []
    variants = {name}
    # School District ↔ SD ↔ Schools
    swaps = [
        (" School District", " SD"),
        (" School District", " Schools"),
        (" Schools", " School District"),
        (" Schools", ""),
        (" SD", " School District"),
        (" SD", " Schools"),
        (" SD", ""),
    ]
    for a, b in swaps:
        if a in name:
            variants.add(name.replace(a, b))
    # Trim common trailing tokens
    for tail in (" District", " Public Schools"):
        if name.endswith(tail):
            variants.add(name[: -len(tail)])
    return [v.strip() for v in variants if v.strip()]


def compute_district_coverage(db, district_row: dict) -> DistrictCoverage:
    """Compute the tier achieved by one district + diagnostic flags.

    `district_row` must include at minimum {name, region, ...}. The
    function does its own DB lookups for salary state.
    """
    name = (district_row.get("name") or "").strip()
    cov = DistrictCoverage(
        name=name,
        region=district_row.get("region") or "",
        state=_state_from_region(district_row.get("region") or ""),
    )
    if not name:
        cov.blockers.append("missing district name")
        return cov

    # ── L0: registry verified ──────────────────────────────────────────
    cov.has_registry = bool(
        _is_present(district_row.get("website_url"))
        and district_row.get("active", True)
    )
    if cov.has_registry:
        cov.tier = TIER_L0_REGISTRY
    else:
        cov.blockers.append("L0: missing website_url or inactive")
        return cov

    # ── Pull salary state — try every likely name variant ──────────────
    # The districts table and salary_rules table drift in naming
    # convention ("Boulder Valley School District" vs "Boulder Valley SD"),
    # so a literal join misses ~10 CO districts that actually have data.
    # Until district_aliases is fully reconciled, try variants in-memory.
    variants = _name_variants(name)
    salary_match_name = name
    rules_rows: list = []
    try:
        with db._cursor() as cur:
            for variant in variants:
                cur.execute(
                    """SELECT school_year, status, source_url, cba_pdf_key,
                              COALESCE(extra_rules->>'cba_pdf_key', '') AS extra_cba
                         FROM salary_rules
                        WHERE district_name = %s""",
                    (variant,),
                )
                fetched = cur.fetchall()
                if fetched:
                    rules_rows = fetched
                    salary_match_name = variant
                    break
    except Exception as exc:
        logger.warning("coverage_metric: salary_rules query failed for %s: %s",
                       name, exc)
        cov.blockers.append("L1+: salary_rules query failed")
        return cov

    # Active rows only — staged/archived don't count toward live calc
    active_rows = [
        r for r in rules_rows
        if (r[1] if isinstance(r, (list, tuple)) else r.get("status")) == "active"
    ]

    # ── L1: salary acquired ────────────────────────────────────────────
    cov.has_salary_pdf = any(
        _is_present(r[2] if isinstance(r, (list, tuple)) else r.get("source_url"))
        for r in active_rows
    )
    if cov.has_salary_pdf:
        cov.tier = TIER_L1_SALARY
    else:
        cov.blockers.append("L1: no active salary_rules with source_url")
        return cov

    # ── L2: CBA acquired ───────────────────────────────────────────────
    cov.has_cba_pdf = any(
        _is_present(r[3] if isinstance(r, (list, tuple)) else r.get("cba_pdf_key"))
        or _is_present(r[4] if isinstance(r, (list, tuple)) else r.get("extra_cba"))
        for r in active_rows
    )
    if cov.has_cba_pdf:
        cov.tier = TIER_L2_CBA
    else:
        cov.blockers.append("L2: no CBA pdf_key on any active row")
        # Don't early-return — L3 is independent of L2

    # ── L3: calculator works (schedule rows present) ───────────────────
    # Use the same matched name found in salary_rules — keeps district→
    # salary lookup consistent across name-drift cases.
    try:
        with db._cursor() as cur:
            cur.execute(
                """SELECT COUNT(DISTINCT school_year) FROM salary_schedules
                    WHERE district_name = %s""",
                (salary_match_name,),
            )
            row = cur.fetchone()
            historical_count = int(row[0] if row else 0)
    except Exception as exc:
        logger.warning("coverage_metric: salary_schedules query failed for %s: %s",
                       name, exc)
        historical_count = 0

    cov.historical_years = historical_count
    cov.has_schedule_rows = historical_count >= 1

    if cov.has_schedule_rows:
        # Calculator works for this district. Promote to L3 even if L2
        # missing — calc validity is independent of CBA presence.
        if _tier_index(cov.tier) < _tier_index(TIER_L3_CALC_WORKS):
            cov.tier = TIER_L3_CALC_WORKS
    else:
        cov.blockers.append("L3: no salary_schedules rows (calc returns nothing)")
        return cov

    # ── L4: historical depth ───────────────────────────────────────────
    if historical_count >= _L4_HISTORICAL_YEARS:
        cov.tier = TIER_L4_HISTORICAL
    else:
        cov.blockers.append(
            f"L4: only {historical_count} distinct school_year(s) "
            f"(need ≥{_L4_HISTORICAL_YEARS})"
        )
        return cov

    # ── L5: multi-unit coverage (placeholder) ──────────────────────────
    # Placeholder until bargaining_unit_type column is populated. For
    # now, every L4 district reports L4 as ceiling — L5 awaits the
    # charter expansion work.
    cov.bargaining_units = 1  # only teacher unit captured currently
    cov.blockers.append("L5: bargaining_unit_type not yet populated (deferred)")

    return cov


def compute_state_coverage(db, *, state: str = "") -> dict:
    """Aggregate per-state coverage across all active districts.

    Returns:
      {
        "state": str,
        "districts": [<DistrictCoverage.to_dict()>, ...],
        "summary": {
          "total": int,
          "L0": int, "L1": int, ..., "L5": int,
          "median_tier": str,
          "pct_calc_works": float,  # share that hit L3+
          "pct_historical": float,  # share that hit L4+
        }
      }

    `state` filter is applied via region match (e.g. "Colorado" matches
    Denver Metro / Northern Colorado / etc.) — empty string returns all.
    """
    try:
        all_districts = db.get_districts(active_only=True)
    except Exception as exc:
        logger.warning("coverage_metric: get_districts failed: %s", exc)
        return {"state": state, "districts": [], "summary": {"total": 0}}

    if state:
        target = state.lower().strip()
        all_districts = [
            d for d in all_districts
            if _state_from_region(d.get("region") or "").lower() == target
        ]

    coverages = [compute_district_coverage(db, d) for d in all_districts]

    # Summary
    counts = {t: 0 for t in _TIER_ORDER}
    for c in coverages:
        if c.tier:
            counts[c.tier] = counts.get(c.tier, 0) + 1

    total = len(coverages)
    # Cumulative counts for "X reached at least tier T"
    at_or_above: dict[str, int] = {}
    running = 0
    for t in reversed(_TIER_ORDER):
        running += counts.get(t, 0)
        at_or_above[t] = running

    pct_calc = (at_or_above.get(TIER_L3_CALC_WORKS, 0) / total * 100) if total else 0.0
    pct_hist = (at_or_above.get(TIER_L4_HISTORICAL, 0) / total * 100) if total else 0.0

    median_tier = _median_tier([c.tier for c in coverages]) if coverages else ""

    summary = {
        "total": total,
        "median_tier": median_tier,
        "pct_calc_works": round(pct_calc, 1),
        "pct_historical": round(pct_hist, 1),
        **{f"count_{t}": counts.get(t, 0) for t in _TIER_ORDER},
        **{f"at_or_above_{t}": at_or_above.get(t, 0) for t in _TIER_ORDER},
    }

    return {
        "state": state,
        "districts": [c.to_dict() for c in coverages],
        "summary": summary,
    }


def _tier_index(tier: str) -> int:
    if not tier:
        return -1
    try:
        return _TIER_ORDER.index(tier)
    except ValueError:
        return -1


def _median_tier(tiers: list[str]) -> str:
    """Return the median tier (lower of the two middles when even)."""
    if not tiers:
        return ""
    indexed = sorted(_tier_index(t) for t in tiers)
    mid = indexed[len(indexed) // 2]
    if mid < 0:
        return ""
    return _TIER_ORDER[mid]


# Best-effort region → state mapping. Extend as new states come online.
_REGION_STATE_MAP = {
    # Colorado
    "denver metro":         "Colorado",
    "northern colorado":    "Colorado",
    "central mountains":    "Colorado",
    "western slope":        "Colorado",
    "southern colorado":    "Colorado",
    "pikes peak":           "Colorado",
    "southwest":            "Colorado",
    # Massachusetts
    "boston metro":         "Massachusetts",
    # Illinois
    "chicago suburbs":      "Illinois",
    # Delaware (region-as-state for now)
    "delaware":             "Delaware",
}


def _state_from_region(region: str) -> str:
    """Infer state from a region string."""
    return _REGION_STATE_MAP.get((region or "").lower().strip(), "")


__all__ = [
    "DistrictCoverage",
    "compute_district_coverage",
    "compute_state_coverage",
    "TIER_L0_REGISTRY", "TIER_L1_SALARY", "TIER_L2_CBA",
    "TIER_L3_CALC_WORKS", "TIER_L4_HISTORICAL", "TIER_L5_MULTI_UNIT",
]
