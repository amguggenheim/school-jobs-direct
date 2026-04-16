"""Salary calculator API routes.

Extracted from web/app.py — no logic changes, just moved to its own module.

Endpoints:
  GET  /api/salary-rules/{district}
  POST /api/calculate-salary
  POST /api/salary-roi
  POST /api/calculate-lifetime-earnings
  GET  /api/salary-compare
"""
from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, field_validator
from starlette.concurrency import run_in_threadpool

from storage.postgres_db import _parse_lane
from utils.salary_utils import apply_experience_to_step as _apply_experience_to_step
from utils.tripwires import fire as tripwire_fire
from web.services.salary_validator import (
    validate_experience_years,
    validate_salary_calculation_result,
    SalaryValidationError,
)

logger = logging.getLogger("school_jobs_direct")

router = APIRouter()


def _check_not_empty(v: str) -> str:
    if not v or not v.strip():
        raise ValueError("must not be empty")
    return v.strip()


class SalaryCalcRequest(BaseModel):
    district: str
    experience: int = 0
    lane: str
    credits: Optional[int] = None
    nbct: bool = False
    bilingual: bool = False
    sped: bool = False
    hard_to_fill: bool = False

    @field_validator("district", "lane")
    @classmethod
    def not_empty(cls, v):
        return _check_not_empty(v)


class SalaryRoiRequest(BaseModel):
    district: str
    current_lane: str = "BA"
    target_lane: str = "MA"
    current_step: int = 0
    years_left: int = 20
    degree_cost: float = 35000
    cola_rate: float = 0.025

    @field_validator("district")
    @classmethod
    def not_empty(cls, v):
        return _check_not_empty(v)

    @field_validator("years_left")
    @classmethod
    def years_range(cls, v):
        if v < 1 or v > 50:
            raise ValueError("must be 1–50")
        return v


class LifetimeEarningsRequest(BaseModel):
    district: str
    experience: int = 0
    lane: str
    credits: Optional[int] = None
    years_remaining: int = 20
    nbct: bool = False
    bilingual: bool = False
    sped: bool = False
    hard_to_fill: bool = False

    @field_validator("district", "lane")
    @classmethod
    def not_empty(cls, v):
        return _check_not_empty(v)

# ---------------------------------------------------------------------------
# Shared constants — also importable by app.py (salary wizard, etc.)
# ---------------------------------------------------------------------------

def current_calendar_year() -> int:
    """Return the current calendar year. Centralized to avoid hardcoded years."""
    from datetime import date
    return date.today().year


def current_school_year() -> str:
    """Return the current school year string, e.g. '2025-2026'.

    Uses August 1 as the rollover date: before Aug 1 we're still in the
    previous school year (e.g. Jan 2026 → '2025-2026'), on/after Aug 1 we
    roll to the next (e.g. Sep 2026 → '2026-2027').
    """
    from datetime import date
    today = date.today()
    start_year = today.year if today.month >= 8 else today.year - 1
    return f"{start_year}-{start_year + 1}"



# Kept as module-level export for backward compat — but callers should
# prefer current_school_year() for long-running processes.
CURRENT_SCHOOL_YEAR = current_school_year()

# Performance-based districts (e.g. Falcon D49) use non-standard education lane names.
# This map converts any standard lane selector to the nearest performance lane name.
_PERF_LANE_MAP: dict[str, str] = {
    "BA": "Non-Masters", "BA+12": "Non-Masters", "BA+15": "Non-Masters",
    "BA+20": "Non-Masters", "BA+24": "Non-Masters", "BA+30": "Non-Masters",
    "BA+40": "Non-Masters", "BA+45": "Non-Masters",
    "MA": "Masters", "MA+12": "Masters", "MA+15": "Masters",
    "MA+18": "Masters", "MA+24": "Masters", "MA+30": "Masters",
    "MA+36": "Masters", "MA+45": "Masters", "MA+48": "Masters",
    "MA+50": "Masters", "MA+54": "Masters", "MA+60": "Masters",
    "MA+75": "Masters", "MA+90": "Masters", "PhD": "Masters",
}

# ---------------------------------------------------------------------------
# Database reference — resolved lazily from web.app.db so that test patches
# on web.app.db are automatically visible to the salary router.
# ---------------------------------------------------------------------------

def _get_db():
    """Return the db instance from web.app. Late import avoids circular imports."""
    import web.app as _app
    return _app.db


def init_db(db_instance):
    """No-op kept for API compatibility. DB is resolved lazily from web.app.db."""
    pass


# ---------------------------------------------------------------------------
# GET /api/salary-rules/{district}
# ---------------------------------------------------------------------------

