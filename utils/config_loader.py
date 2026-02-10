"""Load and parse configuration files."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import yaml


def _substitute_env_vars(value: str) -> str:
    """Replace ${VAR_NAME} with environment variable values."""
    def replacer(match):
        var_name = match.group(1)
        return os.environ.get(var_name, "")
    return re.sub(r"\$\{(\w+)\}", replacer, value)


def _walk_and_substitute(obj: Any) -> Any:
    """Recursively substitute env vars in all string values."""
    if isinstance(obj, str):
        return _substitute_env_vars(obj)
    elif isinstance(obj, dict):
        return {k: _walk_and_substitute(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [_walk_and_substitute(item) for item in obj]
    return obj


def load_text_list(filepath: str) -> list[str]:
    """Load a text file into a list of non-empty, non-comment lines."""
    path = Path(filepath)
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {filepath}")
    lines = []
    for line in path.read_text().splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            lines.append(stripped)
    return lines


def load_job_titles(filepath: str) -> dict[str, list[str]]:
    """Load job titles grouped by category from the # headers.

    Lines starting with ! are exclusion terms stored under the "_exclusions" key.
    A job matching an exclusion won't be included even if it matches a search term.

    Returns: {"executive": ["superintendent", ...], "_exclusions": ["secretary", ...]}
    """
    path = Path(filepath)
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {filepath}")

    categories: dict[str, list[str]] = {}
    exclusions: list[str] = []
    current_category = "uncategorized"

    for line in path.read_text().splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            # Convert "# Senior Admin" -> "senior_admin"
            cat_name = stripped.lstrip("#").strip().lower().replace(" ", "_")
            current_category = cat_name
            if current_category not in categories:
                categories[current_category] = []
        elif stripped.startswith("!"):
            exclusions.append(stripped[1:].strip().lower())
        else:
            if current_category not in categories:
                categories[current_category] = []
            categories[current_category].append(stripped.lower())

    if exclusions:
        categories["_exclusions"] = exclusions

    return categories


def load_yaml(filepath: str) -> dict:
    """Load a YAML file with environment variable substitution."""
    path = Path(filepath)
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {filepath}")
    with open(path) as f:
        data = yaml.safe_load(f)
    return _walk_and_substitute(data) if data else {}


def load_enabled_districts(districts_file: str, registry_file: str) -> list[dict]:
    """Cross-reference districts.txt with district_registry.yaml.

    Returns a list of district config dicts for enabled districts only.
    """
    enabled_names = load_text_list(districts_file)
    registry = load_yaml(registry_file)
    all_districts = registry.get("districts", {})

    enabled = []
    for name in enabled_names:
        if name in all_districts:
            entry = all_districts[name].copy()
            entry["name"] = name
            enabled.append(entry)
        else:
            raise ValueError(
                f"District '{name}' is listed in districts.txt but not found "
                f"in district_registry.yaml"
            )
    return enabled
