"""Tests for web/services/gemini_location_inferrer.py + orchestrator wiring.

Gemini is always mocked — no network calls.
"""
from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest

from storage.models import JobListing
from web.services import gemini_location_inferrer as gli
from web.services.scrape_orchestrator import ScrapeOrchestrator, ScrapeResult


# ---------------------------------------------------------------------------
# gemini_location_inferrer unit tests
# ---------------------------------------------------------------------------


def test_is_available_requires_enabled_flag_and_key(monkeypatch):
    monkeypatch.setattr(gli, "_ENABLED", True)
    monkeypatch.setenv("GOOGLE_API_KEY", "x")
    assert gli.is_available() is True

    monkeypatch.setattr(gli, "_ENABLED", False)
    assert gli.is_available() is False


def test_is_available_false_without_key(monkeypatch):
    monkeypatch.setattr(gli, "_ENABLED", True)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    assert gli.is_available() is False


def test_infer_batch_empty_input():
    assert gli.infer_batch([]) == []


def test_infer_batch_unavailable_returns_zero_confidence(monkeypatch):
    monkeypatch.setattr(gli, "_ENABLED", False)
    out = gli.infer_batch([{"district": "X", "title": "Teacher"}])
    assert out == [{"location": "", "confidence": 0.0}]


def _fake_gemini_response(text: str):
    return SimpleNamespace(text=text)


def test_infer_batch_parses_gemini_response(monkeypatch):
    monkeypatch.setattr(gli, "_ENABLED", True)
    monkeypatch.setenv("GOOGLE_API_KEY", "fake")
    # Reset daily counter
    monkeypatch.setattr(gli, "_daily_count", {"date": "", "count": 0})

    fake_client = MagicMock()
    fake_client.models.generate_content.return_value = _fake_gemini_response(
        '[{"idx": 0, "location": "Lincoln Elementary", "confidence": 0.95}, '
        '{"idx": 1, "location": "", "confidence": 0.2}]'
    )
    fake_genai_module = SimpleNamespace(Client=MagicMock(return_value=fake_client))
    fake_google_module = SimpleNamespace(genai=fake_genai_module)

    with patch.dict("sys.modules", {"google": fake_google_module, "google.genai": fake_genai_module}):
        out = gli.infer_batch([
            {"district": "DPS", "title": "3rd Grade Teacher - Lincoln Elementary"},
            {"district": "DPS", "title": "High School Teacher"},
        ])

    assert out[0] == {"location": "Lincoln Elementary", "confidence": 0.95}
    assert out[1] == {"location": "", "confidence": 0.2}


def test_infer_batch_handles_unparseable(monkeypatch):
    monkeypatch.setattr(gli, "_ENABLED", True)
    monkeypatch.setenv("GOOGLE_API_KEY", "fake")
    monkeypatch.setattr(gli, "_daily_count", {"date": "", "count": 0})

    fake_client = MagicMock()
    fake_client.models.generate_content.return_value = _fake_gemini_response("not json")
    fake_genai_module = SimpleNamespace(Client=MagicMock(return_value=fake_client))
    fake_google_module = SimpleNamespace(genai=fake_genai_module)

    with patch.dict("sys.modules", {"google": fake_google_module, "google.genai": fake_genai_module}):
        out = gli.infer_batch([{"district": "DPS", "title": "Teacher"}])

    assert out == [{"location": "", "confidence": 0.0}]


def test_infer_batch_handles_fenced_json(monkeypatch):
    monkeypatch.setattr(gli, "_ENABLED", True)
    monkeypatch.setenv("GOOGLE_API_KEY", "fake")
    monkeypatch.setattr(gli, "_daily_count", {"date": "", "count": 0})

    fake_client = MagicMock()
    fake_client.models.generate_content.return_value = _fake_gemini_response(
        '```json\n[{"idx": 0, "location": "District-wide", "confidence": 0.9}]\n```'
    )
    fake_genai_module = SimpleNamespace(Client=MagicMock(return_value=fake_client))
    fake_google_module = SimpleNamespace(genai=fake_genai_module)

    with patch.dict("sys.modules", {"google": fake_google_module, "google.genai": fake_genai_module}):
        out = gli.infer_batch([{"district": "DPS", "title": "Superintendent"}])

    assert out == [{"location": "District-wide", "confidence": 0.9}]


def test_infer_batch_daily_cap(monkeypatch):
    monkeypatch.setattr(gli, "_ENABLED", True)
    monkeypatch.setenv("GOOGLE_API_KEY", "fake")
    monkeypatch.setattr(gli, "MAX_JOBS_PER_DAY", 1)
    monkeypatch.setattr(gli, "_daily_count", {"date": "", "count": 0})

    # First call uses the 1 allowed; second is capped.
    fake_client = MagicMock()
    fake_client.models.generate_content.return_value = _fake_gemini_response(
        '[{"idx": 0, "location": "X", "confidence": 0.9}]'
    )
    fake_genai_module = SimpleNamespace(Client=MagicMock(return_value=fake_client))
    fake_google_module = SimpleNamespace(genai=fake_genai_module)

    with patch.dict("sys.modules", {"google": fake_google_module, "google.genai": fake_genai_module}):
        first = gli.infer_batch([{"district": "D", "title": "T1"}])
        second = gli.infer_batch([{"district": "D", "title": "T2"}])

    assert first[0]["confidence"] == 0.9
    assert second == [{"location": "", "confidence": 0.0}]


