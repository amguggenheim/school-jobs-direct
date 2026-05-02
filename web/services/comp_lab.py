"""Comp Lab — 1-page memo analyses for HR teams and union researchers.

Eight named analyses, each producing the same dict shape so the memo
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
                "y_label": str, "series": [...]?},  # series for grouped_bar
      "narrative_district": str,
      "narrative_union": str,
      "footnotes": [str, ...],
      "data_sufficient": bool,
      "insufficient_reason": str|None,
    }

NAMING DRIFT: districts vs salary_rules.district_name disagree on
"School District" vs "SD". We reuse the variant pattern from
web/services/coverage_metric.py — never crash when a peer is missing.
"""
from __future__ import annotations

import logging
from typing import Optional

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
# Analysis registry — drives the dropdown
# ---------------------------------------------------------------------------

ANALYSIS_CATALOG: list[dict] = [
    {
        "id": "peer_comp_at_point",
        "label": "Peer comp at sample point",
        "description": "District's salary at (exp, lane) vs peer set; percentile + dollar gap to median.",
        "params": ["district", "peer_set", "sample_exp", "sample_lane", "year"],
    },
    {
        "id": "cagr_vs_peers",
        "label": "CAGR vs peers",
        "description": "5-year compound annual growth rate at fixed (exp, lane) vs peers.",
        "params": ["district", "peer_set", "sample_exp", "sample_lane"],
    },
    {
        "id": "stipend_gap_matrix",
        "label": "Stipend gap matrix",
        "description": "Stipend types × peer districts. Highlights where district lags.",
        "params": ["district", "peer_set", "year"],
    },
    {
        "id": "recruiting_curve_ba0",
        "label": "Recruiting curve (BA/0)",
        "description": "Entry pay (experience=0, lane=BA) across peer set; ranks district + dollar gap to top.",
        "params": ["district", "peer_set", "year"],
    },
    {
        "id": "top_of_scale",
        "label": "Top of scale",
        "description": "Max salary in each district's schedule; ranks district.",
        "params": ["district", "peer_set", "year"],
    },
    {
        "id": "lane_premium",
        "label": "Lane premium (MA−BA at exp=10)",
        "description": "Reward-for-degree comparison at experience_years=10.",
        "params": ["district", "peer_set", "year"],
    },
    {
        "id": "cola_adjusted",
        "label": "COLA-adjusted pay",
        "description": "Salary / (coli_index/100) at sample point. Raw vs adjusted ranking.",
        "params": ["district", "peer_set", "sample_exp", "sample_lane", "year"],
    },
    {
        "id": "lifetime_ladder",
        "label": "Lifetime earnings ladder",
        "description": "30-year career value starting at (exp_start, lane); 5/10/15/20/25/30-year totals.",
        "params": ["district", "peer_set", "sample_exp", "sample_lane"],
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
) -> Optional[tuple[int, str, str]]:
    """Look up (salary_amount, resolved_district_name, resolved_school_year).

    Tries name variants; case-insensitive lane match. Returns None if no match.
    """
    variants = _name_variants(district_name)
    placeholders = ",".join(["%s"] * len(variants))
    try:
        with db._cursor() as cur:
            params: list = list(variants) + [experience, lane]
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
            return tuple(row) if row else None
    except Exception as exc:
        logger.warning("comp_lab._get_salary_at failed for %s: %s", district_name, exc)
        return None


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


# ---------------------------------------------------------------------------
# Analysis 1 — Peer comp at sample point
# ---------------------------------------------------------------------------

def analysis_peer_comp_at_point(
    db, *, district: str, peers: list[str],
    sample_exp: int = 5, sample_lane: str = "MA",
    year: Optional[str] = None,
) -> dict:
    school_year = year or _find_school_year(db, district)
    if not school_year:
        return _insufficient(
            "Peer comp at sample point",
            f"{district} at exp={sample_exp}, lane={sample_lane}",
            f"No salary_schedules data found for {district}.",
        )

    rows: list[tuple[str, Optional[int]]] = []
    footnotes: list[str] = []
    own_url = _get_source_url(db, district, school_year)
    if own_url:
        footnotes.append(f"{district}: {own_url}")

    own = _get_salary_at(db, district, school_year, sample_exp, sample_lane)
    own_salary = own[0] if own else None
    rows.append((district, own_salary))

    peer_values: list[float] = []
    for p in peers:
        psy = _find_school_year(db, p, school_year) or _find_school_year(db, p)
        hit = _get_salary_at(db, p, psy, sample_exp, sample_lane)
        rows.append((p, hit[0] if hit else None))
        if hit:
            peer_values.append(float(hit[0]))
            url = _get_source_url(db, p, psy)
            if url:
                footnotes.append(f"{p}: {url}")

    if own_salary is None:
        return _insufficient(
            "Peer comp at sample point",
            f"{district} at exp={sample_exp}, lane={sample_lane}",
            f"{district} has no salary at exp={sample_exp}, lane={sample_lane} for {school_year}.",
        )

    pct = _percentile_rank(float(own_salary), peer_values)
    med = _median(peer_values)
    gap = (own_salary - med) if med is not None else None

    table: list[list] = [["District", f"Salary at exp={sample_exp}, {sample_lane}"]]
    sorted_rows = sorted(rows, key=lambda r: (r[1] is None, -(r[1] or 0)))
    labels: list[str] = []
    values: list[float] = []
    highlight_idx = None
    for i, (d, v) in enumerate(sorted_rows):
        marker = " ★" if d == district else ""
        table.append([d + marker, _fmt_money(v) if v is not None else "no data"])
        labels.append(d)
        values.append(float(v) if v is not None else 0.0)
        if d == district:
            highlight_idx = i

    headline = pct
    direction_hr = (
        "above" if (gap is not None and gap > 0)
        else "below" if (gap is not None and gap < 0)
        else "at"
    )

    nar_district = (
        f"At {sample_exp} years of experience on the {sample_lane} lane, "
        f"{district} pays {_fmt_money(own_salary)} — {_fmt_pct(pct)} percentile of "
        f"the {len(peer_values)} peer district(s) with data. The peer median is "
        f"{_fmt_money(med)}, putting {district} {_fmt_money(abs(gap)) if gap is not None else '—'} "
        f"{direction_hr} median. For recruiting at this experience point, the comp position is "
        f"{'competitive' if pct >= 60 else 'soft' if pct >= 40 else 'a clear gap'}."
    )
    nar_union = (
        f"Members at {sample_exp} years and {sample_lane} earn {_fmt_money(own_salary)} in "
        f"{district}. Among the {len(peer_values)} peer district(s) we could compare, "
        f"the median is {_fmt_money(med)} — {district} sits at the {_fmt_pct(pct)} percentile, "
        f"a {_fmt_money(abs(gap)) if gap is not None else '—'} {direction_hr}-median position. "
        f"Closing this gap to median would cost roughly {_fmt_money(abs(gap)) if (gap and gap < 0) else '$0'} "
        f"per teacher per year at this point on the schedule."
    )

    return {
        "title": "Peer Comp at Sample Point",
        "subtitle": f"{district} vs peers — {sample_lane} lane, {sample_exp} years experience ({school_year})",
        "headline_number": pct,
        "headline_unit": "percentile",
        "table": table,
        "chart": {
            "type": "bar",
            "labels": labels,
            "values": values,
            "highlight_index": highlight_idx,
            "y_label": "Salary ($)",
        },
        "narrative_district": nar_district,
        "narrative_union": nar_union,
        "footnotes": footnotes or ["No source URLs available for cited districts."],
        "data_sufficient": True,
        "insufficient_reason": None,
    }


# ---------------------------------------------------------------------------
# Analysis 2 — CAGR vs peers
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


def analysis_cagr_vs_peers(
    db, *, district: str, peers: list[str],
    sample_exp: int = 10, sample_lane: str = "MA",
    year: Optional[str] = None,
) -> dict:
    """N-year CAGR at fixed (exp, lane). 5-year if available, else 3, else fail."""
    own_years = _all_school_years_for(db, district)
    if len(own_years) < 3:
        return _insufficient(
            "CAGR vs peers",
            f"{district} at exp={sample_exp}, {sample_lane}",
            f"insufficient history — only {len(own_years)} year(s) of salary data for {district}.",
        )

    target_window = 5 if len(own_years) >= 6 else 3 if len(own_years) >= 4 else 0
    if target_window == 0:
        return _insufficient(
            "CAGR vs peers",
            f"{district} at exp={sample_exp}, {sample_lane}",
            f"insufficient history — need ≥3 years, got {len(own_years)}.",
        )

    # Pick start_year = own_years[-(target_window+1)], end_year = own_years[-1]
    end_year = own_years[-1]
    start_year = own_years[-(target_window + 1)]

    rows: list[tuple[str, Optional[int], Optional[int], Optional[float]]] = []
    footnotes: list[str] = []

    def _cagr_for(name: str) -> tuple[Optional[int], Optional[int], Optional[float]]:
        s = _get_salary_at(db, name, start_year, sample_exp, sample_lane)
        e = _get_salary_at(db, name, end_year, sample_exp, sample_lane)
        if s and e:
            return s[0], e[0], _cagr(float(s[0]), float(e[0]), target_window)
        return (s[0] if s else None, e[0] if e else None, None)

    s_own, e_own, cagr_own = _cagr_for(district)
    rows.append((district, s_own, e_own, cagr_own))
    own_url = _get_source_url(db, district, end_year)
    if own_url:
        footnotes.append(f"{district}: {own_url}")

    peer_cagrs: list[float] = []
    for p in peers:
        s, e, c = _cagr_for(p)
        rows.append((p, s, e, c))
        if c is not None:
            peer_cagrs.append(c)
            url = _get_source_url(db, p, end_year)
            if url:
                footnotes.append(f"{p}: {url}")

    if cagr_own is None:
        return _insufficient(
            "CAGR vs peers",
            f"{district} at exp={sample_exp}, {sample_lane}",
            f"missing salary at start ({start_year}) or end ({end_year}) for {district}.",
        )

    peer_med = _median(peer_cagrs)

    table: list[list] = [["District", f"{start_year}", f"{end_year}", f"{target_window}-yr CAGR"]]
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

    nar_district = (
        f"Over the past {target_window} years ({start_year} → {end_year}), "
        f"{district} salaries at {sample_exp} years/{sample_lane} grew at {_fmt_pct(cagr_own)} CAGR. "
        f"Peer median is {_fmt_pct(peer_med)} CAGR. "
        f"That puts the district's recent compensation growth "
        f"{'ahead of' if (peer_med is not None and cagr_own > peer_med) else 'behind' if peer_med is not None else 'in line with'} "
        f"the peer cohort."
    )
    nar_union = (
        f"Member salaries at {sample_exp} years and {sample_lane} grew {_fmt_pct(cagr_own)} per year "
        f"compounded over {target_window} years — peers grew {_fmt_pct(peer_med)}. "
        f"{'The district has been keeping pace.' if (peer_med is not None and cagr_own >= peer_med) else 'The growth gap relative to peers is real and accumulating year over year.'}"
    )

    return {
        "title": f"{target_window}-Year CAGR vs Peers",
        "subtitle": f"{district} — {sample_lane} lane, {sample_exp} years experience ({start_year} → {end_year})",
        "headline_number": cagr_own,
        "headline_unit": "% CAGR",
        "table": table,
        "chart": {
            "type": "bar",
            "labels": labels,
            "values": values,
            "highlight_index": highlight_idx,
            "y_label": f"{target_window}-yr CAGR (%)",
        },
        "narrative_district": nar_district,
        "narrative_union": nar_union,
        "footnotes": footnotes or [f"Window: {start_year} → {end_year}, {target_window}-year CAGR."],
        "data_sufficient": True,
        "insufficient_reason": None,
    }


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

    # Build header + rows
    header = ["District"] + [label for _, label in _STIPEND_KEYS]
    table: list[list] = [header]
    own = stipends_map.get(district, {})

    # Count gaps where own is missing but at least one peer has it
    gap_count = 0
    behind_keys: list[str] = []
    for key, label in _STIPEND_KEYS:
        own_n = _stipend_numeric(own, key)
        peer_ns = [_stipend_numeric(stipends_map[p], key) for p in peers]
        peer_ns = [v for v in peer_ns if v is not None]
        peer_max = max(peer_ns) if peer_ns else None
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

    nar_district = (
        f"{district} lags peers on {gap_count} of {len(_STIPEND_KEYS)} stipend categories "
        f"({', '.join(behind_keys) if behind_keys else 'none'}). "
        f"For competitive recruiting in hard-to-fill areas, consider matching peer-best stipend "
        f"levels for the categories where the district trails."
    )
    nar_union = (
        f"Across {len(_STIPEND_KEYS)} core stipend categories, members in {district} are missing or "
        f"under-paid on {gap_count}: {', '.join(behind_keys) if behind_keys else 'none'}. "
        f"Each category represents potential recurring compensation peers already pay — these are "
        f"concrete asks for the bargaining table."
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
        "data_sufficient": True,
        "insufficient_reason": None,
    }


# ---------------------------------------------------------------------------
# Analysis 4 — Recruiting curve (BA/0)
# ---------------------------------------------------------------------------

def analysis_recruiting_curve_ba0(
    db, *, district: str, peers: list[str],
    year: Optional[str] = None,
    **_,
) -> dict:
    school_year = year or _find_school_year(db, district)
    all_d = _all_districts(district, peers)
    rows: list[tuple[str, Optional[int]]] = []
    footnotes: list[str] = []

    for d in all_d:
        sy = school_year if d == district else (
            _find_school_year(db, d, school_year) or _find_school_year(db, d)
        )
        hit = _get_salary_at(db, d, sy, 0, "BA")
        rows.append((d, hit[0] if hit else None))
        if hit:
            url = _get_source_url(db, d, sy)
            if url:
                footnotes.append(f"{d}: {url}")

    own = next((v for n, v in rows if n == district), None)
    if own is None:
        return _insufficient(
            "Recruiting curve (BA/0)",
            f"{district} entry pay",
            f"{district} has no BA/exp=0 entry on its schedule for {school_year}.",
        )

    valid = [(d, v) for d, v in rows if v is not None]
    valid_sorted = sorted(valid, key=lambda r: -r[1])
    rank = next((i + 1 for i, (d, _v) in enumerate(valid_sorted) if d == district), None)
    top_name, top_val = valid_sorted[0]
    gap_to_top = top_val - own

    table: list[list] = [["Rank", "District", "BA, Year 0 entry pay"]]
    labels: list[str] = []
    values: list[float] = []
    highlight_idx = None
    for i, (d, v) in enumerate(valid_sorted):
        marker = " ★" if d == district else ""
        table.append([str(i + 1), d + marker, _fmt_money(v)])
        labels.append(d)
        values.append(float(v))
        if d == district:
            highlight_idx = i
    for d, v in [(d, v) for d, v in rows if v is None]:
        table.append(["—", d, "no data"])

    nar_district = (
        f"Entry pay (BA, year 0) at {district}: {_fmt_money(own)}. "
        f"That ranks #{rank} of {len(valid)} in the peer cohort. The top of the cohort is "
        f"{top_name} at {_fmt_money(top_val)} — a {_fmt_money(gap_to_top)} gap. "
        f"{'No gap to top — district is the recruiting leader.' if gap_to_top == 0 else 'Closing this entry-pay gap is the highest-leverage move for new-teacher recruiting.'}"
    )
    nar_union = (
        f"New teachers at {district} start at {_fmt_money(own)} on the BA scale — "
        f"#{rank} of {len(valid)} peer districts. The top of the cohort, {top_name}, "
        f"starts new hires at {_fmt_money(top_val)}, a {_fmt_money(gap_to_top)} difference. "
        f"This is the number prospective members compare when choosing where to start their career."
    )

    return {
        "title": "Recruiting Curve (BA / Year 0)",
        "subtitle": f"{district} entry pay vs peers ({school_year})",
        "headline_number": own,
        "headline_unit": "$ entry pay",
        "table": table,
        "chart": {
            "type": "bar",
            "labels": labels,
            "values": values,
            "highlight_index": highlight_idx,
            "y_label": "Entry pay ($)",
        },
        "narrative_district": nar_district,
        "narrative_union": nar_union,
        "footnotes": footnotes or ["Source URLs unavailable for cited districts."],
        "data_sufficient": True,
        "insufficient_reason": None,
    }


# ---------------------------------------------------------------------------
# Analysis 5 — Top of scale
# ---------------------------------------------------------------------------

def _max_salary_for(db, district_name: str, school_year: Optional[str]) -> Optional[int]:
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
                f"""SELECT MAX(salary_amount) FROM salary_schedules
                      WHERE district_name IN ({placeholders}){sy_clause}""",
                tuple(params),
            )
            row = cur.fetchone()
            return int(row[0]) if (row and row[0] is not None) else None
    except Exception:
        return None


