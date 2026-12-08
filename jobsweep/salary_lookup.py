"""Pay-grade -> dollars, resolved from districts' published salary schedules.

The problem it solves: most Denver-metro boards do not print a dollar figure
on a leadership posting. They print a pay grade instead — Cherry Creek's
``Pay Range: Range 9, Grade ADMIN09``, Aurora's ``Salary Range: APT 3``,
Adams 14's ``PAY GRADE: ADM-04`` — and the dollars live on the district's
published salary schedule. The sweep used to leave those salaries blank
(Dec 7, 2026 run: 4 of 32 targets, 9 of 64 near misses had dollars). This
module closes that gap by looking the grade up in the district's own
published schedule. Aaron's direction, Dec 7, 2026: "you have access to the
internet, salaries should be easy to find" — he is right, and the lookup
below is the mechanism.

HARD RULE (same as ``utils/salary.py``): never invent a dollar figure. A
resolved salary is a lookup, not an estimate:

* the (district, grade) pair must exist in the schedule cache
  (``data/salary_schedules.json``), with its source recorded;
* a grade that is ambiguous, or a district with no cached schedule, leaves
  the salary blank — the posting is never penalised for that (see
  ``MISSING_DOLLARS_NEVER_COUNTS`` below);
* an hourly schedule figure is never annualised.

DISTRICT BY DISTRICT, ALWAYS
-----------------------------
A resolution uses ONLY the posting's own district's schedule or the
posting's own district's public salary data. Never another district's
numbers, never a regional or statewide average: salaries are district by
district, and a figure borrowed across districts is a fabricated figure.
Both lookups key on the exact district name; an unknown district resolves
to nothing. ``test_salary_lookup.py`` locks this in with cross-district
cases (Cherry Creek's ADMIN04 must not resolve for Aurora, and CPS's
Assistant Principal range must not resolve for New Trier).

ILLINOIS: PUBLIC SALARIES, SAME DISTRICT ONLY
----------------------------------------------
Illinois has no pay grades on its boards, but its salaries are public.
For an Illinois posting with no dollars, the resolver falls back to the
district's own published public salary data (``PublicSalaryCache``,
``data/illinois_public_salaries.json``), in two tiers — both strictly
same-district:

1. **Role range** — the district's own published range for that exact
   role. Chicago Public Schools states the range on its own postings
   (Assistant Principal $127,629–$156,815; Instructional Support Leader
   $78,700–$111,000; Director, Case Coordination & Support
   $105,000–$136,000). A role range is the posting's own district, own
   role, own dollars — the strongest Illinois evidence there is.
2. **District average** — the ISBE Illinois Report Card average
   administrator / average teacher salary for the district (SY 2024-25).
   Used ONLY as a labelled average (``avg $131,785 · district avg``),
   never as a range, and only when the posting's title class matches the
   average: administrator titles (principal, director, manager,
   coordinator, ...) take the administrator average; teacher-scale titles
   (coach, specialist, interventionist, teacher, ...) take the teacher
   average. Hourly postings and titles that fit neither class get
   nothing. The administrator average mixes every administrator in the
   district (superintendent included), so it is context for an
   administrator posting, not that role's pay — the record's source says
   exactly what the figure is.

If a district has no entry in the public cache (Park Ridge-Niles SD 64,
Diamond Lake SD 76, Skokie SD 73-5 as of Dec 2026), the posting stays
blank rather than borrowing another district's numbers.

ANNUAL REFRESH (ONCE A YEAR, NOT EVERY SWEEP)
----------------------------------------------
Schedules and public salary data change once a year, so the resolver is
built to be refreshed once a year and cached the rest of the year. Each
cache file records ``school_year`` / ``data_year``, ``refreshed_on`` and
``refresh_due``; the sweep never refetches — it reads the checked-in JSON.
``python -m jobsweep.salary_lookup check`` reports whether either cache
is past its refresh date; ``python -m jobsweep.salary_lookup refresh``
prints the per-source checklist (which schedules / Report Card tables to
re-verify, and the file to update). The refresh itself is a person
re-verifying each source against the new year's publication, updating the
JSON, bumping the year, and rerunning the tests and the backfill. Cadence:
Colorado schedules each August (new school year); ISBE Report Card each
fall (the new school year's averages publish with the Report Card).

WHERE THIS PLUGS INTO THE PIPELINE
------------------------------------
1. **Enrichment stage — ``jobsweep/run.py::_run``, after recovery, before
   the filter loop.** ``enrich_jobs(result.jobs)`` runs on every scraped
   posting: it parses the pay grade out of the text the scraper already
   captured (``salary_raw`` / ``description_snippet`` / ``location``),
   resolves dollars from the cache, and attaches three fields to the
   posting — ``pay_grade``, ``pay_grade_signal``, ``salary_source`` — plus
   ``salary_min`` / ``salary_max`` / ``salary_period`` / ``salary_basis``
   when resolvable. Resolution order per posting: a dollar figure the
   posting itself stated wins; then the pay grade against the district's
   published schedule; then — Illinois only — the district's own public
   salary data (role range first, district average second). Each step is
   strictly same-district. It never raises and never overwrites a dollar
   figure the posting itself stated. It needs no network: the caches are
   checked-in JSON files, so a rerun does not refetch anything.
2. **Filter signal — ``grade_signal_for(job)``.** This is the entry point
   the filter layer reads. Classification today (``jobsweep/filters.py``,
   ``classify_role``) is title-only; the grade signal is available to it as
   an additional, advisory signal — it is NOT a verdict on its own:

   * ``"admin"`` — an administrator-schedule grade (``ADMIN09``,
     ``ATP 3`` / ``APT 3``, ``ADM-04``). The district pays this role on its
     admin schedule, which indicates a leadership-level role.
   * ``"support"`` — an ESP/support-schedule grade (``ESP08``, ``ESP11``).
     Hourly, non-exempt. A director title can still sit on ESP (Cherry
     Creek's Before/After School Assistant Director is ESP08), so this
     signal must never veto a title-based keep — it only says which
     schedule pays the role.
   * ``"certified"`` — the posting points at the certified/licensed
     schedule with no grade. Placement (and therefore pay) depends on the
     person's education and experience step, so the resolver returns the
     whole schedule span, marked as a span.
   * ``"classified"`` — a classified hourly grade (``Grade 4, $19.41/hour``).
     Indicates a non-leadership, hourly role.
   * ``"unknown"`` — no grade found in the posting text.

   A filter that wants the grade reads ``grade_signal_for(job)``; it must
   never read ``salary_min``/``salary_max`` as a keep/drop test.
3. **Display — ``jobsweep/export.py::make_record``.** The record carries
   ``pay_grade``, ``salary_source`` and ``salary_resolved`` alongside the
   salary fields, so the markdown table, the JSON and the HTML page all
   show a resolved range — and any reader can tell a schedule-resolved
   figure from a posting-stated one.

MISSING_DOLLARS_NEVER_COUNTS
-----------------------------
A posting with no dollar figure — because the board shows only a grade the
cache does not cover, because the grade text was never captured, or because
the board shows nothing at all — must never count against it in filtering.
No filter in this repo reads a salary field today (verified Dec 7, 2026:
``grep salary`` across ``filters.py``, ``target.py``, ``scope.py``,
``run.py`` returns nothing in the classify path), and this module keeps it
that way: enrichment only *adds* information. ``test_salary_lookup.py``
locks the rule in: enriching a posting that cannot be resolved leaves its
filter verdict exactly as classification alone decided.

WHY GRADES ARE OFTEN ABSENT FROM THE RECORD
--------------------------------------------
The grade text usually lives on the job *detail* page, and most scrapers
only fetch the list surface: the Oracle HCM list API returns no pay field
at all, and the Workday list API returns only a req id and a job family.
So enrichment can only resolve grades the scraper happened to capture
(AppliTrack and RedRover detail text, EdJoin fields, and whatever lands in
``description_snippet``). Fetching detail pages for kept postings is the
follow-up that would raise coverage further; it is deliberately NOT part
of this module, which works only from text already in hand.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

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

# Where a resolved dollar figure came from. Recorded on the posting as
# ``salary_basis`` and shown in the display marker, so a reader can always
# tell a schedule lookup from a public-data figure from a posting-stated
# figure. ``""`` means the posting stated its own dollars (or has none).
BASIS_SCHEDULE = "schedule"            # district's published salary schedule
BASIS_PUBLIC_RANGE = "public-range"    # district's own published range for the role
BASIS_PUBLIC_AVERAGE = "public-average"  # district's own ISBE average (labelled avg)

# Display markers per basis, in one place so the export record and the
# markdown renderer can never drift apart. A posting-stated figure has
# no marker at all (its source is the posting itself).
BASIS_MARKERS = {
    BASIS_SCHEDULE: " · schedule",
    BASIS_PUBLIC_RANGE: " · public data",
    BASIS_PUBLIC_AVERAGE: " · district avg",
}


def display_marker_for_basis(basis: str | None) -> str:
    """The ``· ...`` marker for a resolved figure's basis, or ``""``."""
    return BASIS_MARKERS.get(str(basis or ""), "")


