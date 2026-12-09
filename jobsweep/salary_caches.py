"""Salary caches: the schedule cache and the Illinois public-salary cache.

The (district, grade) -> dollars map from
``data/salary_schedules.json`` (:class:`SalaryCache`) and the
Illinois public salaries from ``data/illinois_public_salaries.json``
(:class:`PublicSalaryCache`), plus :class:`Resolution` and the
``resolve`` / ``resolve_public`` lookups. Both caches are loaded
once per run from checked-in JSON; a missing or unreadable file
yields an empty cache rather than failing a run. Lookups are
strictly same-district — a figure cached for one district never
resolves for another. The two caches share a load/key shape but
are deliberately two small parallel classes, not a shared base:
abstraction for its own sake would only hide the two file formats."""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from .job_fields import _collapse

logger = logging.getLogger(__name__)


def _as_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None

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

    The one money-range formatter for the sweep: ``salary_format.format_salary``,
    ``export.resolved_display`` and ``Resolution.display`` all call this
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

    def certified_entry(self, district: str) -> dict | None:
        """The district's own certified/licensed schedule entry, if exactly one.

        Postings point at the certified schedule with a bare pointer
        ("SEE CERTIFIED SALARY SCHEDULE"); the parser returns the generic
        label "CERTIFIED". Most districts cache that entry under a
        district-prefixed grade ("ADAMS12-CERTIFIED", "BVSD-LICENSED",
        "WESTMINSTER-LICENSED"), so the exact lookup misses. This finds
        the district's own entry by suffix — strictly same-district, and
        ``None`` when there is not exactly one (zero, or an ambiguous
        two), so a pointer never resolves to a guess.
        """
        key = _district_key(district)
        matches = [
            row for (d, grade), row in self._entries.items()
            if d == key and (grade.endswith("-CERTIFIED") or grade.endswith("-LICENSED"))
        ]
        if len(matches) != 1:
            return None
        return matches[0]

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
        # A verified posting range carries its provenance as one literal
        # string ("DCSD Workday job detail page (Req-...), ..."), not as
        # schedule fields — see ``verified_range_for``. When present it
        # is the source, verbatim.
        self._source_literal = str(entry.get("source") or "")

    @property
    def source(self) -> str:
        """Short, complete provenance string for display and records."""
        if self._source_literal:
            return self._source_literal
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


def resolve(district: str, grade: str | None, cache: SalaryCache,
            title: str | None = None) -> Resolution | None:
    """Resolve (district, grade) to dollars from the cache, or ``None``.

    ``None`` means: no grade, or no cached schedule for this district and
    grade. The caller leaves the salary blank in that case — never a guess.
    District-strict: a grade cached for one district never resolves for
    another (the cache key is the (district, grade) pair).

    The bare certified-schedule pointer ("SEE CERTIFIED SALARY SCHEDULE")
    falls back to the district's certified entry only for teacher-scale
    titles (``title_salary_class`` == ``"teacher"``). An administrator
    title — Assistant Principal, Director of Literacy, Coordinator -
    SPED — never takes the teacher span, and neither does an
    unclassified title (Dean of Students). A list page that borrows
    another posting's "SEE CERTIFIED SALARY SCHEDULE" line must not
    hand an administrator the teacher schedule. Edge case, left blank
    on purpose: "TOSA - Assistant Principal" classifies as admin
    (the title names the rank), though TOSAs are usually paid on the
    teacher scale — blank is the safe answer, not a special case.
    """
    if not grade or grade in ("CLASSIFIED",):
        # CLASSIFIED means the posting stated its own hourly rate; there
        # is nothing for a schedule to add.
        return None
    entry = cache.get(district, grade)
    if entry is None and _lookup_grade(grade) == "CERTIFIED":
        # A bare certified-schedule pointer ("SEE CERTIFIED SALARY
        # SCHEDULE"): most districts cache that entry under a
        # district-prefixed grade, so the exact lookup misses. Fall back
        # to the district's own certified entry, if it has exactly one —
        # and only for a teacher-scale title (see docstring).
        if title_salary_class(title) == "teacher":
            entry = cache.certified_entry(district)
    if entry is None:
        return None
    resolution = Resolution(entry)
    if resolution.min is None and resolution.max is None:
        return None
    resolution.basis = BASIS_SCHEDULE
    return resolution

# ---------------------------------------------------------------------------
# Verified posting ranges: a figure verified from one posting's own page
# ---------------------------------------------------------------------------

