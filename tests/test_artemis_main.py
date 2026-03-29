"""
Unit tests for artemis/main.py — the bulk PDF acquisition orchestrator.

All filesystem, network, and scraper calls are mocked.
"""
from __future__ import annotations

import sys
import csv
import io
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

import artemis.main as main_mod
from artemis.main import _dna_check, _fuzzy_match_district, load_districts, run_district, run_district_for_web


# =============================================================================
# _dna_check
# =============================================================================

class TestDnaCheck:
    def test_boarddocs_url_sets_portal_type(self):
        d = {"name": "DPS", "boarddocs_url": "https://go.boarddocs.com/co/dps/Board.nsf",
             "diligent_url": "", "boardbook_url": ""}
        result = _dna_check(d)
        assert result["portal_type"] == "boarddocs"

    def test_diligent_url_sets_portal_type(self):
        d = {"name": "DPS", "boarddocs_url": "",
             "diligent_url": "https://dps.community.highbond.com/Portal",
             "boardbook_url": ""}
        result = _dna_check(d)
        assert result["portal_type"] == "diligent"

    def test_boardbook_url_sets_portal_type(self):
        d = {"name": "DPS", "boarddocs_url": "", "diligent_url": "",
             "boardbook_url": "https://meetings.boardbook.org/Public/Organization/42"}
        result = _dna_check(d)
        assert result["portal_type"] == "boardbook"

    def test_no_url_sets_portal_type_none(self):
        d = {"name": "DPS", "boarddocs_url": "", "diligent_url": "", "boardbook_url": ""}
        result = _dna_check(d)
        assert result["portal_type"] is None

    def test_diligent_in_boarddocs_column_swapped(self):
        """Diligent URL sitting in boarddocs_url column should be moved."""
        d = {
            "name": "DPS",
            "boarddocs_url": "https://dps.community.highbond.com/Portal",
            "diligent_url": "",
            "boardbook_url": "",
        }
        result = _dna_check(d)
        assert result["boarddocs_url"] == ""
        assert "highbond" in result["diligent_url"]
        assert result["portal_type"] == "diligent"

    def test_boarddocs_in_diligent_column_swapped(self):
        """BoardDocs URL sitting in diligent_url column should be moved."""
        d = {
            "name": "DPS",
            "boarddocs_url": "",
            "diligent_url": "https://go.boarddocs.com/co/dps/Board.nsf",
            "boardbook_url": "",
        }
        result = _dna_check(d)
        assert result["diligent_url"] == ""
        assert "boarddocs" in result["boarddocs_url"]

    def test_does_not_mutate_original(self):
        """_dna_check must return a copy, not mutate the input."""
        d = {"name": "X", "boarddocs_url": "", "diligent_url": "", "boardbook_url": ""}
        original_keys = set(d.keys())
        result = _dna_check(d)
        assert set(d.keys()) == original_keys  # original unchanged
        assert "portal_type" in result          # copy gets new key


# =============================================================================
# load_districts
# =============================================================================

