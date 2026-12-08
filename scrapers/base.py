"""Abstract base class for all scrapers."""

from __future__ import annotations

import atexit
import logging
import os
import random
import signal
import subprocess
import threading
import time
import weakref
from abc import ABC, abstractmethod
from urllib.parse import urlparse

import requests

from scrapers.host_throttle import (
    HostCircuitOpen,
    HostTransferTimeout,
    ThrottledSession,
    get_host_throttle,
    host_key,
)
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

# Floor for the total-transfer cap, and the multiple of the per-socket timeout
# used when no explicit cap is configured. With the committed 30s request
# timeout this works out to 45s: comfortably above a healthy AppliTrack page
# (~8s, ~1.5 MB) and far below the 16 minutes a dribbling host once took.
_TRANSFER_CAP_FLOOR_SECONDS = 45.0
_TRANSFER_CAP_TIMEOUT_MULTIPLE = 1.5


def _random_ua() -> str:
    """Return a random modern browser User-Agent string."""
    if _ua_provider:
        return _ua_provider.random
    return random.choice(_MODERN_UA_LIST)


# ─── Thread-owned Playwright browsers ──────────────────────────────────────
#
# Why this machinery exists
# -------------------------
# sync-Playwright is *not* thread-portable. Every object it hands out —
# Playwright, Browser, BrowserContext, Page — is driven by a greenlet
# belonging to the thread that called ``sync_playwright().start()``. Touching
# any of them from another thread raises, immediately:
#
#     greenlet.error: cannot switch to a different thread
#                     (which happens to have exited)
#
# That is not theoretical. A sweep runs each district on its own thread, so a
# single class-level ``_shared_browser`` worked exactly once per process:
# Sheridan launched it, and every later district that needed the AppliTrack
# Playwright fallback died on it. The fallback is what rescues a district
# whose plain-HTTP fetch was blocked, so the cost of this bug was a *missed
# posting* — the one failure this tool exists to prevent.
#
# The fix is to stop sharing across threads. Each use that needs a browser
# and cannot reach a same-thread one leases its own Chromium, owned by the
# calling thread and torn down when its context closes. Three consequences
# are deliberate:
#
# * **Bounded.** Chromium is memory-hungry and a sweep may run 8 host groups
#   at once, so leases are gated by a semaphore. Exhausting it is a *loud*
#   ScraperBlocked, never a quiet empty result.
# * **Reaped.** A lease carries a wall-clock deadline and is watched by one
#   daemon thread. A browser whose owner thread was abandoned on timeout, or
#   that outlives the scrape budget, gets its driver killed — the only
#   cancellation that works from a foreign thread, because it is an OS signal
#   rather than a Playwright call.
# * **Wall clock, not monotonic.** Same rule as the rest of this file: on
#   macOS ``time.monotonic()`` stops while the machine sleeps, so every
#   deadline here is judged with ``time.time()`` and waited for in short
#   slices.

try:  # greenlet ships with Playwright; never let its absence break imports.
    from greenlet import error as _GreenletError  # type: ignore
except Exception:  # pragma: no cover - greenlet is a Playwright dependency
    class _GreenletError(Exception):
        """Stand-in so the cross-thread check works without greenlet."""


def _is_cross_thread_error(exc: BaseException) -> bool:
    """True if ``exc`` is sync-Playwright refusing a cross-thread call.

    Matched on the message as well as the type: Playwright wraps some of
    these in its own ``Error`` before they reach us.
    """
    if isinstance(exc, _GreenletError):
        return True
    try:
        return "different thread" in str(exc).lower()
    except Exception:
        return False


def _env_int(name: str, default: int) -> int:
    """Read a positive int from the environment, falling back on junk."""
    try:
        value = int(os.getenv(name, "") or default)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


# How many Chromiums may exist at once across the whole process. A sweep can
# run MAX_PARALLEL_HOSTS (8) host groups concurrently, but only one district
# per host runs at a time and most districts never need a browser at all, so
# in practice one or two leases are live. Three leaves headroom without
# letting a pathological run open eight Chromiums on a 1 GB instance.
_MAX_CONCURRENT_BROWSERS = _env_int("ONEBOARD_MAX_BROWSERS", 3)
_BROWSER_SLOTS = threading.BoundedSemaphore(_MAX_CONCURRENT_BROWSERS)

# Longest a caller will queue for a slot. Bounded by the caller's own scrape
# budget where it has one, so waiting for a browser can never outlast the
# district that is waiting for the answer.
_BROWSER_SLOT_WAIT_CEILING_SECONDS = 90.0
_BROWSER_SLOT_WAIT_FLOOR_SECONDS = 5.0

# A lease's deadline is the scraper's own remaining budget plus this grace, so
# the browser path is always *more* lenient than the HTTP path (which raises
# the moment the budget is spent). The browser is never the thing that turns a
# scrape that would have succeeded into a failure.
_LEASE_GRACE_SECONDS = 60.0

# Ceiling for a scraper with its budget switched off, and the floor below
# which a lease is not worth starting.
_LEASE_HARD_CAP_SECONDS = 420.0
_LEASE_MIN_SECONDS = 30.0

