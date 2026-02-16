"""
Salary Calculator ("Wizard") routes for OneBoard K12.

Handles:
- Salary calculator page
- Salary rules API
- Salary calculation with experience caps and lane fallbacks

## Key Business Logic Protection

The experience cap logic (e.g., Jeffco 6-year limit) is centralized in:
1. **Database**: salary_rules.max_entry_experience column
2. **This module**: calculate_salary() applies the cap from DB
3. **Never hardcoded**: Rules come from database, not code

Example:
    - User has 15 years experience
    - Jeffco max_entry_experience = 6
    - System credits only 6 years
    - Notes field explains: "Experience capped at 6 years for new hires"
"""
import logging
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from web.dependencies import get_db
from storage.postgres_db import PostgresDB
from services.salary_validator import (
    validate_experience_years,
    validate_salary_calculation_result,
    SalaryValidationError
)

logger = logging.getLogger("school_jobs_direct")

# ---------------------------------------------------------------------------
# Router Setup
# ---------------------------------------------------------------------------

router = APIRouter()

_WEB_DIR = Path(__file__).parent.parent
templates = Jinja2Templates(directory=str(_WEB_DIR / "templates"))


# ---------------------------------------------------------------------------
# Salary Calculator Page
# ---------------------------------------------------------------------------

@router.get("/salary-calculator", response_class=HTMLResponse)
async def salary_calculator_page(request: Request):
    """Serve the salary calculator page."""
    return templates.TemplateResponse("salary_calculator.html", {"request": request})


# ---------------------------------------------------------------------------
# Salary Rules API
# ---------------------------------------------------------------------------

@router.get("/api/salary-rules/{district}")
async def get_salary_rules(district: str, db: PostgresDB = Depends(get_db)):
    """
    Get salary rules for a specific district.

    Returns:
        - max_entry_experience: Maximum experience credited for new hires
        - lane_definitions: Available education lanes (BA, MA, MA+15, etc.)
        - stipends: Additional compensation (NBCT, etc.)
        - school_year: Which school year this data applies to
    """
    try:
        with db._cursor() as cur:
            cur.execute(
                "SELECT max_entry_experience, lane_definitions, stipends, school_year "
                "FROM salary_rules WHERE district_name = %s",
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
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get salary rules: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ---------------------------------------------------------------------------
# Salary Calculation API
# ---------------------------------------------------------------------------

# Lane fallback hierarchy: If a district doesn't have a user's requested lane,
# fall back to the highest available lane below it
_LANE_FALLBACKS = {
    "PhD": ["MA+60", "MA+45", "MA+30", "MA+15", "MA"],
    "MA+60": ["MA+45", "MA+30", "MA+15", "MA"],
    "MA+45": ["MA+30", "MA+15", "MA"],
    "MA+30": ["MA+15", "MA"],
    "MA+15": ["MA"],
}


@router.post("/api/calculate-salary")
async def calculate_salary(body: dict, db: PostgresDB = Depends(get_db)):
    """
    Calculate salary based on user inputs.

    Request Body:
        - district: District name
        - experience: Years of teaching experience
        - lane: Education lane (BA, MA, MA+15, etc.)
        - nbct: Whether user has NBCT certification (optional)

    Returns:
        - base_salary: Base salary from schedule
        - credited_experience: Experience years actually credited (after cap)
        - lane: Education lane used (may differ from requested if fallback applied)
        - total_salary: Base + stipends
        - stipends: List of applied stipends
        - notes: Explanations for caps/adjustments

    Business Logic Protection:
        - Experience caps are NEVER hardcoded
        - All rules come from salary_rules table
        - Lane fallbacks are consistent across districts
        - Validation prevents corrupt data from reaching users
    """
    district = body.get("district")
    experience = int(body.get("experience", 0))
    lane = body.get("lane")
    nbct = body.get("nbct", False)

    if not district or not lane:
        raise HTTPException(status_code=400, detail="District and lane are required")

    # Validate input experience before processing
    try:
        validate_experience_years(experience)
    except SalaryValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))

    try:
        # Get district rules from database
        with db._cursor() as cur:
            cur.execute(
                "SELECT max_entry_experience, stipends, school_year "
                "FROM salary_rules WHERE district_name = %s",
                (district,)
            )
            rules = cur.fetchone()
            if not rules:
                raise HTTPException(status_code=404, detail="District salary data not found")

            max_exp, stipends_json, school_year = rules
            stipends = stipends_json or {}

            # Apply max experience rule (CENTRALIZED LOGIC - DO NOT DUPLICATE)
            credited_exp = min(experience, max_exp) if max_exp else experience

            # Get base salary with fallback for unavailable lanes
            attempted_lane = lane
            salary_row = None

            # Try requested lane first
            cur.execute(
                "SELECT salary_amount FROM salary_schedules "
                "WHERE district_name = %s AND school_year = %s "
                "AND experience_years = %s AND education_lane = %s",
                (district, school_year, credited_exp, lane)
            )
            salary_row = cur.fetchone()

            # If not found and fallbacks available, try fallback lanes
            if not salary_row and lane in _LANE_FALLBACKS:
                for fallback_lane in _LANE_FALLBACKS[lane]:
                    cur.execute(
                        "SELECT salary_amount FROM salary_schedules "
                        "WHERE district_name = %s AND school_year = %s "
                        "AND experience_years = %s AND education_lane = %s",
                        (district, school_year, credited_exp, fallback_lane)
                    )
                    salary_row = cur.fetchone()
                    if salary_row:
                        attempted_lane = fallback_lane
                        break

            if not salary_row:
                raise HTTPException(
                    status_code=404,
                    detail="Salary data not available for this combination"
                )

            base_salary = salary_row[0]
            total_salary = base_salary
            applied_stipends = []

            # Add stipends
            if nbct and "nbct" in stipends:
                nbct_amount = stipends["nbct"]
                total_salary += nbct_amount
                applied_stipends.append({
                    "name": "NBCT Certification",
                    "amount": nbct_amount
                })

            # Build explanatory notes
            notes = ""

            # Experience cap note
            if experience > credited_exp:
                notes = (
                    f"Experience capped at {max_exp} years for new hires. "
                    f"Your {experience} years of experience will be credited as {credited_exp} years."
                )

            # Lane fallback note
            if attempted_lane != lane:
                lane_note = f" This district's highest education lane is {attempted_lane}."
                notes = notes + lane_note if notes else lane_note.strip()

            # District-specific exceptions (Cherry Creek hard-to-hire positions)
            if district == "Cherry Creek School District":
                ccsd_note = (
                    " If you are in a hard-to-hire position, you may be granted "
                    "additional years of experience beyond the standard cap."
                )
                notes = notes + ccsd_note if notes else ccsd_note.strip()

            # Build result
            result = {
                "district": district,
                "school_year": school_year,
                "base_salary": base_salary,
                "credited_experience": credited_exp,
                "lane": attempted_lane,
                "stipends": applied_stipends,
                "total_salary": total_salary,
                "notes": notes
            }

            # Validate result before returning to user (data integrity check)
            try:
                validate_salary_calculation_result(result)
            except SalaryValidationError as e:
                logger.error(f"Salary validation failed: {e}")
                raise HTTPException(
                    status_code=500,
                    detail=f"Data integrity error: {str(e)}"
                )

            return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to calculate salary: {e}")
        raise HTTPException(status_code=500, detail=str(e))
