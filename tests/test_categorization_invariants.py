"""Categorization invariants — catch the classes of bugs we keep hitting.

These aren't unit tests of specific patterns. They're invariants the
matcher should hold regardless of which patterns are in the config.

Two main protections here:

1. Allowlist coupling — every entry in _ALLOWLIST exists to bypass an
   overly-broad exclusion. But that only helps if the title also matches
   a category pattern; otherwise the title slips past exclusion and lands
   in "no category match." This test constructs a synthetic title from
   each allowlist entry and asserts it categorizes successfully.

   Catches the failure mode that hit us in this session: shipping
   "co-teaching facilitator" allowlist + forgetting to add "co-teaching"
   to instructional_coach patterns.

2. Must-classify invariant — any title that contains the word "teacher"
   AND passes exclusion AND isn't otherwise junk should categorize. Pure
   teacher titles should never land in __UNKNOWN__ silently. We carve out
   known acceptable misses (rare phrasings, edge cases) via an explicit
   waiver list rather than letting the silent-failure rate creep upward.
"""

from __future__ import annotations

import pytest

from utils.config_loader import load_job_titles
from utils.text_match import (
    _ALLOWLIST,
    get_exclusion_reason,
    matches_any_title,
)


CONFIG_PATH = "config/job_titles.txt"


@pytest.fixture(scope="module")
def categories() -> dict[str, list[str]]:
    return load_job_titles(CONFIG_PATH)


# ---------------------------------------------------------------------------
# 1. Allowlist coupling
# ---------------------------------------------------------------------------


def _synthesize_title(allowlist_phrase: str) -> str:
    """Build a plausible job title from an allowlist phrase.

    Most allowlist entries are already complete title fragments
    (e.g. "teacher of the deaf"); some are bare contextual phrases
    (e.g. "ets, ", "lab cluster"). For the latter we wrap with a
    "Teacher" suffix/prefix to construct something realistic.
    """
    p = allowlist_phrase.strip().rstrip(",").rstrip("-").rstrip("/").strip()
    if "teacher" in p or "specialist" in p or "coach" in p or "counselor" in p:
        return p
    if p.endswith(" cluster") or p in {"science instructor"}:
        return p
    # Generic fallback — wrap as a title role.
    return f"Teacher - {p}"


# A few allowlist phrases are intentionally narrow context tokens, not
# directly classifiable on their own. We waive them — they protect titles
# that are categorized via OTHER tokens in the same title (e.g. "ets, "
# protects Cambridge "ETS, X Teacher" titles where the "Teacher" part
# does the categorizing).
_ALLOWLIST_WAIVED = {
    "ets, ",
    "ets k-",
    "facilitator, preschool",
    "preschool facilitator",
    "preschool enrichment",
    "school psychologist - ",
    "teacher pool",
    "teacher/behavioral",
    "teacher / behavioral",
    "instructional support staff-middle school",
    "instructional support staff-elementary",
    "construction craft laborer",
    # short generic phrases that need a real title around them
    "deaf and hard of hearing",
    "deaf/hard of hearing",
    "deaf/hard-of-hearing",
    "itinerant teacher of",
    "team chair, special education",
    # turnaround:* are BPS title prefixes — the real title has the subject
    # after the prefix (e.g. "Turnaround: Teacher - Vocational Tech [Carpentry]").
    # Each of these has been verified to categorize correctly when paired
    # with its subject; the bare prefix isn't classifiable.
    "turnaround: teacher",
    "turnaround: school-based",
    "turnaround: clinical",
    "turnaround: specialist",
    "turnaround: coordinator",
    "turnaround: assistant head",
    "turnaround: ml director",
    "turnaround principal",
    # Hiring-pool variants — protect titles like "Secondary Math Teachers
    # (9-12) (District Hiring Pool)" from !pool. The actual classification
    # comes from the subject/grade-level part of the title.
    "teachers pool",
    "hiring pool",
    "district hiring pool",
    "principal pool",
}


@pytest.mark.parametrize("phrase", [p for p in _ALLOWLIST if p not in _ALLOWLIST_WAIVED])
def test_allowlist_phrase_classifies(phrase: str, categories: dict[str, list[str]]) -> None:
    """Every protected allowlist phrase must produce a categorizable title.

    If this fails, you allowlisted a phrase to bypass an exclusion but
    forgot to add a corresponding category pattern. Add the pattern, or
    add the phrase to _ALLOWLIST_WAIVED with a comment explaining why.
    """
    synthetic = _synthesize_title(phrase)
    reason = get_exclusion_reason(synthetic, categories, "")
    assert reason is None, (
        f"Allowlist phrase {phrase!r} → synthetic title {synthetic!r} "
        f"is being excluded by !{reason}. The allowlist should override "
        f"this — check the exact phrase placement."
    )
    cat = matches_any_title(synthetic, categories, "")
    assert cat is not None, (
        f"Allowlist phrase {phrase!r} → synthetic title {synthetic!r} "
        f"passes exclusion but has no category pattern matching it. Add a "
        f"category pattern, or add the phrase to _ALLOWLIST_WAIVED."
    )