DEFAULT_VERIFIED_RANGES_PATH = (
    Path(__file__).resolve().parent.parent / "data" / "verified_posting_ranges.json"
)

#: Query parameters that carry no posting identity — analytics and ad
#: tracking. Stripped when a URL is normalised for matching. Everything
#: else is kept, including ID parameters like ``JobID`` and ``job``,
#: which are what distinguish one posting from the next.
_TRACKING_PARAMS = frozenset({
    "gclid", "gbraid", "wbraid", "fbclid", "msclkid", "mc_cid", "mc_eid",
    "_ga", "_gl", "dclid", "yclid", "twclid", "li_fat_id", "igshid",
    "vero_id", "srsltid", "_hsenc", "_hsmi", "mkt_tok",
})


def normalize_posting_url(url: str | None) -> str:
    """The canonical form of a posting URL for matching.

    Lowercases the host and strips tracking parameters; the path, the
    remaining query (including ID parameters like ``JobID`` and ``job``)
    and the fragment are kept as-is. A URL that normalises differently
    is a different posting — that is the point: a reposted title next
    year gets a new URL and inherits nothing from this file.
    """
    if not url:
        return ""
    parsed = urlparse(str(url).strip())
    kept = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key.lower() not in _TRACKING_PARAMS
        and not key.lower().startswith("utm_")
    ]
    return urlunparse((
        parsed.scheme.lower(),
        parsed.netloc.lower(),
        parsed.path,
        parsed.params,
        urlencode(kept),
        parsed.fragment,
    ))


def load_verified_ranges(path: Path | None = None) -> list[dict]:
    """The verified posting ranges from ``data/verified_posting_ranges.json``.

    Each entry carries the posting's URL, district, title, min/max/period,
    the date the range was captured, and its source. A missing or
    unreadable file yields an empty list rather than failing a run.
    """
    source = path or DEFAULT_VERIFIED_RANGES_PATH
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Verified posting ranges unreadable (%s): %r", source, exc)
        return []
    entries = data.get("entries", []) or []
    return [dict(entry) for entry in entries if isinstance(entry, dict)]


def verified_range_for(url: str | None, title: str | None,
                       ranges: list[dict] | None) -> dict | None:
    """The verified range for exactly this posting, or ``None``.

    Both checks must pass: the normalised URL must match an entry's URL
    and the title must match the entry's title. A title alone never
    matches — that is what let a December figure attach to a future
    repost. A changed URL drops the posting to blank, which is safe.
    """
    if not url or not title or not ranges:
        return None
    wanted_url = normalize_posting_url(url)
    wanted_title = " ".join(str(title).split()).casefold()
    for entry in ranges:
        if normalize_posting_url(entry.get("url")) != wanted_url:
            continue
        if " ".join(str(entry.get("title") or "").split()).casefold() != wanted_title:
            continue
        return entry
    return None


# ---------------------------------------------------------------------------
# Known pay grades: grades learned from detail pages
# ---------------------------------------------------------------------------

DEFAULT_KNOWN_GRADES_PATH = (
    Path(__file__).resolve().parent.parent / "data" / "known_pay_grades.json"
)

#: The checked-in known-grades file (same path, short name).
KNOWN_GRADES = DEFAULT_KNOWN_GRADES_PATH


def load_known_grades(path: Path | None = None) -> dict[tuple[str, str], dict]:
    """(district, title) -> entry for ``data/known_pay_grades.json``.

    A grade the researcher read off an earlier posting's detail page
    (or a person verified by browser) is looked up the same way in
    enrichment and in research. A missing or unreadable file yields an
    empty map rather than failing a run. Moved here from the deleted
    backfill script: the file is a cache like the others, not a one-off.
    """
    source = path or DEFAULT_KNOWN_GRADES_PATH
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Known pay grades unreadable (%s): %r", source, exc)
        return {}
    out: dict[tuple[str, str], dict] = {}
    for entry in data.get("entries", []) or []:
        # Collapsed keys: board APIs serve titles with irregular
        # whitespace, and the chain collapses the posting's title before
        # looking it up — the keys must be in the same form, or a posting
        # silently misses its grade (Aurora, Dec 9, 2026: the API title
        # has two spaces after the colon, the file has one).
        district = _collapse(entry.get("district", ""))
        title = _collapse(entry.get("title", ""))
        grade = str(entry.get("grade", ""))
        if district and title and grade:
            out[(district, title)] = entry
    return out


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