# Once teardown starts, the browser has this long to shut down cleanly before
# its driver is killed. Stops a wedged ``context.close()`` from pinning a
# worker thread — the failure mode the old side-thread close tried, and
# failed, to bound.
_LEASE_CLOSE_GRACE_SECONDS = 20.0

# Reaper poll interval, and how long a SIGTERM is given before SIGKILL.
# Measured: the Playwright node driver ignores SIGTERM indefinitely (it was
# still alive after 8s) but Chromium — the process that actually holds the
# memory — exits within that first moment. So SIGTERM is the polite shutdown
# of the browser and SIGKILL is how the driver itself goes, one second later.
_REAPER_POLL_SECONDS = 1.0
_DRIVER_TERM_GRACE_SECONDS = 1.0

# Launch flags for a leased browser. Mirrors the production orchestrator's
# list minus ``--single-process``: this path previously launched a bare
# ``chromium.launch(headless=True)``, and quietly changing its process model
# is not a thing to smuggle into a thread-safety fix.
_BROWSER_LAUNCH_ARGS = [
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--disable-dev-shm-usage",
    "--disable-blink-features=AutomationControlled",
    "--disable-gpu",
    "--js-flags=--max-old-space-size=256",
]


def _release_browser_slot() -> None:
    """Hand a slot back. Never raises, never over-releases."""
    try:
        _BROWSER_SLOTS.release()
    except ValueError:  # pragma: no cover - guarded by _BrowserLease's flag
        logger.debug("[browser-lease] slot released more than once; ignored.")


def _driver_process(playwright_or_browser: object):
    """Return the Playwright *driver* subprocess behind any Playwright object.

    The driver is a node process that owns the Chromium it launched, so
    killing it collapses the whole tree — verified: every ``chrome-headless
    -shell`` process is gone within half a second. It is reached through
    private attributes on purpose; there is no public handle, and this is the
    only cancellation primitive that works from a thread that does not own
    the greenlet.
    """
    try:
        impl = getattr(playwright_or_browser, "_impl_obj", playwright_or_browser)
        connection = getattr(impl, "_connection", None)
        transport = getattr(connection, "_transport", None)
        return getattr(transport, "_proc", None)
    except Exception:  # pragma: no cover - private API drift
        return None


def _owner_thread_ident(playwright_object: object) -> int | None:
    """Ident of the thread sync-Playwright bound this object to, or None.

    Every sync-Playwright object carries the asyncio loop its connection runs
    on, and that loop records the thread driving it. Reading it lets a foreign
    browser be refused *without touching it*: an attempted call would leave an
    orphaned task on the owner's loop, which later surfaces as a stray
    "Task exception was never retrieved" or a "Failed to find context with id"
    protocol error.

    Returns None when the answer is not knowable (private-API drift, a test
    double). Callers then fall back to trying and catching, which is safe —
    just noisier.
    """
    try:
        impl = getattr(playwright_object, "_impl_obj", playwright_object)
        loop = getattr(impl, "_loop", None)
        if loop is None:
            loop = getattr(getattr(impl, "_connection", None), "_loop", None)
        ident = getattr(loop, "_thread_id", None)
        # Strict type check, not int(): a MagicMock answers ``int()`` with 1,
        # which would declare every mocked browser foreign and break the
        # (entirely legitimate) mock-based tests of this method.
        return ident if type(ident) is int and ident else None
    except Exception:
        return None


def _pid_alive(pid: int) -> bool:
    """True if ``pid`` still exists (a zombie counts as existing)."""
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:  # pragma: no cover - someone else's process
        return True
    except Exception:  # pragma: no cover
        return False


