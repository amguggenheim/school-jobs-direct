"""Recorded decisions: the replay test.

Every entry in data/jobsweep_decisions.json must still produce its recorded
verdict through the full pipeline (resolve_verdict + target_decision). If a
later change to the word tables silently re-drops a title Aaron already
ruled on, this fails loudly instead.

The decisions file is local-only review data (gitignored, like the
seen-state); the file-level tests skip when it is absent, exactly like the
CPS harvest tests in test_fable_review.py. The override-beats-tables test
below needs no file at all.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from jobsweep.decisions import (
    clear_decisions_cache,
    load_decisions,
)
from jobsweep.target import resolve_verdict, target_decision_with_family

DECISIONS_PATH = Path(__file__).resolve().parents[2] / "data" / "jobsweep_decisions.json"


def _load_or_skip():
    if not DECISIONS_PATH.exists():
        pytest.skip("data/jobsweep_decisions.json not on this machine")
    clear_decisions_cache()
    return load_decisions(DECISIONS_PATH)


def test_decisions_file_is_valid():
    decisions = _load_or_skip()
    assert decisions, "decisions file is empty"
    for key, entry in decisions.items():
        assert entry["verdict"] in ("target", "other", "drop"), (key, entry)
        assert entry.get("reason"), (key, entry)
        assert entry.get("date"), (key, entry)


@pytest.mark.parametrize("key", list(json.loads(DECISIONS_PATH.read_text()).keys())
                         if DECISIONS_PATH.exists() else [])
def test_recorded_decision_replays(key):
    """The full pipeline still produces the recorded verdict for this title."""
    decisions = _load_or_skip()
    entry = decisions[key]
    verdict = resolve_verdict(key, decisions=decisions)
    if entry["verdict"] == "drop":
        assert not verdict.get("keep"), (key, verdict)
        return
    assert verdict.get("keep"), (key, verdict)
    match, _why, family = target_decision_with_family(key, verdict, decisions=decisions)
    if entry["verdict"] == "target":
        assert match, (key, _why)
        if entry.get("family"):
            assert family == entry["family"], (key, family, entry["family"])
    else:
        assert not match, (key, _why)


def test_decision_overrides_tables():
    """An override beats the word tables in both directions.

    "Director of Underwater Basket Weaving" is dropped by the tables (a
    leadership noun over an unrecognized domain) and "Assistant Principal"
    is a target by the tables; a recorded decision flips each.
    """
    decisions = {
        "director of underwater basket weaving": {
            "verdict": "target", "bucket": "district_admin",
            "family": "english_ci", "reason": "test override", "date": "2026-12-07",
        },
        "assistant principal": {
            "verdict": "drop", "bucket": "excluded",
            "reason": "test override", "date": "2026-12-07",
        },
    }
    verdict = resolve_verdict("Director of Underwater Basket Weaving", decisions=decisions)
    assert verdict.get("keep")
    match, _why, family = target_decision_with_family(
        "Director of Underwater Basket Weaving", verdict, decisions=decisions)
    assert match and family == "english_ci"

    assert not resolve_verdict("Assistant Principal", decisions=decisions).get("keep")


def test_missing_decisions_file_is_empty():
    assert load_decisions("/nonexistent/jobsweep_decisions.json") == {}


def test_decisions_disabled_with_empty_dict():
    """Passing {} disables overrides: the bare tables decide."""
    verdict = resolve_verdict("TOSA - Administrative", decisions={})
    assert verdict.get("keep")
    match, _why, family = target_decision_with_family(
        "TOSA - Administrative", verdict, decisions={})
    assert match and family == "tosa_admin"
