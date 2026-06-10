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

# Curated list of modern, realistic User-Agent strings (Chrome/Edge/Safari).
# Used as fallback when fake-useragent is unavailable.
_MODERN_UA_LIST = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36 Edg/122.0.0.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36 Edg/121.0.0.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_3_1) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.3.1 Safari/605.1.15",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 13_6_4) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.2.1 Safari/605.1.15",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:123.0) Gecko/20100101 Firefox/123.0",
]

# Try to import fake-useragent for even broader rotation; fall back to curated list
try:
    from fake_useragent import UserAgent as _FakeUA
    _ua_provider = _FakeUA(fallback=_MODERN_UA_LIST[0])
except ImportError:
    _ua_provider = None


class ScraperBlocked(Exception):
    """Raised when a district returns 403 or 429.

    Attributes:
        status_code: The HTTP status code that triggered the block.
        permanent: True for 401/403 (auth/ban), False for 429 (throttle).
    """

    def __init__(self, message: str, status_code: int = 403):
        super().__init__(message)
        self.status_code = status_code
        self.permanent = status_code in (401, 403)


# Maximum response body size (bytes) — prevents memory exhaustion from
# oversized responses.  HTML pages are typically <2 MB; API JSON <1 MB.
# AppliTrack Output.asp can reach ~1.5 MB for very large districts.
_MAX_RESPONSE_BYTES = 10 * 1024 * 1024  # 10 MB

# Maximum number of redirects to follow before declaring a cycle
_MAX_REDIRECT_HOPS = 8

# HTTP status codes that trigger backoff retry (same as 429)
_BACKOFF_STATUS_CODES = frozenset({429, 503, 502, 504})


def _random_ua() -> str:
    """Return a random modern browser User-Agent string."""
    if _ua_provider:
        return _ua_provider.random
    return random.choice(_MODERN_UA_LIST)