@router.get("/api/salary-rules/{district}")
async def get_salary_rules(district: str):
    """Get salary rules for a specific district."""
    try:
        with _get_db()._cursor() as cur:
            cur.execute(
                "SELECT max_entry_experience, lane_definitions, stipends, school_year FROM salary_rules WHERE district_name = %s",
                (district,)
            )
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="District not found")

            return {
                "max_entry_experience": row[0],
                "lane_definitions": row[1] or {},
                "stipends": row[2] or {},
                "school_year": row[3]
            }
    except Exception as e:
        logger.error(f"Failed to get salary rules: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


# ---------------------------------------------------------------------------
# Lane fallback chain — shared constant
# ---------------------------------------------------------------------------

_LANE_FALLBACKS: dict[str, list[str]] = {
    "PhD": ["EdD", "MA+90", "MA+60", "MA+45", "MA+30", "MA+15", "MA"],
    "EdD": ["PhD", "MA+90", "MA+60", "MA+45", "MA+30", "MA+15", "MA"],
    "MA+90": ["MA+60", "MA+45", "MA+30", "MA+15", "MA"],
    "MA+60": ["MA+45", "MA+30", "MA+15", "MA"],
    "MA+45": ["MA+30", "MA+15", "MA"],
    "MA+30": ["MA+15", "MA"],
    "MA+15": ["MA"],
    "BA+90": ["BA+60", "BA+45", "BA+30", "BA+15", "BA"],
    "BA+60": ["BA+45", "BA+30", "BA+15", "BA"],
    "BA+45": ["BA+30", "BA+15", "BA"],
    "BA+30": ["BA+15", "BA"],
    "BA+15": ["BA"],
}

_STIPEND_LABELS: dict[str, str] = {
    "nbct": "NBCT Certification",
    "phd": "PhD/Doctoral Stipend",
    "doctorate": "Doctoral Stipend",
    "edd": "EdD Stipend",
    "bilingual": "Bilingual Stipend",
    "hard_to_fill": "Hard-to-Fill Stipend",
    "national_board": "National Board Stipend",
    "sped": "Special Education Stipend",
    "special_ed": "Special Education Stipend",
    "special_education": "Special Education Stipend",
}


# ---------------------------------------------------------------------------
# Pure helpers extracted from calculate_salary
# ---------------------------------------------------------------------------

def _resolve_salary_lane(cur, db, district: str, school_year: str,
                         credited_exp: int, lane: str):
    """Try lane lookup with floor-match, fallback chain, and perf-lane mapping.

    Returns (salary_amount, resolved_lane) or raises HTTPException(404).
    """
    _SALARY_SQL = (
        "SELECT salary_amount FROM salary_schedules "
        "WHERE district_name = %s AND school_year = %s "
        "AND experience_years = %s AND LOWER(education_lane) = LOWER(%s)"
    )

    # 1. Try requested lane directly
    cur.execute(_SALARY_SQL, (district, school_year, credited_exp, lane))
    row = cur.fetchone()
    if row:
        return row[0], lane

    # 2. Floor-match for non-standard lanes (e.g. Englewood BA+20)
    base_deg, parsed_credits = _parse_lane(lane)
    if parsed_credits is not None:
        matched = db.resolve_floor_match_lane(district, school_year, base_deg, parsed_credits)
        if matched:
            cur.execute(_SALARY_SQL, (district, school_year, credited_exp, matched))
            row = cur.fetchone()
            if row:
                return row[0], matched

    # 3. Standard fallback chain
    if lane in _LANE_FALLBACKS:
        for fallback_lane in _LANE_FALLBACKS[lane]:
            cur.execute(_SALARY_SQL, (district, school_year, credited_exp, fallback_lane))
            row = cur.fetchone()
            if row:
                return row[0], fallback_lane

    # 4. Performance-schedule mapping (e.g. Falcon D49)
    perf_lane = _PERF_LANE_MAP.get(lane)
    if perf_lane:
        cur.execute(_SALARY_SQL, (district, school_year, credited_exp, perf_lane))
        row = cur.fetchone()
        if row:
            return row[0], perf_lane

    raise HTTPException(status_code=404, detail="Salary data not available for this combination")


def _apply_stipends(base_salary: int, stipends: dict, *,
                    lane: str, attempted_lane: str,
                    nbct: bool, bilingual: bool, sped: bool,
                    hard_to_fill: bool):
    """Calculate stipends and sign-on bonuses from the rules stipends dict.

    Returns (total_salary, applied_stipends_list, signon_bonuses_list).
    """
    total_salary = base_salary
    applied = []
    is_phd = lane == "PhD" or attempted_lane == "PhD"

    if nbct and "nbct" in stipends:
        amt = int(stipends["nbct"])
        total_salary += amt
        applied.append({"name": "NBCT District Bonus", "amount": amt})
    if nbct and "nbct_pct" in stipends:
        pct = float(stipends["nbct_pct"])
        amt = int(base_salary * pct / 100)
        total_salary += amt
        applied.append({"name": f"NBCT District Bonus ({pct:.0f}% of base)", "amount": amt})

    if is_phd:
        for phd_key in ("phd", "doctorate", "edd"):
            if phd_key in stipends:
                amt = int(stipends[phd_key])
                total_salary += amt
                applied.append({"name": _STIPEND_LABELS.get(phd_key, phd_key.upper()), "amount": amt})
                break

    if bilingual and "bilingual" in stipends:
        amt = int(stipends["bilingual"])
        total_salary += amt
        applied.append({"name": "Bilingual Stipend", "amount": amt})
    if bilingual and "bilingual_pct" in stipends:
        pct = float(stipends["bilingual_pct"])
        amt = int(base_salary * pct / 100)
        total_salary += amt
        applied.append({"name": f"Bilingual Differential ({pct:.0f}% of base)", "amount": amt})

    if sped:
        for sped_key in ("sped", "special_ed", "special_education"):
            if sped_key in stipends:
                amt = int(stipends[sped_key])
                total_salary += amt
                applied.append({"name": "Special Education Stipend", "amount": amt})
                break

    if sped:
        for pct_key in ("sped_pct", "special_ed_pct"):
            if pct_key in stipends:
                pct = float(stipends[pct_key])
                amt = int(base_salary * pct / 100)
                total_salary += amt
                applied.append({"name": f"SpEd Differential ({pct:.0f}% of base)", "amount": amt})
                break

    if hard_to_fill and "hard_to_fill" in stipends:
        amt = int(stipends["hard_to_fill"])
        total_salary += amt
        applied.append({"name": "Hard-to-Fill Stipend", "amount": amt})
    if hard_to_fill and "hard_to_fill_pct" in stipends:
        pct = float(stipends["hard_to_fill_pct"])
        amt = int(base_salary * pct / 100)
        total_salary += amt
        applied.append({"name": f"Hard-to-Fill Differential ({pct:.0f}% of base)", "amount": amt})

    signon = []
    if "hiring_bonus" in stipends and int(stipends.get("hiring_bonus") or 0) > 0:
        signon.append({"name": "New Teacher Hiring Bonus", "amount": int(stipends["hiring_bonus"])})
    for condition, keys, label in [
        (sped, ("sped_signon", "special_ed_signon"), "SpEd Sign-On Bonus"),
        (bilingual, ("bilingual_signon",), "Bilingual Sign-On Bonus"),
        (nbct, ("nbct_signon",), "NBCT Sign-On Bonus"),
        (hard_to_fill, ("hard_to_fill_signon", "htf_signon"), "Hard-to-Fill Sign-On Bonus"),
        (is_phd, ("phd_signon",), "PhD Sign-On Bonus"),
    ]:
        if condition:
            for k in keys:
                if k in stipends:
                    signon.append({"name": label, "amount": int(stipends[k])})
                    break

    return total_salary, applied, signon


def _build_salary_notes(district: str, lane: str, attempted_lane: str,
                        experience: int, years_credited: int,
                        max_exp) -> str:
    """Assemble the user-facing notes string."""
    notes = ""
    if experience > years_credited:
        notes = (f"Experience capped at {max_exp} years for new hires. "
                 f"Your {experience} years of experience will be credited as {years_credited} years.")

    if attempted_lane != lane:
        lane_note = f" This district's highest education lane is {attempted_lane}."
        notes = notes + lane_note if notes else lane_note.strip()

    if district == "Cherry Creek School District":
        ccsd_note = (" If you are in a hard-to-hire position, you may be granted "
                     "additional years of experience beyond the standard cap.")
        notes = notes + ccsd_note if notes else ccsd_note.strip()

    return notes


# ---------------------------------------------------------------------------
# POST /api/calculate-salary
# ---------------------------------------------------------------------------

@router.post("/api/calculate-salary")
def calculate_salary(body: SalaryCalcRequest):
    """Calculate salary based on user inputs."""
    district = body.district
    experience = body.experience
    lane = body.lane
    credits = body.credits
    nbct = body.nbct
    bilingual = body.bilingual
    sped = body.sped
    hard_to_fill = body.hard_to_fill

    try:
        validate_experience_years(experience)
    except SalaryValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))

    try:
        db = _get_db()
        with db._cursor() as cur:
            # Fetch rules for current school year
            cur.execute(
                "SELECT max_entry_experience, stipends, school_year, extra_rules FROM salary_rules "
                "WHERE district_name = %s AND school_year = %s AND COALESCE(status, 'active') = 'active'",
                (district, current_school_year())
            )
            rules = cur.fetchone()
            if rules:
                max_exp, stipends_json, school_year, extra_rules_json = rules
                stipends = stipends_json or {}
                extra_rules = extra_rules_json or {}
            else:
                cur.execute(
                    "SELECT school_year FROM salary_schedules WHERE district_name = %s "
                    "ORDER BY (school_year = %s) DESC, school_year DESC LIMIT 1",
                    (district, current_school_year()),
                )
                sched_row = cur.fetchone()
                if not sched_row:
                    raise HTTPException(status_code=404, detail="District salary data not found")
                school_year = sched_row[0]
                max_exp = None
                stipends = {}
                extra_rules = {}

            # Apply experience cap
            htf_max = extra_rules.get("hard_to_fill_max_experience") if hard_to_fill else None
            if isinstance(htf_max, dict):
                htf_max = htf_max.get("v")
            effective_max = htf_max if (htf_max is not None and isinstance(htf_max, (int, float))) else max_exp
            credited_exp = min(experience, effective_max) if effective_max else experience
            years_credited = credited_exp  # snapshot before step conversion
            credited_exp = _apply_experience_to_step(credited_exp, extra_rules)

            # Floor-match lane from exact graduate credits
            if credits is not None:
                base_deg, _ = _parse_lane(lane)
                matched_lane = db.resolve_floor_match_lane(district, school_year, base_deg, credits)
                if matched_lane:
                    lane = matched_lane

            # Resolve salary lane (with fallback chain)
            base_salary, attempted_lane = _resolve_salary_lane(
                cur, db, district, school_year, credited_exp, lane
            )

            # Calculate stipends
            total_salary, applied_stipends, signon_bonuses = _apply_stipends(
                base_salary, stipends,
                lane=lane, attempted_lane=attempted_lane,
                nbct=nbct, bilingual=bilingual, sped=sped, hard_to_fill=hard_to_fill,
            )

            # For no-CBA districts, get the max salary in this lane
            max_salary_in_lane = None
            if extra_rules.get("no_cba"):
                cur.execute(
                    "SELECT MAX(salary_amount) FROM salary_schedules WHERE district_name = %s AND school_year = %s AND LOWER(education_lane) = LOWER(%s)",
                    (district, school_year, attempted_lane),
                )
                max_row = cur.fetchone()
                if max_row and max_row[0]:
                    max_salary_in_lane = max_row[0]

            # Build notes — use effective_max (which includes HTF override) not max_exp
            notes = _build_salary_notes(
                district, lane, attempted_lane, experience, years_credited, effective_max
            )

            # Fetch cost-of-living index for this district
            coli_county = ""
            coli_index = 100
            try:
                cur.execute(
                    "SELECT county, coli_index FROM districts WHERE name = %s",
                    (district,),
                )
                coli_row = cur.fetchone()
                if coli_row:
                    coli_county = coli_row[0] or ""
                    coli_index = coli_row[1] or 100
            except Exception:
                pass  # column may not exist yet
            adjusted_salary = round(total_salary * (100 / coli_index)) if coli_index else total_salary

            result = {
                "district": district,
                "school_year": school_year,
                "base_salary": base_salary,
                "credited_experience": years_credited,
                "lane": attempted_lane,
                "stipends": applied_stipends,
                "total_salary": total_salary,
                "signon_bonuses": signon_bonuses,
                "longevity_notes": extra_rules.get("longevity_notes") or "",
                "longevity_bonuses": extra_rules.get("longevity_bonuses") or [],
                "further_incentives_notes": extra_rules.get("further_incentives_notes") or "",
                "notes": notes,
                "coli_index": coli_index,
                "coli_county": coli_county,
                "adjusted_salary": adjusted_salary,
                "no_cba": bool(extra_rules.get("no_cba", False)),
                "max_salary_in_lane": max_salary_in_lane,
            }

            try:
                validate_salary_calculation_result(result)
            except SalaryValidationError as e:
                logger.error(f"Salary validation failed: {e}")
                tripwire_fire(
                    f"salary_validation_{result.get('district','?')}",
                    f"Salary calculation failed validation for {result.get('district')}: {e}",
                    min_interval_s=3600,
                )
                raise HTTPException(status_code=500, detail="Data integrity error")

            return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to calculate salary: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


