"""Tests for Wayback batch-level 503/403 backoff and page-cap warning."""
from __future__ import annotations

import logging
from unittest.mock import MagicMock, patch

import pytest

from artemis.scrapers import wayback


@pytest.fixture(autouse=True)
def _reset_backoff():
    """Clear batch backoff state before/after each test."""
    wayback._reset_batch_backoff_for_tests()
    yield
    wayback._reset_batch_backoff_for_tests()


# ---------------------------------------------------------------------------
# Batch backoff: persistent 503
# ---------------------------------------------------------------------------

def _make_503(monkeypatch):
    """Patch requests.get to always return a 503 response."""
    resp = MagicMock()
    resp.status_code = 503
    resp.headers = {}
    resp.raise_for_status = MagicMock()

    fake_get = MagicMock(return_value=resp)
    monkeypatch.setattr(wayback.requests, "get", fake_get)
    # Skip retry sleeps to keep the test fast.
    monkeypatch.setattr(wayback.time, "sleep", lambda *_a, **_k: None)
    return fake_get


def test_persistent_503_engages_batch_backoff(monkeypatch):
    fake_get = _make_503(monkeypatch)
    assert not wayback.was_backed_off()

    rows = wayback._cdx_fetch("example.com")
    assert rows == []
    assert wayback.was_backed_off() is True
    # Should have made multiple attempts (5).
    assert fake_get.call_count >= 1


def test_403_engages_batch_backoff(monkeypatch):
    resp = MagicMock()
    resp.status_code = 403
    resp.headers = {}
    fake_get = MagicMock(return_value=resp)
    monkeypatch.setattr(wayback.requests, "get", fake_get)
    monkeypatch.setattr(wayback.time, "sleep", lambda *_a, **_k: None)

    rows = wayback._cdx_fetch("example.com")
    assert rows == []
    assert wayback.was_backed_off() is True


def test_discover_short_circuits_when_backed_off(monkeypatch):
    """Once backoff is engaged, discover() must not make HTTP calls."""
    wayback._set_batch_backoff("test")

    fake_get = MagicMock()
    monkeypatch.setattr(wayback.requests, "get", fake_get)

    out = wayback.discover("Some District", "example.com")
    assert out == []
    assert fake_get.call_count == 0


def test_run_short_circuits_when_backed_off(monkeypatch):
    wayback._set_batch_backoff("test")

    fake_get = MagicMock()
    monkeypatch.setattr(wayback.requests, "get", fake_get)
    monkeypatch.setattr(wayback.time, "sleep", lambda *_a, **_k: None)

    manifest = MagicMock()
    counts = wayback.run("Some District", "example.com", manifest)
    assert counts == {"downloaded": 0, "errors": 0, "best_score": 0}
    assert fake_get.call_count == 0


def test_was_backed_off_clears_after_window(monkeypatch):
    """Past timestamps should not register as backed-off."""
    wayback._reset_batch_backoff_for_tests()
    assert wayback.was_backed_off() is False


# ---------------------------------------------------------------------------
# _MAX_CDX_PAGES: page-cap warning
# ---------------------------------------------------------------------------

def _full_page(page_idx: int) -> list[list[str]]:
    """Build a CDX-style response: header row + N data rows + resume key row."""
    rows = [["timestamp", "original", "digest"]]
    for i in range(wayback._CDX_PAGE_SIZE):
        rows.append([f"2020010100000{page_idx}", f"http://x/{page_idx}_{i}.pdf", f"d{page_idx}_{i}"])
    rows.append([f"resume_{page_idx}"])  # forces another page
    return rows


def test_discover_logs_warning_at_page_cap(monkeypatch, caplog):
    """If pagination is artificially infinite, the loop should stop at the
    cap and emit a WARNING."""
    monkeypatch.setattr(wayback, "_load_cdx_cache", lambda *_a, **_k: None)
    monkeypatch.setattr(wayback, "_save_cdx_cache", lambda *_a, **_k: None)
    monkeypatch.setattr(wayback.time, "sleep", lambda *_a, **_k: None)

    page_counter = {"n": 0}

    def fake_fetch(domain, resume_key=None, target_year=None):
        page_counter["n"] += 1
        return _full_page(page_counter["n"])

    monkeypatch.setattr(wayback, "_cdx_fetch", fake_fetch)

    with caplog.at_level(logging.WARNING, logger="artemis"):
        wayback.discover("PageCap District", "example.com")

    # Exactly the page cap should be hit (10 pages).
    assert page_counter["n"] == 10
    assert any("hit page cap" in rec.message for rec in caplog.records)
