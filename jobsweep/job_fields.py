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


def _set_field(job: Any, name: str, value: Any) -> None:
    """Set a field on a JobListing or a dict, never raising.

    The write half of :func:`_field_of`: the salary resolver and the
    salary researcher both mutate postings in place, and each had its
    own copy of this. One home, one rule.
    """
    try:
        if isinstance(job, dict):
            job[name] = value
        else:
            setattr(job, name, value)
    except Exception:
        pass
