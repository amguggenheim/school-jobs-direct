"""Colorado-specific scrapers.

CDE (Colorado Department of Education) transparency portal, CASB archives,
and other state-level salary/CBA resources.
"""

from typing import Callable, Dict


async def cde_transparency_discover(district: str, session) -> list:
    """Search Colorado Department of Education transparency portal.

    Stub for now — would call existing artemis.scrapers.cde_transparency logic.
    CDE publishes per-district financial pages at:
    https://www.cde.state.co.us/cdefinance/{district_slug}/

    Returns:
        list[dict]: candidates with keys (url, title, snippet, source, ...)
    """
    # TODO: Implement when integrating state-specific pipeline
    return []


async def casb_wayback_discover(district: str, session) -> list:
    """Search CASB (Colorado Association of School Boards) archive via Wayback Machine.

    CASB publishes member resources (contract samples, salary surveys) at
    casb.org. Wayback archive offers historical snapshots.

    Returns:
        list[dict]: candidates with keys (url, title, snippet, source, ...)
    """
    # TODO: Implement when integrating state-specific pipeline
    return []


def get_state_scrapers() -> Dict[str, Callable]:
    """Return Colorado-specific scraper discover functions.

    Returns:
        Dict mapping scraper name → discover function.
        Names must NOT overlap with generic scraper names.
    """
    return {
        "cde_transparency": cde_transparency_discover,
        "casb_wayback": casb_wayback_discover,
    }
