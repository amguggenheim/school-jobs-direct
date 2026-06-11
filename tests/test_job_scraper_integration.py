"""End-to-end integration tests for job scraper orchestrator with state + ATS detection."""

import subprocess
import sys
import pytest
from unittest.mock import patch, MagicMock
from pathlib import Path


class TestJobScraperOrchestrator:
    """Integration tests for job scraper with multi-state + ATS auto-detection."""

    def test_default_state_is_colorado(self):
        """Test that default --state is colorado."""
        result = subprocess.run(
            [sys.executable, "scrapers/orchestrator.py", "--dry-run"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, f"stderr: {result.stderr}"
        assert "COLORADO" in result.stdout

    def test_state_flag_kansas(self):
        """Test --state kansas works."""
        result = subprocess.run(
            [sys.executable, "scrapers/orchestrator.py", "--state", "kansas", "--dry-run"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, f"stderr: {result.stderr}"
        assert "KANSAS" in result.stdout
        assert "districts to harvest" in result.stdout.lower()

    def test_state_flag_massachusetts(self):
        """Test --state massachusetts works."""
        result = subprocess.run(
            [sys.executable, "scrapers/orchestrator.py", "--state", "massachusetts", "--dry-run"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, f"stderr: {result.stderr}"
        assert "MASSACHUSETTS" in result.stdout

    def test_single_district_filter(self):
        """Test --state + --district narrows to one district."""
        result = subprocess.run(
            [
                sys.executable,
                "scrapers/orchestrator.py",
                "--state",
                "colorado",
                "--district",
                "Denver Public Schools",
                "--dry-run",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, f"stderr: {result.stderr}"
        assert "1" in result.stdout  # 1 district

    def test_ats_detection_report(self):
        """Test that ATS detection generates a report."""
        result = subprocess.run(
            [sys.executable, "scrapers/orchestrator.py", "--state", "colorado", "--dry-run"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, f"stderr: {result.stderr}"
        assert "DETECTED ATS PLATFORMS" in result.stdout
        assert "ENABLED SCRAPERS" in result.stdout

    def test_unknown_state_fails_gracefully(self):
        """Test unknown state returns error."""
        result = subprocess.run(
            [sys.executable, "scrapers/orchestrator.py", "--state", "atlantis", "--dry-run"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 1
        assert "not found" in result.stdout.lower()

    def test_scraper_selection_by_ats(self):
        """Test correct scrapers map to ATS platforms."""
        from scrapers.orchestrator import get_scrapers_for_ats

        assert get_scrapers_for_ats("applitrack") == ["applitrack"]
        assert get_scrapers_for_ats("workday") == ["workday"]
        assert get_scrapers_for_ats("paradox") == ["paradox"]
        assert get_scrapers_for_ats("unknown") == ["generic_html"]
        assert get_scrapers_for_ats("jazzhr") == ["jazzhr"]

    def test_orchestrator_help(self):
        """Test --help displays usage."""
        result = subprocess.run(
            [sys.executable, "scrapers/orchestrator.py", "--help"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0
        assert "--state" in result.stdout
        assert "--district" in result.stdout
        assert "--dry-run" in result.stdout
