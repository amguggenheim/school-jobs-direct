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


def test_backoff_duration_is_30_minutes():
    """Lock down the 30-minute window — operator-facing contract."""
    assert wayback._BATCH_BACKOFF_DURATION_S == 1800
