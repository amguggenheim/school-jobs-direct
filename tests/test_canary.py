"""Tests for `artemis.utils.canary`.

Mock-based — uses a fake DB stand-in. Coverage:
  - all canaries returning 0 → broken
  - mixed returns → degraded
  - all canaries returning ≥1 → ok
  - missing data → unknown
  - distribution drop computation + thin-baseline guard
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from artemis.utils import canary as ca


def _fake_db_with_runs(per_district_per_channel: dict[str, dict[str, int]]):
    """Build a MagicMock db whose `get_latest_source_errors(district)` returns
    the most-recent run row per scraper for that district.

    `per_district_per_channel` is shaped like:
      {"Eagle County Schools RE-50J": {"wayback": 5, "ddg": 0}, ...}
    """
    db = MagicMock()

    def _get_latest(district_name):
        chans = per_district_per_channel.get(district_name)
        if not chans:
            return []
        return [
            {"scraper": ch, "candidates_found": cnt, "candidates_downloaded": 0,
             "status": "ok", "error_message": "", "run_started_at": None}
            for ch, cnt in chans.items()
        ]

    db.get_latest_source_errors.side_effect = _get_latest
    return db


# ── check_channel ──────────────────────────────────────────────────────────

def test_check_channel_returns_unknown_for_unconfigured_channel():
    db = _fake_db_with_runs({})
    v = ca.check_channel(db, "ddg")  # ddg not in _CHANNEL_CANARIES
    assert v.status == "unknown"
    assert "no canaries" in v.reason


def test_check_channel_returns_broken_when_all_canaries_zero():
    db = _fake_db_with_runs({
        "Eagle County Schools RE-50J": {"wayback": 0},
        "Lewis-Palmer SD 38": {"wayback": 0},
    })
    v = ca.check_channel(db, "wayback")
    assert v.status == "broken"
    assert v.canary_districts_zero == 2
    assert "0 candidates" in v.reason


def test_check_channel_returns_ok_when_at_least_one_canary_yields():
    db = _fake_db_with_runs({
        "Eagle County Schools RE-50J": {"wayback": 5},
        "Lewis-Palmer SD 38": {"wayback": 0},
    })
    v = ca.check_channel(db, "wayback")
    # 1 of 2 zero → degraded (≥ half threshold)
    assert v.status == "degraded"
    assert v.canary_districts_zero == 1


def test_check_channel_returns_ok_when_all_canaries_yield():
    db = _fake_db_with_runs({
        "Eagle County Schools RE-50J": {"wayback": 5},
        "Lewis-Palmer SD 38": {"wayback": 12},
    })
    v = ca.check_channel(db, "wayback")
    assert v.status == "ok"
    assert v.canary_districts_zero == 0


def test_check_channel_unknown_when_no_runs_for_canaries():
    """If none of the canary districts have any recent run for the channel,
    we can't make a judgment — return 'unknown'."""
    db = _fake_db_with_runs({
        "Eagle County Schools RE-50J": {"ddg": 5},  # different channel
    })
    v = ca.check_channel(db, "wayback")
    assert v.status == "unknown"


def test_check_channel_filters_to_correct_channel():
    """A district with multiple channels' runs — we only look at the channel
    we asked about."""
    db = _fake_db_with_runs({
        "Eagle County Schools RE-50J": {"wayback": 0, "direct": 10},
        "Lewis-Palmer SD 38": {"wayback": 0, "direct": 8},
    })
    v = ca.check_channel(db, "wayback")
    assert v.status == "broken"
    # The direct channel runs shouldn't influence the wayback verdict
    assert v.last_seen_candidates == {
        "Eagle County Schools RE-50J": 0,
        "Lewis-Palmer SD 38": 0,
    }


def test_check_channel_handles_db_exception_gracefully():
    """An exception from the DB on one district shouldn't crash the check."""
    db = MagicMock()
    db.get_latest_source_errors.side_effect = Exception("connection refused")
    v = ca.check_channel(db, "wayback")
    # All canaries failed → no data → unknown
    assert v.status == "unknown"


# ── check_all_channels ─────────────────────────────────────────────────────

def test_check_all_channels_returns_one_verdict_per_configured():
    db = _fake_db_with_runs({})
    verdicts = ca.check_all_channels(db)
    # Match the keys in _CHANNEL_CANARIES (test against count, not exact list,
    # so adding canaries doesn't break the test)
    assert len(verdicts) == len(ca._CHANNEL_CANARIES)
    for v in verdicts:
        assert v.channel in ca._CHANNEL_CANARIES


