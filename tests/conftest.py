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