def analysis_top_of_scale(
    db, *, district: str, peers: list[str],
    year: Optional[str] = None,
    **_,
) -> dict:
    school_year = year or _find_school_year(db, district)
    all_d = _all_districts(district, peers)
    rows: list[tuple[str, Optional[int]]] = []
    footnotes: list[str] = []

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

    return {
        "title": "Top of Scale",
        "subtitle": f"{district} max salary vs peers ({school_year})",
        "headline_number": own,
        "headline_unit": "$ max",
        "table": table,
        "chart": {
            "type": "bar",
            "labels": labels,
            "values": values,
            "highlight_index": highlight_idx,
            "y_label": "Max salary ($)",
        },
        "narrative_district": nar_district,
        "narrative_union": nar_union,
        "footnotes": footnotes or ["Source URLs unavailable for cited districts."],
        "data_sufficient": True,
        "insufficient_reason": None,
    }


# ---------------------------------------------------------------------------
# Analysis 6 — Lane premium (MA - BA at exp=10)
# ---------------------------------------------------------------------------

def analysis_lane_premium(
    db, *, district: str, peers: list[str],
    year: Optional[str] = None,
    **_,
) -> dict:
    school_year = year or _find_school_year(db, district)
    all_d = _all_districts(district, peers)
    rows: list[tuple[str, Optional[int], Optional[int], Optional[int]]] = []
    footnotes: list[str] = []

    for d in all_d:
        sy = school_year if d == district else (
            _find_school_year(db, d, school_year) or _find_school_year(db, d)
        )
        ba = _get_salary_at(db, d, sy, 10, "BA")
        ma = _get_salary_at(db, d, sy, 10, "MA")
        ba_v = ba[0] if ba else None
        ma_v = ma[0] if ma else None
        prem = (ma_v - ba_v) if (ba_v is not None and ma_v is not None) else None
        rows.append((d, ba_v, ma_v, prem))
        if ba_v or ma_v:
            url = _get_source_url(db, d, sy)
            if url:
                footnotes.append(f"{d}: {url}")

    own = next((p for n, _, _, p in rows if n == district), None)
    if own is None:
        return _insufficient(
            "Lane premium",
            f"{district} MA-BA at exp=10",
            f"{district} missing BA or MA at experience=10 for {school_year}.",
        )

    valid_prems = [p for _, _, _, p in rows if p is not None]
    peer_med = _median([p for d, _, _, p in rows if p is not None and d != district])

    table: list[list] = [["District", "BA exp=10", "MA exp=10", "Lane premium"]]
    sorted_rows = sorted(rows, key=lambda r: (r[3] is None, -(r[3] or 0)))
    labels, values, highlight_idx = [], [], None
    for i, (d, ba_v, ma_v, prem) in enumerate(sorted_rows):
        marker = " ★" if d == district else ""
        table.append([
            d + marker, _fmt_money(ba_v), _fmt_money(ma_v),
            _fmt_money(prem) if prem is not None else "—",
        ])
        labels.append(d)
        values.append(float(prem) if prem is not None else 0.0)
        if d == district:
            highlight_idx = i

    nar_district = (
        f"At {district}, the MA premium over BA at experience=10 is {_fmt_money(own)} per year. "
        f"Peer median premium is {_fmt_money(peer_med)}. "
        f"This is the recurring incentive teachers see for completing a master's — "
        f"an under-market premium pushes them to peer districts for the same degree investment."
    )
    nar_union = (
        f"Members who earned a master's see a {_fmt_money(own)}/year premium at experience=10 in "
        f"{district}, vs. a {_fmt_money(peer_med)} peer median. "
        f"This is where the district says with its wallet how much it values continued education — "
        f"and where the bargaining team can point to a defensible peer benchmark."
    )

    return {
        "title": "Lane Premium (MA − BA at exp=10)",
        "subtitle": f"{district} reward-for-degree vs peers ({school_year})",
        "headline_number": own,
        "headline_unit": "$ MA premium",
        "table": table,
        "chart": {
            "type": "bar",
            "labels": labels,
            "values": values,
            "highlight_index": highlight_idx,
            "y_label": "MA - BA at exp=10 ($)",
        },
        "narrative_district": nar_district,
        "narrative_union": nar_union,
        "footnotes": footnotes or ["Source URLs unavailable for cited districts."],
        "data_sufficient": True,
        "insufficient_reason": None,
    }