class TestLoadDistricts:
    @pytest.fixture(autouse=True)
    def _skip_db(self):
        with patch.object(main_mod, "_load_districts_from_db", return_value=None):
            yield

    def _csv_content(self, rows):
        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=[
            "district", "domain", "boarddocs_url", "diligent_url", "boardbook_url", "website_url"
        ])
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
        return output.getvalue()

    def test_loads_all_districts(self, tmp_path):
        csv_file = tmp_path / "districts.csv"
        csv_file.write_text(self._csv_content([
            {"district": "DPS", "domain": "dpsk12.org", "boarddocs_url": "https://go.boarddocs.com/co/dps/Board.nsf",
             "diligent_url": "", "boardbook_url": "", "website_url": ""},
            {"district": "BVSD", "domain": "bvsd.org", "boarddocs_url": "",
             "diligent_url": "", "boardbook_url": "", "website_url": ""},
        ]))
        with patch.object(main_mod.cfg, "DISTRICTS_CSV", csv_file):
            districts = load_districts()
        assert len(districts) == 2
        assert districts[0]["name"] == "DPS"

    def test_filters_by_only(self, tmp_path):
        csv_file = tmp_path / "districts.csv"
        csv_file.write_text(self._csv_content([
            {"district": "DPS", "domain": "dpsk12.org", "boarddocs_url": "",
             "diligent_url": "", "boardbook_url": "", "website_url": ""},
            {"district": "BVSD", "domain": "bvsd.org", "boarddocs_url": "",
             "diligent_url": "", "boardbook_url": "", "website_url": ""},
        ]))
        with patch.object(main_mod.cfg, "DISTRICTS_CSV", csv_file):
            districts = load_districts(only="BVSD")
        assert len(districts) == 1
        assert districts[0]["name"] == "BVSD"

    def test_skips_empty_name_rows(self, tmp_path):
        csv_file = tmp_path / "districts.csv"
        csv_file.write_text(self._csv_content([
            {"district": "", "domain": "", "boarddocs_url": "",
             "diligent_url": "", "boardbook_url": "", "website_url": ""},
            {"district": "DPS", "domain": "dpsk12.org", "boarddocs_url": "",
             "diligent_url": "", "boardbook_url": "", "website_url": ""},
        ]))
        with patch.object(main_mod.cfg, "DISTRICTS_CSV", csv_file):
            districts = load_districts()
        assert len(districts) == 1

    def test_applies_dna_check(self, tmp_path):
        csv_file = tmp_path / "districts.csv"
        csv_file.write_text(self._csv_content([
            {"district": "DPS", "domain": "dpsk12.org",
             "boarddocs_url": "https://go.boarddocs.com/co/dps/Board.nsf",
             "diligent_url": "", "boardbook_url": "", "website_url": ""},
        ]))
        with patch.object(main_mod.cfg, "DISTRICTS_CSV", csv_file):
            districts = load_districts()
        assert districts[0]["portal_type"] == "boarddocs"

    def test_fuzzy_substring_match(self, tmp_path):
        """'Adams 12' should match 'Adams 12 Five Star' via substring."""
        csv_file = tmp_path / "districts.csv"
        csv_file.write_text(self._csv_content([
            {"district": "Adams 12 Five Star", "domain": "adams12.org",
             "boarddocs_url": "", "diligent_url": "", "boardbook_url": "", "website_url": ""},
            {"district": "BVSD", "domain": "bvsd.org",
             "boarddocs_url": "", "diligent_url": "", "boardbook_url": "", "website_url": ""},
        ]))
        with patch.object(main_mod.cfg, "DISTRICTS_CSV", csv_file):
            districts = load_districts(only="Adams 12")
        assert len(districts) == 1
        assert districts[0]["name"] == "Adams 12 Five Star"

    def test_fuzzy_word_prefix_match(self, tmp_path):
        """'Doug County' should match 'Douglas County SD' via word-prefix."""
        csv_file = tmp_path / "districts.csv"
        csv_file.write_text(self._csv_content([
            {"district": "Douglas County SD", "domain": "dougco.org",
             "boarddocs_url": "", "diligent_url": "", "boardbook_url": "", "website_url": ""},
        ]))
        with patch.object(main_mod.cfg, "DISTRICTS_CSV", csv_file):
            districts = load_districts(only="Doug County")
        assert len(districts) == 1
        assert districts[0]["name"] == "Douglas County SD"

    def test_fuzzy_no_match_returns_empty(self, tmp_path):
        csv_file = tmp_path / "districts.csv"
        csv_file.write_text(self._csv_content([
            {"district": "BVSD", "domain": "bvsd.org",
             "boarddocs_url": "", "diligent_url": "", "boardbook_url": "", "website_url": ""},
        ]))
        with patch.object(main_mod.cfg, "DISTRICTS_CSV", csv_file):
            districts = load_districts(only="Nonexistent XYZ")
        assert len(districts) == 0


