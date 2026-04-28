"""Tests for artemis.utils.rate_limiter shared polite dispatcher."""

from __future__ import annotations

import threading
from unittest.mock import patch

import pytest

from artemis.utils import rate_limiter
from artemis.utils.rate_limiter import politely


@pytest.fixture(autouse=True)
def _reset_dispatcher():
    politely.reset()
    # Re-register defaults so tests reflect production state when relevant.
    rate_limiter._register_defaults()
    yield
    politely.reset()


def test_first_call_no_sleep():
    """First call to a fresh domain should not sleep."""
    with patch("artemis.utils.rate_limiter.time.sleep") as mock_sleep, \
         patch("artemis.utils.rate_limiter.time.monotonic", return_value=1000.0):
        politely("https://example.com/page")
        mock_sleep.assert_not_called()


def test_second_call_within_interval_sleeps_remaining():
    """Second call within interval blocks for the remaining time."""
    politely.reset()  # drop defaults so example.com uses 1.0s default
    # Each politely() call consumes monotonic twice (wait calc, then set).
    # call1: wait@1000.0 (no sleep), set@1000.0
    # call2: wait@1000.3 (wait=0.7s), set@1001.0
    times = [1000.0, 1000.0, 1000.3, 1001.0]
    idx = {"i": 0}

    def fake_monotonic():
        i = min(idx["i"], len(times) - 1)
        idx["i"] += 1
        return times[i]

    with patch("artemis.utils.rate_limiter.time.sleep") as mock_sleep, \
         patch("artemis.utils.rate_limiter.time.monotonic", side_effect=fake_monotonic):
        politely("https://example.com/")
        politely("https://example.com/other")
        mock_sleep.assert_called_once()
        wait = mock_sleep.call_args[0][0]
        assert wait == pytest.approx(0.7, rel=1e-3)


def test_different_domains_dont_block_each_other():
    politely.reset()
    with patch("artemis.utils.rate_limiter.time.sleep") as mock_sleep, \
         patch("artemis.utils.rate_limiter.time.monotonic", return_value=2000.0):
        politely("https://a.example.com/")
        politely("https://b.example.com/")
        mock_sleep.assert_not_called()


def test_set_min_interval_exact_match_overrides_default():
    politely.reset()
    politely.set_min_interval("slow.example.com", 5.0)
    assert politely._resolve_interval("slow.example.com") == 5.0
    assert politely._resolve_interval("other.example.com") == 1.0


def test_glob_pattern_matches_subdomains():
    politely.reset()
    politely.set_min_interval("*.k12.co.us", 1.5)
    assert politely._resolve_interval("bvsd.k12.co.us") == 1.5
    assert politely._resolve_interval("foo.bar.k12.co.us") == 1.5
    assert politely._resolve_interval("k12.co.us") == 1.0  # glob requires prefix


def test_exact_match_wins_over_glob():
    politely.reset()
    politely.set_min_interval("*.example.com", 5.0)
    politely.set_min_interval("fast.example.com", 0.5)
    assert politely._resolve_interval("fast.example.com") == 0.5
    assert politely._resolve_interval("slow.example.com") == 5.0


def test_empty_url_noop():
    with patch("artemis.utils.rate_limiter.time.sleep") as mock_sleep:
        politely("")
        politely("not-a-url")  # no netloc
        politely("/relative/path")
        mock_sleep.assert_not_called()


def test_registered_defaults_present():
    """Module-level defaults are pre-registered."""
    assert politely._resolve_interval("web.archive.org") == 2.0
    assert politely._resolve_interval("api.archive.org") == 2.0
    assert politely._resolve_interval("foo.boarddocs.com") == 1.5
    assert politely._resolve_interval("duckduckgo.com") == 1.0  # bare doesn't match *.duckduckgo.com
    assert politely._resolve_interval("html.duckduckgo.com") == 2.0
    assert politely._resolve_interval("www.bing.com") == 2.0


def test_concurrent_calls_serialize():
    """Multiple threads hitting the same domain serialize through the lock."""
    politely.reset()
    politely.set_min_interval("concurrent.example.com", 0.05)

    results: list[float] = []
    barrier = threading.Barrier(5)

    def worker():
        barrier.wait()
        import time as _t
        start = _t.monotonic()
        politely("https://concurrent.example.com/x")
        results.append(_t.monotonic() - start)

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(results) == 5
    # Last thread to acquire should have waited ~4 * 0.05 = 0.2s, with slack.
    sorted_results = sorted(results)
    assert sorted_results[-1] >= 0.15  # serialized: ~0.2s for the slowest
    assert sorted_results[0] < 0.05  # first one through is fast


def test_case_insensitive_domain():
    politely.reset()
    politely.set_min_interval("mixed.example.com", 3.0)
    # urlparse lowercases via our .lower() call
    assert politely._resolve_interval("mixed.example.com") == 3.0
    # The __call__ path lowercases the domain from urlparse.
    with patch("artemis.utils.rate_limiter.time.sleep") as mock_sleep, \
         patch("artemis.utils.rate_limiter.time.monotonic", return_value=500.0):
        politely("https://MIXED.example.com/path")
        # First call, no sleep, but registers under lowercase key
        mock_sleep.assert_not_called()
        assert "mixed.example.com" in politely._last_hit
