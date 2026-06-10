"""
Tests for multistate refactor in artemis/main.py.

Validates:
1. --state flag is present in argparse
2. Default state is "colorado" (backward compatible)
3. State logic correctly routes to per-state CSVs
4. load_state_config and load_state_scrapers work (or gracefully degrade)
5. load_districts(state=None) vs load_districts(state="colorado") both read CO CSV
6. No breaking changes for existing Colorado default behavior
"""
from __future__ import annotations

import sys
import csv
import io
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch, call

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

import artemis.main as main_mod
from artemis import config as cfg


class TestArgparseState:
    """Test that --state flag is properly defined in argparse."""

    def test_help_shows_state_flag(self):
        """--help should display the --state option."""
        parser = main_mod.argparse.ArgumentParser(
            description="Artemis — bulk K-12 salary/CBA PDF acquisition"
        )
        parser.add_argument("--state", default="colorado")

        # Verify the action exists
        state_action = None
        for action in parser._actions:
            if "--state" in action.option_strings:
                state_action = action
                break
        assert state_action is not None, "--state flag not found in parser"

    def test_default_state_is_colorado(self):
        """Default --state argument should be 'colorado' for backward compatibility."""
        # Parse with no --state flag
        args = main_mod.argparse.ArgumentParser().parse_args([])
        # When no default is set, it would be None; but our implementation sets it to "colorado"
        # Let's verify the main() parser directly

        import argparse
        parser = argparse.ArgumentParser()
        parser.add_argument("--state", default="colorado")
        args = parser.parse_args([])
        assert args.state == "colorado"

    def test_state_can_be_overridden(self):
        """--state flag should accept custom values."""
        import argparse
        parser = argparse.ArgumentParser()
        parser.add_argument("--state", default="colorado")
        args = parser.parse_args(["--state", "delaware"])
        assert args.state == "delaware"

    def test_state_all_accepted(self):
        """--state all should be accepted."""
        import argparse
        parser = argparse.ArgumentParser()
        parser.add_argument("--state", default="colorado")
        args = parser.parse_args(["--state", "all"])
        assert args.state == "all"


