#!/usr/bin/env python3
"""
State Job Scraper Readiness Analyzer.

Analyzes a state's districts to determine which job posting platforms (ATS) are
most prevalent, and recommends scraper priorities for multi-state expansion.

Usage:
    python3 scripts/assign_state_job_scrapers.py Colorado
    python3 scripts/assign_state_job_scrapers.py Massachusetts --dry-run
    python3 scripts/assign_state_job_scrapers.py "New York"

Output: ATS distribution + recommended scraper priority order
"""

from __future__ import annotations

import argparse
import csv
import logging
import sys
from pathlib import Path

# Add parent directory to path so we can import artemis
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from artemis.utils.ats_detector import ATS, detect_ats, group_districts_by_ats

logging.basicConfig(level=logging.WARNING)


def load_districts_from_csv(csv_path: Path) -> list[dict]:
    """Load districts from a state CSV file."""
    if not csv_path.exists():
        raise FileNotFoundError(f"Districts CSV not found: {csv_path}")

    districts = []
    with open(csv_path, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            districts.append(row)

    return districts


def main():
    parser = argparse.ArgumentParser(
        description="Analyze ATS distribution for a state and recommend scraper priorities"
    )
    parser.add_argument(
        "state", help='State name (e.g., "Colorado", "Massachusetts", "Texas")'
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Analyze without making changes",
    )
    args = parser.parse_args()

    # Normalize state name to CSV filename (lowercase, no spaces)
    state_name = args.state.strip()
    csv_filename = state_name.lower().replace(" ", "_") + "_districts.csv"
    csv_path = Path(__file__).resolve().parent.parent / "data" / csv_filename

    print(f"\n{'='*60}")
    print(f"{state_name.upper()} JOB SCRAPER READINESS ANALYSIS")
    print(f"{'='*60}\n")

    # Load districts
    try:
        districts = load_districts_from_csv(csv_path)
    except FileNotFoundError as e:
        print(f"ERROR: {e}")
        return 1

    if not districts:
        print(f"ERROR: No districts found in {csv_path}")
        return 1

    print(f"Analyzing {len(districts)} districts...\n")

    # Detect ATS for each district
    print("Detecting ATS platforms (this may take a moment)...\n")
    grouped = group_districts_by_ats(districts)

    # Report by ATS (sorted by count descending)
    print(f"{'ATS Platform':<20} {'Count':>6} {'Percentage':>12}")
    print("-" * 40)

    total = len(districts)
    sorted_groups = sorted(grouped.items(), key=lambda x: -len(x[1]))

    for ats, dists in sorted_groups:
        if len(dists) > 0:
            pct = 100 * len(dists) / total
            print(f"{ats.value:<20} {len(dists):>6} {pct:>11.1f}%")

    # Recommend priority (skip UNKNOWN)
    print(f"\n{'='*60}")
    print("RECOMMENDED SCRAPER PRIORITY:")
    print(f"{'='*60}\n")

    priority = 1
    for ats, dists in sorted_groups:
        if dists and ats != ATS.UNKNOWN:
            pct = 100 * len(dists) / total
            print(f"{priority}. {ats.value.replace('_', ' ').title():<20} {len(dists):>3} districts ({pct:>5.1f}%)")
            priority += 1

    # Summary
    unknown_count = len(grouped[ATS.UNKNOWN])
    if unknown_count > 0:
        unknown_pct = 100 * unknown_count / total
        print(f"\nNote: {unknown_count} districts ({unknown_pct:.1f}%) could not be detected.")
        print(
            "      (Website unreachable, no ATS indicators found, or using custom system)"
        )

    print("\nNext steps:")
    print("  1. Implement scrapers for top 3 platforms")
    print("  2. Test with 5-10 sample districts per ATS")
    print("  3. Monitor for new ATS patterns in undetected districts")
    print(f"\nDataset: {csv_path}")

    return 0


if __name__ == "__main__":
    exit(main())
