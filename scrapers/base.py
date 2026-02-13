"""Abstract base class for all scrapers."""

from __future__ import annotations

import logging
import random
import time
from abc import ABC, abstractmethod
from urllib.parse import urlparse

import requests

from storage.models import JobListing

logger = logging.getLogger(__name__)

# Try to import fake-useragent; fall back gracefully
try:
    from fake_useragent import UserAgent as _FakeUA
    _ua_provider = _FakeUA(fallback="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
except ImportError:
    _ua_provider = None


class ScraperBlocked(Exception):
    """Raised when a district returns 403 or 429."""


def _random_ua() -> str:
    """Return a random realistic browser User-Agent string."""
    if _ua_provider:
        return _ua_provider.random
    return "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"


class BaseScraper(ABC):
    """Base class for district career page scrapers."""

    # Shared Playwright browser instance — set by run_scrape() so that
    # multiple browser-based scrapers reuse one Chromium process instead
    # of launching a new one per district.
    _shared_browser = None

    def __init__(self, district_config: dict, scraping_settings: dict):
        self.district_name = district_config["name"]
        self.base_url = district_config["url"]
        self.config = district_config
        self.delay = scraping_settings.get("request_delay_seconds", 2)
        self.timeout = scraping_settings.get("request_timeout_seconds", 30)
        self.user_agent = scraping_settings.get("user_agent", _random_ua())
        self.max_retries = scraping_settings.get("max_retries", 2)
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": self.user_agent,
            "Referer": self.base_url,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        })
        self._redirected_url: str | None = None

    def _jitter_delay(self) -> None:
        """Sleep for a random interval to avoid metronome timing."""
        time.sleep(random.uniform(3.0, 7.0))

    def _get_browser(self):
        """Return the shared Playwright browser, or launch a new one."""
        if BaseScraper._shared_browser and BaseScraper._shared_browser.is_connected():
            return BaseScraper._shared_browser
        return None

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
                self._jitter_delay()
                resp = self.session.get(url, **kwargs)
                if resp.status_code in (403, 429):
                    raise ScraperBlocked(
                        f"{resp.status_code} from {self.district_name}"
                    )
                resp.raise_for_status()
                self._check_redirect(url, str(resp.url))
                return resp
            except ScraperBlocked:
                raise
            except requests.RequestException as e:
                last_error = e
                logger.warning(
                    f"[{self.district_name}] Request attempt {attempt} failed: {e}"
                )
        raise last_error

    def _check_redirect(self, original_url: str, final_url: str) -> None:
        """Detect meaningful redirects (not just http→https)."""
        orig = urlparse(original_url)
        final = urlparse(final_url)
        # Ignore scheme-only changes (http→https)
        if orig._replace(scheme=final.scheme) == final:
            return
        if orig.netloc != final.netloc or orig.path.rstrip("/") != final.path.rstrip("/"):
            self._redirected_url = final_url
            logger.info(
                "[%s] Detected redirect: %s → %s",
                self.district_name, original_url, final_url,
            )

    def _post(self, url: str, **kwargs) -> requests.Response:
        """Make a POST request with retry logic and politeness delay."""
        kwargs.setdefault("timeout", self.timeout)
        last_error = None
        for attempt in range(1, self.max_retries + 1):
            try:
                self._jitter_delay()
                resp = self.session.post(url, **kwargs)
                if resp.status_code in (403, 429):
                    raise ScraperBlocked(
                        f"{resp.status_code} from {self.district_name}"
                    )
                resp.raise_for_status()
                return resp
            except ScraperBlocked:
                raise
            except requests.RequestException as e:
                last_error = e
                logger.warning(
                    f"[{self.district_name}] POST attempt {attempt} failed: {e}"
                )
        raise last_error