# ---------------------------------------------------------------------------
# ROI verdict — pure math, no DB
# ---------------------------------------------------------------------------

def get_roi_verdict(
    ba_json: dict,
    ma_json: dict,
    degree_cost: float,
    current_step: int,
    years_left: int,
    cola_rate: float = 0.025,
) -> dict:
    """Calculate degree ROI with compounding COLA and step progression.

    Args:
        ba_json:      {experience_years: salary_amount} for the current (BA) lane.
        ma_json:      {experience_years: salary_amount} for the target (MA) lane.
        degree_cost:  Total out-of-pocket cost of the degree.
        current_step: Teacher's current experience step (e.g. 5).
        years_left:   Years remaining until retirement.
        cola_rate:    Annual cost-of-living adjustment rate (default 2.5%).

    Returns a dict with:
        lifetime_gain     – (total MA earnings) - (total BA earnings) - degree_cost
        break_even_year   – formatted string, e.g. "6.2 years" or "Never"
        break_even_value  – raw float (None if never)
        verdict           – "YES" if lifetime_gain > 0 else "NO"
        total_ba          – projected BA earnings over the career (COLA-adjusted)
        total_ma          – projected MA earnings over the career (COLA-adjusted)
        cola_rate         – the rate used
    """

    def _lookup(schedule: dict, step: int) -> int:
        """Return salary for *step*, clamping to the schedule's max step."""
        if step in schedule:
            return schedule[step]
        max_step = max(schedule)
        if step >= max_step:
            return schedule[max_step]
        # Step is below the schedule minimum — use the lowest available step
        return schedule[min(schedule)]

    total_ba = 0.0
    total_ma = 0.0
    cumulative_gap = 0.0
    break_even_value: float | None = None
    current_year_ba = _lookup(ba_json, current_step)
    current_year_ma = _lookup(ma_json, current_step)

    for n in range(years_left):
        step = current_step + n
        cola_factor = (1 + cola_rate) ** n

        salary_ba = _lookup(ba_json, step) * cola_factor
        salary_ma = _lookup(ma_json, step) * cola_factor

        total_ba += salary_ba
        total_ma += salary_ma

        prev_gap = cumulative_gap
        cumulative_gap += salary_ma - salary_ba

        # Interpolate within the year where the gap crosses degree_cost
        if break_even_value is None and cumulative_gap >= degree_cost:
            year_diff = salary_ma - salary_ba
            if year_diff > 0:
                fraction = (degree_cost - prev_gap) / year_diff
                break_even_value = n + fraction
            else:
                break_even_value = float(n)

    lifetime_gain = total_ma - total_ba - degree_cost

    if break_even_value is not None:
        break_even_str = f"{break_even_value:.1f} years"
    else:
        break_even_str = "Never"

    return {
        "lifetime_gain": round(lifetime_gain),
        "break_even_year": break_even_str,
        "break_even_value": round(break_even_value, 2) if break_even_value is not None else None,
        "verdict": "YES" if lifetime_gain > 0 else "NO",
        "total_ba": round(total_ba),
        "total_ma": round(total_ma),
        "current_year_ba": round(current_year_ba),
        "current_year_ma": round(current_year_ma),
        "cola_rate": cola_rate,
    }


