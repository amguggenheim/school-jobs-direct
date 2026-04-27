"""Pure-helper tests for `artemis.scrapers.wayback`.

Mocks `requests.get` so we never hit the live Wayback CDX API.
"""
from __future__ import annotations

import json
import time
from unittest.mock import MagicMock, patch

import pytest

from artemis.scrapers import wayback as wb


# ── _safe_json ─────────────────────────────────────────────────────────────

def test_safe_json_rejects_html_response():
    resp = MagicMock()
    resp.headers = {"Content-Type": "text/html; charset=utf-8"}
    resp.url = "https://web.archive.org/cdx"
    with pytest.raises(ValueError, match="text/html"):
        wb._safe_json(resp)


def test_safe_json_returns_parsed_json():
    resp = MagicMock()
    resp.headers = {"Content-Type": "application/json"}
    resp.json.return_value = [{"a": 1}]
    assert wb._safe_json(resp) == [{"a": 1}]


# ── _cdx_cache_path ────────────────────────────────────────────────────────

def test_cdx_cache_path_sanitizes_domain(tmp_path, monkeypatch):
    monkeypatch.setattr(wb, "VAULT_ROOT", tmp_path)
    p = wb._cdx_cache_path("foo.bar/baz?x")
    assert p.parent.name == "cdx_cache"
    # special chars should be replaced
    assert "?" not in p.name
    assert "/" not in p.name


# ── _load_cdx_cache / _save_cdx_cache ──────────────────────────────────────

def test_save_and_load_cdx_cache_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(wb, "VAULT_ROOT", tmp_path)
    rows = [["20200101000000", "https://x.example/foo.pdf", "abc"]]
    wb._save_cdx_cache("x.example", rows)
    loaded = wb._load_cdx_cache("x.example")
    assert loaded == rows


def test_load_cdx_cache_returns_none_when_absent(tmp_path, monkeypatch):
    monkeypatch.setattr(wb, "VAULT_ROOT", tmp_path)
    assert wb._load_cdx_cache("never-existed.com") is None


def test_load_cdx_cache_returns_none_when_stale(tmp_path, monkeypatch):
    monkeypatch.setattr(wb, "VAULT_ROOT", tmp_path)
    monkeypatch.setattr(wb, "_CDX_CACHE_TTL_S", 1)
    wb._save_cdx_cache("x.example", [])
    p = wb._cdx_cache_path("x.example")
    # Backdate file mtime
    old = time.time() - 10
    import os
    os.utime(p, (old, old))
    assert wb._load_cdx_cache("x.example") is None


def test_load_cdx_cache_returns_none_on_corrupt_json(tmp_path, monkeypatch):
    monkeypatch.setattr(wb, "VAULT_ROOT", tmp_path)
    p = wb._cdx_cache_path("x.example")
    p.write_text("not valid json", encoding="utf-8")
    assert wb._load_cdx_cache("x.example") is None


def test_save_cdx_cache_swallows_io_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(wb, "VAULT_ROOT", tmp_path)
    # Make the parent path point to something we can't write — use unwritable dir.
    # Instead patch write_text to raise.
    with patch.object(wb.Path, "write_text", side_effect=OSError("disk full")):
        # Should NOT raise
        wb._save_cdx_cache("x.example", [["row"]])


# ── score_url (delegates to scorer) ────────────────────────────────────────

def test_score_url_returns_int():
    s = wb.score_url("https://example.com/teacher_salary_2025.pdf", "2025")
    assert isinstance(s, int)
    # Should be positive for an obviously matching URL
    assert s > 0


def test_score_url_kill_switch_returns_negative_or_zero():
    """The unified scorer applies kill words like 'classified'."""
    s = wb.score_url("https://example.com/classified_personnel.pdf", "2025")
    assert s <= 0


# ── _cdx_fetch ─────────────────────────────────────────────────────────────

def _mock_cdx_resp(status, content_type="application/json", body=None):
    resp = MagicMock()
    resp.status_code = status
    resp.headers = {"Content-Type": content_type}
    resp.url = "https://web.archive.org/cdx"
    resp.json.return_value = body or []
    resp.raise_for_status = MagicMock()
    if status >= 400 and status not in (403, 429, 503):
        resp.raise_for_status.side_effect = Exception("HTTP %d" % status)
    return resp