# ---------------------------------------------------------------------------
# Analysis 7 — COLA-adjusted pay
# ---------------------------------------------------------------------------

def analysis_cola_adjusted(
    db, *, district: str, peers: list[str],
    sample_exp: int = 10, sample_lane: str = "MA",
    year: Optional[str] = None,
) -> dict:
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
        hit = _get_salary_at(db, d, sy, sample_exp, sample_lane)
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
            f"{district} has no salary at exp={sample_exp}/{sample_lane} for {school_year}.",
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
        f"Raw salary for {district} at exp={sample_exp}/{sample_lane}: {_fmt_money(own_raw)} (raw rank #{raw_rank}). "
        f"After adjusting for cost of living (COLI={next((c for n,_,c,__ in rows if n==district), 100)}), "
        f"effective pay = {_fmt_money(own_adj)} (adj. rank #{adj_rank}). "
        f"{'The ranking flipped — what looks competitive nominally may be less so on a real-cost basis.' if flip else 'Cost-adjusted ranking matches raw ranking — no rank flip.'}"
    )
    nar_union = (
        f"In dollars, members at {district} earn {_fmt_money(own_raw)} (#{raw_rank}). "
        f"Adjusted for what those dollars buy locally, take-home equivalence is {_fmt_money(own_adj)} "
        f"(#{adj_rank}). "
        f"{'Members in lower-COLI peers may take home more in real terms — a leverage point in negotiations.' if flip else 'COLI adjustment doesn’t change the relative position vs peers.'}"
    )

    return {
        "title": "COLA-Adjusted Pay",
        "subtitle": f"{district} at exp={sample_exp}/{sample_lane} ({school_year}) — raw vs cost-of-living adjusted",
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
        "data_sufficient": True,
        "insufficient_reason": None,
    }


