"""Tests for artemis/utils/state_planner.py

Target: StatePlanner planning and config generation.

Run with: pytest tests/test_state_planner.py -v
"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from artemis.utils.state_planner import (
    StatePlanner,
    generate_state_config_from_plan,
    save_state_plan,
)


class TestStatePlannerInit:
    """Test StatePlanner initialization."""

    def test_init_default_model(self):
        """StatePlanner initializes with default Sonnet model."""
        planner = StatePlanner()
        assert planner.model == "claude-3-5-sonnet-20241022"
        assert planner.client is not None

    def test_init_custom_model(self):
        """StatePlanner accepts custom model."""
        planner = StatePlanner(model="claude-3-5-opus-20241022")
        assert planner.model == "claude-3-5-opus-20241022"

    def test_init_without_anthropic_sdk(self):
        """StatePlanner raises ImportError if anthropic not installed."""
        with patch.dict("sys.modules", {"anthropic": None}):
            with pytest.raises(ImportError, match="anthropic SDK required"):
                StatePlanner()


class TestPlanStateScrapingMocked:
    """Test plan_state_scraping with mocked API calls."""

    def _mock_plan_response(self, state: str) -> dict:
        """Generate realistic mock plan response."""
        return {
            "state": state,
            "high_yield_targets": [
                f"{state} State Teachers Association",
                f"{state.title()} Education Association",
                "Kansas City Public Schools",
                "Topeka Unified School District",
                "Kansas State Department of Education",
            ],
            "search_keywords": [
                f"{state} salary schedule",
                f"{state} teacher cba",
                f"{state} collective bargaining agreement",
                f"{state} master agreement",
                f"{state} teacher contract",
                "kansas teacher compensation",
                "kansas cba agreement",
                "kansas salary grid",
            ],
            "recommended_scrapers": [
                {"name": "direct_crawl", "yield": "high"},
                {"name": "wayback", "yield": "high"},
                {"name": "nctq", "yield": "medium"},
                {"name": "union_associations", "yield": "medium"},
                {"name": "search_engines", "yield": "medium"},
            ],
            "confidence": "high",
            "rationale": f"{state} has strong public records laws and active teacher unions.",
        }

    def test_plan_state_scraping_success(self):
        """plan_state_scraping returns valid dict with required keys."""
        planner = StatePlanner()

        mock_response = MagicMock()
        mock_response.content = [
            MagicMock(
                text=json.dumps(self._mock_plan_response("Kansas"))
            )
        ]

        with patch.object(planner.client.messages, "create", return_value=mock_response):
            plan = planner.plan_state_scraping("Kansas")

        # Verify structure
        assert plan["state"] == "Kansas"
        assert "high_yield_targets" in plan
        assert "search_keywords" in plan
        assert "recommended_scrapers" in plan
        assert "confidence" in plan
        assert len(plan["high_yield_targets"]) > 0
        assert len(plan["search_keywords"]) > 0
        assert len(plan["recommended_scrapers"]) > 0

    def test_plan_with_json_code_fence(self):
        """plan_state_scraping handles ```json response."""
        planner = StatePlanner()
        response_text = f"""
Here's the plan:

```json
{json.dumps(self._mock_plan_response("Kansas"))}
```
"""

        mock_response = MagicMock()
        mock_response.content = [MagicMock(text=response_text)]

        with patch.object(planner.client.messages, "create", return_value=mock_response):
            plan = planner.plan_state_scraping("Kansas")

        assert plan["state"] == "Kansas"
        assert "high_yield_targets" in plan

    def test_plan_with_triple_backtick(self):
        """plan_state_scraping handles ``` response."""
        planner = StatePlanner()
        response_text = f"""
