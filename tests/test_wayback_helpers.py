"""Pure-helper tests for `artemis.scrapers.wayback`.

Mocks `requests.get` so we never hit the live Wayback CDX API.
"""
from __future__ import annotations

import json
import time
from unittest.mock import MagicMock, patch

import pytest

from artemis.scrapers import wayback as wb


# ── isolation ──────────────────────────────────────────────────────────────
# Wayback's batch-level backoff state lives in a module-global plus a JSON
# file at `${VAULT_ROOT}/wayback_backoff.json`. Tests that trigger 403/503
# (e.g. test_cdx_fetch_503_returns_empty_after_retries) persist a cooldown
# to disk, which then leaks into later tests and short-circuits CDX calls
# with "batch backoff active". Reset both before every test.
@pytest.fixture(autouse=True)
def _reset_wayback_backoff(tmp_path, monkeypatch):
    monkeypatch.setattr(wb, "VAULT_ROOT", tmp_path)
    wb._BATCH_BACKOFF_UNTIL = 0.0
    wb._BURST_RECENT_429S.clear()
    yield
    wb._BATCH_BACKOFF_UNTIL = 0.0
    wb._BURST_RECENT_429S.clear()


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
    """When target_year=2019, the CDX window covers ±1 calendar year:
    from=2018-01-01, to=2020-12-31. (Per 2026-05-02 patch: window narrowed
    from 24-month overlap to 12-month for politer CDX queries on heavy
    domains; urlkey filter added separately.)"""
    captured = {}

    def _fake_get(url, params=None, **kwargs):
        captured.update(params)
        return _mock_cdx_resp(200, body=[["timestamp"]])

    with patch("artemis.scrapers.wayback.requests.get", side_effect=_fake_get):
        wb._cdx_fetch("x.com", target_year=2019)
    assert captured["from"] == "20180101"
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


# ── Per-year cache key isolation ──────────────────────────────────────────
# Per-year and full-range caches must not clobber each other; multi-year
# scouts must not see a stale full-range result.

def test_cdx_cache_path_year_isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(wb, "VAULT_ROOT", tmp_path)
    full = wb._cdx_cache_path("x.com")
    yr20 = wb._cdx_cache_path("x.com", target_year=2020)
    yr21 = wb._cdx_cache_path("x.com", target_year=2021)
    assert full != yr20 != yr21
    assert "2020" in yr20.name
    assert "2021" in yr21.name


def test_save_load_cdx_cache_per_year_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(wb, "VAULT_ROOT", tmp_path)
    wb._save_cdx_cache("x.com", [["full"]], target_year=None)
    wb._save_cdx_cache("x.com", [["yr2020"]], target_year=2020)
    wb._save_cdx_cache("x.com", [["yr2021"]], target_year=2021)
    assert wb._load_cdx_cache("x.com") == [["full"]]
    assert wb._load_cdx_cache("x.com", target_year=2020) == [["yr2020"]]
    assert wb._load_cdx_cache("x.com", target_year=2021) == [["yr2021"]]


# ── discover() target_year ────────────────────────────────────────────────

def test_discover_target_year_uses_year_cache(tmp_path, monkeypatch):
    """discover(target_year=2020) reads from the 2020 cache, not the full-range one."""
    monkeypatch.setattr(wb, "VAULT_ROOT", tmp_path)
    wb._save_cdx_cache("x.com", [
        ["20240101", "https://x.com/full_range_only.pdf", "df"],
    ], target_year=None)
    wb._save_cdx_cache("x.com", [
        ["20200801", "https://x.com/teacher_salary_2020.pdf", "d20"],
    ], target_year=2020)

    with patch("artemis.scrapers.wayback.requests.get") as mock_get:
        cands = wb.discover("DistA", "x.com", target_year=2020)
    mock_get.assert_not_called()
    assert len(cands) == 1
    assert cands[0]["target_year"] == 2020
    assert "teacher_salary_2020" in cands[0]["url"]


def test_discover_target_year_param_passed_to_cdx_fetch(tmp_path, monkeypatch):
    """When cache miss, _cdx_fetch must receive target_year so the CDX window
    narrows to that school year."""
    monkeypatch.setattr(wb, "VAULT_ROOT", tmp_path)
    captured: dict = {}

    def _fake_fetch(domain, resume_key=None, target_year=None):
        captured["target_year"] = target_year
        return []  # empty body → loop breaks

    with patch("artemis.scrapers.wayback._cdx_fetch", side_effect=_fake_fetch):
        wb.discover("DistA", "x.com", target_year=2020)
    assert captured["target_year"] == 2020


