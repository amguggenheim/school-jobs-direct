"""Tests for `web/lifecycle.py` — the boot/scheduling/scrape-cycle module.

Most functions read/write module-level globals (`_db`, `_scheduler`, etc.),
so tests inject mocks via the public `init()` helper or by patching the
attributes directly.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from web import lifecycle
from web.services.scrape_orchestrator import ScrapeResult


# ── Helpers ────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _reset_module_state():
    """Reset module-level globals after each test."""
    yield
    lifecycle._db = None
    lifecycle._scrape_orchestrator = None
    lifecycle._email_service = None
    lifecycle._job_tracker = None
    lifecycle._last_scrape_result = None
    lifecycle._last_scrape_timestamp = None
    lifecycle._scrape_running = False
    lifecycle._scheduler = None


def _make_result(**overrides) -> ScrapeResult:
    r = ScrapeResult()
    r.total_new_jobs = overrides.get("total_new_jobs", 5)
    r.excluded_jobs = overrides.get("excluded_jobs", [])
    r.missing_location_jobs = overrides.get("missing_location_jobs", [])
    r.zero_job_districts = overrides.get("zero_job_districts", [])
    r.district_job_counts = overrides.get("district_job_counts", {})
    r.district_scrapers = overrides.get("district_scrapers", {})
    r.stale_districts = overrides.get("stale_districts", [])
    r.auto_disabled_districts = overrides.get("auto_disabled_districts", [])
    r.url_updated_districts = overrides.get("url_updated_districts", [])
    r.prev_counts = overrides.get("prev_counts", {})
    r.district_errors = overrides.get("district_errors", {})
    r.skipped_districts = overrides.get("skipped_districts", [])
    return r


# ── init() ─────────────────────────────────────────────────────────────────

def test_init_sets_module_globals():
    db, orch, email, tracker = MagicMock(), MagicMock(), MagicMock(), MagicMock()
    lifecycle.init(db, orch, email, tracker)
    assert lifecycle._db is db
    assert lifecycle._scrape_orchestrator is orch
    assert lifecycle._email_service is email
    assert lifecycle._job_tracker is tracker


# ── _scrape_result_to_dict / _dict_to_scrape_result ────────────────────────

def test_scrape_result_serialization_roundtrip():
    r = _make_result(
        total_new_jobs=12,
        excluded_jobs=[("Sub", "DistA", "matched_substitute")],
        missing_location_jobs=[("T", "DistA")],
        zero_job_districts=["DistB"],
        stale_districts=[("DistC", 10, 5)],
        url_updated_districts=[("DistD", "http://old", "http://new")],
        district_job_counts={"DistA": 7},
        prev_counts={"DistA": 5},
    )
    d = lifecycle._scrape_result_to_dict(r, "2026-04-26T00:00:00Z")
    assert d["timestamp"] == "2026-04-26T00:00:00Z"
    assert d["total_new_jobs"] == 12
    assert d["excluded_jobs"] == [["Sub", "DistA", "matched_substitute"]]
    # Round-trip
    r2 = lifecycle._dict_to_scrape_result(d)
    assert r2.total_new_jobs == 12
    assert r2.excluded_jobs == [("Sub", "DistA", "matched_substitute")]
    assert r2.stale_districts == [("DistC", 10, 5)]
    assert r2.url_updated_districts == [("DistD", "http://old", "http://new")]


def test_dict_to_scrape_result_handles_missing_keys():
    """Older persisted dicts may lack newer fields — defaults must apply."""
    r = lifecycle._dict_to_scrape_result({})
    assert r.total_new_jobs == 0
    assert r.excluded_jobs == []
    assert r.skipped_districts == []


# ── _infer_portal_type ─────────────────────────────────────────────────────

@pytest.mark.parametrize("portal,expected", [
    ({"boarddocs_url": "https://x", "diligent_url": "", "boardbook_url": ""}, "boarddocs"),
    ({"boarddocs_url": "", "diligent_url": "https://y", "boardbook_url": ""}, "diligent"),
    ({"boarddocs_url": "", "diligent_url": "", "boardbook_url": "https://z"}, "boardbook"),
    ({"boarddocs_url": "", "diligent_url": "", "boardbook_url": ""}, ""),
    # Boarddocs takes priority when multiple are set
    ({"boarddocs_url": "https://a", "diligent_url": "https://b"}, "boarddocs"),
])
def test_infer_portal_type(portal, expected):
    assert lifecycle._infer_portal_type(portal) == expected


# ── _match_csv_portal ──────────────────────────────────────────────────────

def test_match_csv_portal_exact_lowercase_match():
    csv_data = {"adams 12": {"domain": "adams12.org"}}
    assert lifecycle._match_csv_portal("Adams 12", csv_data) == {"domain": "adams12.org"}


def test_match_csv_portal_via_alias_lookup():
    """If the YAML name doesn't appear directly in csv, fall back to
    `_CSV_TO_YAML_NAME` for cross-referencing."""
    fake_alias_map = {"adams_12_5_star": "Adams 12"}
    csv_data = {"adams_12_5_star": {"domain": "adams12.org"}}
    with patch.object(lifecycle, "_CSV_TO_YAML_NAME", fake_alias_map):
        result = lifecycle._match_csv_portal("Adams 12", csv_data)
    assert result == {"domain": "adams12.org"}


def test_match_csv_portal_no_match_returns_empty():
    assert lifecycle._match_csv_portal("Unknown SD", {}) == {}


# ── _validate_applitrack_urls ──────────────────────────────────────────────

def test_validate_applitrack_urls_valid_passes_silent(caplog):
    districts = {
        "DistA": {"scraper": "applitrack", "url": "https://www.applitrack.com/foo/onlineapp/"},
        "DistB": {"scraper": "applitrack", "url": "https://east.applitrack.com/x/"},
    }
    with caplog.at_level("WARNING", logger="school_jobs_direct"):
        lifecycle._validate_applitrack_urls(districts)
    # No warnings expected
    assert not any("MISCONFIGURED" in rec.message for rec in caplog.records)


def test_validate_applitrack_urls_warns_on_wrong_domain(caplog):
    districts = {
        "DistA": {"scraper": "applitrack", "url": "https://example.com/foo"},
    }
    with caplog.at_level("WARNING", logger="school_jobs_direct"):
        lifecycle._validate_applitrack_urls(districts)
    assert any("MISCONFIGURED" in rec.message for rec in caplog.records)


def test_validate_applitrack_urls_skips_other_scrapers(caplog):
    districts = {
        "DistA": {"scraper": "redrover", "url": "https://anywhere.com"},
    }
    with caplog.at_level("WARNING", logger="school_jobs_direct"):
        lifecycle._validate_applitrack_urls(districts)
    assert not any("MISCONFIGURED" in rec.message for rec in caplog.records)


# ── purge_excluded_jobs ────────────────────────────────────────────────────

def test_purge_excluded_jobs_runs_delete_when_exclusions_exist():
    db = MagicMock()
    cur = MagicMock()
    cur.rowcount = 5
    ctx = MagicMock()
    ctx.__enter__ = lambda s: cur
    ctx.__exit__ = MagicMock(return_value=False)
    db._cursor.return_value = ctx
    lifecycle._db = db

    fake_titles = {"_exclusions": ["substitute", "custodian"]}
    with (
        patch("utils.config_loader.load_job_titles", return_value=fake_titles),
        patch("utils.text_match._ALLOWLIST", ["teacher of the deaf"]),
    ):
        lifecycle.purge_excluded_jobs()

    assert cur.execute.called
    sql = cur.execute.call_args[0][0]
    assert "DELETE FROM jobs" in sql
    assert "LOWER(title) LIKE" in sql
    # Allowlist clause should be present
    assert "NOT LIKE" in sql


def test_purge_excluded_jobs_returns_early_when_no_exclusions():
    db = MagicMock()
    lifecycle._db = db
    with patch("utils.config_loader.load_job_titles", return_value={"_exclusions": []}):
        lifecycle.purge_excluded_jobs()
    db._cursor.assert_not_called()


# ── _schedule_auto_retry ───────────────────────────────────────────────────

def test_schedule_auto_retry_skips_when_no_errors():
    sched = MagicMock()
    lifecycle._scheduler = sched
    result = _make_result(district_errors={})
    lifecycle._schedule_auto_retry(result)
    sched.add_job.assert_not_called()


def test_schedule_auto_retry_skips_synthetic_districts():
    """Districts whose name starts with '__' are circuit-breaker rows."""
    sched = MagicMock()
    lifecycle._scheduler = sched
    result = _make_result(district_errors={"__circuit__": "broken"})
    lifecycle._schedule_auto_retry(result)
    sched.add_job.assert_not_called()


def test_schedule_auto_retry_skips_when_scheduler_is_none():
    lifecycle._scheduler = None
    result = _make_result(district_errors={"DistA": "timeout"})
    # Should not raise
    lifecycle._schedule_auto_retry(result)


def test_schedule_auto_retry_books_a_date_job():
    sched = MagicMock()
    lifecycle._scheduler = sched
    result = _make_result(district_errors={"DistA": "timeout", "DistB": "503"})
    lifecycle._schedule_auto_retry(result)
    sched.add_job.assert_called_once()
    args, kwargs = sched.add_job.call_args
    # second positional or 'trigger' kwarg should be 'date'
    assert "date" in (list(args) + list(kwargs.values()))


def test_schedule_auto_retry_swallows_scheduler_error():
    sched = MagicMock()
    sched.add_job.side_effect = RuntimeError("scheduler dead")
    lifecycle._scheduler = sched
    result = _make_result(district_errors={"DistA": "timeout"})
    # Should not raise
    lifecycle._schedule_auto_retry(result)


# ── auto_repair_probe ──────────────────────────────────────────────────────

def test_auto_repair_probe_no_repair_list_returns_early():
    db = MagicMock()
    db.get_districts_needing_repair.return_value = []
    lifecycle._db = db
    lifecycle._scrape_orchestrator = MagicMock()
    lifecycle.auto_repair_probe()
    lifecycle._scrape_orchestrator.scrape_single.assert_not_called()


def test_auto_repair_probe_clears_repair_when_jobs_recovered():
    db = MagicMock()
    db.get_districts_needing_repair.return_value = ["DistA"]
    lifecycle._db = db

    orch = MagicMock()
    res = _make_result(
        district_job_counts={"DistA": 17},
        district_errors={},
    )
    orch.scrape_single.return_value = res
    lifecycle._scrape_orchestrator = orch

    lifecycle.auto_repair_probe()

    db.set_district_needs_repair.assert_called_once_with("DistA", False)
    db.set_district_active.assert_called_once_with("DistA", True)


def test_auto_repair_probe_keeps_broken_when_zero_jobs():
    db = MagicMock()
    db.get_districts_needing_repair.return_value = ["DistA"]
    lifecycle._db = db

    orch = MagicMock()
    res = _make_result(
        district_job_counts={"DistA": 0},
        district_errors={"DistA": "still broken"},
    )
    orch.scrape_single.return_value = res
    lifecycle._scrape_orchestrator = orch

    lifecycle.auto_repair_probe()

    db.set_district_needs_repair.assert_not_called()
    db.set_district_active.assert_not_called()


def test_auto_repair_probe_swallows_scrape_failure():
    db = MagicMock()
    db.get_districts_needing_repair.return_value = ["DistA"]
    lifecycle._db = db
    orch = MagicMock()
    orch.scrape_single.side_effect = RuntimeError("scrape exploded")
    lifecycle._scrape_orchestrator = orch

    # Should not raise
    lifecycle.auto_repair_probe()


def test_auto_repair_probe_swallows_repair_query_failure():
    db = MagicMock()
    db.get_districts_needing_repair.side_effect = RuntimeError("db error")
    lifecycle._db = db
    # Should not raise
    lifecycle.auto_repair_probe()


# ── run_scrape ─────────────────────────────────────────────────────────────

def test_run_scrape_no_op_when_already_running():
    lifecycle._scrape_running = True
    orch = MagicMock()
    lifecycle._scrape_orchestrator = orch
    lifecycle.run_scrape()
    orch.run_scrape.assert_not_called()


def test_run_scrape_releases_lock_even_when_orchestrator_raises():
    lifecycle._scrape_running = False
    orch = MagicMock()
    orch.run_scrape.side_effect = RuntimeError("scrape boom")
    lifecycle._scrape_orchestrator = orch

    with pytest.raises(RuntimeError):
        lifecycle.run_scrape()
    assert lifecycle._scrape_running is False


def test_run_scrape_persists_summary_and_clears_cache():
    """Happy-path: result populated, summary persisted, cache cleared."""
    db = MagicMock()
    db.get_aged_out_jobs.return_value = []
    db.get_all_subscribers.return_value = []
    lifecycle._db = db

    orch = MagicMock()
    res = _make_result(district_job_counts={"DistA": 3})
    orch.run_scrape.return_value = res
    lifecycle._scrape_orchestrator = orch

    email = MagicMock()
    lifecycle._email_service = email

    with patch("web.cache._cache_clear") as cache_clear:
        lifecycle.run_scrape()

    assert lifecycle._last_scrape_result is res
    assert lifecycle._last_scrape_timestamp is not None
    db.save_scrape_summary.assert_called_once()
    cache_clear.assert_called_once()
    email.send_scrape_audit_email.assert_called_once()
