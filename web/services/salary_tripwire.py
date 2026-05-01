"""Salary calculator drift detector — independent validation against
publicly posted salary ranges.

CO's Equal Pay for Equal Work Act requires every job posting to disclose
a salary range. Districts comply by including ranges in the description
text of every Frontline / RedRover / EdJoin posting we scrape. This
service extracts those ranges and cross-checks them against the
calculator's output for the same (district, role, experience) tuple.

Why bother: the calc draws from `salary_schedules` rows that admins
upload; a stale upload (district renegotiated their CBA mid-year, an
admin imported the wrong year) silently produces wrong numbers. The
tripwire surfaces drift before a candidate notices.

This is *not* a gap-filler — it doesn't acquire PDFs or fix data. It
flags and reports.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger(__name__)


# Match common salary-range formats in posting descriptions:
#   "$50,000 - $80,000"
#   "$50,000-$80,000"
#   "$50K to $80K"
#   "$50,000.00 — $80,000.00"
#   "Salary: $50,000 to $80,000 annually"
# Handles em-dash, en-dash, hyphen, "to", and "K" thousands suffix.
_RANGE_RE = re.compile(
    r"\$\s*([\d,]+(?:\.\d+)?)(K|k)?\s*"
    r"(?:[-–—]|to)\s*"
    r"\$?\s*([\d,]+(?:\.\d+)?)(K|k)?",
)

# Reasonable bounds for a teacher salary (yearly, full-time). Outside
# these we assume the regex picked up a non-salary number ($50 application
# fee, $250,000 admin salary, etc.) — drop the match.
_MIN_TEACHER_SALARY = 25_000
_MAX_TEACHER_SALARY = 200_000


@dataclass
class PostedRange:
    low: int
    high: int
    raw: str  # the original matched substring, for debugging


@dataclass
class TripwireEvent:
    district: str
    title: str
    posted_low: int
    posted_high: int
    calc_value: int
    drift_kind: str  # "below_range" | "above_range" | "within"
    diff_pct: float


def parse_salary_range(text: str) -> Optional[PostedRange]:
    """Extract a (low, high) salary range from posting description text.

    Returns None if no plausible range is found, or if the matched
    numbers are outside the reasonable teacher-salary band.

    Handles K-suffix ("$50K to $80K") and the various dash glyphs CO
    districts mix into postings.
    """
    if not text:
        return None

    for m in _RANGE_RE.finditer(text):
        low_raw, low_k, high_raw, high_k = m.group(1), m.group(2), m.group(3), m.group(4)
        try:
            low = float(low_raw.replace(",", ""))
            high = float(high_raw.replace(",", ""))
        except ValueError:
            continue
        if low_k:
            low *= 1000
        if high_k:
            high *= 1000
        # Sanity bounds + ordered range
        if low < _MIN_TEACHER_SALARY or high > _MAX_TEACHER_SALARY:
            continue
        if high < low:
            continue
        if high - low > 100_000:
            # Suspiciously wide range — probably grabbed two unrelated $s
            continue
        return PostedRange(low=int(low), high=int(high), raw=m.group(0))

    return None


def evaluate_drift(posted: PostedRange, calc_value: int) -> tuple[str, float]:
    """Compare a calculator output to a posted range.

    Returns (drift_kind, diff_pct).
      drift_kind ∈ {"within", "below_range", "above_range"}
      diff_pct is the percent difference from the nearer bound (0 when
        within the range; positive when above, negative when below).
    """
    if calc_value <= 0:
        # Defensive: a 0 calc value isn't really "below the range" — it's
        # uncomputable. Surface as below_range with -100% so it shows up
        # in reports rather than passing silently.
        return "below_range", -100.0
    if posted.low <= calc_value <= posted.high:
        return "within", 0.0
    if calc_value < posted.low:
        diff = (calc_value - posted.low) / posted.low * 100
        return "below_range", round(diff, 2)
    diff = (calc_value - posted.high) / posted.high * 100
    return "above_range", round(diff, 2)


def check_district(
    db,
    district: str,
    *,
    sample_experience_years: int = 5,
    sample_lane: str = "BA",
    school_year: str | None = None,
) -> list[TripwireEvent]:
    """Run the tripwire for one district. Returns a list of TripwireEvent
    rows where the calc output sits outside the posted range. An empty
    list means no drift detected.

    `db` is a PostgresDB instance. `school_year` defaults to the district's
    most recent active rules row. The calculation samples a single
    (experience, lane) point — pick one that's typical for the postings
    being scraped (default: 5 yrs / BA, the median teacher posting).
    """
    if not db or not district:
        return []

    # Pull all active jobs for this district whose description contains
    # something dollar-shaped. Filter to teacher/classroom titles to avoid
    # admin postings (those have their own ranges that don't match calc).
    sql = """
        SELECT title, description
          FROM jobs
         WHERE district = %s
           AND is_active = TRUE
           AND description IS NOT NULL
           AND description ILIKE %s
    """
    try:
        with db._cursor() as cur:
            cur.execute(sql, (district, "%$%"))
            rows = cur.fetchall()
    except Exception as exc:
        logger.warning("salary_tripwire: db query failed for %s: %s",
                       district, exc)
        return []

    # Get the calculator's value for the sample point
    try:
        calc_value = _calc_sample_value(
            db, district,
            experience=sample_experience_years,
            lane=sample_lane,
            school_year=school_year,
        )
    except Exception as exc:
        logger.warning("salary_tripwire: calc lookup failed for %s: %s",
                       district, exc)
        return []
    if not calc_value:
        return []

    events: list[TripwireEvent] = []
    for title, desc in rows:
        if not _looks_classroom_teacher(title):
            continue
        posted = parse_salary_range(desc)
        if not posted:
            continue
        kind, diff = evaluate_drift(posted, calc_value)
        if kind == "within":
            continue
        events.append(TripwireEvent(
            district=district,
            title=title,
            posted_low=posted.low,
            posted_high=posted.high,
            calc_value=calc_value,
            drift_kind=kind,
            diff_pct=diff,
        ))
    return events


def _looks_classroom_teacher(title: str) -> bool:
    """Heuristic: is this title plausibly a classroom teacher post?
    Filters out admin / coach / specialist / sub roles whose postings
    don't follow the teacher salary schedule."""
    if not title:
        return False
    t = title.lower()
    # Strong rejects — admin / coach / specialist / sub
    rejects = (
        "principal", "director", "superintendent", "coach",
        "specialist", "coordinator", "substitute", "para",
        "psychologist", "social worker", "therapist", "nurse",
        "secretary", "custodian", "bus driver",
    )
    if any(r in t for r in rejects):
        return False
    # Strong accepts — explicit teacher / certified roles
    accepts = ("teacher", "certified", "licensed", "classroom")
    return any(a in t for a in accepts)


def _calc_sample_value(
    db,
    district: str,
    *,
    experience: int,
    lane: str,
    school_year: str | None,
) -> Optional[int]:
    """Look up the calc's output for (district, experience, lane).

    Returns the salary integer, or None if no schedule row matches.
    Uses the most recent school_year if not specified.
    """
    if school_year is None:
        # Pick the most-recent ACTIVE rules row
        with db._cursor() as cur:
            cur.execute(
                """SELECT school_year FROM salary_rules
                    WHERE district_name = %s AND status = 'active'
                    ORDER BY school_year DESC LIMIT 1""",
                (district,),
            )
            row = cur.fetchone()
        if not row:
            return None
        school_year = row[0]

    with db._cursor() as cur:
        cur.execute(
            """SELECT salary FROM salary_schedules
                WHERE district = %s AND school_year = %s
                  AND experience_years = %s AND lane = %s
                LIMIT 1""",
            (district, school_year, experience, lane),
        )
        row = cur.fetchone()
    return int(row[0]) if row else None
