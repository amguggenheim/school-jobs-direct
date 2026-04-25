"""Load and parse configuration files."""

from __future__ import annotations

import hashlib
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


# Common English suffix forms that get auto-generated when an exclusion
# pattern ends with `+`. Examples:
#   !tutor+  → !tutor, !tutors, !tutoring (drops 'ored' as not a real form)
#   !facilitator+ → !facilitator, !facilitators
# Order is "longer suffix first" so the regex compiler hits the longer match.
_SUFFIX_FORMS = ("ing", "ed", "s")


def _expand_suffix_marker(term: str) -> list[str]:
    """If `term` ends with `+`, expand it into the bare form plus common
    suffix variants. Otherwise return [term] unchanged.

    Authors mark high-frequency exclusion roots with a trailing `+`:
        !tutor+    → tutor, tutors, tutoring, tutored
    Patterns where suffix matching would over-match (e.g. nouns whose
    plural collides with a different word) just leave the `+` off.
    """
    if not term.endswith("+"):
        return [term]
    root = term[:-1].rstrip()
    if not root:
        return []
    out = [root]
    for suf in _SUFFIX_FORMS:
        # Skip "tutoring" → already 'ing' suffix; skip "tutoreds" doubles.
        if root.endswith(suf):
            continue
        # E-drop rule: words ending in 'e' drop it before -ing / -ed
        # (substitute → substituting, not substituteing).
        if suf in ("ing", "ed") and root.endswith("e"):
            out.append(root[:-1] + suf)
        else:
            out.append(root + suf)
    return out


def load_job_titles(filepath: str) -> dict[str, list[str]]:
    """Load job titles grouped by category from the # headers.

    Lines starting with ! are exclusion terms stored under the "_exclusions" key.
    A job matching an exclusion won't be included even if it matches a search term.

    A trailing `+` on an exclusion line opts into automatic suffix expansion:
        !tutor+   → tutor, tutors, tutoring, tutored
    Useful for high-frequency roots that take regular English suffixes;
    omit the `+` when you want a literal match only.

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
            raw = stripped[1:].strip().lower()
            for term in _expand_suffix_marker(raw):
                exclusions.append(term)
        else:
            if current_category not in categories:
                categories[current_category] = []
            categories[current_category].append(stripped.lower())

    if exclusions:
        categories["_exclusions"] = exclusions

    return categories


def hash_categories_by_section(categories: dict[str, list[str]]) -> dict[str, str]:
    """Compute a stable hash per section in a loaded job_titles config.

    Used to drive per-section cache invalidation: a cached categorization
    decision is stale if the section its deciding pattern came from has
    changed since the decision was made.

    Sorting normalizes against reordering — only the *set* of patterns in a
    section changes the hash. Comments / blank lines don't appear here
    because load_job_titles already strips them, so trivial documentation
    cleanup won't blow away the cache.
    """
    out: dict[str, str] = {}
    for section, terms in categories.items():
        joined = "\n".join(sorted(t.strip().lower() for t in terms))
        out[section] = hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]
    return out


def find_pattern_section(
    pattern: str,
    categories: dict[str, list[str]],
) -> str | None:
    """Return the section name that contains a given pattern, or None.

    For exclusions, pass the bare term (without the '!' prefix) — they live
    under '_exclusions'.
    """
    needle = pattern.strip().lower()
    for section, terms in categories.items():
        if needle in terms:
            return section
    return None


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
