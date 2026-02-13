"""Abstract base class for all scrapers."""

from __future__ import annotations

import logging
import random
import threading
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
    """Raised when a district returns 403 or 429.

    Attributes:
        status_code: The HTTP status code that triggered the block.
        permanent: True for 403 (likely IP ban), False for 429 (throttle).
    """

    def __init__(self, message: str, status_code: int = 403):
        super().__init__(message)
        self.status_code = status_code
        self.permanent = status_code == 403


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
    _browser_lock = threading.Lock()

    def __init__(self, district_config: dict, scraping_settings: dict):
        self.district_name = district_config["name"]
        self.base_url = district_config["url"]
        self.config = district_config
        self.delay = scraping_settings.get("request_delay_seconds", 2)
        self.timeout = scraping_settings.get("request_timeout_seconds", 30)
        self.user_agent = scraping_settings.get("user_agent", _random_ua())
        self.max_retries = scraping_settings.get("max_retries", 2)
        self._base_delay = 1.0  # seconds — increases on 429
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": self.user_agent,
            "Referer": self.base_url,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        })
        self._redirected_url: str | None = None

    def _jitter_delay(self) -> None:
        """Sleep for base_delay ± jitter. Backs off automatically on 429."""
        lo = self._base_delay * 0.75
        hi = self._base_delay * 1.5
        time.sleep(random.uniform(lo, hi))

    def _backoff(self) -> None:
        """Double the base delay (capped at 30s) after a 429."""
        self._base_delay = min(self._base_delay * 2, 30.0)
        logger.info(
            "[%s] Backing off — base delay now %.1fs",
            self.district_name, self._base_delay,
        )

    def _get_browser(self):
        """Return the shared Playwright browser, or None if disconnected."""
        if BaseScraper._shared_browser and BaseScraper._shared_browser.is_connected():
            return BaseScraper._shared_browser
        return None

    def _get_new_page(self):
        """Create a new Playwright browser page with the scraper's user agent.

        Returns a (context, page) tuple. Caller must close the context when
        done.  Raises ``ScraperBlocked`` if the shared browser is unavailable.
        """
        browser = self._get_browser()
        if browser is None:
            # Lock prevents two threads from launching separate browsers
            with BaseScraper._browser_lock:
                # Double-check after acquiring the lock
                browser = self._get_browser()
                if browser is None:
                    try:
                        from playwright.sync_api import sync_playwright
                        pw = sync_playwright().start()
                        BaseScraper._shared_browser = pw.chromium.launch(headless=True)
                        browser = BaseScraper._shared_browser
                        logger.info("[%s] Re-launched shared Playwright browser.", self.district_name)
                    except Exception as exc:
                        raise ScraperBlocked(
                            f"Shared browser disconnected and relaunch failed for {self.district_name}: {exc}",
                            status_code=503,
                        )

        context = browser.new_context(user_agent=self.user_agent)
        page = context.new_page()
        # Block images/CSS/fonts to save RAM
        page.route(
            "**/*.{png,jpg,jpeg,gif,svg,css,woff,woff2,ttf,eot}",
            lambda route: route.abort(),
        )
        return context, page

    @staticmethod
    def _parse_html(html: str):
        """Parse HTML with BeautifulSoup using the fast lxml parser."""
        from bs4 import BeautifulSoup
        return BeautifulSoup(html, "lxml")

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
                if resp.status_code == 429:
                    self._backoff()
                    raise ScraperBlocked(
                        f"429 from {self.district_name}", status_code=429
                    )
                if resp.status_code == 403:
                    raise ScraperBlocked(
                        f"403 from {self.district_name}", status_code=403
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
                if resp.status_code == 429:
                    self._backoff()
                    raise ScraperBlocked(
                        f"429 from {self.district_name}", status_code=429
                    )
                if resp.status_code == 403:
                    raise ScraperBlocked(
                        f"403 from {self.district_name}", status_code=403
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
