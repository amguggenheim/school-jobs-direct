"""Shared job-field accessors: read a field off a dict or a JobListing.

Every module that touches a posting needs this, and each one had its own
copy with slightly different None / empty handling. One home, one rule:
a missing or None field yields the default, never an exception.
"""

from __future__ import annotations

from typing import Any


def _field_of(job: Any, name: str, default: Any = "") -> Any:
    """Read ``name`` off a JobListing-like object or a dict, never raising."""
    try:
        if isinstance(job, dict):
            value = job.get(name, default)
        else:
            value = getattr(job, name, default)
    except Exception:
        return default
    return default if value is None else value


def _text_of(job: Any, name: str) -> str:
    """String field, whitespace-collapsed."""
    try:
        return " ".join(str(_field_of(job, name, "")).split())
    except Exception:
        return ""