# =============================================================================
# _fuzzy_match_district
# =============================================================================

class TestFuzzyMatchDistrict:
    NAMES = [
        "Adams 12 Five Star",
        "Denver Public Schools",
        "Douglas County SD",
        "Boulder Valley SD",
        "Cherry Creek SD 5",
    ]

    def test_exact_match(self):
        name, tier = _fuzzy_match_district("Denver Public Schools", self.NAMES)
        assert name == "Denver Public Schools"
        assert tier == "exact"

    def test_exact_match_case_insensitive(self):
        name, tier = _fuzzy_match_district("denver public schools", self.NAMES)
        assert name == "Denver Public Schools"
        assert tier == "exact"

    def test_substring_match(self):
        name, tier = _fuzzy_match_district("Adams 12", self.NAMES)
        assert name == "Adams 12 Five Star"
        assert tier == "substring"

    def test_substring_prefers_prefix(self):
        name, tier = _fuzzy_match_district("Denver", self.NAMES)
        assert name == "Denver Public Schools"
        assert tier == "substring"

    def test_word_prefix_match(self):
        name, tier = _fuzzy_match_district("Doug County", self.NAMES)
        assert name == "Douglas County SD"
        assert tier == "word-prefix"

    def test_no_match(self):
        name, tier = _fuzzy_match_district("Nonexistent", self.NAMES)
        assert name is None
        assert tier == ""

    def test_substring_prefers_shortest(self):
        """When multiple substring matches, prefer shortest name."""
        names = ["Cherry Creek SD 5", "Cherry Creek SD 5 Extended Name"]
        name, tier = _fuzzy_match_district("Cherry Creek", names)
        assert name == "Cherry Creek SD 5"


# =============================================================================
# run_district
# =============================================================================

