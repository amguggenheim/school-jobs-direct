"""Tests for the multi-state extension to artemis.main.load_districts.

Default (state=None) reads colorado_districts.csv. state="DE" reads
de_districts.csv. state="all" merges every per-state CSV with CO first
(so collisions resolve to CO).
"""
from __future__ import annotations

import csv
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from artemis import main as am


def _write_csv(path: Path, rows: list[dict], header: list[str] | None = None) -> None:
    header = header or [
        "district", "domain", "boarddocs_url", "diligent_url", "boardbook_url",
        "website_url", "portal_type", "county", "coli_index", "hr_salary_url",
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=header)
        w.writeheader()
        for r in rows:
            w.writerow({h: r.get(h, "") for h in header})


@pytest.fixture
def fake_data_dir(tmp_path, monkeypatch):
    """Build a fake data/ dir with a CO + DE CSV, point cfg.DISTRICTS_CSV
    at the CO file."""
    co_csv = tmp_path / "colorado_districts.csv"
    de_csv = tmp_path / "de_districts.csv"

    _write_csv(co_csv, [
        {"district": "Denver Public Schools", "domain": "dpsk12.org",
         "website_url": "https://www.dpsk12.org"},
        {"district": "Aurora Public Schools", "domain": "aurorak12.org",
         "website_url": "https://www.aurorak12.org"},
    ])
    _write_csv(de_csv, [
        {"district": "Christina School District", "domain": "christinak12.org",
         "website_url": "https://www.christinak12.org"},
        {"district": "Brandywine School District", "domain": "bsd.k12.de.us",
         "website_url": "https://www.bsd.k12.de.us"},
    ])

    # Point config at the CO csv inside our fake dir
    from artemis import config as cfg
    monkeypatch.setattr(cfg, "DISTRICTS_CSV", co_csv)
    # Disable DB path so CSV is the only loader
    monkeypatch.setattr(am, "_load_districts_from_db", lambda only=None: None)
    yield tmp_path


# ── _csv_paths_for_state ───────────────────────────────────────────────────

def test_paths_default_to_colorado(fake_data_dir):
    """state=None preserves backward compat — reads CO only."""
    paths = am._csv_paths_for_state(None)
    assert len(paths) == 1
    assert paths[0].name == "colorado_districts.csv"


def test_paths_specific_state(fake_data_dir):
    paths = am._csv_paths_for_state("DE")
    assert len(paths) == 1
    assert paths[0].name == "de_districts.csv"


def test_paths_all_merges_every_csv(fake_data_dir):
    paths = am._csv_paths_for_state("all")
    names = [p.name for p in paths]
    assert "colorado_districts.csv" in names
    assert "de_districts.csv" in names
    # CO first so collisions resolve to CO
    assert names[0] == "colorado_districts.csv"


def test_paths_unknown_state_falls_back_to_colorado(fake_data_dir):
    """Misspelled state code falls back to CO so a typo doesn't return 0
    districts and crash the run."""
    paths = am._csv_paths_for_state("XYZ")
    assert len(paths) == 1
    assert paths[0].name == "colorado_districts.csv"


# ── load_districts ─────────────────────────────────────────────────────────

def test_default_loads_colorado_only(fake_data_dir):
    districts = am.load_districts()
    names = [d["name"] for d in districts]
    assert "Denver Public Schools" in names
    assert "Christina School District" not in names


def test_state_de_loads_delaware_only(fake_data_dir):
    districts = am.load_districts(state="DE")
    names = [d["name"] for d in districts]
    assert "Christina School District" in names
    assert "Denver Public Schools" not in names


def test_state_all_merges(fake_data_dir):
    districts = am.load_districts(state="all")
    names = {d["name"] for d in districts}
    assert "Denver Public Schools" in names
    assert "Christina School District" in names


def test_each_district_carries_state_code(fake_data_dir):
    districts = am.load_districts(state="all")
    by_name = {d["name"]: d for d in districts}
    assert by_name["Denver Public Schools"]["state"] == "CO"
    assert by_name["Christina School District"]["state"] == "DE"


def test_only_filter_works_across_states(fake_data_dir):
    """--district X --state all should match across all CSVs."""
    districts = am.load_districts(only="Christina", state="all")
    assert len(districts) == 1
    assert districts[0]["name"] == "Christina School District"


def test_only_filter_returns_empty_on_no_match(fake_data_dir):
    districts = am.load_districts(only="Mars Public Schools", state="all")
    assert districts == []


# ── Backward compat ────────────────────────────────────────────────────────

def test_existing_callers_unchanged(fake_data_dir):
    """Calling load_districts() without state should behave exactly as
    before — Colorado-only, no exception."""
    districts = am.load_districts()
    assert all(d.get("state") == "CO" or d.get("state") == "" for d in districts)


def test_only_filter_with_no_state_uses_colorado(fake_data_dir):
    districts = am.load_districts(only="Denver")
    assert len(districts) == 1
    assert districts[0]["name"] == "Denver Public Schools"