def test_discover_no_target_year_omits_target_year_field(tmp_path, monkeypatch):
    """Backwards compat: full-range scouts don't tag candidates with target_year."""
    monkeypatch.setattr(wb, "VAULT_ROOT", tmp_path)
    wb._save_cdx_cache("x.com", [
        ["20240101", "https://x.com/teacher_salary.pdf", "d1"],
    ])
    cands = wb.discover("DistA", "x.com")
    assert "target_year" not in cands[0]


# ── discover_per_year() ───────────────────────────────────────────────────

def test_discover_per_year_returns_empty_for_blank_domain():
    assert wb.discover_per_year("DistA", "", [2020, 2021]) == []


def test_discover_per_year_returns_empty_for_no_years():
    assert wb.discover_per_year("DistA", "x.com", []) == []


def test_discover_per_year_iterates_each_year(tmp_path, monkeypatch):
    """Each year gets its own CDX cache lookup; merged result is per-year-tagged."""
    monkeypatch.setattr(wb, "VAULT_ROOT", tmp_path)
    wb._save_cdx_cache("x.com", [
        ["20200801", "https://x.com/teacher_salary_2020.pdf", "a"],
    ], target_year=2020)
    wb._save_cdx_cache("x.com", [
        ["20210801", "https://x.com/teacher_salary_2021.pdf", "b"],
    ], target_year=2021)

    cands = wb.discover_per_year("DistA", "x.com", [2020, 2021])
    by_year = {c["target_year"]: c for c in cands}
    assert set(by_year) == {2020, 2021}
    assert "2020" in by_year[2020]["url"]
    assert "2021" in by_year[2021]["url"]


def test_discover_per_year_dedupes_across_years_per_url(tmp_path, monkeypatch):
    """Same original URL appearing in two years' results yields two candidates
    (one tagged per year), not one — the per-year search is the whole point.
    Only intra-year duplicate URLs are collapsed."""
    monkeypatch.setattr(wb, "VAULT_ROOT", tmp_path)
    # Same archived URL pulled from both year buckets (Wayback can return the
    # same canonical URL in adjacent years' windows)
    wb._save_cdx_cache("x.com", [
        ["20200801", "https://x.com/master_agreement.pdf", "h1"],
    ], target_year=2020)
    wb._save_cdx_cache("x.com", [
        ["20210801", "https://x.com/master_agreement.pdf", "h2"],
    ], target_year=2021)

    cands = wb.discover_per_year("DistA", "x.com", [2020, 2021])
    target_years = sorted(c["target_year"] for c in cands)
    assert target_years == [2020, 2021]


def test_discover_per_year_collapses_intra_year_duplicates(tmp_path, monkeypatch):
    """If two snapshots within the same year point to the same original URL
    (different timestamps but same path), only one is kept."""
    monkeypatch.setattr(wb, "VAULT_ROOT", tmp_path)
    wb._save_cdx_cache("x.com", [
        ["20200801", "https://x.com/teacher_salary.pdf", "h1"],
        ["20201215", "https://x.com/teacher_salary.pdf", "h2"],  # same URL, later snapshot
    ], target_year=2020)

    cands = wb.discover_per_year("DistA", "x.com", [2020])
    assert len(cands) == 1


def test_discover_per_year_skips_invalid_years(tmp_path, monkeypatch):
    """Non-int years log + skip rather than crash the whole call."""
    monkeypatch.setattr(wb, "VAULT_ROOT", tmp_path)
    wb._save_cdx_cache("x.com", [
        ["20200801", "https://x.com/teacher_salary.pdf", "d"],
    ], target_year=2020)

    cands = wb.discover_per_year("DistA", "x.com", [2020, "garbage", None])
    # Only the valid 2020 query produced anything
    assert len(cands) == 1
    assert cands[0]["target_year"] == 2020


# ── Backoff persistence + cooldown tiers ──────────────────────────────────
# Wayback throttling protection: 403 IP-block engages a 4h cooldown, the
# state persists to disk so a process restart honors it, and 3+ 429s in a
# 5-min sliding window also engages the batch cooldown.