class _BrowserLease:
    """One Chromium plus its driver, owned by exactly one thread.

    Holds a semaphore slot for its whole life, a wall-clock deadline, and the
    driver's pid. ``close()`` is the clean path and must run on the owning
    thread; ``kill()`` is the hard path and is safe from any thread.
    """

    def __init__(self, playwright, browser, *, label: str, deadline: float):
        self.playwright = playwright
        self.browser = browser
        self.label = label or "?"
        self.deadline = deadline
        self.owner_ident = threading.get_ident()
        self.owner_thread = threading.current_thread()
        self.driver_proc = _driver_process(playwright)
        self.driver_pid = getattr(self.driver_proc, "pid", None)
        self.killed = False
        self.closed = False      # teardown started
        self.finished = False    # teardown completed, nothing left to signal
        self.kill_reason = ""
        self._lock = threading.Lock()
        self._slot_held = True

    # ── ownership and bounds ───────────────────────────────────────────────

    @property
    def owned_here(self) -> bool:
        return threading.get_ident() == self.owner_ident

    def expired(self, now: float) -> bool:
        return self.deadline > 0 and now >= self.deadline

    def orphaned(self) -> bool:
        """True when the thread that owns this browser is gone.

        Nobody will ever close it: the only thread allowed to make Playwright
        calls against it no longer exists.
        """
        try:
            return not self.owner_thread.is_alive()
        except Exception:  # pragma: no cover
            return False

    def arm_close_deadline(self) -> None:
        """Give teardown a hard bound, in case ``close()`` wedges."""
        with self._lock:
            self.deadline = time.time() + _LEASE_CLOSE_GRACE_SECONDS

    # ── teardown ───────────────────────────────────────────────────────────

    def _release_slot(self) -> None:
        with self._lock:
            if not self._slot_held:
                return
            self._slot_held = False
        _release_browser_slot()

    def _driver_alive(self) -> bool:
        if self.driver_proc is not None:
            if getattr(self.driver_proc, "returncode", None) is not None:
                return False
        return bool(self.driver_pid) and _pid_alive(int(self.driver_pid))

    def kill(self, reason: str) -> bool:
        """Kill the driver process. Safe from any thread. Never raises.

        Returns True if this call was the one that killed it.
        """
        with self._lock:
            if self.killed or self.finished:
                # Nothing to signal. ``finished`` matters: a cleanly torn-down
                # lease's pid may since have been reused by an unrelated
                # process, and signalling that would be a real bug.
                return False
            self.killed = True
            self.kill_reason = reason
            pid = self.driver_pid
            proc = self.driver_proc
        logger.error(
            "[browser-lease] killing %s's Chromium (driver pid %s): %s",
            self.label, pid, reason,
        )
        try:
            already_exited = getattr(proc, "returncode", None) is not None
            if pid and not already_exited:
                # SIGTERM first — the driver shuts Chromium down properly —
                # then SIGKILL as the backstop. An unreaped zombie still
                # answers signal 0, so the SIGKILL is harmless either way.
                os.kill(int(pid), signal.SIGTERM)
                waited = 0.0
                while waited < _DRIVER_TERM_GRACE_SECONDS and _pid_alive(int(pid)):
                    time.sleep(0.1)
                    waited += 0.1
                if _pid_alive(int(pid)):
                    os.kill(int(pid), signal.SIGKILL)
        except ProcessLookupError:
            pass  # Already gone. Nothing to do.
        except Exception as exc:  # pragma: no cover - signalling is best-effort
            logger.warning(
                "[browser-lease] could not kill %s's driver (pid %s): %r",
                self.label, pid, exc,
            )
        self._release_slot()
        return True

    def close(self) -> None:
        """Clean teardown. Must run on the owning thread. Never raises."""
        if not self.owned_here:
            # A Playwright close from a foreign thread cannot work, and
            # attempting it leaves an orphaned task on the owner's event loop.
            # Kill instead: the processes are what matter.
            self.kill(
                "teardown requested from "
                f"{threading.current_thread().name}, which does not own it"
            )
            return
        with self._lock:
            if self.closed:
                return
            self.closed = True
            was_killed = self.killed
        if was_killed:
            # The driver is already dead; browser.close() and
            # playwright.stop() would only talk to a closed pipe.
            self._release_slot()
            with self._lock:
                self.finished = True
            return
        try:
            if self.browser is not None and self.browser.is_connected():
                self.browser.close()
        except Exception as exc:
            logger.debug("[browser-lease] %s browser.close() raised: %r", self.label, exc)
        try:
            # Only if the driver is still there. ``stop()`` against a dead
            # driver is the one call most likely to wedge, and it has nothing
            # left to do: a scratch probe was observed still parked in
            # Playwright teardown minutes after being asked to shut down.
            if self.playwright is not None and self._driver_alive():
                self.playwright.stop()
        except Exception as exc:
            logger.debug("[browser-lease] %s playwright.stop() raised: %r", self.label, exc)
        # Belt and braces: whatever close() did or did not manage, no Chromium
        # outlives its lease.
        if self._driver_alive():
            self.kill("driver still alive after a clean close()")
        self._release_slot()
        with self._lock:
            self.finished = True


# Live leases, so the reaper can see them, plus the context → lease mapping
# `_safe_close_context` needs (weak, so a dropped context cannot leak an
# entry). One lock covers both: they are only ever touched together.
_LEASE_LOCK = threading.Lock()
_LIVE_LEASES: set = set()
_CONTEXT_LEASES: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_REAPER: threading.Thread | None = None

# (thread ident, id(browser)) pairs that have already proved unusable from
# that thread. Lets an externally-assigned shared browser be *tried* once per
# thread and then quietly bypassed, instead of failing a scrape every time.
_FOREIGN_SHARED_BROWSERS: set = set()


def _register_lease(lease: _BrowserLease) -> None:
    with _LEASE_LOCK:
        _LIVE_LEASES.add(lease)
    _start_lease_reaper()


def _bind_context_to_lease(context, lease: _BrowserLease) -> None:
    try:
        with _LEASE_LOCK:
            _CONTEXT_LEASES[context] = lease
    except TypeError:  # pragma: no cover - a test double that is not weakref-able
        logger.debug("[browser-lease] context is not weak-referenceable; "
                     "teardown will fall to the reaper.")