class TestRunDistrict:
    def _district(self, **kwargs):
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

    def test_dry_run_returns_zero_counts(self):
        manifest = MagicMock()
        result = run_district(
            self._district(), manifest, ["boarddocs", "wayback", "direct"], dry_run=True
        )
        for scraper_counts in result.values():
            assert scraper_counts["downloaded"] == 0

    def test_dry_run_lists_scrapers_in_result(self):
        manifest = MagicMock()
        scrapers = ["boarddocs", "wayback", "direct"]
        result = run_district(self._district(), manifest, scrapers, dry_run=True)
        for s in scrapers:
            assert s in result

    def test_empty_candidates_returns_empty_counts(self):
        manifest = MagicMock()
        with (
            patch("artemis.scrapers.wayback.discover", return_value=[]),
            patch("artemis.scrapers.direct_crawl.discover", return_value=[]),
            patch("requests.Session"),
        ):
            result = run_district(
                self._district(), manifest,
                scrapers=["wayback", "direct"], dry_run=False,
                vault_root=Path("/tmp/test_vault"),
            )
        # No candidates means no counts
        assert isinstance(result, dict)

    def test_low_score_candidates_discarded(self):
        manifest = MagicMock()
        low_score_candidate = {
            "url": "https://testsd.edu/minutes.pdf",
            "title": "Board Minutes",
            "snippet": "",
            "source": "direct",
        }
        with (
            patch("artemis.scrapers.direct_crawl.discover", return_value=[low_score_candidate]),
            patch("artemis.scrapers.wayback.discover", return_value=[]),
            patch("artemis.utils.scorer.score", return_value=0),  # below threshold
            patch("artemis.utils.downloader.download_pdf") as mock_dl,
            patch("requests.Session"),
        ):
            run_district(
                self._district(), manifest,
                scrapers=["wayback", "direct"], dry_run=False,
                vault_root=Path("/tmp/test_vault"),
            )
        mock_dl.assert_not_called()

    def test_high_score_candidate_downloaded(self):
        manifest = MagicMock()
        manifest.already_have_url.return_value = False
        candidate = {
            "url": "https://testsd.edu/salary-schedule.pdf",
            "title": "Certified Salary Schedule 2025",
            "snippet": "",
            "source": "direct",
            "year": "2025",
        }
        with (
            patch("artemis.scrapers.direct_crawl.discover", return_value=[candidate]),
            patch("artemis.scrapers.wayback.discover", return_value=[]),
            patch("artemis.utils.scorer.score", return_value=500),
            patch("artemis.utils.downloader.download_pdf", return_value=True) as mock_dl,
            patch("requests.Session"),
        ):
            result = run_district(
                self._district(), manifest,
                scrapers=["wayback", "direct"], dry_run=False,
                vault_root=Path("/tmp/test_vault"),
            )
        mock_dl.assert_called_once()
        assert result.get("direct", {}).get("downloaded", 0) == 1

    def test_boarddocs_portal_type_routes_correctly(self):
        manifest = MagicMock()
        d = self._district(
            boarddocs_url="https://go.boarddocs.com/co/dps/Board.nsf",
            portal_type="boarddocs"
        )
        with (
            patch("artemis.scrapers.boarddocs.discover", return_value=[]) as mock_disc,
            patch("artemis.scrapers.wayback.discover", return_value=[]),
            patch("requests.Session"),
        ):
            run_district(d, manifest, scrapers=["boarddocs", "wayback"], dry_run=False,
                         vault_root=Path("/tmp/test_vault"))
        mock_disc.assert_called_once()

    def test_download_error_increments_error_count(self):
        manifest = MagicMock()
        candidate = {
            "url": "https://testsd.edu/salary.pdf",
            "title": "Salary",
            "snippet": "",
            "source": "direct",
        }
        with (
            patch("artemis.scrapers.direct_crawl.discover", return_value=[candidate]),
            patch("artemis.scrapers.wayback.discover", return_value=[]),
            patch("artemis.utils.scorer.score", return_value=500),
            patch("artemis.utils.downloader.download_pdf", side_effect=Exception("Download failed")),
            patch("requests.Session"),
        ):
            result = run_district(
                self._district(), manifest,
                scrapers=["wayback", "direct"], dry_run=False,
                vault_root=Path("/tmp/test_vault"),
            )
        assert result.get("direct", {}).get("errors", 0) == 1

    def test_high_score_continues_processing(self):
        """All qualifying candidates are downloaded even when score >= INSTANT_WIN."""
        from artemis import config as cfg
        candidates = [
            {"url": f"https://testsd.edu/doc{i}.pdf", "title": f"Doc {i}",
             "snippet": "", "source": "direct"}
            for i in range(5)
        ]
        download_calls = []

        def fake_download(**kwargs):
            download_calls.append(kwargs["url"])
            return True

        with (
            patch("artemis.scrapers.direct_crawl.discover", return_value=candidates),
            patch("artemis.scrapers.wayback.discover", return_value=[]),
            patch("artemis.utils.scorer.score", return_value=cfg.INSTANT_WIN_SCORE),
            patch("artemis.utils.downloader.download_pdf", side_effect=fake_download),
            patch("requests.Session"),
        ):
            run_district(
                self._district(), manifest=MagicMock(),
                scrapers=["wayback", "direct"], dry_run=False,
                vault_root=Path("/tmp/test_vault"),
            )
        # All 5 candidates should be downloaded — no early break
        assert len(download_calls) == 5

    def test_all_scrapers_return_empty_no_crash(self):
        """When every scraper returns zero candidates, run_district completes without error."""
        all_scrapers = ["boarddocs", "wayback", "ddg", "direct", "nctq", "diligent", "boardbook"]
        with (
            patch("artemis.scrapers.boarddocs.discover", return_value=[]),
            patch("artemis.scrapers.wayback.discover", return_value=[]),
            patch("artemis.scrapers.ddg_search.discover", return_value=[]),
            patch("artemis.scrapers.direct_crawl.discover", return_value=[]),
            patch("artemis.scrapers.nctq.discover", return_value=[]),
            patch("artemis.scrapers.diligent.discover", return_value=[]),
            patch("artemis.scrapers.boardbook.discover", return_value=[]),
            patch("requests.Session"),
        ):
            result = run_district(
                self._district(
                    boarddocs_url="https://go.boarddocs.com/co/test/Board.nsf",
                    diligent_url="https://test.community.highbond.com/Portal",
                    boardbook_url="https://meetings.boardbook.org/Public/Organization/1",
                    portal_type="boarddocs",
                ),
                manifest=MagicMock(),
                scrapers=all_scrapers,
                dry_run=False,
                vault_root=Path("/tmp/test_vault"),
            )
        assert isinstance(result, dict)


