"""Tests for the silent-zero rescue pass.

Covers:
  - The detection predicate `_is_silent_zero` (orchestrator side).
  - The sequential drain logic in web/services/silent_zero_rescue.py.

The detection tests don't need a database — they exercise the pure
predicate. The drain tests use mocked db + orchestrator so we can verify
sequencing, attempt-counting, and resolution without spinning up Postgres
or any real scraper.
"""
from __future__ import annotations

from unittest.mock import MagicMock, call

import pytest

from web.services.scrape_orchestrator import _is_silent_zero
from web.services import silent_zero_rescue


# ---------------------------------------------------------------------------
# Detection predicate
# ---------------------------------------------------------------------------


def test_silent_zero_detection_fires():
    """Burst-throttle signature: 0 jobs, sub-5s, no error, prior >5."""
    assert _is_silent_zero(
        district="Westminster",
        current_jobs=0,
        current_dur=0.4,
        current_errors="",
        prev_jobs=50,
    )


def test_silent_zero_skipped_with_errors():
    """A real scraper failure logs an error — that's not a silent zero,
    it's an obvious one and the existing failure-streak path handles it."""
    assert not _is_silent_zero(
        district="Westminster",
        current_jobs=0,
        current_dur=0.5,
        current_errors="ScraperBlocked: 403",
        prev_jobs=50,
    )


def test_silent_zero_skipped_with_no_baseline():
    """No prior jobs → no baseline to regress from. Pueblo-class district
    that legitimately posts 0 — don't flag."""
    assert not _is_silent_zero(
        district="Pueblo D70",
        current_jobs=0,
        current_dur=0.3,
        current_errors="",
        prev_jobs=0,
    )


def test_silent_zero_skipped_with_low_baseline():
    """prev_jobs=5 is the boundary: docs say `> 5`, so 5 must NOT flag."""
    assert not _is_silent_zero(
        district="Tiny District",
        current_jobs=0,
        current_dur=0.2,
        current_errors="",
        prev_jobs=5,
    )


def test_silent_zero_skipped_with_long_duration():
    """Long duration means we actually talked to the ATS and it returned
    nothing. That's a real failure, not throttle — let the existing zero-
    streak detector handle it."""
    assert not _is_silent_zero(
        district="Westminster",
        current_jobs=0,
        current_dur=15.0,
        current_errors="",
        prev_jobs=50,
    )


def test_silent_zero_skipped_when_jobs_present():
    """Sanity: if we got any jobs at all, by definition not silent zero."""
    assert not _is_silent_zero(
        district="Westminster",
        current_jobs=12,
        current_dur=0.5,
        current_errors="",
        prev_jobs=50,
    )


def test_silent_zero_handles_none_errors():
    """`current_errors=None` (cast through .strip()) shouldn't crash."""
    assert _is_silent_zero(
        district="X",
        current_jobs=0,
        current_dur=0.1,
        current_errors=None,  # type: ignore[arg-type]
        prev_jobs=20,
    )


# ---------------------------------------------------------------------------
# flag_for_rescue
# ---------------------------------------------------------------------------


def test_flag_for_rescue_calls_db():
    db = MagicMock()
    silent_zero_rescue.flag_for_rescue(db, "Westminster")
    db.flag_silent_zero.assert_called_once_with("Westminster")


def test_flag_for_rescue_swallows_db_error():
    db = MagicMock()
    db.flag_silent_zero.side_effect = RuntimeError("DB down")
    # Must not raise — failing to flag shouldn't break the scrape commit.
    silent_zero_rescue.flag_for_rescue(db, "Westminster")


def test_flag_for_rescue_ignores_empty_name():
    db = MagicMock()
    silent_zero_rescue.flag_for_rescue(db, "")
    db.flag_silent_zero.assert_not_called()


# ---------------------------------------------------------------------------
# run_rescue_pass: drain logic
# ---------------------------------------------------------------------------


def _result_for(district: str, jobs: int = 0, error: str = ""):
    """Build a ScrapeResult-like mock for orchestrator.scrape_single."""
    res = MagicMock()
    res.district_job_counts = {district: jobs}
    res.district_errors = {district: error} if error else {}
    return res


def test_rescue_pass_processes_sequentially():
    """Three queued districts should be scraped one at a time with the
    delay applied between them — not in parallel."""
    pending = [
        {"district": "Westminster", "attempts": 0},
        {"district": "St Vrain Valley", "attempts": 0},
        {"district": "Thompson", "attempts": 0},
    ]
    db = MagicMock()
    db.get_pending_rescues.return_value = pending

    call_order: list[str] = []
    sleep_calls: list[float] = []

    orch = MagicMock()

    def _fake_scrape(name):
        call_order.append(name)
        return _result_for(name, jobs=10)  # pretend rescue succeeded

    orch.scrape_single.side_effect = _fake_scrape

    summary = silent_zero_rescue.run_rescue_pass(
        db, orch,
        delay_seconds=45.0,
        sleep_fn=lambda s: sleep_calls.append(s),
    )

    # Order preserved (queue is ordered by flagged_at ASC)
    assert call_order == ["Westminster", "St Vrain Valley", "Thompson"]
    # Sleep happens between districts, not before the first or after the last:
    # 3 districts → 2 sleeps.
    assert sleep_calls == [45.0, 45.0]
    assert summary["processed"] == 3
    assert summary["resolved"] == 3
    assert summary["still_failing"] == 0


