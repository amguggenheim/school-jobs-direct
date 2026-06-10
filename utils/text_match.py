"""Job title matching utilities."""

from __future__ import annotations

import re
from datetime import date
from functools import lru_cache


# "Teacher-Language Arts", "Teacher - Math", "Teacher–Science" → "language arts teacher".
# Also handles Boston's "Teacher - Foreign Language [Arabic], Gr. 7-12 (SY26-27)" by
# truncating the subject at the first comma/bracket/paren/grade-marker.
_TEACHER_PREFIX_RE = re.compile(r"^\s*teacher\s*[-–—]\s*(.+?)\s*$", re.IGNORECASE)
_SUBJECT_BOUNDARY_RE = re.compile(r"[,\[\(]|\s+gr\.|\s+\d")


def _normalize_for_match(title_lower: str) -> str:
    """Return an alt form of the title used only for pattern matching.

    BVSD uses "Teacher-Language Arts", Boston uses "Teacher - Foreign Language
    [Arabic], Gr. 7-12 (SY26-27)" — both need to match "{subject} teacher"
    patterns. This extracts the clean subject and rewrites, without affecting
    the title shown to users.
    """
    m = _TEACHER_PREFIX_RE.match(title_lower)
    if not m:
        return title_lower
    subject = m.group(1).strip()
    # Stop at comma/bracket/paren/grade-marker so we get just the subject
    parts = _SUBJECT_BOUNDARY_RE.split(subject, maxsplit=1)
    clean = parts[0].strip()
    if not clean:
        return title_lower
    return f"{clean} teacher"


def matches_any_title(
    job_title: str,
    title_categories: dict[str, list[str]],
    location: str = "",
) -> str | None:
    """Check if a job title matches any search term via case-insensitive substring.

    Returns the category name if matched, or None if no match.
    Categories are checked in priority order so a job matching multiple
    categories gets the highest-priority one.

    The combined title + location text is checked so that school-level
    indicators in the location (e.g. "Maple Elementary School") contribute
    to categorization.  Elementary/secondary are checked before school_admin
    so that when a school level is known it takes precedence over the
    generic role category.

    Note: Exclusions are handled separately via is_excluded() so that
    specific category matches (e.g. 'instructional coach') can override
    broad exclusion terms (e.g. 'coach').
    """
    title_lower = job_title.lower()
    title_alt = _normalize_for_match(title_lower)
    # Combined haystack — both forms so "Teacher-Language Arts" matches
    # the pattern "language arts teacher" without breaking any existing matches.
    title_search = title_lower if title_alt == title_lower else f"{title_lower} {title_alt}"
    check_text = f"{title_search} {location.lower()}"

    # Phase 0: Explicit category overrides — checked first to beat all other phases.
    for pattern, forced_cat in _CATEGORY_OVERRIDES:
        if pattern in title_search:
            return forced_cat

    # Phase 1: Check title-only for role categories (highest priority first).
    # Admin titles always win — "Principal, Elementary" → school_admin, not elementary.
    title_only_first = [
        "executive",
        "senior_admin",
        "school_admin",
        "instructional_coach",
        "summer_school",
        "student_support",
    ]
    for category in title_only_first:
        terms = title_categories.get(category, [])
        for term in terms:
            if _category_match(term, title_search):
                return category

    # Phase 2: Check combined title+location for school-level categories
    # so that location indicators (e.g. "Elementary School") contribute.
    priority = [
        "early_childhood",
        "sped/interventionist",
        "elementary",
        "secondary",
    ]

    for category in priority:
        terms = title_categories.get(category, [])
        for term in terms:
            if _category_match(term, check_text):
                return category

    # Phase 3: Check combined text for remaining role categories.
    for category in title_only_first:
        terms = title_categories.get(category, [])
        for term in terms:
            if _category_match(term, check_text):
                return category

    # Check any remaining categories not already checked
    checked = set(title_only_first) | set(priority)
    for category, terms in title_categories.items():
        if category in checked or category == "_exclusions":
            continue
        for term in terms:
            if _category_match(term, check_text):
                return category

    return None


