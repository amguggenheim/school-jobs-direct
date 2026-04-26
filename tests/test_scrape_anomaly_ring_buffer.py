"""Tests for the 24h anomaly event ring buffer in `web/services/scrape_anomaly.py`.

Covers `_record_event` + `get_recent_events` round-trip, time-window
exclusion, and that the buffer doesn't accumulate stale entries forever.
"""
from __future__ import annotations

import time
from unittest.mock import patch

from web.services import scrape_anomaly as sa


def _clear_buffer():
    with sa._recent_events_lock:
        sa._recent_events.clear()


class TestRingBuffer:
    def setup_method(self):
        _clear_buffer()

    def teardown_method(self):
        _clear_buffer()

    def test_record_then_retrieve(self):
        """A recorded event is retrievable inside the default window."""
        sa._record_event("DistA", "urgent", "scraper down")
        events = sa.get_recent_events()
        assert len(events) == 1
        evt = events[0]
        assert evt["district"] == "DistA"
        assert evt["severity"] == "urgent"
        assert evt["message"] == "scraper down"
        assert "ts" in evt

    def test_multiple_events_preserved_in_order(self):
        sa._record_event("D1", "info", "msg1")
        sa._record_event("D2", "urgent", "msg2")
        sa._record_event("D3", "info", "msg3")
        events = sa.get_recent_events()
        assert [e["district"] for e in events] == ["D1", "D2", "D3"]

    def test_events_outside_window_excluded(self):
        """get_recent_events(window_s=...) filters by ts >= now - window."""
        sa._record_event("OldDist", "info", "ancient")
        sa._record_event("NewDist", "info", "fresh")
        # Sub-1s window: only the most recent event passes the cutoff
        # (the older _record_event was milliseconds ago — make the
        # window tighter than the elapsed time).
        time.sleep(0.05)
        events = sa.get_recent_events(window_s=0)  # cutoff = now → nothing
        assert events == []

    def test_window_arg_respected(self):
        """A generous window returns everything still in the buffer."""
        sa._record_event("D1", "info", "x")
        events = sa.get_recent_events(window_s=3600)
        assert len(events) == 1

    def test_old_events_trimmed_on_record(self):
        """`_record_event` trims entries older than `_RECENT_WINDOW_S`
        from the front — buffer can't grow unbounded with stale data."""
        # Inject a fake-old event directly so we don't have to wait 24h.
        ancient_ts = time.time() - sa._RECENT_WINDOW_S - 60
        with sa._recent_events_lock:
            sa._recent_events.append((ancient_ts, "OldDist", "info", "old"))
        assert len(sa._recent_events) == 1

        sa._record_event("Fresh", "info", "new")
        # The ancient entry should be trimmed by the front-trim loop
        assert all(d != "OldDist" for (_, d, _, _) in sa._recent_events)
        assert any(d == "Fresh" for (_, d, _, _) in sa._recent_events)

    def test_get_recent_events_does_not_mutate_buffer(self):
        """Read-only: calling get_recent_events should not pop entries."""
        sa._record_event("D1", "info", "x")
        sa._record_event("D2", "info", "y")
        before = len(sa._recent_events)
        sa.get_recent_events()
        sa.get_recent_events(window_s=10)
        assert len(sa._recent_events) == before

    def test_event_record_thread_safe_under_concurrency(self):
        """All events from concurrent writers should land — no lost updates."""
        import threading

        def writer(prefix):
            for i in range(20):
                sa._record_event(f"{prefix}{i}", "info", "x")

        threads = [threading.Thread(target=writer, args=(p,)) for p in ("A", "B", "C")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # 3 writers x 20 events = 60 events
        assert len(sa.get_recent_events()) == 60