def _lease_for_context(context) -> _BrowserLease | None:
    try:
        with _LEASE_LOCK:
            return _CONTEXT_LEASES.get(context)
    except TypeError:  # pragma: no cover - unhashable test double
        return None


def _forget_lease(lease: _BrowserLease) -> None:
    with _LEASE_LOCK:
        _LIVE_LEASES.discard(lease)
        bound = [ctx for ctx, owner in list(_CONTEXT_LEASES.items()) if owner is lease]
        for context in bound:
            _CONTEXT_LEASES.pop(context, None)


def live_browser_lease_count() -> int:
    """How many leased Chromiums are live. For tests and for reporting."""
    with _LEASE_LOCK:
        return len(_LIVE_LEASES)


def _start_lease_reaper() -> None:
    """Start the single watchdog thread, if it is not already running."""
    global _REAPER
    with _LEASE_LOCK:
        if _REAPER is not None and _REAPER.is_alive():
            return
        _REAPER = threading.Thread(
            target=_reap_leases_forever, name="browser-lease-reaper", daemon=True
        )
        _REAPER.start()


def _reap_leases_forever() -> None:
    """Kill leases that blew their deadline or lost their owning thread.

    This is what makes a hung browser scrape survivable. The sweep abandons an
    overrunning district's thread, which may be parked inside Playwright with
    a Chromium attached; nothing on that thread will ever run again. Killing
    the driver both frees the memory and makes the wedged call return, so the
    abandoned thread unwinds instead of holding a browser for the rest of the
    run.
    """
    global _REAPER
    while True:
        time.sleep(_REAPER_POLL_SECONDS)
        with _LEASE_LOCK:
            leases = list(_LIVE_LEASES)
            if not leases:
                _REAPER = None
                return
        now = time.time()  # wall clock: see the section comment above
        for lease in leases:
            if lease.finished:
                _forget_lease(lease)
                continue
            reason = ""
            if lease.expired(now):
                reason = (
                    f"browser overran its deadline by {now - lease.deadline:.0f}s "
                    "(scrape budget + grace)"
                )
            elif lease.orphaned():
                reason = (
                    f"owning thread {lease.owner_thread.name} is gone — "
                    "nothing left that could close it"
                )
            if reason:
                lease.kill(reason)
                _forget_lease(lease)


def _kill_our_playwright_children() -> None:
    """Terminate Playwright driver processes this process actually spawned.

    The lease sweep below only knows about browsers obtained through
    ``_lease_browser``. A scraper that opens its own ``with
    sync_playwright()`` block never registers a lease, so a browser it leaves
    behind is invisible to that sweep — and one does survive: a clean
    48-district sweep went from 0 Chromium processes to 3 Chromium plus 1
    driver, reproducibly, with no district timing out.

    So this is the unconditional backstop. It looks only at *direct children
    of this process*, and only at Playwright's own driver, which makes it
    impossible to touch another sweep's browsers or anything else on the
    machine. Killing the driver takes its Chromium subtree with it.
    """
    try:
        own_pid = os.getpid()
        listing = subprocess.run(
            ["ps", "-o", "pid=,ppid=,command="],
            capture_output=True, text=True, timeout=10,
        ).stdout
    except Exception:
        return

    for line in listing.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 3:
            continue
        pid_text, ppid_text, command = parts
        try:
            pid, ppid = int(pid_text), int(ppid_text)
        except ValueError:
            continue
        # Direct children only, and only Playwright's driver.
        if ppid != own_pid or pid == own_pid:
            continue
        if "playwright" not in command or "driver" not in command:
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            logger.debug("[browser-exit] terminated leftover Playwright driver %d", pid)
        except Exception:
            pass


def _kill_leftover_browsers() -> None:
    """Last resort at interpreter exit: no Chromium outlives the process."""
    with _LEASE_LOCK:
        leases = list(_LIVE_LEASES)
    for lease in leases:
        if lease.owned_here:
            lease.close()
        else:
            lease.kill("interpreter exiting with this browser still open")
        _forget_lease(lease)
    # Leases handled; now catch anything that never took one.
    _kill_our_playwright_children()


atexit.register(_kill_leftover_browsers)


