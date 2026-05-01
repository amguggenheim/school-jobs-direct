"""Tests for `scripts.nces_import`.

Network-free — uses synthetic NCES-shaped CSVs in tmp_path.
"""
from __future__ import annotations

import csv
from pathlib import Path

import pytest

from scripts import nces_import as ni


def _write_csv(path: Path, headers: list[str], rows: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=headers)
        w.writeheader()
        for r in rows:
            w.writerow(r)


# ── _pick_column ──────────────────────────────────────────────────────────

def test_pick_column_first_match_wins():
    keys = ["LEAID", "LEA_NAME", "LSTATE"]
    assert ni._pick_column(keys, ("LEA_NAME", "NAME")) == "LEA_NAME"


def test_pick_column_case_insensitive():
    keys = ["leaid", "lea_name"]
    assert ni._pick_column(keys, ("LEA_NAME",)) == "lea_name"


def test_pick_column_returns_none_when_no_match():
    assert ni._pick_column(["foo", "bar"], ("LEA_NAME",)) is None


# ── _domain_from_url ──────────────────────────────────────────────────────

def test_domain_strips_scheme_and_www():
    assert ni._domain_from_url("https://www.bsd.k12.de.us/") == "bsd.k12.de.us"
    assert ni._domain_from_url("http://nccvt.k12.de.us") == "nccvt.k12.de.us"


def test_domain_handles_no_scheme():
    assert ni._domain_from_url("crk12.org") == "crk12.org"


def test_domain_strips_path():
    assert ni._domain_from_url("https://www.example.org/about/staff") == "example.org"


def test_domain_empty_for_blank_input():
    assert ni._domain_from_url("") == ""
    assert ni._domain_from_url("   ") == ""


# ── _normalize_website ────────────────────────────────────────────────────

def test_normalize_website_adds_https():
    assert ni._normalize_website("bsd.k12.de.us") == "https://bsd.k12.de.us"


def test_normalize_website_upgrades_http():
    assert ni._normalize_website("http://example.org/") == "https://example.org/"


def test_normalize_website_keeps_https():
    assert ni._normalize_website("https://example.org") == "https://example.org"


def test_normalize_website_blank_returns_empty():
    assert ni._normalize_website("") == ""
    assert ni._normalize_website("   ") == ""


# ── _is_traditional_district ──────────────────────────────────────────────

@pytest.mark.parametrize("type_code,expected", [
    ("1", True),    # regular district
    ("2", True),    # local component of supervisory union
    ("3", True),    # supervisory union admin center
    ("4", False),   # independent charter LEA
    ("5", False),   # ESA / regional
    ("7", False),   # specialized
    ("8", False),   # state-operated
    ("9", False),   # other
    ("",  False),
    (None, False),
])
def test_is_traditional_district_codes(type_code, expected):
    assert ni._is_traditional_district(type_code) is expected


# ── import_state — end-to-end with synthetic NCES CSV ─────────────────────

def _de_sample_rows():
    """Mirror the NCES CCD shape with a few DE districts + some non-DE
    + some non-traditional types that should be filtered out."""
    return [
        # 5 traditional DE districts that should pass through
        {"LEAID": "1000010", "LEA_NAME": "Appoquinimink School District",
         "LSTATE": "DE", "LEA_TYPE": "1", "WEBSITE": "www.apposchools.org",
         "LCITY": "Odessa"},
        {"LEAID": "1000020", "LEA_NAME": "Brandywine School District",
         "LSTATE": "DE", "LEA_TYPE": "1", "WEBSITE": "https://www.bsd.k12.de.us",
         "LCITY": "Wilmington"},
        {"LEAID": "1000030", "LEA_NAME": "Caesar Rodney School District",
         "LSTATE": "DE", "LEA_TYPE": "1", "WEBSITE": "crk12.org",
         "LCITY": "Camden"},
        {"LEAID": "1000040", "LEA_NAME": "Christina School District",
         "LSTATE": "DE", "LEA_TYPE": "1", "WEBSITE": "",
         "LCITY": "Wilmington"},
        # Charter LEA — should be EXCLUDED unless --include-charters
        {"LEAID": "1009999", "LEA_NAME": "Some DE Charter School",
         "LSTATE": "DE", "LEA_TYPE": "4", "WEBSITE": "charter.example",
         "LCITY": "Dover"},
        # ESA — should be EXCLUDED
        {"LEAID": "1008888", "LEA_NAME": "DE Educational Service Agency",
         "LSTATE": "DE", "LEA_TYPE": "5", "WEBSITE": "esa.example",
         "LCITY": "Dover"},
        # Different state — should be EXCLUDED
        {"LEAID": "0800010", "LEA_NAME": "Denver Public Schools",
         "LSTATE": "CO", "LEA_TYPE": "1", "WEBSITE": "www.dpsk12.org",
         "LCITY": "Denver"},
    ]


def test_import_state_filters_to_traditional_de(tmp_path, monkeypatch):
    src = tmp_path / "ccd_lea.csv"
    headers = ["LEAID", "LEA_NAME", "LSTATE", "LEA_TYPE", "WEBSITE", "LCITY"]
    _write_csv(src, headers, _de_sample_rows())

    # Redirect output to tmp_path
    monkeypatch.setattr(ni, "DATA_DIR", tmp_path / "data")

    out = ni.import_state(src, "DE")
    assert out.parent == tmp_path / "data"
    assert out.name == "de_districts.csv"

    with out.open() as f:
        rows = list(csv.DictReader(f))

    # 4 traditional DE districts pass through; charter + ESA + CO district excluded
    names = sorted(r["district"] for r in rows)
    assert names == [
        "Appoquinimink School District",
        "Brandywine School District",
        "Caesar Rodney School District",
        "Christina School District",
    ]


