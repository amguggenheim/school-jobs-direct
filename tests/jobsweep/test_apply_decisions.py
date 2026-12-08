"""Tests for the swipe-review merge (jobsweep.apply_decisions).

Everything here runs against tmp files; the real decisions file is never
touched. The merge is the persistence half of the review UI: the page
exports decisions, this module is what actually writes them.
"""
from __future__ import annotations

import json

import pytest

from jobsweep.apply_decisions import (
    ExportError,
    merge_decisions,
    validate_export,
)


def _export(*items):
    return {"reviewed_at": "2026-12-08T10:00:00", "decisions": list(items)}


def _item(title, verdict, family=None, bucket="district_admin", reason="near miss"):
    item = {"title": title, "verdict": verdict, "bucket": bucket, "reason": reason}
    if family is not None:
        item["family"] = family
    return item


def test_merge_adds_normalized_keys(tmp_path):
    path = tmp_path / "decisions.json"
    summary = merge_decisions(path, validate_export(_export(
        _item("Director of English Curriculum!!", "target", family="english_ci"),
        _item("OFFICER, CAMPUS SAFETY", "other"),
    )), "2026-12-08")
    assert summary["added"] == ["director of english curriculum", "officer campus safety"]
    assert summary["conflicts"] == [] and summary["unchanged"] == []
    data = json.loads(path.read_text())
    assert data["director of english curriculum"]["verdict"] == "target"
    assert data["director of english curriculum"]["family"] == "english_ci"
    assert data["director of english curriculum"]["date"] == "2026-12-08"
    assert data["officer campus safety"]["verdict"] == "other"
    assert "family" not in data["officer campus safety"]
    assert data["officer campus safety"]["reason"].startswith("reviewed 2026-12-08")


def test_merge_is_idempotent(tmp_path):
    path = tmp_path / "decisions.json"
    items = validate_export(_export(_item("Equity Coordinator", "target", family="equity")))
    merge_decisions(path, items, "2026-12-08")
    again = merge_decisions(path, items, "2026-12-09")
    assert again["added"] == [] and again["unchanged"] == ["equity coordinator"]
    assert json.loads(path.read_text())["equity coordinator"]["date"] == "2026-12-08"


def test_conflict_skipped_unless_forced(tmp_path):
    path = tmp_path / "decisions.json"
    path.write_text(json.dumps({
        "director of equity": {"verdict": "other", "bucket": "district_admin",
                               "reason": "recorded", "date": "2026-12-07"},
    }))
    items = validate_export(_export(_item("Director of Equity", "target", family="equity")))
    blocked = merge_decisions(path, items, "2026-12-08")
    assert blocked["conflicts"] == ["director of equity"]
    assert json.loads(path.read_text())["director of equity"]["verdict"] == "other"
    forced = merge_decisions(path, items, "2026-12-08", force=True)
    assert forced["updated"] == ["director of equity"]
    assert json.loads(path.read_text())["director of equity"]["verdict"] == "target"


def test_dry_run_writes_nothing(tmp_path):
    path = tmp_path / "decisions.json"
    summary = merge_decisions(path, validate_export(_export(
        _item("Instructional Coach", "target", family="coaching"))),
        "2026-12-08", dry_run=True)
    assert summary["added"] == ["instructional coach"]
    assert not path.exists()


def test_invalid_export_rejected():
    with pytest.raises(ExportError):
        validate_export({"decisions": [{"title": "X", "verdict": "maybe"}]})
    with pytest.raises(ExportError):
        validate_export({"decisions": [{"title": "X", "verdict": "target", "family": "nope"}]})
    with pytest.raises(ExportError):
        validate_export({"decisions": [{"title": "   ", "verdict": "other"}]})
    with pytest.raises(ExportError):
        validate_export({"decisions": [
            _item("Dean of Students", "target"),
            _item("dean of students", "other"),
        ]})
    with pytest.raises(ExportError):
        validate_export({"nope": []})


def test_merge_applies_on_next_sweep(tmp_path):
    """A merged target decision actually flips the classifier's verdict."""
    from jobsweep.decisions import clear_decisions_cache
    from jobsweep.target import resolve_verdict, target_decision_with_family

    path = tmp_path / "decisions.json"
    merge_decisions(path, validate_export(_export(
        _item("Coordinator, Restorative Practice", "target", family="discipline_culture"))),
        "2026-12-08")
    clear_decisions_cache()
    from jobsweep.decisions import load_decisions
    decisions = load_decisions(path)
    verdict = resolve_verdict("Coordinator, Restorative Practice", decisions=decisions)
    match, _why, family = target_decision_with_family(
        "Coordinator, Restorative Practice", verdict, decisions=decisions)
    assert match and family == "discipline_culture"


def test_cli_round_trip(tmp_path, capsys):
    from jobsweep.apply_decisions import main

    export = tmp_path / "review.json"
    export.write_text(json.dumps(_export(
        _item("Director of English Curriculum", "target", family="english_ci"))))
    decisions = tmp_path / "decisions.json"
    assert main([str(export), "--decisions", str(decisions)]) == 0
    out = capsys.readouterr().out
    assert "1 added" in out
    assert json.loads(decisions.read_text())["director of english curriculum"]["verdict"] == "target"
    assert main([str(export), "--decisions", str(decisions), "--dry-run"]) == 0
    assert "1 unchanged" in capsys.readouterr().out
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"decisions": [{"title": "X", "verdict": "nope"}]}))
    assert main([str(bad), "--decisions", str(decisions)]) == 2