class BaseScraper(ABC):
    """Base class for district career page scrapers."""

    # Subclasses that need Playwright must set this to True.
    # The orchestrator uses this to split scrapers into lightweight (parallel)
    # vs heavyweight (sequential) phases — no hardcoded scraper-type list.
    requires_browser: bool = False

    # Safety cap to prevent runaway pagination. Subclasses with smaller
    # boards override it (Taleo: 48).
    MAX_PAGES = 100

    # A truncation check only fires when there are enough jobs for the
    # percentage to be meaningful — a single dedup drop on a tiny total
    # would false-positive at 50%. (A reported total this small makes the
    # ratio below meaningless: one dropped row out of 3 reads as 33%
    # missing.)
    _MIN_TOTAL_FOR_TRUNCATION_CHECK = 10
    # Fraction of the server's own reported total we must come away with
    # before a cleanly-finished pagination is considered trustworthy. CPS
    # measures ~91% (Dec 2026: 840 of 925 — the board's own tail pages are
    # short), so 80% is a floor, not a target.
    _TRUNCATION_RATIO = 0.80

    def _check_pagination_complete(self, name: str, listings: list,
                                   total: int | None, *, clean_exit: bool = True,
                                   partial: str = "raise") -> None:
        """Silent-truncation guard shared by the paginated API scrapers.

        ``name`` is the board name for messages ("EdJoin", "SchoolSpring",
        ...); ``total`` is the board's reported total (None when unknown).
        A clean exit that still misses >20% of the reported total raises
        ScraperBlocked: a partial list returned as success would read as
        "these are all the openings" and overwrite the last good snapshot.

        A pagination that ended early (request error, bad payload, page
        cap) raises "ended early" too when ``partial`` is "raise" (the
        default), or logs a warning when ``partial`` is "warn" — the
        EdJoin / Paradox shape, which degrades gracefully to partials.
        """
        count = len(listings)
        if clean_exit:
            if (total is not None
                    and total >= self._MIN_TOTAL_FOR_TRUNCATION_CHECK
                    and count < total * self._TRUNCATION_RATIO):
                raise ScraperBlocked(
                    f"{name} pagination incomplete: {count} of {total} reported",
                    status_code=503,
                )
            return
        if partial == "raise":
            if listings:
                raise ScraperBlocked(
                    f"{name} pagination ended early: {count} of "
                    f"{total if total is not None else 'unknown'} reported",
                    status_code=503,
                )
        elif partial == "warn":
            if total and count < total * self._TRUNCATION_RATIO:
                logger.warning(
                    "[%s] %s returned %d of %d reported jobs after "
                    "mid-pagination error",
                    self.district_name, name, count, total,
                )
        else:  # pragma: no cover - defensive, callers pass literals
            raise ValueError(f"unknown partial mode: {partial!r}")

    # Shared Playwright browser instance — set by run_scrape() (see
    # web/services/scrape_orchestrator.PlaywrightContext) so that several
    # browser scrapers in its sequential heavyweight phase reuse one Chromium
    # instead of launching one per district.
    #
    # It is only ever usable from the thread that launched it: sync-Playwright
    # objects are bound to their thread's greenlet. Scrapers must therefore
    # reach it through `_get_browser()`, which hands it over only to its owner
    # and returns None to everybody else, rather than reading it directly.
    # Nothing in this file publishes a browser here any more; a scrape that
    # needs one of its own leases it (see `_lease_browser`).
    _shared_browser = None
    # Retained for compatibility: scrapers and scripts import it, and the
    # launch it used to guard now happens under a semaphore instead.
    _browser_lock = threading.Lock()

    def _note_skip(self, reason: str, sample: object = "") -> None:
        """Record one row the parser discarded (see the skip ledger)."""
        try:
            self.skip_counts[reason] = self.skip_counts.get(reason, 0) + 1
            if sample and len(self.skip_samples) < 5 and not reason.startswith("duplicate"):
                self.skip_samples.append(f"{reason}: {str(sample)[:160]}")
        except Exception:  # never let bookkeeping break a scrape
            pass

    def __init__(self, district_config: dict, scraping_settings: dict):
        self.district_name = district_config["name"]
        self.base_url = district_config["url"]
        self.config = district_config
        # Skip ledger: every row a parser throws away is counted here with a
        # reason (and a few samples), so a parser-level drop can never vanish
        # below the sweep's "every posting accounted for" check. Duplicate
        # rows are recorded too but are expected; anything else is suspicious.
        self.skip_counts: dict[str, int] = {}
        self.skip_samples: list[str] = []
        # The board's own count of its postings, when it reports one.
        self.reported_total: int | None = None
        self.delay = scraping_settings.get("request_delay_seconds", 2)
        self.timeout = scraping_settings.get("request_timeout_seconds", 30)
        # `or` rather than a .get default: callers (health checks, ad-hoc
        # scripts) routinely pass an explicit user_agent=None meaning "pick
        # one for me". With .get(key, default) that None survives, requests
        # then DELETES the User-Agent header, and some sites answer a
        # UA-less request with an empty body — a silent zero that looks like
        # "this district has no jobs". Never send no User-Agent.
        self.user_agent = scraping_settings.get("user_agent") or _random_ua()
        self.max_retries = scraping_settings.get("max_retries", 2)
        self._base_delay = scraping_settings.get("initial_base_delay", 1.0)

        # Total wall-clock budget for this scraper, in seconds (0/None = off).
        #
        # `requests`' own timeout bounds a single socket operation, not a
        # scrape. One district walks several candidate URLs, each retried
        # max_retries times, so N URLs x M attempts x (connect + read) is
        # unbounded in practice: Adams 12 was observed taking 709s of
        # read-timeouts and retries while every individual request stayed
        # inside its 30s timeout. Playwright is no better — per-action
        # timeouts don't bound a session, and context.close() can itself
        # hang. So the only honest bound is a deadline measured across the
        # whole scrape, enforced here before each request.
        self.budget_seconds = scraping_settings.get("scrape_budget_seconds", 180)
        # time.time(), NOT time.monotonic(). On macOS time.monotonic() is
        # mach_absolute_time(), which *stops while the system sleeps*: a sweep
        # that looked like a 93-minute throttling incident was actually Deep
        # Idle sleep, and this budget — measured on the monotonic clock — saw
        # only the awake minutes and correctly never fired while 53 wall-clock
        # minutes went by. A wall-clock budget has to be read off the wall
        # clock, so a clock step is the lesser evil.
        self._budget_started = time.time()

        # Total wall-clock cap for ONE request/response cycle. Separate from
        # the budget above, and the only thing that can catch a dribbling
        # server: `requests`' read timeout bounds the gap between consecutive
        # bytes, so a host sending one byte every 29s resets the 30s clock
        # forever. Enforced by ThrottledSession.
        self.transfer_cap_seconds = self._resolve_transfer_cap(scraping_settings)

        # Minimum gap between requests to the same hostname, SHARED across
        # districts. ~34 of the 50 swept districts sit on www.applitrack.com;
        # without this, that run looks like an attack from one IP.
        self.host_min_interval = self._resolve_host_interval(scraping_settings)

        self.host_throttle = get_host_throttle()
        # Opt-out for an ad-hoc script that wants the old raw behaviour.
        if scraping_settings.get("host_throttle_enabled", True):
            self.session = ThrottledSession(
                throttle=self.host_throttle,
                min_interval=self.host_min_interval,
                transfer_cap_seconds=self.transfer_cap_seconds,
                max_bytes=_MAX_RESPONSE_BYTES,
                label=self.district_name,
            )
        else:
            self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": self.user_agent,
            "Referer": self.base_url,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        })
        self._redirected_url: str | None = None
        self._redirect_chain: set[str] = set()
        # Browsers this scraper leased, so an abandoned scrape can be
        # hard-cancelled from another thread (see cancel_browser_work).
        self._browser_leases: list = []

    @staticmethod
    def _resolve_transfer_cap(scraping_settings: dict) -> float:
        """Seconds allowed for one whole request/response cycle (0 = off)."""
        explicit = scraping_settings.get("request_transfer_cap_seconds")
        if explicit is not None:
            try:
                value = float(explicit)
            except (TypeError, ValueError):
                value = 0.0
            # An explicit 0 or a negative value means "no cap" — an escape
            # hatch, not a mistake to be silently overridden.
            return max(0.0, value)
        try:
            timeout = float(scraping_settings.get("request_timeout_seconds", 30) or 30)
        except (TypeError, ValueError):
            timeout = 30.0
        return max(
            _TRANSFER_CAP_FLOOR_SECONDS, timeout * _TRANSFER_CAP_TIMEOUT_MULTIPLE
        )

    @staticmethod
    def _resolve_host_interval(scraping_settings: dict) -> float:
        """Minimum seconds between requests to one hostname (0 = no pacing).

        Defaults to the existing ``request_delay_seconds`` so there is one
        politeness knob, not two that can disagree.
        """
        raw = scraping_settings.get(
            "host_min_interval_seconds",
            scraping_settings.get("request_delay_seconds", 2),
        )
        try:
            return max(0.0, float(raw or 0.0))
        except (TypeError, ValueError):
            return 0.0

    def _host_gate(self, url: str) -> str:
        """Clear a non-``requests`` fetch of ``url`` past the host throttle.

        ``ThrottledSession`` already covers everything that goes through
        ``self.session``. Playwright-driven scrapers navigate outside it, so
        they can call this (and :meth:`_record_host_outcome`) to join the same
        breaker. Raises :class:`HostCircuitOpen` if the host is tripped.
        """
        return self.host_throttle.before_request(
            url, min_interval=self.host_min_interval, label=self.district_name
        )

    def _record_host_outcome(self, url: str, *, ok: bool, reason: str = "") -> None:
        """Report a non-``requests`` fetch's outcome to the host breaker."""
        host = host_key(url)
        if ok:
            self.host_throttle.record_success(host)
        else:
            self.host_throttle.record_failure(host, reason or "navigation failure")

    def _check_budget(self) -> None:
        """Raise ScraperBlocked if this scrape has used up its wall-clock budget.

        Called before every HTTP request. Keeps a slow district from becoming
        unbounded latency for whoever is waiting on the answer — the sweep now
        runs on demand, so a district that spends ten minutes retrying is
        worse than a district that reports a clean failure.
        """
        if not self.budget_seconds:
            return
        spent = time.time() - self._budget_started
        if spent >= self.budget_seconds:
            raise ScraperBlocked(
                f"{self.district_name} exceeded its {self.budget_seconds:.0f}s "
                f"scrape budget (spent {spent:.0f}s) — abandoning",
                status_code=504,
            )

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
        """Return a shared Playwright browser usable *from this thread*, else None.

        ``None`` is the signal every browser scraper already understands:
        ``redrover``, ``browser_scraper`` and ``infor_paradox`` fall back to
        their own ``with sync_playwright()`` block (which is thread-correct
        because they open it on the thread that uses it), and
        :meth:`_get_new_page` leases a browser of its own.

        The thread check is the whole point. A browser launched on another
        thread is not a browser we can use — calling into it raises
        ``greenlet.error`` — so reporting it as available is worse than
        reporting nothing: it turns a working self-managed fallback into a
        hard failure, which for the AppliTrack fallback meant silently losing
        a blocked district's postings.
        """
        browser = BaseScraper._shared_browser
        if browser is None:
            return None
        # Already proved foreign to this thread; don't pay for it twice.
        if (threading.get_ident(), id(browser)) in _FOREIGN_SHARED_BROWSERS:
            return None
        owner = _owner_thread_ident(browser)
        if owner is not None and owner != threading.get_ident():
            logger.info(
                "[%s] shared browser belongs to thread %s, not this one — "
                "this scrape will manage its own browser.",
                self.district_name, owner,
            )
            _FOREIGN_SHARED_BROWSERS.add((threading.get_ident(), id(browser)))
            return None
        try:
            if not browser.is_connected():
                return None
        except Exception as exc:
            logger.debug("[%s] shared browser is_connected() raised: %r",
                         self.district_name, exc)
            return None
        return browser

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

        Returns a ``(context, page)`` tuple. The caller must close the context
        with :meth:`_safe_close_context`, **on this same thread**, which also
        tears down a browser leased for this call. Raises ``ScraperBlocked``
        if no browser can be had.

        Uses a shared browser when one exists *and this thread can drive it*;
        otherwise leases its own. It no longer publishes what it launches as
        ``BaseScraper._shared_browser``: doing that is what made the second
        district on a different thread die with ``greenlet.error``. The shared
        slot now means one thing only — "a browser somebody else is managing".
        """
        browser = self._get_browser()
        if browser is not None:
            try:
                return self._open_page(browser)
            except BaseException as exc:
                if not _is_cross_thread_error(exc):
                    raise
                # An externally-provided shared browser turns out to belong to
                # another thread. Remember that and lease our own instead of
                # failing the district.
                _FOREIGN_SHARED_BROWSERS.add((threading.get_ident(), id(browser)))
                logger.warning(
                    "[%s] shared browser belongs to another thread (%s) — "
                    "leasing a browser for this thread instead.",
                    self.district_name, exc,
                )

        lease = self._lease_browser()
        try:
            context, page = self._open_page(lease.browser)
        except BaseException:
            lease.close()
            _forget_lease(lease)
            raise
        _bind_context_to_lease(context, lease)
        return context, page

    def _open_page(self, browser):
        """Open a stealth context and a configured page on ``browser``."""
        context = self._new_context(browser)
        try:
            page = context.new_page()
            page.set_default_navigation_timeout(45000)
            page.set_default_timeout(35000)
            self._setup_page_routing(page)
        except BaseException:
            try:
                context.close()
            except Exception:
                pass
            raise
        return context, page

    def _budget_remaining_seconds(self) -> float:
        """Seconds left of this scraper's wall-clock budget (0 = no budget)."""
        if not self.budget_seconds:
            return _LEASE_HARD_CAP_SECONDS
        try:
            spent = time.time() - self._budget_started
            return float(self.budget_seconds) - spent
        except Exception:  # pragma: no cover - defensive
            return _LEASE_HARD_CAP_SECONDS

    def _browser_lease_seconds(self) -> float:
        """Wall-clock seconds a leased browser may live for.

        The scraper's own remaining budget, so a browser scrape is bounded by
        the same clock as an HTTP one, plus a grace margin so it is never the
        browser path that fails something the HTTP path would have allowed.
        """
        return max(
            _LEASE_MIN_SECONDS,
            min(self._budget_remaining_seconds() + _LEASE_GRACE_SECONDS,
                _LEASE_HARD_CAP_SECONDS),
        )

    def _lease_browser(self) -> _BrowserLease:
        """Launch a Chromium owned by this thread. Raises ``ScraperBlocked``.

        Gated by a process-wide semaphore: Chromium is memory-hungry and a
        sweep can have several host groups in flight, so the number of live
        browsers is capped. Running out is reported as a blocked district —
        loud and attributable — never as a district with no jobs.
        """
        lifetime = self._browser_lease_seconds()
        # Queue for a slot for no longer than this scrape has left: waiting
        # past your own budget just converts a browser shortage into a
        # district that spends its whole timeout in a queue.
        wait = max(_BROWSER_SLOT_WAIT_FLOOR_SECONDS,
                   min(self._budget_remaining_seconds(),
                       _BROWSER_SLOT_WAIT_CEILING_SECONDS))
        if not _BROWSER_SLOTS.acquire(timeout=wait):
            raise ScraperBlocked(
                f"{self.district_name} waited {wait:.0f}s for one of "
                f"{_MAX_CONCURRENT_BROWSERS} browser slots and never got one — "
                "too many browser scrapes in flight",
                status_code=503,
            )
        playwright = None
        try:
            from playwright.sync_api import sync_playwright
            playwright = sync_playwright().start()
            browser = playwright.chromium.launch(
                headless=True, args=_BROWSER_LAUNCH_ARGS
            )
        except BaseException as exc:
            if playwright is not None:
                try:
                    playwright.stop()
                except Exception:
                    pass
            _release_browser_slot()
            raise ScraperBlocked(
                f"Could not launch a browser for {self.district_name}: {exc}",
                status_code=503,
            )

        lease = _BrowserLease(
            playwright, browser,
            label=self.district_name,
            deadline=time.time() + lifetime,
        )
        _register_lease(lease)
        self._browser_leases.append(lease)
        logger.info(
            "[%s] Leased a Chromium for this thread (%s, driver pid %s, "
            "%.0fs deadline).",
            self.district_name, lease.owner_thread.name, lease.driver_pid, lifetime,
        )
        return lease

    def cancel_browser_work(self, reason: str = "scrape abandoned") -> int:
        """Hard-cancel every browser this scraper leased. Safe from ANY thread.

        The counterpart to revoking an abandoned scraper's ``requests``
        session: that stops HTTP, this stops Playwright. It works across
        threads because it signals the driver *process* rather than making a
        Playwright call — the only cancellation that can, since every
        Playwright object is bound to its owning thread's greenlet.

        Killing the driver also makes whatever call the abandoned thread is
        parked in return immediately ("Connection closed while reading from
        the driver"), so the thread unwinds instead of holding a Chromium for
        the rest of the run. Returns the number of browsers killed.
        """
        killed = 0
        for lease in list(getattr(self, "_browser_leases", []) or []):
            try:
                if lease.kill(f"{reason} ({self.district_name})"):
                    killed += 1
                _forget_lease(lease)
            except Exception as exc:  # pragma: no cover - never raise on cancel
                logger.warning("[%s] could not cancel a browser lease: %r",
                               self.district_name, exc)
        return killed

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
        if displayed is not None:
            self.reported_total = displayed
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
        """Close a browser context — and the browser leased for it. Never raises.

        Runs on the **calling** thread, which must be the thread that opened
        the context. The previous implementation closed it on a fresh daemon
        thread with a 10s join, which could never work: a Playwright call from
        a non-owning thread raises ``greenlet.error`` instantly, the error was
        swallowed at debug level, and the context stayed open until the owning
        thread happened to make another Playwright call (if it ever did). Every
        close was a silent no-op with a leaked context behind it.

        The hang it was trying to guard against is handled properly now: for a
        leased browser, teardown is given :data:`_LEASE_CLOSE_GRACE_SECONDS`
        and then the reaper kills the driver, which makes a wedged ``close()``
        return instead of pinning the thread.
        """
        if context is None:
            return
        lease = _lease_for_context(context)
        if lease is not None:
            lease.arm_close_deadline()
            if not lease.owned_here:
                logger.warning(
                    "[browser-lease] %s's context reached teardown on %s, which "
                    "does not own it — killing the browser instead of closing it.",
                    lease.label, threading.current_thread().name,
                )
                lease.kill("context closed from a non-owning thread")
                _forget_lease(lease)
                return

        try:
            context.close()
        except Exception as exc:
            if _is_cross_thread_error(exc):
                # Not ours to close. Saying so beats a debug line nobody reads.
                logger.warning(
                    "context.close() skipped: this context belongs to another "
                    "thread (%s)", exc,
                )
            else:
                logger.debug("context.close() raised (browser may be dead): %s", exc)
            # If a shared browser is dead, clear it so the next scraper
            # self-manages instead of reaching for a corpse.
            try:
                shared = BaseScraper._shared_browser
                if shared is not None and not shared.is_connected():
                    BaseScraper._shared_browser = None
                    logger.info("Shared browser was disconnected — cleared for relaunch")
            except Exception:
                pass

        if lease is not None:
            lease.close()
            _forget_lease(lease)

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
                self._check_budget()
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
            except (ScraperBlocked, HostCircuitOpen, HostTransferTimeout):
                # Fail fast — none of these three get better by being retried:
                #   ScraperBlocked      401/403/429; retrying makes it worse.
                #   HostCircuitOpen     the host is already known bad. Not
                #                       re-discovering that is the whole point.
                #   HostTransferTimeout the cap just proved this host dribbles.
                #                       Another cap's worth of the same is pure
                #                       waste, and the breaker has it recorded.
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
                self._check_budget()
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
            except (ScraperBlocked, HostCircuitOpen, HostTransferTimeout):
                # Fail fast — none of these three get better by being retried:
                #   ScraperBlocked      401/403/429; retrying makes it worse.
                #   HostCircuitOpen     the host is already known bad. Not
                #                       re-discovering that is the whole point.
                #   HostTransferTimeout the cap just proved this host dribbles.
                #                       Another cap's worth of the same is pure
                #                       waste, and the breaker has it recorded.
                raise
            except requests.RequestException as e:
                last_error = e
                logger.warning(
                    f"[{self.district_name}] POST attempt {attempt} failed: {e}"
                )
        raise last_error
