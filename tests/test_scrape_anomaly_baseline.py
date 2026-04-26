"""Tests for per-district baseline tripwire in check_silent_exclusion.

Covers warm-up (absolute threshold), post-warmup spike detection, post-warmup
noise rejection, and per-district throttling via the shared tripwire helper.
"""
from __future__ import annotations

import pytest

from utils import tripwires
from web.services import scrape_anomaly


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch):
    """Isolate tripwire throttle state and per-district baseline between tests."""
    monkeypatch.setattr(tripwires, "_slack_notify", lambda *_a, **_kw: None)
    tripwires.reset_all()
    with scrape_anomaly._uncategorized_baseline_lock:
        scrape_anomaly._uncategorized_baseline.clear()
    yield
    tripwires.reset_all()
    with scrape_anomaly._uncategorized_baseline_lock:
        scrape_anomaly._uncategorized_baseline.clear()


def _call(district, raw, uncat):
    return scrape_anomaly.check_silent_exclusion(district, raw, uncat)


def test_warmup_first_four_runs_fire_on_50pct_absolute():
    """During warm-up (<5 history points), a 50% uncategorized rate should
    exceed the 40% absolute fallback and fire. With 10 listings / 5 uncategorized,
    MIN_COUNT is satisfied."""
    district = "Warmup District"
    # First run fires on absolute threshold (history empty, 50% >= 40%).
    assert _call(district, 10, 5) is True
    # Next 3 warm-up runs still fire (history 1-3 entries, below MIN=5).
    # But tripwire throttles repeats within the hour. So fire() returns False
    # on subsequent calls even though the detection logic triggered.
    # We reset the throttle between calls to verify the detection path.
    for _ in range(3):
        tripwires.reset(f"uncategorized_{district}")
        assert _call(district, 10, 5) is True


def test_post_warmup_spike_fires():
    """After 6 runs at 5% uncategorized, baseline forms. A 7th run at 30%
    should trip the spike detection (30% >= 5% + 10% absolute)."""
    district = "Stable District"
    # Seed 6 low-rate runs. MIN_COUNT requires uncat >= 5, so use 100/5 = 5%.
    for _ in range(6):
        assert _call(district, 100, 5) is False

    # 7th run at 30% (30/100). Baseline ~5%, so both absolute (+10pt) and
    # relative (1.5x, floored at 15%) trip.
    assert _call(district, 100, 30) is True


def test_post_warmup_noise_does_not_fire():
    """After 6 runs at 20% uncategorized, baseline ~20%. A 7th run at 22%
    should stay within noise bounds (< baseline+10pt and < max(1.5*20%, 15%))."""
    district = "Noisy District"
    for _ in range(6):
        assert _call(district, 100, 20) is False

    # 22% is below 30% (baseline+10) and below 30% (1.5 * 20%).
    assert _call(district, 100, 22) is False


def test_repeat_fires_append_to_digest_ring_buffer():
    """Title-format-drift anomalies are now digest-only — no real-time Slack,
    no throttle. Both calls return True (detection logic fires) and each one
    appends a fresh entry to the 24h ring buffer so the morning digest can
    show the count."""
    before = len(scrape_anomaly.get_recent_events())
    district = "Throttle District"
    assert _call(district, 10, 5) is True
    assert _call(district, 10, 5) is True
    after_events = scrape_anomaly.get_recent_events()
    new = [e for e in after_events if e["district"] == district]
    assert len(new) == 2
    assert all(e["severity"] == "info" for e in new)
