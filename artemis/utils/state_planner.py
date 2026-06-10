"""Gemini-powered state scraping strategy planner.

Uses Claude (via Anthropic SDK) to generate high-yield scraping targets,
search keywords, and recommended scrapers for multi-state expansion.
"""
from __future__ import annotations

import json
import logging
from typing import Optional

logger = logging.getLogger("artemis.state_planner")


class StatePlanner:
    """Use Claude to plan multi-state scraping strategy."""

    def __init__(self, model: str = "claude-3-5-sonnet-20241022"):
        """Initialize with Anthropic client.

        Args:
            model: Claude model ID (default Sonnet for speed/cost)
        """
        try:
            from anthropic import Anthropic
        except ImportError:
            raise ImportError(
                "anthropic SDK required. Install: pip install anthropic"
            )
        self.client = Anthropic()
        self.model = model

    def plan_state_scraping(self, state: str) -> dict:
        """Generate state-specific scraping strategy via Claude.

        Returns:
        {
            "state": "Kansas",
            "high_yield_targets": ["union_site_1", "district_1", ...],
            "search_keywords": ["salary schedule kansas", ...],
            "recommended_scrapers": ["direct_crawl", "wayback", ...],
            "confidence": "high/medium",
            "rationale": "..."
        }
        """
        prompt = f"""You are an expert in finding teacher CBAs and salary schedules
for school districts.

Task: Plan scraping strategy for {state.upper()} school districts.

For {state.upper()}, identify:

1. HIGH-YIELD TARGETS
   - Which teacher unions operate in {state}?
   - Which are most likely to publish CBAs online?
   - Which districts' websites commonly list salary data?
   - List top 10-15 specific targets (union names, district names, websites)

2. SEARCH KEYWORDS
   - What search terms work best for {state} CBAs?
   - Examples: "{state} salary schedule", "{state} teacher cba"
   - List 8-12 keywords

3. RECOMMENDED SCRAPERS
   - Of these 11 scrapers, which are highest-yield for {state}?
     - direct_crawl (district/union websites)
     - wayback (archive.org historical)
     - boarddocs/boardbook (board software)
     - search_engines (Google/Bing/DDG)
     - nctq (teacher contracts DB)
     - union_associations (union sites)
     - news_search (negotiation announcements)
     - html_render (Playwright page.pdf fallback)
     - google_drive (public Drive folders)
     - propublica_990 (Form 990s)
     - cde_transparency (state financial portal)
   - Rank by expected yield (high/medium/low)

4. CONFIDENCE + RATIONALE
   - Rate overall confidence: high/medium/low
   - Explain reasoning

Format as JSON ONLY (no preamble):
{{
  "state": "{state}",
  "high_yield_targets": ["target_1", "target_2", ...],
  "search_keywords": ["keyword_1", "keyword_2", ...],
  "recommended_scrapers": [
    {{"name": "direct_crawl", "yield": "high"}},
    {{"name": "wayback", "yield": "medium"}},
    ...
  ],
  "confidence": "high",
  "rationale": "Explanation of strategy..."
}}"""

        try:
            response = self.client.messages.create(
                model=self.model,
                max_tokens=2000,
                messages=[{"role": "user", "content": prompt}],
            )

            text = response.content[0].text
            # Try to parse JSON (skip preamble if present)
            if "```json" in text:
                text = text.split("```json")[1].split("```")[0]
            elif "```" in text:
                text = text.split("```")[1].split("```")[0]

            result = json.loads(text.strip())
            return result

        except json.JSONDecodeError as e:
            logger.error(f"Failed to parse Claude response: {e}")
            return {
                "state": state,
                "error": "JSON parse failed",
                "raw_response": text[:500],
            }
        except Exception as e:
            logger.error(f"Claude API error: {e}")
            return {"state": state, "error": str(e)}


def generate_state_config_from_plan(state: str, plan: dict) -> str:
    """Convert Claude's plan into a YAML config stub.

    Args:
        state: State name (e.g., "Kansas")
        plan: Output from plan_state_scraping()

    Returns:
        YAML config content ready to be saved to artemis/configs/{state}.yaml
    """
    if "error" in plan:
        # Fallback minimal config if planning failed
        return f"""# {state} Artemis Config (auto-generated)
# Planning failed: {plan.get('error', 'unknown error')}

min_download_score: 250
target_years: [2015, 2016, 2017, 2018, 2019, 2020, 2021, 2022, 2023, 2024, 2025, 2026]
max_workers: 4

# TODO: Manually populate high-yield targets and keywords
"""

    # Extract safe data with fallbacks
    high_yield = plan.get("high_yield_targets", [])[:5]
    keywords = plan.get("search_keywords", [])[:8]
    scrapers = plan.get("recommended_scrapers", [])
    rationale = plan.get("rationale", "").replace("\n", "\n# ")

    # Build scraper priority
    scraper_lines = []
    for s in scrapers:
        if isinstance(s, dict):
            name = s.get("name", "")
            yield_val = s.get("yield", "medium")
            if name:
                scraper_lines.append(f"  # {name}: {yield_val} yield")

    yaml_content = f"""# {state} Artemis Config
# Auto-generated by StatePlanner + Claude Sonnet
# Generated: 2026-06-09

min_download_score: 250
gemini_score_threshold: 400
max_workers: 4

target_years: [2015, 2016, 2017, 2018, 2019, 2020, 2021, 2022, 2023, 2024, 2025, 2026]

# Kill words (applied to all matches)
kill_words:
  - "job description"
  - "position description"
  - "parent letter"
  - "student handbook"

# Search keywords for {state} (used by search engines + news scrapers)
salary_keywords:
{chr(10).join(f'  - "{kw}"' for kw in keywords)}

cba_keywords:
  - "collective bargaining agreement"
  - "master agreement"
  - "contract agreement"
  - "negotiated agreement"
  - "working agreement"

# High-yield targets identified by Claude:
# {chr(10).join("# " + t for t in high_yield)}

# Recommended scrapers (by expected yield):
{chr(10).join(scraper_lines)}

# Planning rationale:
# {rationale}
"""
    return yaml_content


def save_state_plan(state: str, plan: dict, vault_path: str = "artemis/configs"):
    """Save plan to disk as YAML config.

    Args:
        state: State name
        plan: Output from plan_state_scraping()
        vault_path: Directory to save config (default: artemis/configs/)
    """
    from pathlib import Path

    vault_dir = Path(vault_path)
    vault_dir.mkdir(parents=True, exist_ok=True)

    config_file = vault_dir / f"{state.lower()}.yaml"
    yaml_content = generate_state_config_from_plan(state, plan)

    config_file.write_text(yaml_content, encoding="utf-8")
    logger.info(f"Saved {state} config to {config_file}")

    return config_file
