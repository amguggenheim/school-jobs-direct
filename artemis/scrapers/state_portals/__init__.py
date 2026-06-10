"""State-specific scrapers for multi-state Artemis.

Provides a unified interface to load generic + state-specific scraper
discover() functions. State-specific modules are optional — if missing,
only generic scrapers are returned.

Usage:
    from artemis.scrapers.state_portals import load_state_scrapers
    scrapers = load_state_scrapers("colorado")
    # Returns: {
    #     "direct_crawl": <discover function>,
    #     "wayback": <discover function>,
    #     ...
    #     "cde_transparency": <discover function>,  # CO-specific
    #     "casb_wayback": <discover function>,      # CO-specific
    # }
"""

from importlib import import_module
from typing import Callable, Dict


def load_state_scrapers(state: str) -> Dict[str, Callable]:
    """Load all scrapers (generic + state-specific) for a given state.

    Args:
        state: State name (e.g., "colorado", "kansas"). Case-insensitive.

    Returns:
        Dict mapping scraper name → discover function. Generic scrapers
        work for all states. State-specific scrapers (if present) override
        or augment the generic set.

    Each function has signature:
        discover(district_name: str, ...) -> list[dict]

    Falls back to generic scrapers if state-specific module not found.
    Missing generic scrapers (malformed imports) are silently skipped.
    """
    scrapers: Dict[str, Callable] = {}

    # Generic scrapers that work for all states
    generic_scraper_names = [
        "direct_crawl",
        "wayback",
        "boarddocs",
        "boardbook",
        "diligent",
        "google_search",
        "bing_search",
        "ddg_search",
        "union_associations",
        "nctq",
        "news_search",
        "propublica_990",
        "html_render",
        "google_drive_public",
    ]

    # Load generic scrapers
    for scraper_name in generic_scraper_names:
        try:
            mod = import_module(f"artemis.scrapers.{scraper_name}")
            # Each scraper module must export a discover() function
            if hasattr(mod, "discover"):
                scrapers[scraper_name] = mod.discover
        except (ImportError, AttributeError):
            # Silently skip if module not found or has no discover()
            pass

    # Load state-specific scrapers if available
    state_key = state.lower()
    try:
        state_mod = import_module(f"artemis.scrapers.state_portals.{state_key}")
        if hasattr(state_mod, "get_state_scrapers"):
            state_scrapers = state_mod.get_state_scrapers()
            if isinstance(state_scrapers, dict):
                scrapers.update(state_scrapers)
    except ImportError:
        # No state-specific scrapers for this state — that's OK
        pass

    return scrapers


__all__ = ["load_state_scrapers"]
