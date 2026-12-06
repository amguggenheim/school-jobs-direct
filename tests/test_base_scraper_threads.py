"""Real-Chromium tests for the one thing mocks cannot prove: thread affinity.

Everything in ``test_base_scraper.py`` mocks Playwright, which is why the
bug these tests cover survived a 3,000-test suite. sync-Playwright binds
every object it hands out to the greenlet of the thread that started it, and
a ``MagicMock`` is happy to be called from anywhere. Only a real browser can
show that a scrape works from a *second* thread.

The bug, exactly as it happened in production: ``scrapers/base.py`` cached
one Chromium at class level, the sweep ran each district on its own thread,
and every district after the first died with::

    greenlet.error: cannot switch to a different thread (which happens to
                    have exited)

The AppliTrack Playwright fallback is what rescues a district whose plain
HTTP fetch was blocked, so the cost was a posting nobody ever saw. That is
the expensive failure for this tool, which is why these tests exist and why
they use the real thing.

No network: pages are ``data:`` URLs, and the "hung server" is a local socket
that accepts and never answers.
"""

from __future__ import annotations

import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

pytest.importorskip("playwright.sync_api", reason="Playwright is not installed")

import scrapers.base as base_mod  # noqa: E402
from scrapers.base import BaseScraper, ScraperBlocked  # noqa: E402

SETTINGS = {
    "request_delay_seconds": 0,
    "request_timeout_seconds": 5,
    "host_min_interval_seconds": 0,
    "max_retries": 1,
}


class _Probe(BaseScraper):
    """Minimal browser scraper: open a page, read it back, close up."""

    requires_browser = True

    def fetch_listings(self):  # pragma: no cover - not what these tests drive
        return []

    def render(self, url: str, *, nav_timeout: int | None = None) -> str:
        context = None
        try:
            context, page = self._get_new_page()
            page.goto(url, timeout=nav_timeout if nav_timeout is not None else 30000)
            return page.content()
        finally:
            if context is not None:
                self._safe_close_context(context)


def _probe(name: str = "Probe District", **settings) -> _Probe:
    merged = dict(SETTINGS)
    merged.update(settings)
    return _Probe({"name": name, "url": "https://example.test/"}, merged)


@pytest.fixture(scope="module", autouse=True)
def _require_chromium():
    """Skip the whole module when no Chromium is installed (e.g. in CI)."""
    from playwright.sync_api import sync_playwright

    try:
        pw = sync_playwright().start()
    except Exception as exc:  # pragma: no cover - environment-dependent
        pytest.skip(f"Playwright could not start: {exc}")
    try:
        browser = pw.chromium.launch(headless=True)
        browser.close()
    except Exception as exc:  # pragma: no cover - environment-dependent
        pytest.skip(f"Chromium is not installed for Playwright: {exc}")
    finally:
        try:
            pw.stop()
        except Exception:
            pass
    yield


def _chromium_pids() -> list[str]:
    """PIDs of running Chromium processes, or None if pgrep is unavailable."""
    try:
        out = subprocess.run(
            ["pgrep", "-f", "chromium"], capture_output=True, text=True, timeout=20
        ).stdout
    except Exception:  # pragma: no cover - no pgrep on this platform
        return None
    return [pid for pid in out.split() if pid.strip()]


