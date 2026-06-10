"""Integration test: verify real_wage analysis with 2026 data range.

This tests the real-world scenario where someone requests a real-wage
analysis with a date range that touches 2026.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from web.services import comp_lab
from utils import tripwires


class TestCpi2026Integration:
    """Test that 2026 CPI data is available for real-wage analysis."""

    def test_salary_growth_analysis_2025_2026_window(self):
        """Verify _school_year_endpoint and _cpi_for_window work for 2026."""
        # This mimics the salary_growth_vs_peers analysis calling _cpi_for_window

        # First, verify the year parsing works
        sy_2025_2026 = "2025-2026"
        endpoint = comp_lab._school_year_endpoint(sy_2025_2026)
        assert endpoint == 2026

        # Reset tripwire throttle
        tripwires.reset("cpi_data_missing")

        # Call _cpi_for_window with a 2026 endpoint
        # This should NOT fire a tripwire since 2026 is now in the table
        with patch("utils.tripwires._slack_notify") as mock_slack:
            # Window: 2021 → 2026 (5 year window, typical)
            result = comp_lab._cpi_for_window(2021, 2026)
            # Should get a valid number (geometric mean of 2022-2026 rates)
            assert result is not None
            assert isinstance(result, float)
            assert result > 0  # Positive inflation rate
            # No tripwire should fire
            mock_slack.assert_not_called()

    def test_lifetime_ladder_with_2026_cpi(self):
        """Verify lifetime earnings analysis can use 2026 CPI for real-wage."""
        # Lifetime ladder analysis calls _cpi_for_window(year-5, year)
        # If year is 2026, that's (2021, 2026) — should work

        end_year = 2026
        start_year = end_year - 5  # 2021

        tripwires.reset("cpi_data_missing")

        with patch("utils.tripwires._slack_notify") as mock_slack:
            result = comp_lab._cpi_for_window(start_year, end_year)
            assert result is not None
            mock_slack.assert_not_called()

    def test_future_years_beyond_2026_still_alert(self):
        """Verify tripwire still fires for years beyond 2026 we don't have."""
        tripwires.reset("cpi_data_missing")

        with patch("utils.tripwires._slack_notify") as mock_slack:
            # Request 2020-2030; we have 2020-2026, missing 2027-2030
            result = comp_lab._cpi_for_window(2020, 2030)
            # Should still get a result (geometric mean of available)
            assert result is not None
            # But tripwire fires
            mock_slack.assert_called_once()
            call_args = mock_slack.call_args[0][0]
            assert "2027" in call_args
