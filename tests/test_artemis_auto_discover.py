"""Tests for `--auto-discover` in `artemis.main`.

Covers:
- `discover_district()` (the underlying call) returns a dict with the
  expected schema when its network calls are mocked.
- `_append_district_to_csv` writes a valid 10-column row given a fake
  DiscoveryResult dict.
- `_csv_has_district` is case-insensitive (existing district → no-op).
- `_auto_discover_district` returns None for confidence in (low, none)
  and does NOT mutate the CSV.
- `_auto_discover_district` writes the new row when confidence is high.
- Network failure inside discovery → confidence=none → no write.
"""
from __future__ import annotations

import csv
from pathlib import Path
from unittest.mock import patch

import pytest

from artemis import main as am


# ---------------------------------------------------------------------------
# Fixtures: a temp CSV path with the same header as the real registry
# ---------------------------------------------------------------------------

CSV_HEADER = [
    "district", "domain", "boarddocs_url", "diligent_url", "boardbook_url",
    "website_url", "portal_type", "county", "coli_index", "hr_salary_url",
]


@pytest.fixture
def temp_districts_csv(tmp_path, monkeypatch):
    """Drop a fake colorado_districts.csv with two known rows; redirect
    `cfg.DISTRICTS_CSV` at it for the duration of the test."""
    csv_path = tmp_path / "colorado_districts.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CSV_HEADER)
        w.writeheader()
        w.writerow({
            "district": "Denver Public Schools", "domain": "dpsk12.org",
            "boarddocs_url": "", "diligent_url": "https://dpsk12.community.highbond.com",
            "boardbook_url": "", "website_url": "https://www.dpsk12.org",
            "portal_type": "diligent", "county": "Denver", "coli_index": "100",
            "hr_salary_url": "",
        })
        w.writerow({
            "district": "Aurora Public Schools", "domain": "aurorak12.org",
            "boarddocs_url": "https://go.boarddocs.com/co/aurora/Board.nsf/Public",
            "diligent_url": "", "boardbook_url": "",
            "website_url": "https://www.aurorak12.org",
            "portal_type": "boarddocs", "county": "Arapahoe", "coli_index": "98",
            "hr_salary_url": "",
        })

    monkeypatch.setattr(am.cfg, "DISTRICTS_CSV", csv_path)
    return csv_path


# ---------------------------------------------------------------------------
# discover_district() — structure check (mock the network)
# ---------------------------------------------------------------------------

def test_discover_returns_expected_dict_schema():
    """discover_district() must return a dict containing every key
    auto-discover relies on, with `confidence` in the documented set."""
    from scripts.discover_district import discover_district, CSV_HEADER as DD_HEADER

    # Mock the underlying steps so no network is touched.
    with patch("scripts.discover_district.find_website",
               return_value=("example.org", "https://www.example.org/")), \
         patch("scripts.discover_district.detect_portal_in_html",
               return_value=("diligent", "https://example.community.highbond.com")), \
         patch("scripts.discover_district.probe_boarddocs", return_value=""), \
         patch("scripts.discover_district.find_salary_page",
               return_value="https://www.example.org/salary"), \
         patch("scripts.discover_district.find_cba_page",
               return_value="https://www.example.org/cba"), \
         patch("scripts.discover_district._Cache.get",
               return_value=(200, "https://www.example.org/", "<html></html>")):
        result = discover_district("Example District")

    # Keys we care about for the auto-discover wiring
    for key in (
        "district", "domain", "website_url", "boarddocs_url", "diligent_url",
        "boardbook_url", "portal_type", "hr_salary_url", "cba_url", "confidence",
    ):
        assert key in result, f"discover_district missing key {key!r}"

    assert result["confidence"] in ("high", "medium", "low", "none")
    assert result["district"] == "Example District"
    # And the documented header column list still includes our new fields
    assert "cba_url" in DD_HEADER
    assert "confidence" in DD_HEADER


# ---------------------------------------------------------------------------
# _append_district_to_csv — produces a valid CSV row
# ---------------------------------------------------------------------------

