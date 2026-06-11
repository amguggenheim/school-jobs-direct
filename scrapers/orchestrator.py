#!/usr/bin/env python3
"""Job posting orchestrator with multi-state + ATS auto-detection."""

import argparse
import logging
import os
import sys
from pathlib import Path

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent.parent))

logging.basicConfig(level=logging.INFO, format='%(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)


def get_scrapers_for_ats(ats_platform: str) -> list[str]:
    """Map ATS platform to scraper names."""
    mapping = {
        "applitrack": ["applitrack"],
        "workday": ["workday"],
        "peoplesoft": ["peoplesoft"],
        "oracle_hcm": ["oracle_hcm"],
        "jazzhr": ["jazzhr"],
        "paradox": ["paradox"],
        "schoolspring": ["schoolspring"],
        "edjoin": ["edjoin"],
        "redrover": ["redrover"],
        "unknown": ["generic_html"],
    }
    return mapping.get(ats_platform, [])


def main():
    parser = argparse.ArgumentParser(
        description="Harvest job postings from school districts (multi-state with ATS auto-detection)"
    )
    parser.add_argument("--state", default="colorado", help="State (colorado, kansas, massachusetts, etc.)")
    parser.add_argument("--district", help="Single district (optional)")
    parser.add_argument("--dry-run", action="store_true", help="Report, don't harvest")
    parser.add_argument("--scrapers", help="Override auto-detected scrapers (comma-separated)")
    args = parser.parse_args()

    # Import here to avoid circular deps
    from artemis.district_registry import DistrictRegistry
    from artemis.utils.ats_detector import detect_ats, group_districts_by_ats, ATS

    # Load districts
    registry = DistrictRegistry()
    state_code = args.state[:2].upper()
    csv_path = Path("data") / f"{args.state.lower()}_districts.csv"

    if not csv_path.exists():
        logger.error(f"Districts CSV not found: {csv_path}")
        return 1

    registry.load_csv(csv_path, state=state_code)

    if args.district:
        dist = registry.get(state_code, args.district)
        if not dist:
            logger.error(f"District not found: {args.district}")
            return 1
        districts = [dist]
    else:
        districts = registry.get_by_state(state_code)

    if not districts:
        logger.error(f"No districts found for {args.state}")
        return 1

    print(f"\n{'='*70}")
    print(f"JOB POSTING ORCHESTRATOR — {args.state.upper()}")
    print(f"{'='*70}")
    print(f"Districts to harvest: {len(districts)}\n")

    # ATS detection
    grouped = group_districts_by_ats([d.to_dict() for d in districts])

    enabled_scrapers = set()
    print("DETECTED ATS PLATFORMS:")
    for ats, dists in sorted(grouped.items(), key=lambda x: -len(x[1])):
        if not dists:
            continue
        scrapers = get_scrapers_for_ats(ats.value if hasattr(ats, 'value') else ats)
        if ats != ATS.UNKNOWN:
            enabled_scrapers.update(scrapers)
            pct = 100 * len(dists) / len(districts)
            ats_name = ats.value if hasattr(ats, 'value') else str(ats)
            print(f"  {ats_name.ljust(15)}: {len(dists):3} districts ({pct:5.1f}%) → {', '.join(scrapers)}")

    if grouped.get(ATS.UNKNOWN):
        enabled_scrapers.add("generic_html")
        pct = 100 * len(grouped[ATS.UNKNOWN]) / len(districts)
        print(f"  {'unknown'.ljust(15)}: {len(grouped[ATS.UNKNOWN]):3} districts ({pct:5.1f}%) → generic_html")

    # Apply scraper filter if provided
    if args.scrapers:
        requested_scrapers = set(args.scrapers.split(","))
        enabled_scrapers = enabled_scrapers & requested_scrapers
        print(f"\n⚠️  FILTERED by --scrapers: {', '.join(sorted(args.scrapers.split(',')))}")

    print(f"\nENABLED SCRAPERS ({len(enabled_scrapers)}): {', '.join(sorted(enabled_scrapers))}")

    if args.dry_run:
        print(f"\n[DRY RUN] Would harvest from {len(districts)} districts")
        return 0

    print(f"\n✅ Starting harvest from {len(districts)} districts using {len(enabled_scrapers)} scraper(s)")
    logger.info(f"Harvesting {args.state}: {', '.join(sorted(enabled_scrapers))}")

    # Wire into the existing scrape pipeline
    try:
        from storage.postgres_db import PostgresDB

        # Verify DATABASE_URL is set (required for the orchestrator)
        if not os.environ.get("DATABASE_URL"):
            logger.error("DATABASE_URL environment variable not set")
            return 1

        db = PostgresDB()
        from web.services.scrape_orchestrator import ScrapeOrchestrator

        orchestrator = ScrapeOrchestrator(db, Path(__file__).parent.parent)

        print(f"\nConnecting to database and starting harvest...")
        result = orchestrator.run_scrape()

        # Summary
        total_new = result.total_new_jobs
        successful = len(result.district_job_counts) - len(result.district_errors)
        print(f"\n{'='*70}")
        print(f"HARVEST COMPLETE")
        print(f"{'='*70}")
        print(f"Districts scraped: {len(result.district_job_counts)}")
        print(f"Successful: {successful}")
        print(f"Failed/Blocked: {len(result.district_errors)}")
        print(f"New jobs found: {total_new}")
        print(f"\n✅ Jobs are being categorized and will appear in admin UI.")

        return 0

    except Exception as e:
        logger.error(f"Harvest failed: {e}", exc_info=True)
        return 1


if __name__ == "__main__":
    exit(main())