# =============================================================================
# run_district_for_web — web UI score thresholding
# =============================================================================

class TestRunDistrictForWeb:
    def _district(self, **kwargs):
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

    def test_below_web_min_score_discarded(self):
        """Candidates scoring below _WEB_MIN_SCORE (100) should not trigger result_cb."""
        low_cand = {
            "url": "https://testsd.edu/minutes.pdf",
            "title": "Board Minutes",
            "snippet": "",
            "source": "direct",
            "year": "",
            "filename": "minutes.pdf",
        }
        result_cb = MagicMock()
        with (
            patch("artemis.scrapers.direct_crawl.discover", return_value=[low_cand]),
            patch("artemis.utils.scorer.score", return_value=80),
            patch("requests.Session"),
        ):
            run_district_for_web(
                self._district(),
                scrapers=["direct"],
                result_cb=result_cb,
            )
        result_cb.assert_not_called()

    def test_above_web_min_score_passes(self):
        """Candidates scoring >= 100 should trigger result_cb."""
        good_cand = {
            "url": "https://testsd.edu/salary.pdf",
            "title": "Salary Schedule",
            "snippet": "",
            "source": "direct",
            "year": "2025",
            "filename": "salary.pdf",
        }
        result_cb = MagicMock()
        with (
            patch("artemis.scrapers.direct_crawl.discover", return_value=[good_cand]),
            patch("artemis.utils.scorer.score", return_value=120),
            patch("requests.Session"),
        ):
            run_district_for_web(
                self._district(),
                scrapers=["direct"],
                result_cb=result_cb,
            )
        result_cb.assert_called_once()
        emitted = result_cb.call_args[0][0]
        assert emitted["score"] == 120
        assert emitted["url"] == "https://testsd.edu/salary.pdf"

    def test_nctq_bypasses_score_gate(self):
        """NCTQ candidates should pass regardless of score — they are always kept."""
        nctq_cand = {
            "url": "https://nctq.org/dmsView/salary",
            "title": "NCTQ Salary",
            "snippet": "",
            "source": "nctq",
            "year": "2024",
            "filename": "salary",
        }
        result_cb = MagicMock()
        with (
            patch("artemis.scrapers.nctq.discover", return_value=[nctq_cand]),
            patch("artemis.utils.scorer.score", return_value=50),  # well below 100
            patch("requests.Session"),
        ):
            run_district_for_web(
                self._district(),
                scrapers=["nctq"],
                result_cb=result_cb,
            )
        result_cb.assert_called_once()
        emitted = result_cb.call_args[0][0]
        assert emitted["source"] == "nctq"


# =============================================================================
# main() entry point
# =============================================================================