def test_set_batch_backoff_uses_403_cooldown_duration(tmp_path, monkeypatch):
    """403 IP-block must engage a longer (4-hour) cooldown — pestering
    during that window only deepens the block."""
    import artemis.config as _cfg
    monkeypatch.setattr(_cfg, "VAULT_ROOT", tmp_path)
    wb._reset_batch_backoff_for_tests()
    t0 = time.time()
    wb._set_batch_backoff("403 IP block")
    until = wb._batch_backoff_until()
    # 4 hours = 14400s; allow generous slop on each side
    assert until - t0 > 4 * 3600 - 60
    assert until - t0 < 4 * 3600 + 60


def test_set_batch_backoff_uses_default_for_unknown_reason(tmp_path, monkeypatch):
    import artemis.config as _cfg
    monkeypatch.setattr(_cfg, "VAULT_ROOT", tmp_path)
    wb._reset_batch_backoff_for_tests()
    t0 = time.time()
    wb._set_batch_backoff("something we didn't classify")
    until = wb._batch_backoff_until()
    # Default 30 min ± slop
    assert 1740 < (until - t0) < 1860


def test_backoff_persists_across_module_state(tmp_path, monkeypatch):
    """When backoff is engaged, the state must round-trip via disk so a
    subsequent process / fresh in-memory state still honors the cooldown."""
    import artemis.config as _cfg
    monkeypatch.setattr(_cfg, "VAULT_ROOT", tmp_path)
    wb._reset_batch_backoff_for_tests()
    wb._set_batch_backoff("403 IP block")
    persisted_until, persisted_reason = wb._load_persisted_backoff()
    assert persisted_reason == "403 IP block"
    assert persisted_until > time.time() + 3 * 3600  # at least 3h in the future

    # Wipe in-memory state — simulates a process restart
    with wb._BATCH_BACKOFF_LOCK:
        wb._BATCH_BACKOFF_UNTIL = 0.0
    # _batch_backoff_active() must read disk and refuse to lift the cooldown
    assert wb._batch_backoff_active() is True


def test_backoff_active_picks_max_of_memory_and_disk(tmp_path, monkeypatch):
    """If disk says we're under a longer cooldown than memory, disk wins.
    Protects against a peer process flagging the IP after we started."""
    import artemis.config as _cfg
    monkeypatch.setattr(_cfg, "VAULT_ROOT", tmp_path)
    wb._reset_batch_backoff_for_tests()
    # Memory: short cooldown; disk: much longer
    with wb._BATCH_BACKOFF_LOCK:
        wb._BATCH_BACKOFF_UNTIL = time.time() + 60
    long_future = time.time() + 4 * 3600
    wb._persist_backoff(long_future, "403 IP block")
    assert wb._batch_backoff_active() is True
    # The in-memory value should now reflect the disk value
    assert wb._batch_backoff_until() >= long_future - 5


def test_429_burst_detection_threshold(tmp_path, monkeypatch):
    """Three 429s within the burst window should trip the threshold."""
    import artemis.config as _cfg
    monkeypatch.setattr(_cfg, "VAULT_ROOT", tmp_path)
    wb._reset_batch_backoff_for_tests()
    assert wb._record_429_for_burst_detection() is False  # 1st
    assert wb._record_429_for_burst_detection() is False  # 2nd
    assert wb._record_429_for_burst_detection() is True   # 3rd → trip


def test_429_burst_window_drops_old_entries(tmp_path, monkeypatch):
    """Entries older than the window shouldn't count toward the threshold."""
    import artemis.config as _cfg
    monkeypatch.setattr(_cfg, "VAULT_ROOT", tmp_path)
    wb._reset_batch_backoff_for_tests()
    # Seed with 2 stale entries (well outside the 5-min window)
    stale = time.time() - 600
    with wb._BURST_LOCK:
        wb._BURST_RECENT_429S.extend([stale, stale])
    # Two fresh records — the stale ones should drop, leaving us at 2
    # (below threshold of 3)
    assert wb._record_429_for_burst_detection() is False
    assert wb._record_429_for_burst_detection() is False


def test_cdx_fetch_429_burst_engages_batch_backoff(tmp_path, monkeypatch):
    """Three consecutive 429 responses must engage batch backoff and the
    fetch must short-circuit to []."""
    import artemis.config as _cfg
    monkeypatch.setattr(_cfg, "VAULT_ROOT", tmp_path)
    wb._reset_batch_backoff_for_tests()
    with (
        patch("artemis.scrapers.wayback.requests.get",
              return_value=_mock_cdx_resp(429)),
        patch("artemis.scrapers.wayback.time.sleep"),
    ):
        result = wb._cdx_fetch("burst.com")
    assert result == []
    assert wb._batch_backoff_active() is True
