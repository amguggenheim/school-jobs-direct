"""Additive smoke checks for Wayback batch-backoff API surface.

Comprehensive behavioral tests live in test_artemis_wayback_batch_backoff.py.
This file just locks down the public/module-level API contract so future
refactors of wayback.py can't silently rename or drop these helpers.
"""
from __future__ import annotations

from artemis.scrapers import wayback


def test_module_exports_was_backed_off():
    assert callable(getattr(wayback, "was_backed_off", None))


def test_module_exports_reset_helper():
    assert callable(getattr(wayback, "_reset_batch_backoff_for_tests", None))


def test_module_exports_set_backoff():
    assert callable(getattr(wayback, "_set_batch_backoff", None))


def test_backoff_default_state_is_clear():
    wayback._reset_batch_backoff_for_tests()
    assert wayback.was_backed_off() is False


def test_backoff_can_be_engaged_and_reset():
    wayback._set_batch_backoff("smoke test")
    assert wayback.was_backed_off() is True
    wayback._reset_batch_backoff_for_tests()
    assert wayback.was_backed_off() is False


def test_backoff_default_duration_is_30_minutes():
    """Lock down the default cooldown for unknown reasons — operator-facing
    contract. Specific reasons (403 IP block, 429 burst, etc.) have their
    own durations in _COOLDOWN_BY_REASON; this is the fallback."""
    assert wayback._COOLDOWN_DEFAULT_S == 1800


def test_403_ip_block_cooldown_is_4_hours():
    """403 means Wayback's edge has flagged the IP — a long cooldown is
    correct, since pestering during that window only deepens the block."""
    assert wayback._COOLDOWN_BY_REASON["403 IP block"] == 4 * 3600


def test_429_burst_and_503_use_short_cooldown():
    """Soft signals — 30 min is plenty before a retry."""
    assert wayback._COOLDOWN_BY_REASON["429 burst"] == 1800
    assert wayback._COOLDOWN_BY_REASON["persistent 503"] == 1800