class TestMainEntryPoint:
    @pytest.fixture(autouse=True)
    def _skip_db(self):
        with patch.object(main_mod, "_load_districts_from_db", return_value=None):
            yield

    def test_main_dry_run_no_crash(self, tmp_path):
        csv_content = (
            "district,domain,boarddocs_url,diligent_url,boardbook_url,website_url\n"
            "Test SD,testsd.edu,,,,"
        )
        csv_file = tmp_path / "districts.csv"
        csv_file.write_text(csv_content)
        vault = tmp_path / "vault"
        with (
            patch.object(main_mod.cfg, "DISTRICTS_CSV", csv_file),
            patch.object(main_mod.cfg, "VAULT_ROOT", vault),
            patch.object(main_mod.cfg, "MANIFEST_PATH", tmp_path / "manifest.csv"),
            patch.object(main_mod.cfg, "ERROR_LOG_PATH", tmp_path / "error.log"),
            patch("artemis.utils.logger.setup", return_value=MagicMock()),
        ):
            main_mod.main(["--dry-run"])

    def test_main_exits_on_no_districts(self, tmp_path):
        csv_file = tmp_path / "empty.csv"
        csv_file.write_text("district,domain,boarddocs_url,diligent_url,boardbook_url,website_url\n")
        with (
            patch.object(main_mod.cfg, "DISTRICTS_CSV", csv_file),
            patch.object(main_mod.cfg, "VAULT_ROOT", tmp_path / "vault"),
            patch.object(main_mod.cfg, "MANIFEST_PATH", tmp_path / "manifest.csv"),
            patch.object(main_mod.cfg, "ERROR_LOG_PATH", tmp_path / "error.log"),
            patch("artemis.utils.logger.setup", return_value=MagicMock()),
        ):
            with pytest.raises(SystemExit):
                main_mod.main(["--district", "Nonexistent District"])


# =============================================================================
# run_district_for_web: hr_salary_url passthrough
# =============================================================================

class TestWebRunnerHrUrl:
    """Tests for the hr_salary_url parameter being passed to direct discover."""

    def _make_district(self, hr_url=""):
        return {
            "name": "Test SD",
            "domain": "test.org",
            "website_url": "https://www.test.org",
            "boarddocs_url": "",
            "diligent_url": "",
            "boardbook_url": "",
            "portal_type": "unknown",
            "hr_salary_url": hr_url,
        }

    def test_hr_salary_url_passed_to_direct_discover(self):
        d = self._make_district(hr_url="https://www.test.org/hr/salary")
        with (
            patch("artemis.scrapers.direct_crawl.discover", return_value=[]) as mock_disc,
            patch("time.sleep"),
        ):
            run_district_for_web(d, scrapers=["direct"])
        mock_disc.assert_called_once()
        args = mock_disc.call_args
        # 4th positional arg should be the hr_salary_url
        assert args[0][3] == "https://www.test.org/hr/salary"

    def test_hr_salary_url_falls_back_to_website_url(self):
        d = self._make_district(hr_url="")
        with (
            patch("artemis.scrapers.direct_crawl.discover", return_value=[]) as mock_disc,
            patch("time.sleep"),
        ):
            run_district_for_web(d, scrapers=["direct"])
        mock_disc.assert_called_once()
        args = mock_disc.call_args
        assert args[0][3] == "https://www.test.org"

    def test_web_runner_returns_dict(self):
        d = self._make_district()
        result = run_district_for_web(d, scrapers=[])
        assert isinstance(result, dict)
        assert "total_candidates" in result

    def test_web_runner_scores_candidates(self):
        d = self._make_district()
        cand = {
            "url": "https://test.org/salary_schedule_2025.pdf",
            "title": "Teacher Salary Schedule 2025",
            "snippet": "",
            "source": "direct",
            "year": "2025",
            "filename": "salary_schedule_2025.pdf",
        }
        with (
            patch("artemis.scrapers.direct_crawl.discover", return_value=[cand]),
            patch("time.sleep"),
        ):
            result = run_district_for_web(d, scrapers=["direct"])
        assert result["total_candidates"] >= 1

    def test_web_runner_deduplicates_urls(self):
        d = self._make_district()
        cand = {
            "url": "https://test.org/salary.pdf",
            "title": "Salary",
            "snippet": "", "source": "direct",
            "year": "2025", "filename": "salary.pdf",
        }
        with (
            patch("artemis.scrapers.direct_crawl.discover", return_value=[cand, cand]),
            patch("time.sleep"),
        ):
            result = run_district_for_web(d, scrapers=["direct"])
        scored = [r for r in result.get("results", []) if r.get("score", 0) > 0]
        urls = [r["url"] for r in scored]
        assert len(urls) == len(set(urls))

    def test_scraper_error_does_not_crash(self):
        d = self._make_district()
        with (
            patch("artemis.scrapers.direct_crawl.discover", side_effect=Exception("boom")),
            patch("time.sleep"),
        ):
            result = run_district_for_web(d, scrapers=["direct"])
        assert isinstance(result, dict)