def matches_any_title_with_attribution(
    job_title: str,
    title_categories: dict[str, list[str]],
    location: str = "",
) -> tuple[str | None, str | None, str | None]:
    """Like matches_any_title but also returns the deciding pattern + section.

    Returns: (category_or_None, matched_pattern_or_None, section_name_or_None)

    For Phase 0 overrides, section_name is "_overrides".
    For other phases, section_name is the category name itself (since each
    pattern lives in its category section in config/job_titles.txt).

    Used by the orchestrator to populate the cache's matched_pattern /
    decided_by_section columns so we can answer "which pattern caused this
    row?" and drive per-section cache invalidation.
    """
    title_lower = job_title.lower()
    title_alt = _normalize_for_match(title_lower)
    title_search = title_lower if title_alt == title_lower else f"{title_lower} {title_alt}"
    check_text = f"{title_search} {location.lower()}"

    for pattern, forced_cat in _CATEGORY_OVERRIDES:
        if pattern in title_search:
            return forced_cat, pattern, "_overrides"

    title_only_first = [
        "executive", "senior_admin", "school_admin",
        "instructional_coach", "summer_school", "student_support",
    ]
    for category in title_only_first:
        for term in title_categories.get(category, []):
            if _category_match(term, title_search):
                return category, term, category

    priority = ["early_childhood", "sped/interventionist", "elementary", "secondary"]
    for category in priority:
        for term in title_categories.get(category, []):
            if _category_match(term, check_text):
                return category, term, category

    for category in title_only_first:
        for term in title_categories.get(category, []):
            if _category_match(term, check_text):
                return category, term, category

    checked = set(title_only_first) | set(priority)
    for category, terms in title_categories.items():
        if category in checked or category == "_exclusions":
            continue
        for term in terms:
            if _category_match(term, check_text):
                return category, term, category

    return None, None, None


# Patterns that always map to a specific category regardless of priority order.
# Used when a title would otherwise be miscategorized due to competing patterns.
# Phase 1 (admin/coach) still takes precedence — these only override phase 2+.
_CATEGORY_OVERRIDES: list[tuple[str, str]] = [
    ("early childhood", "early_childhood"),  # ECE roles classified separately from school-level categories
    ("dual language", "elementary"),  # Immersion programs are elementary-focused despite broad terminology
    ("social worker", "student_support"),  # School social workers are support specialists, not teachers
    ("restorative practice", "student_support"),  # Restorative coordinators/coaches support students, not classroom teaching
    ("climate and culture", "school_admin"),  # School climate/culture roles are administrative/leadership positions
    ("english as a second language", "student_support"),  # ESL/ESOL typically support staff roles, not subject teachers
    ("english language development", "student_support"),  # ELD roles are language support, not subject matter instruction
    ("english language learning", "student_support"),  # ELL roles are student support, not classroom teaching
    # TOSA is usually instructional coach, but engagement-focused TOSA is student support
    ("tosa-engagement", "student_support"),  # Engagement-focused TOSA prioritizes student support over instruction
    ("tosa engagement", "student_support"),  # Engagement-focused TOSA prioritizes student support over instruction
    # MTSS / Title I TOSAs are interventionist roles, not subject-area coaching
    ("tosa-multi tiered", "student_support"),  # Multi-tiered systems of support TOSA is interventionist, not instructional coach
    ("tosa-multi-tiered", "student_support"),  # Multi-tiered systems of support TOSA is interventionist, not instructional coach
    ("tosa-mtss", "student_support"),  # MTSS TOSA role focuses on student interventions
    ("tosa - mtss", "student_support"),  # MTSS TOSA role focuses on student interventions
    # "Director of Orchestras" is a music teaching role; would otherwise hit
    # senior_admin via the generic 'director of' pattern.
    ("director of orchestras", "secondary"),  # Music directing role is secondary instruction, not administrative
    ("director of bands", "secondary"),  # Music directing role is secondary instruction, not administrative
    # Intensive Learning programs are sped — beat elementary/secondary
    # which would otherwise win via grade-level tokens in the title.
    ("intensive learning services", "sped/interventionist"),  # ILS is specialized sped programming, not grade-based
    ("intensive learning center", "sped/interventionist"),  # ILC centers are dedicated sped programs, not grade-based
    ("intensive learning program", "sped/interventionist"),  # ILP is sped-specific despite potential grade keywords
    # Cambridge "Teacher/Behavioral Specialist" → student_support.
    ("teacher/behavioral specialist", "student_support"),  # Behavioral specialist role prioritizes student support over subject instruction
    ("teacher / behavioral specialist", "student_support"),  # Behavioral specialist role prioritizes student support over subject instruction
]


