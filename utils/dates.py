"""Canonical date handling for job listings.

Scrapers produce `posted_date` in several formats: ISO (`2026-04-15`), US
slash (`4/15/2026`), long-form (`April 15, 2026`), .NET (`/Date(ms)/`),
and sometimes raw datetime objects. Downstream consumers — Slack alerts,
SQL, the daily email, admin dashboard — had to parse all of these
inline, which is exactly where tonight's datetime-subscript crash came
from.

This module normalizes everything to ISO `YYYY-MM-DD` at the `JobListing`
boundary, and provides a single parser for consumers that need a
`datetime` (sorting / comparison). Anything unparseable becomes `""`
rather than propagating a silently-bad value.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

_DATETIME_FORMATS = (
    "%Y-%m-%dT%H:%M:%S.%fZ",
    "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%SZ",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
)

_DATE_FORMATS = (
    "%Y-%m-%d",
    "%m/%d/%Y",
    "%m-%d-%Y",
    "%B %d, %Y",
    "%b %d, %Y",
    "%d %B %Y",
    "%d %b %Y",
)


def normalize_posted_date(raw: Any) -> str:
    """Return canonical ``YYYY-MM-DD`` for any supported input, else ``""``.

    Handles: `datetime` / `date` objects, ISO strings, US slash, long-form
    month names, `.NET /Date(ms)/`, and empty/None. Unparseable input
    yields ``""``.
    """
    if raw is None:
        return ""
    if isinstance(raw, datetime):
        return raw.date().isoformat()
    if isinstance(raw, date):
        return raw.isoformat()

    s = str(raw).strip()
    if not s:
        return ""

    if s.startswith("/Date(") and s.endswith(")/"):
        try:
            payload = s[6:-2]
            for sep in ("+", "-"):
                if sep in payload[1:]:
                    payload = payload.split(sep, 1)[0] if payload[0] != "-" else payload
                    break
            ms = int(payload)
            return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).date().isoformat()
        except (ValueError, OverflowError, OSError):
            return ""

    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        pass

    for fmt in _DATETIME_FORMATS:
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue

    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue

    return ""


def parse_posted_date(raw: Any) -> datetime | None:
    """Parse to a UTC-naive-aware datetime, or ``None`` if unparseable.

    Used for chronological sorting. Callers that need an ISO string
    should use `normalize_posted_date` instead.
    """
    iso = normalize_posted_date(raw)
    if not iso:
        return None
    return datetime.strptime(iso, "%Y-%m-%d").replace(tzinfo=timezone.utc)
