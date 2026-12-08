"""Salary display for one posting: ``format_salary``.

The parenthesised salary string — ``($95,000–$112,000)``,
``($42.50/hr)``, ``($99,687–$146,454 · schedule)`` — or ``""`` when the
posting states nothing and nothing resolved. The range itself is
formatted once, in ``salary_caches.format_money_range``; this keeps only
the job-record work — the ``salary_raw`` text fallback and the
``· schedule`` marker logic. It is imported by ``render.py``,
``export.py`` and the tests, so it is a shared utility, not a renderer.

Not to be confused with ``utils/salary.py:format_salary`` (a numbers
renderer taking min/max/period): same name, different signature, different
job. The shared name is a confusion risk worth this paragraph, not a
refactor.
"""

from __future__ import annotations

import html
import logging
import math
from typing import Any

from .job_fields import _field_of
from .salary_caches import display_marker_for_basis, format_money_range

logger = logging.getLogger(__name__)

# Longest salary string we will display.
MAX_SALARY_CHARS = 60

# ---------------------------------------------------------------------------
# Salary
# ---------------------------------------------------------------------------

# Markers that tell us the figure is a rate, not an annual salary. Keeping the
# unit visible is the honest option — annualizing would invent a number.
_HOURLY_MARKERS = ("per hour", "/hour", "/hr", "hourly", "an hour")
_DAILY_MARKERS = ("per day", "/day", "daily", "per diem", "a day")


def _as_number(raw: Any) -> float | None:
    """Coerce to a usable positive finite number, else ``None``.

    Zero is treated as unknown on purpose: platforms with a salary column use
    ``0`` as their "not provided" placeholder, and rendering ``($0)`` would be
    worse than rendering nothing.
    """
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if math.isnan(value) or math.isinf(value) or value <= 0:
        return None
    return value


def _clean_salary_text(raw: str) -> str:
    """Collapse whitespace, unescape entities, truncate to the display cap."""
    text = html.unescape(str(raw))
    text = " ".join(text.split())
    # Trim punctuation that reads as noise at the end of a parenthetical.
    text = text.strip(" .,;:-–—|/")
    if len(text) > MAX_SALARY_CHARS:
        text = text[: MAX_SALARY_CHARS - 1].rstrip() + "…"
    return text


def format_salary(job: Any) -> str:
    """Return the parenthesised salary display string, or ``""`` if unknown.

    The range itself is formatted once, in
    ``salary_caches.format_money_range``; this keeps only the job-record
    work — the ``salary_raw`` text fallback and the ``· schedule`` marker
    logic. Resolution order:

    1. ``salary_min`` / ``salary_max`` when either is a usable positive number
    2. ``salary_raw`` when it is a non-empty string
    3. nothing — return ``""``

    Fields are read with ``getattr``-style access and defaults, so this works
    today against the current ``storage.models.JobListing`` (which has no
    salary fields at all) and keeps working unchanged once the scraper agent
    adds them.

    **Nothing is ever inferred.** No estimating from a salary schedule, no
    interpolating from a similar role, no carrying a figure over from another
    district, no annualizing an hourly rate. If the posting did not state a
    number this returns ``""`` and the digest shows no parenthetical at all —
    not ``(N/A)``, not ``(—)``. Every figure the user sees came from the
    posting itself.

    The one exception is a schedule *lookup* (jobsweep.salary_lookup): when
    the posting stated a pay grade instead of dollars, the enrichment stage
    resolves that grade against the district's own published schedule and
    records the source in ``salary_source``. That is not an estimate — it
    is the district's published range for that exact grade — but it is
    still marked: a resolved figure renders with a marker naming its basis
    (``· schedule`` for a schedule lookup, ``· public data`` for a
    district's own published range for the role, ``· district avg`` for a
    district's own ISBE average, shown as ``avg $X`` and never as a
    range), so a reader can always tell it from a posting-stated figure.
    A figure with no source and no posting text still renders nothing.

    Examples::

        ($95,000–$112,000)                   annual range
        ($95,000)                            single annual figure
        ($42.50/hr)                          hourly rate, unit preserved
        ($99,687–$146,454 · schedule)        schedule-resolved range
        (Per administrator salary schedule)  unparsed source text, cleaned
    """
    try:
        raw_text = str(_field_of(job, "salary_raw", "") or "")
        lowered = raw_text.casefold()
        # `salary_period` is authoritative when the parser set it: it is read
        # from what the posting actually said. Sniffing `salary_raw` for unit
        # words is only a fallback, and it silently failed for "Pay:
        # $42.50/hour" — the period was known but never consulted, so an
        # hourly rate rendered as "($42)", losing both the unit and the cents.
        period = str(_field_of(job, "salary_period", "") or "").casefold()
        if period in ("hour", "hourly", "hr"):
            unit = "/hr"
        elif period in ("day", "daily"):
            unit = "/day"
        elif period in ("year", "yearly", "annual", "annually"):
            unit = ""
        elif any(marker in lowered for marker in _HOURLY_MARKERS):
            unit = "/hr"
        elif any(marker in lowered for marker in _DAILY_MARKERS):
            unit = "/day"
        else:
            unit = ""

        low = _as_number(_field_of(job, "salary_min", None))
        high = _as_number(_field_of(job, "salary_max", None))
        # Resolved figures (jobsweep.salary_lookup) carry their source and
        # no posting-stated text; mark them by basis so they are never
        # mistaken for a figure the posting itself printed. A district
        # average renders as "avg $X", never as a range.
        basis = str(_field_of(job, "salary_basis", "") or "").strip()
        resolved = bool(str(_field_of(job, "salary_source", "") or "").strip()) and not raw_text.strip()
        if basis == "public-average" and low is not None:
            return f"({format_money_range(low, None, period, basis)} · district avg)"
        marker = display_marker_for_basis(basis) if resolved else ""
        if resolved and not marker:
            # Records written before the basis field existed carry a source
            # but no basis; those were schedule lookups.
            marker = " · schedule"

        # The unit was settled above from the posting's period or its raw
        # text; hand the helper the canonical period for that unit.
        range_period = "hour" if unit == "/hr" else "day" if unit == "/day" else ""
        if low is not None and high is not None:
            return f"({format_money_range(low, high, range_period)}{marker})"

        single = low if low is not None else high
        if single is not None:
            return f"({format_money_range(single, None, range_period)}{marker})"

        cleaned = _clean_salary_text(raw_text) if raw_text.strip() else ""
        if cleaned:
            return f"({cleaned})"
        return ""
    except Exception as exc:  # pragma: no cover - salary must never break a digest
        logger.warning("format_salary failed (%r) — omitting salary.", exc)
        return ""