# ---------------------------------------------------------------------------
# Orchestrator wiring — _infer_missing_locations
# ---------------------------------------------------------------------------


class _FakeDB:
    """Minimal DB stub exposing just the two methods the inferrer touches."""

    def __init__(self, cache=None):
        self.cache = cache or {}
        self.upserts: List[tuple] = []

    def get_cached_location_inferences(self, pairs):
        return {p: self.cache[p] for p in pairs if p in self.cache}

    def upsert_location_inference(self, district, title_lower, location, confidence, source):
        self.upserts.append((district, title_lower, location, confidence, source))


def _make_orchestrator(db):
    # ScrapeOrchestrator has required __init__ args — bypass by constructing
    # via object.__new__ and injecting only what _infer_missing_locations needs.
    orch = object.__new__(ScrapeOrchestrator)
    orch.db = db
    return orch


def _listing(title, location="", url="http://example.com/1"):
    return JobListing(district="DPS", title=title, url=url, location=location)


def test_infer_skips_when_no_missing_locations():
    db = _FakeDB()
    orch = _make_orchestrator(db)
    listings = [_listing("Teacher", location="Lincoln ES")]

    orch._infer_missing_locations("DPS", listings)

    assert listings[0].location == "Lincoln ES"
    assert db.upserts == []


def test_infer_applies_cache_hit_above_floor():
    db = _FakeDB(cache={
        ("DPS", "3rd grade teacher - lincoln es"): {
            "location": "Lincoln Elementary", "confidence": 0.95, "source": "gemini",
        }
    })
    orch = _make_orchestrator(db)
    listings = [_listing("3rd Grade Teacher - Lincoln ES")]

    orch._infer_missing_locations("DPS", listings)

    assert listings[0].location == "Lincoln Elementary"
    # Cache hit → no Gemini call → no upsert
    assert db.upserts == []


def test_infer_ignores_low_confidence_cache():
    db = _FakeDB(cache={
        ("DPS", "high school teacher"): {
            "location": "Some Guess HS", "confidence": 0.3, "source": "gemini",
        }
    })
    orch = _make_orchestrator(db)
    listings = [_listing("High School Teacher")]

    orch._infer_missing_locations("DPS", listings)

    # Strict mode: low confidence → location stays empty.
    assert listings[0].location == ""


def test_infer_calls_gemini_for_cache_miss(monkeypatch):
    db = _FakeDB()
    orch = _make_orchestrator(db)
    listings = [_listing("Principal - Jefferson High")]

    monkeypatch.setattr(gli, "is_available", lambda: True)
    monkeypatch.setattr(
        gli, "infer_batch",
        lambda jobs: [{"location": "Jefferson High School", "confidence": 0.92}],
    )

    orch._infer_missing_locations("DPS", listings)

    assert listings[0].location == "Jefferson High School"
    # Cache write-through should have occurred.
    assert db.upserts == [
        ("DPS", "principal - jefferson high", "Jefferson High School", 0.92, "gemini"),
    ]


def test_infer_strict_floor_leaves_blank(monkeypatch):
    db = _FakeDB()
    orch = _make_orchestrator(db)
    listings = [_listing("Teacher")]

    monkeypatch.setattr(gli, "is_available", lambda: True)
    monkeypatch.setattr(
        gli, "infer_batch",
        lambda jobs: [{"location": "Somewhere ES", "confidence": 0.55}],
    )

    orch._infer_missing_locations("DPS", listings)

    # Below 0.70 floor — listing stays empty, but the low-confidence result
    # IS still cached so we don't re-query.
    assert listings[0].location == ""
    assert db.upserts == [
        ("DPS", "teacher", "Somewhere ES", 0.55, "gemini"),
    ]


def test_infer_dedupes_repeated_titles(monkeypatch):
    db = _FakeDB()
    orch = _make_orchestrator(db)
    listings = [
        _listing("Math Teacher - Lincoln HS", url="http://x/1"),
        _listing("Math Teacher - Lincoln HS", url="http://x/2"),
        _listing("Math Teacher - Lincoln HS", url="http://x/3"),
    ]

    call_count = {"n": 0}

    def fake_infer(jobs):
        call_count["n"] += 1
        # All 3 listings collapse to 1 unique (district, title_lower) pair.
        assert len(jobs) == 1
        return [{"location": "Lincoln HS", "confidence": 0.95}]

    monkeypatch.setattr(gli, "is_available", lambda: True)
    monkeypatch.setattr(gli, "infer_batch", fake_infer)

    orch._infer_missing_locations("DPS", listings)

    assert call_count["n"] == 1
    assert all(l.location == "Lincoln HS" for l in listings)


def test_infer_skips_when_gemini_unavailable(monkeypatch):
    db = _FakeDB()
    orch = _make_orchestrator(db)
    listings = [_listing("Teacher")]

    monkeypatch.setattr(gli, "is_available", lambda: False)
    # Should NOT call infer_batch
    monkeypatch.setattr(
        gli, "infer_batch",
        lambda jobs: pytest.fail("should not be called"),
    )

    orch._infer_missing_locations("DPS", listings)

    assert listings[0].location == ""
    assert db.upserts == []
