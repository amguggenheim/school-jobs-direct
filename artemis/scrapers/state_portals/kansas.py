"""Kansas-specific scrapers.

KSDE (Kansas State Department of Education) resources and state-level
salary/CBA discovery tools.
"""

from typing import Callable, Dict


async def kansas_ksde_discover(district: str, session) -> list:
    """Search Kansas State Department of Education website.

    KSDE publishes district data, including some salary/employment
    information at ksde.org.

    Returns:
        list[dict]: candidates with keys (url, title, snippet, source, ...)
    """
    # TODO: Implement when integrating state-specific pipeline
    return []


async def kansas_school_finance_discover(district: str, session) -> list:
    """Search Kansas School Finance Portal.

    State maintains public school finance data with per-district reports.

    Returns:
        list[dict]: candidates with keys (url, title, snippet, source, ...)
    """
    # TODO: Implement when integrating state-specific pipeline
    return []


def get_state_scrapers() -> Dict[str, Callable]:
    """Return Kansas-specific scraper discover functions.

    Returns:
        Dict mapping scraper name → discover function.
        Names must NOT overlap with generic scraper names.
    """
    return {
        "kansas_ksde": kansas_ksde_discover,
        "kansas_school_finance": kansas_school_finance_discover,
    }
