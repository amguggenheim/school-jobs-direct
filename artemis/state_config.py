"""State-specific configuration abstraction for Artemis.

Supports per-state YAML configs with fallback to defaults.
Enables multi-state harvesting (Colorado, Kansas, Delaware, etc.) with
separate kill words, keywords, thresholds, and target years.
"""
from __future__ import annotations

from pathlib import Path
from dataclasses import dataclass, field
from typing import Optional
import yaml


@dataclass
class StateConfig:
    """State-specific Artemis configuration.

    Loaded from YAML in artemis/configs/{state}.yaml or initialized
    with sensible defaults. All fields are optional; unset values
    inherit application defaults.
    """
    state: str
    min_download_score: int = 250
    gemini_score_threshold: int = 400
    instant_win_score: int = 800
    web_discover_min_score: int = 100
    kill_words: list[str] = field(default_factory=lambda: [
        "job description",
        "position description",
        "parent letter",
    ])
    salary_keywords: list[str] = field(default_factory=lambda: [
        "salary",
        "compensation",
        "pay",
        "wage",
        "stipend",
        "schedule",
        "personnel",
        "certified",
        "licensed",
        "teacher pay",
        "teacher salary",
    ])
    cba_keywords: list[str] = field(default_factory=lambda: [
        "cba",
        "collective bargaining",
        "negotiated agreement",
        "master agreement",
        "master contract",
        "bargaining agreement",
        "labor agreement",
        "labor contract",
        "employment agreement",
        "employment contract",
        "teacher contract",
        "union contract",
        "union agreement",
        "working agreement",
        "mou",
        "memorandum of understanding",
    ])
    target_years: list[int] = field(default_factory=lambda: list(range(2019, 2027)))
    max_workers: int = 3

    def __post_init__(self):
        """Validate state name is non-empty."""
        if not self.state or not isinstance(self.state, str):
            raise ValueError("state must be a non-empty string")


def load_state_config(state: str) -> StateConfig:
    """Load state-specific config from YAML, falling back to defaults.

    Args:
        state: State name (e.g., "colorado", "kansas")

    Returns:
        StateConfig instance with values from YAML or defaults.

    Raises:
        ValueError: If YAML is malformed.
    """
    if not state or not isinstance(state, str):
        raise ValueError("state must be a non-empty string")

    config_path = Path(__file__).parent / "configs" / f"{state.lower()}.yaml"

    if config_path.exists():
        try:
            with open(config_path, "r") as f:
                data = yaml.safe_load(f) or {}
        except yaml.YAMLError as e:
            raise ValueError(f"Failed to parse {config_path}: {e}") from e

        # Ensure state is always set
        data.setdefault("state", state)

        # Filter to only recognized StateConfig fields
        from dataclasses import fields
        valid_fields = {f.name for f in fields(StateConfig)}
        filtered_data = {k: v for k, v in data.items() if k in valid_fields}

        return StateConfig(**filtered_data)
    else:
        # Fallback to defaults
        return StateConfig(state=state)


def merge_state_config(state_config: StateConfig, overrides: dict) -> StateConfig:
    """Merge a StateConfig with overrides (for testing or runtime tuning).

    Args:
        state_config: Base StateConfig instance.
        overrides: Dict of field names → values to override.

    Returns:
        New StateConfig with merged values.
    """
    from dataclasses import asdict, replace

    # Validate override keys
    valid_keys = {f.name for f in StateConfig.__dataclass_fields__.values()}
    invalid = set(overrides.keys()) - valid_keys
    if invalid:
        raise ValueError(f"Invalid StateConfig keys: {invalid}")

    return replace(state_config, **overrides)