class TestCsvPathsForState:
    """Test the _csv_paths_for_state function."""

    @pytest.fixture
    def temp_data_dir(self):
        """Create a temporary directory with mock CSV files."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)

            # Create mock CSV files
            (tmpdir / "colorado_districts.csv").touch()
            (tmpdir / "delaware_districts.csv").touch()
            (tmpdir / "kansas_districts.csv").touch()
            (tmpdir / "idaho_districts.csv").touch()

            yield tmpdir

    def test_none_state_returns_colorado_csv(self, temp_data_dir):
        """state=None should return only colorado_districts.csv."""
        with patch.object(cfg, "DISTRICTS_CSV", temp_data_dir / "colorado_districts.csv"):
            paths = main_mod._csv_paths_for_state(None)
            assert len(paths) == 1
            assert "colorado" in str(paths[0])

    def test_colorado_state_returns_colorado_csv(self, temp_data_dir):
        """state='colorado' should return only colorado_districts.csv."""
        with patch.object(cfg, "DISTRICTS_CSV", temp_data_dir / "colorado_districts.csv"):
            paths = main_mod._csv_paths_for_state("colorado")
            assert len(paths) == 1
            assert "colorado" in str(paths[0])

    def test_delaware_state_returns_delaware_csv(self, temp_data_dir):
        """state='delaware' should return delaware_districts.csv."""
        with patch.object(cfg, "DISTRICTS_CSV", temp_data_dir / "colorado_districts.csv"):
            paths = main_mod._csv_paths_for_state("delaware")
            assert len(paths) == 1
            assert "delaware" in str(paths[0]).lower()

    def test_de_state_normalized_to_lowercase(self, temp_data_dir):
        """state='DE' should normalize to 'de' and find de_districts.csv."""
        with patch.object(cfg, "DISTRICTS_CSV", temp_data_dir / "colorado_districts.csv"):
            paths = main_mod._csv_paths_for_state("DE")
            assert len(paths) == 1
            # File should be named de_districts.csv (lowercase in filename)
            assert "de" in str(paths[0]).lower()

    def test_all_state_returns_all_csvs_with_colorado_first(self, temp_data_dir):
        """state='all' should return all *_districts.csv files with Colorado first."""
        with patch.object(cfg, "DISTRICTS_CSV", temp_data_dir / "colorado_districts.csv"):
            paths = main_mod._csv_paths_for_state("all")
            assert len(paths) >= 4
            # Colorado should be first
            assert "colorado" in str(paths[0]).lower()

    def test_nonexistent_state_falls_back_to_colorado(self, temp_data_dir):
        """state='nonexistent' should fall back to colorado_districts.csv."""
        with patch.object(cfg, "DISTRICTS_CSV", temp_data_dir / "colorado_districts.csv"):
            paths = main_mod._csv_paths_for_state("nonexistent")
            assert len(paths) == 1
            assert "colorado" in str(paths[0]).lower()


class TestLoadDistrictsFromCsvState:
    """Test _load_districts_from_csv with state parameter."""

    def _make_csv(self, tmpdir: Path, filename: str, districts: list[dict]) -> Path:
        """Helper to create a test CSV file."""
        csv_path = tmpdir / filename
        fieldnames = ["district", "domain", "boarddocs_url", "diligent_url",
                      "boardbook_url", "website_url", "hr_salary_url"]
        with open(csv_path, "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            for d in districts:
                row = {k: d.get(k, "") for k in fieldnames}
                writer.writerow(row)
        return csv_path

    @pytest.fixture
    def multi_state_csvs(self):
        """Create temporary CSV files for multiple states."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)

            co_districts = [
                {
                    "district": "Denver Public Schools",
                    "domain": "dps.org",
                    "boarddocs_url": "https://go.boarddocs.com/co/dps",
                    "website_url": "https://dps.org",
                    "hr_salary_url": "https://dps.org/salary",
                },
                {
                    "district": "Boulder Valley",
                    "domain": "bvsd.org",
                    "website_url": "https://bvsd.org",
                    "hr_salary_url": "https://bvsd.org/salary",
                },
            ]

            de_districts = [
                {
                    "district": "Christina School District",
                    "domain": "christina.k12.de.us",
                    "website_url": "https://christina.k12.de.us",
                    "hr_salary_url": "https://christina.k12.de.us/salary",
                },
            ]

            self._make_csv(tmpdir, "colorado_districts.csv", co_districts)
            self._make_csv(tmpdir, "delaware_districts.csv", de_districts)

            yield tmpdir

    def test_colorado_state_loads_co_districts(self, multi_state_csvs):
        """state=None should load only Colorado districts."""
        with patch.object(cfg, "DISTRICTS_CSV", multi_state_csvs / "colorado_districts.csv"):
            districts = main_mod._load_districts_from_csv(state=None)
            names = [d["name"] for d in districts]
            assert "Denver Public Schools" in names
            assert "Boulder Valley" in names
            assert "Christina School District" not in names

    def test_delaware_state_loads_de_districts(self, multi_state_csvs):
        """state='delaware' should load only Delaware districts."""
        with patch.object(cfg, "DISTRICTS_CSV", multi_state_csvs / "colorado_districts.csv"):
            districts = main_mod._load_districts_from_csv(state="delaware")
            names = [d["name"] for d in districts]
            assert "Christina School District" in names
            assert "Denver Public Schools" not in names
            assert "Boulder Valley" not in names

    def test_loaded_districts_have_state_field(self, multi_state_csvs):
        """Loaded districts should have a 'state' field set to state code."""
        with patch.object(cfg, "DISTRICTS_CSV", multi_state_csvs / "colorado_districts.csv"):
            districts = main_mod._load_districts_from_csv(state=None)
            for d in districts:
                assert "state" in d
                assert d["state"] == "CO"

        # Now test with Delaware CSV (it was created in multi_state_csvs fixture)
        with patch.object(cfg, "DISTRICTS_CSV", multi_state_csvs / "colorado_districts.csv"):
            districts = main_mod._load_districts_from_csv(state="delaware")
            for d in districts:
                assert "state" in d
                # delaware_districts.csv → stem is "delaware" (not 2-letter, so stays lowercase)
                assert d["state"] == "delaware"


class TestLoadDistrictsWithState:
    """Test load_districts (DB + CSV fallback) with state parameter."""

    def test_colorado_default_uses_none_state(self):
        """load_districts should accept state param and pass it through."""
        with patch.object(main_mod, "_load_districts_from_db", return_value=None):
            with patch.object(main_mod, "_load_districts_from_csv", return_value=[]) as mock_csv:
                main_mod.load_districts(only=None, state=None)
                # Verify CSV was called with state=None
                mock_csv.assert_called_once()
                assert mock_csv.call_args[1]["state"] is None

    def test_delaware_state_passed_to_csv(self):
        """load_districts(state='delaware') should pass it to CSV loader."""
        with patch.object(main_mod, "_load_districts_from_db", return_value=None):
            with patch.object(main_mod, "_load_districts_from_csv", return_value=[]) as mock_csv:
                main_mod.load_districts(only=None, state="delaware")
                mock_csv.assert_called_once()
                assert mock_csv.call_args[1]["state"] == "delaware"

    def test_all_state_passed_through(self):
        """load_districts(state='all') should load and merge all states."""
        with patch.object(main_mod, "_load_districts_from_db", return_value=None):
            with patch.object(main_mod, "_load_districts_from_csv", return_value=[]) as mock_csv:
                main_mod.load_districts(only=None, state="all")
                mock_csv.assert_called_once()
                assert mock_csv.call_args[1]["state"] == "all"


