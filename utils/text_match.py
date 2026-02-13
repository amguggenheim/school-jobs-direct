"""Job title matching utilities."""

from __future__ import annotations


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
    check_text = f"{title_lower} {location.lower()}"

    # Generic admin titles where location SHOULD determine school level.
    # e.g. "Principal" at "Maple Elementary School" → elementary, not school_admin.
    _LOCATION_SENSITIVE_ADMIN = {
        "principal", "vice principal", "assistant principal", "associate principal",
    }

    # Phase 1: Check title-only for role categories that should NOT be
    # overridden by school-level indicators in the location.
    # e.g. "Division Head" at "Wheeling High School" → school_admin, not secondary.
    title_only_first = [
        "executive",
        "senior_admin",
        "instructional_coach",
        "summer_school",
        "student_support",
    ]
    for category in title_only_first:
        terms = title_categories.get(category, [])
        for term in terms:
            if term in title_lower:
                return category

    # Phase 1b: Check school_admin title-only, but skip generic principal
    # terms so location can contribute to elementary/secondary in Phase 2.
    for term in title_categories.get("school_admin", []):
        if term in title_lower and term not in _LOCATION_SENSITIVE_ADMIN:
            return "school_admin"

    # Phase 2: Check combined title+location for school-level categories
    # so that location indicators (e.g. "Elementary School") contribute.
    # Generic admin titles like "Principal" fall through here so the location wins.
    priority = [
        "early_childhood",
        "sped/interventionist",
        "elementary",
        "secondary",
    ]

    for category in priority:
        terms = title_categories.get(category, [])
        for term in terms:
            if term in check_text:
                return category

    # Phase 3: Check combined text for remaining role categories.
    # Generic admin titles that didn't match a school level land here as school_admin.
    for term in title_categories.get("school_admin", []):
        if term in check_text:
            return "school_admin"

    for category in title_only_first:
        terms = title_categories.get(category, [])
        for term in terms:
            if term in check_text:
                return category

    # Check any remaining categories not already checked
    checked = set(title_only_first) | set(priority)
    for category, terms in title_categories.items():
        if category in checked or category == "_exclusions":
            continue
        for term in terms:
            if term in check_text:
                return category

    return None


_ALLOWLIST = [
    "instructional coach",
    "instructional coaching",
    "speech language pathologist",
    "facilitator, preschool",
    "preschool facilitator",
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

    # Allowlisted titles are never excluded
    for phrase in _ALLOWLIST:
        if phrase in job_lower:
            return None

    check_text = f"{job_lower} {location.lower()}"
    for term in title_categories.get("_exclusions", []):
        if term in check_text:
            return term
    return None