# ---------------------------------------------------------------------------
# 2. Must-classify invariant: teacher titles
# ---------------------------------------------------------------------------


# Titles containing "teacher" that are LEGITIMATELY excluded — student
# teachers, mentor teachers (who are excluded by policy), substitute
# teacher pools, and so on. New entries here should come with a one-line
# justification.
# Each entry: (title, location, why-excluded). location matters for some
# (charter-school cases hit !charter via the location field).
_TEACHER_TITLES_THAT_SHOULD_EXCLUDE = [
    # Substitutes / interns / aides
    ("Substitute Teacher", "", "subs are excluded by !substitute+"),
    ("Substitute Teaching Pool", "", "!substitutes plural"),
    ("Guest Teacher", "", "guest teachers are excluded by !guest teacher"),
    ("Student Teacher", "", "intern-style placements are excluded"),
    ("Mentor Teacher", "", "mentor stipends excluded by !mentor teacher"),
    ("Long-Term Sub Teacher", "", "subs are excluded"),
    ("Acting Instructional Aide Teacher", "", "aide-level role"),
    ("Teaching Assistant", "", "!teaching assistant"),
    ("Math Tutor", "", "!tutor+"),
    ("Reading Tutoring Coordinator", "", "!tutoring suffix variant"),
    # Athletics/coaching (excluded by !coach / sport-specific)
    ("Athletic Coach", "", "!athletic + !coach"),
    ("Football Coach", "", "!football"),
    ("Soccer Coach", "", "!soccer"),
    # Operations / non-teaching
    ("Bus Driver", "", "!bus driver"),
    ("Custodian", "", "!custodian"),
    ("Cafeteria Worker", "", "!cafeteria worker"),
    ("Building Maintenance Technician", "", "!maintenance + !technician"),
    ("Network Administrator", "", "!network administrator"),
    ("HVAC Technician", "", "!hvac + !technician"),
    ("Behavior Technician", "", "!technician — RBT aide-level"),
    ("Lunch Monitor", "", "!monitor+"),
    ("Recess Monitor", "", "!monitor+"),
    # Stipends + after-school programs
    ("Stipend Opportunity: Curriculum Writer", "", "!stipend"),
    ("After School Program Teacher", "", "!after school program"),
    ("Summer Camp Counselor", "", "!summer camp / !camp counselor — recreational, not ESY"),
    # Internships proper
    ("Teaching Internship - Fall 2026", "", "!internship"),
    # Aides plural / generic aide tokens
    ("Classroom Aide", "", "!classroom aide"),
    ("Education Para", "", "!education para"),
    ("Special Education Para Educator", "", "!para educator"),
]

_TEACHER_TITLES_THAT_SHOULD_CATEGORIZE = [
    ("Math Teacher", ""),
    ("3rd Grade Teacher", ""),
    ("English Teacher", ""),
    ("Special Education Teacher", ""),
    ("Kindergarten Teacher", ""),
    ("Music Teacher", ""),
    ("PE Teacher", ""),
    ("Art Teacher", ""),
    ("ELA Teacher", ""),
    ("Reading Teacher", ""),
    ("Science Teacher", ""),
    ("Social Studies Teacher", ""),
    ("Preschool Teacher", ""),
    ("Pre-K Teacher", ""),
    ("Spanish Teacher", ""),
    ("Math Teacher - Boston International HS", ""),  # location-side intern false-positive guard
    ("7th Grade Science Teacher", "Roaring Fork Schools — Carbondale"),  # bond false-positive guard
    ("Science Instructor", ""),  # nce instructor false-positive guard
]


@pytest.mark.parametrize("title,location", _TEACHER_TITLES_THAT_SHOULD_CATEGORIZE)
def test_teacher_titles_categorize(
    title: str, location: str, categories: dict[str, list[str]]
) -> None:
    """Plain teacher titles must categorize.

    Catches the "we shipped an exclusion that ate a teacher class" failure
    mode. New regressions of this kind should fix the matcher / config,
    not weaken the assertion."""
    reason = get_exclusion_reason(title, categories, location)
    assert reason is None, (
        f"Title {title!r} (loc={location!r}) was excluded by !{reason} — "
        f"this looks like an over-broad doorman. Either tighten the "
        f"exclusion or add a specific allowlist phrase."
    )
    cat = matches_any_title(title, categories, location)
    assert cat is not None, (
        f"Title {title!r} (loc={location!r}) passed exclusion but no "
        f"category matched. Add a category pattern."
    )


@pytest.mark.parametrize("title,location,reason", _TEACHER_TITLES_THAT_SHOULD_EXCLUDE)
def test_teacher_titles_that_should_exclude_still_do(
    title: str, location: str, reason: str, categories: dict[str, list[str]]
) -> None:
    """Sanity check — these *should* still be excluded after any matcher
    change. If you weakened !substitute, you're probably about to ship
    a regression. Location is checked too because some exclusions (like
    !charter) match school names in the location field."""
    excl = get_exclusion_reason(title, categories, location)
    assert excl is not None, (
        f"Title {title!r} (loc={location!r}) should be excluded ({reason}) "
        f"but is now passing exclusion. Did you weaken a doorman?"
    )