_ALLOWLIST = [
    "instructional coach",
    "instructional coaching",
    "facilitator, preschool",
    "preschool facilitator",
    "social emotional learning specialist",
    # "School Psychologist - Long Term Substitute" would otherwise be killed
    # by !substitute / !long term sub. Narrow match (hyphen+space) so this
    # does NOT allowlist "School Psychologist Intern" (still excluded by
    # !psychologist intern).
    "school psychologist - ",
    # "Early Childhood Special Education Teacher Pool" would be killed by
    # !pool matching "teacher pool". Teacher pool postings are legitimate
    # hiring-pipeline listings, not aquatics roles.
    "teacher pool",
    "teachers pool",
    "hiring pool",
    "district hiring pool",
    "principal pool",
    # !deaf is a broad doorman match (interpreters, audiology) but kills
    # legit Teacher-of-the-Deaf positions across multiple districts. Use
    # specific teacher phrases — bare 'deaf and hard of hearing' over-
    # bypasses for "Educational Interpreter, Deaf and Hard of Hearing"
    # which is an aide-style role and should stay excluded.
    "teacher of the deaf",
    "teacher, deaf",
    "teacher - deaf",
    "teacher of the deaf and hard of hearing",
    # The slash-hyphenated form is a teacher-side spelling — interpreter
    # aides write "Deaf and Hard of Hearing" (with 'and'), not the
    # punctuation-condensed form. Narrow allowlist that protects the
    # teacher titles without re-allowing aide variants.
    "deaf/hard-of-hearing",
    "deaf/hard of hearing",
    "itinerant teacher of",
    # !severe needs catches Severe Needs Para Educator (correct) but also
    # Severe Needs Teacher across Cherry Creek / Summit / Weld RE-5J.
    "severe needs teacher",
    # BPS prefixes turnaround-school teaching jobs with "Turnaround:". The
    # !turnaround exclusion was meant for "Turnaround Initiative Coordinator"
    # roles, not the prefix on every BPS turnaround-school teacher.
    "turnaround: teacher",
    "turnaround: school-based",
    "turnaround: clinical",
    "turnaround: specialist",
    "turnaround: coordinator",
    "turnaround: assistant head",
    "turnaround: ml director",
    "turnaround principal",
    # !instructional support staff kills the Newton instructional-coach
    # category that uses this exact phrase.
    "instructional support staff-middle school",
    # !facilitator is broad; protect legit teacher-adjacent facilitators.
    "gifted and talented education facilitator",
    "co-teaching facilitator",
    # !homebound is too broad — Homebound Teacher is a real itinerant sped role.
    "homebound teacher",
    "teacher of the homebound",
    # !band director kills "Teacher- Band Director" which IS a secondary teacher.
    "teacher- band director",
    "teacher - band director",
    "music teacher and band director",
    "band director/teacher",
    # !enrollment kills "Concurrent Enrollment Teacher" (Aurora freshman seminar).
    "concurrent enrollment",
    # !nce instructor (Newton's NCE program) was also catching "scieNCE Instructor".
    "science instructor",
    # !ets (Boston BE/ETS alt-cert program) catches Cambridge "ETS, X" titles
    # which are legit teacher roles in a different program.
    "ets, ",
    "ets k-",
    # !transition services kills Glenbrook Special Education Teacher /
    # Vocational Teacher / SLP whose location includes "Transition Services".
    "special education teacher/case manager",
    "vocational teacher",
    "speech-language pathologist",
    # CTE teachers eaten by !construction (real teachers in CTE programs).
    # Narrow to teacher-prefix so "Paraprofessional, Vocational (CTE) -
    # Construction Technology" stays excluded by !paraprofessional+.
    "teacher-cte architecture",
    "teacher - cte architecture",
    "teacher-cte construction",
    "teacher - cte construction",
    "teacher-cte pharmacy",
    "teacher - cte pharmacy",
    "costume design and construction",
    "construction craft laborer",
    # CTE teachers eaten by !technician (e.g. "CTE Aerospace Technician Teacher").
    "technician teacher",
    "pharmacy technician",
    "aerospace technician",
    # Boston "Turnaround: Specialist (BTU), LAB Cluster" — sped.
    # Use the more specific phrase, not bare 'lab cluster' — bare phrase
    # over-bypasses for "Paraprofessional [sped sub/sep. aide, lab cluster]"
    # which is an aide role and should stay excluded by !paraprofessional.
    "specialist (btu), lab cluster",
    "specialist (btu) lab cluster",
    # Cambridge "Teacher/Behavioral Specialist" — sped-adjacent teaching
    # role. Without this, !behavioral specialist excludes it. Pairs with
    # the Phase 0 override below so it lands in student_support.
    "teacher/behavioral specialist",
    "teacher / behavioral specialist",
    # Special Education Team Chair (Malden) eaten by !team chair — admin role.
    "special education team chair",
    "team chair, special education",
]


