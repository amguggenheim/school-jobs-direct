"""Comp Lab — 1-page memo analyses for HR teams and union researchers.

Thirteen named analyses, each producing the same dict shape so the memo
renderer (web/services/comp_memo.py) can render any of them
identically. Two narrative templates per analysis — same numbers,
different framing (HR/comp vs union).

Each analysis function takes the same kwargs: db, district, peer
districts, sample (exp, lane), school year. Each returns:

    {
      "title": str, "subtitle": str,
      "headline_number": float|int, "headline_unit": str,
      "table": [[header...], [row...], ...],
      "chart": {"type": "bar|grouped_bar|line",
                "labels": [...], "values": [...],
                "highlight_index": int|None,
                "y_label": str, "groups": [...]?, "series": [...]?},
      "narrative_district": str,
      "narrative_union": str,
      "footnotes": [str, ...],
      "data_sufficient": bool,
      "insufficient_reason": str|None,
      "coverage": {"total_peers": int, "with_data": int}?,
    }

NAMING DRIFT: districts vs salary_rules.district_name disagree on
"School District" vs "SD". We reuse the variant pattern from
web/services/coverage_metric.py — never crash when a peer is missing.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Optional, Union

from web.services.coverage_metric import _name_variants
from utils import tripwires

logger = logging.getLogger("school_jobs_direct")


# ---------------------------------------------------------------------------
# Peer groups
# ---------------------------------------------------------------------------

PEER_GROUPS: dict[str, list[str]] = {
    "denver_metro_large": [
        "Denver Public Schools",
        "Jefferson County Public Schools",
        "Cherry Creek Schools",
        "Aurora Public Schools",
        "Douglas County SD",
    ],
    "denver_metro_mid": [
        "Boulder Valley SD",
        "Adams 12 Five Star",
        "Littleton Public Schools",
        "St Vrain Valley Schools",
        "Mapleton Public Schools",
        "Westminster Public Schools",
        "Adams County 14",
    ],
    "northern_co": [
        "Greeley-Evans District 6",
        "Poudre School District",
        "St Vrain Valley Schools",
        "Thompson School District",
        "Boulder Valley SD",
    ],
    "pikes_peak": [
        "Colorado Springs SD 11",
        "Cheyenne Mountain SD 12",
        "Academy SD 20",
        "Falcon SD 49",
        "Lewis-Palmer SD 38",
        "Harrison SD 2",
        "Widefield SD 3",
        "Fountain-Fort Carson District 8",
    ],
    "western_slope": [
        "Mesa County Valley SD 51",
        "Delta County SD 50J",
        "Montrose County SD RE-1J",
        "Eagle County Schools RE-50J",
        "Aspen SD 1",
        "Roaring Fork SD RE-1",
        "Steamboat Springs SD RE-2",
        "Durango SD 9-R",
    ],
}

PEER_GROUP_LABELS: dict[str, str] = {
    "denver_metro_large": "Denver Metro — Large Districts",
    "denver_metro_mid": "Denver Metro — Mid-Size Districts",
    "northern_co": "Northern Colorado",
    "pikes_peak": "Pikes Peak Region",
    "western_slope": "Western Slope",
}


# ---------------------------------------------------------------------------
# CPI-U baseline (BLS, U.S. city average, YoY %)
# Used for real-wage adjustment in the salary growth analysis.
# ---------------------------------------------------------------------------

_CPI_ANNUAL: dict[int, float] = {
    2018: 2.4,
    2019: 1.8,
    2020: 1.2,
    2021: 4.7,
    2022: 8.0,
    2023: 4.1,
    2024: 2.9,
    2025: 3.0,
    2026: 3.1,  # BLS Jan 2026 preliminary estimate; will update with official data
}


def _cpi_for_window(start_year: int, end_year: int) -> Optional[float]:
    """Return compound annual CPI rate over the window, or None if unknown.

    Fires a tripwire alert if any year in the window is missing from _CPI_ANNUAL.
    """
    years = list(range(start_year + 1, end_year + 1))
    if not years:
        return None
    rates = []
    missing_years = []
    for y in years:
        if y in _CPI_ANNUAL:
            rates.append(_CPI_ANNUAL[y])
        else:
            missing_years.append(y)

    if missing_years:
        tripwires.fire(
            key="cpi_data_missing",
            message=(
                f"CPI lookup incomplete for window {start_year}–{end_year}: "
                f"missing data for year(s) {missing_years}. Real-wage analysis results will be None."
            ),
            min_interval_s=3600.0,  # once per hour max
        )

    if not rates:
        return None
    # Geometric mean of (1 + r/100), expressed as annual %
    prod = 1.0
    for r in rates:
        prod *= (1.0 + r / 100.0)
    n = len(rates)
    return ((prod ** (1.0 / n)) - 1.0) * 100.0


# ---------------------------------------------------------------------------
# Analysis registry — drives the dropdown
# ---------------------------------------------------------------------------

ANALYSIS_CATALOG: list[dict] = [
    {
        "id": "peer_comp_at_point",
        "label": "Peer comp at sample point",
        "description": "District's salary at (exp, lane) vs peer set; percentile + dollar gap to median.",
        "params": ["district", "peer_set", "sample_exp", "sample_lane", "year"],
        "supports_multi_lane": True,
        "needs": ["focal district", "peer set", "experience point", "single lane"],
        "category": "Position vs peers",
        "why_matters": "Where you sit on the salary curve at a specific career point.",
    },
    {
        "id": "salary_growth_vs_peers",
        "label": "Multi-year salary growth vs peers",
        "description": "Multi-year compound annual salary increase at fixed (exp, lane) vs peers. Window adjusts to your selected year range (defaults to 5 years if no range set). Toggle real-wage to subtract CPI.",
        "params": ["district", "peer_set", "sample_exp", "sample_lane", "real_wage"],
        "supports_multi_lane": False,
        "needs": [
            "focal district", "peer set", "experience point",
            "single lane", "year range",
        ],
        "category": "Career trajectory",
        "why_matters": "Whether your pay has kept pace with peers over the selected window.",
    },
    {
        "id": "stipend_gap_matrix",
        "label": "Total Compensation Gap",
        "description": "Stipend gaps by category, contextualized against base-salary position. A district that pays above peer-median base may be making a deliberate trade against targeted stipends.",
        "params": ["district", "peer_set", "year"],
        "supports_multi_lane": False,
        "needs": ["focal district", "peer set"],
        "category": "Specific gaps",
        "why_matters": "Where peers offer more in specific stipend categories.",
    },
    {
        "id": "recruiting_curve_ba0",
        "label": "Recruiting curve (BA/0)",
        "description": "Entry pay (experience=0, lane=BA) across peer set; ranks district + dollar gap to top.",
        "params": ["district", "peer_set", "year"],
        "supports_multi_lane": True,
        "needs": ["focal district", "peer set"],
        "category": "Position vs peers",
        "why_matters": "Whether starting pay is competitive enough to attract new teachers.",
    },
    {
        "id": "top_of_scale",
        "label": "Top of scale",
        "description": "Max salary in each district's schedule; ranks district.",
        "params": ["district", "peer_set", "year"],
        "supports_multi_lane": True,
        "needs": ["focal district", "peer set", "single lane"],
        "category": "Position vs peers",
        "why_matters": "How far an experienced teacher can climb.",
    },
    {
        "id": "lane_premium",
        "label": "Lane premium (MA−BA at exp=10)",
        "description": "Reward-for-degree comparison at experience_years=10.",
        "params": ["district", "peer_set", "year"],
        "supports_multi_lane": True,
        "needs": ["focal district", "peer set", "single lane"],
        "category": "Specific gaps",
        "why_matters": "Reward for advanced degrees vs peers.",
    },
    {
        "id": "cola_adjusted",
        "label": "COLA-adjusted pay",
        "description": (
            "Cost-of-Living Index normalizes salary by local prices. A $70k salary "
            "in Boulder (COLI 120) buys what $58k buys in Pueblo (COLI 100). Used to "
            "compare real-wage equity across regions with different costs."
        ),
        "params": ["district", "peer_set", "sample_exp", "sample_lane", "year"],
        "supports_multi_lane": False,
        "needs": ["focal district", "peer set", "experience point", "single lane"],
        "category": "Position vs peers",
        "why_matters": "What the salary actually buys after local cost-of-living differences.",
    },
    {
        "id": "lifetime_ladder",
        "label": "Career-horizon earnings (HAS3 + 10y + ceiling)",
        "description": "First-10-yr cumulative (CPI-adjustable) and HAS3, with gap-to-peer-median framing.",
        "params": ["district", "peer_set", "sample_exp", "sample_lane", "real_wage"],
        "supports_multi_lane": True,
        "needs": ["focal district", "peer set", "experience point", "single lane"],
        "category": "Career trajectory",
        "why_matters": "Career-earnings outlook + pension base vs peers.",
    },
    {
        "id": "total_comp_snapshot",
        "label": "Total Compensation Snapshot",
        "description": (
            "Combines base salary at (exp, lane) with role-defining stipend "
            "(e.g. SpEd, Bilingual, NBCT). Shows Total Cash Compensation vs peer "
            "median — fixes the artificial separation of base + stipend."
        ),
        "params": ["district", "peer_set", "sample_exp", "sample_lane", "stipend_category"],
        "supports_multi_lane": True,
        "needs": [
            "focal district", "peer set", "experience point",
            "single lane", "stipend role",
        ],
        "category": "Specific gaps",
        "why_matters": "Base + stipend together — fixes the artificial separation.",
    },
    {
        "id": "time_to_top",
        "label": "Time to Top of Scale",
        "description": (
            "Years required to reach maximum salary on the schedule. A district "
            "with high top-of-scale but a 35y ladder is less appealing than one "
            "with slightly lower ceiling reached in 20y."
        ),
        "params": ["district", "peer_set", "sample_lane"],
        "supports_multi_lane": False,
        "needs": ["focal district", "peer set", "single lane"],
        "category": "Career trajectory",
        "why_matters": "How long it takes to reach the top of the schedule.",
    },
    {
        "id": "step_value_stagnation",
        "label": "Step Value & Stagnation",
        "description": (
            "Average annual % step increase by career phase (years 1-10, 11-20, "
            "21+). Identifies stagnation zones where step value drops below peers."
        ),
        "params": ["district", "peer_set", "sample_lane"],
        "supports_multi_lane": False,
        "needs": ["focal district", "peer set", "single lane"],
        "category": "Career trajectory",
        "why_matters": "Whether mid-career step increases are flattening.",
    },
    {
        "id": "cost_of_parity",
        "label": "Cost of Parity (% lift to reach peer median)",
        "description": (
            "Per-step % increase required across the full schedule to bring "
            "district to peer-median pay. Gives the magnitude of the investment "
            "without requiring payroll data."
        ),
        "params": ["district", "peer_set"],
        "supports_multi_lane": True,
        "hr_only": True,
        "needs": ["focal district", "peer set"],
        "category": "Specific gaps",
        "why_matters": "% lift required to bring your schedule to peer median.",
    },
    {
        "id": "specialist_comparison_table",
        "label": "Specialist Comparison Table",
        "description": (
            "Side-by-side total comp + posting volume + 4Q trend across peer "
            "districts for a specialist role (SpEd, Bilingual, NBCT, etc). "
            "Size-normalized (postings per 1k students). Confounders inline. "
            "Citations to research literature. Comparative reference, NOT a "
            "causal claim."
        ),
        "params": ["district", "peer_set", "specialist_category"],
        "supports_multi_lane": False,
        "needs": ["focal district", "peer set", "specialist category"],
        "category": "Comparative reference",
        "why_matters": "Comparative data on what peers offer + what they're hiring, with explicit confounders.",
    },
]


# ---------------------------------------------------------------------------
# Shared lookup helpers
# ---------------------------------------------------------------------------

def _resolve_peer_districts(peer_set: str, peer_districts: Optional[list[str]]) -> list[str]:
    """Resolve the peer set name (or 'custom' + explicit list) into district names."""
    if peer_set == "custom":
        return [d for d in (peer_districts or []) if d and d.strip()]
    return list(PEER_GROUPS.get(peer_set, []))


def _all_districts(district: str, peers: list[str]) -> list[str]:
    """Return [district] + peers, deduped, preserving order with district first."""
    seen = set()
    ordered: list[str] = []
    for d in [district] + list(peers):
        if d and d not in seen:
            ordered.append(d)
            seen.add(d)
    return ordered


def _normalize_lanes(sample_lane: Union[str, list[str], None], default: str = "MA") -> list[str]:
    """Coerce the sample_lane param into a non-empty list of lane strings.

    Accepts:
      - str → [str]
      - list[str] → list[str] (deduped, preserving order)
      - None → [default]
    """
    if sample_lane is None:
        return [default]
    if isinstance(sample_lane, str):
        return [sample_lane] if sample_lane.strip() else [default]
    if isinstance(sample_lane, (list, tuple)):
        out: list[str] = []
        seen = set()
        for v in sample_lane:
            s = str(v).strip()
            if s and s not in seen:
                out.append(s)
                seen.add(s)
        return out or [default]
    return [default]


def _find_school_year(db, district_name: str, year_hint: Optional[str] = None) -> Optional[str]:
    """Find the most recent school_year with salary_schedules data for any
    name variant of `district_name`. Returns None if nothing found."""
    variants = _name_variants(district_name)
    placeholders = ",".join(["%s"] * len(variants))
    try:
        with db._cursor() as cur:
            if year_hint:
                cur.execute(
                    f"""SELECT school_year FROM salary_schedules
                          WHERE district_name IN ({placeholders})
                            AND school_year = %s LIMIT 1""",
                    (*variants, year_hint),
                )
                row = cur.fetchone()
                if row:
                    return row[0]
            cur.execute(
                f"""SELECT school_year FROM salary_schedules
                      WHERE district_name IN ({placeholders})
                      ORDER BY school_year DESC LIMIT 1""",
                tuple(variants),
            )
            row = cur.fetchone()
            return row[0] if row else None
    except Exception as exc:
        logger.warning("comp_lab._find_school_year failed for %s: %s", district_name, exc)
        return None


def _get_salary_at(
    db, district_name: str, school_year: Optional[str],
    experience: int, lane: str,
) -> Optional[tuple[int, str, str, str]]:
    """Look up (salary_amount, resolved_district_name, resolved_school_year, resolved_lane).

    Tries name variants; case-insensitive lane match. If the requested lane
    has no row, walks the standard fallback chain (PhD → EdD → MA+90 → ...
    → MA) — Jeffco frequently lacks PhD rows but has MA+90, so PhD requests
    must fall back rather than return None. Returns None only if no lane in
    the chain has data for this (district, experience, year).

    The 4th tuple element is the lane actually used — different from the
    requested lane when fallback fired. Callers should display this so
    users understand what they're seeing.
    """
    from web.services.lane_fallback import lane_chain

    variants = _name_variants(district_name)
    placeholders = ",".join(["%s"] * len(variants))
    try:
        with db._cursor() as cur:
            for try_lane in lane_chain(lane):
                params: list = list(variants) + [experience, try_lane]
                sy_clause = ""
                if school_year:
                    sy_clause = " AND school_year = %s"
                    params.append(school_year)
                cur.execute(
                    f"""SELECT salary_amount, district_name, school_year
                          FROM salary_schedules
                         WHERE district_name IN ({placeholders})
                           AND experience_years = %s
                           AND LOWER(education_lane) = LOWER(%s){sy_clause}
                         ORDER BY school_year DESC LIMIT 1""",
                    tuple(params),
                )
                row = cur.fetchone()
                if row:
                    return (row[0], row[1], row[2], try_lane)
            return None
    except Exception as exc:
        logger.warning("comp_lab._get_salary_at failed for %s: %s", district_name, exc)
        return None


def _batch_get_salaries_with_variants(
    db, specs: list[dict[str, Any]]
) -> dict[tuple[str, str, int, str], Optional[tuple[int, str, str, str]]]:
    """Batch fetch salaries with name-variant resolution (no lane fallback).

    Args:
        specs: list of {district, school_year, experience_years, education_lane}

    Returns:
        dict keyed by (district, school_year, exp, lane) →
        (salary_amount, resolved_district, school_year, lane)
        or absent if no match
    """
    from typing import Any
    if not specs:
        return {}

    result_map = {}
    with db._cursor() as cur:
        for spec in specs:
            district = spec.get("district", "")
            year = spec.get("school_year")
            exp = spec.get("experience_years", 0)
            lane = spec.get("education_lane", "")

            # Try all variants for this district
            variants = _name_variants(district)
            placeholders = ",".join(["%s"] * len(variants))
            params = list(variants) + [exp, lane, year] if year else list(variants) + [exp, lane]
            sy_clause = f" AND school_year = %s" if year else ""

            cur.execute(
                f"""SELECT salary_amount, district_name, school_year
                   FROM salary_schedules
                   WHERE district_name IN ({placeholders})
                     AND experience_years = %s
                     AND LOWER(education_lane) = LOWER(%s){sy_clause}
                   ORDER BY school_year DESC LIMIT 1""",
                tuple(params),
            )
            row = cur.fetchone()
            if row:
                key = (district, year or row[2], exp, lane)
                result_map[key] = (row[0], row[1], row[2], lane)

    return result_map


def _batch_fetch_district_salaries_cached(
    db, focal_district: str, peer_districts: list[str],
    experience: int, lanes: list[str], base_school_year: Optional[str],
) -> tuple[dict[str, dict[str, Optional[int]]], dict[tuple[str, str, int, str], tuple]]:
    """Batch fetch salaries for focal + peers across lanes, with fallback handling.

    Uses _get_salary_at for each (district, year, exp, lane) but collects all
    specs first so callers can batch the DB work. Resolves school_year per-district
    with caching to avoid repeated lookups.

    Returns:
        (lane_d_to_val: {lane: {district: salary_amount or None}},
         hit_cache: {(district, sy, exp, ln): hit_tuple for footnotes})
    """
    all_d = _all_districts(focal_district, peer_districts)

    # Resolve school_year for each district (cached to avoid N+1 queries)
    sy_map = {}
    sy_cache = {}  # district → school_year, avoid calling _find_school_year twice

    for d in all_d:
        if d == focal_district:
            sy = base_school_year or _find_school_year(db, d)
        else:
            # Try with hint first; if no match, try without hint
            sy = sy_cache.get(d)
            if sy is None:
                sy = _find_school_year(db, d, base_school_year) or _find_school_year(db, d)
            sy_cache[d] = sy
        sy_map[d] = sy

    # Fetch salaries and cache hits for fallback detection
    lane_d_to_val = {ln: {} for ln in lanes}
    hit_cache = {}

    for d in all_d:
        sy = sy_map.get(d)
        if not sy:
            continue
        for ln in lanes:
            hit = _get_salary_at(db, d, sy, experience, ln)
            lane_d_to_val[ln][d] = hit[0] if hit else None
            hit_cache[(d, sy, experience, ln)] = hit

    return lane_d_to_val, hit_cache


def _batch_fetch_multi_year_salaries(
    db, focal_district: str, peer_districts: list[str],
    experience: int, lane: str,
    year1: Optional[str], year2: Optional[str],
) -> dict[tuple[str, str], Optional[tuple[int, str, str, str]]]:
    """Batch fetch salaries for two school years across all districts.

    Used by analyses comparing salary at two points in time (e.g., growth analysis).
    Returns: {(district, year): hit_tuple} where hit is (salary, resolved_dist, resolved_year, resolved_lane)
    or absent if no match.
    """
    all_d = _all_districts(focal_district, peer_districts)
    result_map = {}

    for d in all_d:
        for year in [year1, year2]:
            if not year:
                continue
            hit = _get_salary_at(db, d, year, experience, lane)
            if hit:
                result_map[(d, year)] = hit

    return result_map


def _batch_fetch_salary_at_exp(
    db, focal_district: str, peer_districts: list[str],
    experience: int, lanes: list[str], base_year: Optional[str],
) -> tuple[dict[tuple[str, str], Optional[int]], dict[str, str]]:
    """Batch fetch salary at single experience across lanes and districts.

    Used by lane_premium analysis (MA-BA at exp=10).
    Collects specs upfront, resolves school_year per-district once, then batches _get_salary_at calls.

    Returns:
        (result_dict: {(district, lane): salary_amount or None},
         hit_cache: {(district, lane): hit_tuple for footnote tracking})
    """
    all_d = _all_districts(focal_district, peer_districts)

    # Resolve school_year per district (cached)
    sy_map = {}
    for d in all_d:
        if d == focal_district:
            sy = base_year or _find_school_year(db, d)
        else:
            sy = _find_school_year(db, d, base_year) or _find_school_year(db, d)
        sy_map[d] = sy

    # Batch fetch with fallback
    result_dict = {}
    hit_cache = {}
    for d in all_d:
        sy = sy_map.get(d)
        if not sy:
            for ln in lanes:
                result_dict[(d, ln)] = None
            continue
        for ln in lanes:
            hit = _get_salary_at(db, d, sy, experience, ln)
            result_dict[(d, ln)] = hit[0] if hit else None
            hit_cache[(d, ln)] = hit

    return result_dict, hit_cache


def _batch_fetch_salary_ladder(
    db, focal_district: str, peer_districts: list[str],
    lane: str, base_year: Optional[str],
) -> tuple[dict[str, Optional[list[int]]], dict[str, str]]:
    """Batch fetch lifetime salary ladders for focal + peers (for lifetime_ladder / time_to_top).

    Resolves school_year per-district once, then calls _project_lifetime for each.
    Batched into a single pass: one school_year resolution per district, one _project_lifetime per district.

    Returns:
        (projections: {district: [salary per year 0-30] or None},
         sy_map: {district: resolved_school_year})
    """
    all_d = _all_districts(focal_district, peer_districts)

    # Resolve school_year per district (cached in single pass)
    sy_map = {}
    for d in all_d:
        if d == focal_district:
            sy = base_year or _find_school_year(db, d)
        else:
            sy = _find_school_year(db, d, base_year) or _find_school_year(db, d)
        sy_map[d] = sy

    # Batch project all districts (one _project_lifetime per district, with cached sy)
    projections = {}
    for d in all_d:
        sy = sy_map.get(d)
        if not sy:
            projections[d] = None
            continue
        proj = _project_lifetime(db, d, sy, 0, lane, horizon=30)
        projections[d] = proj

    return projections, sy_map


def _batch_fetch_max_salaries(
    db, focal_district: str, peer_districts: list[str],
    base_year: Optional[str], lanes: Optional[list[str]] = None,
) -> dict[tuple[str, Optional[str]], Optional[int]]:
    """Batch fetch max salary per district (and per lane if lanes provided).

    Resolves school_year per-district once, then calls _max_salary_for for each.
    Batched [N] queries.

    Returns: {(district, lane_or_none): max_salary or None}
    """
    all_d = _all_districts(focal_district, peer_districts)
    result = {}

    for d in all_d:
        sy = base_year if d == focal_district else (
            _find_school_year(db, d, base_year) or _find_school_year(db, d)
        )
        if not sy:
            if lanes:
                for ln in lanes:
                    result[(d, ln)] = None
            else:
                result[(d, None)] = None
            continue
        if lanes:
            for ln in lanes:
                result[(d, ln)] = _max_salary_for(db, d, sy, lane=ln)
        else:
            result[(d, None)] = _max_salary_for(db, d, sy)

    return result


def _batch_fetch_salary_at_single_exp(
    db, focal_district: str, peer_districts: list[str],
    experience: int, lane: str, base_year: Optional[str],
) -> tuple[dict[str, Optional[int]], dict[str, tuple]]:
    """Batch fetch salary at single (exp, lane) across all districts.

    Resolves school_year per-district once, then calls _get_salary_at for each.
    Batched [N] queries.

    Returns:
        (salary_map: {district: salary_amount or None},
         hit_cache: {district: hit_tuple for footnote tracking})
    """
    all_d = _all_districts(focal_district, peer_districts)
    salary_map = {}
    hit_cache = {}

    for d in all_d:
        sy = base_year if d == focal_district else (
            _find_school_year(db, d, base_year) or _find_school_year(db, d)
        )
        if not sy:
            salary_map[d] = None
            hit_cache[d] = None
            continue
        hit = _get_salary_at(db, d, sy, experience, lane)
        salary_map[d] = hit[0] if hit else None
        hit_cache[d] = hit

    return salary_map, hit_cache


def _batch_fetch_lane_schedules(
    db, focal_district: str, peer_districts: list[str],
    lane: str, base_year: Optional[str],
) -> dict[str, Optional[dict[int, int]]]:
    """Batch fetch full lane schedules for all districts.

    Resolves school_year per-district once, then calls _lane_schedule for each.
    Batched [N] queries.

    Returns: {district: {exp_year: salary_amount} or None}
    """
    all_d = _all_districts(focal_district, peer_districts)
    schedules = {}

    for d in all_d:
        sy = base_year if d == focal_district else (
            _find_school_year(db, d, base_year) or _find_school_year(db, d)
        )
        if not sy:
            schedules[d] = None
            continue
        schedules[d] = _lane_schedule(db, d, sy, lane)

    return schedules


def _batch_fetch_multiple_salary_cells(
    db, focal_district: str, peer_districts: list[str],
    cells: list[tuple[int, str]], base_year: Optional[str],
) -> dict[tuple[str, int, str], Optional[int]]:
    """Batch fetch salary at multiple (exp, lane) pairs across all districts.

    Resolves school_year per-district once, then calls _get_salary_at for each cell.
    Batched [N*M] queries where N=districts, M=cells.

    Args:
        focal_district: focal district name
        peer_districts: list of peer district names
        cells: list of (experience_years, education_lane) tuples to fetch
        base_year: school year hint for focal district

    Returns:
        dict keyed by (district, experience, lane) → salary_amount or None
    """
    all_d = _all_districts(focal_district, peer_districts)
    result = {}

    # Resolve school_year per-district once
    sy_map = {}
    for d in all_d:
        sy = base_year if d == focal_district else (
            _find_school_year(db, d, base_year) or _find_school_year(db, d)
        )
        sy_map[d] = sy

    # Batch fetch all (district, exp, lane) combinations
    for d in all_d:
        sy = sy_map.get(d)
        if not sy:
            for exp, lane in cells:
                result[(d, exp, lane)] = None
            continue
        for exp, lane in cells:
            hit = _get_salary_at(db, d, sy, exp, lane)
            result[(d, exp, lane)] = hit[0] if hit else None

    return result


def _district_has_lane(
    db, district_name: str, lane: str,
    school_year: Optional[str] = None,
) -> bool:
    """Return True if `district_name` has any salary_schedules row in `lane`.

    Used to distinguish "lane absent from schedule" from "lane present but
    no row at this experience point". BVSD, for example, uses BA-variant
    lanes only — calling this with lane='BA' returns False, so the memo
    can show n/a + footnote rather than "no data".
    """
    if not lane:
        return False
    variants = _name_variants(district_name)
    placeholders = ",".join(["%s"] * len(variants))
    try:
        with db._cursor() as cur:
            params: list = list(variants) + [lane]
            sy_clause = ""
            if school_year:
                sy_clause = " AND school_year = %s"
                params.append(school_year)
            cur.execute(
                f"""SELECT 1 FROM salary_schedules
                     WHERE district_name IN ({placeholders})
                       AND LOWER(education_lane) = LOWER(%s){sy_clause}
                     LIMIT 1""",
                tuple(params),
            )
            return cur.fetchone() is not None
    except Exception as exc:
        logger.warning("comp_lab._district_has_lane failed for %s/%s: %s",
                       district_name, lane, exc)
        return False


def _record_lane_fallback(
    footnotes: list[str], district: str,
    requested_lane: str, hit,
) -> None:
    """Append a footnote if hit's resolved_lane differs from requested.

    Idempotent — no duplicate notes if the same district falls back across
    multiple analyses or experience points. Format mirrors the source-URL
    footnote style so the memo footer reads consistently.
    """
    if hit is None or len(hit) < 4:
        return
    resolved_lane = hit[3]
    if resolved_lane and resolved_lane != requested_lane:
        note = f"{district}: no {requested_lane} lane in schedule — using {resolved_lane}"
        if note not in footnotes:
            footnotes.append(note)


def _get_district_meta(db, district_name: str) -> dict:
    """Fetch coli_index, county, region for a district; tolerate name drift."""
    variants = _name_variants(district_name)
    placeholders = ",".join(["%s"] * len(variants))
    try:
        with db._cursor() as cur:
            cur.execute(
                f"""SELECT name, county, coli_index, region
                      FROM districts
                     WHERE name IN ({placeholders}) LIMIT 1""",
                tuple(variants),
            )
            row = cur.fetchone()
            if row:
                return {
                    "name": row[0], "county": row[1] or "",
                    "coli_index": row[2] or 100, "region": row[3] or "",
                }
    except Exception as exc:
        logger.warning("comp_lab._get_district_meta failed for %s: %s", district_name, exc)
    return {"name": district_name, "county": "", "coli_index": 100, "region": ""}


def _get_source_url(db, district_name: str, school_year: Optional[str]) -> Optional[str]:
    """Return salary_rules.source_url for citation footnotes."""
    variants = _name_variants(district_name)
    placeholders = ",".join(["%s"] * len(variants))
    try:
        with db._cursor() as cur:
            params: list = list(variants)
            sy_clause = ""
            if school_year:
                sy_clause = " AND school_year = %s"
                params.append(school_year)
            cur.execute(
                f"""SELECT source_url FROM salary_rules
                      WHERE district_name IN ({placeholders}){sy_clause}
                        AND COALESCE(source_url, '') <> ''
                      ORDER BY school_year DESC LIMIT 1""",
                tuple(params),
            )
            row = cur.fetchone()
            return row[0] if row and row[0] else None
    except Exception:
        return None


def _percentile_rank(value: float, peer_values: list[float]) -> float:
    """Percentile of `value` against the peer set (excluding self).

    100 = highest, 0 = lowest. Empty peers → 50.
    """
    if not peer_values:
        return 50.0
    below = sum(1 for v in peer_values if v < value)
    eq = sum(1 for v in peer_values if v == value)
    n = len(peer_values)
    # Standard percentile rank with mid-handling for ties
    return round(((below + 0.5 * eq) / n) * 100, 1)


def _median(values: list[float]) -> Optional[float]:
    if not values:
        return None
    s = sorted(values)
    n = len(s)
    if n % 2 == 1:
        return s[n // 2]
    return (s[n // 2 - 1] + s[n // 2]) / 2


def _fmt_money(v) -> str:
    if v is None:
        return "—"
    try:
        return f"${int(round(float(v))):,}"
    except (TypeError, ValueError):
        return str(v)


def _fmt_pct(v, *, places: int = 1) -> str:
    if v is None:
        return "—"
    return f"{float(v):.{places}f}%"


def _coverage(total_peers: int, with_data: int) -> dict:
    return {"total_peers": total_peers, "with_data": with_data}


# ---------------------------------------------------------------------------
# Analysis 1 — Peer comp at sample point (multi-lane capable)
# ---------------------------------------------------------------------------

def analysis_peer_comp_at_point(
    db, *, district: str, peers: list[str],
    sample_exp: int = 5, sample_lane: Union[str, list[str]] = "MA",
    year: Optional[str] = None,
    **_,
) -> dict:
    lanes = _normalize_lanes(sample_lane, default="MA")
    multi = len(lanes) > 1

    school_year = year or _find_school_year(db, district)
    if not school_year:
        return _insufficient(
            "Peer comp at sample point",
            f"{district} at exp={sample_exp}, lanes={'/'.join(lanes)}",
            f"No salary_schedules data found for {district}.",
        )

    all_d = _all_districts(district, peers)
    footnotes: list[str] = []
    own_url = _get_source_url(db, district, school_year)
    if own_url:
        footnotes.append(f"{district}: {own_url}")

    # Batch fetch salaries with fallback tracking
    lane_d_to_val, hit_cache = _batch_fetch_district_salaries_cached(
        db, district, peers, sample_exp, lanes, school_year
    )

    # Record lane fallbacks and URLs
    sy_map = {}
    for d in all_d:
        if d == district:
            sy_map[d] = school_year
        else:
            sy_map[d] = (_find_school_year(db, d, school_year) or
                         _find_school_year(db, d))

    for d in all_d:
        sy = sy_map.get(d)
        for ln in lanes:
            hit = hit_cache.get((d, sy, sample_exp, ln))
            _record_lane_fallback(footnotes, d, ln, hit)
        if d != district:
            url = _get_source_url(db, d, sy)
            if url and not any(url in f for f in footnotes):
                footnotes.append(f"{d}: {url}")

    primary_lane = lanes[0]
    own_salary = lane_d_to_val[primary_lane].get(district)
    if own_salary is None:
        return _insufficient(
            "Peer comp at sample point",
            f"{district} at exp={sample_exp}, lane={primary_lane}",
            f"{district} has no salary at exp={sample_exp}, lane={primary_lane} for {school_year}.",
        )

    # Build chart
    if multi:
        # Grouped bar — one cluster per district, bars per lane
        ordered_districts = all_d  # focal first
        chart_values: list[list[float]] = []
        for ln in lanes:
            vals: list[float] = []
            for d in ordered_districts:
                v = lane_d_to_val[ln].get(d)
                vals.append(float(v) if v is not None else 0.0)
            chart_values.append(vals)
        highlight_idx = ordered_districts.index(district) if district in ordered_districts else None
        chart = {
            "type": "grouped_bar",
            "labels": ordered_districts,
            "groups": lanes,
            "values": chart_values,
            "highlight_index": highlight_idx,
            "y_label": "Salary ($)",
        }
    else:
        # Single-lane original bar chart
        peer_values: list[float] = []
        for d in all_d:
            if d == district:
                continue
            v = lane_d_to_val[primary_lane].get(d)
            if v is not None:
                peer_values.append(float(v))
        rows = [(d, lane_d_to_val[primary_lane].get(d)) for d in all_d]
        sorted_rows = sorted(rows, key=lambda r: (r[1] is None, -(r[1] or 0)))
        labels: list[str] = []
        values: list[float] = []
        highlight_idx = None
        for i, (d, v) in enumerate(sorted_rows):
            labels.append(d)
            values.append(float(v) if v is not None else 0.0)
            if d == district:
                highlight_idx = i
        chart = {
            "type": "bar",
            "labels": labels,
            "values": values,
            "highlight_index": highlight_idx,
            "y_label": "Salary ($)",
        }

    # Per-lane / per-district "lane absent" map. Lets us render n/a +
    # footnote when the lane simply isn't in the district's schedule (vs
    # the lane existing but having no row at this experience point).
    lane_absent: dict[str, set[str]] = {ln: set() for ln in lanes}
    for ln in lanes:
        for d in all_d:
            if lane_d_to_val[ln].get(d) is None and not _district_has_lane(db, d, ln):
                lane_absent[ln].add(d)
                note = f"{d}: {ln} lane not in schedule (uses {ln} variants — see source CBA)"
                if note not in footnotes:
                    footnotes.append(note)

    def _cell(v, d, ln):
        if v is not None:
            return _fmt_money(v)
        return "n/a" if d in lane_absent[ln] else "—"

    # Build table
    if multi:
        header = ["District"] + lanes
        table: list[list] = [header]
        for d in all_d:
            marker = " ★" if d == district else ""
            row: list = [d + marker]
            for ln in lanes:
                v = lane_d_to_val[ln].get(d)
                row.append(_cell(v, d, ln))
            table.append(row)
    else:
        table = [["District", f"Salary at exp={sample_exp}, {primary_lane}"]]
        rows = [(d, lane_d_to_val[primary_lane].get(d)) for d in all_d]
        sorted_rows = sorted(rows, key=lambda r: (r[1] is None, -(r[1] or 0)))
        for d, v in sorted_rows:
            marker = " ★" if d == district else ""
            table.append([d + marker, _cell(v, d, primary_lane)])

    # Headline + narrative on primary lane
    primary_peer_values = [
        float(v) for d, v in lane_d_to_val[primary_lane].items()
        if v is not None and d != district
    ]
    pct = _percentile_rank(float(own_salary), primary_peer_values)
    med = _median(primary_peer_values)
    gap = (own_salary - med) if med is not None else None
    direction_hr = (
        "above" if (gap is not None and gap > 0)
        else "below" if (gap is not None and gap < 0)
        else "at"
    )

    lane_label = "/".join(lanes) if multi else primary_lane
    n_peers = len(primary_peer_values)

    # Small-peer-set hedge — under 3 peers, "median" is statistically thin.
    small_peer_caveat = ""
    if 0 < n_peers < 3:
        small_peer_caveat = (
            f" Note: peer set has only {n_peers} district(s) with data at this point — "
            f"median is sensitive to outliers and should be read as comparative reference, "
            f"not a statistical benchmark."
        )
    elif n_peers == 0:
        small_peer_caveat = (
            f" Note: no peer districts have data at exp={sample_exp}/{primary_lane}; "
            f"head-to-head comparison is not possible."
        )

    nar_district = (
        f"At {sample_exp} years of experience on the {lane_label} lane, "
        f"{district} pays {_fmt_money(own_salary)} on the {primary_lane} lane — "
        f"{_fmt_pct(pct)} percentile of "
        f"the {n_peers} peer district(s) with data. The peer median is "
        f"{_fmt_money(med)}, putting {district} {_fmt_money(abs(gap)) if gap is not None else '—'} "
        f"{direction_hr} median. For recruiting at this experience point, the comp position is "
        f"{'competitive' if pct >= 60 else 'soft' if pct >= 40 else 'a clear gap'}.{small_peer_caveat}"
    )

    # Union narrative: flip framing based on whether focal is above, below, or
    # at peer median. Don't say "closing this gap costs $0" when there's no gap.
    if gap is None:
        nar_union = (
            f"Members at {sample_exp} years and {primary_lane} earn {_fmt_money(own_salary)} in "
            f"{district}. We don't yet have peer data at this exact (experience, lane) point — "
            f"this is a single-district view, not a comparative one.{small_peer_caveat}"
        )
    elif gap > 0:
        nar_union = (
            f"Members at {sample_exp} years and {primary_lane} earn {_fmt_money(own_salary)} in "
            f"{district}. Among the {n_peers} peer district(s) we could compare, "
            f"the median is {_fmt_money(med)} — {district} sits {_fmt_money(abs(gap))} above "
            f"peer median ({_fmt_pct(pct)} percentile). At this point on the schedule, the "
            f"bargaining lens is defending the current position rather than closing a gap."
            f"{small_peer_caveat}"
        )
    elif gap < 0:
        nar_union = (
            f"Members at {sample_exp} years and {primary_lane} earn {_fmt_money(own_salary)} in "
            f"{district}. Among the {n_peers} peer district(s) we could compare, "
            f"the median is {_fmt_money(med)} — {district} sits {_fmt_money(abs(gap))} below "
            f"peer median ({_fmt_pct(pct)} percentile). Closing this gap to peer median would "
            f"cost roughly {_fmt_money(abs(gap))} per teacher per year at this point on the "
            f"schedule.{small_peer_caveat}"
        )
    else:
        nar_union = (
            f"Members at {sample_exp} years and {primary_lane} earn {_fmt_money(own_salary)} in "
            f"{district}. This sits exactly at the peer median across the {n_peers} peer "
            f"district(s) we could compare.{small_peer_caveat}"
        )

    n_below = sum(1 for v in primary_peer_values if v < float(own_salary))
    n_total = len(primary_peer_values)
    audit: dict[str, str] = {
        _fmt_money(own_salary): f"{district} schedule, exp={sample_exp}, lane={primary_lane}, year={school_year}",
        _fmt_pct(pct): f"{district} ranked above {n_below}/{n_total} peers at exp={sample_exp}/{primary_lane}",
    }
    if med is not None:
        audit[_fmt_money(med)] = f"Median of {n_total} peer salaries at exp={sample_exp}/{primary_lane}"
    if gap is not None and gap != 0:
        audit[_fmt_money(abs(gap))] = (
            f"{district} {_fmt_money(own_salary)} − peer median {_fmt_money(med)}"
        )

    return {
        "title": "Peer Comp at Sample Point",
        "subtitle": f"{district} vs peers — {lane_label} lane(s), {sample_exp} years experience ({school_year})",
        "headline_number": pct,
        "headline_unit": "percentile",
        "table": table,
        "chart": chart,
        "narrative_district": nar_district,
        "narrative_union": nar_union,
        "footnotes": footnotes or ["No source URLs available for cited districts."],
        "audit": audit,
        "data_sufficient": True,
        "insufficient_reason": None,
        "coverage": _coverage(len(peers), len(primary_peer_values)),
    }


# ---------------------------------------------------------------------------
# Analysis 2 — Multi-year salary growth vs peers (formerly CAGR)
# ---------------------------------------------------------------------------

def _all_school_years_for(db, district_name: str) -> list[str]:
    variants = _name_variants(district_name)
    placeholders = ",".join(["%s"] * len(variants))
    try:
        with db._cursor() as cur:
            cur.execute(
                f"""SELECT DISTINCT school_year FROM salary_schedules
                      WHERE district_name IN ({placeholders})
                      ORDER BY school_year ASC""",
                tuple(variants),
            )
            return [r[0] for r in cur.fetchall()]
    except Exception:
        return []


def _cagr(start: float, end: float, years: int) -> Optional[float]:
    if start <= 0 or end <= 0 or years <= 0:
        return None
    return ((end / start) ** (1.0 / years) - 1.0) * 100.0


def _school_year_endpoint(sy: str) -> int:
    """Extract the trailing year integer from a "2024-2025" school year string."""
    m = re.search(r"(\d{4})\s*[-/]\s*(\d{4})", sy or "")
    if m:
        return int(m.group(2))
    m = re.search(r"(\d{4})", sy or "")
    return int(m.group(1)) if m else 0


def analysis_salary_growth_vs_peers(
    db, *, district: str, peers: list[str],
    sample_exp: int = 10, sample_lane: Union[str, list[str]] = "MA",
    year: Optional[str] = None,
    year_start: Optional[str] = None,
    year_end: Optional[str] = None,
    real_wage: bool = False,
    **_,
) -> dict:
    """N-year compound salary growth at fixed (exp, lane).

    When `year_start` and `year_end` are both provided, the analysis window
    matches them exactly. Otherwise auto-pick: 5-year if data allows, else 3.
    Bug fixed 2026-05-02: previously ignored user-supplied year range and
    always used the latest 5y window from available data.

    When real_wage=True, subtract CPI-U over the same window from the nominal
    growth rate.
    """
    primary_lane = _normalize_lanes(sample_lane, default="MA")[0]
    own_years = _all_school_years_for(db, district)
    if len(own_years) < 3:
        return _insufficient(
            "Multi-year salary growth vs peers",
            f"{district} at exp={sample_exp}, {primary_lane}",
            f"insufficient history — only {len(own_years)} year(s) of salary data for {district}.",
        )

    # Honor user-supplied year range when both endpoints are given AND both
    # exist in this district's data. Otherwise fall through to auto-pick.
    user_window = None
    if year_start and year_end and year_start != year_end:
        if year_start in own_years and year_end in own_years:
            s_idx = own_years.index(year_start)
            e_idx = own_years.index(year_end)
            if e_idx > s_idx:
                user_window = (
                    year_start, year_end,
                    _school_year_endpoint(year_end) - _school_year_endpoint(year_start),
                )

    if user_window:
        start_year, end_year, target_window = user_window
    else:
        target_window = 5 if len(own_years) >= 6 else 3 if len(own_years) >= 4 else 0
        if target_window == 0:
            return _insufficient(
                "Multi-year salary growth vs peers",
                f"{district} at exp={sample_exp}, {primary_lane}",
                f"insufficient history — need ≥3 years, got {len(own_years)}.",
            )
        end_year = own_years[-1]
        start_year = own_years[-(target_window + 1)]

    # CPI baseline over window
    cpi_rate: Optional[float] = None
    if real_wage:
        cpi_rate = _cpi_for_window(_school_year_endpoint(start_year), _school_year_endpoint(end_year))

    rows: list[tuple[str, Optional[int], Optional[int], Optional[float]]] = []
    footnotes: list[str] = []

    # Batch fetch salaries for start and end years across all districts
    all_d = _all_districts(district, peers)
    hit_cache = _batch_fetch_multi_year_salaries(db, district, peers, sample_exp, primary_lane, start_year, end_year)

    def _growth_for(name: str) -> tuple[Optional[int], Optional[int], Optional[float]]:
        s = hit_cache.get((name, start_year))
        e = hit_cache.get((name, end_year))
        _record_lane_fallback(footnotes, name, primary_lane, s)
        _record_lane_fallback(footnotes, name, primary_lane, e)
        if s and e:
            nom = _cagr(float(s[0]), float(e[0]), target_window)
            if nom is not None and real_wage and cpi_rate is not None:
                nom = nom - cpi_rate
            return s[0], e[0], nom
        return (s[0] if s else None, e[0] if e else None, None)

    s_own, e_own, growth_own = _growth_for(district)
    rows.append((district, s_own, e_own, growth_own))
    own_url = _get_source_url(db, district, end_year)
    if own_url:
        footnotes.append(f"{district}: {own_url}")

    peer_growth: list[float] = []
    for p in peers:
        s, e, c = _growth_for(p)
        rows.append((p, s, e, c))
        if c is not None:
            peer_growth.append(c)
            url = _get_source_url(db, p, end_year)
            if url:
                footnotes.append(f"{p}: {url}")

    if growth_own is None:
        return _insufficient(
            "Multi-year salary growth vs peers",
            f"{district} at exp={sample_exp}, {primary_lane}",
            f"missing salary at start ({start_year}) or end ({end_year}) for {district}.",
        )

    peer_med = _median(peer_growth)
    growth_label = "Real annual growth" if real_wage else "Annual salary growth"

    table: list[list] = [["District", f"{start_year}", f"{end_year}", f"{target_window}-yr {growth_label}"]]
    labels: list[str] = []
    values: list[float] = []
    highlight_idx = None
    sorted_rows = sorted(rows, key=lambda r: (r[3] is None, -(r[3] or 0.0)))
    for i, (d, s, e, c) in enumerate(sorted_rows):
        marker = " ★" if d == district else ""
        table.append([
            d + marker,
            _fmt_money(s) if s is not None else "—",
            _fmt_money(e) if e is not None else "—",
            _fmt_pct(c) if c is not None else "—",
        ])
        labels.append(d)
        values.append(float(c) if c is not None else 0.0)
        if d == district:
            highlight_idx = i

    real_str = " (real, CPI-adjusted)" if real_wage else ""
    cpi_note = ""
    if real_wage and cpi_rate is not None:
        cpi_note = f" CPI-U over the same window: {_fmt_pct(cpi_rate)}/yr."
    elif real_wage and cpi_rate is None:
        cpi_note = " CPI-U baseline unavailable for this window — falling back to nominal."

    nar_district = (
        f"Over the past {target_window} years ({start_year} → {end_year}), "
        f"{district} salaries at {sample_exp} years/{primary_lane} grew at {_fmt_pct(growth_own)}/yr"
        f"{real_str}. Peer median is {_fmt_pct(peer_med)}/yr.{cpi_note} "
        f"That puts the district's recent compensation growth "
        f"{'ahead of' if (peer_med is not None and growth_own > peer_med) else 'behind' if peer_med is not None else 'in line with'} "
        f"the peer cohort."
    )
    nar_union = (
        f"Member salaries at {sample_exp} years and {primary_lane} grew {_fmt_pct(growth_own)} per year "
        f"compounded over {target_window} years{real_str}. Peers grew {_fmt_pct(peer_med)}.{cpi_note} "
        f"{'The district has been keeping pace.' if (peer_med is not None and growth_own >= peer_med) else 'The growth gap relative to peers is real and accumulating year over year.'}"
    )

    fn_line = f"Window: {start_year} → {end_year}, {target_window}-year compound annual growth."
    if real_wage:
        fn_line += " CPI-U source: BLS, U.S. city average. Real growth = nominal − CPI."
    if not footnotes:
        footnotes = [fn_line]
    else:
        footnotes.append(fn_line)

    # Narrative cites: own growth %, peer-median growth %, optionally CPI %.
    # Start/end dollar amounts are in the table only — exclude from audit.
    audit: dict[str, str] = {
        _fmt_pct(growth_own): (
            f"{district} {target_window}-yr CAGR at exp={sample_exp}/{primary_lane}, "
            f"{start_year} → {end_year}"
            + (f" minus CPI {_fmt_pct(cpi_rate)}" if (real_wage and cpi_rate is not None) else "")
        ),
    }
    if peer_med is not None:
        audit[_fmt_pct(peer_med)] = (
            f"Median of {len(peer_growth)} peer growth rates over the same window"
        )
    if real_wage and cpi_rate is not None:
        audit[_fmt_pct(cpi_rate)] = (
            f"CPI-U geometric mean over {start_year} → {end_year} (BLS, U.S. city avg)"
        )

    return {
        "title": f"{target_window}-Year Salary Growth vs Peers",
        "subtitle": f"{district} — {primary_lane} lane, {sample_exp} years experience ({start_year} → {end_year}){real_str}",
        "headline_number": growth_own,
        "headline_unit": ("% real / yr" if real_wage else "% / yr"),
        "table": table,
        "chart": {
            "type": "bar",
            "labels": labels,
            "values": values,
            "highlight_index": highlight_idx,
            "y_label": f"{target_window}-yr growth (%)",
        },
        "narrative_district": nar_district,
        "narrative_union": nar_union,
        "footnotes": footnotes,
        "audit": audit,
        "data_sufficient": True,
        "insufficient_reason": None,
        "coverage": _coverage(len(peers), len(peer_growth)),
    }


# Backwards-compat alias name (will resolve through ANALYSIS_RUNNERS dict).
analysis_cagr_vs_peers = analysis_salary_growth_vs_peers


# ---------------------------------------------------------------------------
# Analysis 3 — Stipend gap matrix
# ---------------------------------------------------------------------------

# Canonical stipend keys we display. Drives column order.
_STIPEND_KEYS: list[tuple[str, str]] = [
    ("nbct", "NBCT"),
    ("bilingual", "Bilingual"),
    ("sped", "SpEd"),
    ("hard_to_fill", "Hard-to-Fill"),
    ("hiring_bonus", "Hiring Bonus"),
    ("phd", "PhD/Doctoral"),
]


def _get_stipends(db, district_name: str, school_year: Optional[str]) -> dict:
    variants = _name_variants(district_name)
    placeholders = ",".join(["%s"] * len(variants))
    try:
        with db._cursor() as cur:
            params: list = list(variants)
            sy_clause = ""
            if school_year:
                sy_clause = " AND school_year = %s"
                params.append(school_year)
            cur.execute(
                f"""SELECT stipends FROM salary_rules
                      WHERE district_name IN ({placeholders}){sy_clause}
                      ORDER BY school_year DESC LIMIT 1""",
                tuple(params),
            )
            row = cur.fetchone()
            return row[0] or {} if row else {}
    except Exception:
        return {}


def _stipend_value_or_pct(stipends: dict, key: str) -> Optional[str]:
    """Return display string for stipend `key` ('$X,XXX' or 'Y.Y%') or None."""
    if not stipends:
        return None
    flat_keys = [key]
    if key == "sped":
        flat_keys = ["sped", "special_ed", "special_education"]
    if key == "phd":
        flat_keys = ["phd", "doctorate", "edd"]
    for k in flat_keys:
        if k in stipends and stipends[k]:
            try:
                return _fmt_money(int(stipends[k]))
            except (TypeError, ValueError):
                return str(stipends[k])
    pct_keys = [f"{key}_pct"]
    if key == "sped":
        pct_keys = ["sped_pct", "special_ed_pct"]
    for k in pct_keys:
        if k in stipends and stipends[k] is not None:
            try:
                return f"{float(stipends[k]):.1f}%"
            except (TypeError, ValueError):
                return str(stipends[k])
    return None


def _stipend_numeric(stipends: dict, key: str) -> Optional[float]:
    """Return a comparable numeric value for stipend (flat $ value, or
    pct converted to $ assuming a $50k base for pure ranking purposes).
    Used only to compute the highlight position; the table shows raw."""
    if not stipends:
        return None
    flat_keys = [key]
    if key == "sped":
        flat_keys = ["sped", "special_ed", "special_education"]
    if key == "phd":
        flat_keys = ["phd", "doctorate", "edd"]
    for k in flat_keys:
        v = stipends.get(k)
        if v not in (None, "", 0):
            try:
                return float(v)
            except (TypeError, ValueError):
                pass
    pct_keys = [f"{key}_pct"]
    if key == "sped":
        pct_keys = ["sped_pct", "special_ed_pct"]
    for k in pct_keys:
        v = stipends.get(k)
        if v not in (None, "", 0):
            try:
                return float(v) * 500.0  # 1% ≈ $500 of $50k baseline for sorting
            except (TypeError, ValueError):
                pass
    return None


def analysis_stipend_gap_matrix(
    db, *, district: str, peers: list[str],
    year: Optional[str] = None,
    **_,
) -> dict:
    school_year = year or _find_school_year(db, district)
    all_d = _all_districts(district, peers)

    stipends_map: dict[str, dict] = {}
    for d in all_d:
        sy = school_year if d == district else (
            _find_school_year(db, d, school_year) or _find_school_year(db, d)
        )
        stipends_map[d] = _get_stipends(db, d, sy)

    # Coverage: peers with ANY stipend data
    peers_with_data = sum(1 for p in peers if stipends_map.get(p))

    # Build header + rows
    header = ["District"] + [label for _, label in _STIPEND_KEYS]
    table: list[list] = [header]
    own = stipends_map.get(district, {})

    # Count gaps where own is missing but at least one peer has it
    gap_count = 0
    behind_keys: list[str] = []
    peer_max_for_key: dict[str, Optional[float]] = {}
    for key, label in _STIPEND_KEYS:
        own_n = _stipend_numeric(own, key)
        peer_ns = [_stipend_numeric(stipends_map[p], key) for p in peers]
        peer_ns = [v for v in peer_ns if v is not None]
        peer_max = max(peer_ns) if peer_ns else None
        peer_max_for_key[key] = peer_max
        if (own_n is None and peer_max is not None) or (
            own_n is not None and peer_max is not None and own_n < peer_max
        ):
            gap_count += 1
            behind_keys.append(label)

    # Build chart: x=stipend type, value = count of peers offering this stipend
    chart_labels = [label for _, label in _STIPEND_KEYS]
    chart_values = []
    for key, _label in _STIPEND_KEYS:
        n_peers_with = sum(
            1 for p in peers
            if _stipend_numeric(stipends_map.get(p, {}), key) is not None
        )
        chart_values.append(float(n_peers_with))

    for d in all_d:
        marker = " ★" if d == district else ""
        row: list = [d + marker]
        for key, _label in _STIPEND_KEYS:
            row.append(_stipend_value_or_pct(stipends_map[d], key) or "—")
        table.append(row)

    # Derive concrete dollar example for narrative — peer max in ANY category
    sample_amounts = [v for v in peer_max_for_key.values() if v is not None]
    sample_min = min(sample_amounts) if sample_amounts else None
    sample_max = max(sample_amounts) if sample_amounts else None

    footnotes = []
    own_url = _get_source_url(db, district, school_year)
    if own_url:
        footnotes.append(f"{district}: {own_url}")
    for p in peers:
        sy = _find_school_year(db, p, school_year) or _find_school_year(db, p)
        u = _get_source_url(db, p, sy)
        if u:
            footnotes.append(f"{p}: {u}")
    if not footnotes:
        footnotes.append("Source URLs unavailable for cited districts.")

    range_str = (
        f" Peers offer {_fmt_money(sample_min)}–{_fmt_money(sample_max)} on the categories where they pay."
        if sample_min is not None and sample_max is not None and sample_min != sample_max
        else (f" Peers offer up to {_fmt_money(sample_max)}." if sample_max is not None else "")
    )

    # Compute base-salary caveat at MA/10 — if the focal district pays
    # >$5k above peer-median base, prepend a caveat to the narrative so
    # stipend gaps aren't read in isolation. This is the "Total
    # Compensation Gap" reframe: base + stipend together drive the
    # bargaining picture.
    base_caveat = ""
    own_base_ma10: Optional[int] = None
    peer_med_base_ma10: Optional[float] = None
    own_base_hit = _get_salary_at(db, district, school_year, 10, "MA")
    if own_base_hit:
        own_base_ma10 = own_base_hit[0]
    peer_bases: list[float] = []
    for p in peers:
        psy = _find_school_year(db, p, school_year) or _find_school_year(db, p)
        ph = _get_salary_at(db, p, psy, 10, "MA")
        if ph:
            peer_bases.append(float(ph[0]))
    peer_med_base_ma10 = _median(peer_bases)
    if (
        own_base_ma10 is not None
        and peer_med_base_ma10 is not None
        and own_base_ma10 > peer_med_base_ma10 + 5000
    ):
        base_diff = own_base_ma10 - peer_med_base_ma10
        base_caveat = (
            f"Stipend gaps below should be read in context — {district} pays "
            f"{_fmt_money(base_diff)} more than peer-median base salary at MA/10y "
            f"({_fmt_money(own_base_ma10)} vs {_fmt_money(peer_med_base_ma10)}). "
            f"Bargaining priority depends on whether members value targeted stipends "
            f"or base-salary lift. "
        )

    nar_district = (
        f"{base_caveat}"
        f"{district} lags peers on {gap_count} of {len(_STIPEND_KEYS)} stipend categories "
        f"({', '.join(behind_keys) if behind_keys else 'none'}).{range_str} "
        f"For competitive recruiting in hard-to-fill areas, consider matching peer-best stipend "
        f"levels for the categories where the district trails."
    )
    nar_union = (
        f"{base_caveat}"
        f"Across {len(_STIPEND_KEYS)} core stipend categories, members in {district} are missing or "
        f"under-paid on {gap_count}: {', '.join(behind_keys) if behind_keys else 'none'}.{range_str} "
        f"Each category represents potential recurring compensation peers already pay — these are "
        f"concrete asks for the bargaining table."
    )

    audit: dict[str, str] = {}
    if sample_min is not None:
        audit[_fmt_money(sample_min)] = (
            f"Lowest peer-max stipend across {len(_STIPEND_KEYS)} categories"
        )
    if sample_max is not None:
        audit[_fmt_money(sample_max)] = (
            f"Highest peer-max stipend across {len(_STIPEND_KEYS)} categories"
        )
    # Base-caveat numbers: only attribute if they actually appear in the
    # narrative (i.e. caveat fired).
    if base_caveat and own_base_ma10 is not None:
        audit[_fmt_money(own_base_ma10)] = (
            f"{district} base salary at MA/10y, year={school_year}"
        )
    if base_caveat and peer_med_base_ma10 is not None:
        audit[_fmt_money(peer_med_base_ma10)] = (
            f"Median base salary at MA/10y across {len(peer_bases)} peer(s)"
        )
    if base_caveat and own_base_ma10 is not None and peer_med_base_ma10 is not None:
        audit[_fmt_money(own_base_ma10 - peer_med_base_ma10)] = (
            f"{district} base − peer median base at MA/10y"
        )

    # Append job-data correlation footnote when there's a stipend gap on
    # a hiring-pressure category. Heuristic only — see _correlate_job_postings
    # for the no-causality guardrail language.
    behind_lower = {b.lower() for b in behind_keys}
    correlation_footnotes: list[str] = []
    for fragment, category_label in [
        ("sped", "SpEd"),
        ("bilingual", "Bilingual"),
        ("nbct", "NBCT"),
    ]:
        if fragment in behind_lower or category_label.lower() in behind_lower:
            note = _correlate_job_postings(db, district, fragment)
            if note:
                correlation_footnotes.append(note)
    footnotes = footnotes + correlation_footnotes

    return {
        "title": "Total Compensation Gap",
        "subtitle": f"{district} vs peers — {school_year or 'most recent year available'}",
        "headline_number": gap_count,
        "headline_unit": f"of {len(_STIPEND_KEYS)} categories trailing peer-best",
        "table": table,
        "chart": {
            "type": "bar",
            "labels": chart_labels,
            "values": chart_values,
            "highlight_index": None,
            "y_label": "Peer districts offering",
        },
        "narrative_district": nar_district,
        "narrative_union": nar_union,
        "footnotes": footnotes,
        "audit": audit,
        "data_sufficient": True,
        "insufficient_reason": None,
        "coverage": _coverage(len(peers), peers_with_data),
    }


# ---------------------------------------------------------------------------
# Analysis 4 — Recruiting curve (BA/0) — multi-lane capable
# ---------------------------------------------------------------------------

def analysis_recruiting_curve_ba0(
    db, *, district: str, peers: list[str],
    year: Optional[str] = None,
    sample_lane: Union[str, list[str]] = "BA",
    **_,
) -> dict:
    lanes = _normalize_lanes(sample_lane, default="BA")
    multi = len(lanes) > 1

    school_year = year or _find_school_year(db, district)
    all_d = _all_districts(district, peers)

    # Batched [N] queries for entry pay (exp=0) across all lanes and districts
    lane_d_to_val, hit_cache = _batch_fetch_district_salaries_cached(
        db, district, peers, 0, lanes, school_year
    )

    footnotes: list[str] = []
    sy_map = {}
    for d in all_d:
        if d == district:
            sy_map[d] = school_year
        else:
            sy_map[d] = _find_school_year(db, d, school_year) or _find_school_year(db, d)

    # Record lane fallbacks and URLs
    for d in all_d:
        sy = sy_map.get(d)
        for ln in lanes:
            hit = hit_cache.get((d, sy, 0, ln))
            _record_lane_fallback(footnotes, d, ln, hit)
        if d != district:
            url = _get_source_url(db, d, sy)
            if url and not any(url in f for f in footnotes):
                footnotes.append(f"{d}: {url}")

    primary_lane = lanes[0]
    own = lane_d_to_val[primary_lane].get(district)
    if own is None:
        return _insufficient(
            "Recruiting curve (entry pay)",
            f"{district} entry pay",
            f"{district} has no {primary_lane}/exp=0 entry on its schedule for {school_year}.",
        )

    valid = [(d, v) for d, v in lane_d_to_val[primary_lane].items() if v is not None]
    valid_sorted = sorted(valid, key=lambda r: -r[1])
    rank = next((i + 1 for i, (d, _v) in enumerate(valid_sorted) if d == district), None)
    top_name, top_val = valid_sorted[0]
    gap_to_top = top_val - own

    # Per-lane "absent from schedule" map. n/a + footnote when lane is
    # genuinely missing from a district's CBA; "—" when the lane exists but
    # the (exp=0) point isn't populated.
    lane_absent: dict[str, set[str]] = {ln: set() for ln in lanes}
    for ln in lanes:
        for d in all_d:
            if lane_d_to_val[ln].get(d) is None and not _district_has_lane(db, d, ln):
                lane_absent[ln].add(d)
                note = f"{d}: {ln} lane not in schedule (uses {ln} variants — see source CBA)"
                if note not in footnotes:
                    footnotes.append(note)

    def _cell(v, d, ln):
        if v is not None:
            return _fmt_money(v)
        return "n/a" if d in lane_absent[ln] else "—"

    if multi:
        ordered = all_d
        chart_values: list[list[float]] = []
        for ln in lanes:
            vals: list[float] = []
            for d in ordered:
                v = lane_d_to_val[ln].get(d)
                vals.append(float(v) if v is not None else 0.0)
            chart_values.append(vals)
        chart = {
            "type": "grouped_bar",
            "labels": ordered,
            "groups": lanes,
            "values": chart_values,
            "highlight_index": ordered.index(district) if district in ordered else None,
            "y_label": "Entry pay ($)",
        }
        header = ["District"] + lanes
        table: list[list] = [header]
        for d in ordered:
            marker = " ★" if d == district else ""
            row: list = [d + marker]
            for ln in lanes:
                v = lane_d_to_val[ln].get(d)
                row.append(_cell(v, d, ln))
            table.append(row)
    else:
        labels: list[str] = []
        values: list[float] = []
        highlight_idx = None
        table = [["Rank", "District", f"{primary_lane}, Year 0 entry pay"]]
        for i, (d, v) in enumerate(valid_sorted):
            marker = " ★" if d == district else ""
            table.append([str(i + 1), d + marker, _fmt_money(v)])
            labels.append(d)
            values.append(float(v))
            if d == district:
                highlight_idx = i
        for d, v in [(d, v) for d, v in lane_d_to_val[primary_lane].items() if v is None]:
            table.append(["—", d, _cell(v, d, primary_lane)])
        chart = {
            "type": "bar",
            "labels": labels,
            "values": values,
            "highlight_index": highlight_idx,
            "y_label": "Entry pay ($)",
        }

    nar_district = (
        f"Entry pay ({primary_lane}, year 0) at {district}: {_fmt_money(own)}. "
        f"That ranks #{rank} of {len(valid)} in the peer cohort. The top of the cohort is "
        f"{top_name} at {_fmt_money(top_val)} — a {_fmt_money(gap_to_top)} gap. "
        f"{'No gap to top — district is the recruiting leader.' if gap_to_top == 0 else 'Closing this entry-pay gap is the highest-leverage move for new-teacher recruiting.'}"
    )
    nar_union = (
        f"New teachers at {district} start at {_fmt_money(own)} on the {primary_lane} scale — "
        f"#{rank} of {len(valid)} peer districts. The top of the cohort, {top_name}, "
        f"starts new hires at {_fmt_money(top_val)}, a {_fmt_money(gap_to_top)} difference. "
        f"This is the number prospective members compare when choosing where to start their career."
    )

    audit: dict[str, str] = {
        _fmt_money(own): f"{district} entry pay at exp=0, lane={primary_lane}, year={school_year}",
        _fmt_money(top_val): f"{top_name} entry pay (cohort leader) at exp=0, lane={primary_lane}",
        _fmt_money(gap_to_top): (
            f"Gap to top: {top_name} {_fmt_money(top_val)} − {district} {_fmt_money(own)}"
        ),
    }

    return {
        "title": f"Recruiting Curve ({primary_lane} / Year 0)",
        "subtitle": f"{district} entry pay vs peers ({school_year})",
        "headline_number": own,
        "headline_unit": "$ entry pay",
        "table": table,
        "chart": chart,
        "narrative_district": nar_district,
        "narrative_union": nar_union,
        "footnotes": footnotes or ["Source URLs unavailable for cited districts."],
        "audit": audit,
        "data_sufficient": True,
        "insufficient_reason": None,
        "coverage": _coverage(len(peers), len(valid) - (1 if district in dict(valid) else 0)),
    }


# ---------------------------------------------------------------------------
# Analysis 5 — Top of scale — multi-lane capable
# ---------------------------------------------------------------------------

def _max_salary_for(db, district_name: str, school_year: Optional[str], lane: Optional[str] = None) -> Optional[int]:
    variants = _name_variants(district_name)
    placeholders = ",".join(["%s"] * len(variants))
    try:
        with db._cursor() as cur:
            params: list = list(variants)
            sy_clause = ""
            if school_year:
                sy_clause = " AND school_year = %s"
                params.append(school_year)
            lane_clause = ""
            if lane:
                lane_clause = " AND LOWER(education_lane) = LOWER(%s)"
                params.append(lane)
            cur.execute(
                f"""SELECT MAX(salary_amount) FROM salary_schedules
                      WHERE district_name IN ({placeholders}){sy_clause}{lane_clause}""",
                tuple(params),
            )
            row = cur.fetchone()
            return int(row[0]) if (row and row[0] is not None) else None
    except Exception:
        return None


def analysis_top_of_scale(
    db, *, district: str, peers: list[str],
    year: Optional[str] = None,
    sample_lane: Union[str, list[str], None] = None,
    **_,
) -> dict:
    # Multi-lane: per-lane top. Single/None: overall max across all lanes.
    raw = sample_lane
    lanes = _normalize_lanes(raw, default="") if raw else []
    multi = len(lanes) > 1

    school_year = year or _find_school_year(db, district)
    all_d = _all_districts(district, peers)
    footnotes: list[str] = []

    if not lanes:
        # Original single-row "overall max" behavior
        rows: list[tuple[str, Optional[int]]] = []
        for d in all_d:
            sy = school_year if d == district else (
                _find_school_year(db, d, school_year) or _find_school_year(db, d)
            )
            v = _max_salary_for(db, d, sy)
            rows.append((d, v))
            if v is not None:
                url = _get_source_url(db, d, sy)
                if url:
                    footnotes.append(f"{d}: {url}")

        own = next((v for n, v in rows if n == district), None)
        if own is None:
            return _insufficient(
                "Top of scale",
                f"{district} max salary",
                f"{district} has no salary_schedules rows for {school_year}.",
            )

        valid = [(d, v) for d, v in rows if v is not None]
        valid_sorted = sorted(valid, key=lambda r: -r[1])
        rank = next((i + 1 for i, (d, _) in enumerate(valid_sorted) if d == district), None)
        top_name, top_val = valid_sorted[0]
        gap = top_val - own

        table: list[list] = [["Rank", "District", "Max salary on schedule"]]
        labels, values, highlight_idx = [], [], None
        for i, (d, v) in enumerate(valid_sorted):
            marker = " ★" if d == district else ""
            table.append([str(i + 1), d + marker, _fmt_money(v)])
            labels.append(d)
            values.append(float(v))
            if d == district:
                highlight_idx = i
        for d, v in [(d, v) for d, v in rows if v is None]:
            table.append(["—", d, "—"])

        chart = {
            "type": "bar",
            "labels": labels,
            "values": values,
            "highlight_index": highlight_idx,
            "y_label": "Max salary ($)",
        }
        coverage = _coverage(len(peers), len(valid) - (1 if any(d == district for d, _ in valid) else 0))
    else:
        # Multi-lane: top per lane per district — batched [N] queries
        max_salaries = _batch_fetch_max_salaries(db, district, peers, school_year, lanes=lanes)
        lane_d_to_val: dict[str, dict[str, Optional[int]]] = {ln: {} for ln in lanes}
        sy_map = {}
        for d in all_d:
            if d == district:
                sy_map[d] = school_year
            else:
                sy_map[d] = _find_school_year(db, d, school_year) or _find_school_year(db, d)
            for ln in lanes:
                lane_d_to_val[ln][d] = max_salaries.get((d, ln))
            url = _get_source_url(db, d, sy_map[d])
            if url and not any(url in f for f in footnotes):
                footnotes.append(f"{d}: {url}")

        primary_lane = lanes[0]
        own = lane_d_to_val[primary_lane].get(district)
        if own is None:
            return _insufficient(
                "Top of scale",
                f"{district} max salary on {primary_lane}",
                f"{district} has no {primary_lane} salary_schedules rows for {school_year}.",
            )

        if multi:
            ordered = all_d
            chart_values: list[list[float]] = []
            for ln in lanes:
                vals: list[float] = []
                for d in ordered:
                    v = lane_d_to_val[ln].get(d)
                    vals.append(float(v) if v is not None else 0.0)
                chart_values.append(vals)
            chart = {
                "type": "grouped_bar",
                "labels": ordered,
                "groups": lanes,
                "values": chart_values,
                "highlight_index": ordered.index(district) if district in ordered else None,
                "y_label": "Max salary ($)",
            }
            header = ["District"] + lanes
            table = [header]
            for d in ordered:
                marker = " ★" if d == district else ""
                row: list = [d + marker]
                for ln in lanes:
                    v = lane_d_to_val[ln].get(d)
                    row.append(_fmt_money(v) if v is not None else "—")
                table.append(row)
        else:
            # Single-lane via the multi-lane path (lanes=["MA"]). Build
            # ranked table + bar chart for that one lane. Without this
            # block the return below references unbound `table`/`chart`
            # → NameError → 500.
            valid_single = [(d, v) for d, v in lane_d_to_val[primary_lane].items() if v is not None]
            valid_single_sorted = sorted(valid_single, key=lambda r: -r[1])
            table = [["Rank", "District", f"Max salary on {primary_lane}"]]
            labels, values, highlight_idx = [], [], None
            for i, (d, v) in enumerate(valid_single_sorted):
                marker = " ★" if d == district else ""
                table.append([str(i + 1), d + marker, _fmt_money(v)])
                labels.append(d)
                values.append(float(v))
                if d == district:
                    highlight_idx = i
            for d, v in lane_d_to_val[primary_lane].items():
                if v is None:
                    if not _district_has_lane(db, d, primary_lane):
                        table.append(["—", d, "n/a"])
                        note = (
                            f"{d}: {primary_lane} lane not in schedule "
                            f"(uses {primary_lane} variants — see source CBA)"
                        )
                        if note not in footnotes:
                            footnotes.append(note)
                    else:
                        table.append(["—", d, "—"])
            chart = {
                "type": "bar",
                "labels": labels,
                "values": values,
                "highlight_index": highlight_idx,
                "y_label": f"Max salary on {primary_lane} ($)",
            }

        valid = [(d, v) for d, v in lane_d_to_val[primary_lane].items() if v is not None]
        valid_sorted = sorted(valid, key=lambda r: -r[1])
        rank = next((i + 1 for i, (d, _) in enumerate(valid_sorted) if d == district), None)
        top_name, top_val = valid_sorted[0]
        gap = top_val - own
        coverage = _coverage(len(peers), len(valid) - (1 if any(d == district for d, _ in valid) else 0))

    nar_district = (
        f"Top-of-scale salary at {district}: {_fmt_money(own)}. "
        f"Rank #{rank} of {len(valid)}. Cohort leader is {top_name} at {_fmt_money(top_val)} "
        f"({_fmt_money(gap)} gap). The top-of-scale number is what veteran teachers compare when "
        f"deciding whether to stay or transfer to a peer."
    )
    nar_union = (
        f"Veteran members at {district} cap out at {_fmt_money(own)} — #{rank} of {len(valid)} "
        f"peer districts. {top_name} pays its veterans up to {_fmt_money(top_val)}, "
        f"{_fmt_money(gap)} more. Top-of-scale is where career-long compensation gaps compound."
    )

    lane_suffix = f" on {lanes[0]}" if lanes else ""
    audit: dict[str, str] = {
        _fmt_money(own): f"{district} max salary{lane_suffix}, year={school_year}",
        _fmt_money(top_val): f"{top_name} max salary{lane_suffix} (cohort leader)",
        _fmt_money(gap): (
            f"Gap to top: {top_name} {_fmt_money(top_val)} − {district} {_fmt_money(own)}"
        ),
    }

    return {
        "title": "Top of Scale",
        "subtitle": f"{district} max salary vs peers ({school_year})" + (f" — {'/'.join(lanes)}" if lanes else ""),
        "headline_number": own,
        "headline_unit": "$ max",
        "table": table,
        "chart": chart,
        "narrative_district": nar_district,
        "narrative_union": nar_union,
        "footnotes": footnotes or ["Source URLs unavailable for cited districts."],
        "audit": audit,
        "data_sufficient": True,
        "insufficient_reason": None,
        "coverage": coverage,
    }


# ---------------------------------------------------------------------------
# Analysis 6 — Lane premium (MA - BA at exp=10) — multi-lane capable
# ---------------------------------------------------------------------------

def analysis_lane_premium(
    db, *, district: str, peers: list[str],
    year: Optional[str] = None,
    sample_lane: Union[str, list[str], None] = None,
    **_,
) -> dict:
    """Premium between lanes at exp=10. Batched 2+N _get_salary_at calls into 1 batch helper."""
    # When multi-lane is provided, compute (lane_i − BA) per lane.
    # Default behavior: MA−BA at exp=10.
    raw_lanes = _normalize_lanes(sample_lane, default="MA") if sample_lane else ["MA"]
    multi = len(raw_lanes) > 1

    school_year = year or _find_school_year(db, district)
    all_d = _all_districts(district, peers)
    footnotes: list[str] = []

    # Batch fetch BA + all requested lanes at exp=10
    lanes_to_fetch = ["BA"] + raw_lanes
    ba_lane_result, hit_cache = _batch_fetch_salary_at_exp(
        db, district, peers, 10, lanes_to_fetch, school_year
    )
    # Batched 1 + N queries into 1 + N where N = num_districts

    # Unpack results
    ba_map: dict[str, Optional[int]] = {}
    lane_d_to_val: dict[str, dict[str, Optional[int]]] = {ln: {} for ln in raw_lanes}

    for d in all_d:
        ba_map[d] = ba_lane_result.get((d, "BA"))
        for ln in raw_lanes:
            lane_d_to_val[ln][d] = ba_lane_result.get((d, ln))

    # Record fallbacks and URLs from hit cache
    sy_map = {}
    for d in all_d:
        if d == district:
            sy_map[d] = school_year
        else:
            sy_map[d] = (_find_school_year(db, d, school_year) or
                         _find_school_year(db, d))

    for d in all_d:
        sy = sy_map.get(d)
        _record_lane_fallback(footnotes, d, "BA", hit_cache.get((d, "BA")))
        for ln in raw_lanes:
            _record_lane_fallback(footnotes, d, ln, hit_cache.get((d, ln)))
        if ba_map[d] is not None or any(lane_d_to_val[ln].get(d) for ln in raw_lanes):
            url = _get_source_url(db, d, sy)
            if url and not any(url in f for f in footnotes):
                footnotes.append(f"{d}: {url}")

    primary_lane = raw_lanes[0]
    own_ba = ba_map.get(district)
    own_up = lane_d_to_val[primary_lane].get(district)
    own_prem = (own_up - own_ba) if (own_ba is not None and own_up is not None) else None
    if own_prem is None:
        return _insufficient(
            "Lane premium",
            f"{district} {primary_lane}-BA at exp=10",
            f"{district} missing BA or {primary_lane} at experience=10 for {school_year}.",
        )

    # Build premiums per (district, lane)
    prems: dict[str, dict[str, Optional[int]]] = {ln: {} for ln in raw_lanes}
    for ln in raw_lanes:
        for d in all_d:
            up = lane_d_to_val[ln].get(d)
            ba = ba_map.get(d)
            prems[ln][d] = (up - ba) if (up is not None and ba is not None) else None

    peer_med = _median([
        v for d, v in prems[primary_lane].items()
        if v is not None and d != district
    ])

    if multi:
        ordered = all_d
        chart_values: list[list[float]] = []
        for ln in raw_lanes:
            vals: list[float] = []
            for d in ordered:
                v = prems[ln].get(d)
                vals.append(float(v) if v is not None else 0.0)
            chart_values.append(vals)
        chart = {
            "type": "grouped_bar",
            "labels": ordered,
            "groups": [f"{ln}−BA" for ln in raw_lanes],
            "values": chart_values,
            "highlight_index": ordered.index(district) if district in ordered else None,
            "y_label": "Lane premium ($)",
        }
        header = ["District", "BA exp=10"] + [f"{ln}−BA" for ln in raw_lanes]
        table: list[list] = [header]
        for d in ordered:
            marker = " ★" if d == district else ""
            row: list = [d + marker, _fmt_money(ba_map.get(d))]
            for ln in raw_lanes:
                v = prems[ln].get(d)
                row.append(_fmt_money(v) if v is not None else "—")
            table.append(row)
    else:
        rows = [
            (d, ba_map.get(d), lane_d_to_val[primary_lane].get(d), prems[primary_lane].get(d))
            for d in all_d
        ]
        sorted_rows = sorted(rows, key=lambda r: (r[3] is None, -(r[3] or 0)))
        labels, values, highlight_idx = [], [], None
        table = [["District", "BA exp=10", f"{primary_lane} exp=10", "Lane premium"]]
        for i, (d, ba_v, up_v, prem) in enumerate(sorted_rows):
            marker = " ★" if d == district else ""
            table.append([
                d + marker, _fmt_money(ba_v), _fmt_money(up_v),
                _fmt_money(prem) if prem is not None else "—",
            ])
            labels.append(d)
            values.append(float(prem) if prem is not None else 0.0)
            if d == district:
                highlight_idx = i
        chart = {
            "type": "bar",
            "labels": labels,
            "values": values,
            "highlight_index": highlight_idx,
            "y_label": f"{primary_lane} − BA at exp=10 ($)",
        }

    nar_district = (
        f"At {district}, the {primary_lane} premium over BA at experience=10 is {_fmt_money(own_prem)} per year. "
        f"Peer median premium is {_fmt_money(peer_med)}. "
        f"This is the recurring incentive teachers see for completing a master's — "
        f"an under-market premium pushes them to peer districts for the same degree investment."
    )
    nar_union = (
        f"Members who earned a {primary_lane} see a {_fmt_money(own_prem)}/year premium at experience=10 in "
        f"{district}, vs. a {_fmt_money(peer_med)} peer median. "
        f"This is where the district says with its wallet how much it values continued education — "
        f"and where the bargaining team can point to a defensible peer benchmark."
    )

    valid_count = sum(1 for d, v in prems[primary_lane].items() if v is not None and d != district)
    audit: dict[str, str] = {
        _fmt_money(own_prem): (
            f"{district} {primary_lane} premium = {_fmt_money(own_up)} − BA {_fmt_money(own_ba)} at exp=10"
        ),
    }
    if peer_med is not None:
        audit[_fmt_money(peer_med)] = (
            f"Median {primary_lane}−BA premium across {valid_count} peer(s) at exp=10"
        )
    return {
        "title": f"Lane Premium ({primary_lane} − BA at exp=10)",
        "subtitle": f"{district} reward-for-degree vs peers ({school_year})",
        "headline_number": own_prem,
        "headline_unit": f"$ {primary_lane} premium",
        "table": table,
        "chart": chart,
        "narrative_district": nar_district,
        "narrative_union": nar_union,
        "footnotes": footnotes or ["Source URLs unavailable for cited districts."],
        "audit": audit,
        "data_sufficient": True,
        "insufficient_reason": None,
        "coverage": _coverage(len(peers), valid_count),
    }


# ---------------------------------------------------------------------------
# Analysis 7 — COLA-adjusted pay
# ---------------------------------------------------------------------------

def analysis_cola_adjusted(
    db, *, district: str, peers: list[str],
    sample_exp: int = 10, sample_lane: Union[str, list[str]] = "MA",
    year: Optional[str] = None,
    **_,
) -> dict:
    primary_lane = _normalize_lanes(sample_lane, default="MA")[0]
    school_year = year or _find_school_year(db, district)
    all_d = _all_districts(district, peers)

    # Batched [N] queries for salary at sample_exp/lane across all districts
    salary_map, hit_cache = _batch_fetch_salary_at_single_exp(
        db, district, peers, sample_exp, primary_lane, school_year
    )

    rows: list[tuple[str, Optional[int], int, Optional[float]]] = []
    footnotes: list[str] = []
    sy_map = {}

    for d in all_d:
        if d == district:
            sy_map[d] = school_year
        else:
            sy_map[d] = _find_school_year(db, d, school_year) or _find_school_year(db, d)

        meta = _get_district_meta(db, d)
        coli = int(meta.get("coli_index") or 100)
        hit = hit_cache.get(d)
        _record_lane_fallback(footnotes, d, primary_lane, hit)
        raw = hit[0] if hit else None
        adj = (float(raw) * 100.0 / coli) if (raw is not None and coli) else None
        rows.append((d, raw, coli, adj))
        if raw is not None:
            url = _get_source_url(db, d, sy_map[d])
            if url:
                footnotes.append(f"{d}: {url}")

    own_raw = next((r for n, r, _c, _a in rows if n == district), None)
    own_adj = next((a for n, _r, _c, a in rows if n == district), None)
    if own_raw is None:
        return _insufficient(
            "COLA-adjusted pay",
            f"{district} adj. salary",
            f"{district} has no salary at exp={sample_exp}/{primary_lane} for {school_year}.",
        )

    raw_sorted = sorted(
        [(d, r, _c, a) for d, r, _c, a in rows if r is not None],
        key=lambda x: -x[1],
    )
    adj_sorted = sorted(
        [(d, r, _c, a) for d, r, _c, a in rows if a is not None],
        key=lambda x: -x[3],
    )
    raw_rank = next((i + 1 for i, (d, _r, _c, _a) in enumerate(raw_sorted) if d == district), None)
    adj_rank = next((i + 1 for i, (d, _r, _c, _a) in enumerate(adj_sorted) if d == district), None)
    flip = (raw_rank is not None and adj_rank is not None and raw_rank != adj_rank)

    table: list[list] = [["District", "Raw salary", "COLI", "COLA-adjusted", "Raw rank", "Adj. rank"]]
    raw_rank_map = {d: i + 1 for i, (d, _, __, ___) in enumerate(raw_sorted)}
    adj_rank_map = {d: i + 1 for i, (d, _, __, ___) in enumerate(adj_sorted)}
    labels, values, highlight_idx = [], [], None
    for i, (d, r, c, a) in enumerate(adj_sorted):
        marker = " ★" if d == district else ""
        table.append([
            d + marker, _fmt_money(r), str(c),
            _fmt_money(a),
            str(raw_rank_map.get(d, "—")),
            str(adj_rank_map.get(d, "—")),
        ])
        labels.append(d)
        values.append(float(a))
        if d == district:
            highlight_idx = i
    for d, r, c, a in [(d, r, c, a) for d, r, c, a in rows if a is None]:
        table.append([d, _fmt_money(r) if r else "—", str(c), "—", "—", "—"])

    own_coli_for_narrative = next((c for n, _, c, __ in rows if n == district), 100)

    # Peer median in adjusted (purchasing-power) terms — leads the
    # purchasing-power reframe.
    peer_adj_values = [a for d, _, _c, a in rows if a is not None and d != district]
    peer_med_adj = _median(peer_adj_values)

    nar_district = (
        f"{district}'s {_fmt_money(own_raw)} salary at exp={sample_exp}/{primary_lane} "
        f"represents {_fmt_money(own_adj)} in standardized purchasing power "
        f"(COLI={own_coli_for_narrative}, where 100=baseline) — peer median in the same "
        f"purchasing-power units is {_fmt_money(peer_med_adj)}. "
        f"In raw dollars {district} ranks #{raw_rank}; on a what-the-paycheck-actually-buys basis, "
        f"#{adj_rank}. "
        f"{'Cost-of-living changes the picture — a higher nominal paycheck does not always mean more take-home equivalence.' if flip else 'Purchasing-power ranking matches raw ranking — no flip.'}"
    )
    nar_union = (
        f"Members at {district} earn {_fmt_money(own_raw)} (#{raw_rank}). After normalizing "
        f"for what those dollars buy locally, the equivalent purchasing power is "
        f"{_fmt_money(own_adj)} (#{adj_rank}); peer median in the same units is "
        f"{_fmt_money(peer_med_adj)}. "
        f"{'Members in lower-COLI peers may take home more in real terms — a leverage point in negotiations.' if flip else 'COLI adjustment does not change the relative position vs peers.'}"
    )

    valid_count = sum(1 for _d, _r, _c, a in rows if a is not None and _d != district)

    own_coli = next((c for n, _, c, __ in rows if n == district), 100)
    audit: dict[str, str] = {
        _fmt_money(own_raw): f"{district} raw salary at exp={sample_exp}/{primary_lane}, year={school_year}",
    }
    if own_adj is not None:
        audit[_fmt_money(own_adj)] = (
            f"{district} {_fmt_money(own_raw)} ÷ COLI({own_coli}/100) — purchasing-power-adjusted"
        )
    if peer_med_adj is not None:
        audit[_fmt_money(peer_med_adj)] = (
            f"Median COLA-adjusted salary across {len(peer_adj_values)} peer(s) at exp={sample_exp}/{primary_lane}"
        )

    # Scorecard fields. Compare focal's adjusted purchasing power vs peer median
    # in adjusted dollars. flip = raw and adjusted ranks differ.
    if own_adj is None or peer_med_adj is None:
        status = "—"
        headline_metric = f"{_fmt_money(own_adj)} adjusted (#{adj_rank}); peer median unavailable"
    else:
        diff = own_adj - peer_med_adj
        if diff < -100:
            status = "Below peer median"
        elif diff > 100:
            status = "Above peer median"
        else:
            status = "At peer median"
        headline_metric = (
            f"{_fmt_money(own_adj)} purchasing power (#{adj_rank}); peer median {_fmt_money(peer_med_adj)}"
            + (" — ranking flips after COLI" if flip else "")
        )

    return {
        "title": "COLA-Adjusted Pay",
        "subtitle": f"{district} at exp={sample_exp}/{primary_lane} ({school_year}) — raw vs cost-of-living adjusted",
        "headline_number": own_adj if own_adj is not None else 0,
        "headline_unit": "$ adjusted",
        "headline_metric": headline_metric,
        "status": status,
        "table": table,
        "chart": {
            "type": "bar",
            "labels": labels,
            "values": values,
            "highlight_index": highlight_idx,
            "y_label": "COLA-adjusted salary ($)",
        },
        "narrative_district": nar_district,
        "narrative_union": nar_union,
        "footnotes": footnotes or ["COLI source: districts.coli_index (100 = baseline)."],
        "audit": audit,
        "data_sufficient": True,
        "insufficient_reason": None,
        "coverage": _coverage(len(peers), valid_count),
    }


# ---------------------------------------------------------------------------
# Analysis 8 — Lifetime earnings ladder (HAS3 + 10y reframe)
# ---------------------------------------------------------------------------

def _project_lifetime(
    db, district_name: str, school_year: Optional[str],
    exp_start: int, lane: str,
    horizon: int = 30,
) -> Optional[list[int]]:
    """Project per-year salaries for `horizon` years. Mirrors the public
    /api/calculate-lifetime-earnings logic so memo numbers match the
    salary calculator: applies max_entry_experience cap, the
    experience_to_step band conversion (BVSD pattern), and longevity bonuses
    from extra_rules.

    Returns a list of length `horizon`, or None if no schedule available.
    """
    from utils.salary_utils import apply_experience_to_step

    variants = _name_variants(district_name)
    placeholders = ",".join(["%s"] * len(variants))
    try:
        with db._cursor() as cur:
            # Pull rules first so we know the cap + step-band + stipend config.
            rules_params: list = list(variants)
            rules_sy_clause = ""
            if school_year:
                rules_sy_clause = " AND school_year = %s"
                rules_params.append(school_year)
            cur.execute(
                f"""SELECT max_entry_experience, stipends, extra_rules, school_year
                      FROM salary_rules
                     WHERE district_name IN ({placeholders}){rules_sy_clause}
                     ORDER BY school_year DESC LIMIT 1""",
                tuple(rules_params),
            )
            rules_row = cur.fetchone()
            if not rules_row:
                return None
            max_exp_rule, stipends_json, extra_rules_json, resolved_sy = rules_row
            extra_rules = extra_rules_json or {}

            cur.execute(
                f"""SELECT experience_years, salary_amount
                      FROM salary_schedules
                     WHERE district_name IN ({placeholders})
                       AND school_year = %s
                       AND LOWER(education_lane) = LOWER(%s)
                     ORDER BY experience_years""",
                tuple(list(variants) + [resolved_sy, lane]),
            )
            rows = cur.fetchall()
    except Exception:
        return None

    if not rows:
        return None

    schedule: dict[int, int] = {int(r[0]): int(r[1]) for r in rows}
    max_step = max(schedule.keys())

    # Longevity bonuses — list of {year, amount} (or year_threshold/amount)
    longevity_bonuses = []
    try:
        raw_bonuses = extra_rules.get("longevity_bonuses") or []
        if isinstance(raw_bonuses, list):
            for b in raw_bonuses:
                if not isinstance(b, dict):
                    continue
                yr = b.get("year") or b.get("year_threshold") or b.get("years")
                amt = b.get("amount") or b.get("bonus") or b.get("value")
                if yr is None or amt is None:
                    continue
                try:
                    longevity_bonuses.append((int(yr), float(amt)))
                except (TypeError, ValueError):
                    continue
    except Exception:
        longevity_bonuses = []

    yearly: list[int] = []
    for n in range(horizon):
        e = exp_start + n
        if max_exp_rule:
            e = min(e, int(max_exp_rule))
        e = apply_experience_to_step(e, extra_rules)
        if e in schedule:
            base = schedule[e]
        elif e > max_step:
            base = schedule[max_step]
        else:
            below = [k for k in schedule if k <= e]
            base = schedule[max(below)] if below else schedule[min(schedule.keys())]

        # Apply longevity bonuses for years_in_district >= threshold
        years_in = n + 1  # year 1 is the first year on the ladder
        bonus_total = 0.0
        for thresh, amt in longevity_bonuses:
            if years_in >= thresh:
                bonus_total += amt
        yearly.append(int(round(base + bonus_total)))
    return yearly


def _has3(yearly: list[int]) -> Optional[float]:
    """Highest Average Salary, 3-year — max of any rolling-3-year average."""
    if not yearly or len(yearly) < 3:
        return None
    best = 0.0
    for i in range(len(yearly) - 2):
        avg = (yearly[i] + yearly[i + 1] + yearly[i + 2]) / 3.0
        if avg > best:
            best = avg
    return best


def analysis_lifetime_ladder(
    db, *, district: str, peers: list[str],
    sample_exp: int = 0, sample_lane: Union[str, list[str]] = "BA",
    year: Optional[str] = None,
    real_wage: bool = False,
    **_,
) -> dict:
    """30-year career projection. Batched N _project_lifetime calls into 1 batch helper."""
    primary_lane = _normalize_lanes(sample_lane, default="BA")[0]
    school_year = year or _find_school_year(db, district)
    all_d = _all_districts(district, peers)

    # Batch fetch projections for all districts at once.
    # Batched N _project_lifetime calls into 1 school_year resolution + N projections.
    projections_dict, sy_map = _batch_fetch_salary_ladder(
        db, district, peers, primary_lane, school_year
    )

    projections: dict[str, list[int]] = {}
    footnotes: list[str] = []
    for d in all_d:
        proj = projections_dict.get(d)
        if proj:
            projections[d] = proj
            sy = sy_map.get(d)
            url = _get_source_url(db, d, sy)
            if url:
                footnotes.append(f"{d}: {url}")

    if district not in projections:
        return _insufficient(
            "Career-horizon earnings",
            f"{district} 30-yr lifetime",
            f"{district} has no schedule for lane {primary_lane} starting at exp={sample_exp} ({school_year}).",
        )

    # CPI-adjustment factor: when real_wage=True, deflate forward-projected
    # nominal dollars by an annual CPI assumption back to year-1 dollars.
    # We use the geometric mean of the most recent CPI window we have data
    # for. If no CPI data is available, we fall through to nominal.
    cpi_rate: Optional[float] = None
    end_year_int = _school_year_endpoint(school_year) if school_year else 0
    if real_wage and end_year_int:
        cpi_rate = _cpi_for_window(end_year_int - 5, end_year_int)

    def _real_value(yearly: list[int]) -> list[float]:
        """Deflate years 2..N by (1+r)^(n-1). Year 1 stays as-is."""
        if cpi_rate is None:
            return [float(v) for v in yearly]
        r = cpi_rate / 100.0
        return [float(v) / ((1.0 + r) ** i) for i, v in enumerate(yearly)]

    # Compute headline numbers per district. Track BOTH nominal and real
    # so the table can show side-by-side, but everything else (sort, gap,
    # narrative lead) keys off the active basis.
    rows: list[dict] = []
    for d, proj in projections.items():
        real_proj = _real_value(proj)
        cumsum_10_nom = sum(proj[:10])
        cumsum_10_real = sum(real_proj[:10])
        cumsum_30_nom = sum(proj)
        top_year = proj.index(max(proj)) + 1
        top_max_nom = max(proj)
        top_max_real = max(real_proj)
        h3_nom = _has3(proj)
        # _has3 takes ints; coerce real_proj before reusing
        h3_real_proj = [int(round(v)) for v in real_proj]
        h3_real = _has3(h3_real_proj)
        rows.append({
            "district": d,
            "first10_nom": cumsum_10_nom,
            "first10_real": cumsum_10_real,
            "top_year": top_year,
            "top_max_nom": top_max_nom,
            "top_max_real": top_max_real,
            "has3_nom": h3_nom,
            "has3_real": h3_real,
            "thirty_nom": cumsum_30_nom,
        })

    # Active key — what we sort/rank on, what the headline reports
    first10_key = "first10_real" if real_wage else "first10_nom"
    has3_key = "has3_real" if real_wage else "has3_nom"

    own = next(r for r in rows if r["district"] == district)
    rows_sorted = sorted(rows, key=lambda r: -r[first10_key])
    rank_10 = next((i + 1 for i, r in enumerate(rows_sorted) if r["district"] == district), None)

    # Peer medians (use active basis)
    peer_first10 = [r[first10_key] for r in rows if r["district"] != district]
    peer_has3 = [r[has3_key] for r in rows if r["district"] != district and r[has3_key] is not None]
    med_first10 = _median(peer_first10)
    med_has3 = _median(peer_has3)
    gap_first10 = (own[first10_key] - med_first10) if med_first10 is not None else None
    gap_has3 = (own[has3_key] - med_has3) if (med_has3 is not None and own[has3_key] is not None) else None

    # Render side-by-side (nominal | real) when CPI was applied; otherwise
    # collapse to a single column.
    if real_wage and cpi_rate is not None:
        table: list[list] = [[
            "District", "10-yr cumulative (nom)", "10-yr cumulative (real)",
            "Top of scale (yr / max nom)", "HAS3 (real)", "30-yr ceiling (nom)",
        ]]
        labels, values, highlight_idx = [], [], None
        for i, r in enumerate(rows_sorted):
            marker = " ★" if r["district"] == district else ""
            top_str = f"yr {r['top_year']} / {_fmt_money(r['top_max_nom'])}"
            table.append([
                r["district"] + marker,
                _fmt_money(r["first10_nom"]),
                _fmt_money(r["first10_real"]),
                top_str,
                _fmt_money(r["has3_real"]) if r["has3_real"] is not None else "—",
                _fmt_money(r["thirty_nom"]),
            ])
            labels.append(r["district"])
            values.append(float(r["first10_real"]))
            if r["district"] == district:
                highlight_idx = i
    else:
        table = [
            ["District", "10-yr cumulative", "Top of scale (yr / max)", "HAS3 (PERA base)", "30-yr ceiling"]
        ]
        labels, values, highlight_idx = [], [], None
        for i, r in enumerate(rows_sorted):
            marker = " ★" if r["district"] == district else ""
            top_str = f"yr {r['top_year']} / {_fmt_money(r['top_max_nom'])}"
            table.append([
                r["district"] + marker,
                _fmt_money(r["first10_nom"]),
                top_str,
                _fmt_money(r["has3_nom"]) if r["has3_nom"] is not None else "—",
                _fmt_money(r["thirty_nom"]),
            ])
            labels.append(r["district"])
            values.append(float(r["first10_nom"]))
            if r["district"] == district:
                highlight_idx = i

    basis_label = "today's dollars" if (real_wage and cpi_rate is not None) else "nominal dollars"
    real_suffix = " (real, CPI-adjusted)" if (real_wage and cpi_rate is not None) else ""

    if gap_first10 is not None and gap_first10 < 0:
        gap_dir_d = "less" if real_wage else "less than"
    else:
        gap_dir_d = "more" if real_wage else "more than"
    pct_gap = (
        f"{(gap_first10 / med_first10) * 100.0:.1f}%"
        if (gap_first10 is not None and med_first10)
        else None
    )

    if gap_first10 is not None and pct_gap is not None:
        sign_word = "below" if gap_first10 < 0 else "above"
        nar_district = (
            f"{district}'s first-10-yr earnings are "
            f"{_fmt_money(abs(gap_first10))} {sign_word} peer median in "
            f"{basis_label} ({pct_gap} {sign_word}). "
            f"Focal: {_fmt_money(own[first10_key])}{real_suffix}; peer median "
            f"{_fmt_money(med_first10)}. Rank #{rank_10} of {len(rows)}. "
            f"Top-of-scale at {district}: year {own['top_year']} / max "
            f"{_fmt_money(own['top_max_nom'])} (nominal). "
            f"HAS3 (PERA pension base) — assuming a 30+ year career here — projects to "
            f"{_fmt_money(own[has3_key])}{real_suffix}"
        )
        if gap_has3 is not None and med_has3:
            sign_h = "below" if gap_has3 < 0 else "above"
            nar_district += (
                f", a {_fmt_money(abs(gap_has3))} {sign_h}-peer-median gap "
                f"({(gap_has3 / med_has3) * 100.0:.1f}% {sign_h})."
            )
        else:
            nar_district += "."
        nar_district += (
            f" Ceiling case: a 30-year career in {district} totals "
            f"{_fmt_money(own['thirty_nom'])} (nominal)."
        )
    else:
        nar_district = (
            f"Starting at exp={sample_exp}/{primary_lane}, {district} first-10-yr "
            f"cumulative is {_fmt_money(own[first10_key])}{real_suffix}. "
            f"Insufficient peer data to compute a median gap. "
            f"Top-of-scale: year {own['top_year']} / max {_fmt_money(own['top_max_nom'])}. "
            f"HAS3: {_fmt_money(own[has3_key])}{real_suffix}. "
            f"30-year ceiling: {_fmt_money(own['thirty_nom'])} (nominal)."
        )

    nar_union = (
        f"Members who join {district} at exp={sample_exp}/{primary_lane} earn "
        f"{_fmt_money(own[first10_key])} in their first 10 years{real_suffix} — peer median "
        f"{_fmt_money(med_first10)}"
    )
    if gap_first10 is not None:
        sign_word = "behind" if gap_first10 < 0 else "ahead of"
        nar_union += f", {_fmt_money(abs(gap_first10))} {sign_word} peer median in {basis_label}."
    else:
        nar_union += "."
    nar_union += (
        f" For those who stay 30+ years, HAS3 (the PERA pension base) is "
        f"{_fmt_money(own[has3_key])}{real_suffix} vs peer median {_fmt_money(med_has3)}. "
        f"Top of scale: year {own['top_year']}, {_fmt_money(own['top_max_nom'])} (nominal). "
        f"30-year ceiling (full-career members only): {_fmt_money(own['thirty_nom'])} (nominal)."
    )

    footnotes = footnotes or []
    footnotes.append(
        "Median teacher tenure in a single CO district is ~3–7 years. "
        "Lifetime totals shown represent a teacher who spends their full career here — "
        "a ceiling case, not the median outcome. Many teachers move to instructional-coach or "
        "admin roles (different pay scales), change districts, or leave the field."
    )
    footnotes.append(
        "HAS3 assumes 30+ years of CO public-school service for full pension benefit; "
        "partial-career teachers will have different HAS3."
    )
    footnotes.append(
        "PERA contribution rates and multipliers are statewide-standardized (DPS the exception); "
        "HAS3 is the district-controlled lever in pension value."
    )
    if real_wage and cpi_rate is not None:
        footnotes.append(
            f"Real-wage adjustment: forward-projected nominal salaries deflated by "
            f"{_fmt_pct(cpi_rate)}/yr CPI-U (BLS, U.S. city average, geometric mean of "
            f"recent 5-year window). Year-1 dollars are unchanged; subsequent years deflated "
            f"by (1+r)^(n-1)."
        )
    elif real_wage and cpi_rate is None:
        footnotes.append(
            "Real-wage adjustment requested but CPI-U baseline unavailable for the relevant window — "
            "values shown are nominal."
        )
    else:
        footnotes.append(
            "Lifetime projection assumes step progression on the current schedule with top-step clamp; "
            "no COLA assumption added (current-year dollars). Longevity bonuses applied where present in extra_rules."
        )

    # Audit dict keys must be format strings that appear verbatim in the
    # narrative — pick from the active basis (real or nominal) so the
    # tooltip-anchor invariant in test_comp_lab_audit holds.
    audit: dict[str, str] = {
        _fmt_money(own[first10_key]): (
            f"{district} sum of yearly base salary, years 1-10 starting at exp={sample_exp}/{primary_lane}"
            + (" (CPI-deflated)" if real_wage and cpi_rate is not None else "")
        ),
        _fmt_money(own["top_max_nom"]): (
            f"{district} max projected nominal base in years 1-30 (year {own['top_year']} of career)"
        ),
        _fmt_money(own["thirty_nom"]): (
            f"{district} sum of yearly nominal base salary, years 1-30 starting at exp={sample_exp}/{primary_lane}"
        ),
    }
    if own[has3_key] is not None:
        audit[_fmt_money(own[has3_key])] = (
            f"{district} highest 3-yr rolling average across the 30-year projection (PERA HAS3 base)"
            + (" — CPI-deflated" if real_wage and cpi_rate is not None else "")
        )
    if med_first10 is not None:
        audit[_fmt_money(med_first10)] = (
            f"Median 10-yr cumulative across {len(peer_first10)} peer(s) starting at exp={sample_exp}/{primary_lane}"
            + (" (CPI-deflated)" if real_wage and cpi_rate is not None else "")
        )
    if med_has3 is not None:
        audit[_fmt_money(med_has3)] = f"Median HAS3 across {len(peer_has3)} peer(s)"
    if gap_first10 is not None:
        audit[_fmt_money(abs(gap_first10))] = (
            f"{district} 10-yr cumulative {_fmt_money(own[first10_key])} − peer median "
            f"{_fmt_money(med_first10)}"
        )
    if gap_has3 is not None:
        audit[_fmt_money(abs(gap_has3))] = (
            f"{district} HAS3 {_fmt_money(own[has3_key])} − peer median {_fmt_money(med_has3)}"
        )

    return {
        "title": "Career-Horizon Earnings" + (" (Real Wages)" if real_wage and cpi_rate is not None else ""),
        "subtitle": (
            f"Starting at exp={sample_exp}/{primary_lane} ({school_year}) — "
            f"first 10y, top of scale, HAS3, 30y ceiling"
            + (" — CPI-adjusted" if real_wage and cpi_rate is not None else "")
        ),
        "headline_number": own[first10_key],
        "headline_unit": (
            "$ first-10-yr cumulative" + (" (real)" if real_wage and cpi_rate is not None else "")
        ),
        "table": table,
        "chart": {
            "type": "bar",
            "labels": labels,
            "values": values,
            "highlight_index": highlight_idx,
            "y_label": (
                "First 10-yr cumulative ($, real)" if real_wage and cpi_rate is not None
                else "First 10-yr cumulative ($)"
            ),
        },
        "narrative_district": nar_district,
        "narrative_union": nar_union,
        "footnotes": footnotes,
        "audit": audit,
        "data_sufficient": True,
        "insufficient_reason": None,
        "coverage": _coverage(len(peers), len(projections) - (1 if district in projections else 0)),
    }


# ---------------------------------------------------------------------------
# Job-data correlation footnote
# ---------------------------------------------------------------------------

_JOB_PATTERNS_BY_FRAGMENT: dict[str, list[str]] = {
    # Map stipend fragment → SQL ILIKE patterns for active job titles.
    "sped": ["%special ed%", "%sped%"],
    "bilingual": ["%bilingual%", "%dual language%"],
    "nbct": ["%national board%"],
}

_CORRELATION_THRESHOLD = 5  # > this many active postings → "a lot"


def _correlate_job_postings(db, district: str, category: str) -> Optional[str]:
    """Return a no-causality correlation footnote, or None if signal is weak.

    Looks at active job postings in `district` whose title matches the
    `category` fragment (sped/bilingual/nbct). If the count exceeds
    `_CORRELATION_THRESHOLD` we surface a footnote that explicitly disclaims
    causality. Below threshold, return None — no signal is better than
    noise.
    """
    patterns = _JOB_PATTERNS_BY_FRAGMENT.get(category.lower())
    if not patterns:
        return None
    variants = _name_variants(district)
    placeholders = ",".join(["%s"] * len(variants))
    title_clauses = " OR ".join(["LOWER(title) ILIKE %s"] * len(patterns))
    try:
        with db._cursor() as cur:
            cur.execute(
                f"""SELECT COUNT(*) FROM jobs
                      WHERE district IN ({placeholders})
                        AND is_active = TRUE
                        AND ({title_clauses})""",
                tuple(list(variants) + patterns),
            )
            row = cur.fetchone()
            count = int(row[0]) if row and row[0] is not None else 0
    except Exception as exc:
        logger.warning("comp_lab._correlate_job_postings failed for %s/%s: %s",
                       district, category, exc)
        return None
    if count <= _CORRELATION_THRESHOLD:
        return None
    label = {"sped": "special education", "bilingual": "bilingual",
             "nbct": "National Board"}.get(category.lower(), category.lower())
    return (
        f"Job posting context: {district} currently has {count} active {label} "
        f"postings. This is correlative — heavy hiring may signal compensation "
        f"pressure, but could equally reflect program growth, retirement waves, "
        f"or working-condition factors. Treat as one signal, not a causal link."
    )


# ---------------------------------------------------------------------------
# Analysis — Total Compensation Snapshot (NEW, FLAGSHIP)
# ---------------------------------------------------------------------------

# Stipend categories the Total Comp Snapshot supports. The frontend's
# stipend_category param maps to one of these keys; we use the same
# resolution path as _stipend_value_or_pct / _stipend_numeric.
_TOTAL_COMP_STIPEND_OPTIONS: list[tuple[str, str]] = [
    ("sped", "SpEd"),
    ("bilingual", "Bilingual"),
    ("nbct", "NBCT"),
    ("hard_to_fill", "Hard-to-Fill"),
]


def _stipend_max_dollars(stipends: dict, key: str, base_salary: float) -> Optional[float]:
    """Return the max dollar value for a stipend key. Percentages convert
    against the supplied base_salary so we can add them honestly to base.
    """
    if not stipends:
        return None
    flat_keys = [key]
    if key == "sped":
        flat_keys = ["sped", "special_ed", "special_education"]
    if key == "phd":
        flat_keys = ["phd", "doctorate", "edd"]
    flat_val: Optional[float] = None
    for k in flat_keys:
        v = stipends.get(k)
        if v not in (None, "", 0):
            try:
                flat_val = float(v)
                break
            except (TypeError, ValueError):
                continue
    pct_keys = [f"{key}_pct"]
    if key == "sped":
        pct_keys = ["sped_pct", "special_ed_pct"]
    pct_val: Optional[float] = None
    for k in pct_keys:
        v = stipends.get(k)
        if v not in (None, "", 0):
            try:
                pct_val = float(v) / 100.0 * base_salary
                break
            except (TypeError, ValueError):
                continue
    candidates = [v for v in (flat_val, pct_val) if v is not None]
    return max(candidates) if candidates else None


def analysis_total_comp_snapshot(
    db, *, district: str, peers: list[str],
    sample_exp: int = 10, sample_lane: Union[str, list[str]] = "MA",
    year: Optional[str] = None,
    stipend_category: str = "sped",
    **_,
) -> dict:
    """Total Cash Compensation = base + role-defining stipend, vs peer median.

    Fixes the artificial separation of base + stipend. The "snapshot" is at a
    single (exp, lane, stipend role) — typically MA/10 SpEd because that's
    the modal teacher comparison.
    """
    primary_lane = _normalize_lanes(sample_lane, default="MA")[0]
    school_year = year or _find_school_year(db, district)
    all_d = _all_districts(district, peers)

    # Frontend sends display-cased labels ("SpEd", "Hard-to-fill"). Normalize
    # to the DB stipend-key convention: lowercase, hyphens → underscores.
    cat_key = (stipend_category or "sped").lower().strip().replace("-", "_")
    cat_label = next(
        (lbl for k, lbl in _TOTAL_COMP_STIPEND_OPTIONS if k == cat_key),
        cat_key.upper(),
    )

    # Batched [N] queries for salary at sample_exp/lane across all districts
    salary_map, hit_cache = _batch_fetch_salary_at_single_exp(
        db, district, peers, sample_exp, primary_lane, school_year
    )

    rows: list[dict] = []
    footnotes: list[str] = []
    sy_map = {}

    for d in all_d:
        if d == district:
            sy_map[d] = school_year
        else:
            sy_map[d] = _find_school_year(db, d, school_year) or _find_school_year(db, d)

        hit = hit_cache.get(d)
        _record_lane_fallback(footnotes, d, primary_lane, hit)
        base = hit[0] if hit else None
        stipends = _get_stipends(db, d, sy_map[d])
        stipend_dollars = (
            _stipend_max_dollars(stipends, cat_key, float(base))
            if base is not None else None
        )
        total = (float(base) + (stipend_dollars or 0.0)) if base is not None else None
        rows.append({
            "district": d,
            "base": base,
            "stipend": stipend_dollars,
            "total": total,
            "school_year": sy_map[d],
        })
        if base is not None:
            url = _get_source_url(db, d, sy_map[d])
            if url and not any(url in f for f in footnotes):
                footnotes.append(f"{d}: {url}")

    own = next((r for r in rows if r["district"] == district), None)
    if not own or own["base"] is None:
        return _insufficient(
            "Total Compensation Snapshot",
            f"{district} {cat_label} total comp at {primary_lane}/{sample_exp}y",
            f"{district} has no base salary at exp={sample_exp}/{primary_lane} for {school_year}.",
        )

    peer_totals = [r["total"] for r in rows if r["district"] != district and r["total"] is not None]
    peer_med = _median(peer_totals)
    own_total = own["total"]
    gap = (own_total - peer_med) if (own_total is not None and peer_med is not None) else None
    rank = (
        sorted(
            [(r["district"], r["total"]) for r in rows if r["total"] is not None],
            key=lambda x: -x[1],
        )
    )
    rank_idx = next((i + 1 for i, (d, _) in enumerate(rank) if d == district), None)
    n_with_data = len(rank)

    # Build chart: bar per district = total cash comp at this point.
    sorted_rows = sorted(
        [r for r in rows if r["total"] is not None], key=lambda r: -r["total"]
    )
    labels: list[str] = []
    values: list[float] = []
    highlight_idx = None
    for i, r in enumerate(sorted_rows):
        labels.append(r["district"])
        values.append(float(r["total"]))
        if r["district"] == district:
            highlight_idx = i

    table: list[list] = [
        ["District", f"Base ({primary_lane}/{sample_exp}y)",
         f"{cat_label} stipend", "Total cash comp", "Gap to peer median"]
    ]
    for r in sorted_rows:
        marker = " ★" if r["district"] == district else ""
        gap_to_med = (
            r["total"] - peer_med if (r["total"] is not None and peer_med is not None) else None
        )
        table.append([
            r["district"] + marker,
            _fmt_money(r["base"]) if r["base"] is not None else "—",
            _fmt_money(r["stipend"]) if r["stipend"] is not None else "—",
            _fmt_money(r["total"]) if r["total"] is not None else "—",
            _fmt_money(gap_to_med) if gap_to_med is not None else "—",
        ])
    # Append no-data rows
    for r in rows:
        if r["total"] is None:
            marker = " ★" if r["district"] == district else ""
            table.append([r["district"] + marker, "—", "—", "—", "—"])

    if gap is None:
        nar_lead = (
            f"{primary_lane}/{sample_exp}y {cat_label} teacher in {district} earns "
            f"{_fmt_money(own_total)} total cash comp. Insufficient peer data for a "
            f"median comparison."
        )
        nar_union_lead = nar_lead
    else:
        sign = "below" if gap < 0 else "above"
        nar_lead = (
            f"{primary_lane}/{sample_exp}y {cat_label} teacher in {district} earns "
            f"{_fmt_money(own_total)} total cash comp, {_fmt_money(abs(gap))} {sign} "
            f"peer median ({_fmt_money(peer_med)}). Ranked {rank_idx} of {n_with_data}."
        )
        nar_union_lead = (
            f"A {cat_label} teacher at {primary_lane}/{sample_exp} years in {district} takes home "
            f"{_fmt_money(own_total)} in total cash compensation — {_fmt_money(abs(gap))} {sign} "
            f"the peer median ({_fmt_money(peer_med)}). Rank {rank_idx} of {n_with_data}."
        )

    nar_district = (
        f"{nar_lead} Base: {_fmt_money(own['base'])}; {cat_label} stipend: "
        f"{_fmt_money(own['stipend']) if own['stipend'] is not None else 'none'}. "
        f"Reading base + stipend as one number is the only fair recruiting comparison "
        f"for this role."
    )
    nar_union = (
        f"{nar_union_lead} Base pay {_fmt_money(own['base'])} plus a {cat_label} stipend of "
        f"{_fmt_money(own['stipend']) if own['stipend'] is not None else 'none'}. "
        f"What members can lift in negotiations is the gap to peer median total — "
        f"choose between base lift, stipend lift, or both."
    )

    # Job-data correlation footnote (no-causality language).
    correlation_note = _correlate_job_postings(db, district, cat_key)
    if correlation_note:
        footnotes.append(correlation_note)

    audit: dict[str, str] = {
        _fmt_money(own_total): (
            f"{district} base {_fmt_money(own['base'])} + {cat_label} stipend "
            f"{_fmt_money(own['stipend']) if own['stipend'] is not None else '$0'} "
            f"at exp={sample_exp}/{primary_lane}"
        ),
        _fmt_money(own["base"]): (
            f"{district} base salary at exp={sample_exp}/{primary_lane}, year={school_year}"
        ),
    }
    if peer_med is not None:
        audit[_fmt_money(peer_med)] = (
            f"Median total cash comp across {len(peer_totals)} peer(s) at exp={sample_exp}/{primary_lane} "
            f"with {cat_label} stipend"
        )
    if gap is not None:
        audit[_fmt_money(abs(gap))] = (
            f"{district} total cash comp {_fmt_money(own_total)} − peer median {_fmt_money(peer_med)}"
        )
    if own["stipend"] is not None:
        audit[_fmt_money(own["stipend"])] = (
            f"{district} {cat_label} stipend (max applicable amount)"
        )

    # Scorecard-friendly status + one-line metric. Fallback derivation in
    # comp_memo would also work here (narrative contains "below peer median"),
    # but explicit beats implicit for the page-1 scorecard.
    if gap is None:
        status = "—"
        headline_metric = f"{_fmt_money(own_total)} total cash comp ({cat_label}); peer median unavailable"
    else:
        sign = "below" if gap < 0 else "above"
        status = "Below peer median" if gap < 0 else (
            "Above peer median" if gap > 100 else "At peer median"
        )
        headline_metric = (
            f"{_fmt_money(own_total)} total comp — {_fmt_money(abs(gap))} {sign} peer median; "
            f"rank {rank_idx} of {n_with_data}"
        )

    return {
        "title": "Total Compensation Snapshot",
        "subtitle": (
            f"{district} {cat_label} role at {primary_lane}/{sample_exp}y "
            f"({school_year or 'most recent'})"
        ),
        "headline_number": own_total or 0,
        "headline_unit": "$ total cash comp",
        "headline_metric": headline_metric,
        "status": status,
        "table": table,
        "chart": {
            "type": "bar",
            "labels": labels,
            "values": values,
            "highlight_index": highlight_idx,
            "y_label": f"Total cash comp at {primary_lane}/{sample_exp}y ({cat_label}) ($)",
        },
        "narrative_district": nar_district,
        "narrative_union": nar_union,
        "footnotes": footnotes or ["Source URLs unavailable for cited districts."],
        "audit": audit,
        "data_sufficient": True,
        "insufficient_reason": None,
        "coverage": _coverage(len(peers), len(peer_totals)),
    }


# ---------------------------------------------------------------------------
# Analysis — Time to Top of Scale (NEW)
# ---------------------------------------------------------------------------

def _years_to_top_for(
    db, district_name: str, school_year: Optional[str], lane: str,
) -> Optional[int]:
    """Return max(experience_years) for the latest schedule we can find on `lane`.

    Tries name variants; fallback chain on lane (lane_chain). Returns the
    integer experience year corresponding to the row with the highest
    salary_amount for that (district, year, lane).
    """
    from web.services.lane_fallback import lane_chain

    variants = _name_variants(district_name)
    placeholders = ",".join(["%s"] * len(variants))
    try:
        with db._cursor() as cur:
            for try_lane in lane_chain(lane):
                params: list = list(variants) + [try_lane]
                sy_clause = ""
                if school_year:
                    sy_clause = " AND school_year = %s"
                    params.append(school_year)
                cur.execute(
                    f"""SELECT experience_years
                          FROM salary_schedules
                         WHERE district_name IN ({placeholders})
                           AND LOWER(education_lane) = LOWER(%s){sy_clause}
                         ORDER BY salary_amount DESC, experience_years DESC LIMIT 1""",
                    tuple(params),
                )
                row = cur.fetchone()
                if row:
                    return int(row[0])
            return None
    except Exception as exc:
        logger.warning("comp_lab._years_to_top_for failed for %s: %s", district_name, exc)
        return None


def analysis_time_to_top(
    db, *, district: str, peers: list[str],
    sample_lane: Union[str, list[str]] = "MA",
    year: Optional[str] = None,
    **_,
) -> dict:
    """Years to reach top of scale. Batched N school_year lookups into 1 pass."""
    primary_lane = _normalize_lanes(sample_lane, default="MA")[0]
    school_year = year or _find_school_year(db, district)
    all_d = _all_districts(district, peers)

    # Batch resolve school_year per district once.
    sy_map = {}
    for d in all_d:
        if d == district:
            sy = school_year
        else:
            sy = _find_school_year(db, d, school_year) or _find_school_year(db, d)
        sy_map[d] = sy
    # Batched N school_year lookups

    rows: list[tuple[str, Optional[int]]] = []
    footnotes: list[str] = []
    for d in all_d:
        sy = sy_map.get(d)
        years = _years_to_top_for(db, d, sy, primary_lane)
        rows.append((d, years))
        if years is not None:
            url = _get_source_url(db, d, sy)
            if url and not any(url in f for f in footnotes):
                footnotes.append(f"{d}: {url}")

    own = next((y for n, y in rows if n == district), None)
    if own is None:
        return _insufficient(
            "Time to Top of Scale",
            f"{district} years to max salary on {primary_lane}",
            f"{district} has no {primary_lane} schedule for {school_year}.",
        )

    peer_years = [y for n, y in rows if n != district and y is not None]
    peer_med = _median([float(y) for y in peer_years])

    valid = [(d, y) for d, y in rows if y is not None]
    valid_sorted = sorted(valid, key=lambda x: x[1])  # ascending — fewer years = better
    rank = next((i + 1 for i, (d, _) in enumerate(valid_sorted) if d == district), None)

    table: list[list] = [["Rank", "District", f"Years to top ({primary_lane})"]]
    labels: list[str] = []
    values: list[float] = []
    highlight_idx = None
    for i, (d, y) in enumerate(valid_sorted):
        marker = " ★" if d == district else ""
        table.append([str(i + 1), d + marker, f"{y}y"])
        labels.append(d)
        values.append(float(y))
        if d == district:
            highlight_idx = i
    for d, y in [(d, y) for d, y in rows if y is None]:
        if not _district_has_lane(db, d, primary_lane):
            table.append(["—", d, "n/a"])
            note = (
                f"{d}: {primary_lane} lane not in schedule "
                f"(uses {primary_lane} variants — see source CBA)"
            )
            if note not in footnotes:
                footnotes.append(note)
        else:
            table.append(["—", d, "—"])

    gap_to_med = (own - peer_med) if peer_med is not None else None
    if gap_to_med is None:
        nar_district = (
            f"It takes {district} teachers {own}y to reach top of {primary_lane} scale. "
            f"Insufficient peer data for a median comparison."
        )
    else:
        sign = "longer" if gap_to_med > 0 else "shorter"
        abs_gap = abs(gap_to_med)
        nar_district = (
            f"It takes {district} teachers {own}y to reach top of {primary_lane} scale, "
            f"{abs_gap:.0f}y {sign} than peer median ({rank}th of {len(valid)}). "
            f"A faster ladder is a real recruiting advantage even at lower top-of-scale ceilings — "
            f"prospective teachers compute years-to-max as part of long-term comp."
        )

    nar_union = (
        f"At {district}, members reach top of the {primary_lane} scale in year {own}. "
        + (
            f"Peer median is {peer_med:.0f}y. "
            if peer_med is not None else "Insufficient peer data for median comparison. "
        )
        + "A long ladder means each step's purchasing power gets eroded by inflation — "
        "shortening the ladder is a core bargaining lever."
    )

    audit: dict[str, str] = {
        f"{own}y": (
            f"{district} max experience_years on {primary_lane} schedule, year={school_year}"
        ),
    }
    if peer_med is not None:
        audit[f"{peer_med:.0f}y"] = (
            f"Median years-to-top across {len(peer_years)} peer(s) on {primary_lane}"
        )

    # Scorecard fields. Faster ladder = positive for the focal district. Use
    # canonical "Above/Below peer median" so comp_memo._derive_status's CSS
    # mapping fires (above=green, below=red, at=neutral).
    if gap_to_med is None:
        status = "—"
        headline_metric = f"{own}y to top of {primary_lane}; peer median unavailable"
    elif gap_to_med < -0.5:
        # Faster ladder = better → "above" peer median competitively.
        status = "Above peer median (faster ladder)"
        headline_metric = f"{own}y to top — {abs(gap_to_med):.0f}y shorter than peer median ({rank} of {len(valid)})"
    elif gap_to_med > 0.5:
        # Slower ladder = worse → "below" peer median competitively.
        status = "Below peer median (slower ladder)"
        headline_metric = f"{own}y to top — {abs(gap_to_med):.0f}y longer than peer median ({rank} of {len(valid)})"
    else:
        status = "At peer median"
        headline_metric = f"{own}y to top — at peer median ({rank} of {len(valid)})"

    return {
        "title": "Time to Top of Scale",
        "subtitle": f"{district} {primary_lane} ladder length vs peers ({school_year})",
        "headline_number": own,
        "headline_unit": "years to top",
        "headline_metric": headline_metric,
        "status": status,
        "table": table,
        "chart": {
            "type": "bar",
            "labels": labels,
            "values": values,
            "highlight_index": highlight_idx,
            "y_label": f"Years to top of {primary_lane} ($)",
        },
        "narrative_district": nar_district,
        "narrative_union": nar_union,
        "footnotes": footnotes or ["Source URLs unavailable for cited districts."],
        "audit": audit,
        "data_sufficient": True,
        "insufficient_reason": None,
        "coverage": _coverage(len(peers), len(peer_years)),
    }


# ---------------------------------------------------------------------------
# Analysis — Step Value & Stagnation (NEW; replaces step_compression)
# ---------------------------------------------------------------------------

def _phase_step_pct(schedule_for_lane: dict[int, int], start: int, end: int) -> Optional[float]:
    """Average annual % step increase between two experience years on a single
    lane, or None if endpoints missing."""
    s = schedule_for_lane.get(start)
    e = schedule_for_lane.get(end)
    if not s or not e or s <= 0 or end <= start:
        return None
    return ((e / s) ** (1.0 / (end - start)) - 1.0) * 100.0


def _lane_schedule(
    db, district_name: str, school_year: Optional[str], lane: str,
) -> Optional[dict[int, int]]:
    """Pull {experience_years: salary_amount} for the most recent year on
    this lane (with lane fallback)."""
    from web.services.lane_fallback import lane_chain

    variants = _name_variants(district_name)
    placeholders = ",".join(["%s"] * len(variants))
    try:
        with db._cursor() as cur:
            for try_lane in lane_chain(lane):
                params: list = list(variants) + [try_lane]
                sy_clause = ""
                if school_year:
                    sy_clause = " AND school_year = %s"
                    params.append(school_year)
                cur.execute(
                    f"""SELECT experience_years, salary_amount
                          FROM salary_schedules
                         WHERE district_name IN ({placeholders})
                           AND LOWER(education_lane) = LOWER(%s){sy_clause}
                         ORDER BY experience_years""",
                    tuple(params),
                )
                rows = cur.fetchall()
                if rows:
                    return {int(r[0]): int(r[1]) for r in rows}
            return None
    except Exception:
        return None


def analysis_step_value_stagnation(
    db, *, district: str, peers: list[str],
    sample_lane: Union[str, list[str]] = "MA",
    year: Optional[str] = None,
    **_,
) -> dict:
    """Average annual step % across three career phases: 1-10, 11-20, 21+."""
    primary_lane = _normalize_lanes(sample_lane, default="MA")[0]
    school_year = year or _find_school_year(db, district)
    all_d = _all_districts(district, peers)

    # phase boundaries: (start_year, end_year, label)
    phases = [(1, 10, "Years 1-10"), (11, 20, "Years 11-20"), (21, 30, "Years 21+")]

    # Batched [N] queries for full lane schedules across all districts
    schedules = _batch_fetch_lane_schedules(db, district, peers, primary_lane, school_year)

    per_district: dict[str, dict] = {}
    footnotes: list[str] = []
    sy_map = {}

    for d in all_d:
        if d == district:
            sy_map[d] = school_year
        else:
            sy_map[d] = _find_school_year(db, d, school_year) or _find_school_year(db, d)

        sched = schedules.get(d)
        if not sched:
            per_district[d] = {"phase_pct": [None, None, None]}
            continue
        # If exact endpoints missing, fall back to nearest experience years.
        def _at(y):
            if y in sched:
                return sched[y]
            below = [k for k in sched if k <= y]
            return sched[max(below)] if below else None

        ph_pct: list[Optional[float]] = []
        for s, e, _lbl in phases:
            sv = _at(s)
            ev = _at(e)
            if sv and ev and ev > 0 and sv > 0 and e > s:
                ph_pct.append(((ev / sv) ** (1.0 / (e - s)) - 1.0) * 100.0)
            else:
                ph_pct.append(None)
        per_district[d] = {"phase_pct": ph_pct}
        url = _get_source_url(db, d, sy_map[d])
        if url and not any(url in f for f in footnotes):
            footnotes.append(f"{d}: {url}")

    own = per_district.get(district, {}).get("phase_pct", [None, None, None])
    if all(v is None for v in own):
        return _insufficient(
            "Step Value & Stagnation",
            f"{district} {primary_lane} step % by career phase",
            f"{district} has no {primary_lane} schedule for {school_year}.",
        )

    # Build grouped-bar payload: 3 bars per district (one per phase).
    ordered = all_d
    chart_values: list[list[float]] = []
    for pi in range(3):
        vals: list[float] = []
        for d in ordered:
            v = per_district.get(d, {}).get("phase_pct", [None, None, None])[pi]
            vals.append(float(v) if v is not None else 0.0)
        chart_values.append(vals)

    table: list[list] = [["District"] + [lbl for _, _, lbl in phases]]
    for d in ordered:
        marker = " ★" if d == district else ""
        ph = per_district.get(d, {}).get("phase_pct", [None, None, None])
        table.append([
            d + marker,
            _fmt_pct(ph[0]) if ph[0] is not None else "—",
            _fmt_pct(ph[1]) if ph[1] is not None else "—",
            _fmt_pct(ph[2]) if ph[2] is not None else "—",
        ])

    own_p1 = own[0]
    own_p2 = own[1]
    if own_p1 is not None and own_p2 is not None:
        drop_pp = own_p1 - own_p2
        signal = "drops to" if drop_pp > 0.5 else "holds at" if abs(drop_pp) <= 0.5 else "rises to"
        verdict = (
            "signaling mid-career stagnation" if drop_pp > 0.5
            else "with no mid-career drop" if abs(drop_pp) <= 0.5
            else "with a mid-career bump"
        )
        nar_district = (
            f"{district}'s step value is {_fmt_pct(own_p1)} in years 1-10 but {signal} "
            f"{_fmt_pct(own_p2)} in years 11-20, {verdict}. "
            f"Year 21+ phase: {_fmt_pct(own[2])}. "
            f"Mid-career stagnation drives veteran-teacher attrition; closing the years-11-20 "
            f"gap is the highest-leverage retention move."
        )
    else:
        nar_district = (
            f"{district}'s {primary_lane} step trajectory has gaps: "
            f"phase 1 (yrs 1-10) {_fmt_pct(own_p1)}, "
            f"phase 2 (yrs 11-20) {_fmt_pct(own_p2)}, "
            f"phase 3 (yrs 21+) {_fmt_pct(own[2])}. "
            f"Insufficient data to declare a stagnation pattern."
        )

    nar_union = (
        f"On the {primary_lane} lane, average annual step increase by career phase is: "
        f"yrs 1-10 {_fmt_pct(own_p1)}, yrs 11-20 {_fmt_pct(own_p2)}, "
        f"yrs 21+ {_fmt_pct(own[2])}. "
        + (
            "The middle phase is where step value erodes — a member's tenth year does not feel like "
            "the same earning escalator their first year felt. Restore step value in 11-20 to keep "
            "experienced members."
            if (own_p1 is not None and own_p2 is not None and own_p1 - own_p2 > 0.5)
            else "Step value is holding across phases — career-stage differentiation is intact."
        )
    )

    audit: dict[str, str] = {}
    if own_p1 is not None:
        audit[_fmt_pct(own_p1)] = (
            f"{district} avg annual step % on {primary_lane} from yr 1 to yr 10"
        )
    if own_p2 is not None:
        audit[_fmt_pct(own_p2)] = (
            f"{district} avg annual step % on {primary_lane} from yr 11 to yr 20"
        )
    if own[2] is not None:
        audit[_fmt_pct(own[2])] = (
            f"{district} avg annual step % on {primary_lane} from yr 21 to yr 30"
        )

    # Scorecard fields. We don't compute peer median per phase here, so status
    # describes the *internal* drop-off pattern (which is the analysis's main
    # claim). Magnitude = |yrs1-10% − yrs11-20%|.
    if own_p1 is not None and own_p2 is not None:
        drop = own_p1 - own_p2
        if drop > 1.5:
            status = "Stagnation in mid-career"
            headline_metric = (
                f"{_fmt_pct(own_p1)} step in yrs 1-10 → {_fmt_pct(own_p2)} in yrs 11-20 "
                f"(drop of {_fmt_pct(drop)})"
            )
        else:
            status = "Step value holding"
            headline_metric = (
                f"{_fmt_pct(own_p1)} step in yrs 1-10, {_fmt_pct(own_p2)} in yrs 11-20 — no major drop"
            )
    else:
        status = "—"
        headline_metric = (
            f"yrs 1-10 {_fmt_pct(own_p1)}, yrs 11-20 {_fmt_pct(own_p2)}, "
            f"yrs 21+ {_fmt_pct(own[2])}"
        )

    return {
        "title": "Step Value & Stagnation",
        "subtitle": f"{district} {primary_lane} avg step % by career phase ({school_year})",
        "headline_number": own_p1 if own_p1 is not None else 0.0,
        "headline_unit": "% / yr (yrs 1-10)",
        "headline_metric": headline_metric,
        "status": status,
        "table": table,
        "chart": {
            "type": "grouped_bar",
            "labels": ordered,
            "groups": [lbl for _, _, lbl in phases],
            "values": chart_values,
            "highlight_index": ordered.index(district) if district in ordered else None,
            "y_label": "Avg annual step % (single lane)",
        },
        "narrative_district": nar_district,
        "narrative_union": nar_union,
        "footnotes": footnotes or ["Source URLs unavailable for cited districts."],
        "audit": audit,
        "data_sufficient": True,
        "insufficient_reason": None,
        "coverage": _coverage(
            len(peers),
            sum(1 for d, v in per_district.items()
                if d != district and any(x is not None for x in v.get("phase_pct", []))),
        ),
    }


# ---------------------------------------------------------------------------
# Analysis — Cost of Parity (NEW; HR-only)
# ---------------------------------------------------------------------------

# Probe cells used to estimate the avg % lift to peer-median schedule.
_PARITY_CELLS: list[tuple[int, str]] = [
    (0, "BA"),
    (10, "BA"),
    (5, "MA"),
    (10, "MA"),
    (20, "MA"),
]


def analysis_cost_of_parity(
    db, *, district: str, peers: list[str],
    year: Optional[str] = None,
    **_,
) -> dict:
    """Per-step % lift required to bring focal to peer median across a probe grid.

    HR-only — gated server-side via the `hr_only=True` flag in the catalog.
    The frontend should hide this analysis from union-view users.
    """
    school_year = year or _find_school_year(db, district)

    rows: list[dict] = []
    footnotes: list[str] = []
    own_url = _get_source_url(db, district, school_year)
    if own_url:
        footnotes.append(f"{district}: {own_url}")

    # Batched [N*M] queries for all (district, exp, lane) cells
    salary_batch = _batch_fetch_multiple_salary_cells(
        db, district, peers, _PARITY_CELLS, school_year
    )

    # Now compute peer medians and per-cell results
    pct_lifts: list[float] = []
    for exp, lane in _PARITY_CELLS:
        own_v = salary_batch.get((district, exp, lane))
        peer_vals: list[float] = []
        for p in peers:
            pv = salary_batch.get((p, exp, lane))
            if pv is not None:
                peer_vals.append(float(pv))
        peer_med = _median(peer_vals)
        if own_v is not None and peer_med is not None and own_v > 0:
            pct = max(0.0, (peer_med - float(own_v)) / float(own_v) * 100.0)
        else:
            pct = None
        rows.append({
            "exp": exp, "lane": lane, "own": own_v,
            "peer_med": peer_med, "pct_lift": pct,
        })
        if pct is not None:
            pct_lifts.append(pct)

    if not pct_lifts:
        return _insufficient(
            "Cost of Parity",
            f"{district} % lift to peer median",
            f"{district} has no comparable salary cells for {school_year}.",
        )

    avg_lift = sum(pct_lifts) / len(pct_lifts)
    # BA/0 + MA/20 are headlined separately as bookend asks.
    ba0 = next((r["pct_lift"] for r in rows if r["exp"] == 0 and r["lane"] == "BA"), None)
    ma20 = next((r["pct_lift"] for r in rows if r["exp"] == 20 and r["lane"] == "MA"), None)

    table: list[list] = [["Cell", f"{district} salary", "Peer median", "% lift to median"]]
    labels: list[str] = []
    values: list[float] = []
    highlight_idx = None
    for i, r in enumerate(rows):
        cell = f"{r['lane']}/{r['exp']}y"
        own_str = _fmt_money(r["own"]) if r["own"] is not None else "—"
        med_str = _fmt_money(r["peer_med"]) if r["peer_med"] is not None else "—"
        pct_str = _fmt_pct(r["pct_lift"]) if r["pct_lift"] is not None else "—"
        table.append([cell, own_str, med_str, pct_str])
        labels.append(cell)
        values.append(float(r["pct_lift"]) if r["pct_lift"] is not None else 0.0)

    headline_parts = [f"avg {_fmt_pct(avg_lift)} lift"]
    if ba0 is not None:
        headline_parts.append(f"BA/0 needs +{_fmt_pct(ba0)}")
    if ma20 is not None:
        headline_parts.append(f"MA/20 needs +{_fmt_pct(ma20)}")
    parts_str = "; ".join(headline_parts)

    nar_district = (
        f"Aligning {district} to peer-median schedule requires {parts_str}. "
        f"Per-cell breakdown in the table — these are step-by-step % asks, not a "
        f"flat across-the-board lift. Use this to budget the bargaining envelope without "
        f"requiring per-employee payroll data."
    )
    nar_union = (
        f"To match peer-median pay across the schedule, the bargaining ask is "
        f"{parts_str}. The cell-by-cell view shows where the gap is widest — "
        f"that is where the contract conversation should start."
    )

    audit: dict[str, str] = {
        _fmt_pct(avg_lift): (
            f"Average % lift across {len(pct_lifts)} probe cell(s) to bring {district} to peer median"
        ),
    }
    if ba0 is not None:
        audit[_fmt_pct(ba0)] = f"BA/0 % lift required: peer median − {district} ÷ {district}"
    if ma20 is not None:
        audit[_fmt_pct(ma20)] = f"MA/20 % lift required: peer median − {district} ÷ {district}"

    # Scorecard fields. avg_lift > 0 means district pays below peers (parity
    # cost > 0); ~0 means at parity; the analysis can't surface "above peer"
    # because the lift is capped at 0 in the per-cell math.
    if avg_lift >= 5.0:
        status = "Below peer median"
        headline_metric = f"{_fmt_pct(avg_lift)} avg lift required to reach peer median"
    elif avg_lift >= 0.5:
        status = "Slightly below peer median"
        headline_metric = f"{_fmt_pct(avg_lift)} avg lift to median (small gap)"
    else:
        status = "At peer median"
        headline_metric = f"{_fmt_pct(avg_lift)} avg lift — already at or above peer median"

    return {
        "title": "Cost of Parity",
        "subtitle": f"{district} % lift to peer-median schedule ({school_year})",
        "headline_number": avg_lift,
        "headline_unit": "% avg lift to median",
        "headline_metric": headline_metric,
        "status": status,
        "table": table,
        "chart": {
            "type": "bar",
            "labels": labels,
            "values": values,
            "highlight_index": highlight_idx,
            "y_label": "% lift required to peer median",
        },
        "narrative_district": nar_district,
        "narrative_union": nar_union,
        "footnotes": footnotes or ["Source URLs unavailable for cited districts."],
        "audit": audit,
        "data_sufficient": True,
        "insufficient_reason": None,
        "coverage": _coverage(len(peers), len(pct_lifts)),
    }


# ---------------------------------------------------------------------------
# Specialist Comparison Table (NEW)
# ---------------------------------------------------------------------------

# Per-role canonical sample point. The "title_pattern" is a SQL ILIKE pattern
# used to count active postings for the role within each district.
SPECIALIST_SAMPLE_POINTS: dict[str, dict] = {
    "sped":       {"exp": 10, "lane": "MA", "title_pattern": "%special ed%"},
    "bilingual":  {"exp": 5,  "lane": "MA", "title_pattern": "%bilingual%"},
    "nbct":       {"exp": 10, "lane": "MA", "title_pattern": "%national board%"},
    "esl":        {"exp": 5,  "lane": "MA", "title_pattern": "%esl%"},
    "math":       {"exp": 5,  "lane": "MA", "title_pattern": "%math%"},
    "science":    {"exp": 5,  "lane": "MA", "title_pattern": "%science%"},
}

_SPECIALIST_LABELS: dict[str, str] = {
    "sped":      "Special Education",
    "bilingual": "Bilingual",
    "nbct":      "National Board",
    "esl":       "ESL",
    "math":      "Math",
    "science":   "Science",
}

# Research-literature footnote citations. Inlined verbatim so the memo is
# self-contained — these are the canonical works on teacher labor markets and
# specialist comp. Not exhaustive; intentionally scoped to the four most
# relevant studies for the comp-vs-postings question.
_SPECIALIST_RESEARCH_CITATIONS: list[str] = [
    "Hanushek, E.A., Kain, J.F., & Rivkin, S.G. (2004). Why public schools "
    "lose teachers. Journal of Human Resources, 39(2), 326-354. — Teacher "
    "mobility responds to salary differentials, with stronger effects in "
    "high-need fields.",
    "Clotfelter, C.T., Glennie, E., Ladd, H.F., & Vigdor, J.L. (2008). "
    "Would higher salaries keep teachers in high-poverty schools? Evidence "
    "from a policy intervention in North Carolina. Journal of Public "
    "Economics, 92(5-6), 1352-1370. — $1,800 annual bonuses reduced "
    "turnover ~17% for math/science/SpEd teachers.",
    "Cowan, J., & Goldhaber, D. (2018). Do bonuses affect teacher staffing "
    "and student achievement in high-poverty schools? Evidence from an "
    "incentive for National Board certified teachers in Washington State. "
    "Education Finance and Policy, 13(2), 189-218. — Specialist-shortage "
    "research is context-dependent with significant working-conditions "
    "confounding.",
    "Ingersoll, R.M., & Strong, M. (2011). The impact of induction and "
    "mentoring programs for beginning teachers: A critical review of the "
    "research. Review of Educational Research, 81(2), 201-233. — "
    "Working-conditions factors (principal quality, induction, mentoring) "
    "rival comp as drivers of retention.",
]


def _get_district_enrollment(db, district_name: str) -> Optional[int]:
    """Return student enrollment for a district, or None if unknown.

    The schema does not currently include a ``student_enrollment`` column on
    ``districts``; this helper attempts the SELECT and tolerates the missing
    column gracefully. When the column is added (or backfilled via a
    different table), this function is the single point to update.
    """
    variants = _name_variants(district_name)
    placeholders = ",".join(["%s"] * len(variants))
    try:
        with db._cursor() as cur:
            cur.execute(
                f"""SELECT student_enrollment FROM districts
                      WHERE name IN ({placeholders})
                        AND student_enrollment IS NOT NULL
                      ORDER BY student_enrollment DESC LIMIT 1""",
                tuple(variants),
            )
            row = cur.fetchone()
            if row and row[0] is not None:
                try:
                    return int(row[0])
                except (TypeError, ValueError):
                    return None
    except Exception:
        # Column may not exist; treat as missing data, not an error.
        return None
    return None


def _posting_trend_quarterly(
    db, district: str, title_pattern: str, quarters: int = 4,
) -> list[int]:
    """Return per-quarter active-posting counts for the given role.

    Uses ``jobs.first_seen`` (TIMESTAMP) grouped by calendar quarter ending
    today. ``quarters=4`` returns a list ``[Qn-3, Qn-2, Qn-1, Qn]`` where
    ``Qn`` is the current quarter. Counts include all jobs (active or not)
    first seen in the window — the trend reflects posting volume, not
    current-board state.
    """
    if quarters <= 0:
        return []
    variants = _name_variants(district)
    placeholders = ",".join(["%s"] * len(variants))
    counts: list[int] = []
    try:
        with db._cursor() as cur:
            for q_back in range(quarters - 1, -1, -1):
                # window: [start, end) — quarters anchored relative to NOW().
                cur.execute(
                    f"""SELECT COUNT(*) FROM jobs
                          WHERE district IN ({placeholders})
                            AND LOWER(title) ILIKE %s
                            AND first_seen >= date_trunc('quarter', NOW()) - INTERVAL '%s months'
                            AND first_seen <  date_trunc('quarter', NOW()) - INTERVAL '%s months'""",
                    tuple(list(variants) + [title_pattern, q_back * 3, (q_back - 1) * 3]),
                )
                row = cur.fetchone()
                counts.append(int(row[0]) if row and row[0] is not None else 0)
    except Exception as exc:
        logger.warning("comp_lab._posting_trend_quarterly failed for %s/%s: %s",
                       district, title_pattern, exc)
        return [0] * quarters
    return counts


def _count_active_postings(
    db, district: str, title_pattern: str,
) -> int:
    """Active-posting count for one district + role pattern."""
    variants = _name_variants(district)
    placeholders = ",".join(["%s"] * len(variants))
    try:
        with db._cursor() as cur:
            cur.execute(
                f"""SELECT COUNT(*) FROM jobs
                      WHERE district IN ({placeholders})
                        AND is_active = TRUE
                        AND LOWER(title) ILIKE %s""",
                tuple(list(variants) + [title_pattern]),
            )
            row = cur.fetchone()
            return int(row[0]) if row and row[0] is not None else 0
    except Exception as exc:
        logger.warning("comp_lab._count_active_postings failed for %s/%s: %s",
                       district, title_pattern, exc)
        return 0


def _fmt_trend_pct(quarterly: list[int]) -> tuple[Optional[float], str]:
    """Compute Q4-vs-Q1 % change as the headline trend metric.

    Returns ``(pct_change, display_str)``. When Q1=0, returns (None, "—") —
    division by zero is not a meaningful percent.
    """
    if not quarterly or len(quarterly) < 2:
        return None, "—"
    first, last = quarterly[0], quarterly[-1]
    if first == 0:
        if last == 0:
            return 0.0, "0%"
        return None, f"+{last} (from 0)"
    pct = ((last - first) / first) * 100.0
    sign = "+" if pct > 0 else ""
    return pct, f"{sign}{pct:.0f}%"


def analysis_specialist_comparison_table(
    db, *, district: str, peers: list[str],
    year: Optional[str] = None,
    specialist_category: Optional[str] = None,
    stipend_category: Optional[str] = None,
    **_,
) -> dict:
    """Side-by-side specialist comp + posting volume + 4Q trend across peers.

    Comparative reference, NOT a causal claim. The narrative explicitly frames
    correlated signals (comp, postings/1k, trend) as suggestive — confounders
    are surfaced inline (program growth, working conditions, statewide
    shortage, retirements, building factors) and the methodology footnote
    cites the relevant teacher-labor-market literature.

    The frontend may send ``specialist_category`` (preferred for this
    analysis) or fall through to ``stipend_category`` (the existing route
    param). Either resolves to a key in ``SPECIALIST_SAMPLE_POINTS``.
    """
    # Frontend may send "SpEd" / "sped" / "Bilingual"; normalize to the canonical key.
    raw_cat = (specialist_category or stipend_category or "sped")
    cat_key = str(raw_cat).lower().strip().replace("-", "_")
    if cat_key not in SPECIALIST_SAMPLE_POINTS:
        # Unknown category → default to sped rather than 500.
        cat_key = "sped"
    sp = SPECIALIST_SAMPLE_POINTS[cat_key]
    cat_label = _SPECIALIST_LABELS.get(cat_key, cat_key.upper())
    sample_exp = int(sp["exp"])
    sample_lane = str(sp["lane"])
    title_pattern = str(sp["title_pattern"])

    school_year = year or _find_school_year(db, district)
    all_d = _all_districts(district, peers)

    # Per-district: enrollment, base, stipend, total comp, active postings,
    # postings per 1k students, 4Q trend, gap to focal.
    rows: list[dict] = []
    footnotes: list[str] = []
    for d in all_d:
        sy = school_year if d == district else (
            _find_school_year(db, d, school_year) or _find_school_year(db, d)
        )
        hit = _get_salary_at(db, d, sy, sample_exp, sample_lane)
        _record_lane_fallback(footnotes, d, sample_lane, hit)
        base = hit[0] if hit else None
        stipends = _get_stipends(db, d, sy)
        stipend_dollars = (
            _stipend_max_dollars(stipends, cat_key, float(base))
            if base is not None else None
        )
        total = (float(base) + (stipend_dollars or 0.0)) if base is not None else None
        enrollment = _get_district_enrollment(db, d)
        active_postings = _count_active_postings(db, d, title_pattern)
        per_1k = (
            (active_postings / enrollment) * 1000.0
            if (enrollment and enrollment > 0) else None
        )
        trend_quarterly = _posting_trend_quarterly(db, d, title_pattern, quarters=4)
        trend_pct, trend_display = _fmt_trend_pct(trend_quarterly)
        rows.append({
            "district": d,
            "school_year": sy,
            "enrollment": enrollment,
            "base": base,
            "stipend": stipend_dollars,
            "total": total,
            "active_postings": active_postings,
            "per_1k": per_1k,
            "trend_quarterly": trend_quarterly,
            "trend_pct": trend_pct,
            "trend_display": trend_display,
        })
        if base is not None:
            url = _get_source_url(db, d, sy)
            if url and not any(url in f for f in footnotes):
                footnotes.append(f"{d}: {url}")

    own = next((r for r in rows if r["district"] == district), None)
    if not own or own["total"] is None:
        return _insufficient(
            "Specialist Comparison Table",
            f"{district} {cat_label} role at {sample_lane}/{sample_exp}y",
            f"{district} has no base salary at exp={sample_exp}/{sample_lane} for {school_year}.",
        )

    # Peer median total (excluding focal); gap is focal − peer median.
    peer_totals = [
        r["total"] for r in rows
        if r["district"] != district and r["total"] is not None
    ]
    peer_med = _median(peer_totals)
    own_total = own["total"]
    gap = (own_total - peer_med) if (own_total is not None and peer_med is not None) else None

    # Peer postings/1k average — used for "1.7× peer rate" framing. We average
    # across peers WITH enrollment data; districts without enrollment drop out
    # of the per-1k calc but stay in the table with a "—" marker.
    peer_per_1k_values = [
        r["per_1k"] for r in rows
        if r["district"] != district and r["per_1k"] is not None
    ]
    peer_avg_per_1k = (
        sum(peer_per_1k_values) / len(peer_per_1k_values)
        if peer_per_1k_values else None
    )
    own_per_1k_ratio = (
        (own["per_1k"] / peer_avg_per_1k)
        if (own["per_1k"] is not None and peer_avg_per_1k and peer_avg_per_1k > 0)
        else None
    )

    # Peer trend average — arithmetic mean of peer trend_pct values that exist.
    peer_trends = [
        r["trend_pct"] for r in rows
        if r["district"] != district and r["trend_pct"] is not None
    ]
    peer_avg_trend = (sum(peer_trends) / len(peer_trends)) if peer_trends else None

    # ---- Build table (focal first, then peers sorted by total comp desc) ----
    header = [
        "District", "Enrollment", f"Total Comp ({cat_label} {sample_lane}/{sample_exp}y)",
        "Stipend", "Active Postings", "Per 1k students", "4Q Trend", "Comp gap",
    ]
    table: list[list] = [header]

    def _row_cells(r: dict, *, is_focal: bool) -> list:
        marker = " ★" if is_focal else ""
        gap_to_focal = "—"
        if not is_focal:
            if r["total"] is not None and own_total is not None:
                gap_to_focal = _fmt_money(r["total"] - own_total)
        return [
            r["district"] + marker,
            f"{r['enrollment']:,}" if r["enrollment"] is not None else "—",
            _fmt_money(r["total"]) if r["total"] is not None else "—",
            _fmt_money(r["stipend"]) if r["stipend"] is not None else "$0",
            str(r["active_postings"]),
            f"{r['per_1k']:.2f}" if r["per_1k"] is not None else "—",
            r["trend_display"],
            gap_to_focal,
        ]

    table.append(_row_cells(own, is_focal=True))
    peer_rows_sorted = sorted(
        [r for r in rows if r["district"] != district],
        key=lambda r: -(r["total"] or 0.0),
    )
    for r in peer_rows_sorted:
        table.append(_row_cells(r, is_focal=False))

    # ---- Chart: total cash comp per district ----
    chart_rows = [r for r in rows if r["total"] is not None]
    chart_rows.sort(key=lambda r: -r["total"])
    labels = [r["district"] for r in chart_rows]
    values = [float(r["total"]) for r in chart_rows]
    highlight_idx = next(
        (i for i, r in enumerate(chart_rows) if r["district"] == district),
        None,
    )

    # ---- Narrative — explicitly correlative, not causal ----
    n_with_data = len(peer_totals)
    direction = "below" if (gap is not None and gap < 0) else "above" if (gap is not None and gap > 0) else "at"
    if gap is not None and abs(gap) >= 1:
        comp_phrase = f"{_fmt_money(abs(gap))} {direction} the peer median ({_fmt_money(peer_med)})"
    else:
        comp_phrase = f"approximately at the peer median ({_fmt_money(peer_med) if peer_med is not None else '—'})"

    if own["per_1k"] is not None and own_per_1k_ratio is not None:
        per_1k_phrase = (
            f"{own['per_1k']:.2f} {cat_label} postings per 1,000 students — "
            f"{own_per_1k_ratio:.1f}× the peer average ({peer_avg_per_1k:.2f}/1k)"
        )
    elif own["per_1k"] is not None:
        per_1k_phrase = (
            f"{own['per_1k']:.2f} {cat_label} postings per 1,000 students"
        )
    else:
        per_1k_phrase = (
            f"{own['active_postings']} active {cat_label} posting(s) "
            f"(enrollment unavailable, can't normalize per 1k)"
        )

    if own["trend_pct"] is not None and peer_avg_trend is not None:
        trend_phrase = (
            f"posting volume trended {own['trend_display']} over the last four "
            f"quarters while peer postings averaged {peer_avg_trend:+.0f}%"
        )
    elif own["trend_pct"] is not None:
        trend_phrase = f"posting volume trended {own['trend_display']} over the last four quarters"
    else:
        trend_phrase = "4Q posting trend is not computable from current data"

    nar_district = (
        f"At {sample_lane}/{sample_exp}y, {district}'s {cat_label} total compensation is "
        f"{_fmt_money(own_total)} — {comp_phrase}. Normalized for district size, "
        f"{district} has {per_1k_phrase}, and {trend_phrase}. "
        f"Three observations together — comp position, posting rate, and trend — "
        f"are correlated signals that appear here side-by-side. "
        f"This is a comparative reference, not a causal claim: comp may drive posting "
        f"pressure, but program growth, working conditions, statewide shortage, "
        f"retirement waves, and building-level factors can each independently "
        f"explain elevated postings. Treat as evidence for further investigation, "
        f"not as a conclusion about why peers are hiring more or fewer "
        f"{cat_label} teachers."
    )

    nar_union = (
        f"For a {cat_label} member at {sample_lane}/{sample_exp}y, total cash compensation "
        f"in {district} is {_fmt_money(own_total)} — {comp_phrase}. "
        f"Normalized for district size, {district} has {per_1k_phrase}, and "
        f"{trend_phrase}. The bargaining lens reads these as three correlated "
        f"signals (comp position, posting rate, posting trend) that often appear "
        f"together where comp is driving pressure — but they do not establish "
        f"causation. Confounders that could equally drive posting volume are "
        f"listed below; pair with member exit interviews and CDE staffing data "
        f"before concluding what comp alone is doing."
    )

    # ---- Confounder list (inline, not a footnote) ----
    confounders = [
        "Program / caseload growth — more identified students yields more "
        f"{cat_label} lines regardless of comp.",
        "Working conditions — paperwork load, behavioral support, "
        "FTE ratios, classroom support.",
        "Statewide shortage — every CO district has open lines in "
        "high-need specialist fields.",
        "Cohort retirements — concentrated in long-tenured districts, "
        "produces a posting surge unrelated to comp competitiveness.",
        "Building-level factors — administrator quality, mentorship, "
        "scheduling, induction support.",
    ]
    footnotes.append("Confounders that could equally drive posting volume:")
    for c in confounders:
        footnotes.append(f"  • {c}")

    # ---- Inline methodology + research citations footnote ----
    footnotes.append(
        f"Methodology: Total comp = base @ {sample_lane}/{sample_exp}y + max "
        f"applicable {cat_label} stipend in salary_rules. Postings/1k normalizes "
        f"for district size — raw counts mislead. 4Q trend computed from "
        f"jobs.first_seen grouped by quarter; peer trend = arithmetic mean of "
        f"peer-set quarterly counts. Confounder list is non-exhaustive."
    )
    footnotes.append("What we know about teacher labor markets responding to comp:")
    for c in _SPECIALIST_RESEARCH_CITATIONS:
        footnotes.append(f"  • {c}")

    # ---- Audit dict — every entry must match a verbatim string in the
    # narrative (audit invariant in tests/test_comp_lab_audit.py). Don't add
    # entries here unless the formatted value is actually cited.
    audit: dict[str, str] = {
        _fmt_money(own_total): (
            f"{district} base {_fmt_money(own['base'])} + {cat_label} stipend "
            f"{_fmt_money(own['stipend']) if own['stipend'] is not None else '$0'} "
            f"at exp={sample_exp}/{sample_lane}"
        ),
    }
    if peer_med is not None:
        audit[_fmt_money(peer_med)] = (
            f"Median total cash comp across {n_with_data} peer(s) at exp={sample_exp}/{sample_lane} "
            f"with {cat_label} stipend"
        )
    if gap is not None and abs(gap) >= 1:
        audit[_fmt_money(abs(gap))] = (
            f"{district} total cash comp {_fmt_money(own_total)} − peer median {_fmt_money(peer_med)}"
        )
    if own["per_1k"] is not None:
        audit[f"{own['per_1k']:.2f}"] = (
            f"{own['active_postings']} active {cat_label} postings ÷ "
            f"{own['enrollment']:,} students × 1000"
        )
    if own["trend_pct"] is not None:
        q = own["trend_quarterly"]
        audit[own["trend_display"]] = (
            f"Q1: {q[0]}, Q2: {q[1]}, Q3: {q[2]}, Q4: {q[3]} — "
            f"4Q change = ({q[-1]} − {q[0]}) / {q[0] if q[0] != 0 else 1} × 100"
        )

    # ---- Scorecard fields ----
    if gap is None:
        status = "—"
        headline_metric = (
            f"{_fmt_money(own_total)} {cat_label} total comp; peer median unavailable"
        )
    else:
        status = (
            "Below peer median" if gap < -100 else
            "Above peer median" if gap > 100 else
            "At peer median"
        )
        sign = "below" if gap < 0 else "above"
        headline_metric = (
            f"{_fmt_money(own_total)} {cat_label} total comp — "
            f"{_fmt_money(abs(gap))} {sign} peer median; "
            f"{own['active_postings']} active postings"
        )

    return {
        "title": "Specialist Comparison Table",
        "subtitle": (
            f"{district} {cat_label} — side-by-side comp + posting volume "
            f"({school_year or 'most recent'})"
        ),
        "headline_number": own_total or 0,
        "headline_unit": f"$ total cash comp ({cat_label})",
        "headline_metric": headline_metric,
        "status": status,
        "table": table,
        "chart": {
            "type": "bar",
            "labels": labels,
            "values": values,
            "highlight_index": highlight_idx,
            "y_label": f"{cat_label} total cash comp at {sample_lane}/{sample_exp}y ($)",
        },
        "narrative_district": nar_district,
        "narrative_union": nar_union,
        "footnotes": footnotes or ["No source URLs available for cited districts."],
        "audit": audit,
        "data_sufficient": True,
        "insufficient_reason": None,
        "coverage": _coverage(len(peers), len(peer_totals)),
    }


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------

ANALYSIS_RUNNERS = {
    "peer_comp_at_point": analysis_peer_comp_at_point,
    "salary_growth_vs_peers": analysis_salary_growth_vs_peers,
    # Backwards-compat alias for one release cycle:
    "cagr_vs_peers": analysis_salary_growth_vs_peers,
    "stipend_gap_matrix": analysis_stipend_gap_matrix,
    "recruiting_curve_ba0": analysis_recruiting_curve_ba0,
    "top_of_scale": analysis_top_of_scale,
    "lane_premium": analysis_lane_premium,
    "cola_adjusted": analysis_cola_adjusted,
    "lifetime_ladder": analysis_lifetime_ladder,
    # New analyses (replace step_compression / internal_equity):
    "total_comp_snapshot": analysis_total_comp_snapshot,
    "time_to_top": analysis_time_to_top,
    "step_value_stagnation": analysis_step_value_stagnation,
    "cost_of_parity": analysis_cost_of_parity,
    # Comparative reference: side-by-side total comp + posting signals.
    "specialist_comparison_table": analysis_specialist_comparison_table,
}


# Analyses that produce a meaningful time-series chart when given a year
# range. Static / fixed-window analyses (lane_premium static comp,
# stipend matrix snapshot, lifetime projection) keep their bar chart at
# year_end and are NOT in this set.
_TIME_SERIES_CAPABLE: set[str] = {
    "peer_comp_at_point",
    "top_of_scale",
    "salary_growth_vs_peers",
    "recruiting_curve_ba0",
}


def run_analysis(
    db, *, analysis_id: str, district: str,
    peer_set: str = "denver_metro_large",
    peer_districts: Optional[list[str]] = None,
    sample_exp: int = 5, sample_lane: Union[str, list[str]] = "MA",
    year: Optional[str] = None,
    year_start: Optional[str] = None,
    year_end: Optional[str] = None,
    real_wage: bool = False,
    stipend_category: str = "sped",
    specialist_category: Optional[str] = None,
) -> dict:
    """Resolve peers, dispatch to the right analysis function.

    ``specialist_category`` is the explicit param for ``specialist_comparison_table``;
    when not supplied, the analysis falls back to ``stipend_category`` for
    payload compatibility with the existing run/run-multi route bodies.
    """
    runner = ANALYSIS_RUNNERS.get(analysis_id)
    if not runner:
        raise ValueError(f"Unknown analysis_id: {analysis_id!r}")
    peers = _resolve_peer_districts(peer_set, peer_districts)
    # Drop self from peers list — the runner adds it back as the focal district.
    self_variants = {v.lower() for v in _name_variants(district)}
    peers = [
        p for p in peers
        if not (set(v.lower() for v in _name_variants(p)) & self_variants)
    ]
    return runner(
        db,
        district=district, peers=peers,
        sample_exp=sample_exp, sample_lane=sample_lane,
        year=year, year_start=year_start, year_end=year_end,
        real_wage=real_wage,
        stipend_category=stipend_category,
        specialist_category=specialist_category,
    )


# ---------------------------------------------------------------------------
# Multi-analysis + time-series support
# ---------------------------------------------------------------------------

def _enumerate_school_years(year_start: str, year_end: str) -> list[str]:
    """Build [start..end] inclusive list of "YYYY-YYYY" school-year strings."""
    s = _school_year_endpoint(year_start)
    e = _school_year_endpoint(year_end)
    if s == 0 or e == 0 or e < s:
        return [year_end]
    return [f"{y - 1}-{y}" for y in range(s, e + 1)]


def _time_series_for_point(
    db, *, district: str, peers: list[str],
    school_years: list[str], sample_exp: int, lane: str,
) -> dict:
    """Build {x_labels, series} payload for "salary at (exp, lane) over years"."""
    all_d = _all_districts(district, peers)
    series_by_d: dict[str, list[Optional[float]]] = {d: [] for d in all_d}
    for sy in school_years:
        for d in all_d:
            hit = _get_salary_at(db, d, sy, sample_exp, lane)
            series_by_d[d].append(float(hit[0]) if hit else None)
    return {
        "type": "time_series",
        "x_labels": school_years,
        "series": [
            {
                "label": d,
                "values": [v if v is not None else 0.0 for v in series_by_d[d]],
                "highlight": (d == district),
            }
            for d in all_d
        ],
        "y_label": "Salary ($)",
    }


def _time_series_for_max(
    db, *, district: str, peers: list[str],
    school_years: list[str], lane: Optional[str] = None,
) -> dict:
    """Build time-series payload for "max salary on schedule over years"."""
    all_d = _all_districts(district, peers)
    series_by_d: dict[str, list[Optional[float]]] = {d: [] for d in all_d}
    for sy in school_years:
        for d in all_d:
            v = _max_salary_for(db, d, sy, lane=lane)
            series_by_d[d].append(float(v) if v is not None else None)
    return {
        "type": "time_series",
        "x_labels": school_years,
        "series": [
            {
                "label": d,
                "values": [v if v is not None else 0.0 for v in series_by_d[d]],
                "highlight": (d == district),
            }
            for d in all_d
        ],
        "y_label": "Max salary ($)",
    }


def _time_series_for_step_value(
    db, *, district: str, peers: list[str],
    school_years: list[str], lane: str,
) -> dict:
    """Build time-series for "year-10 minus year-5 base over years"."""
    all_d = _all_districts(district, peers)
    series_by_d: dict[str, list[Optional[float]]] = {d: [] for d in all_d}
    for sy in school_years:
        for d in all_d:
            y5 = _get_salary_at(db, d, sy, 5, lane)
            y10 = _get_salary_at(db, d, sy, 10, lane)
            delta = (y10[0] - y5[0]) if (y5 and y10) else None
            series_by_d[d].append(float(delta) if delta is not None else None)
    return {
        "type": "time_series",
        "x_labels": school_years,
        "series": [
            {
                "label": d,
                "values": [v if v is not None else 0.0 for v in series_by_d[d]],
                "highlight": (d == district),
            }
            for d in all_d
        ],
        "y_label": f"{lane} year10 − year5 ($)",
    }


def _attach_time_series(
    db, *, analysis_id: str, payload: dict,
    district: str, peers: list[str],
    school_years: list[str], sample_exp: int, sample_lane: Union[str, list[str]],
) -> dict:
    """Replace `payload['chart']` with a time-series chart when applicable.

    No-op if analysis_id isn't time-series-capable or if the year window has
    only one year. Mutates payload in place AND returns it for chaining.
    """
    if analysis_id not in _TIME_SERIES_CAPABLE or len(school_years) <= 1:
        return payload
    primary_lane = _normalize_lanes(sample_lane, default="MA")[0]
    if analysis_id == "peer_comp_at_point":
        payload["chart"] = _time_series_for_point(
            db, district=district, peers=peers,
            school_years=school_years, sample_exp=sample_exp, lane=primary_lane,
        )
    elif analysis_id == "top_of_scale":
        # When sample_lane is provided as a non-empty value, restrict to that lane;
        # otherwise track overall max (matches the analysis_top_of_scale default).
        lane_arg: Optional[str] = primary_lane if sample_lane else None
        payload["chart"] = _time_series_for_max(
            db, district=district, peers=peers,
            school_years=school_years, lane=lane_arg,
        )
    elif analysis_id == "salary_growth_vs_peers":
        # Show the underlying salary trajectory the CAGR is computed over.
        payload["chart"] = _time_series_for_point(
            db, district=district, peers=peers,
            school_years=school_years, sample_exp=sample_exp, lane=primary_lane,
        )
    elif analysis_id == "recruiting_curve_ba0":
        # Entry pay (exp=0) over years.
        payload["chart"] = _time_series_for_point(
            db, district=district, peers=peers,
            school_years=school_years, sample_exp=0,
            lane=_normalize_lanes(sample_lane, default="BA")[0],
        )
    return payload


def run_multi_analysis(
    db, *, analysis_ids: list[str], district: str,
    peer_set: str = "denver_metro_large",
    peer_districts: Optional[list[str]] = None,
    sample_exp: Optional[int] = None,
    # Deprecated range aliases. Older callers still pass these; we collapse
    # to a single point (start wins, then end). Midpoint is no longer used.
    sample_exp_start: Optional[int] = None,
    sample_exp_end: Optional[int] = None,
    sample_lane: Union[str, list[str]] = "MA",
    year_start: Optional[str] = None,
    year_end: Optional[str] = None,
    real_wage: bool = False,
    stipend_category: str = "sped",
    specialist_category: Optional[str] = None,
    view: str = "district",
) -> list[dict]:
    """Run up to 3 analyses and return one result per id (in input order).

    Range semantics:
      - sample_exp is a single value. Deprecated `sample_exp_start` /
        `sample_exp_end` are accepted for backwards compatibility — start
        wins, else end, else 5.
      - year range (year_start != year_end): time-series-capable analyses get
        their `chart` replaced with a time_series payload spanning the window.
        Other analyses still run at year_end.
      - When `view='union'`, hr_only analyses (e.g. cost_of_parity) are
        dropped before dispatch. The frontend should also hide them, but the
        server enforces the gate.

    On a per-analysis exception, the slot becomes {"error": str(exc), ...}
    rather than aborting the batch.
    """
    if len(analysis_ids) > 3:
        raise ValueError("analysis_ids max length is 3")

    # HR-only gate: drop hr_only analyses for non-HR (union) views.
    hr_only_ids = {
        cat["id"] for cat in ANALYSIS_CATALOG if cat.get("hr_only")
    }
    if (view or "district").lower() != "district":
        analysis_ids = [aid for aid in analysis_ids if aid not in hr_only_ids]

    # Canonical: a single sample_exp point. Fall back to deprecated aliases.
    if sample_exp is not None:
        sample_exp = int(sample_exp)
    elif sample_exp_start is not None:
        sample_exp = int(sample_exp_start)
    elif sample_exp_end is not None:
        sample_exp = int(sample_exp_end)
    else:
        sample_exp = 5

    # Time window
    effective_year = year_end or year_start
    school_years: list[str] = []
    if year_start and year_end and year_start != year_end:
        school_years = _enumerate_school_years(year_start, year_end)

    # Resolve peers once for time-series helpers
    peers_full = _resolve_peer_districts(peer_set, peer_districts)
    self_variants = {v.lower() for v in _name_variants(district)}
    peers_full = [
        p for p in peers_full
        if not (set(v.lower() for v in _name_variants(p)) & self_variants)
    ]

    results: list[dict] = []
    for aid in analysis_ids:
        try:
            payload = run_analysis(
                db,
                analysis_id=aid, district=district,
                peer_set=peer_set, peer_districts=peer_districts,
                sample_exp=sample_exp, sample_lane=sample_lane,
                year=effective_year,
                year_start=year_start, year_end=year_end,
                real_wage=real_wage,
                stipend_category=stipend_category,
                specialist_category=specialist_category,
            )
            if school_years:
                _attach_time_series(
                    db, analysis_id=aid, payload=payload,
                    district=district, peers=peers_full,
                    school_years=school_years,
                    sample_exp=sample_exp, sample_lane=sample_lane,
                )
            # Tag each slot with its analysis_id so callers can route results
            # back to the originating dropdown choice without matching by index.
            payload.setdefault("analysis_id", aid)
            results.append(payload)
        except ValueError as exc:
            # Surface unknown-id and similar input-shape errors as a 400-eligible
            # condition so the route layer can re-raise. Other batch slots
            # should still get to run.
            results.append({
                "error": str(exc),
                "analysis_id": aid,
                "data_sufficient": False,
            })
        except Exception as exc:  # noqa: BLE001 — batch contract: keep going
            logger.warning("comp_lab.run_multi: %s failed: %s", aid, exc)
            results.append({
                "error": str(exc) or exc.__class__.__name__,
                "analysis_id": aid,
                "data_sufficient": False,
            })
    return results


# ---------------------------------------------------------------------------
# Insufficient-data shell
# ---------------------------------------------------------------------------

def _insufficient(title: str, subtitle: str, reason: str) -> dict:
    return {
        "title": title,
        "subtitle": subtitle,
        "headline_number": 0,
        "headline_unit": "",
        "table": [["Status"], ["insufficient data"]],
        "chart": {"type": "bar", "labels": [], "values": [], "highlight_index": None, "y_label": ""},
        "narrative_district": f"This analysis cannot be produced: {reason}",
        "narrative_union": f"This analysis cannot be produced: {reason}",
        "footnotes": [],
        "audit": {},
        "data_sufficient": False,
        "insufficient_reason": reason,
        "coverage": {"total_peers": 0, "with_data": 0},
    }