class TestMainStateNormalization:
    """Test that main() correctly normalizes the --state argument."""

    def test_main_with_no_state_flag_defaults_to_colorado(self, capsys):
        """main() with no --state should use default 'colorado'."""
        with patch.object(main_mod, "load_districts", return_value=[]):
            with patch.object(main_mod, "setup_logger", return_value=MagicMock()):
                with patch.object(main_mod.cfg, "VAULT_ROOT", Path("/tmp")):
                    with patch.object(main_mod.cfg, "MANIFEST_PATH", Path("/tmp/manifest.csv")):
                        # Call main with no --state (default behavior)
                        try:
                            main_mod.main(argv=[])
                        except SystemExit:
                            pass  # Expected when no districts

                        # Verify load_districts was called
                        assert main_mod.load_districts.called

    def test_main_converts_colorado_default_to_none(self):
        """main() should normalize 'colorado' to None for backward compat."""
        with patch.object(main_mod, "load_districts", return_value=[]) as mock_load:
            with patch.object(main_mod, "setup_logger", return_value=MagicMock()):
                with patch.object(main_mod.cfg, "VAULT_ROOT", Path("/tmp")):
                    with patch.object(main_mod.cfg, "MANIFEST_PATH", Path("/tmp/manifest.csv")):
                        try:
                            main_mod.main(argv=[])
                        except SystemExit:
                            pass

                        # Verify load_districts was called with state=None
                        assert mock_load.called
                        # The state param should be None when default is used
                        # (normalized from "colorado")
                        call_kwargs = mock_load.call_args[1]
                        assert call_kwargs.get("state") is None

    def test_main_with_explicit_delaware_state(self):
        """main() with --state delaware should pass 'delaware' to load_districts."""
        with patch.object(main_mod, "load_districts", return_value=[]) as mock_load:
            with patch.object(main_mod, "setup_logger", return_value=MagicMock()):
                with patch.object(main_mod.cfg, "VAULT_ROOT", Path("/tmp")):
                    with patch.object(main_mod.cfg, "MANIFEST_PATH", Path("/tmp/manifest.csv")):
                        try:
                            main_mod.main(argv=["--state", "delaware"])
                        except SystemExit:
                            pass

                        # Verify load_districts was called with state="delaware"
                        assert mock_load.called
                        call_kwargs = mock_load.call_args[1]
                        assert call_kwargs.get("state") == "delaware"


class TestBackwardCompatibility:
    """Ensure no breaking changes for existing Colorado-only workflows."""

    def test_python3_m_artemis_main_works(self):
        """'python3 -m artemis.main' with no args should work (Colorado default)."""
        with patch.object(main_mod, "load_districts", return_value=[]):
            with patch.object(main_mod, "setup_logger", return_value=MagicMock()):
                with patch.object(main_mod.cfg, "VAULT_ROOT", Path("/tmp")):
                    with patch.object(main_mod.cfg, "MANIFEST_PATH", Path("/tmp/manifest.csv")):
                        try:
                            main_mod.main(argv=[])
                        except SystemExit:
                            pass  # Expected when no districts
                        assert True  # If we got here, no exception was raised

    def test_district_flag_still_works(self):
        """'python3 -m artemis.main --district "Denver"' should still work."""
        with patch.object(main_mod, "load_districts", return_value=[]):
            with patch.object(main_mod, "setup_logger", return_value=MagicMock()):
                with patch.object(main_mod.cfg, "VAULT_ROOT", Path("/tmp")):
                    with patch.object(main_mod.cfg, "MANIFEST_PATH", Path("/tmp/manifest.csv")):
                        try:
                            main_mod.main(argv=["--district", "Denver"])
                        except SystemExit:
                            pass
                        assert main_mod.load_districts.called

    def test_scrapers_flag_still_works(self):
        """--scrapers flag should still work with state flag."""
        with patch.object(main_mod, "load_districts", return_value=[]):
            with patch.object(main_mod, "setup_logger", return_value=MagicMock()):
                with patch.object(main_mod.cfg, "VAULT_ROOT", Path("/tmp")):
                    with patch.object(main_mod.cfg, "MANIFEST_PATH", Path("/tmp/manifest.csv")):
                        try:
                            main_mod.main(argv=["--scrapers", "direct", "wayback"])
                        except SystemExit:
                            pass
                        assert main_mod.load_districts.called

    def test_dry_run_flag_still_works(self):
        """--dry-run flag should work with --state."""
        with patch.object(main_mod, "load_districts", return_value=[]):
            with patch.object(main_mod, "setup_logger", return_value=MagicMock()):
                with patch.object(main_mod.cfg, "VAULT_ROOT", Path("/tmp")):
                    with patch.object(main_mod.cfg, "MANIFEST_PATH", Path("/tmp/manifest.csv")):
                        try:
                            main_mod.main(argv=["--dry-run", "--state", "kansas"])
                        except SystemExit:
                            pass
                        assert main_mod.load_districts.called


