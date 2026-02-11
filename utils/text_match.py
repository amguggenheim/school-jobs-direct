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

    Titles matching any term in the "_exclusions" list are rejected.
    Exclusions are checked against both the title and location fields.
    """
    job_lower = job_title.lower()
    check_text = f"{job_lower} {location.lower()}"

    # Check exclusions against title + location
    for term in title_categories.get("_exclusions", []):
        if term in check_text:
            return None

    # Check in priority order: school_admin > teacher (add more as needed)
    priority = ["executive", "senior_admin", "school_admin", "district_admin", "teacher"]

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


def is_excluded(
    job_title: str,
    title_categories: dict[str, list[str]],
    location: str = "",
) -> bool:
    """Check if a job should be excluded based on exclusion terms.

    Returns True if the job matches any exclusion term.
    """
    check_text = f"{job_title.lower()} {location.lower()}"
    for term in title_categories.get("_exclusions", []):
        if term in check_text:
            return True
    return False
