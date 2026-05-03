"""Comp Lab — 1-page memo analyses for HR teams and union researchers.

Ten named analyses, each producing the same dict shape so the memo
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
from typing import Optional, Union

from web.services.coverage_metric import _name_variants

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
}


def _cpi_for_window(start_year: int, end_year: int) -> Optional[float]:
    """Return compound annual CPI rate over the window, or None if unknown."""
    years = list(range(start_year + 1, end_year + 1))
    if not years:
        return None
    rates = []
    for y in years:
        if y in _CPI_ANNUAL:
            rates.append(_CPI_ANNUAL[y])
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
    },
    {
        "id": "salary_growth_vs_peers",
        "label": "Multi-year salary growth vs peers",
        "description": "5-year compound annual salary increase at fixed (exp, lane) vs peers. Toggle real-wage to subtract CPI.",
        "params": ["district", "peer_set", "sample_exp", "sample_lane", "real_wage"],
        "supports_multi_lane": False,
    },
    {
        "id": "stipend_gap_matrix",
        "label": "Stipend gap matrix",
        "description": "Stipend types × peer districts. Highlights where district lags.",
        "params": ["district", "peer_set", "year"],
        "supports_multi_lane": False,
    },
    {
        "id": "recruiting_curve_ba0",
        "label": "Recruiting curve (BA/0)",
        "description": "Entry pay (experience=0, lane=BA) across peer set; ranks district + dollar gap to top.",
        "params": ["district", "peer_set", "year"],
        "supports_multi_lane": True,
    },
    {
        "id": "top_of_scale",
        "label": "Top of scale",
        "description": "Max salary in each district's schedule; ranks district.",
        "params": ["district", "peer_set", "year"],
        "supports_multi_lane": True,
    },
    {
        "id": "lane_premium",
        "label": "Lane premium (MA−BA at exp=10)",
        "description": "Reward-for-degree comparison at experience_years=10.",
        "params": ["district", "peer_set", "year"],
        "supports_multi_lane": True,
    },
    {
        "id": "cola_adjusted",
        "label": "COLA-adjusted pay",
        "description": "Salary / (coli_index/100) at sample point. Raw vs adjusted ranking.",
        "params": ["district", "peer_set", "sample_exp", "sample_lane", "year"],
        "supports_multi_lane": False,
    },
    {
        "id": "lifetime_ladder",
        "label": "Career-horizon earnings (HAS3 + 10y + ceiling)",
        "description": "First-10-yr cumulative, top of scale, HAS3 (PERA pension base), and 30-yr ceiling case.",
        "params": ["district", "peer_set", "sample_exp", "sample_lane"],
        "supports_multi_lane": True,
    },
    {
        "id": "step_compression",
        "label": "Step compression",
        "description": "Year-10 minus year-5 base over time — flags grids where step value is shrinking.",
        "params": ["district", "peer_set", "sample_lane"],
        "supports_multi_lane": False,
    },
    {
        "id": "internal_equity",
        "label": "Internal equity (admin vs top teacher)",
        "description": "Posted admin salary / top-of-scale teacher pay. Within-district ratio vs peers.",
        "params": ["district", "peer_set", "year"],
        "supports_multi_lane": False,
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
    # Per-lane per-district salary
    lane_d_to_val: dict[str, dict[str, Optional[int]]] = {ln: {} for ln in lanes}
    footnotes: list[str] = []
    own_url = _get_source_url(db, district, school_year)
    if own_url:
        footnotes.append(f"{district}: {own_url}")

    for d in all_d:
        sy = school_year if d == district else (
            _find_school_year(db, d, school_year) or _find_school_year(db, d)
        )
        for ln in lanes:
            hit = _get_salary_at(db, d, sy, sample_exp, ln)
            lane_d_to_val[ln][d] = hit[0] if hit else None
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

    # Build table
    if multi:
        header = ["District"] + lanes
        table: list[list] = [header]
        for d in all_d:
            marker = " ★" if d == district else ""
            row: list = [d + marker]
            for ln in lanes:
                v = lane_d_to_val[ln].get(d)
                row.append(_fmt_money(v) if v is not None else "no data")
            table.append(row)
    else:
        table = [["District", f"Salary at exp={sample_exp}, {primary_lane}"]]
        rows = [(d, lane_d_to_val[primary_lane].get(d)) for d in all_d]
        sorted_rows = sorted(rows, key=lambda r: (r[1] is None, -(r[1] or 0)))
        for d, v in sorted_rows:
            marker = " ★" if d == district else ""
            table.append([d + marker, _fmt_money(v) if v is not None else "no data"])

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
    nar_district = (
        f"At {sample_exp} years of experience on the {lane_label} lane, "
        f"{district} pays {_fmt_money(own_salary)} on the {primary_lane} lane — "
        f"{_fmt_pct(pct)} percentile of "
        f"the {len(primary_peer_values)} peer district(s) with data. The peer median is "
        f"{_fmt_money(med)}, putting {district} {_fmt_money(abs(gap)) if gap is not None else '—'} "
        f"{direction_hr} median. For recruiting at this experience point, the comp position is "
        f"{'competitive' if pct >= 60 else 'soft' if pct >= 40 else 'a clear gap'}."
    )
    nar_union = (
        f"Members at {sample_exp} years and {primary_lane} earn {_fmt_money(own_salary)} in "
        f"{district}. Among the {len(primary_peer_values)} peer district(s) we could compare, "
        f"the median is {_fmt_money(med)} — {district} sits at the {_fmt_pct(pct)} percentile, "
        f"a {_fmt_money(abs(gap)) if gap is not None else '—'} {direction_hr}-median position. "
        f"Closing this gap to median would cost roughly {_fmt_money(abs(gap)) if (gap and gap < 0) else '$0'} "
        f"per teacher per year at this point on the schedule."
    )

    n_below = sum(1 for v in primary_peer_values if v < float(own_salary))
    n_total = len(primary_peer_values)
    audit: dict[str, str] = {
        _fmt_money(own_salary): f"{district} schedule, exp={sample_exp}, lane={primary_lane}, year={school_year}",
        _fmt_pct(pct): f"{district} ranked above {n_below}/{n_total} peers at exp={sample_exp}/{primary_lane}",
    }
    if med is not None:
        audit[_fmt_money(med)] = f"Median of {n_total} peer salaries at exp={sample_exp}/{primary_lane}"
    if gap is not None:
        audit[_fmt_money(abs(gap))] = (
            f"{district} {_fmt_money(own_salary)} − peer median {_fmt_money(med)}"
        )
    # "$0" appears in the union narrative when the district is at-or-above median
    if not (gap is not None and gap < 0):
        audit["$0"] = "District at or above peer median — no closing cost at this point"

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
    real_wage: bool = False,
    **_,
) -> dict:
    """N-year compound salary growth at fixed (exp, lane). 5-year if available, else 3.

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

    def _growth_for(name: str) -> tuple[Optional[int], Optional[int], Optional[float]]:
        s = _get_salary_at(db, name, start_year, sample_exp, primary_lane)
        e = _get_salary_at(db, name, end_year, sample_exp, primary_lane)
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

    nar_district = (
        f"{district} lags peers on {gap_count} of {len(_STIPEND_KEYS)} stipend categories "
        f"({', '.join(behind_keys) if behind_keys else 'none'}).{range_str} "
        f"For competitive recruiting in hard-to-fill areas, consider matching peer-best stipend "
        f"levels for the categories where the district trails."
    )
    nar_union = (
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

    return {
        "title": "Stipend Gap Matrix",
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

    lane_d_to_val: dict[str, dict[str, Optional[int]]] = {ln: {} for ln in lanes}
    footnotes: list[str] = []

    for d in all_d:
        sy = school_year if d == district else (
            _find_school_year(db, d, school_year) or _find_school_year(db, d)
        )
        for ln in lanes:
            hit = _get_salary_at(db, d, sy, 0, ln)
            lane_d_to_val[ln][d] = hit[0] if hit else None
            _record_lane_fallback(footnotes, d, ln, hit)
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
                row.append(_fmt_money(v) if v is not None else "no data")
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
            table.append(["—", d, "no data"])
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
            table.append(["—", d, "no data"])

        chart = {
            "type": "bar",
            "labels": labels,
            "values": values,
            "highlight_index": highlight_idx,
            "y_label": "Max salary ($)",
        }
        coverage = _coverage(len(peers), len(valid) - (1 if any(d == district for d, _ in valid) else 0))
    else:
        # Multi-lane: top per lane per district
        lane_d_to_val: dict[str, dict[str, Optional[int]]] = {ln: {} for ln in lanes}
        for d in all_d:
            sy = school_year if d == district else (
                _find_school_year(db, d, school_year) or _find_school_year(db, d)
            )
            for ln in lanes:
                lane_d_to_val[ln][d] = _max_salary_for(db, d, sy, lane=ln)
            url = _get_source_url(db, d, sy)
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
                    table.append(["—", d, "no data"])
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
    # When multi-lane is provided, compute (lane_i − BA) per lane.
    # Default behavior: MA−BA at exp=10.
    raw_lanes = _normalize_lanes(sample_lane, default="MA") if sample_lane else ["MA"]
    multi = len(raw_lanes) > 1

    school_year = year or _find_school_year(db, district)
    all_d = _all_districts(district, peers)
    footnotes: list[str] = []

    # Per-district BA + per-lane upper-lane salary at exp=10
    ba_map: dict[str, Optional[int]] = {}
    lane_d_to_val: dict[str, dict[str, Optional[int]]] = {ln: {} for ln in raw_lanes}

    for d in all_d:
        sy = school_year if d == district else (
            _find_school_year(db, d, school_year) or _find_school_year(db, d)
        )
        ba = _get_salary_at(db, d, sy, 10, "BA")
        ba_map[d] = ba[0] if ba else None
        # BA fallback chain doesn't apply (BA is terminal) but be defensive
        _record_lane_fallback(footnotes, d, "BA", ba)
        for ln in raw_lanes:
            up = _get_salary_at(db, d, sy, 10, ln)
            lane_d_to_val[ln][d] = up[0] if up else None
            _record_lane_fallback(footnotes, d, ln, up)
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
    rows: list[tuple[str, Optional[int], int, Optional[float]]] = []
    footnotes: list[str] = []

    for d in all_d:
        sy = school_year if d == district else (
            _find_school_year(db, d, school_year) or _find_school_year(db, d)
        )
        meta = _get_district_meta(db, d)
        coli = int(meta.get("coli_index") or 100)
        hit = _get_salary_at(db, d, sy, sample_exp, primary_lane)
        _record_lane_fallback(footnotes, d, primary_lane, hit)
        raw = hit[0] if hit else None
        adj = (float(raw) * 100.0 / coli) if (raw is not None and coli) else None
        rows.append((d, raw, coli, adj))
        if raw is not None:
            url = _get_source_url(db, d, sy)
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

    nar_district = (
        f"Raw salary for {district} at exp={sample_exp}/{primary_lane}: {_fmt_money(own_raw)} (raw rank #{raw_rank}). "
        f"After adjusting for cost of living (COLI={next((c for n,_,c,__ in rows if n==district), 100)}), "
        f"effective pay = {_fmt_money(own_adj)} (adj. rank #{adj_rank}). "
        f"{'The ranking flipped — what looks competitive nominally may be less so on a real-cost basis.' if flip else 'Cost-adjusted ranking matches raw ranking — no rank flip.'}"
    )
    nar_union = (
        f"In dollars, members at {district} earn {_fmt_money(own_raw)} (#{raw_rank}). "
        f"Adjusted for what those dollars buy locally, take-home equivalence is {_fmt_money(own_adj)} "
        f"(#{adj_rank}). "
        f"{'Members in lower-COLI peers may take home more in real terms — a leverage point in negotiations.' if flip else 'COLI adjustment doesnʼt change the relative position vs peers.'}"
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

    return {
        "title": "COLA-Adjusted Pay",
        "subtitle": f"{district} at exp={sample_exp}/{primary_lane} ({school_year}) — raw vs cost-of-living adjusted",
        "headline_number": own_adj if own_adj is not None else 0,
        "headline_unit": "$ adjusted",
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
    **_,
) -> dict:
    primary_lane = _normalize_lanes(sample_lane, default="BA")[0]
    school_year = year or _find_school_year(db, district)
    all_d = _all_districts(district, peers)
    projections: dict[str, list[int]] = {}
    footnotes: list[str] = []

    for d in all_d:
        sy = school_year if d == district else (
            _find_school_year(db, d, school_year) or _find_school_year(db, d)
        )
        proj = _project_lifetime(db, d, sy, sample_exp, primary_lane, horizon=30)
        if proj:
            projections[d] = proj
            url = _get_source_url(db, d, sy)
            if url:
                footnotes.append(f"{d}: {url}")

    if district not in projections:
        return _insufficient(
            "Career-horizon earnings",
            f"{district} 30-yr lifetime",
            f"{district} has no schedule for lane {primary_lane} starting at exp={sample_exp} ({school_year}).",
        )

    # Compute four headline numbers per district
    rows: list[dict] = []
    for d, proj in projections.items():
        cumsum_10 = sum(proj[:10])
        cumsum_30 = sum(proj)
        top_year = proj.index(max(proj)) + 1
        top_max = max(proj)
        h3 = _has3(proj)
        rows.append({
            "district": d,
            "first10": cumsum_10,
            "top_year": top_year,
            "top_max": top_max,
            "has3": h3,
            "thirty": cumsum_30,
        })

    own = next(r for r in rows if r["district"] == district)
    rows_sorted = sorted(rows, key=lambda r: -r["first10"])
    rank_10 = next((i + 1 for i, r in enumerate(rows_sorted) if r["district"] == district), None)
    top10_name, top10_val = rows_sorted[0]["district"], rows_sorted[0]["first10"]
    gap_10 = top10_val - own["first10"]

    # Peer medians
    peer_first10 = [r["first10"] for r in rows if r["district"] != district]
    peer_has3 = [r["has3"] for r in rows if r["district"] != district and r["has3"] is not None]
    med_first10 = _median(peer_first10)
    med_has3 = _median(peer_has3)

    table: list[list] = [
        ["District", "10-yr cumulative", "Top of scale (yr / max)", "HAS3 (PERA base)", "30-yr ceiling"]
    ]
    labels, values, highlight_idx = [], [], None
    for i, r in enumerate(rows_sorted):
        marker = " ★" if r["district"] == district else ""
        top_str = f"yr {r['top_year']} / {_fmt_money(r['top_max'])}"
        table.append([
            r["district"] + marker,
            _fmt_money(r["first10"]),
            top_str,
            _fmt_money(r["has3"]) if r["has3"] is not None else "—",
            _fmt_money(r["thirty"]),
        ])
        labels.append(r["district"])
        values.append(float(r["first10"]))
        if r["district"] == district:
            highlight_idx = i

    nar_district = (
        f"Starting at exp={sample_exp}/{primary_lane}, the most-likely-realized number for {district} "
        f"is the first-10-year cumulative: {_fmt_money(own['first10'])} (rank #{rank_10} of {len(rows)}; "
        f"peer median {_fmt_money(med_first10)}). "
        f"Top-of-scale at {district}: year {own['top_year']} / max {_fmt_money(own['top_max'])}. "
        f"HAS3 (PERA pension base) — assuming a 30+ year career here — projects to "
        f"{_fmt_money(own['has3'])} (peer median {_fmt_money(med_has3)}). "
        f"Ceiling case: a 30-year career in {district} totals {_fmt_money(own['thirty'])}."
    )
    nar_union = (
        f"Members who join {district} at exp={sample_exp}/{primary_lane} earn "
        f"{_fmt_money(own['first10'])} in their first 10 years — peer median {_fmt_money(med_first10)}. "
        f"For those who stay 30+ years, HAS3 (the PERA pension base) is "
        f"{_fmt_money(own['has3'])} vs a peer median of {_fmt_money(med_has3)}. "
        f"Top of scale: year {own['top_year']}, {_fmt_money(own['top_max'])}. "
        f"30-year ceiling (full-career members only): {_fmt_money(own['thirty'])}."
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
    footnotes.append(
        "Lifetime projection assumes step progression on the current schedule with top-step clamp; "
        "no COLA assumption added (current-year dollars). Longevity bonuses applied where present in extra_rules."
    )

    audit: dict[str, str] = {
        _fmt_money(own["first10"]): (
            f"{district} sum of yearly base salary, years 1-10 starting at exp={sample_exp}/{primary_lane}"
        ),
        _fmt_money(own["top_max"]): (
            f"{district} max projected base in years 1-30 (year {own['top_year']} of career)"
        ),
        _fmt_money(own["thirty"]): (
            f"{district} sum of yearly base salary, years 1-30 starting at exp={sample_exp}/{primary_lane}"
        ),
    }
    if own["has3"] is not None:
        audit[_fmt_money(own["has3"])] = (
            f"{district} highest 3-yr rolling average across the 30-year projection (PERA HAS3 base)"
        )
    if med_first10 is not None:
        audit[_fmt_money(med_first10)] = (
            f"Median 10-yr cumulative across {len(peer_first10)} peer(s) starting at exp={sample_exp}/{primary_lane}"
        )
    if med_has3 is not None:
        audit[_fmt_money(med_has3)] = f"Median HAS3 across {len(peer_has3)} peer(s)"

    return {
        "title": "Career-Horizon Earnings",
        "subtitle": f"Starting at exp={sample_exp}/{primary_lane} ({school_year}) — first 10y, top of scale, HAS3, 30y ceiling",
        "headline_number": own["first10"],
        "headline_unit": "$ first-10-yr cumulative",
        "table": table,
        "chart": {
            "type": "bar",
            "labels": labels,
            "values": values,
            "highlight_index": highlight_idx,
            "y_label": "First 10-yr cumulative ($)",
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
# Analysis 9 — Step compression
# ---------------------------------------------------------------------------

def analysis_step_compression(
    db, *, district: str, peers: list[str],
    sample_lane: Union[str, list[str]] = "BA",
    year: Optional[str] = None,
    **_,
) -> dict:
    """Year-10 minus year-5 base salary, tracked across school years.

    A shrinking delta = step grid is compressing.
    """
    primary_lane = _normalize_lanes(sample_lane, default="BA")[0]
    own_years = _all_school_years_for(db, district)
    if len(own_years) < 3:
        return _insufficient(
            "Step compression",
            f"{district} {primary_lane} year10 − year5",
            f"insufficient history — need ≥3 years, got {len(own_years)} for {district}.",
        )

    # Per year: own y10 − y5, peer median y10 − y5
    series_own: list[Optional[int]] = []
    series_peer_median: list[Optional[float]] = []
    table_rows: list[list] = []
    footnotes: list[str] = []

    for sy in own_years:
        y5_own = _get_salary_at(db, district, sy, 5, primary_lane)
        y10_own = _get_salary_at(db, district, sy, 10, primary_lane)
        _record_lane_fallback(footnotes, district, primary_lane, y5_own)
        _record_lane_fallback(footnotes, district, primary_lane, y10_own)
        delta_own = (y10_own[0] - y5_own[0]) if (y5_own and y10_own) else None
        series_own.append(delta_own)

        # Peer deltas at this same school_year (or their nearest)
        peer_deltas: list[float] = []
        for p in peers:
            psy = _find_school_year(db, p, sy) or _find_school_year(db, p)
            y5p = _get_salary_at(db, p, psy, 5, primary_lane)
            y10p = _get_salary_at(db, p, psy, 10, primary_lane)
            _record_lane_fallback(footnotes, p, primary_lane, y5p)
            _record_lane_fallback(footnotes, p, primary_lane, y10p)
            if y5p and y10p:
                peer_deltas.append(float(y10p[0] - y5p[0]))
        med_peer = _median(peer_deltas)
        series_peer_median.append(med_peer)

        table_rows.append([
            sy,
            _fmt_money(y5_own[0]) if y5_own else "—",
            _fmt_money(y10_own[0]) if y10_own else "—",
            _fmt_money(delta_own) if delta_own is not None else "—",
            _fmt_money(med_peer) if med_peer is not None else "—",
        ])

    own_url = _get_source_url(db, district, own_years[-1])
    if own_url:
        footnotes.append(f"{district}: {own_url}")

    valid_own_deltas = [v for v in series_own if v is not None]
    if not valid_own_deltas:
        return _insufficient(
            "Step compression",
            f"{district} {primary_lane} year10 − year5",
            f"could not compute year10−year5 in any available year for {district}.",
        )

    current = valid_own_deltas[-1]
    earliest = valid_own_deltas[0]
    delta_change = current - earliest
    n_years_span = len(valid_own_deltas)

    peer_med_now = series_peer_median[-1] if series_peer_median else None

    table: list[list] = [
        ["School year", f"{primary_lane} yr 5", f"{primary_lane} yr 10",
         f"Step value ({primary_lane})", "Peer median step value"]
    ] + table_rows

    # Line chart payload
    chart = {
        "type": "line",
        "x": own_years,
        "series": [
            {"label": district, "values": [v if v is not None else 0 for v in series_own], "highlight": True},
            {"label": "Peer median", "values": [v if v is not None else 0 for v in series_peer_median], "highlight": False},
        ],
        "y_label": f"{primary_lane} year10 − year5 ($)",
    }

    direction = (
        "shrinking" if delta_change < -200 else "growing" if delta_change > 200 else "roughly flat"
    )
    nar_district = (
        f"On the {primary_lane} lane, the step value (year-10 minus year-5 base) at {district} is currently "
        f"{_fmt_money(current)}. Across {n_years_span} year(s) of history, the delta has changed by "
        f"{_fmt_money(delta_change)} — {direction}. Peer median current step value: {_fmt_money(peer_med_now)}. "
        f"{'Step grid is compressing — consider step value restoration in the next contract cycle to maintain career-stage differentiation.' if direction == 'shrinking' else 'Step structure is holding (or expanding) — career-stage differentiation is intact.'}"
    )
    nar_union = (
        f"On the {primary_lane} lane in {district}, the difference between year-5 and year-10 base pay is now "
        f"{_fmt_money(current)} — {_fmt_money(delta_change)} change over the {n_years_span} years on record. "
        f"{'Members are losing step premium — the gap a 10-year teacher gets over a 5-year teacher is shrinking.' if direction == 'shrinking' else 'The step premium has held — a 10-year teacher continues to earn a real differential over a 5-year colleague.'} "
        f"Peers' current median step value is {_fmt_money(peer_med_now)} — bargain to restore step value where it has eroded."
    )

    audit: dict[str, str] = {
        _fmt_money(current): (
            f"{district} {primary_lane} year-10 − year-5 base salary, latest year {own_years[-1]}"
        ),
        _fmt_money(delta_change): (
            f"{district} step value change: {_fmt_money(current)} (now) − {_fmt_money(earliest)} ({n_years_span} yr ago)"
        ),
    }
    if peer_med_now is not None:
        audit[_fmt_money(peer_med_now)] = (
            f"Peer median current step value (year-10 − year-5 on {primary_lane})"
        )

    return {
        "title": "Step Compression",
        "subtitle": f"{district} {primary_lane} year10 − year5 over time",
        "headline_number": current,
        "headline_unit": f"$ step value ({primary_lane} y10 − y5)",
        "table": table,
        "chart": chart,
        "narrative_district": nar_district,
        "narrative_union": nar_union,
        "footnotes": footnotes or ["Source URLs unavailable for cited districts."],
        "audit": audit,
        "data_sufficient": True,
        "insufficient_reason": None,
        "coverage": _coverage(len(peers), sum(1 for v in series_peer_median if v is not None)),
    }


# ---------------------------------------------------------------------------
# Analysis 10 — Internal equity (admin vs top teacher)
# ---------------------------------------------------------------------------

_ADMIN_BUCKETS: list[tuple[str, list[str]]] = [
    ("Superintendent", ["superintendent"]),
    ("Director", ["director"]),
    ("Principal", ["principal"]),
    ("Asst Principal", ["assistant principal", "asst principal", "asst. principal"]),
]

_SALARY_RANGE_RE = re.compile(
    r"\$\s*([0-9]{2,3}(?:,[0-9]{3})+|[0-9]{4,6})(?:\.\d{1,2})?\s*[-–to]+\s*\$?\s*([0-9]{2,3}(?:,[0-9]{3})+|[0-9]{4,6})"
)


def _parse_dollar(s: str) -> Optional[int]:
    try:
        return int(s.replace(",", ""))
    except (ValueError, AttributeError):
        return None


def _admin_postings_for(db, district_name: str) -> list[tuple[str, str]]:
    """Return list of (title, description_snippet) for active admin postings."""
    variants = _name_variants(district_name)
    placeholders = ",".join(["%s"] * len(variants))
    title_clauses: list[str] = []
    title_params: list = []
    for _label, terms in _ADMIN_BUCKETS:
        for t in terms:
            title_clauses.append("LOWER(title) LIKE %s")
            title_params.append(f"%{t}%")
    if not title_clauses:
        return []
    try:
        with db._cursor() as cur:
            cur.execute(
                f"""SELECT title, description_snippet
                      FROM jobs
                     WHERE district IN ({placeholders})
                       AND is_active = TRUE
                       AND last_seen >= NOW() - INTERVAL '12 months'
                       AND ({' OR '.join(title_clauses)})""",
                tuple(list(variants) + title_params),
            )
            return [(r[0] or "", r[1] or "") for r in cur.fetchall()]
    except Exception as exc:
        logger.warning("comp_lab._admin_postings_for failed for %s: %s", district_name, exc)
        return []


def _bucket_for_title(title: str) -> Optional[str]:
    t = (title or "").lower()
    for label, terms in _ADMIN_BUCKETS:
        for term in terms:
            if term in t:
                return label
    return None


def _admin_median_salary(postings: list[tuple[str, str]], bucket: str) -> Optional[int]:
    """Median midpoint of $X-$Y ranges in postings whose title matches `bucket`.

    Falls back to single-dollar mention if no range present.
    """
    midpoints: list[int] = []
    for title, snip in postings:
        if _bucket_for_title(title) != bucket:
            continue
        text = f"{title} {snip}"
        m = _SALARY_RANGE_RE.search(text)
        if m:
            lo = _parse_dollar(m.group(1))
            hi = _parse_dollar(m.group(2))
            if lo and hi and lo > 0 and hi >= lo and lo >= 30000 and hi <= 500000:
                midpoints.append((lo + hi) // 2)
                continue
        # Fallback: single $ amount
        single = re.search(r"\$\s*([0-9]{2,3}(?:,[0-9]{3})+)", text)
        if single:
            v = _parse_dollar(single.group(1))
            if v and 30000 <= v <= 500000:
                midpoints.append(v)
    if not midpoints:
        return None
    s = sorted(midpoints)
    n = len(s)
    return s[n // 2] if n % 2 == 1 else (s[n // 2 - 1] + s[n // 2]) // 2


def analysis_internal_equity(
    db, *, district: str, peers: list[str],
    year: Optional[str] = None,
    **_,
) -> dict:
    school_year = year or _find_school_year(db, district)
    all_d = _all_districts(district, peers)
    footnotes: list[str] = []

    # For each district: top-of-scale teacher pay + admin medians per bucket
    per_district: dict[str, dict] = {}
    for d in all_d:
        sy = school_year if d == district else (
            _find_school_year(db, d, school_year) or _find_school_year(db, d)
        )
        top_teacher = _max_salary_for(db, d, sy)
        postings = _admin_postings_for(db, d)
        bucket_medians: dict[str, Optional[int]] = {}
        for label, _terms in _ADMIN_BUCKETS:
            bucket_medians[label] = _admin_median_salary(postings, label)
        per_district[d] = {
            "top_teacher": top_teacher,
            "admin_medians": bucket_medians,
            "n_postings": len(postings),
        }
        if top_teacher is not None:
            url = _get_source_url(db, d, sy)
            if url:
                footnotes.append(f"{d}: {url}")

    own = per_district.get(district, {})
    own_top = own.get("top_teacher")
    own_admins = own.get("admin_medians", {})

    # Pick principal as the headline ratio (most consistent + comparable)
    principal_med = own_admins.get("Principal") if own_admins else None
    if not own_top or own.get("n_postings", 0) == 0 or principal_med is None:
        return _insufficient(
            "Internal equity",
            f"{district} admin vs top teacher",
            f"{district} has no admin postings in last 12 months OR no top-of-scale teacher pay; "
            f"cannot compute principal/teacher ratio.",
        )

    own_ratio = principal_med / own_top if own_top else None

    # Peer ratios for principal
    peer_ratios: list[float] = []
    for p in peers:
        pd = per_district.get(p, {})
        pt = pd.get("top_teacher")
        pp = (pd.get("admin_medians") or {}).get("Principal")
        if pt and pp:
            peer_ratios.append(pp / pt)
    peer_med_ratio = _median(peer_ratios)

    # Build table
    table: list[list] = [["District", "Top teacher", "Principal (median posted)", "Director", "Asst Principal", "Superintendent", "Principal/Teacher"]]
    for d in all_d:
        pd = per_district[d]
        adm = pd.get("admin_medians", {})
        top = pd.get("top_teacher")
        pp = adm.get("Principal")
        ratio = (pp / top) if (top and pp) else None
        marker = " ★" if d == district else ""
        table.append([
            d + marker,
            _fmt_money(top) if top else "—",
            _fmt_money(pp) if pp else "—",
            _fmt_money(adm.get("Director")) if adm.get("Director") else "—",
            _fmt_money(adm.get("Asst Principal")) if adm.get("Asst Principal") else "—",
            _fmt_money(adm.get("Superintendent")) if adm.get("Superintendent") else "—",
            f"{ratio:.2f}" if ratio is not None else "—",
        ])

    # Chart: principal/teacher ratio per district
    rows = [(d, (per_district[d].get("admin_medians") or {}).get("Principal"),
             per_district[d].get("top_teacher"))
            for d in all_d]
    chart_rows = [(d, (p / t) if (p and t) else None) for d, p, t in rows]
    valid_chart = [(d, r) for d, r in chart_rows if r is not None]
    valid_chart.sort(key=lambda x: -x[1])
    chart_labels = [d for d, _ in valid_chart]
    chart_values = [float(r) for _, r in valid_chart]
    highlight_idx = next((i for i, (d, _) in enumerate(valid_chart) if d == district), None)

    # Defensive format: peer_med_ratio may be None if no peers have
    # comparable admin postings in the last 12 months (common in summer
    # for smaller cohorts). Plain dash beats a TypeError mid-render.
    peer_med_str = f"{peer_med_ratio:.2f}×" if peer_med_ratio is not None else "—"
    peer_n = sum(1 for d, r in chart_rows if r is not None and d != district)
    nar_district = (
        f"Within {district}, principal pay (median of {own.get('n_postings', 0)} posted ranges, last 12 mo) "
        f"is {_fmt_money(principal_med)} vs top-of-scale teacher pay {_fmt_money(own_top)} — "
        f"a {own_ratio:.2f}× ratio. Peer median principal/teacher ratio: {peer_med_str}"
        f"{' (no peer admin postings in window)' if peer_med_ratio is None else f' (n={peer_n})'}. "
        f"Estimated from posted job ranges (CO Equal Pay Act compliance) plus salary_schedules — "
        f"not from CBA admin pay tables."
    )
    nar_union = (
        f"In {district}, posted principal salaries run a median of {_fmt_money(principal_med)} — "
        f"{own_ratio:.2f}× the top of the teacher scale ({_fmt_money(own_top)}). "
        f"Across peers we can compute, the typical ratio is {peer_med_str}"
        f"{' (insufficient peer admin postings in window)' if peer_med_ratio is None else ''}. "
        f"Posted ranges are required by CO law; comparing the spread between admin pay and the "
        f"teacher cap is one structural-equity argument the bargaining team can make."
    )

    footnotes = footnotes or []
    footnotes.append(
        "Admin median estimated from posted job ranges (CO Equal Pay for Equal Work Act); "
        "top-teacher pay from salary_schedules. Not derived from CBA admin pay tables."
    )

    valid_count = sum(1 for d, r in chart_rows if r is not None and d != district)
    audit: dict[str, str] = {
        _fmt_money(principal_med): (
            f"{district} median midpoint of {own.get('n_postings', 0)} posted "
            f"principal salary ranges (last 12 mo)"
        ),
        _fmt_money(own_top): (
            f"{district} top-of-scale teacher salary, year={school_year}"
        ),
        f"{own_ratio:.2f}×": (
            f"{district} {_fmt_money(principal_med)} ÷ {_fmt_money(own_top)}"
        ),
    }
    if peer_med_ratio is not None:
        audit[f"{peer_med_ratio:.2f}×"] = (
            f"Median principal/teacher ratio across {valid_count} peer(s)"
        )

    return {
        "title": "Internal Equity (Admin vs Top Teacher)",
        "subtitle": f"{district} principal/teacher pay ratio vs peers",
        "headline_number": own_ratio,
        "headline_unit": "× principal-to-top-teacher ratio",
        "table": table,
        "chart": {
            "type": "bar",
            "labels": chart_labels,
            "values": chart_values,
            "highlight_index": highlight_idx,
            "y_label": "Principal pay / Top teacher pay",
        },
        "narrative_district": nar_district,
        "narrative_union": nar_union,
        "footnotes": footnotes,
        "audit": audit,
        "data_sufficient": True,
        "insufficient_reason": None,
        "coverage": _coverage(len(peers), valid_count),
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
    "step_compression": analysis_step_compression,
    "internal_equity": analysis_internal_equity,
}


# Analyses that produce a meaningful time-series chart when given a year
# range. Static / fixed-window analyses (lane_premium static comp,
# stipend matrix snapshot, lifetime projection) keep their bar chart at
# year_end and are NOT in this set.
_TIME_SERIES_CAPABLE: set[str] = {
    "peer_comp_at_point",
    "top_of_scale",
    "salary_growth_vs_peers",
    "step_compression",
    "recruiting_curve_ba0",
}


def run_analysis(
    db, *, analysis_id: str, district: str,
    peer_set: str = "denver_metro_large",
    peer_districts: Optional[list[str]] = None,
    sample_exp: int = 5, sample_lane: Union[str, list[str]] = "MA",
    year: Optional[str] = None,
    real_wage: bool = False,
) -> dict:
    """Resolve peers, dispatch to the right analysis function."""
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
        year=year,
        real_wage=real_wage,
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
    elif analysis_id == "step_compression":
        payload["chart"] = _time_series_for_step_value(
            db, district=district, peers=peers,
            school_years=school_years, lane=primary_lane,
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
    sample_exp_start: Optional[int] = None,
    sample_exp_end: Optional[int] = None,
    sample_lane: Union[str, list[str]] = "MA",
    year_start: Optional[str] = None,
    year_end: Optional[str] = None,
    real_wage: bool = False,
) -> list[dict]:
    """Run up to 5 analyses and return one result per id (in input order).

    Range semantics:
      - sample_exp range: pick midpoint; we don't multiply analyses across exp.
      - year range (year_start != year_end): time-series-capable analyses get
        their `chart` replaced with a time_series payload spanning the window.
        Other analyses still run at year_end.

    On a per-analysis exception, the slot becomes {"error": str(exc), ...}
    rather than aborting the batch.
    """
    if len(analysis_ids) > 5:
        raise ValueError("analysis_ids max length is 5")

    # Resolve exp: midpoint of [start, end] if both provided, else fall through
    # to whichever is given, else the analysis-default sample_exp=5 path.
    if sample_exp_start is not None and sample_exp_end is not None:
        sample_exp = (int(sample_exp_start) + int(sample_exp_end)) // 2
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
                year=effective_year, real_wage=real_wage,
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