def is_excluded(
    job_title: str,
    title_categories: dict[str, list[str]],
    location: str = "",
) -> bool:
    """Check if a job should be excluded based on exclusion terms.

    Returns True if the job matches any exclusion term, unless the
    title matches an allowlisted phrase.
    """
    return get_exclusion_reason(job_title, title_categories, location) is not None


@lru_cache(maxsize=4096)
def _compile_category_pattern(term: str) -> "re.Pattern[str] | None":
    """Compile a *category* pattern as a word-bounded regex IF it's a single
    alphanumeric word, else return None (caller falls back to substring).

    Why selective: most category patterns are already multi-word phrases
    ("instructional coach", "3rd grade", "head of school") where boundaries
    are implicit and substring works fine. The risk class is short single
    words ("principal", "dean", "secondary", "summer") that would otherwise
    substring-match unrelated text.

    Examples:
        "principal"          → \\bprincipal\\b   (won't match "principalship")
        "secondary"          → \\bsecondary\\b   (won't match "secondaries")
        "instructional coach" → None              (substring is fine)
        "teacher-cte"        → None              (already specific via dash)
        "3rd grade"          → None              (multi-word)
    """
    if not term or not term.isalnum():
        return None
    return re.compile(r"\b" + re.escape(term) + r"\b")


def _category_match(term: str, haystack: str) -> bool:
    """Does `term` match `haystack`? Word-bounded for single-word terms,
    substring for everything else. See _compile_category_pattern."""
    compiled = _compile_category_pattern(term)
    if compiled is not None:
        return compiled.search(haystack) is not None
    return term in haystack


@lru_cache(maxsize=4096)
def _compile_exclusion(term: str) -> "re.Pattern[str]":
    """Compile an exclusion term into a word-boundary regex.

    Word boundaries are added at each end of the pattern only when that
    end is alphanumeric. This way:

    - `bond`        → `\\bbond\\b`        — won't match "Carbondale"
    - `intern`      → `\\bintern\\b`      — won't match "International"
    - `ets`         → `\\bets\\b`         — won't match "facets"
    - `ns manager,` → `\\bns manager,`    — comma already anchors the right edge
    - `aide-`       → `\\baide-`          — dash already anchors the right edge
    - `apply directly with` → `\\bapply directly with\\b`

    Without this, short exclusions match substrings inside unrelated words
    (the original "Carbondale → !bond" / "Science → !nce instructor" /
    "International → !intern" class of bugs).

    NOTE: Full word boundaries mean "intern" no longer matches "interns" or
    "internship". When the plural / suffix matters, add it as a separate
    exclusion pattern (`!interns`, `!internship`, etc.).
    """
    if not term:
        return re.compile("")
    parts: list[str] = []
    if term[0].isalnum():
        parts.append(r"\b")
    parts.append(re.escape(term))
    if term[-1].isalnum():
        parts.append(r"\b")
    return re.compile("".join(parts))


