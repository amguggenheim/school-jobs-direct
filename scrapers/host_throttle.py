"""Per-host pacing, circuit breaking, and a real wall-clock transfer bound.

Why this exists
---------------
Districts are not independent. Of the 50 districts the admin sweep covers,
~34 live on one shared host: ``www.applitrack.com``. Everything that is
"per district" — the retry loop, the backoff, the per-district hard timeout —
learns nothing from the district before it, so a throttled host gets
rediscovered 34 times. That happened: after heavy overnight traffic
AppliTrack began dribbling responses, and a district that normally answers in
8s took 16+ minutes before reporting a read timeout.

Two separate problems, two mechanisms here:

1. **The host is the unit of failure, not the district.** A read timeout /
   429 / 503 from ``www.applitrack.com`` is evidence about ``www.applitrack
   .com``, so it is recorded against the hostname and shared by every
   district sitting on it. After a few consecutive signals the breaker trips
   and the remaining districts on that host fail *fast and loudly* instead of
   each burning its own 120s timeout. Thirty-four districts x 120s of
   discovering the same thing is the failure mode being removed.

2. **``requests``' read timeout cannot catch a dribbling server.** The read
   timeout bounds the gap *between bytes*, not the total transfer, so a
   server that sends one byte every 29s resets the 30s clock forever. The
   only honest bound is a deadline across the whole request/response cycle,
   which :class:`ThrottledSession` enforces.

Three hard-won rules encoded here
---------------------------------
* **Wall clock means ``time.time()``.** On this machine ``time.monotonic()``
  is ``mach_absolute_time()``, which *stops while the system sleeps*. A
  93-minute sweep once looked like throttling and was actually macOS Deep
  Idle: the monotonic deadline measured only awake time and correctly never
  fired while 53 wall-clock minutes went by. Every deadline in this module
  is judged with ``time.time()``, and waits are done in short slices so the
  check happens on the near side of a sleep/wake rather than inside a single
  long ``Event.wait`` (whose timeout is monotonic, and therefore blind to it).
* **"No jobs" and "we never asked" must never look alike.** A district
  skipped by an open breaker raises :class:`HostCircuitOpen`, which the sweep
  layer records as a failure with a reason. It can never be mistaken for an
  empty board.
* **Thread safety.** Scrapers run on worker threads, so all state lives
  behind locks. The pacing lock is the only one ever held across a sleep,
  and no lock is ever acquired while another is held in the reverse order.

The choke point is :class:`ThrottledSession`, installed as ``BaseScraper
.session``. That is deliberate: two scrapers (``applitrack.py`` for the
``Output.asp`` fetch, ``browser_scraper.py`` for its job-page probe) call
``self.session.get`` directly rather than going through ``BaseScraper._get``,
and the AppliTrack ``Output.asp`` fetch is precisely the request that
dribbled. Overriding ``Session.request`` — which ``get``/``post``/``head``
all funnel through — covers every call path without touching a single
per-scraper file.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from urllib.parse import urlparse

import requests

logger = logging.getLogger(__name__)

# ── Breaker states ──────────────────────────────────────────────────────────
CLOSED = "closed"        # normal: requests flow
OPEN = "open"            # tripped: requests fail fast without being sent
HALF_OPEN = "half_open"  # cooldown elapsed: exactly one probe is allowed

# Consecutive host-level failures (read timeout / 429 / 503 / transfer cap)
# before the breaker trips. Three is enough to be sure it is the host and not
# one unlucky request, and small enough that only one or two districts pay the
# full discovery cost before the rest fail fast.
DEFAULT_FAILURE_THRESHOLD = 3

# How long a tripped host stays tripped before one probe is let through.
DEFAULT_COOLDOWN_SECONDS = 120.0

# Each re-trip doubles the cooldown, up to this ceiling. A host that fails its
# probe repeatedly is clearly still unhappy; backing off further is politeness,
# not pessimism.
DEFAULT_MAX_COOLDOWN_SECONDS = 900.0

# A probe that never reports back (its thread was abandoned by the per-district
# hard timeout, say) must not wedge the breaker in HALF_OPEN forever. After
# this long the next caller takes the probe slot over.
DEFAULT_PROBE_TIMEOUT_SECONDS = 180.0

# Granularity of the wall-clock wait slices. Small enough that a deadline is
# honoured promptly, large enough to be free.
_POLL_SECONDS = 0.25

_DRAIN_CHUNK_BYTES = 64 * 1024

# Env kill switch, for when the mechanism itself is suspect.
_DISABLE_ENV = "ONEBOARD_HOST_THROTTLE_DISABLED"


# ── Failure classification ──────────────────────────────────────────────────
#
# Only signals that say something about *the host's willingness to serve* are
# counted. A 404 is a bad URL, a 403 is usually per-district auth or a bot
# rule, a parse error is our bug — none of those are reasons to stop talking
# to 33 other districts.

# HTTP statuses that mean "slow down / I am overloaded".
THROTTLE_STATUS_CODES = frozenset({429, 502, 503, 504})


def classify_status(status_code: object) -> str | None:
    """Return a short reason string if this status is a host-level throttle."""
    try:
        code = int(status_code)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if code == 429:
        return "HTTP 429 (rate limited)"
    if code in THROTTLE_STATUS_CODES:
        return f"HTTP {code} (server overloaded)"
    return None


def classify_exception(exc: BaseException) -> str | None:
    """Return a short reason string if this exception is a host-level throttle.

    Read and connect timeouts count: they are what a throttled host looks
    like from the client side. ``ConnectionError`` does *not* count on its
    own — a DNS failure or a refused connection is a dead or misconfigured
    district, and treating it as throttling would trip the breaker for
    everyone else sharing the host.
    """
    if isinstance(exc, HostTransferTimeout):
        return str(exc)
    if isinstance(exc, HostCircuitOpen):
        # Already a consequence of the breaker; recording it would be
        # double-counting and would keep an open breaker open forever.
        return None
    if isinstance(exc, requests.exceptions.ReadTimeout):
        return "read timeout"
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return "connect timeout"
    if isinstance(exc, requests.exceptions.Timeout):
        return "timeout"
    return None


# ── Exceptions ──────────────────────────────────────────────────────────────


class HostUnavailable(Exception):
    """Base for host-level refusals.

    Carries ``status_code`` and ``permanent`` so it quacks like
    ``scrapers.base.ScraperBlocked`` for anything that duck-types on those
    (the orchestrator's two handlers behave identically anyway). It is
    deliberately *not* a subclass of ``ScraperBlocked``: ``base`` imports this
    module, so inheriting the other way would make an import cycle.
    """

    status_code = 503
    permanent = False


class HostCircuitOpen(HostUnavailable):
    """Raised instead of sending a request to a host whose breaker is open.

    This is the "we never asked" signal. The sweep layer must render it as a
    failure with a reason — never as a district that returned no jobs.
    """

    def __init__(
        self,
        host: str,
        reason: str,
        *,
        consecutive_failures: int = 0,
        retry_after_seconds: float = 0.0,
        trips: int = 0,
        detail: str = "",
    ):
        self.host = host
        self.reason = reason
        self.consecutive_failures = consecutive_failures
        self.retry_after_seconds = max(0.0, float(retry_after_seconds))
        self.trips = trips
        # Marks this as "no request was made", for anything deciding whether a
        # district was asked and stayed quiet or was skipped outright.
        self.skipped = True
        message = (
            f"{host} circuit open after {consecutive_failures} consecutive "
            f"host failures (last: {reason}) — skipped without sending a "
            f"request; next probe in {self.retry_after_seconds:.0f}s"
        )
        if detail:
            message = f"{message} [{detail}]"
        super().__init__(message)


class HostTransferTimeout(requests.exceptions.Timeout):
    """One request/response cycle blew its total wall-clock budget.

    A ``requests.Timeout`` subclass on purpose: callers already handle
    timeouts, and this *is* a timeout — just the one ``requests`` structurally
    cannot raise, because its own read timeout only bounds the gap between
    consecutive bytes.
    """

    def __init__(
        self,
        host: str,
        cap_seconds: float,
        elapsed_seconds: float,
        *,
        phase: str = "transfer",
        bytes_read: int = 0,
    ):
        self.host = host
        self.cap_seconds = cap_seconds
        self.elapsed_seconds = elapsed_seconds
        self.phase = phase
        self.bytes_read = bytes_read
        super().__init__(
            f"{host} exceeded its {cap_seconds:.0f}s total transfer cap "
            f"(spent {elapsed_seconds:.1f}s in {phase}, {bytes_read} bytes "
            f"received) — a dribbling response never trips a read timeout"
        )


# ── Host identity ───────────────────────────────────────────────────────────


def host_key(url: object) -> str:
    """Return the throttling key for a URL: its lowercased hostname.

    A leading ``www.`` is stripped so ``applitrack.com`` and
    ``www.applitrack.com`` share one breaker. Deliberately *not* reduced to a
    registrable domain: that would need a public-suffix list to be correct,
    and getting it wrong would fuse every ``*.k12.co.us`` district site into a
    single breaker — far worse than giving ``phl.applitrack.com`` its own.
    The 34-district AppliTrack concentration is on one exact hostname, which
    this covers.
    """
    try:
        text = str(url or "").strip()
    except Exception:
        return "(unknown host)"
    if not text:
        return "(unknown host)"
    try:
        parsed = urlparse(text)
        host = (parsed.hostname or "").strip().lower()
    except Exception:
        host = ""
    if not host:
        # Not a URL we can parse (a relative path, junk). Give it a stable
        # bucket rather than crashing a scrape over a hostname.
        return "(unknown host)"
    if host.startswith("www.") and len(host) > 4:
        host = host[4:]
    return host


class _HostState:
    """Mutable breaker + pacing state for one hostname."""

    __slots__ = (
        "host", "lock", "pace_lock", "state", "consecutive_failures",
        "opened_at", "cooldown", "escalation", "trips", "probe_in_flight",
        "probe_started_at", "last_request_at", "last_reason", "skipped",
        "requests", "failures", "waited_seconds",
    )

    def __init__(self, host: str):
        self.host = host
        # Guards every counter below. Never held across a sleep.
        self.lock = threading.Lock()
        # Serialises the politeness wait, so N threads aimed at one host queue
        # up min_interval apart instead of all deciding "it has been long
        # enough" at the same instant.
        self.pace_lock = threading.Lock()
        self.state = CLOSED
        self.consecutive_failures = 0
        self.opened_at = 0.0
        self.cooldown = 0.0
        self.escalation = 0       # resets on recovery; drives cooldown doubling
        self.trips = 0            # monotonic, for reporting
        self.probe_in_flight = False
        self.probe_started_at = 0.0
        self.last_request_at = 0.0
        self.last_reason = ""
        self.skipped = 0          # requests never sent because the breaker was open
        self.requests = 0         # requests actually sent
        self.failures = 0         # host-level failures recorded
        self.waited_seconds = 0.0 # total time spent pacing this host


class HostThrottle:
    """Process-wide, thread-safe per-host pacing and circuit breaking."""

    def __init__(
        self,
        *,
        failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
        max_cooldown_seconds: float = DEFAULT_MAX_COOLDOWN_SECONDS,
        probe_timeout_seconds: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
        enabled: bool = True,
        clock=time.time,
        sleep=time.sleep,
    ):
        self._states: dict[str, _HostState] = {}
        self._registry_lock = threading.Lock()
        self._threshold = max(1, int(failure_threshold))
        self._cooldown = max(0.0, float(cooldown_seconds))
        self._max_cooldown = max(self._cooldown, float(max_cooldown_seconds))
        self._probe_timeout = max(1.0, float(probe_timeout_seconds))
        self._enabled = bool(enabled) and os.getenv(_DISABLE_ENV, "") not in ("1", "true", "True")
        # Injectable so tests can drive time instead of waiting for it. The
        # default is time.time() — never monotonic; see the module docstring.
        self._clock = clock
        self._sleep = sleep

    # ── configuration ──────────────────────────────────────────────────────

    def configure(
        self,
        *,
        failure_threshold: int | None = None,
        cooldown_seconds: float | None = None,
        max_cooldown_seconds: float | None = None,
        probe_timeout_seconds: float | None = None,
        enabled: bool | None = None,
    ) -> None:
        """Adjust thresholds. Host state is left alone."""
        if failure_threshold is not None:
            self._threshold = max(1, int(failure_threshold))
        if cooldown_seconds is not None:
            self._cooldown = max(0.0, float(cooldown_seconds))
        if max_cooldown_seconds is not None:
            self._max_cooldown = max(0.0, float(max_cooldown_seconds))
        self._max_cooldown = max(self._cooldown, self._max_cooldown)
        if probe_timeout_seconds is not None:
            self._probe_timeout = max(1.0, float(probe_timeout_seconds))
        if enabled is not None:
            self._enabled = bool(enabled)

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def failure_threshold(self) -> int:
        return self._threshold

    def reset(self) -> None:
        """Forget every host's state. For tests and for a fresh sweep."""
        with self._registry_lock:
            self._states.clear()

    def _state(self, host: str) -> _HostState:
        with self._registry_lock:
            state = self._states.get(host)
            if state is None:
                state = _HostState(host)
                self._states[host] = state
            return state

    # ── the gate ───────────────────────────────────────────────────────────

    def before_request(
        self,
        url: object,
        *,
        min_interval: float = 0.0,
        label: str = "",
    ) -> str:
        """Clear a request to ``url``, or refuse it. Returns the host key.

        Refuses — by raising :class:`HostCircuitOpen` — *before* waiting, so a
        district on a tripped host costs milliseconds rather than a politeness
        delay plus a timeout.
        """
        host = host_key(url)
        if not self._enabled:
            return host
        state = self._state(host)
        self._check_breaker(state, label)
        self._pace(state, min_interval)
        return host

    def _check_breaker(self, state: _HostState, label: str) -> None:
        with state.lock:
            if state.state == CLOSED:
                return

            now = self._clock()
            if state.state == OPEN:
                # Clamp a backwards clock step (NTP) to "no time has passed"
                # rather than letting it release the breaker early.
                elapsed = max(0.0, now - state.opened_at)
                if elapsed < state.cooldown:
                    state.skipped += 1
                    raise HostCircuitOpen(
                        state.host,
                        state.last_reason or "host failures",
                        consecutive_failures=state.consecutive_failures,
                        retry_after_seconds=state.cooldown - elapsed,
                        trips=state.trips,
                        detail=label,
                    )
                # Cooldown served: this caller becomes the single probe.
                state.state = HALF_OPEN
                state.probe_in_flight = True
                state.probe_started_at = now
                logger.warning(
                    "[host-throttle] %s cooldown elapsed — letting one probe "
                    "through%s (trip #%d).",
                    state.host, f" from {label}" if label else "", state.trips,
                )
                return

            # HALF_OPEN: one probe at a time, and only if the in-flight one
            # has not been abandoned.
            if state.probe_in_flight:
                age = now - state.probe_started_at
                if age < self._probe_timeout:
                    state.skipped += 1
                    raise HostCircuitOpen(
                        state.host,
                        state.last_reason or "host failures",
                        consecutive_failures=state.consecutive_failures,
                        retry_after_seconds=max(0.0, self._probe_timeout - age),
                        trips=state.trips,
                        detail=(f"{label}: " if label else "") + "half-open probe already in flight",
                    )
                logger.warning(
                    "[host-throttle] %s half-open probe never reported back "
                    "after %.0fs — taking the probe slot over.",
                    state.host, age,
                )
            state.probe_in_flight = True
            state.probe_started_at = now

    def _pace(self, state: _HostState, min_interval: float) -> None:
        """Wait until ``min_interval`` has passed since this host's last request."""
        try:
            interval = float(min_interval or 0.0)
        except (TypeError, ValueError):
            interval = 0.0
        if interval <= 0:
            with state.lock:
                state.last_request_at = self._clock()
            return

        # Held across the sleep on purpose: that is what makes the interval
        # shared between districts instead of per-district.
        with state.pace_lock:
            with state.lock:
                last = state.last_request_at
            now = self._clock()
            gap = now - last
            if gap < 0:
                # Clock stepped backwards; don't punish the host for it.
                gap = interval
            wait = interval - gap
            if wait > 0:
                # Clamp, so a bad clock can never turn into an unbounded sleep.
                self._sleep(min(wait, interval))
            with state.lock:
                state.last_request_at = self._clock()
                state.waited_seconds += max(0.0, min(wait, interval))

    # ── outcome recording ──────────────────────────────────────────────────

    def record_success(self, host_or_url: object) -> None:
        """A request to this host completed. Closes a half-open breaker."""
        if not self._enabled:
            return
        host = host_or_url if _looks_like_host(host_or_url) else host_key(host_or_url)
        state = self._state(str(host))
        with state.lock:
            state.requests += 1
            state.consecutive_failures = 0
            state.probe_in_flight = False
            if state.state != CLOSED:
                logger.warning(
                    "[host-throttle] %s probe succeeded — circuit closed "
                    "(was open %d time(s)).",
                    state.host, state.trips,
                )
            state.state = CLOSED
            state.cooldown = 0.0
            state.escalation = 0

    def record_failure(self, host_or_url: object, reason: str) -> None:
        """Record a host-level throttle signal; trip the breaker if warranted."""
        if not self._enabled:
            return
        host = host_or_url if _looks_like_host(host_or_url) else host_key(host_or_url)
        state = self._state(str(host))
        with state.lock:
            state.requests += 1
            state.failures += 1
            state.consecutive_failures += 1
            state.last_reason = reason
            was_probe = state.probe_in_flight or state.state == HALF_OPEN
            state.probe_in_flight = False
            if was_probe:
                # A failed probe is the strongest evidence there is: the host
                # was given a full cooldown and still could not answer.
                self._trip(state, reason)
            elif state.consecutive_failures >= self._threshold:
                self._trip(state, reason)
            else:
                logger.info(
                    "[host-throttle] %s failure %d/%d (%s).",
                    state.host, state.consecutive_failures, self._threshold, reason,
                )

    def _trip(self, state: _HostState, reason: str) -> None:
        """Open the breaker. Caller must hold ``state.lock``."""
        state.state = OPEN
        state.opened_at = self._clock()
        state.escalation += 1
        state.trips += 1
        # Doubling, capped: 120s, 240s, 480s, 900s, 900s...
        cooldown = self._cooldown * (2 ** (state.escalation - 1))
        state.cooldown = min(cooldown, self._max_cooldown)
        logger.error(
            "[host-throttle] %s circuit OPEN after %d consecutive failures "
            "(%s). Every district on this host now fails fast for %.0fs.",
            state.host, state.consecutive_failures, reason, state.cooldown,
        )

    # ── reporting ──────────────────────────────────────────────────────────

    def snapshot(self) -> dict[str, dict]:
        """Per-host state, for the sweep's report. Safe to call any time."""
        with self._registry_lock:
            states = list(self._states.values())
        out: dict[str, dict] = {}
        now = self._clock()
        for state in states:
            with state.lock:
                retry_in = 0.0
                if state.state == OPEN:
                    retry_in = max(0.0, state.cooldown - max(0.0, now - state.opened_at))
                out[state.host] = {
                    "state": state.state,
                    "consecutive_failures": state.consecutive_failures,
                    "trips": state.trips,
                    "requests": state.requests,
                    "failures": state.failures,
                    "skipped": state.skipped,
                    "last_reason": state.last_reason,
                    "retry_in_seconds": retry_in,
                    "paced_seconds": round(state.waited_seconds, 1),
                }
        return out

    def open_hosts(self) -> list[str]:
        """Hostnames whose breaker is currently open or half-open."""
        return sorted(
            host for host, info in self.snapshot().items()
            if info["state"] in (OPEN, HALF_OPEN)
        )

    def describe(self) -> list[str]:
        """One human-readable line per host that saw trouble.

        Only hosts with a trip or a skip are described: a clean sweep should
        add nothing to the report.
        """
        lines: list[str] = []
        for host, info in sorted(self.snapshot().items()):
            if not info["trips"] and not info["skipped"]:
                continue
            lines.append(
                f"{host}: breaker {info['state']}, {info['trips']} trip(s), "
                f"{info['failures']} host failure(s), "
                f"{info['skipped']} request(s) never sent"
                + (f" — last: {info['last_reason']}" if info["last_reason"] else "")
            )
        return lines


def _looks_like_host(value: object) -> bool:
    """True if ``value`` is already a host key rather than a URL."""
    return isinstance(value, str) and "://" not in value and "/" not in value


# ── The process-wide instance ───────────────────────────────────────────────

_THROTTLE = HostThrottle()


def get_host_throttle() -> HostThrottle:
    """Return the process-wide throttle shared by every scraper."""
    return _THROTTLE


def _close_quietly(response: object) -> None:
    """Close a response and release its connection. Never raises."""
    for attr in ("close",):
        try:
            closer = getattr(response, attr, None)
            if callable(closer):
                closer()
        except Exception:
            pass
    try:
        raw = getattr(response, "raw", None)
        if raw is not None and hasattr(raw, "close"):
            raw.close()
    except Exception:
        pass


class ThrottledSession(requests.Session):
    """A ``requests.Session`` that paces, fails fast, and bounds total transfer.

    Every outbound call funnels through ``Session.request``, so overriding it
    covers ``_get``/``_post`` *and* the two scrapers that reach for
    ``self.session.get`` directly. Three things happen per request:

    1. the host gate (breaker check, then politeness wait);
    2. the request itself, under a total wall-clock cap;
    3. the outcome recorded against the hostname.

    The cap is enforced in two phases against one ``time.time()`` deadline:
    the send-and-headers phase runs on a daemon thread we can give up on, and
    the body is drained chunk-by-chunk with the deadline checked between
    chunks. Both are needed — a dribbling server can stall either phase, and
    neither is bounded by ``requests``' own timeout.
    """

    def __init__(
        self,
        *,
        throttle: HostThrottle | None = None,
        min_interval: float = 0.0,
        transfer_cap_seconds: float = 0.0,
        max_bytes: int = 0,
        label: str = "",
        clock=time.time,
    ):
        super().__init__()
        self._throttle = throttle if throttle is not None else get_host_throttle()
        self._min_interval = max(0.0, float(min_interval or 0.0))
        self._transfer_cap = max(0.0, float(transfer_cap_seconds or 0.0))
        self._max_bytes = int(max_bytes or 0)
        self._label = label
        self._clock = clock

    # requests.Session.get/post/head/put/... all call self.request(), so this
    # is the only method that needs to know about any of this.
    def request(self, method, url, **kwargs):  # type: ignore[override]
        throttle = self._throttle
        host = throttle.before_request(
            url, min_interval=self._min_interval, label=self._label
        )
        started = self._clock()
        try:
            if self._transfer_cap > 0:
                response = self._capped_request(method, url, host, started, kwargs)
            else:
                response = super().request(method, url, **kwargs)
        except BaseException as exc:
            reason = classify_exception(exc)
            if reason:
                throttle.record_failure(host, reason)
            raise
        reason = classify_status(getattr(response, "status_code", None))
        if reason:
            throttle.record_failure(host, reason)
        else:
            throttle.record_success(host)
        return response

    def _capped_request(self, method, url, host: str, started: float, kwargs: dict):
        deadline = started + self._transfer_cap
        send_kwargs = dict(kwargs)
        # We need the body unread when the call returns so we can drain it
        # against the deadline ourselves. The full body is still materialised
        # onto the response below, so callers see no difference.
        caller_wanted_stream = bool(send_kwargs.get("stream"))
        send_kwargs["stream"] = True
        # Bound explicitly, because zero-argument super() does not work inside
        # a function nested in a method.
        send = super().request

        box: dict[str, object] = {}
        done = threading.Event()
        cancelled = threading.Event()

        def _send() -> None:
            try:
                response = send(method, url, **send_kwargs)
            except BaseException as exc:  # noqa: BLE001 - re-raised on the caller's thread
                box["error"] = exc
            else:
                box["response"] = response
                if cancelled.is_set():
                    # Nobody is waiting for this any more; give the socket back
                    # instead of leaving it held open.
                    _close_quietly(response)
            finally:
                done.set()

        thread = threading.Thread(
            target=_send, daemon=True, name=f"http-cap-{host}"[:60]
        )
        thread.start()

        # Deliberately NOT done.wait(cap): Event.wait's timeout is measured on
        # the monotonic clock, which stops while the machine sleeps. Short
        # slices plus a time.time() comparison means a sleep/wake is noticed on
        # the far side instead of silently extending the deadline.
        while not done.wait(_POLL_SECONDS):
            if self._clock() >= deadline:
                cancelled.set()
                raise HostTransferTimeout(
                    host, self._transfer_cap, self._clock() - started,
                    phase="send/headers",
                )

        if "error" in box:
            raise box["error"]  # type: ignore[misc]
        response = box["response"]

        total = 0
        chunks: list[bytes] = []
        try:
            for chunk in response.iter_content(_DRAIN_CHUNK_BYTES):  # type: ignore[union-attr]
                if self._clock() >= deadline:
                    raise HostTransferTimeout(
                        host, self._transfer_cap, self._clock() - started,
                        phase="body transfer", bytes_read=total,
                    )
                if not chunk:
                    continue
                chunks.append(chunk)
                total += len(chunk)
                if self._max_bytes and total > self._max_bytes:
                    raise ValueError(
                        f"Response body too large ({total}+ bytes, max "
                        f"{self._max_bytes}) from {host} — abandoned mid-transfer"
                    )
        except HostTransferTimeout:
            _close_quietly(response)
            raise
        except ValueError:
            _close_quietly(response)
            raise
        except TypeError:
            # A test double whose iter_content is not iterable. Leave whatever
            # content the double already carries alone.
            return response

        # Hand back a perfectly ordinary, fully-read Response: .content, .text,
        # .json() and even a caller's own iter_content() all work from here.
        try:
            response._content = b"".join(chunks)  # type: ignore[union-attr]
            response._content_consumed = True     # type: ignore[union-attr]
        except Exception:
            # A mock response that refuses the assignment; harmless.
            pass
        if caller_wanted_stream and total == 0:
            logger.debug(
                "[host-throttle] %s returned an empty body for a streaming "
                "request to %s.", host, url,
            )
        return response