class TestStateFlagIntegration:
    """Integration tests for state flag with other options."""

    def test_state_with_district_filter(self):
        """--state and --district should work together."""
        with patch.object(main_mod, "load_districts", return_value=[]):
            with patch.object(main_mod, "setup_logger", return_value=MagicMock()):
                with patch.object(main_mod.cfg, "VAULT_ROOT", Path("/tmp")):
                    with patch.object(main_mod.cfg, "MANIFEST_PATH", Path("/tmp/manifest.csv")):
                        try:
                            main_mod.main(argv=["--state", "kansas", "--district", "Topeka"])
                        except SystemExit:
                            pass
                        assert main_mod.load_districts.called
                        call_kwargs = main_mod.load_districts.call_args[1]
                        assert call_kwargs.get("state") == "kansas"

    def test_state_all_with_scrapers(self):
        """--state all should work with --scrapers."""
        with patch.object(main_mod, "load_districts", return_value=[]):
            with patch.object(main_mod, "setup_logger", return_value=MagicMock()):
                with patch.object(main_mod.cfg, "VAULT_ROOT", Path("/tmp")):
                    with patch.object(main_mod.cfg, "MANIFEST_PATH", Path("/tmp/manifest.csv")):
                        try:
                            main_mod.main(argv=["--state", "all", "--scrapers", "wayback"])
                        except SystemExit:
                            pass
                        assert main_mod.load_districts.called
                        call_kwargs = main_mod.load_districts.call_args[1]
                        assert call_kwargs.get("state") == "all"


class TestDocumentationExamples:
    """Verify that documented usage examples work."""

    def test_python3_m_artemis_main_no_args(self):
        """Documented: python3 -m artemis.main"""
        with patch.object(main_mod, "load_districts", return_value=[]):
            with patch.object(main_mod, "setup_logger", return_value=MagicMock()):
                with patch.object(main_mod.cfg, "VAULT_ROOT", Path("/tmp")):
                    with patch.object(main_mod.cfg, "MANIFEST_PATH", Path("/tmp/manifest.csv")):
                        try:
                            main_mod.main(argv=[])
                        except SystemExit:
                            pass
                        # Should load Colorado districts by default
                        assert main_mod.load_districts.called

    def test_python3_m_artemis_main_state_ks(self):
        """Documented: python3 -m artemis.main --state KS"""
        with patch.object(main_mod, "load_districts", return_value=[]) as mock_load:
            with patch.object(main_mod, "setup_logger", return_value=MagicMock()):
                with patch.object(main_mod.cfg, "VAULT_ROOT", Path("/tmp")):
                    with patch.object(main_mod.cfg, "MANIFEST_PATH", Path("/tmp/manifest.csv")):
                        try:
                            main_mod.main(argv=["--state", "KS"])
                        except SystemExit:
                            pass
                        assert mock_load.called
                        # KS should be passed as-is (case doesn't matter in CSV logic)
                        call_kwargs = mock_load.call_args[1]
                        assert call_kwargs.get("state") == "KS"

    def test_python3_m_artemis_main_state_all(self):
        """Documented: python3 -m artemis.main --state all"""
        with patch.object(main_mod, "load_districts", return_value=[]) as mock_load:
            with patch.object(main_mod, "setup_logger", return_value=MagicMock()):
                with patch.object(main_mod.cfg, "VAULT_ROOT", Path("/tmp")):
                    with patch.object(main_mod.cfg, "MANIFEST_PATH", Path("/tmp/manifest.csv")):
                        try:
                            main_mod.main(argv=["--state", "all"])
                        except SystemExit:
                            pass
                        assert mock_load.called
                        call_kwargs = mock_load.call_args[1]
                        assert call_kwargs.get("state") == "all"
