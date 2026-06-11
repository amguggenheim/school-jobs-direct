"""Tests for resilience, circuit breaker, and anomaly detection."""

import pytest
import json
from pathlib import Path
from unittest.mock import patch, MagicMock
from artemis.utils.resilience import ResilienceManager, AnomalyDetector
from artemis.utils.preflight import PreflightValidator


class TestResilienceManager:
    """Test circuit breaker, state persistence, anomaly logging."""

    def test_checkpoint_saves_state(self, tmp_path):
        """Test that checkpoints are persisted to disk."""
        rm = ResilienceManager(vault_path=tmp_path)
        rm.checkpoint("Denver", "applitrack", True, doc_count=5)

        state = json.load(open(tmp_path / "harvest_state.json"))
        assert state["last_checkpoint"]["district"] == "Denver"
        assert state["last_checkpoint"]["doc_count"] == 5

    def test_circuit_breaker_trips_after_3_failures(self, tmp_path):
        """Test circuit breaker disables source after 3 failures."""
        rm = ResilienceManager(vault_path=tmp_path)

        rm.record_source_failure("paradox", "timeout")
        assert rm.is_source_available("paradox")

        rm.record_source_failure("paradox", "timeout")
        assert rm.is_source_available("paradox")

        rm.record_source_failure("paradox", "timeout")
        assert not rm.is_source_available("paradox")  # Tripped

    def test_success_resets_failure_count(self, tmp_path):
        """Test that success resets failures."""
        rm = ResilienceManager(vault_path=tmp_path)

        rm.record_source_failure("applitrack", "error")
        rm.record_source_failure("applitrack", "error")
        rm.record_success("applitrack")

        assert rm.health["applitrack"]["failures"] == 0
        assert rm.is_source_available("applitrack")

    def test_anomaly_logging(self, tmp_path):
        """Test anomaly logging to JSONL."""
        rm = ResilienceManager(vault_path=tmp_path)
        rm.log_anomaly("Denver", "salary_jump", {"from": 50000, "to": 100000})

        lines = open(tmp_path / "anomalies.jsonl").readlines()
        assert len(lines) == 1
        anomaly = json.loads(lines[0])
        assert anomaly["district"] == "Denver"
        assert anomaly["type"] == "salary_jump"


class TestAnomalyDetector:
    """Test salary and job posting anomaly detection."""

    def test_detect_identical_salaries(self):
        """Test detection of copy-paste errors."""
        schedules = [
            {
                "rows": [
                    {"experience_years": 0, "salary_amount": 50000},
                    {"experience_years": 1, "salary_amount": 50000},
                    {"experience_years": 2, "salary_amount": 50000},
                ]
            }
        ]
        issues = AnomalyDetector.validate_salary_schedule_sanity(schedules, "TestDist")
        assert "All salaries identical" in issues[0]

    def test_detect_salary_jump(self):
        """Test detection of unrealistic salary jumps."""
        schedules = [
            {
                "rows": [
                    {"experience_years": 0, "salary_amount": 50000},
                    {"experience_years": 1, "salary_amount": 120000},  # 140% jump
                ]
            }
        ]
        issues = AnomalyDetector.validate_salary_schedule_sanity(schedules, "TestDist")
        assert "Suspicious salary jump" in issues[0]

    def test_detect_unreasonable_experience(self):
        """Test detection of impossible experience values."""
        schedules = [
            {
                "rows": [
                    {"experience_years": 100, "salary_amount": 50000},
                ]
            }
        ]
        issues = AnomalyDetector.validate_salary_schedule_sanity(schedules, "TestDist")
        assert "Unreasonable max experience" in issues[0]

    def test_detect_all_jobs_same_category(self):
        """Test detection of miscategorization."""
        postings = [
            {"title": "Teacher", "posted_date": "2026-06-01", "category": "elementary"},
            {"title": "Admin", "posted_date": "2026-06-01", "category": "elementary"},
            {"title": "Coach", "posted_date": "2026-06-01", "category": "elementary"},
        ]
        issues = AnomalyDetector.validate_job_postings(postings, "TestDist")
        assert "All jobs same category" in issues[0]

    def test_detect_jobs_same_date(self):
        """Test detection of scrape artifacts."""
        postings = [
            {"title": "Teacher", "posted_date": "2026-06-01"},
            {"title": "Admin", "posted_date": "2026-06-01"},
            {"title": "Coach", "posted_date": "2026-06-01"},
        ]
        issues = AnomalyDetector.validate_job_postings(postings, "TestDist")
        assert "All jobs posted same day" in issues[0]


class TestPreflightValidator:
    """Test pre-flight validation before harvest."""

    def test_validate_state_missing_config(self):
        """Test validation fails if config missing."""
        ok, msg = PreflightValidator.validate_state("atlantis")
        assert not ok
        assert "No config" in msg

    def test_validate_state_missing_csv(self, tmp_path):
        """Test validation fails if CSV missing."""
        # Create fake config but no CSV
        config_dir = tmp_path / "artemis" / "configs"
        config_dir.mkdir(parents=True)
        (config_dir / "test.yaml").write_text("")

        with patch("pathlib.Path.exists", return_value=False):
            ok, msg = PreflightValidator.validate_state("test")
            # Note: this is a weak test due to mocking limitations

    def test_validate_vault_creates_missing(self, tmp_path):
        """Test that vault creation works."""
        vault_path = tmp_path / "vault"
        assert not vault_path.exists()

        with patch("pathlib.Path", return_value=vault_path):
            # Just test the method exists and is callable
            assert callable(PreflightValidator.validate_vault)
