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

    Note: Exclusions are handled separately via is_excluded() so that
    specific category matches (e.g. 'instructional coach') can override
    broad exclusion terms (e.g. 'coach').
    """
    job_lower = job_title.lower()

    # Check in priority order (highest first)
    priority = ["executive", "senior_admin", "instructional_coach", "school_admin", "early_childhood", "summer_school", "sped/interventionist", "elementary", "secondary", "student_support"]

    for category in priority:
        terms = title_categories.get(category, [])
        for term in terms:
            if term in job_lower:
                return category

    # Check any remaining categories not in the priority list
    for category, terms in title_categories.items():
        if category in priority or category == "_exclusions":
            continue
        for term in terms:
            if term in job_lower:
                return category

    return None


_ALLOWLIST = [
    "instructional coach",
    "speech language pathologist",
    "facilitator, preschool",
    "preschool facilitator",
    "internal",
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
    job_lower = job_title.lower()

    # Allowlisted titles are never excluded
    for phrase in _ALLOWLIST:
        if phrase in job_lower:
            return False

    check_text = f"{job_lower} {location.lower()}"
    for term in title_categories.get("_exclusions", []):
        if term in check_text:
            return True
    return False