def test_check_all_channels_iteration_order_stable():
    """Verdicts come back in dict-iteration order, which is insertion order
    in Python 3.7+. Locks the contract that admin UI / log output is stable."""
    db = _fake_db_with_runs({})
    keys_v = [v.channel for v in ca.check_all_channels(db)]
    keys_dict = list(ca._CHANNEL_CANARIES.keys())
    assert keys_v == keys_dict


# ── distribution_drop_for_channel ──────────────────────────────────────────

def test_distribution_drop_returns_none_for_zero_current():
    """When current run is 0, canary should fire instead — distribution
    drop returns None to avoid double-alerting."""
    db = MagicMock()
    db.get_artemis_source_stats.return_value = [
        {"scraper": "wayback", "total_candidates": 100, "attempts": 10},
    ]
    assert ca.distribution_drop_for_channel(db, "wayback", current_total=0) is None


def test_distribution_drop_none_when_baseline_too_thin():
    """A baseline avg < minimum_baseline (default 3) is too small to compute
    a meaningful drop ratio."""
    db = MagicMock()
    db.get_artemis_source_stats.return_value = [
        {"scraper": "wayback", "total_candidates": 4, "attempts": 10},
    ]
    # baseline = 0.4 < 3 → None
    drop = ca.distribution_drop_for_channel(db, "wayback", current_total=2)
    assert drop is None


def test_distribution_drop_computes_fractional_drop():
    """Baseline avg 10/run, current 5 → 50% drop = 0.5."""
    db = MagicMock()
    db.get_artemis_source_stats.return_value = [
        {"scraper": "wayback", "total_candidates": 100, "attempts": 10},
    ]
    drop = ca.distribution_drop_for_channel(db, "wayback", current_total=5)
    assert drop is not None
    assert abs(drop - 0.5) < 0.01


def test_distribution_drop_returns_zero_when_at_or_above_baseline():
    """current >= baseline → no drop."""
    db = MagicMock()
    db.get_artemis_source_stats.return_value = [
        {"scraper": "wayback", "total_candidates": 100, "attempts": 10},
    ]
    # current=10 == baseline → 0.0
    assert ca.distribution_drop_for_channel(db, "wayback", current_total=10) == 0.0
    # current=15 > baseline → still clamped to 0.0 (no negative drop)
    assert ca.distribution_drop_for_channel(db, "wayback", current_total=15) == 0.0


def test_distribution_drop_filters_to_channel():
    db = MagicMock()
    db.get_artemis_source_stats.return_value = [
        {"scraper": "ddg",     "total_candidates": 1000, "attempts": 5},  # not us
        {"scraper": "wayback", "total_candidates": 30,   "attempts": 10},
    ]
    # baseline avg for wayback = 3.0, current = 1 → drop = (3-1)/3 = 0.667
    drop = ca.distribution_drop_for_channel(db, "wayback", current_total=1)
    assert drop is not None
    assert 0.6 < drop < 0.7


def test_distribution_drop_handles_no_rows_for_channel():
    db = MagicMock()
    db.get_artemis_source_stats.return_value = [
        {"scraper": "ddg", "total_candidates": 50, "attempts": 5},
    ]
    # No wayback rows → can't compute a baseline → None
    assert ca.distribution_drop_for_channel(db, "wayback", current_total=5) is None


def test_distribution_drop_handles_db_exception():
    db = MagicMock()
    db.get_artemis_source_stats.side_effect = Exception("query timed out")
    assert ca.distribution_drop_for_channel(db, "wayback", current_total=5) is None


# ── CanaryVerdict.to_dict ──────────────────────────────────────────────────

def test_canary_verdict_to_dict_shape():
    v = ca.CanaryVerdict(
        channel="wayback",
        status="ok",
        canary_districts_checked=2,
        canary_districts_zero=0,
        last_seen_candidates={"D1": 5, "D2": 3},
        reason="2/2 canaries returned ≥1 candidate",
    )
    d = v.to_dict()
    assert d["channel"] == "wayback"
    assert d["status"] == "ok"
    assert d["checked"] == 2
    assert d["zero"] == 0
    assert d["last_seen"] == {"D1": 5, "D2": 3}
    assert "reason" in d
