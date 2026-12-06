"""Tests for scrapers/base.py — BaseScraper, ScraperBlocked, _random_ua.

All Playwright interactions are fully mocked. No real browsers are launched.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch, PropertyMock

import pytest
import requests

# Ensure project root is on path
_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from scrapers.base import (
    BaseScraper,
    ScraperBlocked,
    _random_ua,
    _GreenletError,
    _MODERN_UA_LIST,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

SCRAPING_SETTINGS = {
    "request_delay_seconds": 0,
    "request_timeout_seconds": 5,
    "user_agent": "TestBot/1.0",
    "max_retries": 2,
}


def _make_config(name: str = "Test District", url: str = "https://example.com/jobs") -> dict:
    return {"name": name, "url": url, "scraper": "test"}


class ConcreteScraper(BaseScraper):
    """Minimal concrete subclass for testing abstract BaseScraper."""

    def fetch_listings(self):
        return []


def _mock_response(status_code: int = 200, url: str = "https://example.com/jobs", text: str = ""):
    resp = MagicMock(spec=requests.Response)
    resp.status_code = status_code
    resp.url = url
    resp.text = text
    resp.content = text.encode() if isinstance(text, str) else b""
    resp.headers = {"Content-Type": "text/html"}
    resp.raise_for_status = MagicMock()
    if status_code >= 400:
        resp.raise_for_status.side_effect = requests.HTTPError(response=resp)
    return resp


# ---------------------------------------------------------------------------
# ScraperBlocked
# ---------------------------------------------------------------------------

class TestScraperBlocked:
    def test_403_is_permanent(self):
        exc = ScraperBlocked("blocked", status_code=403)
        assert exc.status_code == 403
        assert exc.permanent is True
        assert "blocked" in str(exc)

    def test_429_is_not_permanent(self):
        exc = ScraperBlocked("throttled", status_code=429)
        assert exc.status_code == 429
        assert exc.permanent is False

    def test_default_status_code(self):
        exc = ScraperBlocked("no code")
        assert exc.status_code == 403
        assert exc.permanent is True


# ---------------------------------------------------------------------------
# _random_ua
# ---------------------------------------------------------------------------

class TestRandomUA:
    def test_returns_string(self):
        ua = _random_ua()
        assert isinstance(ua, str)
        assert len(ua) > 10

    @patch("scrapers.base._ua_provider", None)
    def test_falls_back_to_curated_list(self):
        ua = _random_ua()
        assert ua in _MODERN_UA_LIST

    @patch("scrapers.base._ua_provider")
    def test_uses_fake_ua_when_available(self, mock_provider):
        mock_provider.random = "FakeUA/1.0"
        # Need to re-check since _ua_provider is truthy
        ua = _random_ua()
        assert ua == "FakeUA/1.0"


# ---------------------------------------------------------------------------
# Constructor
# ---------------------------------------------------------------------------

class TestConstructor:
    def test_basic_attrs(self):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        assert scraper.district_name == "Test District"
        assert scraper.base_url == "https://example.com/jobs"
        assert scraper.delay == 0
        assert scraper.timeout == 5
        assert scraper.user_agent == "TestBot/1.0"
        assert scraper.max_retries == 2
        assert scraper._redirected_url is None

    def test_defaults_when_settings_empty(self):
        scraper = ConcreteScraper(_make_config(), {})
        assert scraper.delay == 2
        assert scraper.timeout == 30
        assert scraper.max_retries == 2
        # user_agent should be a random UA string
        assert isinstance(scraper.user_agent, str)

    def test_session_headers_set(self):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        headers = scraper.session.headers
        assert headers["User-Agent"] == "TestBot/1.0"
        assert headers["Referer"] == "https://example.com/jobs"

    def test_requires_browser_default_false(self):
        assert ConcreteScraper.requires_browser is False

    def test_fetch_listings_abstract(self):
        """fetch_listings must be implemented by subclasses."""
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        result = scraper.fetch_listings()
        assert result == []


# ---------------------------------------------------------------------------
# _jitter_delay / _backoff
# ---------------------------------------------------------------------------

class TestDelayAndBackoff:
    @patch("scrapers.base.time.sleep")
    def test_jitter_delay_sleeps(self, mock_sleep):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        scraper._jitter_delay()
        mock_sleep.assert_called_once()
        slept = mock_sleep.call_args[0][0]
        # Should be between 0.75 and 1.5 of base_delay (1.0)
        assert 0.75 <= slept <= 1.5

    def test_backoff_doubles_delay(self):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        assert scraper._base_delay == 1.0
        scraper._backoff()
        assert scraper._base_delay == 2.0
        scraper._backoff()
        assert scraper._base_delay == 4.0

    def test_backoff_caps_at_30(self):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        scraper._base_delay = 20.0
        scraper._backoff()
        assert scraper._base_delay == 30.0
        scraper._backoff()
        assert scraper._base_delay == 30.0


# ---------------------------------------------------------------------------
# _get_browser / _new_context / _close_browser
# ---------------------------------------------------------------------------

class TestBrowserManagement:
    def setup_method(self):
        # Reset shared state before each test
        BaseScraper._shared_browser = None

    def test_get_browser_returns_none_when_no_browser(self):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        assert scraper._get_browser() is None

    def test_get_browser_returns_connected_browser(self):
        mock_browser = MagicMock()
        mock_browser.is_connected.return_value = True
        BaseScraper._shared_browser = mock_browser

        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        assert scraper._get_browser() is mock_browser

    def test_get_browser_returns_none_when_disconnected(self):
        mock_browser = MagicMock()
        mock_browser.is_connected.return_value = False
        BaseScraper._shared_browser = mock_browser

        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        assert scraper._get_browser() is None

    def test_new_context_creates_stealth_context(self):
        mock_browser = MagicMock()
        mock_context = MagicMock()
        mock_browser.new_context.return_value = mock_context

        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        ctx = scraper._new_context(mock_browser)

        assert ctx is mock_context
        mock_browser.new_context.assert_called_once()
        call_kwargs = mock_browser.new_context.call_args[1]
        assert "user_agent" in call_kwargs
        assert call_kwargs["viewport"] == {"width": 1280, "height": 720}
        mock_context.add_init_script.assert_called_once()
        # Script should contain webdriver override
        script = mock_context.add_init_script.call_args[0][0]
        assert "webdriver" in script

    def teardown_method(self):
        BaseScraper._shared_browser = None


# ---------------------------------------------------------------------------
# _setup_page_routing
# ---------------------------------------------------------------------------

class TestPageRouting:
    def test_route_blocks_image_resource_type(self):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        mock_page = MagicMock()

        scraper._setup_page_routing(mock_page)
        mock_page.route.assert_called_once_with("**/*", mock_page.route.call_args[0][1])

        # Get the handler
        handler = mock_page.route.call_args[0][1]

        # Test blocking image resource type
        route = MagicMock()
        route.request.resource_type = "image"
        handler(route)
        route.abort.assert_called_once()
        route.continue_.assert_not_called()

    def test_route_blocks_stylesheet_resource_type(self):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        mock_page = MagicMock()
        scraper._setup_page_routing(mock_page)
        handler = mock_page.route.call_args[0][1]

        route = MagicMock()
        route.request.resource_type = "stylesheet"
        handler(route)
        route.abort.assert_called_once()

    def test_route_blocks_by_extension(self):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        mock_page = MagicMock()
        scraper._setup_page_routing(mock_page)
        handler = mock_page.route.call_args[0][1]

        route = MagicMock()
        route.request.resource_type = "document"  # Not blocked by type
        route.request.url = "https://cdn.example.com/style.css?v=123"
        handler(route)
        route.abort.assert_called_once()

    def test_route_allows_document(self):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        mock_page = MagicMock()
        scraper._setup_page_routing(mock_page)
        handler = mock_page.route.call_args[0][1]

        route = MagicMock()
        route.request.resource_type = "document"
        route.request.url = "https://example.com/page.html"
        handler(route)
        route.abort.assert_not_called()
        route.continue_.assert_called_once()

    def test_route_blocks_font_extension(self):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        mock_page = MagicMock()
        scraper._setup_page_routing(mock_page)
        handler = mock_page.route.call_args[0][1]

        route = MagicMock()
        route.request.resource_type = "xhr"  # Not blocked by type
        route.request.url = "https://fonts.example.com/font.woff2"
        handler(route)
        route.abort.assert_called_once()


# ---------------------------------------------------------------------------
# _get_new_page
# ---------------------------------------------------------------------------

class TestGetNewPage:
    def setup_method(self):
        BaseScraper._shared_browser = None

    def test_get_new_page_with_connected_browser(self):
        mock_browser = MagicMock()
        mock_browser.is_connected.return_value = True
        mock_context = MagicMock()
        mock_page = MagicMock()
        mock_browser.new_context.return_value = mock_context
        mock_context.new_page.return_value = mock_page
        BaseScraper._shared_browser = mock_browser

        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        context, page = scraper._get_new_page()

        assert context is mock_context
        assert page is mock_page
        mock_page.set_default_navigation_timeout.assert_called_once_with(45000)
        mock_page.set_default_timeout.assert_called_once_with(35000)

    def test_get_new_page_leases_its_own_browser_when_none_is_shared(self):
        """With no shared browser, _get_new_page launches one for THIS thread.

        It deliberately does not publish what it launched as
        ``BaseScraper._shared_browser``. That used to happen, and it is what
        broke the sweep: the second district — on a different thread — found a
        browser bound to a thread that had already exited and died with
        ``greenlet.error`` instead of scraping. The shared slot now means one
        thing only: "a browser somebody else is managing".
        """
        import scrapers.base as base_mod

        mock_pw_instance = MagicMock()
        mock_browser = MagicMock()
        mock_browser.is_connected.return_value = True
        mock_context = MagicMock()
        mock_page = MagicMock()
        mock_browser.new_context.return_value = mock_context
        mock_context.new_page.return_value = mock_page
        mock_pw_instance.chromium.launch.return_value = mock_browser

        mock_sync_pw_cls = MagicMock()
        mock_sync_pw_cls.return_value.start.return_value = mock_pw_instance

        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)

        with patch("playwright.sync_api.sync_playwright", mock_sync_pw_cls):
            context, page = scraper._get_new_page()

        assert context is mock_context
        assert page is mock_page
        assert BaseScraper._shared_browser is None
        # The launch is recorded as a lease, so it can be bounded and reaped.
        assert len(scraper._browser_leases) == 1
        lease = scraper._browser_leases[0]
        assert lease.browser is mock_browser
        assert lease.owned_here
        assert base_mod._lease_for_context(mock_context) is lease

        # Closing the context tears the lease down and frees its slot.
        BaseScraper._safe_close_context(mock_context)
        mock_context.close.assert_called_once()
        mock_browser.close.assert_called_once()
        assert base_mod.live_browser_lease_count() == 0

    def test_get_new_page_falls_back_when_shared_browser_is_another_threads(self):
        """A cross-thread shared browser must not fail the district.

        ``greenlet.error`` out of ``new_context`` means "this browser belongs
        to someone else's thread", not "this district has no jobs". The scrape
        leases its own browser and carries on.
        """
        foreign = MagicMock()
        foreign.is_connected.return_value = True
        foreign.new_context.side_effect = _GreenletError(
            "cannot switch to a different thread (which happens to have exited)"
        )
        BaseScraper._shared_browser = foreign

        mock_pw_instance = MagicMock()
        leased_browser = MagicMock()
        mock_context = MagicMock()
        mock_page = MagicMock()
        leased_browser.new_context.return_value = mock_context
        mock_context.new_page.return_value = mock_page
        mock_pw_instance.chromium.launch.return_value = leased_browser
        mock_sync_pw_cls = MagicMock()
        mock_sync_pw_cls.return_value.start.return_value = mock_pw_instance

        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        with patch("playwright.sync_api.sync_playwright", mock_sync_pw_cls):
            context, page = scraper._get_new_page()

        assert context is mock_context
        assert page is mock_page
        # And the foreign browser is not tried again from this thread.
        assert scraper._get_browser() is None
        BaseScraper._safe_close_context(mock_context)

    def test_get_new_page_raises_scraper_blocked_on_launch_failure(self):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)

        with patch("playwright.sync_api.sync_playwright", side_effect=Exception("no chromium")):
            with pytest.raises(ScraperBlocked) as exc_info:
                scraper._get_new_page()
            assert exc_info.value.status_code == 503

    def teardown_method(self):
        BaseScraper._shared_browser = None


# ---------------------------------------------------------------------------
# _safe_close_context
# ---------------------------------------------------------------------------

class TestSafeCloseContext:
    def setup_method(self):
        BaseScraper._shared_browser = None

    def test_a_shared_context_is_closed_on_the_calling_thread(self):
        """It used to be closed on a fresh daemon thread, where a Playwright
        call cannot work: the error was swallowed at debug level and the
        context stayed open. The close has to happen here, synchronously."""
        import threading as _threading

        context = MagicMock()
        seen = {}
        context.close.side_effect = lambda: seen.setdefault(
            "ident", _threading.get_ident()
        )

        BaseScraper._safe_close_context(context)

        context.close.assert_called_once()
        assert seen["ident"] == _threading.get_ident()

    def test_a_cross_thread_close_is_reported_not_raised(self):
        context = MagicMock()
        context.close.side_effect = _GreenletError(
            "cannot switch to a different thread"
        )
        BaseScraper._safe_close_context(context)   # must not raise

    def test_a_dead_shared_browser_is_cleared_for_relaunch(self):
        dead = MagicMock()
        dead.is_connected.return_value = False
        BaseScraper._shared_browser = dead
        context = MagicMock()
        context.close.side_effect = RuntimeError("Target page or browser closed")

        BaseScraper._safe_close_context(context)

        assert BaseScraper._shared_browser is None

    def test_closing_nothing_is_a_no_op(self):
        BaseScraper._safe_close_context(None)

    def teardown_method(self):
        BaseScraper._shared_browser = None


# ---------------------------------------------------------------------------
# _parse_html
# ---------------------------------------------------------------------------

class TestParseHTML:
    def test_parse_html_returns_soup(self):
        html = "<html><body><h1>Hello</h1></body></html>"
        soup = BaseScraper._parse_html(html)
        assert soup.h1.text == "Hello"


# ---------------------------------------------------------------------------
# _get
# ---------------------------------------------------------------------------

class TestGet:
    @patch("scrapers.base.time.sleep")
    def test_successful_get(self, mock_sleep):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        mock_resp = _mock_response(200, url="https://example.com/jobs")
        scraper.session.get = MagicMock(return_value=mock_resp)

        resp = scraper._get("https://example.com/jobs")
        assert resp is mock_resp

    @patch("scrapers.base.time.sleep")
    def test_get_raises_on_429(self, mock_sleep):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        mock_resp = _mock_response(429)
        mock_resp.raise_for_status = MagicMock()  # Don't raise from raise_for_status
        scraper.session.get = MagicMock(return_value=mock_resp)

        with pytest.raises(ScraperBlocked) as exc_info:
            scraper._get("https://example.com/jobs")
        assert exc_info.value.status_code == 429

    @patch("scrapers.base.time.sleep")
    def test_get_raises_on_403(self, mock_sleep):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        mock_resp = _mock_response(403)
        mock_resp.raise_for_status = MagicMock()  # Don't raise
        scraper.session.get = MagicMock(return_value=mock_resp)

        with pytest.raises(ScraperBlocked) as exc_info:
            scraper._get("https://example.com/jobs")
        assert exc_info.value.status_code == 403

    @patch("scrapers.base.time.sleep")
    def test_get_retries_on_request_exception(self, mock_sleep):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        scraper.session.get = MagicMock(
            side_effect=requests.ConnectionError("connection failed")
        )

        with pytest.raises(requests.ConnectionError):
            scraper._get("https://example.com/jobs")

        # Should have retried max_retries times
        assert scraper.session.get.call_count == 2

    @patch("scrapers.base.time.sleep")
    def test_get_sets_default_timeout(self, mock_sleep):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        mock_resp = _mock_response(200, url="https://example.com/jobs")
        scraper.session.get = MagicMock(return_value=mock_resp)

        scraper._get("https://example.com/jobs")
        call_kwargs = scraper.session.get.call_args[1]
        assert call_kwargs["timeout"] == 5

    @patch("scrapers.base.time.sleep")
    def test_get_checks_redirect(self, mock_sleep):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        mock_resp = _mock_response(200, url="https://new.example.com/jobs")
        scraper.session.get = MagicMock(return_value=mock_resp)

        scraper._get("https://example.com/jobs")
        assert scraper._redirected_url == "https://new.example.com/jobs"

    @patch("scrapers.base.time.sleep")
    def test_get_429_triggers_backoff(self, mock_sleep):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        mock_resp = _mock_response(429)
        mock_resp.raise_for_status = MagicMock()
        scraper.session.get = MagicMock(return_value=mock_resp)

        with pytest.raises(ScraperBlocked):
            scraper._get("https://example.com/jobs")
        # backoff should have increased _base_delay
        assert scraper._base_delay == 2.0


# ---------------------------------------------------------------------------
# _post
# ---------------------------------------------------------------------------

class TestPost:
    @patch("scrapers.base.time.sleep")
    def test_successful_post(self, mock_sleep):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        mock_resp = _mock_response(200)
        scraper.session.post = MagicMock(return_value=mock_resp)

        resp = scraper._post("https://example.com/api", json={"key": "val"})
        assert resp is mock_resp

    @patch("scrapers.base.time.sleep")
    def test_post_raises_on_429(self, mock_sleep):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        mock_resp = _mock_response(429)
        mock_resp.raise_for_status = MagicMock()
        scraper.session.post = MagicMock(return_value=mock_resp)

        with pytest.raises(ScraperBlocked) as exc_info:
            scraper._post("https://example.com/api")
        assert exc_info.value.status_code == 429

    @patch("scrapers.base.time.sleep")
    def test_post_raises_on_403(self, mock_sleep):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        mock_resp = _mock_response(403)
        mock_resp.raise_for_status = MagicMock()
        scraper.session.post = MagicMock(return_value=mock_resp)

        with pytest.raises(ScraperBlocked) as exc_info:
            scraper._post("https://example.com/api")
        assert exc_info.value.status_code == 403

    @patch("scrapers.base.time.sleep")
    def test_post_retries_on_request_exception(self, mock_sleep):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        scraper.session.post = MagicMock(
            side_effect=requests.ConnectionError("connection failed")
        )

        with pytest.raises(requests.ConnectionError):
            scraper._post("https://example.com/api")

        assert scraper.session.post.call_count == 2

    @patch("scrapers.base.time.sleep")
    def test_post_sets_default_timeout(self, mock_sleep):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        mock_resp = _mock_response(200)
        scraper.session.post = MagicMock(return_value=mock_resp)

        scraper._post("https://example.com/api")
        call_kwargs = scraper.session.post.call_args[1]
        assert call_kwargs["timeout"] == 5

    @patch("scrapers.base.time.sleep")
    def test_post_429_triggers_backoff(self, mock_sleep):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        mock_resp = _mock_response(429)
        mock_resp.raise_for_status = MagicMock()
        scraper.session.post = MagicMock(return_value=mock_resp)

        with pytest.raises(ScraperBlocked):
            scraper._post("https://example.com/api")
        assert scraper._base_delay == 2.0


# ---------------------------------------------------------------------------
# _check_redirect
# ---------------------------------------------------------------------------

class TestCheckRedirect:
    def test_no_redirect_same_url(self):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        scraper._check_redirect("https://example.com/jobs", "https://example.com/jobs")
        assert scraper._redirected_url is None

    def test_scheme_only_change_ignored(self):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        scraper._check_redirect("http://example.com/jobs", "https://example.com/jobs")
        assert scraper._redirected_url is None

    def test_different_host_detected(self):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        scraper._check_redirect("https://old.example.com/jobs", "https://new.example.com/jobs")
        assert scraper._redirected_url == "https://new.example.com/jobs"

    def test_different_path_detected(self):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        scraper._check_redirect("https://example.com/old", "https://example.com/new")
        assert scraper._redirected_url == "https://example.com/new"

    def test_trailing_slash_ignored(self):
        scraper = ConcreteScraper(_make_config(), SCRAPING_SETTINGS)
        scraper._check_redirect("https://example.com/jobs", "https://example.com/jobs/")
        assert scraper._redirected_url is None


# ---------------------------------------------------------------------------
# Abstract method enforcement
# ---------------------------------------------------------------------------

class TestAbstractEnforcement:
    def test_cannot_instantiate_base_directly(self):
        with pytest.raises(TypeError):
            BaseScraper(_make_config(), SCRAPING_SETTINGS)
