"""Helper-level tests for `artemis.main`.

Covers:
- `_dna_check` portal detection + cross-contamination correction
- `_fuzzy_match_district` exact/substring/word-prefix tiers
- `_load_districts_from_db` happy + failure
- `_load_districts_from_csv`
- `load_districts` DB-first then CSV fallback
"""
from __future__ import annotations

import csv
from unittest.mock import MagicMock, patch

import pytest

from artemis import main as am


# ── _dna_check ─────────────────────────────────────────────────────────────

def test_dna_check_boarddocs_fingerprint():
    d = {"name": "X", "boarddocs_url": "https://go.boarddocs.com/co/d11/Board.nsf/Public"}
    out = am._dna_check(d)
    assert out["portal_type"] == "boarddocs"
    assert out["boarddocs_url"] == d["boarddocs_url"]


def test_dna_check_diligent_fingerprint_in_diligent_field():
    d = {"name": "X", "diligent_url": "https://community.diligentoneplatform.com/foo"}
    out = am._dna_check(d)
    assert out["portal_type"] == "diligent"


def test_dna_check_boardbook_fingerprint():
    d = {"name": "X", "boardbook_url": "https://meetings.boardbook.org/Public/Organization/123"}
    out = am._dna_check(d)
    assert out["portal_type"] == "boardbook"


def test_dna_check_no_portal_returns_none():
    d = {"name": "X"}
    out = am._dna_check(d)
    assert out["portal_type"] is None


def test_dna_check_swaps_diligent_url_in_boarddocs_column(caplog):
    """Cross-contamination: a Diligent URL stored in boarddocs_url is swapped
    to the diligent_url column and the original cleared."""
    d = {
        "name": "X",
        "boarddocs_url": "https://community.highbond.com/foo",
        "diligent_url": "",
    }
    with caplog.at_level("WARNING"):
        out = am._dna_check(d)
    assert "community.highbond.com" in out["diligent_url"]
    assert out["boarddocs_url"] == ""
    assert out["portal_type"] == "diligent"


def test_dna_check_swaps_boarddocs_url_in_diligent_column():
    d = {
        "name": "X",
        "boarddocs_url": "",
        "diligent_url": "https://go.boarddocs.com/co/d11/Board.nsf",
    }
    out = am._dna_check(d)
    assert "go.boarddocs.com" in out["boarddocs_url"]
    assert out["diligent_url"] == ""
    assert out["portal_type"] == "boarddocs"


def test_dna_check_does_not_mutate_input():
    d = {"name": "X", "boarddocs_url": "https://go.boarddocs.com/y/Board.nsf"}
    original = dict(d)
    am._dna_check(d)
    assert d == original


# ── _fuzzy_match_district ──────────────────────────────────────────────────

def test_fuzzy_match_exact_case_insensitive():
    name, tier = am._fuzzy_match_district(
        "ADAMS 12 5 STAR SCHOOLS",
        ["Adams 12 5 Star Schools", "Boulder Valley"],
    )
    assert name == "Adams 12 5 Star Schools"
    assert tier == "exact"


def test_fuzzy_match_substring_prefers_prefix():
    name, tier = am._fuzzy_match_district(
        "Boulder",
        ["Boulder Valley School District", "Mountain Boulder", "Boulder", "Other"],
    )
    # Should pick the exact match first
    assert name == "Boulder"
    assert tier == "exact"


def test_fuzzy_match_substring_path():
    name, tier = am._fuzzy_match_district(
        "Boulder Valley",
        ["Adams 12", "Boulder Valley School District", "Other"],
    )
    assert name == "Boulder Valley School District"
    assert tier == "substring"


def test_fuzzy_match_word_prefix_tier():
    name, tier = am._fuzzy_match_district(
        "Adams 12",
        ["Adams 12 5 Star Schools", "Boulder"],
    )
    # "adams" is a word in name; "12" is exact word — substring will match first
    assert name == "Adams 12 5 Star Schools"
    assert tier == "substring"


def test_fuzzy_match_no_match():
    name, tier = am._fuzzy_match_district(
        "Nonexistent District",
        ["Adams 12", "Boulder"],
    )
    assert name is None
    assert tier == ""


def test_fuzzy_match_substring_picks_shortest():
    name, _ = am._fuzzy_match_district(
        "central",  # non-prefix substring
        ["Northern Central Plains SD", "Central School District", "Other"],
    )
    # "Central School District" has "central" as a prefix → wins (prefix > shortest)
    assert name == "Central School District"