def format_money_range(low: float | None, high: float | None,
                       period: str | None = "", basis: str | None = None) -> str:
    """The bare salary-range string: ``$95,000–$112,000`` / ``$42.50/hr`` / ``avg $131,785``.

    The one money-range formatter for the sweep: ``render.format_salary``,
    ``export._resolved_display`` and ``Resolution.display`` all call this
    and add only their own wrapping (parentheses, basis marker). Annual
    ranges carry no suffix; hourly and daily ranges keep their unit with
    cents — an hourly figure is never annualised. A district average
    (``basis == "public-average"``) renders as a single ``avg $X`` figure,
    never as a range. A reversed range is a source-data error, not a
    reason to hide the figures, so the ends are swapped into order;
    equal ends render as a single figure. Returns ``""`` when there is
    no number.
    """
    if basis == BASIS_PUBLIC_AVERAGE:
        value = low if low is not None else high
        return f"avg ${value:,.0f}" if value is not None else ""
    unit = {"hour": "/hr", "day": "/day"}.get(str(period or "").casefold(), "")
    decimals = 2 if unit else 0

    def money(amount: float) -> str:
        return f"${amount:,.{decimals}f}"

    if low is not None and high is not None:
        if abs(high - low) < 0.005:
            return f"{money(low)}{unit}"
        first, second = (low, high) if high >= low else (high, low)
        return f"{money(first)}–{money(second)}{unit}"
    single = low if low is not None else high
    return f"{money(single)}{unit}" if single is not None else ""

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
# Order matters: the most specific patterns first. "Range 9, Grade ADMIN09"
# must yield ADMIN09 (the grade), not "9" (the Oracle range field, which
# disagrees with the grade on at least one live posting — Cherry Creek's
# Middle School AP shows Range 2 with Grade ADMIN03, and the official
# schedule puts a Middle School AP on Range 3, so the grade governs).