# ---------------------------------------------------------------------------
# POST /api/salary-roi
# ---------------------------------------------------------------------------

@router.post("/api/salary-roi")
def salary_roi(body: SalaryRoiRequest):
    """Degree ROI with compounding COLA and step progression."""
    district = body.district
    current_lane = body.current_lane.strip() or "BA"
    target_lane = body.target_lane.strip() or "MA"
    current_step = body.current_step
    years_left = body.years_left
    degree_cost = body.degree_cost
    cola_rate = body.cola_rate
    if cola_rate < 0 or cola_rate > 0.15:
        raise HTTPException(status_code=400, detail="cola_rate must be 0–15%")

    try:
        with _get_db()._cursor() as cur:
            # Prefer the current school year; fall back to the most recent available year.
            cur.execute(
                "SELECT school_year FROM salary_schedules WHERE district_name = %s "
                "ORDER BY (school_year = %s) DESC, school_year DESC LIMIT 1",
                (district, current_school_year()),
            )
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="District salary data not found")
            school_year = row[0]

            def _fetch_lane(lane: str) -> dict:
                cur.execute(
                    "SELECT experience_years, salary_amount FROM salary_schedules "
                    "WHERE district_name = %s AND school_year = %s AND LOWER(education_lane) = LOWER(%s) "
                    "ORDER BY experience_years",
                    (district, school_year, lane),
                )
                rows = cur.fetchall()
                return {r[0]: r[1] for r in rows}

            # Reuse module-level fallback chain

            ba_schedule = _fetch_lane(current_lane)
            # Floor-match first — precise for districts with non-standard lanes (e.g. Englewood BA+20)
            if not ba_schedule:
                base_deg, credits = _parse_lane(current_lane)
                matched = _get_db().resolve_floor_match_lane(district, school_year, base_deg, credits or 0)
                if matched:
                    ba_schedule = _fetch_lane(matched)
                    if ba_schedule:
                        current_lane = matched
            # Standard fallback chain if floor-match didn't work
            if not ba_schedule:
                for fb in _LANE_FALLBACKS.get(current_lane, []):
                    ba_schedule = _fetch_lane(fb)
                    if ba_schedule:
                        current_lane = fb
                        break

            ma_schedule = _fetch_lane(target_lane)
            # Floor-match first — precise for districts with non-standard lanes
            if not ma_schedule:
                base_deg, credits = _parse_lane(target_lane)
                matched = _get_db().resolve_floor_match_lane(district, school_year, base_deg, credits or 0)
                if matched:
                    ma_schedule = _fetch_lane(matched)
                    if ma_schedule:
                        target_lane = matched
            # Standard fallback chain if floor-match didn't work
            if not ma_schedule:
                for fb in _LANE_FALLBACKS.get(target_lane, []):
                    ma_schedule = _fetch_lane(fb)
                    if ma_schedule:
                        target_lane = fb
                        break

        if not ba_schedule:
            raise HTTPException(status_code=404, detail=f"No schedule found for lane {current_lane!r}")
        if not ma_schedule:
            raise HTTPException(status_code=404, detail=f"No schedule found for lane {target_lane!r} (or fallbacks)")

        result = get_roi_verdict(
            ba_json=ba_schedule,
            ma_json=ma_schedule,
            degree_cost=degree_cost,
            current_step=current_step,
            years_left=years_left,
            cola_rate=cola_rate,
        )
        result["district"] = district
        result["current_lane"] = current_lane
        result["target_lane"] = target_lane
        result["school_year"] = school_year
        result["degree_cost"] = degree_cost
        result["years_left"] = years_left

        # Check no_cba flag
        with _get_db()._cursor() as cur:
            cur.execute(
                "SELECT extra_rules FROM salary_rules WHERE district_name = %s AND school_year = %s LIMIT 1",
                (district, school_year),
            )
            er_row = cur.fetchone()
            er_val = er_row[0] if er_row and isinstance(er_row[0], dict) else {}
            result["no_cba"] = bool(er_val.get("no_cba", False))

        return result
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("salary_roi failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Calculation failed. Please try again.")