# ── _load_districts_from_db ────────────────────────────────────────────────

def test_load_districts_from_db_returns_none_when_no_database_url(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert am._load_districts_from_db() is None


def test_load_districts_from_db_returns_none_on_db_error(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://fake")
    with patch("storage.postgres_db.PostgresDB", side_effect=RuntimeError("conn refused")):
        assert am._load_districts_from_db() is None


def test_load_districts_from_db_returns_dna_checked_rows(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://fake")
    fake_rows = [
        {"name": "X", "boarddocs_url": "https://go.boarddocs.com/y/Board.nsf"},
        {"name": "Y"},
    ]
    fake_db = MagicMock()
    fake_db.get_districts_for_artemis.return_value = fake_rows
    with patch("storage.postgres_db.PostgresDB", return_value=fake_db):
        result = am._load_districts_from_db()
    assert len(result) == 2
    assert result[0]["portal_type"] == "boarddocs"
    assert result[1]["portal_type"] is None


def test_load_districts_from_db_only_returns_none_if_not_found(monkeypatch):
    """When `only` is set and DB returns no rows, return None so caller can
    fall back to CSV fuzzy-match."""
    monkeypatch.setenv("DATABASE_URL", "postgresql://fake")
    fake_db = MagicMock()
    fake_db.get_districts_for_artemis.return_value = []
    with patch("storage.postgres_db.PostgresDB", return_value=fake_db):
        result = am._load_districts_from_db(only="MissingDist")
    assert result is None


# ── _load_districts_from_csv ───────────────────────────────────────────────

def test_load_districts_from_csv_filters_out_blank_names(tmp_path, monkeypatch):
    csv_path = tmp_path / "districts.csv"
    csv_path.write_text(
        "district,domain,boarddocs_url,diligent_url,boardbook_url,website_url,hr_salary_url\n"
        "Adams 12,adams12.org,,,,,,\n"
        ",blank.org,,,,,\n"
        "Boulder Valley,bvsd.org,,,,,,\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(am.cfg, "DISTRICTS_CSV", str(csv_path))
    districts = am._load_districts_from_csv()
    assert len(districts) == 2
    assert {d["name"] for d in districts} == {"Adams 12", "Boulder Valley"}


def test_load_districts_from_csv_only_filters_via_fuzzy(tmp_path, monkeypatch):
    csv_path = tmp_path / "districts.csv"
    csv_path.write_text(
        "district,domain,boarddocs_url,diligent_url,boardbook_url,website_url,hr_salary_url\n"
        "Adams 12 5 Star Schools,adams12.org,,,,,,\n"
        "Boulder Valley,bvsd.org,,,,,,\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(am.cfg, "DISTRICTS_CSV", str(csv_path))
    districts = am._load_districts_from_csv(only="Adams 12")
    assert len(districts) == 1
    assert districts[0]["name"] == "Adams 12 5 Star Schools"


def test_load_districts_from_csv_only_no_match_returns_empty(tmp_path, monkeypatch):
    csv_path = tmp_path / "districts.csv"
    csv_path.write_text(
        "district,domain,boarddocs_url,diligent_url,boardbook_url,website_url,hr_salary_url\n"
        "Adams 12,a.org,,,,,,\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(am.cfg, "DISTRICTS_CSV", str(csv_path))
    assert am._load_districts_from_csv(only="Nonexistent SD") == []


# ── load_districts (DB-first with CSV fallback) ────────────────────────────

def test_load_districts_uses_db_when_available():
    fake_districts = [{"name": "X", "portal_type": "boarddocs"}]
    with patch.object(am, "_load_districts_from_db", return_value=fake_districts):
        result = am.load_districts()
    assert result == fake_districts


def test_load_districts_falls_back_to_csv_when_db_unavailable():
    fake_csv = [{"name": "FromCSV"}]
    with (
        patch.object(am, "_load_districts_from_db", return_value=None),
        patch.object(am, "_load_districts_from_csv", return_value=fake_csv),
    ):
        result = am.load_districts()
    assert result == fake_csv


def test_load_districts_only_falls_back_to_csv_fuzzy_on_db_no_match():
    """If DB returns empty list for `only`, try CSV fuzzy match."""
    fake_csv = [{"name": "FuzzyMatched"}]
    with (
        patch.object(am, "_load_districts_from_db", return_value=[]),
        patch.object(am, "_load_districts_from_csv", return_value=fake_csv),
    ):
        result = am.load_districts(only="Boulder")
    assert result == fake_csv