_GRADE_PATTERNS: tuple[tuple[re.Pattern, str], ...] = (
    # "Range 9, Grade ADMIN09" / "Pay Range: Range 4, Grade ADMIN04"
    (re.compile(r"grade\s*[:\-]?\s*(ADMIN\s*-?\s*0*(\d{1,2}))", re.IGNORECASE), "ADMIN"),
    # "Grade ESP08" / "ESP11"
    (re.compile(r"grade\s*[:\-]?\s*(ESP\s*-?\s*0*(\d{1,2}))", re.IGNORECASE), "ESP"),
    # "PAY GRADE: ADM-04" / "ADM04" — the hyphen is optional, mirroring the
    # filter's detector (filters._ADMIN_PAY_GRADE_RES).
    (re.compile(r"\b(ADM\s*-?\s*0*(\d{1,2}))\b", re.IGNORECASE), "ADM-"),
    # "Salary Range: APT 3" / "ATP 3" — Aurora's schedule is ATP; its
    # postings write APT. Normalised to "ATP n" at lookup.
    (re.compile(r"\b((?:ATP|APT)\s*-?\s*0*(\d{1,2}))\b", re.IGNORECASE), "ATP"),
    # Bare grade codes, last resort.
    (re.compile(r"\b(ADMIN\s*-?\s*0*(\d{1,2}))\b", re.IGNORECASE), "ADMIN"),
    (re.compile(r"\b(ESP\s*-?\s*0*(\d{1,2}))\b", re.IGNORECASE), "ESP"),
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


def extract_pay_grade(text: str | None, district: str | None = None) -> str | None:
    """Parse the pay-grade label out of posting text, or ``None``.

    Returns the canonical label (``"ADMIN04"``, ``"ESP08"``, ``"ATP 3"``,
    ``"ADM-04"``), ``"CERTIFIED"`` when the posting points at the
    certified/licensed schedule with no grade, or ``None`` when no grade
    is present. ``district`` is accepted for future district-specific
    patterns and is currently unused.
    """
    if not text:
        return None
    lowered = str(text).casefold()
    for pattern, family in _GRADE_PATTERNS:
        match = pattern.search(str(text))
        if match:
            return _normalise_grade(family, match.group(2))
    if _CLASSIFIED_HOURLY_RE.search(str(text)):
        return "CLASSIFIED"
    if any(phrase in lowered for phrase in _CERTIFIED_PHRASES):
        return "CERTIFIED"
    return None


# The admin-grade test, verbatim from the filter's detector
# (filters._ADMIN_PAY_GRADE_RES). Keep the two in sync; the cross-check
# test in test_salary_grade_signal.py fails loudly if they drift.
_ADMIN_GRADE_RES: tuple[re.Pattern, ...] = (
    re.compile(r"\badmin\s*\d{1,3}\b", re.IGNORECASE),
    re.compile(r"\b(?:apt|atp)\s*\d{1,3}\b", re.IGNORECASE),
    re.compile(r"\badm-?\d{1,3}\b", re.IGNORECASE),
)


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
    # The admin test is the filter's test, verbatim
    # (filters._ADMIN_PAY_GRADE_RES): the two definitions of "admin" must
    # never disagree — a grade the filter treats as leadership-level and
    # the resolver treats as unknown (or vice versa) would silently
    # re-drop a title the other side kept. Enforced by
    # test_salary_grade_signal.test_filter_and_resolver_agree_on_what_is_admin.
    if any(pattern.search(upper) for pattern in _ADMIN_GRADE_RES):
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


# ---------------------------------------------------------------------------
# Schedule cache
# ---------------------------------------------------------------------------

DEFAULT_CACHE_PATH = Path(__file__).resolve().parent.parent / "data" / "salary_schedules.json"


def _district_key(district: str) -> str:
    """Normalised district name for exact matching.

    Whitespace/case normalisation only — this is still an exact match on
    the district, never a fuzzy one: two different districts never share
    a key. The ``split()`` also collapses internal whitespace, so a name
    typed with a double space keys the same as the clean spelling.
    """
    return " ".join(str(district or "").split()).casefold()


def _cache_key(district: str, grade: str) -> tuple[str, str]:
    return (_district_key(district), _lookup_grade(grade))


def _load_cache_json(path: str | Path | None, default_path: Path,
                     label: str) -> dict | None:
    """Read a salary-cache JSON file; ``None`` when missing or unreadable.

    A missing or unreadable cache yields an empty cache rather than
    failing a run — resolution silently does nothing.
    """
    target = Path(path) if path is not None else default_path
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("%s cache unreadable (%s): %r", label, target, exc)
        return None


def _lookup_grade(grade: str) -> str:
    """Grade label as the cache keys it.

    Aurora postings write ``APT 3`` while the schedule is ``ATP 3``; the
    cache stores ATP, so APT normalises to ATP. Everything else is used
    as written (upper-cased, whitespace-collapsed).
    """
    upper = " ".join(str(grade or "").strip().upper().split())
    if upper.startswith("APT"):
        upper = "ATP" + upper[3:]
    match = re.fullmatch(r"ADM-?\s*0*(\d{1,2})", upper)
    if match:
        upper = f"ADM-{int(match.group(1)):02d}"
    return upper


class SalaryCache:
    """The (district, grade) -> dollars map from ``data/salary_schedules.json``.

    Loaded once per run; lookups are pure dict reads, no network. The file
    also carries ``school_year`` / ``refreshed_on`` / ``refresh_due`` (see
    the ANNUAL REFRESH section in the module docstring); they are exposed
    here so the run can warn when the cache is past its refresh date.
    """

    def __init__(self, entries: dict[tuple[str, str], dict] | None = None,
                 school_year: str = "", refreshed_on: str = "", refresh_due: str = ""):
        self._entries = dict(entries or {})
        self.school_year = school_year
        self.refreshed_on = refreshed_on
        self.refresh_due = refresh_due

    @classmethod
    def load(cls, path: str | Path | None = None) -> "SalaryCache":
        """Load the cache file. A missing or unreadable file yields an empty
        cache (resolution silently does nothing) rather than failing a run.
        """
        data = _load_cache_json(path, DEFAULT_CACHE_PATH, "Salary schedule")
        if data is None:
            return cls()
        entries: dict[tuple[str, str], dict] = {}
        for row in data.get("schedules", []) or []:
            district = row.get("district", "")
            grade = row.get("grade", "")
            if not district or not grade:
                continue
            entries[_cache_key(district, grade)] = dict(row)
        return cls(entries,
                   school_year=str(data.get("school_year") or ""),
                   refreshed_on=str(data.get("refreshed_on") or ""),
                   refresh_due=str(data.get("refresh_due") or ""))

    def get(self, district: str, grade: str) -> dict | None:
        return self._entries.get(_cache_key(district, grade))

    def __len__(self) -> int:
        return len(self._entries)

    def districts(self) -> list[str]:
        return sorted({row.get("district", "") for row in self._entries.values() if row.get("district")})


class Resolution:
    """One resolved salary: dollars plus where they came from.

    ``basis`` is one of the ``BASIS_*`` constants: ``"schedule"`` for a
    pay-grade lookup, ``"public-range"`` for a district's own published
    range for the role, ``"public-average"`` for a district's own ISBE
    average (in which case ``average`` holds the figure and min == max ==
    average, and the display is ``avg $X`` rather than a range).
    """

    def __init__(self, entry: dict):
        self.min = _as_float(entry.get("min"))
        self.max = _as_float(entry.get("max"))
        self.midpoint = _as_float(entry.get("midpoint"))
        self.average = _as_float(entry.get("average"))
        self.period = str(entry.get("period") or "")
        self.schedule_name = str(entry.get("schedule_name") or "")
        self.school_year = str(entry.get("school_year") or "")
        self.source_url = str(entry.get("source_url") or "")
        self.source_note = str(entry.get("source_note") or "")
        self.basis = str(entry.get("basis") or BASIS_SCHEDULE)

    @property
    def source(self) -> str:
        """Short, complete provenance string for display and records."""
        bits = [self.schedule_name]
        if self.school_year:
            bits.append(self.school_year)
        if self.source_url:
            bits.append(self.source_url)
        return " — ".join(b for b in bits if b)

    def display(self) -> str:
        """``$99,687–$146,454`` / ``$21.86–$32.12/hr`` / ``avg $131,785``.

        Annual ranges carry no suffix (the existing display convention);
        hourly and daily ranges keep their unit — an hourly figure is
        never annualised. A district average displays as a single
        ``avg $X`` figure, never as a range: it is an average, and the
        display must not let it be read as the role's pay band.
        """
        if self.basis == BASIS_PUBLIC_AVERAGE and self.average is not None:
            return format_money_range(self.average, None, self.period, self.basis)
        return format_money_range(self.min, self.max, self.period, self.basis)


def resolve(district: str, grade: str | None, cache: SalaryCache) -> Resolution | None:
    """Resolve (district, grade) to dollars from the cache, or ``None``.

    ``None`` means: no grade, or no cached schedule for this district and
    grade. The caller leaves the salary blank in that case — never a guess.
    District-strict: a grade cached for one district never resolves for
    another (the cache key is the (district, grade) pair).
    """
    if not grade or grade in ("CLASSIFIED",):
        # CLASSIFIED means the posting stated its own hourly rate; there
        # is nothing for a schedule to add.
        return None
    entry = cache.get(district, grade)
    if entry is None:
        return None
    resolution = Resolution(entry)
    if resolution.min is None and resolution.max is None:
        return None
    resolution.basis = BASIS_SCHEDULE
    return resolution


# ---------------------------------------------------------------------------
# Illinois public salaries (same district only)
# ---------------------------------------------------------------------------

DEFAULT_PUBLIC_CACHE_PATH = (
    Path(__file__).resolve().parent.parent / "data" / "illinois_public_salaries.json"
)


# Role keys with a verified same-district published range in the cache.
# A title maps to a role key only when the cache actually holds that
# district's range for the role; anything else falls through to the
# district-average tier.
_ROLE_KEY_RES: tuple[tuple[re.Pattern, str], ...] = (
    (re.compile(r"assistant principal", re.IGNORECASE), "assistant_principal"),
    (re.compile(r"instructional support leader", re.IGNORECASE), "instructional_support_leader"),
    (re.compile(r"case coordination", re.IGNORECASE), "director_case_coordination"),
)

_ADMIN_TITLE_RE = re.compile(
    r"assistant principal|principal|director|manager|coordinator|\bcoord\b"
    r"|administrator|officer|supervisor|superintendent|leader",
    re.IGNORECASE,
)
_TEACHER_TITLE_RE = re.compile(
    r"specialist|coach|teacher|interventionist|tutor|instructor|librarian|chair|tosa",
    re.IGNORECASE,
)
_HOURLY_TITLE_RE = re.compile(r"\bhourly\b|/hour|per hour", re.IGNORECASE)


def role_key_for_title(title: str | None) -> str | None:
    """The cached role key for a title, or ``None``.

    Only the roles the public cache actually holds a range for. A title
    with no role key is not an error — it falls through to the
    district-average tier.
    """
    if not title:
        return None
    for pattern, key in _ROLE_KEY_RES:
        if pattern.search(title):
            return key
    return None


def title_salary_class(title: str | None) -> str | None:
    """Which district average applies to a title: ``"admin"``, ``"teacher"``, or ``None``.

    Administrator titles take the district's average administrator salary;
    teacher-scale titles take its average teacher salary. Hourly postings
    and titles that fit neither class get ``None`` — no average is better
    than a misleading one. (A dean title is deliberately unclassified:
    deans sit on either scale depending on the district, so no average is
    applied to them.)
    """
    if not title:
        return None
    if _HOURLY_TITLE_RE.search(title):
        return None
    if _ADMIN_TITLE_RE.search(title):
        return "admin"
    if _TEACHER_TITLE_RE.search(title):
        return "teacher"
    return None


class PublicSalaryCache:
    """Illinois public salaries from ``data/illinois_public_salaries.json``.

    Two tables, both keyed by the posting's own district and nothing else:

    * ``role_ranges`` — (district, role_key) -> the district's own
      published range for that exact role;
    * ``entries`` — district -> the ISBE Report Card average administrator
      and average teacher salary for that district.

    Lookups are exact-district only. There is no fallback to another
    district, no regional figure, no statewide figure anywhere in this
    class: a district with no entry resolves to nothing.
    """

    def __init__(self, role_ranges: dict[tuple[str, str], dict] | None = None,
                 district_averages: dict[str, dict] | None = None,
                 data_year: str = "", refreshed_on: str = "", refresh_due: str = ""):
        self._role_ranges = dict(role_ranges or {})
        self._district_averages = dict(district_averages or {})
        self.data_year = data_year
        self.refreshed_on = refreshed_on
        self.refresh_due = refresh_due

    @classmethod
    def load(cls, path: str | Path | None = None) -> "PublicSalaryCache":
        """Load the public-salary cache. A missing or unreadable file
        yields an empty cache (public resolution silently does nothing)
        rather than failing a run."""
        data = _load_cache_json(path, DEFAULT_PUBLIC_CACHE_PATH, "Illinois public-salary")
        if data is None:
            return cls()
        role_ranges: dict[tuple[str, str], dict] = {}
        for row in data.get("role_ranges", []) or []:
            district = row.get("district", "")
            role_key = row.get("role_key", "")
            if not district or not role_key:
                continue
            role_ranges[(_district_key(district), role_key)] = dict(row)
        district_averages: dict[str, dict] = {}
        for row in data.get("entries", []) or []:
            district = row.get("district", "")
            if not district:
                continue
            district_averages[_district_key(district)] = dict(row)
        return cls(role_ranges, district_averages,
                   data_year=str(data.get("data_year") or ""),
                   refreshed_on=str(data.get("refreshed_on") or ""),
                   refresh_due=str(data.get("refresh_due") or ""))

    def role_range(self, district: str, role_key: str) -> dict | None:
        return self._role_ranges.get((_district_key(district), role_key))

    def district_average(self, district: str) -> dict | None:
        return self._district_averages.get(_district_key(district))

    def source_urls(self) -> list[str]:
        """Distinct source URLs across both tables, for the refresh checklist."""
        urls = {
            str(row.get("source_url") or "")
            for row in list(self._role_ranges.values()) + list(self._district_averages.values())
        }
        return sorted(url for url in urls if url)

    def __len__(self) -> int:
        return len(self._role_ranges) + len(self._district_averages)

    def districts(self) -> list[str]:
        names = {row.get("district", "") for row in self._district_averages.values()}
        names |= {row.get("district", "") for row in self._role_ranges.values()}
        return sorted(name for name in names if name)


def resolve_public(district: str, title: str | None,
                   cache: PublicSalaryCache) -> Resolution | None:
    """Resolve an Illinois posting to dollars from its own district's public data.

    Tier 1: the district's own published range for the role (``role_key``
    from the title). Tier 2: the district's own ISBE average for the
    title's class (administrator / teacher), labelled as an average.
    Returns ``None`` when the district has no entry, the title has no role
    key and no salary class, or the figures are missing — the posting
    stays blank. Never borrows another district's numbers.
    """
    if not district or not title:
        return None
    role_key = role_key_for_title(title)
    if role_key is not None:
        entry = cache.role_range(district, role_key)
        if entry is not None:
            resolution = Resolution({
                "min": entry.get("min"),
                "max": entry.get("max"),
                "period": entry.get("period") or "year",
                "schedule_name": entry.get("source_name") or "",
                "school_year": entry.get("data_year") or "",
                "source_url": entry.get("source_url") or "",
                "source_note": entry.get("source_note") or "",
                "basis": BASIS_PUBLIC_RANGE,
            })
            if resolution.min is not None and resolution.max is not None:
                return resolution
    average_entry = cache.district_average(district)
    if average_entry is None:
        return None
    salary_class = title_salary_class(title)
    if salary_class is None:
        return None
    value = _as_float(average_entry.get(
        "admin_average" if salary_class == "admin" else "teacher_average"))
    if value is None:
        return None
    return Resolution({
        "min": value,
        "max": value,
        "average": value,
        "period": "year",
        "schedule_name": average_entry.get("source_name") or "",
        "school_year": average_entry.get("data_year") or "",
        "source_url": average_entry.get("source_url") or "",
        "source_note": average_entry.get("source_note") or "",
        "basis": BASIS_PUBLIC_AVERAGE,
    })


# ---------------------------------------------------------------------------
# Enrichment (the pipeline stage)
# ---------------------------------------------------------------------------


def _set(job: Any, name: str, value: Any) -> None:
    if isinstance(job, dict):
        job[name] = value
    else:
        try:
            setattr(job, name, value)
        except Exception:
            pass


def _as_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _posting_text(job: Any) -> str:
    """All text the scraper already captured that can carry a grade."""
    parts = [
        _field_of(job, "salary_raw"),
        _field_of(job, "description_snippet"),
        _field_of(job, "location"),
    ]
    return " ".join(str(part) for part in parts if part)


def enrich_listing(job: Any, cache: SalaryCache,
                   public_cache: PublicSalaryCache | None = None) -> dict:
    """Enrich one posting with its pay grade and resolved salary.

    Sets ``pay_grade`` and ``pay_grade_signal`` whenever a grade is found
    in the posting's own text, and ``salary_min`` / ``salary_max`` /
    ``salary_period`` / ``salary_source`` / ``salary_basis`` when the
    salary resolves. Resolution order, all strictly same-district: a
    dollar figure the posting itself stated is never overwritten; then
    the pay grade against the district's published schedule; then the
    district's own public salary data (role range, then district
    average). A posting that cannot be resolved is left exactly as it
    was (blank salary, no penalty — see the module docstring). Returns a
    small stats dict (``graded``, ``resolved``, ``basis``) for the run log.
    """
    district = str(_field_of(job, "district") or "")
    grade = _field_of(job, "pay_grade") or extract_pay_grade(_posting_text(job), district)
    if grade:
        _set(job, "pay_grade", grade)
        _set(job, "pay_grade_signal", grade_signal(grade))
    else:
        _set(job, "pay_grade_signal", SIGNAL_UNKNOWN)
    resolved = False
    basis = ""
    # "Has dollars" means the posting itself stated a figure — parsed
    # min/max, or a "$<digits>" in the captured text. A non-empty
    # salary_raw alone does NOT count: grade-only prose such as
    # "Salary Range: APT 3" is text, not dollars, and is exactly what
    # resolution exists for. A posting-stated figure always wins over a
    # schedule lookup.
    captured_text = " ".join(
        str(_field_of(job, field) or "")
        for field in ("salary_raw", "description_snippet")
    )
    has_dollars = (
        _as_float(_field_of(job, "salary_min", None)) is not None
        or _as_float(_field_of(job, "salary_max", None)) is not None
        or bool(re.search(r"\$\s*\d", captured_text))
    )
    if grade and not has_dollars:
        resolution = resolve(district, grade, cache)
        if resolution is not None:
            _set(job, "salary_min", resolution.min)
            _set(job, "salary_max", resolution.max)
            _set(job, "salary_period", resolution.period)
            _set(job, "salary_source", resolution.source)
            _set(job, "salary_basis", resolution.basis)
            resolved = True
            basis = resolution.basis
    if not resolved and not has_dollars and public_cache is not None:
        resolution = resolve_public(district, str(_field_of(job, "title") or ""), public_cache)
        if resolution is not None:
            _set(job, "salary_min", resolution.min)
            _set(job, "salary_max", resolution.max)
            _set(job, "salary_period", resolution.period)
            _set(job, "salary_source", resolution.source)
            _set(job, "salary_basis", resolution.basis)
            resolved = True
            basis = resolution.basis
    return {"graded": bool(grade), "resolved": resolved, "basis": basis}


def enrich_jobs(jobs: list, cache: SalaryCache | None = None,
                public_cache: PublicSalaryCache | None = None) -> dict:
    """Enrich every scraped posting before classification runs.

    Loads the default caches when none are supplied. Never raises: a failure
    here must not sink a sweep — the run proceeds with un-enriched
    postings and the failure is logged. Returns ``{"graded": n,
    "resolved": n, "public_resolved": n, "total": n}`` (``public_resolved``
    counts the Illinois public-data resolutions among the resolved).
    """
    total = len(jobs or [])
    graded = resolved = public_resolved = 0
    try:
        cache = cache if cache is not None else SalaryCache.load()
        public_cache = public_cache if public_cache is not None else PublicSalaryCache.load()
        for job in jobs or []:
            try:
                stats = enrich_listing(job, cache, public_cache)
            except Exception as exc:  # one bad posting must not stop the run
                logger.warning("Salary enrichment failed for a posting: %r", exc)
                continue
            graded += int(stats["graded"])
            resolved += int(stats["resolved"])
            public_resolved += int(bool(stats["resolved"] and stats["basis"] != BASIS_SCHEDULE))
    except Exception as exc:  # pragma: no cover - enrichment must never sink a run
        logger.error("Salary enrichment failed: %r", exc)
    return {"graded": graded, "resolved": resolved,
            "public_resolved": public_resolved, "total": total}


# ---------------------------------------------------------------------------
# Annual refresh (once a year, not every sweep)
# ---------------------------------------------------------------------------


def school_year_for_date(on_date=None):
    """The school year containing a date, as ``"2026-2027"``.

    A school year starts July 1: December 2026 is in 2026-2027, May 2027
    is still 2026-2027, August 2027 is 2027-2028.
    """
    from datetime import date as date_class

    on_date = on_date or date_class.today()
    start_year = on_date.year if on_date.month >= 7 else on_date.year - 1
    return f"{start_year}-{start_year + 1}"


def cache_status(on_date=None):
    """Freshness of each salary cache: name, data year, refresh date, stale?

    A cache is stale when today is past its ``refresh_due`` date. Stale
    does not mean unusable — the sweep keeps resolving from it and logs a
    warning — it means the annual refresh is due.
    """
    from datetime import date as date_class

    today = (on_date or date_class.today()).isoformat()
    schedule_cache = SalaryCache.load()
    public_cache = PublicSalaryCache.load()
    return [
        {
            "name": "Colorado schedules (data/salary_schedules.json)",
            "data_year": schedule_cache.school_year,
            "entries": len(schedule_cache),
            "districts": len(schedule_cache.districts()),
            "refreshed_on": schedule_cache.refreshed_on,
            "refresh_due": schedule_cache.refresh_due,
            "stale": bool(schedule_cache.refresh_due and today > schedule_cache.refresh_due),
        },
        {
            "name": "Illinois public salaries (data/illinois_public_salaries.json)",
            "data_year": public_cache.data_year,
            "entries": len(public_cache),
            "districts": len(public_cache.districts()),
            "refreshed_on": public_cache.refreshed_on,
            "refresh_due": public_cache.refresh_due,
            "stale": bool(public_cache.refresh_due and today > public_cache.refresh_due),
        },
    ]


def _print_check():
    """``check``: report whether either cache is past its refresh date."""
    current_school_year = school_year_for_date()
    print(f"Current school year: {current_school_year}")
    any_stale = False
    for status in cache_status():
        state = "STALE — refresh due" if status["stale"] else "current"
        any_stale = any_stale or status["stale"]
        print(
            f"- {status['name']}: data year {status['data_year'] or '(none)'}, "
            f"{status['entries']} entries across {status['districts']} districts, "
            f"refreshed {status['refreshed_on'] or '(never)'}, "
            f"refresh due {status['refresh_due'] or '(not set)'} — {state}."
        )
    if any_stale:
        print("Run `python -m jobsweep.salary_lookup refresh` for the checklist.")
        return 1
    print("Both caches are current; no refresh needed.")
    return 0


def _print_refresh_checklist():
    """``refresh``: the per-source checklist for the annual refresh.

    This prints what a person needs to re-verify; it fetches nothing.
    The refresh itself is manual by design — each source is a published
    document that must be read, not scraped: open each URL, confirm the
    new year's figures, update the JSON, bump the year and refresh date,
    then rerun the tests and the backfill.
    """
    schedule_cache = SalaryCache.load()
    public_cache = PublicSalaryCache.load()
    print("Annual salary refresh checklist (once a year; see jobsweep/README.md).")
    print()
    print("1. Colorado schedules — data/salary_schedules.json")
    print(f"   Current data year: {schedule_cache.school_year or '(none)'}; "
          f"refresh due {schedule_cache.refresh_due or '(not set)'}.")
    print("   For each district in the file, open the district's published")
    print("   salary schedule for the new school year (schedules publish each")
    print("   August) and confirm every cached grade's min/mid/max. Add new")
    print("   grades only after reading them in the published document.")
    print("   Schedule source pages:")
    for source_url in sorted({
            str(row.get("source_url") or "")
            for row in schedule_cache._entries.values()
    }):
        if source_url:
            print(f"   - {source_url}")
    print()
    print("2. Illinois public salaries — data/illinois_public_salaries.json")
    print(f"   Current data year: {public_cache.data_year or '(none)'}; "
          f"refresh due {public_cache.refresh_due or '(not set)'}.")
    print("   Role ranges: re-check each district's own posting text for the")
    print("   role (CPS states its range on the posting). District averages:")
    print("   re-read the new ISBE Report Card's average administrator and")
    print("   average teacher salary for each district (the Report Card")
    print("   publishes each fall). Adopt the new year wholesale — never one")
    print("   district at a time, so districts stay comparable.")
    print("   Public-data source pages:")
    for source_url in public_cache.source_urls():
        print(f"   - {source_url}")
    print()
    print("3. After updating both files: bump data_year / refreshed_on /")
    print("   refresh_due in each file, run `pytest tests/jobsweep`, then")
    print("   rerun the backfill (`python -m jobsweep.backfill_salaries`).")
    return 0


def _main(arguments=None):
    """Command line entry point: ``check`` or ``refresh``."""
    import argparse

    parser = argparse.ArgumentParser(
        description="Annual salary-cache check and refresh checklist.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser(
        "check", help="report whether either salary cache is past its refresh date")
    subparsers.add_parser(
        "refresh", help="print the per-source checklist for the annual refresh")
    parsed = parser.parse_args(arguments)
    if parsed.command == "check":
        return _print_check()
    return _print_refresh_checklist()


if __name__ == "__main__":
    raise SystemExit(_main())
