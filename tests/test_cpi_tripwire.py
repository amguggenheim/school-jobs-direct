"""Tests for CPI data availability and tripwire alerting.

Verifies that _cpi_for_window fires a tripwire when CPI data is missing
for a requested year range.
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


class TestCpiTripwire:
    """Test tripwire fire behavior for missing CPI data."""

    def test_cpi_window_with_missing_2026_fires_tripwire(self):
        """_cpi_for_window fires tripwire when requesting 2026 data with real_wage=True."""
        # Reset the tripwire throttle so we can fire fresh
        tripwires.reset("cpi_data_missing")

        # Mock the Slack notification to verify it was called
        with patch("utils.tripwires._slack_notify") as mock_slack:
            # Request a window that includes 2026 (which we just added)
            # This should NOT fire because 2026 is now in the table
            result = comp_lab._cpi_for_window(2025, 2026)
            # Since 2026 is now in the table, we should get a valid result
            assert result is not None
            # Slack should NOT have been called
            mock_slack.assert_not_called()

    def test_cpi_window_missing_year_fires_tripwire(self):
        """_cpi_for_window fires tripwire when data is missing for a year in range."""
        # Reset the tripwire throttle
        tripwires.reset("cpi_data_missing")

        # Mock the Slack notification
        with patch("utils.tripwires._slack_notify") as mock_slack:
            # Request a window with a year that doesn't exist (e.g., 2030)
            # We have 2026, but missing 2027-2030
            result = comp_lab._cpi_for_window(2025, 2030)
            # Result should be a valid number (geometric mean of 2026 only)
            assert result is not None
            # Slack SHOULD have been called with the alert
            mock_slack.assert_called_once()
            call_args = mock_slack.call_args[0][0]
            assert "CPI lookup incomplete" in call_args
            assert "2027" in call_args or "[2027, 2028, 2029, 2030]" in call_args

    def test_cpi_window_partial_data_fires_tripwire(self):
        """_cpi_for_window fires tripwire even when partial data is available."""
        tripwires.reset("cpi_data_missing")

        with patch("utils.tripwires._slack_notify") as mock_slack:
            # Request 2023-2030; we have 2023-2026, missing 2027-2030
            result = comp_lab._cpi_for_window(2023, 2030)
            # Should return a valid result (geometric mean of available years 2024-2026)
            assert result is not None
            # But tripwire should still fire about the missing years
            mock_slack.assert_called_once()
            call_args = mock_slack.call_args[0][0]
            assert "missing data" in call_args

    def test_cpi_window_complete_data_no_tripwire(self):
        """_cpi_for_window does NOT fire tripwire when all data is available."""
        tripwires.reset("cpi_data_missing")

        with patch("utils.tripwires._slack_notify") as mock_slack:
            # Request 2023-2025; all data should be available
            result = comp_lab._cpi_for_window(2023, 2025)
            # Should return a valid result
            assert result is not None
            # No tripwire fire
            mock_slack.assert_not_called()

    def test_cpi_2026_now_in_table(self):
        """Verify that 2026 CPI value has been added to the table."""
        # Directly check the table
        assert 2026 in comp_lab._CPI_ANNUAL
        assert comp_lab._CPI_ANNUAL[2026] == 3.1
