"""Pre-flight checks before harvesting."""

import logging
from pathlib import Path

logger = logging.getLogger(__name__)


class PreflightValidator:
    """Ensure system is ready before harvest."""

    @staticmethod
    def validate_state(state: str) -> tuple[bool, str]:
        """Check if state is configured and ready."""
        config_path = Path(f"artemis/configs/{state.lower()}.yaml")
        if not config_path.exists():
            return False, f"No config for {state}"

        csv_path = Path(f"data/{state.lower()}_districts.csv")
        if not csv_path.exists():
            return False, f"No districts CSV for {state}"

        return True, "Ready"

    @staticmethod
    def validate_vault() -> tuple[bool, str]:
        """Check vault directory is writable."""
        vault_path = Path("OneBoard_Vault")
        if not vault_path.exists():
            vault_path.mkdir(parents=True)

        try:
            test_file = vault_path / ".preflight_test"
            test_file.write_text("test")
            test_file.unlink()
            return True, "Vault ready"
        except Exception as e:
            return False, f"Vault not writable: {e}"

    @staticmethod
    def validate_all(state: str) -> tuple[bool, list[str]]:
        """Run all pre-flight checks."""
        issues = []

        ok, msg = PreflightValidator.validate_state(state)
        if not ok:
            issues.append(msg)

        ok, msg = PreflightValidator.validate_vault()
        if not ok:
            issues.append(msg)

        return len(issues) == 0, issues
