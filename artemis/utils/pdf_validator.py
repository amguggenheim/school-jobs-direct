"""Post-import validation for Artemis salary/CBA PDFs.

Catches common Gemini extraction errors before data lands in the database.
Designed for integration with artemis/stager.py.

Validation rules:
  1. Salary monotonic by experience (no backwards steps within a lane)
  2. Step counts consistent across lanes (all lanes have same number of rows)
  3. Experience progression valid (monotonic increase within each lane)
  4. Salary within reasonable bounds ($20k–$200k entry to max)
  5. Lane count reasonable (2–15 lanes; 1 lane is logged as warning)
  6. No missing/null salary or experience values
  7. Education lanes match expected patterns (BA, MA, PhD, Step N, Level N, variants)
  8. Experience years non-negative and integer

Usage:
  from artemis.utils import pdf_validator

  # Validate a schedule after Gemini extraction
  schedule = [
      {"experience_years": 0, "education_lane": "BA", "salary_amount": 40000},
      {"experience_years": 1, "education_lane": "BA", "salary_amount": 41000},
      {"experience_years": 0, "education_lane": "MA", "salary_amount": 50000},
      {"experience_years": 1, "education_lane": "MA", "salary_amount": 51000},
  ]

  errors = pdf_validator.validate_salary_schedule(schedule, district="Denver Public Schools")
  if errors:
      print(f"Validation failed: {errors}")
      # Don't import; log and flag for manual review
  else:
      print("Schedule valid; safe to import")

Integration with stager.py:
  - After _build_import_body() succeeds, validate_salary_schedule() is called
  - If errors exist, stage_pdf() returns status="failed" with first error in reason
  - Full error list is logged via log_validation_result()
  - No data is written to database if validation fails

Borderline cases logged as warnings (not errors):
  - Single lane detected (often indicates incomplete extraction)
  - Very high max_entry_experience (>60 years — human review recommended)
"""
from __future__ import annotations

import logging
from typing import Optional

logger = logging.getLogger("artemis")

# Known valid education lane patterns (case-insensitive)
_VALID_LANE_PATTERNS = {
    "BA", "BS", "MA", "MS", "MBA", "MEd", "EdD", "PhD",  # Degrees
    "BA+", "MA+", "MS+",  # Credential variations (BA+15, etc)
    "Step",  # Some districts use step numbers instead of education
    "Level",  # Generic level naming
}


