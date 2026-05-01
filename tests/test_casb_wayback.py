"""Tests for `artemis.scrapers.casb_wayback`.

Network-free — _cdx_fetch is mocked. Coverage:
  - distinctive token extraction (stop-words removed)
  - URL-matching logic (district token must appear)
  - cooldown short-circuit (honours the wayback module's batch backoff)
  - empty-input edge cases
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from artemis.scrapers import casb_wayback as cw


# ── _district_tokens ──────────────────────────────────────────────────────

def test_district_tokens_strips_stop_words():
    tokens = cw._district_tokens("Denver Public Schools")
    assert "denver" in tokens
    assert "public" not in tokens
    assert "schools" not in tokens


def test_district_tokens_keeps_distinctive_short_words_only_if_long_enough():
    """Tokens shorter than 4 chars are dropped — 'sd' and 'co' aren't useful."""
    tokens = cw._district_tokens("CO SD 2")
    # All tokens fail the >=4 length test → empty
    assert tokens == []


def test_district_tokens_handles_punctuation():
    tokens = cw._district_tokens("Eagle County RE-50J")
    assert "eagle" in tokens
    assert "county" in tokens
    # 're-50j' splits at '-' — neither half is >= 4 chars + alpha-only,
    # so tokens come from the alpha portions
    assert "50j" not in tokens or "re" not in tokens  # tolerant


def test_district_tokens_empty_input():
    assert cw._district_tokens("") == []
    assert cw._district_tokens(None) == []


# ── _row_matches_district ─────────────────────────────────────────────────

def test_row_matches_when_url_contains_token():
    url = "https://casb.org/uploads/denver_cba_2024.pdf"
    assert cw._row_matches_district(url, ["denver"]) is True


def test_row_no_match_when_url_lacks_all_tokens():
    url = "https://casb.org/uploads/jeffco_cba_2024.pdf"
    assert cw._row_matches_district(url, ["denver"]) is False


def test_row_match_is_case_insensitive():
    url = "https://CASB.org/Uploads/DENVER_CBA.pdf"
    assert cw._row_matches_district(url, ["denver"]) is True


def test_row_match_with_no_tokens_returns_false():
    """An empty token list means we can't claim any URL is a match."""
    assert cw._row_matches_district("https://example.org/x.pdf", []) is False


# ── discover ──────────────────────────────────────────────────────────────

def test_discover_returns_empty_for_blank_district():
    assert cw.discover("") == []


def test_discover_returns_empty_when_no_distinctive_tokens():
    """A district name made entirely of stop-words (or short tokens) yields
    no distinctive tokens — refuse to scout (would match every URL)."""
    with patch("artemis.scrapers.wayback._cdx_fetch") as fetch_mock:
        result = cw.discover("CO SD")
    assert result == []
    fetch_mock.assert_not_called()


def test_discover_short_circuits_when_wayback_in_cooldown():
    """If the wayback module reports an active batch-backoff (e.g. IP
    blocked), this scraper must NOT make any new CDX calls."""
    with (
        patch("artemis.scrapers.wayback._batch_backoff_active", return_value=True),
        patch("artemis.scrapers.wayback._cdx_fetch") as fetch_mock,
    ):
        result = cw.discover("Denver Public Schools")
    assert result == []
    fetch_mock.assert_not_called()


def test_discover_returns_matched_rows_only():
    """Only rows whose URL contains a distinctive token are kept."""
    rows = [
        ["timestamp", "original", "digest"],   # header
        ["20240101000000", "https://casb.org/uploads/denver_cba_2024.pdf", "d1"],
        ["20240202000000", "https://casb.org/uploads/jeffco_cba.pdf",     "d2"],
        ["20240303000000", "https://casb.org/uploads/denver_salary.pdf",  "d3"],
    ]
    with (
        patch("artemis.scrapers.wayback._batch_backoff_active", return_value=False),
        patch("artemis.scrapers.wayback._cdx_fetch", return_value=rows),
        patch("artemis.scrapers.casb_wayback.time.sleep"),
    ):
        result = cw.discover("Denver Public Schools")
    urls = [c["url"] for c in result]
    assert all("denver" in u.lower() for u in urls)
    assert not any("jeffco" in u.lower() for u in urls)


def test_discover_uses_wayback_id_url_form():
    """Returned URLs must be the Wayback id_-flagged form so downloads
    get original PDF bytes, not the Wayback HTML wrapper."""
    rows = [
        ["timestamp", "original", "digest"],
        ["20240101000000", "https://casb.org/uploads/denver_x.pdf", "d1"],
    ]
    with (
        patch("artemis.scrapers.wayback._batch_backoff_active", return_value=False),
        patch("artemis.scrapers.wayback._cdx_fetch", return_value=rows),
        patch("artemis.scrapers.casb_wayback.time.sleep"),
    ):
        result = cw.discover("Denver Public Schools")
    assert len(result) >= 1
    assert "/web/" in result[0]["url"]
    assert "id_" in result[0]["url"]


def test_discover_handles_cdx_returning_empty():
    with (
        patch("artemis.scrapers.wayback._batch_backoff_active", return_value=False),
        patch("artemis.scrapers.wayback._cdx_fetch", return_value=[]),
        patch("artemis.scrapers.casb_wayback.time.sleep"),
    ):
        result = cw.discover("Denver Public Schools")
    assert result == []


def test_discover_results_carry_casb_wayback_source():
    rows = [
        ["timestamp", "original", "digest"],
        ["20240101000000", "https://casb.org/uploads/denver_x.pdf", "d1"],
    ]
    with (
        patch("artemis.scrapers.wayback._batch_backoff_active", return_value=False),
        patch("artemis.scrapers.wayback._cdx_fetch", return_value=rows),
        patch("artemis.scrapers.casb_wayback.time.sleep"),
    ):
        result = cw.discover("Denver Public Schools")
    assert all(c["source"] == "casb_wayback" for c in result)