```
{json.dumps(self._mock_plan_response("Kansas"))}
```
"""

        mock_response = MagicMock()
        mock_response.content = [MagicMock(text=response_text)]

        with patch.object(planner.client.messages, "create", return_value=mock_response):
            plan = planner.plan_state_scraping("Kansas")

        assert plan["state"] == "Kansas"

    def test_plan_json_parse_error(self):
        """plan_state_scraping handles JSON parse failure gracefully."""
        planner = StatePlanner()

        mock_response = MagicMock()
        mock_response.content = [MagicMock(text="not valid json {")]

        with patch.object(planner.client.messages, "create", return_value=mock_response):
            plan = planner.plan_state_scraping("Kansas")

        assert "error" in plan
        assert plan["error"] == "JSON parse failed"
        assert plan["state"] == "Kansas"

    def test_plan_api_error(self):
        """plan_state_scraping handles API errors."""
        planner = StatePlanner()

        with patch.object(
            planner.client.messages, "create", side_effect=Exception("API error")
        ):
            plan = planner.plan_state_scraping("Kansas")

        assert "error" in plan
        assert plan["state"] == "Kansas"


class TestGenerateStateConfig:
    """Test generate_state_config_from_plan."""

    def _sample_plan(self) -> dict:
        """Generate sample plan."""
        return {
            "state": "Kansas",
            "high_yield_targets": [
                "Kansas NEA",
                "Topeka USD 501",
                "Kansas City Public Schools",
            ],
            "search_keywords": [
                "kansas salary schedule",
                "kansas teacher cba",
                "kansas master agreement",
            ],
            "recommended_scrapers": [
                {"name": "direct_crawl", "yield": "high"},
                {"name": "wayback", "yield": "high"},
            ],
            "confidence": "high",
            "rationale": "Strong public records + active unions.",
        }

    def test_generate_valid_yaml(self):
        """generate_state_config_from_plan produces valid YAML."""
        plan = self._sample_plan()
        yaml_content = generate_state_config_from_plan("Kansas", plan)

        # Check key sections exist
        assert "min_download_score: 250" in yaml_content
        assert "target_years:" in yaml_content
        assert "kill_words:" in yaml_content
        assert "salary_keywords:" in yaml_content
        assert "cba_keywords:" in yaml_content

    def test_generate_includes_keywords(self):
        """generate_state_config_from_plan includes search keywords."""
        plan = self._sample_plan()
        yaml_content = generate_state_config_from_plan("Kansas", plan)

        for keyword in plan["search_keywords"][:5]:
            assert keyword.lower() in yaml_content.lower()

    def test_generate_includes_targets(self):
        """generate_state_config_from_plan includes high-yield targets."""
        plan = self._sample_plan()
        yaml_content = generate_state_config_from_plan("Kansas", plan)

        # Check targets are in comments
        for target in plan["high_yield_targets"][:3]:
            assert target in yaml_content

    def test_generate_with_error_plan(self):
        """generate_state_config_from_plan handles error plans."""
        plan = {"state": "Kansas", "error": "API timeout"}
        yaml_content = generate_state_config_from_plan("Kansas", plan)

        assert "error" in yaml_content.lower() or "auto-generated" in yaml_content
        assert "min_download_score: 250" in yaml_content

    def test_generate_rationale_in_config(self):
        """generate_state_config_from_plan includes rationale."""
        plan = self._sample_plan()
        yaml_content = generate_state_config_from_plan("Kansas", plan)

        # Rationale should be in comments
        assert "rationale:" in yaml_content


class TestSaveStatePlan:
    """Test save_state_plan file persistence."""

    def test_save_creates_config_file(self, tmp_path):
        """save_state_plan creates YAML file."""
        plan = {
            "state": "Kansas",
            "high_yield_targets": ["Kansas NEA"],
            "search_keywords": ["kansas salary"],
            "recommended_scrapers": [{"name": "direct_crawl", "yield": "high"}],
            "confidence": "high",
            "rationale": "test",
        }

        config_file = save_state_plan("Kansas", plan, str(tmp_path))

        assert config_file.exists()
        assert config_file.suffix == ".yaml"
        assert config_file.name == "kansas.yaml"

    def test_save_config_readable(self, tmp_path):
        """Saved config is readable and contains expected content."""
        plan = {
            "state": "Kansas",
            "high_yield_targets": ["Kansas NEA"],
            "search_keywords": ["kansas salary"],
            "recommended_scrapers": [{"name": "direct_crawl", "yield": "high"}],
            "confidence": "high",
            "rationale": "test",
        }

        config_file = save_state_plan("Kansas", plan, str(tmp_path))
        content = config_file.read_text()

        assert "min_download_score:" in content
        assert "kansas" in content.lower()

    def test_save_creates_directory(self, tmp_path):
        """save_state_plan creates parent directories as needed."""
        plan = {
            "state": "Kansas",
            "high_yield_targets": [],
            "search_keywords": [],
            "recommended_scrapers": [],
            "confidence": "medium",
            "rationale": "test",
        }

        nested_path = tmp_path / "nested" / "configs"
        config_file = save_state_plan("Kansas", plan, str(nested_path))

        assert config_file.parent.exists()
        assert config_file.exists()


class TestStatePlannerIntegration:
    """Integration tests (can be skipped with --co on CI)."""

    @pytest.mark.skip(reason="Requires ANTHROPIC_API_KEY")
    def test_plan_real_api_call(self):
        """Full integration: plan_state_scraping with real API."""
        planner = StatePlanner()
        plan = planner.plan_state_scraping("Kansas")

        # Verify response structure (may timeout or fail if no API key)
        assert plan.get("state") or plan.get("error")
        if "error" not in plan:
            assert "high_yield_targets" in plan
            assert "search_keywords" in plan

    @pytest.mark.skip(reason="Requires ANTHROPIC_API_KEY")
    def test_round_trip_plan_save_load(self, tmp_path):
        """Full integration: plan → save → load roundtrip."""
        planner = StatePlanner()
        plan = planner.plan_state_scraping("Kansas")

        if "error" in plan:
            pytest.skip(f"Planning failed: {plan['error']}")

        config_file = save_state_plan("Kansas", plan, str(tmp_path))
        content = config_file.read_text()

        # Verify YAML is well-formed
        assert "min_download_score:" in content
        assert "target_years:" in content
