#!/usr/bin/env python3
"""Manually trigger a scrape run against production database."""
import sys
from pathlib import Path

# Add parent directory to path
sys.path.insert(0, str(Path(__file__).parent.parent))

# Import and run the scraper
from web.app import run_scrape

if __name__ == "__main__":
    print("Starting manual scrape run...")
    print("This will scrape all active districts and upsert jobs to the production database.")
    print()

    run_scrape()

    print()
    print("✓ Scrape complete!")
