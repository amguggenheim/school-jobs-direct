"""Tests for utils/config_loader.py

Target: ≥90% line coverage.
Covers every function in the module including all error and edge-case branches
that are currently uncovered (lines 15-18, 23-29, 34-42, 55, 75, 86-91, 99-114).

Run with: pytest tests/test_config_infrastructure.py
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

import pytest

from utils.config_loader import (
    _substitute_env_vars,
    _walk_and_substitute,
    load_job_titles,
    load_text_list,
    load_yaml,
    load_enabled_districts,
)


# =============================================================================
# _substitute_env_vars (lines 15-18)
# =============================================================================

class TestSubstituteEnvVars:

    def test_defined_env_var_replaced(self, monkeypatch):
        """Protects against: regex substitution being broken so ${VAR} literals
        end up in district URLs or database connection strings at runtime."""
        monkeypatch.setenv("ONEBOARD_TEST_HOST", "db.example.com")
        assert _substitute_env_vars("${ONEBOARD_TEST_HOST}") == "db.example.com"

    def test_undefined_env_var_becomes_empty_string(self, monkeypatch):
        """Protects against: KeyError on undefined vars instead of silent empty-string
        substitution, which would crash config loading even for optional settings."""
        monkeypatch.delenv("ONEBOARD_UNDEFINED_XYZ", raising=False)
        assert _substitute_env_vars("${ONEBOARD_UNDEFINED_XYZ}") == ""

    def test_multiple_vars_in_one_string(self, monkeypatch):
        """Protects against: single-replacement bug where only the first ${VAR}
        is expanded and subsequent ones remain literal in connection strings."""
        monkeypatch.setenv("OB_HOST", "localhost")
        monkeypatch.setenv("OB_PORT", "5432")
        result = _substitute_env_vars("postgresql://${OB_HOST}:${OB_PORT}/db")
        assert result == "postgresql://localhost:5432/db"

    def test_plain_string_unchanged(self):
        """Protects against: regex accidentally matching bare words and corrupting
        config values that contain no env var placeholders."""
        assert _substitute_env_vars("plain value") == "plain value"

    def test_malformed_placeholder_not_replaced(self):
        """Protects against: partial/malformed ${VAR patterns being garbled by
        the regex, which could corrupt URL fragments or query strings."""
        result = _substitute_env_vars("${NO_CLOSE_BRACE")
        assert result == "${NO_CLOSE_BRACE"


# =============================================================================
# _walk_and_substitute (lines 23-29)
# =============================================================================

class TestWalkAndSubstitute:

    def test_top_level_string_substituted(self, monkeypatch):
        """Protects against: the base string case not being handled, so scalar
        YAML values never get env var expansion."""
        monkeypatch.setenv("OB_SCALAR", "hello")
        assert _walk_and_substitute("${OB_SCALAR}") == "hello"

    def test_nested_dict_values_substituted(self, monkeypatch):
        """Protects against: only top-level dict values being substituted while
        nested values (e.g. district.url) retain unexpanded ${VAR} literals."""
        monkeypatch.setenv("OB_DB_URL", "postgresql://test/db")
        result = _walk_and_substitute({"outer": {"inner": "${OB_DB_URL}"}})
        assert result == {"outer": {"inner": "postgresql://test/db"}}

    def test_list_items_substituted(self, monkeypatch):
        """Protects against: list-valued YAML keys (e.g. allowed_origins) not
        having their env var items expanded, leaving ${VAR} in allowed origins."""
        monkeypatch.setenv("OB_ORIGIN_A", "https://a.com")
        monkeypatch.setenv("OB_ORIGIN_B", "https://b.com")
        result = _walk_and_substitute(["${OB_ORIGIN_A}", "${OB_ORIGIN_B}", "static"])
        assert result == ["https://a.com", "https://b.com", "static"]

    def test_integer_passthrough(self):
        """Protects against: attempting string operations (regex sub) on non-string
        values, which would raise AttributeError and crash config loading."""
        assert _walk_and_substitute(42) == 42

    def test_none_passthrough(self):
        """Protects against: NoneType being passed through str substitution and
        crashing on regex match when optional YAML keys are absent."""
        assert _walk_and_substitute(None) is None

    def test_bool_passthrough(self):
        """Protects against: boolean YAML values (enabled: true) being converted
        to strings, changing active/inactive semantics downstream."""
        assert _walk_and_substitute(True) is True
        assert _walk_and_substitute(False) is False


# =============================================================================
# load_text_list (lines 34-42)
# =============================================================================

class TestLoadTextList:

    def test_missing_file_raises_file_not_found(self, tmp_path):
        """Protects against: silently returning [] when the districts file is missing,
        making the scraper start with no districts and go completely stale."""
        with pytest.raises(FileNotFoundError, match="Config file not found"):
            load_text_list(str(tmp_path / "does_not_exist.txt"))

    def test_empty_file_returns_empty_list(self, tmp_path):
        """Protects against: crashing on an empty file during initial deploy
        before the districts list is populated."""
        f = tmp_path / "empty.txt"
        f.write_text("")
        assert load_text_list(str(f)) == []

    def test_blank_lines_skipped(self, tmp_path):
        """Protects against: blank lines becoming empty-string district names,
        causing ValueError('District '' not found in registry') on startup."""
        f = tmp_path / "list.txt"
        f.write_text("\nDenver Public Schools\n\n\nJeffco\n")
        assert load_text_list(str(f)) == ["Denver Public Schools", "Jeffco"]

    def test_comment_lines_excluded(self, tmp_path):
        """Protects against: comment lines being passed to the scraper registry
        and raising 'unknown scraper type' errors on startup."""
        f = tmp_path / "list.txt"
        f.write_text("# Active districts\nDenver Public Schools\n# Disabled:\nJeffco\n")
        assert load_text_list(str(f)) == ["Denver Public Schools", "Jeffco"]

    def test_whitespace_only_lines_skipped(self, tmp_path):
        """Protects against: lines of only spaces or tabs creating phantom district
        names that silently fail registry lookup."""
        f = tmp_path / "list.txt"
        f.write_text("   \nDistrict A\n\t   \nDistrict B\n")
        assert load_text_list(str(f)) == ["District A", "District B"]

    def test_lines_stripped_of_surrounding_whitespace(self, tmp_path):
        """Protects against: trailing spaces in district names causing registry
        mismatches since '  Denver  ' != 'Denver'."""
        f = tmp_path / "list.txt"
        f.write_text("  Denver Public Schools  \n  Jeffco  \n")
        result = load_text_list(str(f))
        assert result == ["Denver Public Schools", "Jeffco"]

    def test_normal_lines_returned(self, tmp_path):
        """Happy path: file with valid entries returns the entries."""
        f = tmp_path / "list.txt"
        f.write_text("Denver Public Schools\nAurora Public Schools\n")
        assert load_text_list(str(f)) == [
            "Denver Public Schools",
            "Aurora Public Schools",
        ]


# =============================================================================
# load_job_titles (lines 55, 75)
# =============================================================================

class TestLoadJobTitles:

    def test_missing_file_raises(self, tmp_path):
        """Protects against: silently returning {} when job_titles.txt is missing,
        making every job appear in 'other' and breaking subscriber email matching."""
        with pytest.raises(FileNotFoundError, match="Config file not found"):
            load_job_titles(str(tmp_path / "missing.txt"))

    def test_empty_file_returns_empty_dict(self, tmp_path):
        """Protects against: crash on empty file during initial deploy before
        categories are populated."""
        f = tmp_path / "titles.txt"
        f.write_text("")
        assert load_job_titles(str(f)) == {}

    def test_categories_parsed_from_pound_headers(self, tmp_path):
        """Happy path: # Section headers become snake_case category keys."""
        f = tmp_path / "titles.txt"
        f.write_text("# Elementary\nelementary teacher\n# Secondary\nmath teacher\n")
        result = load_job_titles(str(f))
        assert "elementary teacher" in result["elementary"]
        assert "math teacher" in result["secondary"]

    def test_multiword_header_becomes_snake_case(self, tmp_path):
        """Protects against: spaces in category names breaking the dict key lookup
        that matches against known categories like 'senior_admin'."""
        f = tmp_path / "titles.txt"
        f.write_text("# Senior Admin\nsuperintendent\n")
        result = load_job_titles(str(f))
        assert "senior_admin" in result
        assert "superintendent" in result["senior_admin"]

    def test_exclusions_stored_under_exclusions_key(self, tmp_path):
        """Protects against: ! exclusion lines being silently dropped so excluded
        jobs (secretary, custodian) appear on the job board."""
        f = tmp_path / "titles.txt"
        f.write_text("# Elementary\nelementary teacher\n!secretary\n!custodian\n")
        result = load_job_titles(str(f))
        assert "_exclusions" in result
        assert "secretary" in result["_exclusions"]
        assert "custodian" in result["_exclusions"]

    def test_no_exclusions_means_key_absent(self, tmp_path):
        """Protects against: an empty _exclusions list confusing downstream logic
        that checks 'if _exclusions in categories'."""
        f = tmp_path / "titles.txt"
        f.write_text("# Elementary\nelementary teacher\n")
        result = load_job_titles(str(f))
        assert "_exclusions" not in result

    def test_items_before_first_header_go_to_uncategorized(self, tmp_path):
        """Protects against: KeyError when items appear before any # header
        because the 'uncategorized' bucket isn't created on first use (line 75)."""
        f = tmp_path / "titles.txt"
        f.write_text("orphan title\n# Elementary\nteacher\n")
        result = load_job_titles(str(f))
        assert "uncategorized" in result
        assert "orphan title" in result["uncategorized"]

    def test_entries_stored_lowercase(self, tmp_path):
        """Protects against: mixed-case entries missing case-insensitive title
        comparisons so 'Elementary Teacher' never matches 'ELEMENTARY TEACHER'."""
        f = tmp_path / "titles.txt"
        f.write_text("# Elementary\nElementary Teacher\nKindergarten TEACHER\n")
        result = load_job_titles(str(f))
        assert "elementary teacher" in result["elementary"]
        assert "kindergarten teacher" in result["elementary"]

    def test_exclusions_stored_lowercase(self, tmp_path):
        """Protects against: mixed-case exclusion terms missing jobs with different
        capitalisation so 'Secretary' slips through the exclusion filter."""
        f = tmp_path / "titles.txt"
        f.write_text("!Secretary\n!CUSTODIAN\n")
        result = load_job_titles(str(f))
        assert "secretary" in result["_exclusions"]
        assert "custodian" in result["_exclusions"]

    def test_blank_lines_not_added_as_entries(self, tmp_path):
        """Protects against: empty strings becoming match-all patterns that
        cause every job title to categorize as elementary (or whichever category
        has a blank entry)."""
        f = tmp_path / "titles.txt"
        f.write_text("# Elementary\n\n\nelementary teacher\n\n")
        result = load_job_titles(str(f))
        assert "" not in result.get("elementary", [])
        assert result["elementary"] == ["elementary teacher"]

    def test_duplicate_headers_merge_entries(self, tmp_path):
        """Protects against: a second # Elementary header resetting the list so
        entries from the first block are silently lost."""
        f = tmp_path / "titles.txt"
        f.write_text(
            "# Elementary\nkindergarten teacher\n# Elementary\ngrade 1 teacher\n"
        )
        result = load_job_titles(str(f))
        assert "kindergarten teacher" in result["elementary"]
        assert "grade 1 teacher" in result["elementary"]

    def test_unicode_titles_stored_intact(self, tmp_path):
        """Protects against: encoding errors dropping non-ASCII job titles from
        districts with bilingual programs (e.g. maestra bilingüe)."""
        f = tmp_path / "titles.txt"
        f.write_text(
            "# Elementary\nmaestra bilingüe\nenseignant\n", encoding="utf-8"
        )
        result = load_job_titles(str(f))
        assert "maestra bilingüe" in result["elementary"]
        assert "enseignant" in result["elementary"]

    def test_very_long_title_stored_intact(self, tmp_path):
        """Protects against: any truncation of very long ATS-generated job titles
        breaking exact-match logic in text_match.py."""
        long_title = "a" * 1000
        f = tmp_path / "titles.txt"
        f.write_text(f"# Elementary\n{long_title}\n")
        result = load_job_titles(str(f))
        assert long_title in result["elementary"]

    def test_exclusion_bang_and_whitespace_stripped(self, tmp_path):
        """Protects against: '! secretary ' storing ' secretary ' (with spaces)
        that never matches 'secretary' in the exclusion check."""
        f = tmp_path / "titles.txt"
        f.write_text("!  secretary  \n")
        result = load_job_titles(str(f))
        assert "secretary" in result["_exclusions"]
        assert " secretary " not in result["_exclusions"]


# =============================================================================
# load_yaml (lines 86-91)
# =============================================================================

class TestLoadYaml:

    def test_missing_file_raises(self, tmp_path):
        """Protects against: silently returning {} when district_registry.yaml is
        missing so the scraper silently has no districts registered."""
        with pytest.raises(FileNotFoundError, match="Config file not found"):
            load_yaml(str(tmp_path / "missing.yaml"))

    def test_empty_yaml_returns_empty_dict(self, tmp_path):
        """Protects against: yaml.safe_load returning None for an empty file and
        that None propagating into dict-access code that expects a dict."""
        f = tmp_path / "config.yaml"
        f.write_text("")
        assert load_yaml(str(f)) == {}

    def test_valid_yaml_parsed(self, tmp_path):
        """Happy path: well-formed YAML is parsed into a Python dict."""
        f = tmp_path / "config.yaml"
        f.write_text("districts:\n  Denver:\n    url: https://example.com\n")
        result = load_yaml(str(f))
        assert result["districts"]["Denver"]["url"] == "https://example.com"

    def test_env_vars_substituted_in_string_values(self, tmp_path, monkeypatch):
        """Protects against: ${DATABASE_URL} being passed literally to psycopg2
        instead of the actual connection string from the environment."""
        monkeypatch.setenv("OB_TEST_DB", "postgresql://localhost/test")
        f = tmp_path / "config.yaml"
        f.write_text("database:\n  url: ${OB_TEST_DB}\n")
        result = load_yaml(str(f))
        assert result["database"]["url"] == "postgresql://localhost/test"

    def test_env_vars_substituted_in_nested_list(self, tmp_path, monkeypatch):
        """Protects against: list-valued YAML keys not having their env vars
        expanded, so multi-value settings contain unexpanded placeholders."""
        monkeypatch.setenv("OB_LIST_ITEM", "expanded_value")
        f = tmp_path / "config.yaml"
        f.write_text("items:\n  - ${OB_LIST_ITEM}\n  - static\n")
        result = load_yaml(str(f))
        assert result["items"][0] == "expanded_value"
        assert result["items"][1] == "static"

    def test_yaml_with_non_string_values(self, tmp_path):
        """Protects against: _walk_and_substitute crashing on integer or boolean
        YAML values (e.g. timeout: 30, enabled: true)."""
        f = tmp_path / "config.yaml"
        f.write_text("timeout: 30\nenabled: true\nname: Denver\n")
        result = load_yaml(str(f))
        assert result["timeout"] == 30
        assert result["enabled"] is True
        assert result["name"] == "Denver"


# =============================================================================
# load_enabled_districts (lines 99-114)
# =============================================================================

class TestLoadEnabledDistricts:

    _REGISTRY = (
        "districts:\n"
        "  Denver Public Schools:\n"
        "    url: https://denver.example.com\n"
        "    scraper: applitrack\n"
        "  Aurora Public Schools:\n"
        "    url: https://aurora.example.com\n"
        "    scraper: workday\n"
    )

    def _write_files(
        self,
        tmp_path: Path,
        district_names: list,
        registry: Optional[str] = None,
    ):
        d = tmp_path / "districts.txt"
        r = tmp_path / "registry.yaml"
        d.write_text("\n".join(district_names) + "\n")
        r.write_text(registry if registry is not None else self._REGISTRY)
        return str(d), str(r)

    def test_happy_path_returns_config_with_name(self, tmp_path):
        """Protects against: the 'name' key not being injected into the returned
        dict so the scraper factory raises KeyError('name') on every district."""
        d, r = self._write_files(tmp_path, ["Denver Public Schools"])
        result = load_enabled_districts(d, r)
        assert len(result) == 1
        assert result[0]["name"] == "Denver Public Schools"
        assert result[0]["url"] == "https://denver.example.com"
        assert result[0]["scraper"] == "applitrack"

    def test_district_not_in_registry_raises_value_error(self, tmp_path):
        """Protects against: silently skipping districts listed in districts.txt
        but missing from the registry, making them never scraped without warning."""
        d, r = self._write_files(tmp_path, ["Phantom District That Does Not Exist"])
        with pytest.raises(ValueError, match="Phantom District That Does Not Exist"):
            load_enabled_districts(d, r)

    def test_missing_districts_file_raises(self, tmp_path):
        """Protects against: missing districts.txt returning [] and silently
        bringing up the server with no active districts to scrape."""
        r = tmp_path / "registry.yaml"
        r.write_text(self._REGISTRY)
        with pytest.raises(FileNotFoundError):
            load_enabled_districts(str(tmp_path / "missing.txt"), str(r))

    def test_missing_registry_file_raises(self, tmp_path):
        """Protects against: missing registry.yaml silently returning {} so every
        district in districts.txt raises ValueError and nothing is scraped."""
        d = tmp_path / "districts.txt"
        d.write_text("Denver Public Schools\n")
        with pytest.raises(FileNotFoundError):
            load_enabled_districts(str(d), str(tmp_path / "missing.yaml"))

    def test_multiple_districts_returned_in_order(self, tmp_path):
        """Protects against: only the first matching district being returned
        or results in wrong order disrupting scrape scheduling."""
        d, r = self._write_files(
            tmp_path,
            ["Denver Public Schools", "Aurora Public Schools"],
        )
        result = load_enabled_districts(d, r)
        assert len(result) == 2
        assert result[0]["name"] == "Denver Public Schools"
        assert result[1]["name"] == "Aurora Public Schools"

    def test_comment_lines_in_districts_file_ignored(self, tmp_path):
        """Protects against: comment lines being passed to the registry lookup
        and raising ValueError('# comment not found in registry')."""
        d = tmp_path / "districts.txt"
        r = tmp_path / "registry.yaml"
        d.write_text("# Active\nDenver Public Schools\n# Archived\n")
        r.write_text(self._REGISTRY)
        result = load_enabled_districts(str(d), str(r))
        assert len(result) == 1
        assert result[0]["name"] == "Denver Public Schools"

    def test_registry_entry_copied_not_mutated(self, tmp_path):
        """Protects against: in-place mutation of the registry dict when injecting
        'name', which would corrupt repeated calls sharing the same dict object."""
        d, r = self._write_files(tmp_path, ["Denver Public Schools"])
        result1 = load_enabled_districts(d, r)
        result2 = load_enabled_districts(d, r)
        assert result1[0]["name"] == result2[0]["name"]
        assert result1[0]["url"] == result2[0]["url"]

    def test_empty_districts_file_returns_empty_list(self, tmp_path):
        """Protects against: crashing when no districts are currently enabled,
        which is valid during a maintenance window or initial deployment."""
        d = tmp_path / "districts.txt"
        r = tmp_path / "registry.yaml"
        d.write_text("")
        r.write_text(self._REGISTRY)
        result = load_enabled_districts(str(d), str(r))
        assert result == []