# ---------------------------------------------------------------------------
# POST /api/calculate-lifetime-earnings
# ---------------------------------------------------------------------------

@router.post("/api/calculate-lifetime-earnings")
def calculate_lifetime_earnings(body: LifetimeEarningsRequest):
    """Calculate lifetime earnings with step increases over time."""
    district = body.district
    current_experience = body.experience
    lane = body.lane
    credits = body.credits
    years_remaining = body.years_remaining
    nbct = body.nbct
    bilingual = body.bilingual
    sped = body.sped
    hard_to_fill = body.hard_to_fill

    try:
        with _get_db()._cursor() as cur:
            # Prefer the current school year; fall back to the most recent available.
            # Prevents 404 for districts whose salary_rules only have older years loaded.
            cur.execute(
                "SELECT max_entry_experience, stipends, school_year, extra_rules FROM salary_rules "
                "WHERE district_name = %s "
                "ORDER BY (school_year = %s) DESC, school_year DESC LIMIT 1",
                (district, current_school_year())
            )
            rules = cur.fetchone()
            if not rules:
                raise HTTPException(status_code=404, detail="District salary data not found")

            max_exp, stipends_json, school_year, extra_rules_json = rules
            stipends = stipends_json or {}
            extra_rules = extra_rules_json or {}

            # Apply experience cap (same logic as calculate_salary)
            htf_max = extra_rules.get("hard_to_fill_max_experience") if hard_to_fill else None
            if isinstance(htf_max, dict):
                htf_max = htf_max.get("v")
            effective_max = htf_max if (htf_max is not None and isinstance(htf_max, (int, float))) else max_exp
            if effective_max:
                current_experience = min(current_experience, int(effective_max))

            # Floor-match lane resolution (same logic as calculate_salary)
            if credits is not None:
                base_deg, _ = _parse_lane(lane)
                matched_lane = _get_db().resolve_floor_match_lane(district, school_year, base_deg, credits)
                if matched_lane:
                    lane = matched_lane

            # Get all salary data for this district and lane
            cur.execute(
                "SELECT experience_years, salary_amount FROM salary_schedules WHERE district_name = %s AND school_year = %s AND LOWER(education_lane) = LOWER(%s) ORDER BY experience_years",
                (district, school_year, lane)
            )
            salary_schedule = {row[0]: row[1] for row in cur.fetchall()}

            if not salary_schedule:
                raise HTTPException(status_code=404, detail="Salary schedule not available for this lane")

            # Calculate lifetime earnings year by year
            total_lifetime = 0
            max_schedule_exp = max(salary_schedule.keys())

            for year in range(years_remaining):
                # Experience for this year (capped, then converted to step if needed)
                exp_this_year = current_experience + year
                if effective_max:
                    exp_this_year = min(exp_this_year, int(effective_max))
                exp_this_year = _apply_experience_to_step(exp_this_year, extra_rules)

                # Use salary for this experience level, or max if beyond schedule
                if exp_this_year in salary_schedule:
                    annual_salary = salary_schedule[exp_this_year]
                elif exp_this_year > max_schedule_exp:
                    # Once you hit the top of the scale, stay there
                    annual_salary = salary_schedule[max_schedule_exp]
                else:
                    # Shouldn't happen, but fallback to closest lower step
                    available_steps = [e for e in salary_schedule.keys() if e <= exp_this_year]
                    if available_steps:
                        annual_salary = salary_schedule[max(available_steps)]
                    else:
                        annual_salary = salary_schedule[min(salary_schedule.keys())]

                # Add applicable stipends (same logic as calculate_salary)
                base_this_year = annual_salary
                if nbct and "nbct" in stipends:
                    annual_salary += int(stipends["nbct"])
                if nbct and "nbct_pct" in stipends:
                    annual_salary += int(base_this_year * float(stipends["nbct_pct"]) / 100)
                if lane == "PhD":
                    for phd_key in ("phd", "doctorate", "edd"):
                        if phd_key in stipends:
                            annual_salary += int(stipends[phd_key])
                            break
                if bilingual and "bilingual" in stipends:
                    annual_salary += int(stipends["bilingual"])
                if bilingual and "bilingual_pct" in stipends:
                    annual_salary += int(base_this_year * float(stipends["bilingual_pct"]) / 100)
                if sped:
                    for sped_key in ("sped", "special_ed", "special_education"):
                        if sped_key in stipends:
                            annual_salary += int(stipends[sped_key])
                            break
                    for pct_key in ("sped_pct", "special_ed_pct"):
                        if pct_key in stipends:
                            # Use base_this_year (not annual_salary) to avoid double-counting
                            annual_salary += int(base_this_year * float(stipends[pct_key]) / 100)
                            break
                if hard_to_fill and "hard_to_fill" in stipends:
                    annual_salary += int(stipends["hard_to_fill"])
                if hard_to_fill and "hard_to_fill_pct" in stipends:
                    annual_salary += int(base_this_year * float(stipends["hard_to_fill_pct"]) / 100)
                # _signon keys are one-time bonuses — intentionally excluded from lifetime projections

                total_lifetime += annual_salary

            return {
                "district": district,
                "lane": lane,
                "current_experience": current_experience,
                "years_remaining": years_remaining,
                "lifetime_earnings": total_lifetime,
                "school_year": school_year
            }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to calculate lifetime earnings: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


