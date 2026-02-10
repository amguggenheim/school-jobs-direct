"""Abstract base class for all scrapers."""

from __future__ import annotations

import logging
import time
from abc import ABC, abstractmethod

import requests

from storage.models import JobListing

logger = logging.getLogger(__name__)


class BaseScraper(ABC):
    """Base class for district career page scrapers."""

    def __init__(self, district_config: dict, scraping_settings: dict):
        self.district_name = district_config["name"]
        self.base_url = district_config["url"]
        self.config = district_config
        self.delay = scraping_settings.get("request_delay_seconds", 2)
        self.timeout = scraping_settings.get("request_timeout_seconds", 30)
        self.user_agent = scraping_settings.get(
            "user_agent", "DistrictJobScraper/1.0"
        )
        self.max_retries = scraping_settings.get("max_retries", 2)
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": self.user_agent})

    @abstractmethod
    def fetch_listings(self) -> list[JobListing]:
        """Fetch all job listings from this district's career page.

        Returns a list of JobListing objects with at minimum:
        district, title, and url populated.
        """
        ...

    def _get(self, url: str, **kwargs) -> requests.Response:
        """Make a GET request with retry logic and politeness delay."""
        kwargs.setdefault("timeout", self.timeout)
        last_error = None
        for attempt in range(1, self.max_retries + 1):
            try:
                time.sleep(self.delay)
                resp = self.session.get(url, **kwargs)
                resp.raise_for_status()
                return resp
            except requests.RequestException as e:
                last_error = e
                logger.warning(
                    f"[{self.district_name}] Request attempt {attempt} failed: {e}"
                )
        raise last_error

    def _post(self, url: str, **kwargs) -> requests.Response:
        """Make a POST request with retry logic and politeness delay."""
        kwargs.setdefault("timeout", self.timeout)
        last_error = None
        for attempt in range(1, self.max_retries + 1):
            try:
                time.sleep(self.delay)
                resp = self.session.post(url, **kwargs)
                resp.raise_for_status()
                return resp
            except requests.RequestException as e:
                last_error = e
                logger.warning(
                    f"[{self.district_name}] POST attempt {attempt} failed: {e}"
                )
        raise last_error
