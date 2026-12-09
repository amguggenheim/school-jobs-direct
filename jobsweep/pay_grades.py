"""Pay-grade parsing and the leadership signal for a grade label.

Pure text functions, no file I/O: parse the grade label out of
posting text (:func:`extract_pay_grade`) and read the leadership
signal off it (:func:`grade_signal`, :func:`grade_signal_for`).
This is the part the filter layer reads (``grade_signal_for`` is
consulted during classification); the dollars live in
:mod:`jobsweep.salary_caches` and the pipeline stage in
:mod:`jobsweep.salary_lookup`.

The admin branch goes through the filter's detector
(``filters.admin_pay_grade_match``): one definition of "admin
grade" for the whole sweep, so the classifier and the resolver
can never disagree about a grade. What is left here is only the
ESP branch — the support-schedule grades the filter does not
care about."""

from __future__ import annotations

import logging
import re
from typing import Any

from .filters import admin_pay_grade_match, admin_pay_grade_matches, is_admin_pay_grade
from .job_fields import _field_of

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Signals
# ---------------------------------------------------------------------------

SIGNAL_ADMIN = "admin"
SIGNAL_SUPPORT = "support"
SIGNAL_CERTIFIED = "certified"
SIGNAL_CLASSIFIED = "classified"
SIGNAL_UNKNOWN = "unknown"


#: The grade families that indicate a leadership-level role. An admin grade
#: means the district pays the role on its administrator schedule.
ADMIN_GRADE_PREFIXES = ("ADMIN", "ATP", "APT", "ADM-")

#: Certified-schedule pointer phrases. No grade, so the resolver returns the
#: whole certified span (marked as a span in the cache entry).
_CERTIFIED_PHRASES = (
    "certified/licensed salary schedule",
    "certified salary schedule",
    "licensed salary schedule",
    "certified/licensed schedule",
)

# ---------------------------------------------------------------------------
# Grade parsing
# ---------------------------------------------------------------------------
#
# The admin branch goes through the filter's detector
# (filters.admin_pay_grade_match): one definition of "admin grade" for the
# whole sweep, so the classifier and the resolver can never disagree about
# a grade. What is left here is only the ESP branch — the support-schedule
# grades the filter does not care about.

_ESP_GRADE_PATTERNS: tuple[re.Pattern, ...] = (
    # "Grade ESP08" / "ESP11"
    re.compile(r"grade\s*[:\-]?\s*(ESP\s*-?\s*0*(\d{1,2}))", re.IGNORECASE),
    # Bare grade codes, last resort.
    re.compile(r"\b(ESP\s*-?\s*0*(\d{1,2}))\b", re.IGNORECASE),
)

# A classified hourly grade with its own stated rate, e.g. Littleton
# AppliTrack "STARTING SALARY: Grade 4, $19.41/hour". The posting states
# its own dollars, so there is nothing to resolve — but the grade is still
# a signal (classified, non-leadership).
_CLASSIFIED_HOURLY_RE = re.compile(
    r"grade\s*0*(\d{1,2})\s*,\s*\$\s*[\d,]+(?:\.\d+)?\s*/\s*hour", re.IGNORECASE
)


def _normalise_grade(family: str, number: str) -> str:
    """Canonical grade label for a parsed (family, number) pair."""
    n = int(number)
    if family == "ADMIN":
        return f"ADMIN{n:02d}"
    if family == "ESP":
        return f"ESP{n:02d}"
    if family == "ADM-":
        return f"ADM-{n:02d}"
    if family == "ATP":
        return f"ATP {n}"
    return f"{family}{n}"


def _canonical_admin_grade(match_text: str) -> str | None:
    """Canonical cache label for a grade the filter already matched.

    The match is a raw span like ``"ADMIN09"``, ``"APT 3"`` or
    ``"ADM-04"``; the label is the cache spelling (``"ADMIN09"``,
    ``"ATP 3"``, ``"ADM-04"`` — Aurora's schedule is ATP while its
    postings write APT). Splitting letters from digits is enough: the
    filter already decided this span is an admin grade, so this only
    re-spells it, it never re-detects.
    """
    compact = re.sub(r"[\s-]+", "", match_text).upper()
    letters = compact.rstrip("0123456789")
    digits = compact[len(letters):]
    family = {"ADMIN": "ADMIN", "APT": "ATP", "ATP": "ATP", "ADM": "ADM-"}.get(letters)
    if family is None or not digits:
        return None
    return _normalise_grade(family, digits)