# ---------------------------------------------------------------------------
# GET /api/salary-compare
# ---------------------------------------------------------------------------

@router.get("/api/salary-compare")
async def salary_compare_all(
    lane: str = Query(...),
    experience: int = Query(0, ge=0, le=35),
    nbct: bool = Query(False),
    bilingual: bool = Query(False),
    sped: bool = Query(False),
    hard_to_fill: bool = Query(False),
):
    """Compare salary across all districts for given credentials."""
    lane_fallbacks = {
        "PhD": ["EdD", "MA+90", "MA+60", "MA+45", "MA+30", "MA+15", "MA"],
        "EdD": ["PhD", "MA+90", "MA+60", "MA+45", "MA+30", "MA+15", "MA"],
        "MA+90": ["MA+60", "MA+45", "MA+30", "MA+15", "MA"],
        "MA+60": ["MA+45", "MA+30", "MA+15", "MA"],
        "MA+45": ["MA+30", "MA+15", "MA"],
        "MA+30": ["MA+15", "MA"],
        "MA+15": ["MA"],
        "BA+90": ["BA+60", "BA+45", "BA+30", "BA+15", "BA"],
        "BA+60": ["BA+45", "BA+30", "BA+15", "BA"],
        "BA+45": ["BA+30", "BA+15", "BA"],
        "BA+30": ["BA+15", "BA"],
        "BA+15": ["BA"],
    }
    _stipend_labels = {
        "nbct": "NBCT", "phd": "PhD", "doctorate": "PhD/EdD", "edd": "EdD",
        "bilingual": "Bilingual", "hard_to_fill": "Hard-to-Fill",
        "national_board": "Nat'l Board",
        "sped": "SpEd", "special_ed": "SpEd", "special_education": "SpEd",
    }
    try:
        with _get_db()._cursor() as cur:
            cur.execute(
                "SELECT DISTINCT ON (district_name) "
                "district_name, max_entry_experience, stipends, school_year, extra_rules "
                "FROM salary_rules "
                "ORDER BY district_name, (school_year = %s) DESC, school_year DESC",
                (current_school_year(),)
            )
            districts = cur.fetchall()

            results = []
            for d_name, max_exp, stipends_json, school_year, extra_rules_json in districts:
                stipends = stipends_json or {}
                extra_rules = extra_rules_json or {}
                htf_max = extra_rules.get("hard_to_fill_max_experience") if hard_to_fill else None
                if isinstance(htf_max, dict):
                    htf_max = htf_max.get("v")
                eff_max = htf_max if (htf_max is not None and isinstance(htf_max, (int, float))) else max_exp
                credited_exp = min(experience, eff_max) if eff_max else experience
                years_credited = credited_exp  # save year-based cap before step conversion
                credited_exp = _apply_experience_to_step(credited_exp, extra_rules)

                # Find salary with lane fallback (case-insensitive to handle varied import formats)
                salary_amount = None
                actual_lane = lane
                cur.execute(
                    "SELECT salary_amount FROM salary_schedules "
                    "WHERE district_name = %s AND school_year = %s "
                    "AND experience_years = %s AND LOWER(education_lane) = LOWER(%s)",
                    (d_name, school_year, credited_exp, lane),
                )
                row = cur.fetchone()
                if row:
                    salary_amount = row[0]

                # Floor-match first — precise for districts with non-standard lanes (e.g. Englewood BA+20)
                if salary_amount is None:
                    base_deg, credits = _parse_lane(lane)
                    matched = _get_db().resolve_floor_match_lane(d_name, school_year, base_deg, credits or 0)
                    if matched:
                        cur.execute(
                            "SELECT salary_amount FROM salary_schedules "
                            "WHERE district_name = %s AND school_year = %s "
                            "AND experience_years = %s AND LOWER(education_lane) = LOWER(%s)",
                            (d_name, school_year, credited_exp, matched),
                        )
                        row = cur.fetchone()
                        if row:
                            salary_amount = row[0]
                            actual_lane = matched

                # Standard fallback chain if floor-match didn't work
                if salary_amount is None and lane in lane_fallbacks:
                    for fb in lane_fallbacks[lane]:
                        cur.execute(
                            "SELECT salary_amount FROM salary_schedules "
                            "WHERE district_name = %s AND school_year = %s "
                            "AND experience_years = %s AND LOWER(education_lane) = LOWER(%s)",
                            (d_name, school_year, credited_exp, fb),
                        )
                        row = cur.fetchone()
                        if row:
                            salary_amount = row[0]
                            actual_lane = fb
                            break

                # Performance-schedule districts (Falcon D49) use non-standard lane names
                if salary_amount is None:
                    perf_lane = _PERF_LANE_MAP.get(lane)
                    if perf_lane:
                        cur.execute(
                            "SELECT salary_amount FROM salary_schedules "
                            "WHERE district_name = %s AND school_year = %s "
                            "AND experience_years = %s AND LOWER(education_lane) = LOWER(%s)",
                            (d_name, school_year, credited_exp, perf_lane),
                        )
                        row = cur.fetchone()
                        if row:
                            salary_amount = row[0]
                            actual_lane = perf_lane

                if salary_amount is None:
                    continue

                # Apply stipends the user qualifies for
                applied_stipends: list[dict] = []
                total = int(salary_amount)

                if nbct and "nbct" in stipends:
                    amt = int(stipends["nbct"])
                    total += amt
                    applied_stipends.append({"key": "nbct", "name": "NBCT", "amount": amt})
                if nbct and "nbct_pct" in stipends:
                    pct = float(stipends["nbct_pct"])
                    amt = int(int(salary_amount) * pct / 100)
                    total += amt
                    applied_stipends.append({"key": "nbct_pct", "name": f"NBCT ({pct:.0f}% of base)", "amount": amt})

                # PhD stipend applies if user selected PhD lane
                if lane == "PhD":
                    for k in ("phd", "doctorate", "edd"):
                        if k in stipends:
                            amt = int(stipends[k])
                            total += amt
                            applied_stipends.append({
                                "key": k,
                                "name": _stipend_labels.get(k, k.upper()),
                                "amount": amt,
                            })
                            break  # only apply one PhD-type stipend

                if bilingual and "bilingual" in stipends:
                    amt = int(stipends["bilingual"])
                    total += amt
                    applied_stipends.append({"key": "bilingual", "name": "Bilingual", "amount": amt})
                if bilingual and "bilingual_pct" in stipends:
                    pct = float(stipends["bilingual_pct"])
                    amt = int(int(salary_amount) * pct / 100)
                    total += amt
                    applied_stipends.append({"key": "bilingual_pct", "name": f"Bilingual ({pct:.0f}%)", "amount": amt})

                if sped:
                    for k in ("sped", "special_ed", "special_education"):
                        if k in stipends:
                            amt = int(stipends[k])
                            total += amt
                            applied_stipends.append({"key": k, "name": "SpEd", "amount": amt})
                            break
                    for k in ("sped_pct", "special_ed_pct"):
                        if k in stipends:
                            pct = float(stipends[k])
                            amt = int(int(salary_amount) * pct / 100)
                            total += amt
                            applied_stipends.append({"key": k, "name": f"SpEd Diff ({pct:.0f}%)", "amount": amt})
                            break

                if hard_to_fill and "hard_to_fill" in stipends:
                    amt = int(stipends["hard_to_fill"])
                    total += amt
                    applied_stipends.append({"key": "hard_to_fill", "name": "Hard-to-Fill", "amount": amt})
                if hard_to_fill and "hard_to_fill_pct" in stipends:
                    pct = float(stipends["hard_to_fill_pct"])
                    amt = int(int(salary_amount) * pct / 100)
                    total += amt
                    applied_stipends.append({"key": "hard_to_fill_pct", "name": f"Hard-to-Fill ({pct:.0f}%)", "amount": amt})

                # Collect sign-on bonuses — shown in results but not counted in salary
                signon_bonuses = []
                if "hiring_bonus" in stipends and int(stipends.get("hiring_bonus") or 0) > 0:
                    signon_bonuses.append({"name": "New Teacher Hiring Bonus", "amount": int(stipends["hiring_bonus"])})
                _signon_checks = [
                    (sped, ("sped_signon", "special_ed_signon"), "SpEd Sign-On"),
                    (bilingual, ("bilingual_signon",), "Bilingual Sign-On"),
                    (nbct, ("nbct_signon",), "NBCT Sign-On"),
                    (hard_to_fill, ("hard_to_fill_signon",), "Hard-to-Fill Sign-On"),
                ]
                for condition, keys, label in _signon_checks:
                    if condition:
                        for k in keys:
                            if k in stipends:
                                signon_bonuses.append({"name": label, "amount": int(stipends[k])})
                                break

                applied_keys = {s["key"] for s in applied_stipends}
                # Exclude seniority-based and sign-on keys from available display
                _SENIORITY_KEYS = {"longevity", "retention", "tenure", "seniority"}
                _SIGNON_SUFFIX = "_signon"
                available_stipends = [
                    {"key": k, "name": _stipend_labels.get(k, k.upper()), "amount": int(v)}
                    for k, v in stipends.items()
                    if k not in applied_keys and k not in _SENIORITY_KEYS
                    and not k.endswith(_SIGNON_SUFFIX) and not k.endswith("_pct")
                    and int(v or 0) > 0
                ]

                notes = ""
                if experience > years_credited:
                    notes = f"Exp capped at {max_exp} yrs"
                if actual_lane != lane:
                    n = f"Placed in {actual_lane}"
                    notes = (notes + "; " + n) if notes else n

                results.append({
                    "district": d_name,
                    "school_year": school_year,
                    "base_salary": int(salary_amount),
                    "total_salary": total,
                    "credited_experience": years_credited,
                    "lane": actual_lane,
                    "stipends_applied": applied_stipends,
                    "stipends_available": available_stipends,
                    "signon_bonuses": signon_bonuses,
                    "longevity_notes": extra_rules.get("longevity_notes") or "",
                    "longevity_bonuses": extra_rules.get("longevity_bonuses") or [],
                    "further_incentives_notes": extra_rules.get("further_incentives_notes") or "",
                    "notes": notes,
                })

        results.sort(key=lambda x: x["total_salary"], reverse=True)
        return JSONResponse({"results": results, "count": len(results)})
    except Exception as exc:
        logger.error("salary_compare_all failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Comparison failed. Please try again.")


