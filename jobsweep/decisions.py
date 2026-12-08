"""Recorded yes/no decisions on job titles: the filter learns from Aaron.

``data/jobsweep_decisions.json`` (gitignored, like the seen-state file) maps
a *normalized* title (see :func:`jobsweep.filters.normalize_title`) to::

    {"verdict": "target" | "other" | "drop", "reason": "...",
     "bucket": "school_admin" | "district_admin" | "curriculum_instruction",
     "date": "2026-12-07"}

Applied at the top of :func:`jobsweep.target.resolve_verdict` and
:func:`jobsweep.target.target_decision`, before the word tables: an exact
normalized-title match wins. Deterministic, reviewable, no ML — and the
replay test (``tests/jobsweep/test_decisions.py``) fails loudly if the
classifier ever stops producing a recorded verdict, instead of silently
re-dropping a title Aaron already ruled on.

The file is seeded with the decisions that drove the 2026-12-07 revival.
Entries the word tables already get right are belt-and-braces; entries the
tables get wrong are the reason this file exists.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

# Next to the seen-state file, and gitignored the same way.
DEFAULT_DECISIONS_PATH = Path(__file__).resolve().parent.parent / "data" / "jobsweep_decisions.json"

VERDICT_TARGET = "target"
VERDICT_OTHER = "other"
VERDICT_DROP = "drop"
VALID_VERDICTS = frozenset({VERDICT_TARGET, VERDICT_OTHER, VERDICT_DROP})

_cache: dict | None = None
_cache_path: str | None = None


def load_decisions(path: str | Path | None = None) -> dict:
    """Load the decisions file (cached by path). Missing / corrupt -> {}.

    Never raises: a bad decisions file must degrade to "no overrides",
    loudly logged, rather than taking the sweep down.
    """
    global _cache, _cache_path
    resolved = str(path or DEFAULT_DECISIONS_PATH)
    if _cache is not None and _cache_path == resolved:
        return _cache
    data: dict = {}
    try:
        raw = json.loads(Path(resolved).read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for key, entry in raw.items():
                if not isinstance(entry, dict):
                    continue
                if entry.get("verdict") not in VALID_VERDICTS:
                    logger.warning("Ignoring decisions entry %r: bad verdict.", key)
                    continue
                data[str(key)] = entry
        else:
            logger.warning("Decisions file %s is not a mapping — ignoring.", resolved)
    except FileNotFoundError:
        data = {}
    except Exception as exc:  # corrupt JSON, permissions, ...
        logger.warning("Could not read decisions file %s: %r — ignoring.", resolved, exc)
        data = {}
    _cache = data
    _cache_path = resolved
    return data


def clear_decisions_cache() -> None:
    """Drop the loader cache (tests that rewrite the file call this)."""
    global _cache, _cache_path
    _cache = None
    _cache_path = None


def lookup_decision(normalized_title: str, decisions: dict | None = None) -> dict | None:
    """The recorded decision for a normalized title, or None.

    ``decisions=None`` loads the default file; pass ``{}`` to disable
    overrides entirely (tests that need the bare tables do this).
    """
    if decisions is None:
        decisions = load_decisions()
    if not decisions:
        return None
    entry = decisions.get(str(normalized_title or "").strip())
    return entry if isinstance(entry, dict) else None