def test_rescue_pass_increments_attempt_on_fail():
    """A rescue that still returns 0 jobs increments attempts but does
    NOT mark the row resolved."""
    pending = [{"district": "Westminster", "attempts": 0}]
    db = MagicMock()
    db.get_pending_rescues.return_value = pending

    orch = MagicMock()
    orch.scrape_single.return_value = _result_for("Westminster", jobs=0)

    summary = silent_zero_rescue.run_rescue_pass(
        db, orch, sleep_fn=lambda _s: None,
    )

    db.mark_rescue_attempt.assert_called_once()
    args, kwargs = db.mark_rescue_attempt.call_args
    # Positional or kwarg both fine — match by content.
    called_with = (args, kwargs)
    assert "Westminster" in args or kwargs.get("district") == "Westminster"
    # succeeded=False is the third positional or kwarg
    if len(args) >= 3:
        assert args[2] is False
    else:
        assert kwargs.get("succeeded") is False
    assert summary["resolved"] == 0
    assert summary["still_failing"] == 1


def test_rescue_pass_marks_resolved_on_success():
    """A rescue that returns >= RESCUE_SUCCESS_THRESHOLD jobs and no error
    marks the row resolved."""
    pending = [{"district": "Westminster", "attempts": 1}]
    db = MagicMock()
    db.get_pending_rescues.return_value = pending

    orch = MagicMock()
    orch.scrape_single.return_value = _result_for(
        "Westminster",
        jobs=silent_zero_rescue.RESCUE_SUCCESS_THRESHOLD + 1,
    )

    summary = silent_zero_rescue.run_rescue_pass(
        db, orch, sleep_fn=lambda _s: None,
    )

    db.mark_rescue_attempt.assert_called_once()
    args, kwargs = db.mark_rescue_attempt.call_args
    if len(args) >= 3:
        assert args[2] is True
    else:
        assert kwargs.get("succeeded") is True
    assert summary["resolved"] == 1
    assert summary["still_failing"] == 0


def test_rescue_pass_treats_low_recovery_as_still_failing():
    """If the rescue gets back a job or two but not enough to clear the
    threshold, the row stays open. A single returning job from a 50-job
    district doesn't prove recovery."""
    pending = [{"district": "Westminster", "attempts": 0}]
    db = MagicMock()
    db.get_pending_rescues.return_value = pending

    orch = MagicMock()
    # Recovered jobs < threshold → still_failing
    orch.scrape_single.return_value = _result_for("Westminster", jobs=2)

    summary = silent_zero_rescue.run_rescue_pass(
        db, orch, sleep_fn=lambda _s: None,
    )
    assert summary["resolved"] == 0
    assert summary["still_failing"] == 1


def test_rescue_pass_skips_at_max_attempts():
    """get_pending_rescues filters by attempts < max_attempts. Verify
    we pass the cap through and don't re-scrape rows already at max."""
    db = MagicMock()
    db.get_pending_rescues.return_value = []  # filter applied at SQL layer

    orch = MagicMock()
    silent_zero_rescue.run_rescue_pass(
        db, orch, max_attempts=3, sleep_fn=lambda _s: None,
    )

    db.get_pending_rescues.assert_called_once()
    _, kwargs = db.get_pending_rescues.call_args
    assert kwargs.get("max_attempts") == 3
    orch.scrape_single.assert_not_called()


def test_rescue_pass_handles_scraper_exception():
    """If scrape_single raises, we still record an attempt + move to the
    next district instead of aborting the whole drain."""
    pending = [
        {"district": "BadDistrict", "attempts": 0},
        {"district": "OkDistrict", "attempts": 0},
    ]
    db = MagicMock()
    db.get_pending_rescues.return_value = pending

    orch = MagicMock()
    orch.scrape_single.side_effect = [
        RuntimeError("scraper exploded"),
        _result_for("OkDistrict", jobs=10),
    ]

    summary = silent_zero_rescue.run_rescue_pass(
        db, orch, sleep_fn=lambda _s: None,
    )

    assert summary["processed"] == 2
    assert summary["resolved"] == 1
    assert summary["still_failing"] == 1
    # mark_rescue_attempt fired for both
    assert db.mark_rescue_attempt.call_count == 2


def test_rescue_pass_empty_queue_short_circuits():
    db = MagicMock()
    db.get_pending_rescues.return_value = []
    orch = MagicMock()

    summary = silent_zero_rescue.run_rescue_pass(
        db, orch, sleep_fn=lambda _s: None,
    )

    orch.scrape_single.assert_not_called()
    assert summary == {
        "processed": 0, "resolved": 0, "still_failing": 0, "skipped": 0,
    }


def test_rescue_pass_disabled_via_env(monkeypatch):
    monkeypatch.setenv("SILENT_ZERO_RESCUE_DISABLED", "1")
    db = MagicMock()
    orch = MagicMock()

    summary = silent_zero_rescue.run_rescue_pass(
        db, orch, sleep_fn=lambda _s: None,
    )

    db.get_pending_rescues.assert_not_called()
    orch.scrape_single.assert_not_called()
    assert summary["processed"] == 0


def test_purge_resolved_delegates_to_db():
    db = MagicMock()
    db.purge_resolved_rescues.return_value = 7
    assert silent_zero_rescue.purge_resolved(db, older_than_hours=12) == 7
    db.purge_resolved_rescues.assert_called_once_with(12)


def test_purge_resolved_swallows_error():
    db = MagicMock()
    db.purge_resolved_rescues.side_effect = RuntimeError("boom")
    # Must not raise.
    assert silent_zero_rescue.purge_resolved(db) == 0