def test_cdx_fetch_returns_rows_on_200():
    rows = [["timestamp", "original", "digest"], ["20200101", "https://x.com/foo.pdf", "abc"]]
    with patch("artemis.scrapers.wayback.requests.get",
               return_value=_mock_cdx_resp(200, body=rows)):
        result = wb._cdx_fetch("x.com")
    assert result == rows


def test_cdx_fetch_returns_empty_on_403():
    with patch("artemis.scrapers.wayback.requests.get",
               return_value=_mock_cdx_resp(403)):
        assert wb._cdx_fetch("blocked.com") == []


def test_cdx_fetch_target_year_narrows_window():
    """When target_year=2019, params['from'] should be 20190101 and 'to' 20201231."""
    captured = {}

    def _fake_get(url, params=None, **kwargs):
        captured.update(params)
        return _mock_cdx_resp(200, body=[["timestamp"]])

    with patch("artemis.scrapers.wayback.requests.get", side_effect=_fake_get):
        wb._cdx_fetch("x.com", target_year=2019)
    assert captured["from"] == "20190101"
    assert captured["to"] == "20201231"


def test_cdx_fetch_503_returns_empty_after_retries():
    with (
        patch("artemis.scrapers.wayback.requests.get",
              return_value=_mock_cdx_resp(503)),
        patch("artemis.scrapers.wayback.time.sleep"),
    ):
        result = wb._cdx_fetch("overloaded.com")
    assert result == []


def test_cdx_fetch_429_then_success():
    """First call 429, second call 200."""
    responses = iter([_mock_cdx_resp(429), _mock_cdx_resp(200, body=[["ok"]])])
    with (
        patch("artemis.scrapers.wayback.requests.get",
              side_effect=lambda *a, **k: next(responses)),
        patch("artemis.scrapers.wayback.time.sleep"),
    ):
        result = wb._cdx_fetch("ratelimited.com")
    assert result == [["ok"]]


# ── discover ───────────────────────────────────────────────────────────────

def test_discover_returns_empty_for_blank_domain():
    assert wb.discover("DistA", "") == []


def test_discover_uses_cache_when_present(tmp_path, monkeypatch):
    monkeypatch.setattr(wb, "VAULT_ROOT", tmp_path)
    cached = [
        ["20240101000000", "https://x.com/teacher_salary.pdf", "d1"],
        ["20230101000000", "https://x.com/cba_2023.pdf", "d2"],
    ]
    wb._save_cdx_cache("x.com", cached)

    # If cache is used, requests.get should NOT be called.
    with patch("artemis.scrapers.wayback.requests.get") as mock_get:
        candidates = wb.discover("DistA", "x.com")
    mock_get.assert_not_called()
    assert len(candidates) >= 1
    # Each candidate must reference the wayback archive URL
    for c in candidates:
        assert c["source"] == "wayback"
        assert "web.archive.org/web/" in c["url"]
        assert c["year"] in ("2024", "2023")


def test_discover_skips_short_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(wb, "VAULT_ROOT", tmp_path)
    bad_cached = [
        ["row-with-only-1-field"],
        ["20240101", "https://x.com/teacher.pdf", "d1"],  # valid
    ]
    wb._save_cdx_cache("x.com", bad_cached)
    candidates = wb.discover("DistA", "x.com")
    # Only the valid row should produce a candidate
    assert len(candidates) == 1


def test_discover_sorts_by_score_descending(tmp_path, monkeypatch):
    monkeypatch.setattr(wb, "VAULT_ROOT", tmp_path)
    cached = [
        ["20240101", "https://x.com/random_doc.pdf", "d1"],            # low score
        ["20240202", "https://x.com/teacher_salary_2024.pdf", "d2"],   # high
        ["20240303", "https://x.com/cba_2024.pdf", "d3"],              # mid/high
    ]
    wb._save_cdx_cache("x.com", cached)
    candidates = wb.discover("DistA", "x.com")
    scores = [c["score"] for c in candidates]
    assert scores == sorted(scores, reverse=True)
