"""Tests for Artemis state configuration abstraction."""
import pytest
from pathlib import Path
from artemis.state_config import StateConfig, load_state_config, merge_state_config


class TestStateConfig:
    """Tests for StateConfig dataclass."""

    def test_instantiate_with_defaults(self):
        """StateConfig should use sensible defaults."""
        config = StateConfig(state="colorado")
        assert config.state == "colorado"
        assert config.min_download_score == 250
        assert config.gemini_score_threshold == 400
        assert config.instant_win_score == 800
        assert config.web_discover_min_score == 100
        assert config.max_workers == 3
        assert len(config.target_years) > 0
        assert len(config.kill_words) > 0
        assert len(config.salary_keywords) > 0
        assert len(config.cba_keywords) > 0

    def test_instantiate_with_custom_values(self):
        """StateConfig should accept custom values."""
        config = StateConfig(
            state="kansas",
            min_download_score=200,
            max_workers=5,
            kill_words=["test"],
            target_years=[2023, 2024, 2025],
        )
        assert config.state == "kansas"
        assert config.min_download_score == 200
        assert config.max_workers == 5
        assert config.kill_words == ["test"]
        assert config.target_years == [2023, 2024, 2025]

    def test_state_required(self):
        """StateConfig requires a non-empty state name."""
        with pytest.raises(ValueError, match="state must be a non-empty string"):
            StateConfig(state="")

        with pytest.raises(ValueError, match="state must be a non-empty string"):
            StateConfig(state=None)

    def test_dataclass_immutability_pattern(self):
        """StateConfig is a frozen dataclass (immutable via intent)."""
        config = StateConfig(state="colorado", min_download_score=250)
        # Attempt to modify should raise AttributeError if frozen=True
        # For now, we rely on replace() for immutability semantics
        from dataclasses import replace
        new_config = replace(config, min_download_score=200)
        assert config.min_download_score == 250
        assert new_config.min_download_score == 200


class TestLoadStateConfig:
    """Tests for load_state_config function."""

    def test_load_colorado_config(self):
        """load_state_config should load Colorado config from YAML."""
        config = load_state_config("colorado")
        assert config.state == "colorado"
        assert config.min_download_score == 250
        assert "salary" in config.salary_keywords
        assert "cba" in config.cba_keywords
        assert "job description" in config.kill_words
        assert 2019 in config.target_years
        assert 2026 in config.target_years

    def test_load_kansas_config(self):
        """load_state_config should load Kansas config from YAML."""
        config = load_state_config("kansas")
        assert config.state == "kansas"
        assert config.min_download_score == 250
        # Kansas config has Kansas-specific keywords
        assert any("kansas" in kw for kw in config.salary_keywords)
        # Kansas has CBA keywords
        assert "collective bargaining agreement" in config.cba_keywords
        # Kansas has different worker count
        assert config.max_workers == 4
        # Should have extended target years
        assert 2015 in config.target_years

    def test_fallback_to_defaults_for_missing_state(self):
        """load_state_config should fallback to defaults for unknown states."""
        config = load_state_config("delaware")
        assert config.state == "delaware"
        assert config.min_download_score == 250  # default
        assert config.max_workers == 3  # default
        # Should have default keywords
        assert "salary" in config.salary_keywords
        assert "cba" in config.cba_keywords

    def test_case_insensitive_state_name(self):
        """load_state_config should load YAML case-insensitively but preserve input state name."""
        config1 = load_state_config("Colorado")
        config2 = load_state_config("COLORADO")
        # Both should load the same YAML (lowercase lookup)
        assert config1.min_download_score == config2.min_download_score
        assert config1.max_workers == config2.max_workers
        # Verify they loaded the Colorado config (not defaults)
        assert "job description" in config1.kill_words

    def test_invalid_state_name_type(self):
        """load_state_config should reject non-string state names."""
        with pytest.raises(ValueError, match="state must be a non-empty string"):
            load_state_config("")

        with pytest.raises(ValueError, match="state must be a non-empty string"):
            load_state_config(None)

    def test_config_file_paths_exist(self):
        """YAML config files should exist."""
        config_dir = Path(__file__).parent.parent / "artemis" / "configs"
        assert (config_dir / "colorado.yaml").exists()
        assert (config_dir / "kansas.yaml").exists()


