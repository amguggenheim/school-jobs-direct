"""Tests for scrapers/host_throttle.py — per-host pacing and circuit breaking.

Why this module needs covering
------------------------------
Districts are not independent: ~34 of the 50 swept districts live on
``www.applitrack.com``. The breaker exists so that one sick host is
discovered once instead of 34 times, and its two load-bearing promises are
easy to break by accident:

* **A tripped host must stay tripped for everyone on it**, and must not
  affect anyone else. Trip the wrong unit (district instead of host, or
  registrable domain instead of hostname) and either the mechanism does
  nothing or it silences districts that were perfectly healthy.
* **"We never asked" must never look like "there were no jobs".** A skipped
  district raises :class:`HostCircuitOpen`; if it ever returned an empty list
  instead, a sweep would render a quiet board for a host that was down — the
  one failure this tool exists to prevent.

The clock is injected throughout (``clock=``/``sleep=``), so cooldowns and
half-open probes are tested at their real thresholds without a test suite
that takes two minutes per case.
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from unittest.mock import patch

import pytest
import requests

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from scrapers.base import BaseScraper  # noqa: E402
from scrapers.host_throttle import (  # noqa: E402
    CLOSED,
    HALF_OPEN,
    OPEN,
    HostCircuitOpen,
    HostThrottle,
    HostTransferTimeout,
    ThrottledSession,
    classify_exception,
    classify_status,
    get_host_throttle,
    host_key,
)

APPLITRACK = "https://www.applitrack.com/boulder/onlineapp/default.aspx"
APPLITRACK_OTHER = "https://www.applitrack.com/jeffco/onlineapp/default.aspx"
OTHER_HOST = "https://jobs.example.org/careers"


class FakeClock:
    """A wall clock the test drives by hand."""

    def __init__(self, start: float = 1_000_000.0):
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


def _throttle(**kwargs):
    """A throttle with an injected clock. Returns ``(throttle, clock, sleeps)``."""
    clock = FakeClock()
    sleeps: list[float] = []
    defaults = dict(
        failure_threshold=3,
        cooldown_seconds=120.0,
        max_cooldown_seconds=900.0,
        probe_timeout_seconds=180.0,
    )
    defaults.update(kwargs)
    throttle = HostThrottle(clock=clock, sleep=sleeps.append, **defaults)
    return throttle, clock, sleeps


def _state(throttle: HostThrottle, url: str = APPLITRACK) -> dict:
    return throttle.snapshot()[host_key(url)]


# ---------------------------------------------------------------------------
# Host identity — the unit the breaker counts against
# ---------------------------------------------------------------------------


class TestHostKey:
    def test_www_is_stripped_so_one_breaker_covers_the_host(self):
        assert host_key("https://www.applitrack.com/x/") == "applitrack.com"
        assert host_key("http://applitrack.com/y") == "applitrack.com"

    def test_case_is_normalised(self):
        assert host_key("https://PHL.Applitrack.COM/y") == "phl.applitrack.com"

    def test_subdomains_keep_their_own_breaker(self):
        """Deliberate: reducing to a registrable domain needs a public-suffix
        list, and getting it wrong would fuse every ``*.k12.co.us`` district
        into one breaker — far worse than giving a subdomain its own."""
        assert host_key("https://phl.applitrack.com/a") != host_key(
            "https://www.applitrack.com/a"
        )

    @pytest.mark.parametrize("junk", ["", None, "/relative/path", "   "])
    def test_unparseable_urls_get_a_stable_bucket(self, junk):
        """A bad URL must not crash a scrape over a hostname."""
        assert host_key(junk) == "(unknown host)"

    def test_a_url_and_its_host_key_address_the_same_breaker(self):
        """Scrapers report outcomes with whichever they have to hand."""
        throttle, _, _ = _throttle(failure_threshold=2)
        throttle.record_failure(APPLITRACK, "read timeout")
        throttle.record_failure(host_key(APPLITRACK), "read timeout")
        assert _state(throttle)["state"] == OPEN


# ---------------------------------------------------------------------------
# Trip threshold
# ---------------------------------------------------------------------------


class TestTripThreshold:
    def test_failures_below_the_threshold_leave_the_host_usable(self):
        throttle, _, _ = _throttle(failure_threshold=3)
        for _ in range(2):
            throttle.record_failure(APPLITRACK, "read timeout")
        assert _state(throttle)["state"] == CLOSED
        # And a request still goes through.
        assert throttle.before_request(APPLITRACK) == "applitrack.com"

    def test_the_third_consecutive_failure_trips_the_breaker(self):
        throttle, _, _ = _throttle(failure_threshold=3)
        for _ in range(3):
            throttle.record_failure(APPLITRACK, "read timeout")
        snapshot = _state(throttle)
        assert snapshot["state"] == OPEN
        assert snapshot["trips"] == 1
        assert snapshot["consecutive_failures"] == 3
        assert snapshot["retry_in_seconds"] == pytest.approx(120.0)

    def test_a_success_resets_the_run_of_failures(self):
        """Two bad requests and a good one is a flaky request, not a sick host."""
        throttle, _, _ = _throttle(failure_threshold=3)
        throttle.record_failure(APPLITRACK, "read timeout")
        throttle.record_failure(APPLITRACK, "read timeout")
        throttle.record_success(APPLITRACK)
        throttle.record_failure(APPLITRACK, "read timeout")
        throttle.record_failure(APPLITRACK, "read timeout")
        assert _state(throttle)["state"] == CLOSED
        assert _state(throttle)["consecutive_failures"] == 2

    def test_the_threshold_is_configurable_without_losing_state(self):
        throttle, _, _ = _throttle(failure_threshold=3)
        throttle.record_failure(APPLITRACK, "read timeout")
        throttle.configure(failure_threshold=1)
        assert throttle.failure_threshold == 1
        throttle.record_failure(APPLITRACK, "read timeout")
        assert _state(throttle)["state"] == OPEN

    def test_an_open_breaker_fails_fast_without_pacing_or_sending(self):
        """The whole point: a district on a tripped host costs milliseconds.

        It must refuse *before* the politeness wait, or 34 districts still pay
        34 delays to learn the same thing.
        """
        throttle, _, sleeps = _throttle(failure_threshold=1)
        throttle.record_failure(APPLITRACK, "HTTP 429 (rate limited)")
        sleeps.clear()
        with pytest.raises(HostCircuitOpen):
            throttle.before_request(APPLITRACK, min_interval=5.0, label="Boulder")
        assert sleeps == []

    def test_skipped_requests_are_counted_for_the_report(self):
        throttle, _, _ = _throttle(failure_threshold=1)
        throttle.record_failure(APPLITRACK, "read timeout")
        for url in (APPLITRACK, APPLITRACK_OTHER):
            with pytest.raises(HostCircuitOpen):
                throttle.before_request(url)
        assert _state(throttle)["skipped"] == 2

    def test_the_kill_switch_disables_everything(self):
        """When the mechanism itself is suspect, it must be inert, not partial."""
        throttle, _, sleeps = _throttle(failure_threshold=1, enabled=False)
        for _ in range(5):
            throttle.record_failure(APPLITRACK, "read timeout")
        assert throttle.before_request(APPLITRACK, min_interval=9.0) == "applitrack.com"
        assert throttle.snapshot() == {}
        assert sleeps == []


# ---------------------------------------------------------------------------
# Per-host isolation
# ---------------------------------------------------------------------------


class TestPerHostIsolation:
    def test_a_tripped_host_does_not_touch_another_host(self):
        throttle, _, _ = _throttle(failure_threshold=2)
        throttle.record_failure(APPLITRACK, "read timeout")
        throttle.record_failure(APPLITRACK, "read timeout")

        assert _state(throttle)["state"] == OPEN
        # The unrelated host is cleared, paced, and unmarked.
        assert throttle.before_request(OTHER_HOST) == "jobs.example.org"
        assert _state(throttle, OTHER_HOST)["state"] == CLOSED
        assert throttle.open_hosts() == ["applitrack.com"]

    def test_every_district_sharing_the_host_fails_fast_together(self):
        """34 districts on one host: one pays discovery, the rest fail fast."""
        throttle, _, _ = _throttle(failure_threshold=3)
        for _ in range(3):
            throttle.record_failure(APPLITRACK, "read timeout")

        shared = [
            f"https://www.applitrack.com/district{i}/onlineapp/" for i in range(34)
        ]
        refused = 0
        for url in shared:
            try:
                throttle.before_request(url, min_interval=2.0)
            except HostCircuitOpen as exc:
                refused += 1
                assert exc.host == "applitrack.com"
        assert refused == 34
        # A district on its own host is unaffected by any of that.
        assert throttle.before_request(OTHER_HOST) == "jobs.example.org"

    def test_failures_on_two_hosts_are_counted_separately(self):
        throttle, _, _ = _throttle(failure_threshold=3)
        throttle.record_failure(APPLITRACK, "read timeout")
        throttle.record_failure(APPLITRACK, "read timeout")
        throttle.record_failure(OTHER_HOST, "read timeout")
        assert _state(throttle)["consecutive_failures"] == 2
        assert _state(throttle, OTHER_HOST)["consecutive_failures"] == 1
        assert throttle.open_hosts() == []

    def test_an_unparseable_url_does_not_share_a_breaker_with_real_hosts(self):
        throttle, _, _ = _throttle(failure_threshold=1)
        throttle.record_failure(host_key("/no/host/here"), "read timeout")
        assert throttle.open_hosts() == ["(unknown host)"]
        with pytest.raises(HostCircuitOpen):
            throttle.before_request("/no/host/here")
        # ...and a real host is untouched by it.
        assert throttle.before_request(APPLITRACK) == "applitrack.com"

    def test_an_empty_url_reported_directly_lands_in_its_own_bucket(self):
        """Documenting a quirk rather than asserting a design.

        ``_looks_like_host("")`` is True (no "://" and no "/"), so an empty
        string reported straight to ``record_failure`` becomes the key ``""``,
        while the gate would have keyed it as ``"(unknown host)"``. Unreachable
        from the scrapers — both ``_record_host_outcome`` and
        ``ThrottledSession`` pass a key that came from ``host_key`` — and
        harmless either way: the point is that neither bucket can contaminate
        a real host.
        """
        throttle, _, _ = _throttle(failure_threshold=1)
        throttle.record_failure("", "read timeout")
        assert throttle.open_hosts() == [""]
        assert throttle.before_request(APPLITRACK) == "applitrack.com"


# ---------------------------------------------------------------------------
# Half-open probe
# ---------------------------------------------------------------------------


class TestHalfOpenProbe:
    def _tripped(self, **kwargs):
        throttle, clock, sleeps = _throttle(failure_threshold=1, **kwargs)
        throttle.record_failure(APPLITRACK, "read timeout")
        return throttle, clock, sleeps

    def test_no_probe_before_the_cooldown_has_been_served(self):
        throttle, clock, _ = self._tripped()
        clock.advance(119)
        with pytest.raises(HostCircuitOpen) as excinfo:
            throttle.before_request(APPLITRACK)
        assert excinfo.value.retry_after_seconds == pytest.approx(1.0)
        assert _state(throttle)["state"] == OPEN

    def test_one_probe_is_let_through_once_the_cooldown_elapses(self):
        throttle, clock, _ = self._tripped()
        clock.advance(120)
        assert throttle.before_request(APPLITRACK, label="Boulder") == "applitrack.com"
        assert _state(throttle)["state"] == HALF_OPEN

    def test_only_one_probe_at_a_time(self):
        throttle, clock, _ = self._tripped()
        clock.advance(121)
        throttle.before_request(APPLITRACK, label="Boulder")
        with pytest.raises(HostCircuitOpen) as excinfo:
            throttle.before_request(APPLITRACK_OTHER, label="Jeffco")
        assert "half-open probe already in flight" in str(excinfo.value)

    def test_a_successful_probe_closes_the_breaker_for_everyone(self):
        throttle, clock, _ = self._tripped()
        clock.advance(121)
        throttle.before_request(APPLITRACK, label="Boulder")
        throttle.record_success(APPLITRACK)

        snapshot = _state(throttle)
        assert snapshot["state"] == CLOSED
        assert snapshot["consecutive_failures"] == 0
        assert snapshot["retry_in_seconds"] == 0.0
        assert throttle.before_request(APPLITRACK_OTHER) == "applitrack.com"

    def test_a_failed_probe_re_trips_immediately_and_backs_off_further(self):
        """A host given a full cooldown that still cannot answer is not
        borderline: re-trip on the single failure, and double the wait."""
        throttle, clock, _ = self._tripped()
        clock.advance(121)
        throttle.before_request(APPLITRACK, label="Boulder")
        throttle.record_failure(APPLITRACK, "read timeout again")

        snapshot = _state(throttle)
        assert snapshot["state"] == OPEN
        assert snapshot["trips"] == 2
        assert snapshot["retry_in_seconds"] == pytest.approx(240.0)

    def test_the_cooldown_doubling_is_capped(self):
        throttle, clock, _ = self._tripped(max_cooldown_seconds=300.0)
        for _ in range(5):
            clock.advance(10_000)
            throttle.before_request(APPLITRACK, label="probe")
            throttle.record_failure(APPLITRACK, "still sick")
        assert _state(throttle)["retry_in_seconds"] == pytest.approx(300.0)

    def test_a_recovery_resets_the_escalation(self):
        throttle, clock, _ = self._tripped()
        clock.advance(121)
        throttle.before_request(APPLITRACK, label="probe")
        throttle.record_failure(APPLITRACK, "still sick")   # cooldown now 240
        clock.advance(241)
        throttle.before_request(APPLITRACK, label="probe")
        throttle.record_success(APPLITRACK)
        # Next trip starts the ladder from the bottom again.
        throttle.record_failure(APPLITRACK, "read timeout")
        assert _state(throttle)["retry_in_seconds"] == pytest.approx(120.0)

    def test_an_abandoned_probe_does_not_wedge_the_breaker(self):
        """A probe whose thread was abandoned on timeout never reports back.

        Without a takeover the host would sit in HALF_OPEN forever and every
        district on it would fail fast for the rest of the run — the breaker
        turning into exactly the silent gap it exists to prevent.
        """
        throttle, clock, _ = self._tripped(probe_timeout_seconds=60.0)
        clock.advance(121)
        throttle.before_request(APPLITRACK, label="Abandoned")   # never reports
        clock.advance(59)
        with pytest.raises(HostCircuitOpen):
            throttle.before_request(APPLITRACK_OTHER, label="Jeffco")
        clock.advance(2)
        assert throttle.before_request(APPLITRACK_OTHER, label="Jeffco") == (
            "applitrack.com"
        )


# ---------------------------------------------------------------------------
# A tripped breaker is a failure, never an empty board
# ---------------------------------------------------------------------------


class TestTrippedBreakerIsLoud:
    def test_host_circuit_open_carries_the_never_asked_signal(self):
        exc = HostCircuitOpen(
            "applitrack.com", "read timeout",
            consecutive_failures=3, retry_after_seconds=90.0, trips=1,
            detail="Boulder Valley",
        )
        assert exc.skipped is True
        assert exc.status_code == 503
        assert exc.permanent is False
        message = str(exc)
        assert "skipped without sending a request" in message
        assert "Boulder Valley" in message
        assert "read timeout" in message

    def test_a_scrape_raises_rather_than_returning_no_jobs(self):
        """The contract the sweep depends on.

        ``jobsweep.scrape.scrape_district`` records any raised exception as a
        district failure with a reason, and an empty list as a quiet board. So
        "the breaker skipped this district" has to arrive as an exception out
        of ``fetch_listings`` — which means ``_get`` must not swallow it, and
        no request may be sent.
        """
        throttle = get_host_throttle()
        throttle.configure(failure_threshold=1)
        throttle.record_failure(APPLITRACK, "HTTP 429 (rate limited)")

        class Blocked(BaseScraper):
            def fetch_listings(self):
                return [self._get(APPLITRACK)]

        scraper = Blocked(
            {"name": "Boulder Valley", "url": APPLITRACK},
            {"request_delay_seconds": 0, "max_retries": 3},
        )
        with patch.object(
            requests.Session, "request", side_effect=AssertionError("sent a request!")
        ):
            with pytest.raises(HostCircuitOpen):
                scraper.fetch_listings()

    def test_the_breaker_is_not_retried_away(self):
        """``_get`` retries request failures. It must not retry this one."""
        throttle = get_host_throttle()
        throttle.configure(failure_threshold=1)
        throttle.record_failure(APPLITRACK, "read timeout")

        class Probe(BaseScraper):
            def fetch_listings(self):  # pragma: no cover - not driven here
                return []

        scraper = Probe(
            {"name": "Boulder Valley", "url": APPLITRACK},
            {"request_delay_seconds": 0, "max_retries": 3},
        )
        with pytest.raises(HostCircuitOpen):
            scraper._get(APPLITRACK)
        assert _state(throttle)["skipped"] == 1   # one attempt, not three

    def test_a_breaker_skip_is_not_recorded_as_a_host_failure(self):
        """Otherwise an open breaker feeds itself and never recovers."""
        assert classify_exception(HostCircuitOpen("applitrack.com", "read timeout")) is None


# ---------------------------------------------------------------------------
# Failure classification and the ThrottledSession that feeds it
# ---------------------------------------------------------------------------


class TestClassification:
    @pytest.mark.parametrize(
        "status,counts",
        [(429, True), (503, True), (502, True), (504, True),
         (200, False), (404, False), (403, False), (401, False), (500, False)],
    )
    def test_only_overload_statuses_count_against_the_host(self, status, counts):
        """A 404 is a bad URL and a 403 is usually a per-district bot rule.
        Neither is a reason to stop talking to 33 other districts."""
        assert (classify_status(status) is not None) is counts

    def test_timeouts_count_but_a_refused_connection_does_not(self):
        assert classify_exception(requests.exceptions.ReadTimeout()) == "read timeout"
        assert classify_exception(requests.exceptions.ConnectTimeout()) == "connect timeout"
        assert classify_exception(requests.exceptions.ConnectionError()) is None
        assert classify_exception(ValueError("parser bug")) is None

    def test_the_transfer_cap_counts(self):
        exc = HostTransferTimeout("applitrack.com", 45.0, 61.0, phase="body transfer")
        assert classify_exception(exc) == str(exc)


class _FakeResponse:
    def __init__(self, status_code=200, body=b"ok"):
        self.status_code = status_code
        self.headers = {}
        self._body = body
        self.url = APPLITRACK
        self._content = b""
        self._content_consumed = False

    def iter_content(self, _size):
        yield self._body

    def close(self):
        pass


class TestThrottledSessionFeedsTheBreaker:
    def _session(self, throttle, **kwargs):
        return ThrottledSession(throttle=throttle, label="Boulder Valley", **kwargs)

    def test_a_429_is_recorded_and_three_trip_the_host(self):
        throttle, _, _ = _throttle(failure_threshold=3)
        session = self._session(throttle)
        with patch.object(
            requests.Session, "request", return_value=_FakeResponse(429)
        ):
            for _ in range(3):
                session.get(APPLITRACK)
        assert _state(throttle)["state"] == OPEN

    def test_a_404_is_not_recorded_against_the_host(self):
        throttle, _, _ = _throttle(failure_threshold=1)
        session = self._session(throttle)
        with patch.object(
            requests.Session, "request", return_value=_FakeResponse(404)
        ):
            session.get(APPLITRACK)
        assert _state(throttle)["state"] == CLOSED

    def test_a_read_timeout_is_recorded_and_re_raised(self):
        throttle, _, _ = _throttle(failure_threshold=1)
        session = self._session(throttle)
        with patch.object(
            requests.Session, "request",
            side_effect=requests.exceptions.ReadTimeout("dribbling"),
        ):
            with pytest.raises(requests.exceptions.ReadTimeout):
                session.get(APPLITRACK)
        snapshot = _state(throttle)
        assert snapshot["state"] == OPEN
        assert snapshot["last_reason"] == "read timeout"

    def test_a_good_response_closes_a_half_open_breaker(self):
        throttle, clock, _ = _throttle(failure_threshold=1)
        throttle.record_failure(APPLITRACK, "read timeout")
        clock.advance(121)
        session = self._session(throttle)
        with patch.object(
            requests.Session, "request", return_value=_FakeResponse(200)
        ):
            session.get(APPLITRACK)
        assert _state(throttle)["state"] == CLOSED

    def test_an_open_breaker_stops_the_request_being_sent_at_all(self):
        throttle, _, _ = _throttle(failure_threshold=1)
        throttle.record_failure(APPLITRACK, "read timeout")
        session = self._session(throttle)
        with patch.object(
            requests.Session, "request",
            side_effect=AssertionError("request was sent"),
        ):
            with pytest.raises(HostCircuitOpen):
                session.get(APPLITRACK)

    def test_a_dribbling_response_hits_the_transfer_cap_and_counts(self):
        """``requests``' read timeout bounds the gap between bytes, not the
        transfer, so this is the only thing that can catch a slow drip."""
        throttle, clock, _ = _throttle(failure_threshold=1)
        session = ThrottledSession(
            throttle=throttle, transfer_cap_seconds=5.0, label="Boulder Valley",
            clock=clock,
        )

        class _Dribble(_FakeResponse):
            def iter_content(self, _size):
                yield b"a"
                clock.advance(10)   # the body arrives too slowly
                yield b"b"

        with patch.object(requests.Session, "request", return_value=_Dribble()):
            with pytest.raises(HostTransferTimeout) as excinfo:
                session.get(APPLITRACK)
        assert excinfo.value.phase == "body transfer"
        assert _state(throttle)["state"] == OPEN


# ---------------------------------------------------------------------------
# Pacing
# ---------------------------------------------------------------------------


class TestPacing:
    def test_the_interval_is_shared_between_districts_on_one_host(self):
        """Pacing per district would let 34 districts hit one host at once."""
        throttle, clock, sleeps = _throttle()
        throttle.before_request(APPLITRACK, min_interval=2.0)
        sleeps.clear()
        throttle.before_request(APPLITRACK_OTHER, min_interval=2.0)
        assert sleeps and sleeps[0] == pytest.approx(2.0)

    def test_a_different_host_is_not_made_to_wait(self):
        throttle, _, sleeps = _throttle()
        throttle.before_request(APPLITRACK, min_interval=2.0)
        sleeps.clear()
        throttle.before_request(OTHER_HOST, min_interval=2.0)
        assert sleeps == []

    def test_time_already_spent_counts_towards_the_interval(self):
        throttle, clock, sleeps = _throttle()
        throttle.before_request(APPLITRACK, min_interval=2.0)
        clock.advance(1.5)
        sleeps.clear()
        throttle.before_request(APPLITRACK_OTHER, min_interval=2.0)
        assert sleeps[0] == pytest.approx(0.5)

    def test_a_backwards_clock_step_cannot_become_an_unbounded_sleep(self):
        throttle, clock, sleeps = _throttle()
        throttle.before_request(APPLITRACK, min_interval=2.0)
        clock.advance(-10_000)   # NTP step
        sleeps.clear()
        throttle.before_request(APPLITRACK_OTHER, min_interval=2.0)
        assert sleeps == [] or max(sleeps) <= 2.0

    def test_pacing_is_off_when_no_interval_is_asked_for(self):
        throttle, _, sleeps = _throttle()
        throttle.before_request(APPLITRACK, min_interval=0)
        throttle.before_request(APPLITRACK_OTHER, min_interval=0)
        assert sleeps == []

    def test_a_junk_interval_is_treated_as_no_pacing(self):
        throttle, _, sleeps = _throttle()
        throttle.before_request(APPLITRACK, min_interval="soon")  # type: ignore[arg-type]
        assert sleeps == []


# ---------------------------------------------------------------------------
# Reporting and thread safety
# ---------------------------------------------------------------------------


class TestReporting:
    def test_a_clean_sweep_adds_nothing_to_the_report(self):
        throttle, _, _ = _throttle()
        throttle.before_request(APPLITRACK)
        throttle.record_success(APPLITRACK)
        assert throttle.describe() == []
        assert throttle.open_hosts() == []

    def test_a_tripped_host_is_described_with_its_reason(self):
        throttle, _, _ = _throttle(failure_threshold=1)
        throttle.record_failure(APPLITRACK, "HTTP 429 (rate limited)")
        with pytest.raises(HostCircuitOpen):
            throttle.before_request(APPLITRACK_OTHER)
        line = throttle.describe()[0]
        assert "applitrack.com" in line
        assert "1 trip(s)" in line
        assert "1 request(s) never sent" in line
        assert "HTTP 429 (rate limited)" in line

    def test_reset_forgets_every_host(self):
        throttle, _, _ = _throttle(failure_threshold=1)
        throttle.record_failure(APPLITRACK, "read timeout")
        throttle.reset()
        assert throttle.snapshot() == {}
        assert throttle.before_request(APPLITRACK) == "applitrack.com"

    def test_the_process_wide_throttle_is_one_object(self):
        """Every scraper must share it, or the host is not the unit of failure."""
        assert get_host_throttle() is get_host_throttle()
        scraper_a = _bare_scraper("A", APPLITRACK)
        scraper_b = _bare_scraper("B", APPLITRACK_OTHER)
        assert scraper_a.host_throttle is scraper_b.host_throttle is get_host_throttle()


def _bare_scraper(name: str, url: str):
    class _Probe(BaseScraper):
        def fetch_listings(self):  # pragma: no cover - not driven here
            return []

    return _Probe({"name": name, "url": url}, {"request_delay_seconds": 0})


class TestThreadSafety:
    def test_concurrent_reporters_agree_on_the_count(self):
        """Scrapers run on worker threads; the counters are shared state.

        No ``mock.patch`` inside the fan-out: patching is not thread-safe and
        races the save/restore.
        """
        throttle, _, _ = _throttle(failure_threshold=10_000)
        workers = 8
        per_worker = 50

        def hammer():
            for _ in range(per_worker):
                throttle.record_failure(APPLITRACK, "read timeout")

        threads = [threading.Thread(target=hammer, name=f"t{i}")
                   for i in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        snapshot = _state(throttle)
        assert snapshot["failures"] == workers * per_worker
        assert snapshot["consecutive_failures"] == workers * per_worker

    def test_one_trip_is_seen_by_every_thread(self):
        throttle, _, _ = _throttle(failure_threshold=1)
        throttle.record_failure(APPLITRACK, "read timeout")
        refusals: list = []

        def ask():
            try:
                throttle.before_request(APPLITRACK_OTHER, label="worker")
            except HostCircuitOpen as exc:
                refusals.append(exc)

        threads = [threading.Thread(target=ask, name=f"ask{i}") for i in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        assert len(refusals) == 6