# =============================================================================
# run_district: scraper filtering + error handling
# =============================================================================

class TestRunDistrictExtended:

    def _make_district(self):
        return {
            "name": "Test SD",
            "domain": "test.org",
            "website_url": "https://www.test.org",
            "boarddocs_url": "",
            "diligent_url": "",
            "boardbook_url": "",
            "portal_type": "unknown",
            "hr_salary_url": "",
        }

    def test_run_district_direct_error_nonfatal(self, tmp_path):
        d = self._make_district()
        manifest = MagicMock()
        manifest.already_downloaded.return_value = False
        with (
            patch("artemis.scrapers.direct_crawl.discover", side_effect=Exception("boom")),
            patch("artemis.utils.downloader.download_pdf", return_value=True),
            patch.object(main_mod.cfg, "VAULT_ROOT", tmp_path),
            patch("time.sleep"),
        ):
            result = run_district(d, manifest, scrapers=["direct"],
                                  dry_run=False, vault_root=tmp_path)
        assert isinstance(result, dict)

    def test_run_district_nctq_error_nonfatal(self, tmp_path):
        d = self._make_district()
        manifest = MagicMock()
        with (
            patch("artemis.scrapers.nctq.discover", side_effect=Exception("nctq error")),
            patch.object(main_mod.cfg, "VAULT_ROOT", tmp_path),
            patch("time.sleep"),
        ):
            result = run_district(d, manifest, scrapers=["nctq"],
                                  dry_run=False, vault_root=tmp_path)
        assert isinstance(result, dict)

    def test_run_district_downloads_high_score(self, tmp_path):
        d = self._make_district()
        cand = {
            "url": "https://test.org/teacher_salary_schedule_2025.pdf",
            "title": "Teacher Salary Schedule 2025",
            "snippet": "", "source": "direct",
            "year": "2025", "filename": "teacher_salary_schedule_2025.pdf",
        }
        manifest = MagicMock()
        manifest.already_downloaded.return_value = False
        with (
            patch("artemis.scrapers.direct_crawl.discover", return_value=[cand]),
            patch("artemis.utils.downloader.download_pdf", return_value=True) as mock_dl,
            patch.object(main_mod.cfg, "VAULT_ROOT", tmp_path),
            patch("time.sleep"),
        ):
            result = run_district(d, manifest, scrapers=["direct"],
                                  dry_run=False, vault_root=tmp_path)
        assert mock_dl.called
        assert result["direct"]["downloaded"] >= 1

    def test_run_district_skips_low_score(self, tmp_path):
        d = self._make_district()
        cand = {
            "url": "https://test.org/newsletter.pdf",
            "title": "Newsletter",
            "snippet": "", "source": "direct",
            "year": "", "filename": "newsletter.pdf",
        }
        manifest = MagicMock()
        with (
            patch("artemis.scrapers.direct_crawl.discover", return_value=[cand]),
            patch("artemis.utils.downloader.download_pdf") as mock_dl,
            patch.object(main_mod.cfg, "VAULT_ROOT", tmp_path),
            patch("time.sleep"),
        ):
            result = run_district(d, manifest, scrapers=["direct"],
                                  dry_run=False, vault_root=tmp_path)
        assert not mock_dl.called
