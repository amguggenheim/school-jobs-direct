"""End-to-end tests for `boarddocs.discover()` and `boarddocs.run()`.

We mock every HTTP-like helper (`_get_committees`, `_get_meetings`, etc.)
so the orchestration logic runs without live calls.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from artemis.scrapers import boarddocs as bd


# ── discover ───────────────────────────────────────────────────────────────

def test_discover_returns_empty_for_blank_url():
    assert bd.discover("DistA", "") == []


def test_discover_returns_empty_when_no_committees(monkeypatch):
    monkeypatch.setattr(bd, "BOARDDOCS_DELAY_S", 0)
    with (
        patch.object(bd, "_get_committees", return_value=[]),
        patch.object(bd, "_get_meetings"),
        patch.object(bd, "_get_agenda_items"),
        patch.object(bd, "_get_item_files"),
    ):
        assert bd.discover(
            "DistA",
            "https://go.boarddocs.com/co/d11/Board.nsf/Public",
        ) == []


def test_discover_filters_meetings_by_target_year(monkeypatch):
    monkeypatch.setattr(bd, "BOARDDOCS_DELAY_S", 0)
    monkeypatch.setattr(bd, "TARGET_YEARS", [2025])
    monkeypatch.setattr(bd, "AGENDA_KEYWORDS", ("salary",))

    committees = [{"id": "C1", "name": "Main Board"}]
    meetings = [
        {"unique": "M2024", "numberdate": "20240611"},
        {"unique": "M2025", "numberdate": "20250611"},
        {"unique": "M2026", "numberdate": "20260611"},
    ]

    with (
        patch.object(bd, "_get_committees", return_value=committees),
        patch.object(bd, "_get_meetings", return_value=meetings),
        patch.object(bd, "_get_agenda_items", return_value=[]),
    ):
        candidates = bd.discover(
            "DistA",
            "https://go.boarddocs.com/co/d11/Board.nsf/Public",
        )
    # Only M2025 was relevant; no agenda items → no candidates
    assert candidates == []


def test_discover_skips_non_cba_titled_items(monkeypatch):
    monkeypatch.setattr(bd, "BOARDDOCS_DELAY_S", 0)
    monkeypatch.setattr(bd, "TARGET_YEARS", [2025])
    monkeypatch.setattr(bd, "AGENDA_KEYWORDS", ("salary",))

    with (
        patch.object(bd, "_get_committees", return_value=[{"id": "C1", "name": "n"}]),
        patch.object(bd, "_get_meetings",
                     return_value=[{"unique": "M1", "numberdate": "20250611"}]),
        patch.object(bd, "_get_agenda_items",
                     return_value=[{"unique": "I1", "unid": "U1",
                                    "title": "Maintenance contract"}]),
        patch.object(bd, "_get_item_files") as mock_files,
    ):
        candidates = bd.discover(
            "DistA",
            "https://go.boarddocs.com/co/d11/Board.nsf/Public",
        )
    assert candidates == []
    # Item-files lookup never hit because title was filtered
    mock_files.assert_not_called()


def test_discover_emits_candidate_for_cba_related_item(monkeypatch):
    monkeypatch.setattr(bd, "BOARDDOCS_DELAY_S", 0)
    monkeypatch.setattr(bd, "TARGET_YEARS", [2025])
    monkeypatch.setattr(bd, "AGENDA_KEYWORDS", ("salary",))

    with (
        patch.object(bd, "_get_committees", return_value=[{"id": "C1", "name": "n"}]),
        patch.object(bd, "_get_meetings",
                     return_value=[{"unique": "M1", "numberdate": "20250611"}]),
        patch.object(bd, "_get_agenda_items",
                     return_value=[{"unique": "I1", "unid": "U1",
                                    "title": "Salary Schedule 2025-26"}]),
        patch.object(bd, "_get_item_files",
                     return_value=[{"url": "https://x.example/file.pdf",
                                    "filename": "Salary 2025.pdf", "unid": "abc"}]),
    ):
        candidates = bd.discover(
            "DistA",
            "https://go.boarddocs.com/co/d11/Board.nsf/Public",
        )
    assert len(candidates) == 1
    c = candidates[0]
    assert c["source"] == "boarddocs"
    assert c["year"] == "2025"
    assert c["title"] == "Salary Schedule 2025-26"


def test_discover_filters_junk_filename(monkeypatch):
    monkeypatch.setattr(bd, "BOARDDOCS_DELAY_S", 0)
    monkeypatch.setattr(bd, "TARGET_YEARS", [2025])
    monkeypatch.setattr(bd, "AGENDA_KEYWORDS", ("salary",))

    with (
        patch.object(bd, "_get_committees", return_value=[{"id": "C1", "name": "n"}]),
        patch.object(bd, "_get_meetings",
                     return_value=[{"unique": "M1", "numberdate": "20250611"}]),
        patch.object(bd, "_get_agenda_items",
                     return_value=[{"unique": "I1", "unid": "U1",
                                    "title": "Salary discussion"}]),
        patch.object(bd, "_get_item_files",
                     return_value=[
                         {"url": "https://x.com/a.pdf", "filename": "personnel report.pdf"},
                         {"url": "https://x.com/b.pdf", "filename": "Salary Schedule.pdf"},
                     ]),
    ):
        candidates = bd.discover(
            "DistA",
            "https://go.boarddocs.com/co/d11/Board.nsf/Public",
        )
    # personnel report filtered as junk; salary kept
    assert len(candidates) == 1
    assert "Salary" in candidates[0]["filename"]


def test_discover_dedupes_meetings_across_committees(monkeypatch):
    """Two committees may surface the same meeting — only counted once."""
    monkeypatch.setattr(bd, "BOARDDOCS_DELAY_S", 0)
    monkeypatch.setattr(bd, "TARGET_YEARS", [2025])
    monkeypatch.setattr(bd, "AGENDA_KEYWORDS", ("salary",))

    committees = [{"id": "C1", "name": "A"}, {"id": "C2", "name": "B"}]
    same_meeting = {"unique": "M1", "numberdate": "20250611"}
    items_calls = {"n": 0}

    def _items(*args, **kwargs):
        items_calls["n"] += 1
        return []

    with (
        patch.object(bd, "_get_committees", return_value=committees),
        patch.object(bd, "_get_meetings", return_value=[same_meeting]),
        patch.object(bd, "_get_agenda_items", side_effect=_items),
    ):
        bd.discover("DistA", "https://go.boarddocs.com/co/d11/Board.nsf/Public")
    # Only ONE call to _get_agenda_items despite 2 committees both returning the meeting
    assert items_calls["n"] == 1


# ── run ────────────────────────────────────────────────────────────────────

def test_run_returns_zeros_for_blank_url():
    out = bd.run("DistA", "", manifest=MagicMock())
    assert out == {"downloaded": 0, "errors": 0, "best_score": 0}


def test_run_skips_low_score_candidates(monkeypatch, tmp_path):
    monkeypatch.setattr(bd, "VAULT_ROOT", tmp_path)
    monkeypatch.setattr(bd, "MIN_DOWNLOAD_SCORE", 999)  # nothing scores high enough

    candidates = [
        {"url": "https://x.com/a.pdf", "filename": "a.pdf",
         "title": "Salary", "snippet": "", "year": "2025"},
    ]
    with (
        patch.object(bd, "discover", return_value=candidates),
        patch.object(bd.scorer, "score", return_value=10),
        patch.object(bd, "download_pdf") as dl,
    ):
        result = bd.run("DistA", "https://go.boarddocs.com/x/Board.nsf/Public",
                        manifest=MagicMock())
    dl.assert_not_called()
    assert result["downloaded"] == 0


def test_run_downloads_high_scoring_candidate(monkeypatch, tmp_path):
    monkeypatch.setattr(bd, "VAULT_ROOT", tmp_path)
    monkeypatch.setattr(bd, "MIN_DOWNLOAD_SCORE", 0)

    candidates = [
        {"url": "https://x.com/a.pdf", "filename": "a.pdf",
         "title": "Salary", "snippet": "", "year": "2025"},
    ]
    with (
        patch.object(bd, "discover", return_value=candidates),
        patch.object(bd.scorer, "score", return_value=500),
        patch.object(bd, "download_pdf", return_value=True) as dl,
    ):
        result = bd.run("DistA", "https://go.boarddocs.com/x/Board.nsf/Public",
                        manifest=MagicMock())
    assert dl.call_count == 1
    assert result["downloaded"] == 1
    assert result["best_score"] == 500
