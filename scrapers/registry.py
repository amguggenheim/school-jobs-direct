"""Registry mapping scraper type names to scraper classes."""

from __future__ import annotations

import logging

from .base import BaseScraper

logger = logging.getLogger(__name__)

# Lazy imports to avoid requiring all dependencies at startup
_SCRAPER_MAP: dict[str, str] = {
    "applitrack": "scrapers.applitrack:AppliTrackScraper",
    "workday": "scrapers.workday:WorkdayScraper",
    "oracle_hcm": "scrapers.oracle_hcm:OracleHCMScraper",
    # Oracle Taleo — a different product generation from oracle_hcm above,
    # with an incompatible API. Not interchangeable with it.
    "taleo": "scrapers.taleo:TaleoScraper",
    "infor_paradox": "scrapers.infor_paradox:InforParadoxScraper",
    "browser": "scrapers.browser_scraper:BrowserScraper",
    "generic_html": "scrapers.generic_html:GenericHTMLScraper",
    "redrover": "scrapers.redrover:RedRoverScraper",
    "schoolspring": "scrapers.schoolspring:SchoolSpringScraper",
    "edjoin": "scrapers.edjoin:EdJoinScraper",
    "jazzhr": "scrapers.jazzhr:JazzHRScraper",
}


def get_scraper(district_config: dict, scraping_settings: dict) -> BaseScraper:
    """Instantiate the correct scraper for a given district config."""
    scraper_type = district_config.get("scraper", "generic_html")

    if scraper_type not in _SCRAPER_MAP:
        logger.warning(
            f"Unknown scraper type '{scraper_type}' for {district_config['name']}, "
            f"falling back to generic_html"
        )
        scraper_type = "generic_html"

    module_path, class_name = _SCRAPER_MAP[scraper_type].split(":")

    try:
        import importlib
        module = importlib.import_module(module_path)
        scraper_class = getattr(module, class_name)
        return scraper_class(district_config, scraping_settings)
    except ImportError as e:
        logger.warning(
            f"Could not import {scraper_type} scraper ({e}), "
            f"falling back to generic_html"
        )
        from .generic_html import GenericHTMLScraper
        return GenericHTMLScraper(district_config, scraping_settings)
