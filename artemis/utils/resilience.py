"""Resilience layer: circuit breaker, state persistence, anomaly detection."""

import json
import logging
from pathlib import Path
from datetime import datetime
from enum import Enum

logger = logging.getLogger(__name__)


class SourceHealth(Enum):
    """Source status tracking."""
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    CIRCUIT_BREAKER = "circuit_breaker"
    DISABLED = "disabled"


class ResilienceManager:
    """Circuit breaker, retry logic, state persistence, anomaly detection."""

    def __init__(self, vault_path: Path = None):
        self.vault_path = vault_path or Path("OneBoard_Vault")
        self.vault_path.mkdir(parents=True, exist_ok=True)
        self.state_file = self.vault_path / "harvest_state.json"
        self.health_file = self.vault_path / "source_health.json"
        self.anomaly_log = self.vault_path / "anomalies.jsonl"
        self.state = self._load_state()
        self.health = self._load_health()

    def _load_state(self) -> dict:
        """Load persistent harvest state (resume capability)."""
        if self.state_file.exists():
            try:
                return json.load(open(self.state_file))
            except Exception as e:
                logger.warning(f"Failed to load state: {e}")
                return {}
        return {
            "current_state": "idle",
            "current_district": None,
            "current_scraper": None,
            "start_time": None,
            "last_checkpoint": None,
        }

    def _load_health(self) -> dict:
        """Load source health metrics."""
        if self.health_file.exists():
            try:
                return json.load(open(self.health_file))
            except Exception as e:
                logger.warning(f"Failed to load health: {e}")
                return {}
        return {}

    def checkpoint(self, district: str, scraper: str, success: bool, doc_count: int = 0):
        """Save progress checkpoint (enables resume on crash)."""
        self.state["last_checkpoint"] = {
            "district": district,
            "scraper": scraper,
            "success": success,
            "doc_count": doc_count,
            "timestamp": datetime.now().isoformat(),
        }
        try:
            with open(self.state_file, 'w') as f:
                json.dump(self.state, f, indent=2)
        except Exception as e:
            logger.error(f"Failed to checkpoint: {e}")

    def record_source_failure(self, scraper: str, error: str):
        """Track scraper failures for circuit breaker."""
        if scraper not in self.health:
            self.health[scraper] = {
                "failures": 0,
                "last_failure": None,
                "status": SourceHealth.HEALTHY.value,
            }

        self.health[scraper]["failures"] += 1
        self.health[scraper]["last_failure"] = datetime.now().isoformat()

        if self.health[scraper]["failures"] >= 3:
            self.health[scraper]["status"] = SourceHealth.CIRCUIT_BREAKER.value
            logger.error(f"🚨 Circuit breaker tripped for {scraper}")

        try:
            with open(self.health_file, 'w') as f:
                json.dump(self.health, f, indent=2)
        except Exception as e:
            logger.error(f"Failed to save health: {e}")

    def record_success(self, scraper: str):
        """Reset failure count on success."""
        if scraper in self.health:
            self.health[scraper]["failures"] = 0
            self.health[scraper]["status"] = SourceHealth.HEALTHY.value
            try:
                with open(self.health_file, 'w') as f:
                    json.dump(self.health, f, indent=2)
            except Exception as e:
                logger.error(f"Failed to save health: {e}")

    def is_source_available(self, scraper: str) -> bool:
        """Check if scraper is available (not circuit-broken)."""
        if scraper not in self.health:
            return True
        status = self.health[scraper]["status"]
        if status == SourceHealth.CIRCUIT_BREAKER.value:
            logger.warning(f"⚠️  {scraper} is circuit-broken, skipping")
            return False
        return True

    def log_anomaly(self, district: str, anomaly_type: str, details: dict):
        """Log anomalies for manual review."""
        try:
            with open(self.anomaly_log, 'a') as f:
                f.write(json.dumps({
                    "timestamp": datetime.now().isoformat(),
                    "district": district,
                    "type": anomaly_type,
                    "details": details,
                }) + "\n")
        except Exception as e:
            logger.error(f"Failed to log anomaly: {e}")
        logger.warning(f"🚨 ANOMALY: {district} - {anomaly_type}")


class AnomalyDetector:
    """Detects silent failures (bad data that passes validation)."""

    @staticmethod
    def validate_salary_schedule_sanity(schedules: list[dict], district: str) -> list[str]:
        """Post-import validation: catch impossible data."""
        issues = []

        for sched in schedules:
            salaries = [s.get('salary_amount') for s in sched.get('rows', [])]
            if salaries and len(set(salaries)) == 1:
                issues.append(f"All salaries identical: ${salaries[0]}")

            for i in range(len(salaries) - 1):
                if salaries[i] and salaries[i+1]:
                    pct_change = abs(salaries[i+1] - salaries[i]) / salaries[i] * 100
                    if pct_change > 50:
                        issues.append(f"Suspicious salary jump: {pct_change:.0f}%")

            max_exp = max([r.get('experience_years', 0) for r in sched.get('rows', [])])
            if max_exp > 50:
                issues.append(f"Unreasonable max experience: {max_exp} years")

        return issues[:5]

    @staticmethod
    def validate_job_postings(postings: list[dict], district: str) -> list[str]:
        """Sanity checks on harvested job postings."""
        issues = []

        dates = [p.get('posted_date') for p in postings if p.get('posted_date')]
        if dates and len(set(dates)) <= max(1, len(dates) * 0.1):
            issues.append("All jobs posted same day (likely scrape error)")

        categories = [p.get('category') for p in postings if p.get('category')]
        if categories and len(set(categories)) == 1:
            issues.append(f"All jobs same category: {categories[0]}")

        for p in postings:
            if not p.get('title'):
                issues.append("Job without title")
                break

        return issues[:5]
