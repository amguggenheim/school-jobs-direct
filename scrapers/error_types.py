"""Scraper error classification enum for standardized failure tracking."""

from enum import Enum


class ScraperErrorType(Enum):
    """Standardized error types for scraper failures.

    These values are stored in the scraper_failures table to enable
    analysis of failure modes across the scraper fleet.
    """

    TIMEOUT = "timeout"
    DNS = "dns"
    HTTP_403 = "http_403"
    PARSE = "parse"
    EMPTY = "empty"
    UNKNOWN = "unknown"

    def __str__(self) -> str:
        """Return the string value for database storage."""
        return self.value
