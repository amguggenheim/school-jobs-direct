#!/usr/bin/env python3
"""Demo: Gemini-powered state expansion planner.

Usage:
    python3 scripts/plan_state_expansion.py Kansas
    python3 scripts/plan_state_expansion.py --state Delaware --save-config

Requires: ANTHROPIC_API_KEY env var set.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

# Ensure project root is importable
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from artemis.utils.state_planner import StatePlanner, save_state_plan

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("plan_state_expansion")


def main():
    parser = argparse.ArgumentParser(
        description="Plan multi-state scraping strategy via Claude."
    )
    parser.add_argument(
        "state",
        nargs="?",
        default="Kansas",
        help="State name (e.g., Kansas, Delaware, Texas). Default: Kansas",
    )
    parser.add_argument(
        "--save-config",
        action="store_true",
        help="Save plan as YAML config to artemis/configs/{state}.yaml",
    )
    parser.add_argument(
        "--output",
        default="artemis/configs",
        help="Directory for YAML config output (default: artemis/configs)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print raw JSON response (default: pretty-printed)",
    )

    args = parser.parse_args()

    logger.info(f"Planning scraping strategy for {args.state}...")

    planner = StatePlanner()
    plan = planner.plan_state_scraping(args.state)

    if "error" in plan:
        logger.error(f"Planning failed: {plan['error']}")
        if "raw_response" in plan:
            logger.error(f"Raw response: {plan['raw_response']}")
        sys.exit(1)

    # Print plan
    if args.json:
        print(json.dumps(plan, indent=2))
    else:
        print(f"\n=== {args.state} Scraping Strategy ===\n")
        print(f"Confidence: {plan.get('confidence', 'unknown')}\n")

        print("High-Yield Targets:")
        for target in plan.get("high_yield_targets", []):
            print(f"  - {target}")

        print("\nSearch Keywords:")
        for kw in plan.get("search_keywords", []):
            print(f"  - {kw}")

        print("\nRecommended Scrapers (by yield):")
        for scraper in plan.get("recommended_scrapers", []):
            if isinstance(scraper, dict):
                name = scraper.get("name", "unknown")
                yield_val = scraper.get("yield", "unknown")
                print(f"  - {name}: {yield_val}")
            else:
                print(f"  - {scraper}")

        print(f"\nRationale:\n{plan.get('rationale', '(none)')}\n")

    # Save config if requested
    if args.save_config:
        config_file = save_state_plan(args.state, plan, args.output)
        logger.info(f"Saved config to {config_file}")
        print(f"\nConfig saved: {config_file}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