class BaseScraper(ABC):
    """Base class for district career page scrapers."""

    # Subclasses that need Playwright must set this to True.
    # The orchestrator uses this to split scrapers into lightweight (parallel)
    # vs heavyweight (sequential) phases — no hardcoded scraper-type list.
    requires_browser: bool = False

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
        self._base_delay = scraping_settings.get("initial_base_delay", 1.0)
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": self.user_agent,
            "Referer": self.base_url,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        })
        self._redirected_url: str | None = None
        self._redirect_chain: set[str] = set()

    def _jitter_delay(self) -> None:
        """Sleep for base_delay ± jitter. Backs off automatically on 429."""
        lo = self._base_delay * 0.75
        hi = self._base_delay * 1.5
        time.sleep(random.uniform(lo, hi))

    def _backoff(self) -> None:
        """Double the base delay (capped at 30s) after a 429/5xx."""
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

    def _new_context(self, browser):
        """Create a stealth-configured browser context with anti-fingerprint measures.

        Rotates to a fresh User-Agent on every call and injects an init script
        that removes the ``navigator.webdriver`` property so bot-detection
        scripts cannot detect headless Chromium.
        """
        context = browser.new_context(
            user_agent=_random_ua(),
            viewport={"width": 1280, "height": 720},
        )
        context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
            const getParameter = WebGLRenderingContext.prototype.getParameter;
            WebGLRenderingContext.prototype.getParameter = function(parameter) {
                if (parameter === 37445) return 'Intel Inc.';
                if (parameter === 37446) return 'Intel(R) Iris(TM) Plus Graphics 640';
                return getParameter.call(this, parameter);
            };
        """)
        return context

    # File extensions to block even if resource_type is misidentified.
    # Catches CDN-served assets with no resource_type or wrong resource_type.
    _BLOCKED_EXTENSIONS = frozenset({
        ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp",
        ".svg", ".css", ".woff", ".woff2", ".ttf", ".eot", ".otf",
        ".mp4", ".webm", ".ogg", ".mp3", ".wav",
    })

    _BLOCKED_RESOURCE_TYPES = frozenset({
        "image", "stylesheet", "font", "media", "texttrack", "eventsource",
        "manifest", "other",
    })

    def _setup_page_routing(self, page) -> None:
        """Block non-essential requests to minimize Chromium memory footprint.

        Two-layer filter:
          1. Playwright resource_type (catches most assets)
          2. URL extension fallback (catches CDN assets with wrong resource_type)
        """
        blocked_ext = self._BLOCKED_EXTENSIONS
        blocked_types = self._BLOCKED_RESOURCE_TYPES

        def _route_handler(route):
            try:
                if route.request.resource_type in blocked_types:
                    route.abort()
                    return
                url = route.request.url.split("?")[0].lower()
                if any(url.endswith(ext) for ext in blocked_ext):
                    route.abort()
                    return
                route.continue_()
            except Exception:
                pass  # Route already handled or page closed

        page.route("**/*", _route_handler)

    def _get_new_page(self):
        """Create a new Playwright browser page.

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

        context = self._new_context(browser)
        page = context.new_page()
        page.set_default_navigation_timeout(45000)
        page.set_default_timeout(35000)
        self._setup_page_routing(page)
        return context, page

    @staticmethod
    def _parse_html(html: str):
        """Parse HTML with BeautifulSoup using the fast lxml parser."""
        from bs4 import BeautifulSoup
        return BeautifulSoup(html, "lxml")

    # ── Ground-truth count from the rendered page ─────────────────────────
    #
    # Most ATSs display a job-count somewhere on the listings page ("X jobs
    # found", "Y results", "Showing 1-50 of 113"). When present, this is the
    # SOURCE OF TRUTH that doesn't require the scraper to ever have been
    # working — it catches "always-broken" cases that pure peak-baseline
    # tracking misses.

    _DISPLAYED_TOTAL_PATTERNS = (
        # "Showing 1-50 of 113" / "1 of 113" — most reliable, has both bounds
        r"showing\s+\d+(?:\s*[-–to]+\s*\d+)?\s+of\s+(\d+)",
        r"\d+\s*[-–]\s*\d+\s+of\s+(\d+)",
        r"\bof\s+(\d+)\s+(?:job|opening|position|vacancy|listing|result)",
        # "113 jobs found" / "53 jobs available" / "240 results"
        r"(\d+)\s+(?:job|opening|position|vacancy|listing|result|posting)s?\s+(?:found|available|open|posted|listed)",
        # "113 jobs" by itself — broader but useful as a fallback
        r"(\d+)\s+(?:job|opening|position|vacancy|listing|result)s?\b",
    )

    def _extract_displayed_total(self, page_text: str) -> "int | None":
        """Parse the page-rendered job count, or None if no pattern matches.

        Returns the FIRST match — patterns are ordered most-specific first so
        "Showing 1-50 of 113" beats a stray "113 jobs". The number returned
        should approximate the universe of postings on the site, regardless
        of whether the scraper successfully extracted them.
        """
        if not page_text:
            return None
        import re
        # Search a bounded prefix — counts almost always appear in the first
        # few hundred chars of the results panel. Scanning the whole body
        # adds false-positive risk (job IDs, addresses, etc.).
        haystack = page_text[:5000].lower()
        for pat in self._DISPLAYED_TOTAL_PATTERNS:
            m = re.search(pat, haystack)
            if m:
                try:
                    n = int(m.group(1))
                    # Sanity bound: K-12 districts top out around 1500 active
                    # postings. Numbers outside [1, 5000] are almost certainly
                    # job IDs or zip codes that snuck through the regex.
                    if 1 <= n <= 5000:
                        return n
                except (ValueError, IndexError):
                    continue
        return None

    def _verify_against_displayed_total(
        self,
        listings_count: int,
        page_text: str,
        threshold: float = 0.75,
        min_displayed: int = 10,
    ) -> None:
        """Compare scraper count to the page-displayed total. Raise if drift.

        Catches the "scraper always returned 50 of 113" case that peak-baseline
        misses. Threshold is generous (75%) because some ATSs show a total that
        includes drafts / closed / internal postings beyond what's parseable.
        Skipped silently when no displayed total is findable.
        """
        displayed = self._extract_displayed_total(page_text)
        if displayed is None or displayed < min_displayed:
            return
        if listings_count < int(displayed * threshold):
            raise ScraperBlocked(
                f"Page displays {displayed} jobs but parser extracted {listings_count} "
                f"(threshold {int(threshold * 100)}%) — likely truncation or schema change",
                status_code=503,
            )

    @staticmethod
    def _safe_close_context(context) -> None:
        """Close a Playwright browser context with a timeout guard.

        If the browser has crashed or become unresponsive, context.close()
        can hang indefinitely.  This runs the close in a daemon thread
        with a 10-second deadline and abandons it if it doesn't finish.
        """
        import threading

        def _close():
            try:
                context.close()
            except Exception as exc:
                logger.debug("context.close() raised (browser may be dead): %s", exc)
                # If the browser is dead, clear the shared instance so
                # the next scraper will attempt to relaunch
                try:
                    if BaseScraper._shared_browser and not BaseScraper._shared_browser.is_connected():
                        BaseScraper._shared_browser = None
                        logger.info("Shared browser was disconnected — cleared for relaunch")
                except Exception:
                    pass

        t = threading.Thread(target=_close, daemon=True)
        t.start()
        t.join(timeout=10)
        if t.is_alive():
            logger.warning("context.close() timed out after 10s — abandoned")

    @abstractmethod
    def fetch_listings(self) -> list[JobListing]:
        """Fetch all job listings from this district's career page.

        Returns a list of JobListing objects with at minimum:
        district, title, and url populated.
        """
        ...

    @staticmethod
    def _check_response_size(resp: requests.Response) -> None:
        """Raise ValueError if the response body exceeds the size cap."""
        cl = resp.headers.get("Content-Length")
        if cl:
            try:
                if int(cl) > _MAX_RESPONSE_BYTES:
                    raise ValueError(
                        f"Response too large ({int(cl)} bytes, max {_MAX_RESPONSE_BYTES})"
                    )
            except (ValueError, TypeError):
                pass
        # Also check actual body length (Content-Length may be absent/wrong)
        try:
            body_len = len(resp.content)
            if body_len > _MAX_RESPONSE_BYTES:
                raise ValueError(
                    f"Response body too large ({body_len} bytes, max {_MAX_RESPONSE_BYTES})"
                )
        except TypeError:
            pass  # resp.content may not be real bytes in test mocks

    def _safe_json(self, resp: requests.Response) -> dict | list:
        """Parse JSON from a response with Content-Type validation.

        Raises ValueError if the response is HTML instead of JSON.
        """
        ct = (resp.headers.get("Content-Type") or "").lower()
        if "text/html" in ct:
            raise ValueError(
                f"Expected JSON but got text/html from {resp.url}"
            )
        return resp.json()

    @staticmethod
    def _validate_url_scheme(url: str) -> bool:
        """Return True if URL has a safe scheme (http/https)."""
        parsed = urlparse(url)
        return parsed.scheme in ("http", "https")

    def _get(self, url: str, **kwargs) -> requests.Response:
        """Make a GET request with retry logic and politeness delay."""
        kwargs.setdefault("timeout", self.timeout)
        last_error = None
        for attempt in range(1, self.max_retries + 1):
            try:
                self._jitter_delay()
                resp = self.session.get(url, **kwargs)
                if resp.status_code in _BACKOFF_STATUS_CODES:
                    self._backoff()
                    if resp.status_code == 429:
                        raise ScraperBlocked(
                            f"429 from {self.district_name}", status_code=429
                        )
                    # 502/503/504 — retry with backoff instead of immediate fail
                    raise requests.RequestException(
                        f"{resp.status_code} server error from {self.district_name}"
                    )
                if resp.status_code in (401, 403):
                    raise ScraperBlocked(
                        f"{resp.status_code} from {self.district_name}",
                        status_code=resp.status_code,
                    )
                resp.raise_for_status()
                self._check_response_size(resp)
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
        """Detect meaningful redirects and redirect cycles."""
        orig = urlparse(original_url)
        final = urlparse(final_url)
        # Ignore scheme-only changes (http→https)
        if orig._replace(scheme=final.scheme) == final:
            return

        # Cycle detection: if we've seen this final URL before, flag it
        if final_url in self._redirect_chain:
            logger.warning(
                "[%s] Redirect cycle detected: %s (seen %d hops)",
                self.district_name, final_url, len(self._redirect_chain),
            )
            self._redirect_chain.clear()
            return
        self._redirect_chain.add(final_url)
        if len(self._redirect_chain) > _MAX_REDIRECT_HOPS:
            logger.warning(
                "[%s] Too many redirect hops (%d), clearing chain",
                self.district_name, len(self._redirect_chain),
            )
            self._redirect_chain.clear()

        if orig.netloc != final.netloc or orig.path.rstrip("/") != final.path.rstrip("/"):
            self._redirected_url = final_url
            logger.info(
                "[%s] Detected redirect: %s → %s",
                self.district_name, original_url, final_url,
            )

    def _post(self, url: str, **kwargs) -> requests.Response:
        """Make a POST request with retry logic and politeness delay."""
        kwargs.setdefault("timeout", self.timeout)
        # Cap outgoing request body to prevent sending oversized payloads
        import json as _json
        for key in ("data", "json"):
            body = kwargs.get(key)
            if body is not None:
                try:
                    body_len = len(body if isinstance(body, (str, bytes)) else _json.dumps(body))
                    if body_len > _MAX_RESPONSE_BYTES:
                        raise ValueError(
                            f"POST body too large ({body_len} bytes, max {_MAX_RESPONSE_BYTES})"
                        )
                except TypeError:
                    pass
        last_error = None
        for attempt in range(1, self.max_retries + 1):
            try:
                self._jitter_delay()
                resp = self.session.post(url, **kwargs)
                if resp.status_code in _BACKOFF_STATUS_CODES:
                    self._backoff()
                    if resp.status_code == 429:
                        raise ScraperBlocked(
                            f"429 from {self.district_name}", status_code=429
                        )
                    # 502/503/504 — retry with backoff instead of immediate fail
                    raise requests.RequestException(
                        f"{resp.status_code} server error from {self.district_name}"
                    )
                if resp.status_code in (401, 403):
                    raise ScraperBlocked(
                        f"{resp.status_code} from {self.district_name}",
                        status_code=resp.status_code,
                    )
                resp.raise_for_status()
                self._check_response_size(resp)
                return resp
            except ScraperBlocked:
                raise
            except requests.RequestException as e:
                last_error = e
                logger.warning(
                    f"[{self.district_name}] POST attempt {attempt} failed: {e}"
                )
        raise last_error