def _wait_until(predicate, timeout: float, poll: float = 0.1) -> bool:
    """Wall-clock wait, in slices (same rule as the module under test)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(poll)
    return predicate()


@pytest.fixture
def hung_server():
    """A server that accepts connections and never responds.

    A navigation against it hangs until something kills the browser, which is
    the only honest way to test "a hung browser scrape must not hang the
    sweep".
    """
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    held = []

    def _accept_forever():
        while True:
            try:
                conn, _ = srv.accept()
                held.append(conn)
            except OSError:
                return

    threading.Thread(target=_accept_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.getsockname()[1]}/hang"
    for conn in held:
        try:
            conn.close()
        except Exception:
            pass
    srv.close()


def _run_on_thread(name: str, work, timeout: float = 120.0) -> dict:
    """Run ``work`` on its own thread, the way the sweep runs a district."""
    box: dict = {}

    def target():
        try:
            box["result"] = work()
        except BaseException as exc:  # noqa: BLE001 - reported, not raised
            box["error"] = exc
        finally:
            box["done"] = True

    thread = threading.Thread(target=target, name=name, daemon=True)
    box["thread"] = thread
    thread.start()
    thread.join(timeout)
    return box


# ---------------------------------------------------------------------------
# The regression itself
# ---------------------------------------------------------------------------


class TestCrossThreadScraping:
    def test_two_threads_in_sequence_both_scrape(self):
        """The exact case that failed: thread A scrapes, then thread B does.

        Before the fix thread A succeeded and thread B raised
        ``greenlet.error`` on the browser A had left in the class attribute.
        """
        outcomes = {}
        for tag in ("district-a", "district-b"):
            box = _run_on_thread(
                tag, lambda tag=tag: _probe(tag).render(
                    f"data:text/html,<h1>{tag}</h1>"
                )
            )
            outcomes[tag] = box

        for tag, box in outcomes.items():
            assert "error" not in box, f"{tag} failed: {box.get('error')!r}"
            assert f"<h1>{tag}</h1>" in box["result"]

    def test_five_threads_in_sequence_all_scrape(self):
        """A sweep is not two districts. Repetition catches state that leaks."""
        for index in range(5):
            tag = f"district-{index}"
            box = _run_on_thread(
                tag, lambda tag=tag: _probe(tag).render(
                    f"data:text/html,<h1>{tag}</h1>"
                )
            )
            assert "error" not in box, f"{tag} failed: {box.get('error')!r}"
            assert f"<h1>{tag}</h1>" in box["result"]
        assert base_mod.live_browser_lease_count() == 0

    def test_a_shared_browser_from_another_thread_does_not_fail_the_scrape(self):
        """The orchestrator's shared browser, seen from a worker thread.

        ``web/services/scrape_orchestrator.PlaywrightContext`` publishes a
        browser in ``BaseScraper._shared_browser``. On its own thread that is
        a genuine optimisation; from any other thread it is unusable, and the
        district must still get scraped.
        """
        from playwright.sync_api import sync_playwright

        pw = sync_playwright().start()
        browser = pw.chromium.launch(headless=True)
        BaseScraper._shared_browser = browser
        try:
            box = _run_on_thread(
                "foreign-shared",
                lambda: _probe("Foreign Shared").render(
                    "data:text/html,<h1>rescued</h1>"
                ),
            )
            assert "error" not in box, f"failed: {box.get('error')!r}"
            assert "<h1>rescued</h1>" in box["result"]
        finally:
            BaseScraper._shared_browser = None
            try:
                browser.close()
                pw.stop()
            except Exception:
                pass

    def test_self_managing_scrapers_are_told_to_manage_their_own(self):
        """RedRover, PeopleSoft and Infor open their own ``sync_playwright()``
        block when ``_get_browser()`` returns None, which is thread-correct
        because they open it on the thread that uses it. The fix they depend
        on is that a browser belonging to *another* thread is reported as
        unavailable — before it, each of them took a foreign browser, raised
        ``greenlet.error`` inside their own ``except Exception``, and returned
        an empty list: a silent zero for a district with jobs on the board.
        """
        from playwright.sync_api import sync_playwright

        from scrapers.browser_scraper import BrowserScraper
        from scrapers.infor_paradox import InforParadoxScraper
        from scrapers.redrover import RedRoverScraper

        pw = sync_playwright().start()
        browser = pw.chromium.launch(headless=True)
        BaseScraper._shared_browser = browser
        verdicts: dict = {}

        def check():
            for cls in (RedRoverScraper, BrowserScraper, InforParadoxScraper):
                scraper = cls(
                    {"name": f"{cls.__name__} District", "url": "https://example.test/"},
                    dict(SETTINGS),
                )
                verdicts[cls.__name__] = scraper._get_browser()

        try:
            thread = threading.Thread(target=check, name="foreign-check", daemon=True)
            thread.start()
            thread.join(60)
            assert verdicts and all(value is None for value in verdicts.values()), (
                f"a foreign browser was offered to a scraper: {verdicts}"
            )
            # On the owning thread it is still offered — the shared-browser
            # optimisation is intact where it is actually safe.
            check()
            assert all(value is browser for value in verdicts.values())
        finally:
            BaseScraper._shared_browser = None
            try:
                browser.close()
                pw.stop()
            except Exception:
                pass

    def test_shared_browser_is_used_on_its_own_thread(self):
        """The fast path survives: same thread, no second Chromium launched."""
        from playwright.sync_api import sync_playwright

        pw = sync_playwright().start()
        browser = pw.chromium.launch(headless=True)
        BaseScraper._shared_browser = browser
        try:
            scraper = _probe("Same Thread")
            html = scraper.render("data:text/html,<h1>shared</h1>")
            assert "<h1>shared</h1>" in html
            assert scraper._browser_leases == []
        finally:
            BaseScraper._shared_browser = None
            try:
                browser.close()
                pw.stop()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Teardown: contexts, processes, slots
# ---------------------------------------------------------------------------


class TestTeardown:
    def test_safe_close_context_really_closes_the_context(self):
        """Regression: the old close ran on a foreign thread and never worked.

        ``_safe_close_context`` used to spawn a daemon thread to call
        ``context.close()``. A Playwright call from a non-owning thread raises
        instantly, the error was swallowed at debug level, and the context
        stayed open — so every browser scrape leaked a context inside a
        browser that was meant to be shared all run.
        """
        scraper = _probe("Close Me")
        context, page = scraper._get_new_page()
        page.goto("data:text/html,<p>x</p>")
        browser = scraper._browser_leases[0].browser
        assert len(browser.contexts) == 1

        scraper._safe_close_context(context)
        assert browser.contexts == [] or not browser.is_connected()

    def test_no_chromium_processes_survive_a_sweep(self):
        """Count Chromiums before and after, in one process. Delta must be 0."""
        before = _chromium_pids()
        if before is None:  # pragma: no cover - platform without pgrep
            pytest.skip("pgrep unavailable")

        for index in range(3):
            tag = f"leak-{index}"
            box = _run_on_thread(
                tag, lambda tag=tag: _probe(tag).render(
                    f"data:text/html,<h1>{tag}</h1>"
                )
            )
            assert "error" not in box, f"{tag} failed: {box.get('error')!r}"

        assert _wait_until(lambda: len(_chromium_pids()) <= len(before), 20.0), (
            f"Chromium processes leaked: {len(before)} before, "
            f"{len(_chromium_pids())} after"
        )
        assert base_mod.live_browser_lease_count() == 0

    def test_browser_slots_are_returned_after_every_scrape(self):
        """More scrapes than slots, run one after another, must all succeed."""
        for index in range(base_mod._MAX_CONCURRENT_BROWSERS + 2):
            tag = f"slot-{index}"
            box = _run_on_thread(
                tag, lambda tag=tag: _probe(tag).render("data:text/html,<p>ok</p>")
            )
            assert "error" not in box, f"{tag} failed: {box.get('error')!r}"


class TestConcurrencyCap:
    def test_concurrent_scrapes_never_exceed_the_browser_cap(self):
        """8 host groups must not mean 8 Chromiums on a 1 GB instance."""
        cap = base_mod._MAX_CONCURRENT_BROWSERS
        workers = cap + 3
        results: dict = {}
        peak = {"value": 0}

        def work(tag: str) -> None:
            scraper = _probe(tag)
            context = None
            try:
                context, page = scraper._get_new_page()
                page.goto("data:text/html,<h1>busy</h1>")
                # Hold the browser so the cap is actually under pressure.
                time.sleep(0.75)
                results[tag] = page.content()
            except BaseException as exc:  # noqa: BLE001
                results[tag] = exc
            finally:
                if context is not None:
                    scraper._safe_close_context(context)

        threads = [
            threading.Thread(target=work, args=(f"par-{i}",), name=f"par-{i}",
                             daemon=True)
            for i in range(workers)
        ]
        for thread in threads:
            thread.start()
        deadline = time.time() + 180
        while any(t.is_alive() for t in threads) and time.time() < deadline:
            peak["value"] = max(peak["value"], base_mod.live_browser_lease_count())
            time.sleep(0.05)
        for thread in threads:
            thread.join(30)

        failures = {k: v for k, v in results.items() if isinstance(v, BaseException)}
        assert not failures, f"concurrent scrapes failed: {failures}"
        assert len(results) == workers
        assert peak["value"] <= cap, (
            f"{peak['value']} live browsers with a cap of {cap}"
        )
        assert base_mod.live_browser_lease_count() == 0

    def test_exhausted_slots_fail_loudly_rather_than_quietly(self, monkeypatch):
        """No browser available must be a reported failure, never an empty board.

        A district that returns ``[]`` because it could not get a browser is
        indistinguishable from a district with nothing posted, which is the
        one mistake this tool cannot afford.
        """
        monkeypatch.setattr(base_mod, "_BROWSER_SLOT_WAIT_FLOOR_SECONDS", 0.2)
        monkeypatch.setattr(base_mod, "_BROWSER_SLOT_WAIT_CEILING_SECONDS", 0.2)
        held = []
        for _ in range(base_mod._MAX_CONCURRENT_BROWSERS):
            assert base_mod._BROWSER_SLOTS.acquire(timeout=5)
            held.append(True)
        try:
            with pytest.raises(ScraperBlocked) as excinfo:
                _probe("Starved").render("data:text/html,<p>never</p>")
            assert excinfo.value.status_code == 503
            assert "browser slot" in str(excinfo.value)
        finally:
            for _ in held:
                base_mod._BROWSER_SLOTS.release()


# ---------------------------------------------------------------------------
# A hung browser scrape must not hang the sweep
# ---------------------------------------------------------------------------


class TestHungScrapeIsBounded:
    def test_cancel_browser_work_unwedges_a_hung_scrape(self, hung_server):
        """The Playwright counterpart to revoking an abandoned HTTP session.

        The sweep abandons an overrunning district's thread. Python cannot
        kill a thread, and no Playwright call can be made from another one, so
        the only lever is the driver *process*. Killing it makes the wedged
        navigation return and the abandoned thread unwind.
        """
        holder: dict = {}
        finished = threading.Event()

        def work():
            scraper = _probe("Wedged District")
            holder["scraper"] = scraper
            context = None
            try:
                context, page = scraper._get_new_page()
                holder["leased"] = True
                page.goto(hung_server, timeout=0)  # no timeout: hangs forever
            except BaseException as exc:  # noqa: BLE001
                holder["raised"] = exc
            finally:
                if context is not None:
                    scraper._safe_close_context(context)
                finished.set()

        thread = threading.Thread(target=work, name="wedged", daemon=True)
        thread.start()
        assert _wait_until(lambda: holder.get("leased"), 60.0), "never got a browser"
        # It really is stuck: a navigation with no timeout against a server
        # that never answers cannot return on its own.
        assert not finished.wait(3.0)

        killed = holder["scraper"].cancel_browser_work("abandoned on timeout")
        assert killed == 1
        assert finished.wait(30.0), "hung scrape did not unwind after cancel"
        thread.join(30)
        assert not thread.is_alive()
        assert isinstance(holder.get("raised"), BaseException)
        assert base_mod.live_browser_lease_count() == 0

    def test_the_reaper_bounds_a_hung_scrape_nobody_cancels(
        self, hung_server, monkeypatch
    ):
        """Even with no cancel at all, a lease cannot outlive its deadline.

        This is the case the sweep cannot help with: the district's thread was
        abandoned and nothing will ever call back into it. The lease's own
        deadline — the scraper's remaining budget plus grace — is what frees
        the Chromium.
        """
        monkeypatch.setattr(base_mod, "_LEASE_MIN_SECONDS", 3.0)
        monkeypatch.setattr(base_mod, "_LEASE_GRACE_SECONDS", 0.0)
        holder: dict = {}
        finished = threading.Event()

        def work():
            scraper = _probe("Reaped District", scrape_budget_seconds=1)
            holder["scraper"] = scraper
            context = None
            try:
                context, page = scraper._get_new_page()
                holder["leased"] = True
                page.goto(hung_server, timeout=0)
            except BaseException as exc:  # noqa: BLE001
                holder["raised"] = exc
            finally:
                if context is not None:
                    scraper._safe_close_context(context)
                finished.set()

        thread = threading.Thread(target=work, name="reaped", daemon=True)
        thread.start()
        assert _wait_until(lambda: holder.get("leased"), 60.0), "never got a browser"
        assert finished.wait(45.0), "the reaper never freed the hung scrape"
        thread.join(30)
        assert not thread.is_alive()
        assert isinstance(holder.get("raised"), BaseException)
        assert base_mod.live_browser_lease_count() == 0

    def test_a_lease_whose_owner_thread_died_is_reaped(self):
        """An orphaned browser has nobody left who could close it.

        Only the owning thread may make Playwright calls against a browser, so
        when that thread is gone the browser can never be closed cleanly — it
        can only be killed. Left alone it would hold its memory and its slot
        for the rest of the run.
        """
        holder: dict = {}

        def work():
            scraper = _probe("Orphan District")
            # Deliberately leak: take a page and let the thread exit.
            context, page = scraper._get_new_page()
            page.goto("data:text/html,<p>orphan</p>")
            holder["lease"] = scraper._browser_leases[0]

        thread = threading.Thread(target=work, name="orphan", daemon=True)
        thread.start()
        thread.join(90)
        assert not thread.is_alive()
        lease = holder["lease"]
        assert _wait_until(lambda: lease.killed, 30.0), "orphaned lease was not reaped"
        # The kill and the deregistration are two steps on the reaper's thread.
        assert _wait_until(lambda: base_mod.live_browser_lease_count() == 0, 10.0)