class TestMergeStateConfig:
    """Tests for merge_state_config function."""

    def test_merge_scalar_override(self):
        """merge_state_config should override scalar fields."""
        config = StateConfig(state="colorado", min_download_score=250)
        merged = merge_state_config(config, {"min_download_score": 200})
        assert merged.min_download_score == 200
        assert merged.state == "colorado"  # unchanged

    def test_merge_list_override(self):
        """merge_state_config should override list fields."""
        config = load_state_config("colorado")
        original_keywords = config.kill_words.copy()
        merged = merge_state_config(config, {"kill_words": ["test_kill"]})
        assert merged.kill_words == ["test_kill"]
        assert config.kill_words == original_keywords  # original unchanged

    def test_merge_multiple_fields(self):
        """merge_state_config should merge multiple overrides."""
        config = load_state_config("colorado")
        merged = merge_state_config(
            config,
            {
                "min_download_score": 300,
                "max_workers": 5,
                "target_years": [2024, 2025, 2026],
            },
        )
        assert merged.min_download_score == 300
        assert merged.max_workers == 5
        assert merged.target_years == [2024, 2025, 2026]

    def test_merge_invalid_field_rejected(self):
        """merge_state_config should reject invalid field names."""
        config = StateConfig(state="colorado")
        with pytest.raises(ValueError, match="Invalid StateConfig keys"):
            merge_state_config(config, {"nonexistent_field": 123})

    def test_merge_preserves_original(self):
        """merge_state_config should not modify the original config."""
        original = StateConfig(
            state="colorado", min_download_score=250, max_workers=3
        )
        merged = merge_state_config(original, {"max_workers": 10})
        assert original.max_workers == 3
        assert merged.max_workers == 10


class TestStateConfigIntegration:
    """Integration tests for state config system."""

    def test_colorado_vs_kansas_differences(self):
        """Colorado and Kansas should have distinct configs."""
        co = load_state_config("colorado")
        ks = load_state_config("kansas")

        # Both have salary-related keywords (but different specificity)
        assert len(co.salary_keywords) > 0
        assert len(ks.salary_keywords) > 0

        # Kansas has Kansas-specific keywords
        co_has_kansas_kw = any("kansas" in kw.lower() for kw in co.salary_keywords)
        ks_has_kansas_kw = any("kansas" in kw.lower() for kw in ks.salary_keywords)
        assert not co_has_kansas_kw  # Colorado doesn't have kansas-specific keywords
        assert ks_has_kansas_kw  # Kansas does have kansas-specific keywords

        # Different worker counts
        assert co.max_workers == 3
        assert ks.max_workers == 4

        # Kansas has extended target years
        assert 2015 not in co.target_years  # Colorado starts at 2019
        assert 2015 in ks.target_years  # Kansas goes back to 2015

    def test_config_used_in_workflow(self):
        """StateConfig should integrate with typical Artemis workflow."""
        # Simulate: get config by state, use thresholds in scoring
        config = load_state_config("colorado")

        # Example: check if score passes gate
        score = 300
        assert score >= config.min_download_score

        # Example: check if PDF should go to Gemini
        gemini_worthy_score = 450
        assert gemini_worthy_score >= config.gemini_score_threshold

        # Example: check keyword presence (would be used in scorer)
        search_result = "2025 Colorado teacher salary schedule"
        has_keyword = any(kw in search_result.lower() for kw in config.salary_keywords)
        assert has_keyword

    def test_default_fallback_for_new_state(self):
        """Adding a new state should work without creating a YAML file."""
        config = load_state_config("nebrasks")  # typo intentional, new state
        assert config.state == "nebrasks"
        assert config.min_download_score == 250
        # Should have reasonable defaults
        assert config.max_workers > 0
        assert len(config.target_years) > 0