# ---------------------------------------------------------------------------
# POST /api/salary-ask — natural-language salary chatbot
# ---------------------------------------------------------------------------
#
# Flow: user question → Gemini extracts params → fuzzy-match district →
# call calculate_salary() → return {extracted, result}. Ambiguous districts
# return a disambiguation list instead of a calc result (mirrors
# /api/analytics/ask). Rate-limited via the "ai" tier (10/min).

_SALARY_ASK_PROMPT = """You are a strict parameter extractor for a teacher salary calculator.

From the user's question, extract these fields and return ONLY valid JSON
(no prose, no markdown fences):

{{
  "district": "<district name fragment, or empty string>",
  "experience": <integer years of teaching experience, 0 if unspecified>,
  "lane": "<education lane: BA, BA+15, BA+30, BA+45, BA+60, BA+90, MA, MA+15, MA+30, MA+45, MA+60, MA+90, PhD, or EdD>",
  "credits": <integer graduate credits beyond degree, or null>,
  "nbct": <true if question mentions NBCT or National Board, else false>,
  "bilingual": <true if question mentions bilingual/ELL/dual language endorsement, else false>,
  "sped": <true if question mentions SpEd/special education license, else false>,
  "hard_to_fill": <true if question mentions hard-to-fill/math/science/STEM shortage, else false>,
  "explanation": "<one short sentence summarizing what you extracted>"
}}

Rules:
- "master's", "masters", "MA", "MS" → lane="MA"
- "bachelor's", "bachelors", "BA", "BS" → lane="BA"
- "MA+30", "MA with 30 credits" → lane="MA+30", credits=30
- "doctorate", "PhD" → lane="PhD"; "EdD" → lane="EdD"
- If no lane is stated, default lane="BA"
- "5 years", "five-year teacher" → experience=5
- "starting", "first year", "new teacher" → experience=0
- District: return the exact fragment the user said (e.g. "Jeffco",
  "Cherry Creek", "Denver Public Schools") — do NOT invent districts.
- If the question is not about teacher salary at all, return
  district="" and explanation="Not a salary question."

Question: {question}
"""


