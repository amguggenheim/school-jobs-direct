"""
Unit tests for salary validation service.

Run with: pytest tests/test_salary_validator.py
"""
import pytest
from web.services.salary_validator import (
    validate_salary_amount,
    validate_experience_years,
    validate_stipend,
    validate_salary_calculation_result,
    SalaryValidationError,
    SALARY_MIN,
    SALARY_MAX,
    EXPERIENCE_MAX
)


class TestSalaryAmountValidation:
    """Test salary amount validation."""

    def test_valid_salary(self):
        """Valid salary should not raise exception."""
        validate_salary_amount(
            amount=65000,
            district="Test District",
            lane="MA",
            experience=5
        )

    def test_salary_below_minimum(self):
        """Salary below minimum should raise error."""
        with pytest.raises(SalaryValidationError) as exc_info:
            validate_salary_amount(
                amount=10000,
                district="Test District",
                lane="BA",
                experience=0
            )
        assert "below minimum" in str(exc_info.value).lower()

    def test_salary_above_maximum(self):
        """Salary above maximum should raise error."""
        with pytest.raises(SalaryValidationError) as exc_info:
            validate_salary_amount(
                amount=500000,
                district="Test District",
                lane="PhD",
                experience=20
            )
        assert "above maximum" in str(exc_info.value).lower()

    def test_non_numeric_salary(self):
        """Non-numeric salary should raise error."""
        with pytest.raises(SalaryValidationError) as exc_info:
            validate_salary_amount(
                amount="fifty thousand",
                district="Test District",
                lane="MA",
                experience=5
            )
        assert "must be numeric" in str(exc_info.value).lower()


class TestExperienceValidation:
    """Test experience years validation."""

    def test_valid_experience(self):
        """Valid experience should not raise exception."""
        validate_experience_years(10)

    def test_negative_experience(self):
        """Negative experience should raise error."""
        with pytest.raises(SalaryValidationError) as exc_info:
            validate_experience_years(-5)
        assert "cannot be negative" in str(exc_info.value).lower()

    def test_excessive_experience(self):
        """Experience above maximum should raise error."""
        with pytest.raises(SalaryValidationError) as exc_info:
            validate_experience_years(75)
        assert "exceeds maximum" in str(exc_info.value).lower()


class TestStipendValidation:
    """Test stipend validation."""

    def test_valid_stipend(self):
        """Valid stipend should not raise exception."""
        validate_stipend("NBCT", 3000)

    def test_negative_stipend(self):
        """Negative stipend should raise error."""
        with pytest.raises(SalaryValidationError) as exc_info:
            validate_stipend("NBCT", -1000)
        assert "cannot be negative" in str(exc_info.value).lower()

    def test_excessive_stipend(self):
        """Stipend above maximum should raise error."""
        with pytest.raises(SalaryValidationError) as exc_info:
            validate_stipend("Huge Bonus", 50000)
        assert "exceeds maximum" in str(exc_info.value).lower()


class TestSalaryCalculationResultValidation:
    """Test complete salary calculation result validation."""

    def test_valid_result(self):
        """Valid result should not raise exception."""
        result = {
            "district": "Denver Public Schools",
            "school_year": "2025-26",
            "base_salary": 60000,
            "credited_experience": 5,
            "lane": "MA",
            "total_salary": 63000,
            "stipends": [{"name": "NBCT", "amount": 3000}],
            "notes": ""
        }
        validate_salary_calculation_result(result)

    def test_missing_required_field(self):
        """Missing required field should raise error."""
        result = {
            "district": "Test District",
            "school_year": "2025-26",
            # Missing base_salary
            "total_salary": 60000
        }
        with pytest.raises(SalaryValidationError) as exc_info:
            validate_salary_calculation_result(result)
        assert "missing required field" in str(exc_info.value).lower()

    def test_total_less_than_base(self):
        """Total salary less than base should raise error."""
        result = {
            "district": "Test District",
            "school_year": "2025-26",
            "base_salary": 60000,
            "credited_experience": 5,
            "lane": "MA",
            "total_salary": 50000,  # Less than base!
            "stipends": []
        }
        with pytest.raises(SalaryValidationError) as exc_info:
            validate_salary_calculation_result(result)
        assert "less than base" in str(exc_info.value).lower()


# Fixtures for integration testing
@pytest.fixture
def sample_valid_result():
    """Provide a valid salary calculation result for testing."""
    return {
        "district": "Cherry Creek School District",
        "school_year": "2025-2026",
        "base_salary": 65000,
        "credited_experience": 6,
        "lane": "MA+30",
        "total_salary": 67500,
        "stipends": [{"name": "NBCT", "amount": 2500}],
        "notes": "Experience capped at 6 years for new hires."
    }


@pytest.fixture
def sample_corrupted_result():
    """Provide a corrupted salary result for testing error handling."""
    return {
        "district": "Corrupted District",
        "school_year": "2025-26",
        "base_salary": 0,  # Invalid!
        "credited_experience": 5,
        "lane": "MA",
        "total_salary": 0,
        "stipends": []
    }