def test_import_state_writes_oneboard_schema(tmp_path, monkeypatch):
    src = tmp_path / "ccd_lea.csv"
    headers = ["LEAID", "LEA_NAME", "LSTATE", "LEA_TYPE", "WEBSITE", "LCITY"]
    _write_csv(src, headers, _de_sample_rows())
    monkeypatch.setattr(ni, "DATA_DIR", tmp_path / "data")

    out = ni.import_state(src, "DE")
    with out.open() as f:
        reader = csv.DictReader(f)
        # Header must match the OneBoard schema exactly
        assert reader.fieldnames == ni.OUTPUT_HEADER
        rows = list(reader)
    # Spot-check fields
    bsd = next(r for r in rows if r["district"] == "Brandywine School District")
    assert bsd["website_url"] == "https://www.bsd.k12.de.us"
    assert bsd["domain"] == "bsd.k12.de.us"
    assert bsd["county"] == "Wilmington"
    assert bsd["coli_index"] == "100"
    # Empty fields stay empty (filled later by discover_district / curation)
    assert bsd["boarddocs_url"] == ""
    assert bsd["diligent_url"] == ""
    assert bsd["hr_salary_url"] == ""


def test_import_state_include_charters_flag(tmp_path, monkeypatch):
    """--include-charters lets LEA_TYPE=4 (independent charters) through
    while still rejecting LEA_TYPE=5 (ESAs) and other non-district types."""
    src = tmp_path / "ccd_lea.csv"
    headers = ["LEAID", "LEA_NAME", "LSTATE", "LEA_TYPE", "WEBSITE", "LCITY"]
    _write_csv(src, headers, _de_sample_rows())
    monkeypatch.setattr(ni, "DATA_DIR", tmp_path / "data")

    out = ni.import_state(src, "DE", include_charters=True)
    with out.open() as f:
        rows = list(csv.DictReader(f))
    names = {r["district"] for r in rows}
    # Charter included with the flag
    assert "Some DE Charter School" in names
    # ESA still excluded (different LEA_TYPE)
    assert "DE Educational Service Agency" not in names


def test_import_state_charter_excluded_by_default(tmp_path, monkeypatch):
    """Without --include-charters, LEA_TYPE=4 charters are filtered out."""
    src = tmp_path / "ccd_lea.csv"
    headers = ["LEAID", "LEA_NAME", "LSTATE", "LEA_TYPE", "WEBSITE", "LCITY"]
    _write_csv(src, headers, _de_sample_rows())
    monkeypatch.setattr(ni, "DATA_DIR", tmp_path / "data")
    out = ni.import_state(src, "DE")
    with out.open() as f:
        names = {r["district"] for r in csv.DictReader(f)}
    assert "Some DE Charter School" not in names


def test_import_state_dedupes_by_name(tmp_path, monkeypatch):
    """If NCES file accidentally lists a district twice (e.g. multi-year
    bundle), only one entry should appear in output."""
    src = tmp_path / "ccd_lea.csv"
    headers = ["LEAID", "LEA_NAME", "LSTATE", "LEA_TYPE", "WEBSITE", "LCITY"]
    rows = [
        {"LEAID": "1000010", "LEA_NAME": "Appoquinimink School District",
         "LSTATE": "DE", "LEA_TYPE": "1", "WEBSITE": "www.apposchools.org",
         "LCITY": "Odessa"},
        # Same name, different LEAID (different year)
        {"LEAID": "1000011", "LEA_NAME": "Appoquinimink School District",
         "LSTATE": "DE", "LEA_TYPE": "1", "WEBSITE": "www.apposchools.org",
         "LCITY": "Odessa"},
    ]
    _write_csv(src, headers, rows)
    monkeypatch.setattr(ni, "DATA_DIR", tmp_path / "data")
    out = ni.import_state(src, "DE")
    with out.open() as f:
        out_rows = list(csv.DictReader(f))
    assert len(out_rows) == 1


def test_import_state_handles_lstate_alternate_column_name(tmp_path, monkeypatch):
    """Older CCD files use ST instead of LSTATE."""
    src = tmp_path / "ccd_lea.csv"
    headers = ["LEAID", "LEA_NAME", "ST", "LEA_TYPE", "WEBSITE", "LCITY"]
    rows = [{"LEAID": "1", "LEA_NAME": "Alpha District",
             "ST": "DE", "LEA_TYPE": "1", "WEBSITE": "alpha.example",
             "LCITY": "Wilmington"}]
    _write_csv(src, headers, rows)
    monkeypatch.setattr(ni, "DATA_DIR", tmp_path / "data")
    out = ni.import_state(src, "DE")
    with out.open() as f:
        out_rows = list(csv.DictReader(f))
    assert len(out_rows) == 1
    assert out_rows[0]["district"] == "Alpha District"


def test_import_state_no_matches_exits(tmp_path, monkeypatch):
    """When a state has no traditional districts in the input, exit cleanly."""
    src = tmp_path / "ccd_lea.csv"
    headers = ["LEAID", "LEA_NAME", "LSTATE", "LEA_TYPE", "WEBSITE", "LCITY"]
    _write_csv(src, headers, _de_sample_rows())
    monkeypatch.setattr(ni, "DATA_DIR", tmp_path / "data")

    with pytest.raises(SystemExit):
        ni.import_state(src, "WY")  # nothing in our sample for WY


def test_import_state_missing_csv_exits(tmp_path, monkeypatch):
    monkeypatch.setattr(ni, "DATA_DIR", tmp_path / "data")
    with pytest.raises(SystemExit):
        ni.import_state(tmp_path / "does_not_exist.csv", "DE")