class SalaryAskRequest(BaseModel):
    question: str

    @field_validator("question")
    @classmethod
    def validate_question(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("question is required")
        if len(v) > 500:
            raise ValueError("question must be under 500 characters")
        return v


_VALID_LANES = {
    "BA", "BA+15", "BA+30", "BA+45", "BA+60", "BA+90",
    "MA", "MA+15", "MA+30", "MA+45", "MA+60", "MA+90",
    "PhD", "EdD",
}


def _extract_salary_params(question: str) -> dict:
    """Call Gemini to turn a natural-language question into calc params.

    Returns a dict with keys: district, experience, lane, credits, nbct,
    bilingual, sped, hard_to_fill, explanation. Raises HTTPException on
    configuration/API failure so the caller surfaces a clean 503/502.
    """
    import os, json

    try:
        from google import genai  # type: ignore
    except ImportError:
        raise HTTPException(status_code=503, detail="Salary Q&A is unavailable (missing AI package).")

    api_key = os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        raise HTTPException(status_code=503, detail="Salary Q&A is unavailable (API key not configured).")

    # Share the same monthly spend cap as analytics ask — single Gemini budget.
    from web.services import gemini_budget
    if not gemini_budget.allow():
        raise HTTPException(status_code=503, detail="Salary Q&A is paused — monthly AI cap reached.")

    prompt = _SALARY_ASK_PROMPT.format(question=question)
    client = genai.Client(api_key=api_key)
    try:
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=[prompt],
        )
        gemini_budget.record(response, model="gemini-2.5-flash")
        raw = (response.text or "").strip()
    except Exception as exc:
        logger.error("Salary-ask Gemini call failed: %s", exc)
        raise HTTPException(status_code=502, detail="Salary Q&A service is temporarily unavailable.")

    # Strip markdown fences — Gemini sometimes wraps JSON even when told not to.
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.lower().startswith("json"):
            raw = raw[4:]
        raw = raw.strip()

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        logger.error("Salary-ask got unparseable response: %r", raw[:200])
        raise HTTPException(status_code=502, detail="Salary Q&A could not understand the response. Please try again.")

    # Coerce types defensively — the LLM can return strings where we want ints.
    def _to_int(v, default=0):
        try:
            return int(v) if v is not None else default
        except (TypeError, ValueError):
            return default

    def _to_opt_int(v):
        if v in (None, "", "null"):
            return None
        try:
            return int(v)
        except (TypeError, ValueError):
            return None

    raw_lane = str(parsed.get("lane") or "BA").strip()
    if raw_lane not in _VALID_LANES:
        tripwire_fire(
            "chatbot_bad_lane",
            f"Chatbot: Gemini returned invalid lane {raw_lane!r} for question {question[:100]!r} — defaulted to BA",
            min_interval_s=3600,
        )
        lane = "BA"
    else:
        lane = raw_lane

    raw_exp = _to_int(parsed.get("experience"), 0)
    if raw_exp < 0 or raw_exp > 50:
        tripwire_fire(
            "chatbot_bad_experience",
            f"Chatbot: Gemini returned out-of-range experience {raw_exp} for question {question[:100]!r} — clamped",
            min_interval_s=3600,
        )

    return {
        "district": str(parsed.get("district") or "").strip(),
        "experience": max(0, min(50, raw_exp)),
        "lane": lane,
        "credits": _to_opt_int(parsed.get("credits")),
        "nbct": bool(parsed.get("nbct", False)),
        "bilingual": bool(parsed.get("bilingual", False)),
        "sped": bool(parsed.get("sped", False)),
        "hard_to_fill": bool(parsed.get("hard_to_fill", False)),
        "explanation": str(parsed.get("explanation") or "").strip()[:300],
    }


@router.post("/api/salary-ask")
async def salary_ask(body: SalaryAskRequest):
    """Natural-language salary question → calculated result.

    Body:  {"question": "What does a 5-year MA+30 teacher earn in Jeffco?"}
    Returns on success:
      {"extracted": {...}, "result": {...from calculate_salary...}}
    Returns on ambiguous district:
      {"extracted": {...}, "disambiguation": {"input", "matches": [...]}}
    Returns on missing/unknown district:
      HTTP 404 with a clear message.
    """
    extracted = await run_in_threadpool(_extract_salary_params, body.question)

    district_fragment = extracted["district"]
    if not district_fragment:
        # Gemini couldn't find a district — not enough info to calculate.
        raise HTTPException(
            status_code=400,
            detail=extracted.get("explanation") or "Please mention a school district in your question.",
        )

    db = _get_db()
    matches = await run_in_threadpool(db.fuzzy_match_district, district_fragment)

    if len(matches) == 0:
        tripwire_fire(
            "chatbot_no_district_match",
            f"Chatbot: fuzzy match returned no hits for district fragment {district_fragment!r} (full question: {body.question[:100]!r})",
            min_interval_s=3600,
        )
        raise HTTPException(
            status_code=404,
            detail=f"No district found matching {district_fragment!r}. Try the full district name.",
        )

    if len(matches) > 1:
        # Ambiguous — let the frontend ask the user to pick.
        return {
            "extracted": extracted,
            "disambiguation": {
                "input": district_fragment,
                "matches": matches,
            },
        }

    # Unambiguous — fill in the canonical name and run the calc.
    resolved = matches[0]
    extracted["district"] = resolved

    calc_body = SalaryCalcRequest(
        district=resolved,
        experience=extracted["experience"],
        lane=extracted["lane"],
        credits=extracted["credits"],
        nbct=extracted["nbct"],
        bilingual=extracted["bilingual"],
        sped=extracted["sped"],
        hard_to_fill=extracted["hard_to_fill"],
    )

    # calculate_salary is sync + DB-bound — run off the event loop.
    result = await run_in_threadpool(calculate_salary, calc_body)
    return {"extracted": extracted, "result": result}
