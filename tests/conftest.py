"""Shared pytest fixtures.

Autouse fixture here resets the cross-test Playwright state that the
SchoolSpring / RedRover / Jeffco scrapers lazily share. Without this, one
test that launches Playwright inside an asyncio event loop (e.g. a
TestClient-based route test) can leave `sync_playwright()` in a state where
the *next* scraper test sees "Sync API inside the asyncio loop" and the
shared browser handle raises ScraperBlocked. Seen in the wild as
order-dependent failures of `test_schoolspring_extra.py` only when run after
the full web-app suite.

Resetting `BaseScraper._shared_browser` between test modules forces a fresh
Playwright session per module — cheap, since most test modules never touch it.
"""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True, scope="module")
def _reset_shared_playwright_browser():
    """Clear the shared Playwright handle before and after each test module."""
    try:
        from scrapers.base import BaseScraper
    except ImportError:
        # Scrapers module not importable in this test context — no-op.
        yield
        return

    _close_shared(BaseScraper)
    yield
    _close_shared(BaseScraper)


@pytest.fixture(autouse=True)
def _reset_wayback_batch_backoff():
    """Clear the wayback module-level cooldown before every test.

    `_BATCH_BACKOFF_UNTIL` is global state. A test that mocks a 403 trip
    leaves the cooldown engaged, and every subsequent test that calls
    `run()` short-circuits with "Wayback in cooldown — skipping run()".
    """
    try:
        from artemis.scrapers import wayback as _wb
    except ImportError:
        yield
        return
    _wb._reset_batch_backoff_for_tests()
    yield
    _wb._reset_batch_backoff_for_tests()


@pytest.fixture(autouse=True)
def _reset_host_throttle():
    """Clear the process-wide per-host circuit breaker before every test.

    `scrapers.host_throttle` keeps failure counts per *hostname*, shared by
    every scraper, which is the whole point of it. In a test run that makes it
    cross-test state: several tests mock a 429 or a timeout against
    `example.com`, and without this fixture enough of them in a row would trip
    that host's breaker and the next test to expect a successful `_get` would
    get a fail-fast skip instead. Same shape as the Wayback fixture above.
    """
    try:
        from scrapers.host_throttle import get_host_throttle
    except ImportError:
        yield
        return
    get_host_throttle().reset()
    yield
    get_host_throttle().reset()


@pytest.fixture(autouse=True)
def _release_browser_leases():
    """Hand back any browser slot a test leaked, before the next test runs.

    `scrapers.base` caps live Chromiums with a process-wide semaphore. A test
    that drives `_get_new_page()` with a mocked Playwright gets a real lease
    object holding a real slot, and a mock never closes it. Three of those and
    the cap is exhausted, at which point the *next* test to lease a browser
    blocks for the slot timeout and then fails with "never got one" — an
    order-dependent failure with nothing to do with the code under test.

    Only bookkeeping is undone here: a lease over a real browser is closed by
    the test that made it, or killed by the reaper.
    """
    try:
        import scrapers.base as _base
    except ImportError:
        yield
        return
    yield
    try:
        for lease in list(_base._LIVE_LEASES):
            _base._forget_lease(lease)
            lease._release_slot()
        _base._FOREIGN_SHARED_BROWSERS.clear()
    except Exception:
        pass


def _close_shared(base_cls) -> None:
    browser = getattr(base_cls, "_shared_browser", None)
    if browser is None:
        return
    try:
        if hasattr(browser, "is_connected") and browser.is_connected():
            browser.close()
    except Exception:
        pass
    base_cls._shared_browser = None
