"""Tests for Artemis architecture improvements:

  1. Unified score thresholds (CLI vs web pull from artemis.config)
  2. Per-district disabled scrapers
  3. Domain reachability check at startup
  4. Per-source telemetry (artemis_source_runs)
  5. Freshness skipping via --skip-fresh

We mock both the network (requests) and the DB (PostgresDB._cursor) so the
tests run with no live infrastructure — same pattern as
tests/test_postgres_db_zombie_sweep.py.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from artemis import config as cfg
from artemis import main as art_main


def _cursor_ctx(cur):
    ctx = MagicMock()
    ctx.__enter__ = lambda s: cur
    ctx.__exit__ = MagicMock(return_value=False)
    return ctx


def _make_db():
    from storage.postgres_db import PostgresDB
    with patch.object(PostgresDB, "__init__", return_value=None):
        return PostgresDB()


def _district(**kwargs):
    base = {
        "name": "Test SD",
        "domain": "testsd.edu",
        "boarddocs_url": "",
        "diligent_url": "",
        "boardbook_url": "",
        "website_url": "https://testsd.edu",
        "portal_type": None,
    }
    base.update(kwargs)
    return base


# =============================================================================
# 1. Unified score thresholds
# =============================================================================

class TestUnifiedScoreThresholds:
    def test_config_defines_both_thresholds(self):
        assert hasattr(cfg, "MIN_DOWNLOAD_SCORE")
        assert hasattr(cfg, "WEB_DISCOVER_MIN_SCORE")

    def test_thresholds_intentionally_different(self):
        # CLI is more selective than web review.
        assert cfg.MIN_DOWNLOAD_SCORE > cfg.WEB_DISCOVER_MIN_SCORE

    def test_web_route_imports_from_config(self):
        """web/routes/artemis.py must pull WEB threshold from artemis.config —
        not hardcode 100 — so the two stay in sync."""
        from web.routes import artemis as wart
        assert wart._WEB_MIN_SCORE == cfg.WEB_DISCOVER_MIN_SCORE
        assert wart._CLI_MIN_SCORE == cfg.MIN_DOWNLOAD_SCORE


# =============================================================================
# 2. Per-district disabled scrapers
# =============================================================================

class TestDisabledScrapers:
    def test_get_disabled_scrapers_parses_csv(self):
        db = _make_db()
        cur = MagicMock()
        cur.fetchone.return_value = ("wayback,ddg",)
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            result = db.get_disabled_scrapers("Foo SD")
        assert result == ["wayback", "ddg"]

    def test_get_disabled_scrapers_empty(self):
        db = _make_db()
        cur = MagicMock()
        cur.fetchone.return_value = ("",)
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            assert db.get_disabled_scrapers("Foo SD") == []

    def test_get_disabled_scrapers_no_row(self):
        db = _make_db()
        cur = MagicMock()
        cur.fetchone.return_value = None
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            assert db.get_disabled_scrapers("Foo SD") == []

    def test_set_disabled_scrapers_writes_csv(self):
        db = _make_db()
        cur = MagicMock()
        cur.rowcount = 1
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            ok = db.set_disabled_scrapers("Foo SD", ["wayback", "bing"])
        assert ok is True
        sql, params = cur.execute.call_args[0]
        assert "UPDATE districts" in sql
        assert "disabled_scrapers" in sql
        assert params == ("wayback,bing", "Foo SD")

    def test_run_district_skips_disabled_scrapers(self):
        """If wayback is disabled for a district, wayback.discover must not be called."""
        manifest = MagicMock()
        d = _district()
        with (
            patch.object(art_main, "_disabled_scrapers_for", return_value={"wayback"}),
            patch.object(art_main, "_check_domain_reachable"),
            patch.object(art_main, "_record_source_run"),
            patch("artemis.scrapers.wayback.discover") as mock_wb,
            patch("artemis.scrapers.direct_crawl.discover", return_value=[]),
            patch("requests.Session"),
        ):
            art_main.run_district(
                d, manifest, scrapers=["wayback", "direct"],
                dry_run=False, vault_root=Path("/tmp/test_vault"),
            )
        mock_wb.assert_not_called()

    def test_run_district_for_web_skips_disabled_scrapers(self):
        d = _district()
        with (
            patch.object(art_main, "_disabled_scrapers_for", return_value={"ddg"}),
            patch.object(art_main, "_check_domain_reachable"),
            patch.object(art_main, "_record_source_run"),
            patch("artemis.scrapers.ddg_search.discover") as mock_ddg,
            patch("artemis.scrapers.direct_crawl.discover", return_value=[]),
            patch("requests.Session"),
        ):
            art_main.run_district_for_web(d, scrapers=["ddg", "direct"])
        mock_ddg.assert_not_called()


# =============================================================================
# 3. Domain reachability check
# =============================================================================

class TestDomainReachability:
    def test_unreachable_domain_logs_warning(self, caplog):
        with patch("requests.head", side_effect=ConnectionError("DNS fail")):
            with caplog.at_level(logging.WARNING, logger="artemis"):
                art_main._check_domain_reachable("Test SD", "https://testsd.edu")
        # Either logged via WARNING level
        assert any("unreachable" in r.message.lower() for r in caplog.records)

    def test_5xx_response_logs_warning(self, caplog):
        resp = MagicMock()
        resp.status_code = 503
        with patch("requests.head", return_value=resp):
            with caplog.at_level(logging.WARNING, logger="artemis"):
                art_main._check_domain_reachable("Test SD", "https://testsd.edu")
        assert any("503" in r.message or "unreachable" in r.message.lower()
                   for r in caplog.records)

    def test_2xx_response_no_warning(self, caplog):
        resp = MagicMock()
        resp.status_code = 200
        with patch("requests.head", return_value=resp):
            with caplog.at_level(logging.WARNING, logger="artemis"):
                art_main._check_domain_reachable("Test SD", "https://testsd.edu")
        assert not any("unreachable" in r.message.lower() for r in caplog.records)

    def test_empty_url_is_noop(self):
        # No exception even with no requests patch — function must early-return.
        art_main._check_domain_reachable("Test SD", "")

    def test_run_district_invokes_reachability_check(self):
        manifest = MagicMock()
        with (
            patch.object(art_main, "_check_domain_reachable") as mock_check,
            patch.object(art_main, "_disabled_scrapers_for", return_value=set()),
            patch.object(art_main, "_record_source_run"),
            patch("artemis.scrapers.direct_crawl.discover", return_value=[]),
            patch("requests.Session"),
        ):
            art_main.run_district(
                _district(), manifest, scrapers=["direct"],
                dry_run=False, vault_root=Path("/tmp/test_vault"),
            )
        mock_check.assert_called_once()


# =============================================================================
# 4. Per-source telemetry
# =============================================================================

class TestSourceTelemetry:
    def test_record_artemis_source_run_inserts(self):
        db = _make_db()
        cur = MagicMock()
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            db.record_artemis_source_run(
                "Foo SD", "wayback",
                candidates_found=3,
                candidates_downloaded=1,
                duration_ms=1234,
                status="ok",
                error_message="",
            )
        sql, params = cur.execute.call_args[0]
        assert "INSERT INTO artemis_source_runs" in sql
        assert params == ("Foo SD", "wayback", 3, 1, 1234, "ok", "")

    def test_run_scout_records_success(self):
        with patch.object(art_main, "_record_source_run") as mock_rec:
            cands = art_main._run_scout(
                "Foo SD", "wayback",
                lambda *a, **kw: [{"url": "x"}, {"url": "y"}],
            )
        assert len(cands) == 2
        kwargs = mock_rec.call_args.kwargs
        assert kwargs["candidates_found"] == 2
        assert kwargs["status"] == "ok"

    def test_run_scout_records_error(self):
        def boom(*a, **kw):
            raise RuntimeError("boom")
        with patch.object(art_main, "_record_source_run") as mock_rec:
            cands = art_main._run_scout("Foo SD", "wayback", boom)
        assert cands == []
        kwargs = mock_rec.call_args.kwargs
        assert kwargs["status"] == "error"
        assert "boom" in kwargs["error_message"]

    def test_get_artemis_source_stats_query(self):
        db = _make_db()
        cur = MagicMock()
        cur.description = [("district_name",), ("scraper",), ("attempts",),
                           ("ok_count",), ("error_count",), ("total_candidates",),
                           ("total_downloaded",), ("avg_duration_ms",), ("last_run_at",)]
        cur.fetchall.return_value = []
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            db.get_artemis_source_stats(district_name="Foo SD", days=30)
        sql = cur.execute.call_args[0][0]
        assert "FROM artemis_source_runs" in sql
        assert "GROUP BY" in sql.upper()


# =============================================================================
# 5. Freshness skipping (--skip-fresh)
# =============================================================================

class TestFreshnessSkip:
    def test_mark_artemis_success_stamps_now(self):
        db = _make_db()
        cur = MagicMock()
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            db.mark_artemis_success("Foo SD")
        sql, params = cur.execute.call_args[0]
        assert "last_artemis_success_at = NOW()" in sql
        assert params == ("Foo SD",)

    def test_get_last_artemis_success_returns_timestamp(self):
        db = _make_db()
        cur = MagicMock()
        ts = datetime.now(timezone.utc)
        cur.fetchone.return_value = (ts,)
        with patch.object(db, "_cursor", return_value=_cursor_ctx(cur)):
            result = db.get_last_artemis_success("Foo SD")
        assert result == ts

    def test_skip_fresh_filters_recent_districts(self):
        """When --skip-fresh is set, districts with last_artemis_success_at
        within 60d should be skipped before run_district is called."""
        recent = datetime.now(timezone.utc) - timedelta(days=10)
        old = datetime.now(timezone.utc) - timedelta(days=120)

        # Mock the DB used by main()
        fake_db = MagicMock()
        fake_db.get_last_artemis_success.side_effect = lambda name: {
            "Recent SD": recent,
            "Old SD": old,
        }.get(name)

        districts = [
            _district(name="Recent SD"),
            _district(name="Old SD"),
        ]

        captured: list[str] = []

        def fake_run_district(d, manifest, scrapers, dry_run, vault_root=None):
            captured.append(d["name"])
            return {}

        with (
            patch.object(art_main, "load_districts", return_value=districts),
            patch.object(art_main, "_get_db", return_value=fake_db),
            patch.object(art_main, "run_district", side_effect=fake_run_district),
            patch.object(art_main, "setup_logger") as mock_log,
            patch("artemis.utils.blacklist.Blacklist"),
            patch("artemis.utils.downloader.set_blacklist"),
            patch("artemis.utils.manifest.Manifest"),
        ):
            mock_log.return_value = logging.getLogger("artemis")
            art_main.main(["--skip-fresh", "--scrapers", "direct"])

        assert "Old SD" in captured
        assert "Recent SD" not in captured

    def test_default_runs_everything(self):
        """Without --skip-fresh, all districts run regardless of timestamp."""
        recent = datetime.now(timezone.utc) - timedelta(days=10)
        fake_db = MagicMock()
        fake_db.get_last_artemis_success.return_value = recent

        districts = [_district(name="Recent SD")]
        captured: list[str] = []

        def fake_run_district(d, manifest, scrapers, dry_run, vault_root=None):
            captured.append(d["name"])
            return {}

        with (
            patch.object(art_main, "load_districts", return_value=districts),
            patch.object(art_main, "_get_db", return_value=fake_db),
            patch.object(art_main, "run_district", side_effect=fake_run_district),
            patch.object(art_main, "setup_logger") as mock_log,
            patch("artemis.utils.blacklist.Blacklist"),
            patch("artemis.utils.downloader.set_blacklist"),
            patch("artemis.utils.manifest.Manifest"),
        ):
            mock_log.return_value = logging.getLogger("artemis")
            art_main.main(["--scrapers", "direct"])

        assert "Recent SD" in captured


# =============================================================================
# 6. google_search rip-out
# =============================================================================

class TestGoogleSearchRippedOut:
    def test_google_search_module_is_gone(self):
        """The retired google_search scraper must not be importable."""
        import sys
        # Drop any cached entry to force a fresh resolution.
        sys.modules.pop("artemis.scrapers.google_search", None)
        with pytest.raises(ImportError):
            from artemis.scrapers import google_search  # noqa: F401

    def test_main_choices_exclude_google(self):
        """`--scrapers google` must not be a valid CLI choice."""
        import argparse
        with pytest.raises(SystemExit):
            with patch.object(art_main, "load_districts", return_value=[]):
                art_main.main(["--scrapers", "google"])

    def test_config_has_no_google_constants(self):
        """config.py should not expose google-search-specific names anymore."""
        for name in ("GOOGLE_SEARCH_TERMS", "GOOGLE_DELAY_S", "GOOGLE_MAX_RESULTS"):
            assert not hasattr(cfg, name), f"{name} should be removed from config"


# =============================================================================
# 7. Auto-submit pipeline (new PDF discovered → wizard extraction queued)
# =============================================================================

class TestAutoSubmitPipeline:
    def test_bulk_dig_auto_submit_default_true_for_cron(self):
        """The bulk dig endpoint accepts auto_submit; cron paths default True
        by passing it explicitly. The endpoint preserves whatever caller sends."""
        from web.routes import artemis as wart
        # Just confirm the endpoint reads `auto_submit` from the request body.
        import inspect
        src = inspect.getsource(wart.bulk_dig_start)
        assert 'auto_submit' in src
        assert 'body.get("auto_submit"' in src

    def test_run_district_records_telemetry_for_each_scraper(self):
        """Per-source telemetry rows must appear for each attempted scraper."""
        manifest = MagicMock()
        recorded: list = []

        def _record(name, scraper, **kwargs):
            recorded.append((name, scraper, kwargs.get("status")))

        with (
            patch.object(art_main, "_disabled_scrapers_for", return_value=set()),
            patch.object(art_main, "_check_domain_reachable"),
            patch.object(art_main, "_record_source_run", side_effect=_record),
            patch("artemis.scrapers.direct_crawl.discover", return_value=[]),
            patch("requests.Session"),
        ):
            art_main.run_district(
                _district(), manifest, scrapers=["direct"],
                dry_run=False, vault_root=Path("/tmp/test_vault"),
            )

        scrapers_recorded = {row[1] for row in recorded}
        assert "direct" in scrapers_recorded