def extract_pay_grade(text: str | None, district: str | None = None) -> str | None:
    """Parse the pay-grade label out of posting text, or ``None``.

    Returns the canonical label (``"ADMIN04"``, ``"ESP08"``, ``"ATP 3"``,
    ``"ADM-04"``), ``"CERTIFIED"`` when the posting points at the
    certified/licensed schedule with no grade, or ``None`` when no grade
    is present. ``district`` is accepted for future district-specific
    patterns and is currently unused.

    The grade governs over the Oracle range field: Cherry Creek's Middle
    School AP shows Range 2 with Grade ADMIN03, and the official schedule
    puts a Middle School AP on Range 3, so "Range 9, Grade ADMIN09"
    yields ADMIN09, never "9".
    """
    if not text:
        return None
    admin_match = admin_pay_grade_match(str(text))
    if admin_match:
        label = _canonical_admin_grade(admin_match)
        if label is not None:
            return label
    for pattern in _ESP_GRADE_PATTERNS:
        match = pattern.search(str(text))
        if match:
            return _normalise_grade("ESP", match.group(2))
    if _CLASSIFIED_HOURLY_RE.search(str(text)):
        return "CLASSIFIED"
    if any(phrase in str(text).casefold() for phrase in _CERTIFIED_PHRASES):
        return "CERTIFIED"
    return None


def find_pay_grades(text: str | None, district: str | None = None) -> list[str]:
    """Every distinct pay-grade label named in `text`, in document order.

    Same branches as :func:`extract_pay_grade`, but nothing is returned
    early: a list page carries several postings' grades, and the first
    one is usually another job's grade. The salary researcher trusts a
    page only when this returns exactly one grade (and learns nothing
    from a page with several). ``district`` is accepted for future
    district-specific patterns and is currently unused.
    """
    if not text:
        return []
    found: list[str] = []

    def _add(label: str | None) -> None:
        if label and label not in found:
            found.append(label)

    for span in admin_pay_grade_matches(text):
        _add(_canonical_admin_grade(span))
    for pattern in _ESP_GRADE_PATTERNS:
        for match in pattern.finditer(str(text)):
            _add(_normalise_grade("ESP", match.group(2)))
    if _CLASSIFIED_HOURLY_RE.search(str(text)):
        _add("CLASSIFIED")
    if any(phrase in str(text).casefold() for phrase in _CERTIFIED_PHRASES):
        _add("CERTIFIED")
    return found


def grade_signal(grade: str | None) -> str:
    """Leadership signal for a grade label (see module docstring).

    ``"admin"`` = administrator-schedule grade (leadership-level);
    ``"support"`` = ESP/support-schedule grade (hourly, non-exempt);
    ``"certified"`` = certified/licensed schedule, no grade;
    ``"classified"`` = classified hourly grade (non-leadership);
    ``"unknown"`` = no grade.
    """
    if not grade:
        return SIGNAL_UNKNOWN
    upper = str(grade).strip().upper()
    if upper == "CERTIFIED":
        return SIGNAL_CERTIFIED
    if upper == "CLASSIFIED":
        return SIGNAL_CLASSIFIED
    if upper.startswith("ESP"):
        return SIGNAL_SUPPORT
    # The admin test is the filter's test (filters.is_admin_pay_grade):
    # the two definitions of "admin" can never disagree, because there is
    # only one. Enforced by
    # test_salary_grade_signal.test_filter_and_resolver_agree_on_what_is_admin.
    if is_admin_pay_grade(grade):
        return SIGNAL_ADMIN
    return SIGNAL_UNKNOWN


def grade_signal_for(job: Any) -> str:
    """Filter-layer entry point: the grade signal for one posting.

    Reads the enriched ``pay_grade_signal`` when present, and falls back
    to parsing the posting's own text (``salary_raw`` /
    ``description_snippet`` / ``location``) when the posting was never
    enriched. Works on a ``JobListing`` or a plain dict. Never raises.
    """
    try:
        signal = _field_of(job, "pay_grade_signal")
        if signal:
            return str(signal)
        grade = _field_of(job, "pay_grade") or extract_pay_grade(
            _posting_text(job), _field_of(job, "district")
        )
        return grade_signal(grade)
    except Exception:  # pragma: no cover - signal must never break filtering
        return SIGNAL_UNKNOWN

def _posting_text(job: Any) -> str:
    """All text the scraper already captured that can carry a grade."""
    parts = [
        _field_of(job, "salary_raw"),
        _field_of(job, "description_snippet"),
        _field_of(job, "location"),
    ]
    return " ".join(str(part) for part in parts if part)
