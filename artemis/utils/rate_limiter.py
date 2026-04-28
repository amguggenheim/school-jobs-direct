"""Shared per-domain polite dispatcher for Artemis scrapers.

When two scrapers hit the same district domain seconds apart, the district's
web server may rate-limit or block. This module provides a SHARED, thread-safe
per-domain token bucket so cross-scraper polite manners hold.

Usage:
    from artemis.utils.rate_limiter import politely

    politely("https://www.bvsd.org/path/to/page")  # blocks if needed
    politely.set_min_interval("wayback.archive.org", 3.0)
    politely.set_min_interval("*.k12.co.us", 1.5)

Migration plan:
  1. Each scraper imports `politely` and calls `politely(url)` immediately
     before every outbound HTTP request.
  2. Existing per-scraper DELAY_S constants stay for now as upper bounds --
     the dispatcher only enforces the lower bound (min interval since last hit).
  3. After all scrapers migrate, audit DELAY_S constants for redundancy.
"""

from __future__ import annotations

import fnmatch
import threading
import time
import urllib.parse

_DEFAULT_MIN_INTERVAL_S = 1.0


class _PoliteDispatcher:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._last_hit: dict[str, float] = {}  # domain -> last call ts
        self._intervals: dict[str, float] = {}  # pattern -> min seconds

    def __call__(self, url: str) -> None:
        domain = urllib.parse.urlparse(url).netloc.lower()
        if not domain:
            return
        min_interval = self._resolve_interval(domain)
        with self._lock:
            last = self._last_hit.get(domain, 0.0)
            wait = (last + min_interval) - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_hit[domain] = time.monotonic()

    def _resolve_interval(self, domain: str) -> float:
        # Exact match wins, then fnmatch glob, else default.
        if domain in self._intervals:
            return self._intervals[domain]
        for pattern, interval in self._intervals.items():
            if "*" in pattern and fnmatch.fnmatch(domain, pattern):
                return interval
        return _DEFAULT_MIN_INTERVAL_S

    def set_min_interval(self, pattern: str, seconds: float) -> None:
        with self._lock:
            self._intervals[pattern.lower()] = float(seconds)

    def reset(self) -> None:  # tests only
        with self._lock:
            self._last_hit.clear()
            self._intervals.clear()


politely = _PoliteDispatcher()


def _register_defaults() -> None:
    politely.set_min_interval("web.archive.org", 2.0)
    politely.set_min_interval("api.archive.org", 2.0)
    politely.set_min_interval("*.boarddocs.com", 1.5)
    politely.set_min_interval("*.duckduckgo.com", 2.0)
    politely.set_min_interval("*.bing.com", 2.0)


_register_defaults()