# School-year pattern detection — used to filter stale "next year" listings.
#
# Variants seen in production titles:
#   "2026-2027 SY"           → start_year=2026
#   "2026-2027 School Year"  → start_year=2026
#   "2026 - 2027"            → start_year=2026
#   "School Year 2026-2027"  → start_year=2026
#   "School Year 2026 - 2027"→ start_year=2026
#   "SY26-27"                → start_year=2026
#   "SY2627"                 → start_year=2026
#   "(SY26-27)"              → start_year=2026
#
# Pattern matches the FIRST four-digit year of the SY range. Two-digit
# variants (SY26-27) are expanded to 20XX.
_SY_PATTERNS = (
    re.compile(r"\b(20\d{2})\s*[-–]\s*20\d{2}\b"),         # 2026-2027 / 2026 – 2027
    re.compile(r"sy\s*(\d{2})\s*[-–]?\s*\d{2}\b"),          # SY26-27 / SY2627 / SY 26-27
    # Space-separated form is only safe in "school year YYYY YYYY" context —
    # bare "2026 2027" elsewhere could be totally unrelated text.
    re.compile(r"school\s*year\s*(20\d{2})\s+20\d{2}\b"),
)


def _current_school_year_start(today: date | None = None) -> int:
    """Return the start year of the current US K-12 school year.

    Convention: school year starts ~August. Anything from Jan–Jul
    belongs to the SY that started the previous calendar year. So
    today=2026-05-02 → current SY is 2025-2026, start_year=2025.
    """
    today = today or date.today()
    return today.year if today.month >= 8 else today.year - 1


def is_future_school_year(title: str, today: date | None = None) -> bool:
    """True if the title references a school year that hasn't started yet.

    Examples (today = 2026-05-02, current SY start = 2025):
        "Teacher 2025-2026 SY"            → False (current)
        "Teacher 2024-2025 SY"            → False (past — descriptive only)
        "Teacher 2026-2027 SY"            → True  (future)
        "Teacher (SY26-27)"               → True
        "Teacher School Year 2026 - 2027" → True
        "Math Teacher"                    → False (no SY token)

    Used in two places:
        1. Orchestrator categorization pipeline — stale future-SY listings
           (>60 days old) are deactivated on insert.
        2. Startup migration — sweep currently-active rows that match.
    """
    if not title:
        return False
    title_lower = title.lower()
    current_start = _current_school_year_start(today)

    for pat in _SY_PATTERNS:
        for m in pat.finditer(title_lower):
            year_str = m.group(1)
            if len(year_str) == 2:
                start_year = 2000 + int(year_str)
            else:
                start_year = int(year_str)
            # Guardrail: ignore plausible-but-out-of-band years (e.g. UUID
            # fragments that look like 1999-2000). Stick to 2000–2099.
            if 2000 <= start_year <= 2099 and start_year > current_start:
                return True
    return False


def get_exclusion_reason(
    job_title: str,
    title_categories: dict[str, list[str]],
    location: str = "",
) -> str | None:
    """Return the exclusion term that matched, or None if not excluded.

    Same logic as is_excluded() but returns the specific term that
    triggered the exclusion so it can be reported in audit emails.
    """
    job_lower = job_title.lower()
    # Also check the swap-normalized form so allowlists like
    # "severe needs teacher" hit "Teacher - Special Education Severe Needs"
    # (which normalizes to "special education severe needs teacher").
    # Without this, the categorization layer would see the swapped form
    # but the exclusion layer wouldn't, and the allowlist-as-bypass story
    # would silently skip prefix-style titles.
    job_alt = _normalize_for_match(job_lower)
    haystack = job_lower if job_alt == job_lower else f"{job_lower} {job_alt}"

    # Allowlisted titles are never excluded
    for phrase in _ALLOWLIST:
        if phrase in haystack:
            return None

    check_text = f"{haystack} {location.lower()}"
    for term in title_categories.get("_exclusions", []):
        if _compile_exclusion(term).search(check_text):
            return term
    return None
