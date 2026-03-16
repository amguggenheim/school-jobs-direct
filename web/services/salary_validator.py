"""
Salary validation service to prevent corrupt data from reaching users.

Ensures all salary calculations are within reasonable bounds before display.
"""
import logging
from typing import Dict, Any

logger = logging.getLogger(__name__)

# Sanity bounds for K-12 teacher salaries
SALARY_MIN = 30_000  # Floor: Entry-level teachers
SALARY_MAX = 250_000  # Ceiling: Superintendent-level
EXPERIENCE_MAX = 50  # Maximum years of experience credit
STIPEND_MAX = 25_000  # Maximum single stipend amount (raised for percentage stipends on high salaries)


class SalaryValidationError(Exception):
    """Raised when salary data fails validation checks."""
    pass


def validate_salary_amount(
    amount: int,
    district: str,
    lane: str,
    experience: int
) -> None:
    """
    Validate a salary amount is within reasonable bounds.

    Raises:
        SalaryValidationError: If salary is outside valid range
    """
    if not isinstance(amount, (int, float)):
        raise SalaryValidationError(
            f"Salary must be numeric, got {type(amount).__name__}"
        )

    if amount < SALARY_MIN:
        raise SalaryValidationError(
            f"Salary ${amount:,} for {district} ({lane}, {experience}yr) "
            f"below minimum ${SALARY_MIN:,}. Possible data corruption."
        )

    if amount > SALARY_MAX:
        raise SalaryValidationError(
            f"Salary ${amount:,} for {district} ({lane}, {experience}yr) "
            f"above maximum ${SALARY_MAX:,}. Possible data corruption."
        )

    logger.debug(f"Validated salary ${amount:,} for {district}")


def validate_experience_years(experience: int) -> None:
    """
    Validate experience years are within reasonable bounds.

    Raises:
        SalaryValidationError: If experience is invalid
    """
    if not isinstance(experience, int):
        raise SalaryValidationError(
            f"Experience must be integer, got {type(experience).__name__}"
        )

    if experience < 0:
        raise SalaryValidationError(
            f"Experience cannot be negative: {experience}"
        )

    if experience > EXPERIENCE_MAX:
        raise SalaryValidationError(
            f"Experience {experience} exceeds maximum {EXPERIENCE_MAX}"
        )


def validate_stipend(
    stipend_name: str,
    amount: int
) -> None:
    """
    Validate a stipend amount is reasonable.

    Raises:
        SalaryValidationError: If stipend is invalid
    """
    if not isinstance(amount, (int, float)):
        raise SalaryValidationError(
            f"Stipend amount must be numeric, got {type(amount).__name__}"
        )

    if amount < 0:
        raise SalaryValidationError(
            f"Stipend '{stipend_name}' cannot be negative: {amount}"
        )

    if amount > STIPEND_MAX:
        raise SalaryValidationError(
            f"Stipend '{stipend_name}' ${amount:,} exceeds maximum ${STIPEND_MAX:,}"
        )


def validate_salary_calculation_result(result: Dict[str, Any]) -> None:
    """
    Validate a complete salary calculation result.

    Ensures all fields are present and values are reasonable.

    Raises:
        SalaryValidationError: If result is invalid
    """
    required_fields = [
        "district", "school_year", "base_salary",
        "credited_experience", "lane", "total_salary"
    ]

    for field in required_fields:
        if field not in result:
            raise SalaryValidationError(f"Missing required field: {field}")

    # Validate base salary
    validate_salary_amount(
        result["base_salary"],
        result["district"],
        result["lane"],
        result["credited_experience"]
    )

    # Validate total salary (includes stipends)
    validate_salary_amount(
        result["total_salary"],
        result["district"],
        result["lane"],
        result["credited_experience"]
    )

    # Validate experience
    validate_experience_years(result["credited_experience"])

    # Validate stipends
    if "stipends" in result:
        for stipend in result["stipends"]:
            validate_stipend(stipend["name"], stipend["amount"])

    # Total must be >= base (stipends are additive)
    if result["total_salary"] < result["base_salary"]:
        raise SalaryValidationError(
            f"Total salary ${result['total_salary']:,} less than base "
            f"${result['base_salary']:,} - invalid calculation"
        )

    logger.info(
        f"Validated salary calculation: {result['district']} "
        f"${result['total_salary']:,}"
    )