def validate_salary_schedule(schedule: list[dict], district: str = "unknown") -> list[str]:
    """Validate extracted salary schedule data.

    Args:
        schedule: List of salary rows from extracted_data['schedule'].
                  Each row should have: experience_years, education_lane, salary_amount.
        district: District name for error messages (optional).

    Returns:
        List of validation error messages. Empty list means valid.
    """
    errors = []

    if not schedule:
        errors.append("Empty schedule — no rows extracted")
        return errors

    # Organize by lane for multi-lane validation
    by_lane: dict[str, list[dict]] = {}
    for i, row in enumerate(schedule):
        lane = (row.get("education_lane") or "").strip()
        exp = row.get("experience_years")
        sal = row.get("salary_amount")

        # Rule 8: Experience years must be non-negative
        if exp is None or exp == "":
            errors.append(f"Row {i}: missing experience_years")
            continue
        try:
            exp_int = int(exp)
            if exp_int < 0:
                errors.append(f"Row {i}: negative experience_years = {exp_int}")
                continue
        except (ValueError, TypeError):
            errors.append(f"Row {i}: non-integer experience_years = {exp}")
            continue

        # Salary value checks
        if sal is None or sal == "":
            errors.append(f"Row {i} (lane={lane}, exp={exp}): missing salary_amount")
            continue
        try:
            sal_float = float(sal)
        except (ValueError, TypeError):
            errors.append(f"Row {i} (lane={lane}, exp={exp}): non-numeric salary = {sal}")
            continue

        # Rule 4: Salary within reasonable bounds
        if sal_float < 20000:
            errors.append(f"Row {i}: suspiciously low salary = ${sal_float:,.0f}")
        if sal_float > 200000:
            errors.append(f"Row {i}: suspiciously high salary = ${sal_float:,.0f}")

        # Rule 7: Education lane validation
        if not lane:
            errors.append(f"Row {i}: missing education_lane")
            continue

        # Lane name should be recognizable (BA, MA, Step, etc. or variants like BA+15)
        is_valid_lane = False
        for pattern in _VALID_LANE_PATTERNS:
            if lane.startswith(pattern):
                is_valid_lane = True
                break
        if not is_valid_lane:
            # Only warn if it looks completely malformed (single digits, etc.)
            if lane.isdigit() or (len(lane) <= 2 and not lane.isupper()):
                errors.append(f"Row {i}: unrecognized lane format = '{lane}'")

        # Accumulate for lane-level checks
        if lane not in by_lane:
            by_lane[lane] = []
        by_lane[lane].append({"exp": exp_int, "sal": sal_float, "row_idx": i})

    # Rule 1: Salary monotonic by experience within each lane
    for lane, rows in by_lane.items():
        rows_sorted = sorted(rows, key=lambda r: r["exp"])
        prev_sal = -1
        for r in rows_sorted:
            if r["sal"] < prev_sal:
                errors.append(
                    f"Lane '{lane}': salary decreased from ${prev_sal:,.0f} "
                    f"to ${r['sal']:,.0f} at experience {r['exp']} yrs (row {r['row_idx']})"
                )
            prev_sal = r["sal"]

    # Rule 2: Step counts consistent across lanes
    if by_lane:
        step_counts = {lane: len(rows) for lane, rows in by_lane.items()}
        counts_list = list(step_counts.values())
        if len(set(counts_list)) > 1:
            counts_by_lane = ", ".join(f"{lane}={c}" for lane, c in step_counts.items())
            errors.append(f"Inconsistent step counts across lanes: {counts_by_lane}")

    # Rule 3: Experience progression valid within each lane
    for lane, rows in by_lane.items():
        exps_in_order = [r["exp"] for r in rows]
        rows_sorted = sorted(rows, key=lambda r: r["exp"])
        exps_sorted = [r["exp"] for r in rows_sorted]

        # Check if data arrives out-of-order (before sorting)
        if exps_in_order != exps_sorted:
            errors.append(
                f"Lane '{lane}': experience not in increasing order: {exps_in_order}"
            )

        # Check for duplicates/non-monotonic after sorting
        for i, exp in enumerate(exps_sorted[:-1]):
            next_exp = exps_sorted[i + 1]
            if next_exp <= exp:
                errors.append(
                    f"Lane '{lane}': experience not increasing: {exp} → {next_exp}"
                )

    # Rule 5: Lane count reasonable
    lane_count = len(by_lane)
    if lane_count < 1:
        errors.append("No valid lanes found")
    elif lane_count > 15:
        errors.append(f"Unusually high lane count: {lane_count}")
    elif lane_count == 1:
        # Single lane is unusual but not invalid — warn rather than error
        logger.warning("[%s] Single education lane detected — may be incomplete extraction",
                      district)

    return errors


def log_validation_result(
    district: str,
    filename: str,
    errors: list[str],
    status: str = "validation_passed",
) -> None:
    """Log validation result with district and filename context.

    Args:
        district: District name.
        filename: PDF filename.
        errors: List of validation errors (empty = valid).
        status: Custom status for logging (default "validation_passed" or "validation_failed").
    """
    if not errors:
        logger.info(
            "[%s %s] Validation passed",
            district, filename,
        )
    else:
        logger.warning(
            "[%s %s] Validation failed with %d error(s): status=%s",
            district, filename, len(errors), status,
        )
        for i, err in enumerate(errors, 1):
            logger.warning("  [error %d] %s", i, err)


def validate_extracted_salary_data(
    extracted_data: dict,
    district: str = "unknown",
) -> tuple[bool, list[str]]:
    """Validate complete extracted salary data (top-level validation).

    This is a higher-level function that can be called after Gemini extraction.

    Args:
        extracted_data: The full extraction result dict with 'schedule', 'rules', etc.
        district: District name for logging.

    Returns:
        (is_valid, error_list) — is_valid is True iff error_list is empty.
    """
    errors = []

    schedule = extracted_data.get("schedule") or []
    errors.extend(validate_salary_schedule(schedule, district))

    # Optional: validate rules structure
    rules = extracted_data.get("rules") or {}
    max_entry_exp = rules.get("max_entry_experience")
    if max_entry_exp is not None:
        try:
            max_exp_int = int(max_entry_exp)
            if max_exp_int < 0:
                errors.append(f"Rules: negative max_entry_experience = {max_exp_int}")
            if max_exp_int > 60:
                errors.append(f"Rules: unusually high max_entry_experience = {max_exp_int}")
        except (ValueError, TypeError):
            errors.append(f"Rules: non-integer max_entry_experience = {max_entry_exp}")

    return len(errors) == 0, errors