# ---------------------------------------------------------------------------
# Analysis 8 — Lifetime earnings ladder
# ---------------------------------------------------------------------------

def _project_lifetime(
    db, district_name: str, school_year: Optional[str],
    exp_start: int, lane: str,
) -> Optional[list[int]]:
    """Project per-year salaries for 30 years. Mirrors the public
    /api/calculate-lifetime-earnings logic so memo numbers match the
    salary calculator: applies max_entry_experience cap, the
    experience_to_step band conversion (BVSD pattern), and stipends.

    Returns a list of length 30, or None if no schedule available.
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

            # Now schedule rows for that lane + the resolved school_year.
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

    yearly: list[int] = []
    for n in range(30):
        e = exp_start + n
        # Cap experience at max_entry_experience (mirrors calc_salary).
        if max_exp_rule:
            e = min(e, int(max_exp_rule))
        # Band-convert (BVSD-style: years → step number).
        e = apply_experience_to_step(e, extra_rules)
        # Step lookup with clamp at top.
        if e in schedule:
            base = schedule[e]
        elif e > max_step:
            base = schedule[max_step]
        else:
            below = [k for k in schedule if k <= e]
            base = schedule[max(below)] if below else schedule[min(schedule.keys())]
        yearly.append(int(base))
    return yearly


def analysis_lifetime_ladder(
    db, *, district: str, peers: list[str],
    sample_exp: int = 0, sample_lane: str = "BA",
    year: Optional[str] = None,
) -> dict:
    school_year = year or _find_school_year(db, district)
    all_d = _all_districts(district, peers)
    projections: dict[str, list[int]] = {}
    footnotes: list[str] = []

    for d in all_d:
        sy = school_year if d == district else (
            _find_school_year(db, d, school_year) or _find_school_year(db, d)
        )
        proj = _project_lifetime(db, d, sy, sample_exp, sample_lane)
        if proj:
            projections[d] = proj
            url = _get_source_url(db, d, sy)
            if url:
                footnotes.append(f"{d}: {url}")

    if district not in projections:
        return _insufficient(
            "Lifetime ladder",
            f"{district} 30-yr lifetime",
            f"{district} has no schedule for lane {sample_lane} starting at exp={sample_exp} ({school_year}).",
        )

    milestones = [5, 10, 15, 20, 25, 30]
    table: list[list] = [["District"] + [f"{m}-yr cumulative" for m in milestones]]
    cumulative_at_30: list[tuple[str, int]] = []
    for d, proj in projections.items():
        cumsum: list[int] = []
        running = 0
        for v in proj:
            running += v
            cumsum.append(running)
        row: list = [d + (" ★" if d == district else "")]
        for m in milestones:
            row.append(_fmt_money(cumsum[m - 1]) if m - 1 < len(cumsum) else "—")
        table.append(row)
        cumulative_at_30.append((d, cumsum[-1]))

    cumulative_at_30.sort(key=lambda r: -r[1])
    own_30 = dict(cumulative_at_30).get(district, 0)
    rank = next((i + 1 for i, (d, _) in enumerate(cumulative_at_30) if d == district), None)
    top_name, top_val = cumulative_at_30[0]
    gap_to_top = top_val - own_30

    labels = [d for d, _ in cumulative_at_30]
    values = [float(v) for _, v in cumulative_at_30]
    highlight_idx = next((i for i, (d, _) in enumerate(cumulative_at_30) if d == district), None)

    nar_district = (
        f"Starting at exp={sample_exp}/{sample_lane}, a 30-year career at {district} totals "
        f"{_fmt_money(own_30)}. Among the {len(projections)} peers with comparable schedules, "
        f"{district} ranks #{rank}. Cohort leader: {top_name} at {_fmt_money(top_val)} "
        f"({_fmt_money(gap_to_top)} more over a career)."
    )
    nar_union = (
        f"A teacher who joins {district} at exp={sample_exp}/{sample_lane} and stays for "
        f"30 years earns {_fmt_money(own_30)} cumulatively under the current schedule. "
        f"At {top_name}, that career total would be {_fmt_money(top_val)} — "
        f"{_fmt_money(gap_to_top)} more lifetime earnings for the same work."
    )

    return {
        "title": "Lifetime Earnings Ladder",
        "subtitle": f"30-year career value, starting at exp={sample_exp}/{sample_lane} ({school_year})",
        "headline_number": own_30,
        "headline_unit": "$ 30-yr lifetime",
        "table": table,
        "chart": {
            "type": "bar",
            "labels": labels,
            "values": values,
            "highlight_index": highlight_idx,
            "y_label": "30-year cumulative ($)",
        },
        "narrative_district": nar_district,
        "narrative_union": nar_union,
        "footnotes": footnotes or [
            "Lifetime projection assumes step progression on the current schedule with top-step clamp; "
            "no COLA assumption added (current-year dollars).",
        ],
        "data_sufficient": True,
        "insufficient_reason": None,
    }


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------

ANALYSIS_RUNNERS = {
    "peer_comp_at_point": analysis_peer_comp_at_point,
    "cagr_vs_peers": analysis_cagr_vs_peers,
    "stipend_gap_matrix": analysis_stipend_gap_matrix,
    "recruiting_curve_ba0": analysis_recruiting_curve_ba0,
    "top_of_scale": analysis_top_of_scale,
    "lane_premium": analysis_lane_premium,
    "cola_adjusted": analysis_cola_adjusted,
    "lifetime_ladder": analysis_lifetime_ladder,
}


def run_analysis(
    db, *, analysis_id: str, district: str,
    peer_set: str = "denver_metro_large",
    peer_districts: Optional[list[str]] = None,
    sample_exp: int = 5, sample_lane: str = "MA",
    year: Optional[str] = None,
) -> dict:
    """Resolve peers, dispatch to the right analysis function."""
    runner = ANALYSIS_RUNNERS.get(analysis_id)
    if not runner:
        raise ValueError(f"Unknown analysis_id: {analysis_id!r}")
    peers = _resolve_peer_districts(peer_set, peer_districts)
    # Drop self from peers list — the runner adds it back as the focal district.
    # Use name-variant set comparison so "Cherry Creek Schools" matches
    # "Cherry Creek School District" — naive `!=` would let the focal slip
    # back in under a different alias and double-count in the median.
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
    )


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
        "data_sufficient": False,
        "insufficient_reason": reason,
    }
