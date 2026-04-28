"""Canonical date handling for job listings.

Scrapers produce `posted_date` in several formats: ISO (`2026-04-15`), US
slash (`4/15/2026`), long-form (`April 15, 2026`), .NET (`/Date(ms)/`),
relative ("Posted 7 Days Ago"), and sometimes raw datetime objects.
Downstream consumers — Slack alerts, SQL, the daily email, admin
dashboard — had to parse all of these inline, which is exactly where
tonight's datetime-subscript crash came from.

This module normalizes everything to ISO `YYYY-MM-DD` at the `JobListing`
boundary, and provides a single parser for consumers that need a
`datetime` (sorting / comparison). Anything unparseable becomes `""`
rather than propagating a silently-bad value.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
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

    # Relative formats from Academy District 20 (and any other ATS that uses
    # the same pattern): "Posted Today", "Posted Yesterday", "Posted N Days
    # Ago", "Posted 30+ Days Ago". Without this branch, these strings fall
    # through every parser, return "", and downstream the SQL coalesce falls
    # back to first_seen — which is what triggered the zombie-sweep
    # over-deactivation alert.
    relative = _parse_relative_posted(s)
    if relative:
        return relative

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


_RELATIVE_DAYS_RE = re.compile(
    r"^posted\s+(\d+)\s*\+?\s*days?\s+ago$",
    re.IGNORECASE,
)


def _parse_relative_posted(s: str) -> str:
    """Parse 'Posted Today', 'Posted Yesterday', 'Posted N Days Ago',
    'Posted 30+ Days Ago' to ISO YYYY-MM-DD using *today* as the anchor.

    The "30+" form is treated as exactly 30 days for sweeping purposes —
    we don't know the actual age but 30+ is sufficient. Returns "" on
    no match.
    """
    low = s.strip().lower()
    if not low.startswith("posted"):
        return ""
    today = datetime.now(tz=timezone.utc).date()
    if low in ("posted today", "posted just now"):
        return today.isoformat()
    if low == "posted yesterday":
        return (today - timedelta(days=1)).isoformat()
    m = _RELATIVE_DAYS_RE.match(low)
    if m:
        try:
            days = int(m.group(1))
            return (today - timedelta(days=days)).isoformat()
        except ValueError:
            return ""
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