def test_append_district_to_csv_writes_valid_row(temp_districts_csv):
    discovered = {
        "district": "Test District",
        "domain": "test.org",
        "boarddocs_url": "",
        "diligent_url": "",
        "boardbook_url": "https://meetings.boardbook.org/Public/Organization/9999",
        "website_url": "https://www.test.org",
        "portal_type": "boardbook",
        "county": "",
        "coli_index": "100",
        "hr_salary_url": "https://www.test.org/salary",
        # Extras that aren't in the CSV header — must not break
        "cba_url": "https://www.test.org/cba",
        "confidence": "high",
    }

    row = am._append_district_to_csv(discovered)

    # Re-read the CSV and verify the row is there
    with temp_districts_csv.open("r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        rows = list(reader)

    assert len(rows) == 3  # 2 seed rows + 1 appended
    last = rows[-1]
    assert last["district"] == "Test District"
    assert last["domain"] == "test.org"
    assert last["website_url"] == "https://www.test.org"
    assert last["boardbook_url"] == "https://meetings.boardbook.org/Public/Organization/9999"
    assert last["portal_type"] == "boardbook"
    assert last["hr_salary_url"] == "https://www.test.org/salary"
    # Extras silently dropped
    assert "cba_url" not in last  # column doesn't exist in CSV header
    assert row["district"] == "Test District"


# ---------------------------------------------------------------------------
# _csv_has_district — case-insensitive existing-district match
# ---------------------------------------------------------------------------

def test_csv_has_district_case_insensitive(temp_districts_csv):
    assert am._csv_has_district("Denver Public Schools") is True
    assert am._csv_has_district("denver public schools") is True
    assert am._csv_has_district("DENVER PUBLIC SCHOOLS") is True
    assert am._csv_has_district("aurora public schools") is True


def test_csv_has_district_unknown_returns_false(temp_districts_csv):
    assert am._csv_has_district("Mars Colony Unified") is False
    assert am._csv_has_district("") is False


def test_csv_has_district_substring_match_counts_as_existing(temp_districts_csv):
    """The fuzzy matcher considers 'Denver' a substring of 'Denver Public
    Schools', so auto-discover should treat it as already-present."""
    assert am._csv_has_district("Denver") is True


# ---------------------------------------------------------------------------
# _auto_discover_district — high confidence writes; low/none aborts
# ---------------------------------------------------------------------------

def test_auto_discover_high_confidence_writes_row(temp_districts_csv, caplog):
    fake_result = {
        "district": "New District",
        "domain": "newdistrict.org",
        "boarddocs_url": "https://go.boarddocs.com/co/newdist/Board.nsf/Public",
        "diligent_url": "",
        "boardbook_url": "",
        "website_url": "https://www.newdistrict.org",
        "portal_type": "boarddocs",
        "county": "",
        "coli_index": "100",
        "hr_salary_url": "https://www.newdistrict.org/salary",
        "cba_url": "https://www.newdistrict.org/cba",
        "confidence": "high",
    }

    with patch("scripts.discover_district.discover_district", return_value=fake_result):
        with caplog.at_level("INFO", logger="artemis"):
            row = am._auto_discover_district("New District")

    assert row is not None
    assert row["district"] == "New District"

    # And it landed in the CSV
    with temp_districts_csv.open("r", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert any(r["district"] == "New District" for r in rows)

    # And we logged the action
    assert any("auto-discover" in rec.message and "New District" in rec.message
               for rec in caplog.records)


def test_auto_discover_medium_confidence_writes_row(temp_districts_csv):
    """Medium confidence (e.g. domain + salary, no portal) must still write."""
    fake_result = {
        "district": "Medium District",
        "domain": "medium.org",
        "boarddocs_url": "", "diligent_url": "", "boardbook_url": "",
        "website_url": "https://www.medium.org",
        "portal_type": "",
        "county": "", "coli_index": "100",
        "hr_salary_url": "https://www.medium.org/salary",
        "cba_url": "",
        "confidence": "medium",
    }
    with patch("scripts.discover_district.discover_district", return_value=fake_result):
        row = am._auto_discover_district("Medium District")

    assert row is not None
    with temp_districts_csv.open("r", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert any(r["district"] == "Medium District" for r in rows)


def test_auto_discover_low_confidence_aborts_no_write(temp_districts_csv, capsys):
    fake_result = {
        "district": "Low District",
        "domain": "low.org",
        "boarddocs_url": "", "diligent_url": "", "boardbook_url": "",
        "website_url": "https://www.low.org",
        "portal_type": "",
        "county": "", "coli_index": "100",
        "hr_salary_url": "",
        "cba_url": "",
        "confidence": "low",
    }
    before = temp_districts_csv.read_text(encoding="utf-8")

    with patch("scripts.discover_district.discover_district", return_value=fake_result):
        result = am._auto_discover_district("Low District")

    assert result is None
    after = temp_districts_csv.read_text(encoding="utf-8")
    assert before == after, "CSV must not be modified for low-confidence discovery"
    err = capsys.readouterr().err
    assert "Low District" in err
    assert "low" in err.lower()


def test_auto_discover_none_confidence_aborts_no_write(temp_districts_csv, capsys):
    fake_result = {k: "" for k in CSV_HEADER}
    fake_result["district"] = "Ghost District"
    fake_result["confidence"] = "none"

    before = temp_districts_csv.read_text(encoding="utf-8")
    with patch("scripts.discover_district.discover_district", return_value=fake_result):
        result = am._auto_discover_district("Ghost District")

    assert result is None
    assert temp_districts_csv.read_text(encoding="utf-8") == before
    err = capsys.readouterr().err
    assert "Ghost District" in err


def test_auto_discover_network_failure_aborts(temp_districts_csv, capsys):
    """If discover_district raises (network down, etc.), we must abort
    cleanly without modifying the CSV."""
    before = temp_districts_csv.read_text(encoding="utf-8")

    with patch("scripts.discover_district.discover_district",
               side_effect=ConnectionError("DNS lookup failed")):
        result = am._auto_discover_district("Offline District")

    assert result is None
    assert temp_districts_csv.read_text(encoding="utf-8") == before
    err = capsys.readouterr().err
    assert "Offline District" in err
    assert "discovery failed" in err.lower()
