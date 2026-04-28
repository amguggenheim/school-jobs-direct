"""Tests for web/services/gemini_cache.py — disk cache for Gemini extraction jobs."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from web.services import gemini_cache


@pytest.fixture(autouse=True)
def _isolated_cache(tmp_path, monkeypatch):
    """Redirect CACHE_DIR to a per-test tmp dir so tests can't see each other."""
    cache_dir = tmp_path / "gemini_cache"
    cache_dir.mkdir()
    monkeypatch.setattr(gemini_cache, "CACHE_DIR", cache_dir)
    yield cache_dir


def test_write_then_read_roundtrip():
    gemini_cache.write_cache(
        "abc123",
        kind="extraction",
        status="running",
        current_step="pdf_uploaded",
        completed_steps=["pdf_uploaded"],
        metadata={"pdf_filename": "x.pdf"},
    )
    out = gemini_cache.read_cache("abc123")
    assert out is not None
    assert out["job_id"] == "abc123"
    assert out["kind"] == "extraction"
    assert out["status"] == "running"
    assert out["current_step"] == "pdf_uploaded"
    assert out["completed_steps"] == ["pdf_uploaded"]
    assert out["metadata"] == {"pdf_filename": "x.pdf"}
    assert "started_at" in out
    assert "last_updated_at" in out


def test_write_cache_merges_fields_rather_than_replacing():
    gemini_cache.write_cache(
        "merge1",
        kind="extraction",
        status="running",
        current_step="step_a",
        metadata={"district": "BVSD"},
    )
    # Second write only updates two fields; others must persist.
    gemini_cache.write_cache("merge1", current_step="step_b", status="running")
    out = gemini_cache.read_cache("merge1")
    assert out["kind"] == "extraction"           # preserved
    assert out["metadata"] == {"district": "BVSD"}  # preserved
    assert out["current_step"] == "step_b"       # updated
    assert out["status"] == "running"


def test_started_at_stays_stable_across_writes():
    gemini_cache.write_cache("sa1", status="running")
    first = gemini_cache.read_cache("sa1")["started_at"]
    gemini_cache.write_cache("sa1", current_step="next")
    second = gemini_cache.read_cache("sa1")["started_at"]
    assert first == second


def test_read_cache_returns_none_when_missing():
    assert gemini_cache.read_cache("does-not-exist") is None


def test_list_incomplete_filters_by_status():
    gemini_cache.write_cache("a", status="running")
    gemini_cache.write_cache("b", status="completed")
    gemini_cache.write_cache("c", status="errored")
    gemini_cache.write_cache("d", status="interrupted")
    gemini_cache.write_cache("e", status="running")

    incomplete = gemini_cache.list_incomplete()
    ids = sorted(c["job_id"] for c in incomplete)
    assert ids == ["a", "d", "e"]


def test_list_incomplete_empty_dir():
    assert gemini_cache.list_incomplete() == []


def test_delete_cache_is_idempotent():
    gemini_cache.write_cache("del1", status="running")
    assert gemini_cache.read_cache("del1") is not None
    gemini_cache.delete_cache("del1")
    assert gemini_cache.read_cache("del1") is None
    # Second delete must not raise
    gemini_cache.delete_cache("del1")
    gemini_cache.delete_cache("never-existed")


def test_atomic_write_partial_tmp_is_invisible(_isolated_cache):
    """A torn .tmp file from a crashed write must not be visible to read_cache."""
    job_id = "torn1"
    # Simulate a crash mid-write: only a partial .tmp on disk, no final .json.
    tmp_path = _isolated_cache / f"{job_id}.json.tmp"
    tmp_path.write_text('{"job_id": "torn1", "status": "runnin')  # truncated JSON
    # read_cache should NOT see this — it only reads the final .json path.
    assert gemini_cache.read_cache(job_id) is None
    # And list_incomplete must not pick it up either.
    assert gemini_cache.list_incomplete() == []


def test_atomic_write_uses_rename(_isolated_cache):
    """After a successful write, only the final .json should remain (no .tmp)."""
    gemini_cache.write_cache("clean1", status="running")
    files = sorted(p.name for p in _isolated_cache.iterdir())
    assert files == ["clean1.json"]


def test_corrupt_json_returns_none(_isolated_cache):
    """A corrupt cache file should not crash readers."""
    (_isolated_cache / "bad.json").write_text("{not valid json")
    assert gemini_cache.read_cache("bad") is None
    # list_incomplete should silently skip corrupt files
    gemini_cache.write_cache("good", status="running")
    incomplete = gemini_cache.list_incomplete()
    assert [c["job_id"] for c in incomplete] == ["good"]


def test_append_completed_step_idempotent():
    gemini_cache.write_cache("steps1", status="running", completed_steps=[])
    gemini_cache.append_completed_step("steps1", "pdf_uploaded")
    gemini_cache.append_completed_step("steps1", "gemini_called")
    gemini_cache.append_completed_step("steps1", "pdf_uploaded")  # duplicate
    out = gemini_cache.read_cache("steps1")
    assert out["completed_steps"] == ["pdf_uploaded", "gemini_called"]


def test_cache_path_under_cache_dir(_isolated_cache):
    p = gemini_cache.cache_path("xyz")
    assert p.parent == _isolated_cache
    assert p.name == "xyz.json"
