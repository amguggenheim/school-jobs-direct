#!/usr/bin/env python3
"""Import Niles salary data to production database."""

import os
import sys
from pathlib import Path

# Add parent directory to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from storage.postgres_db import PostgresDB
from scripts.import_salary_data import import_salary_schedules, import_salary_rules

def main():
    DATABASE_URL = os.environ.get("DATABASE_URL")
    if not DATABASE_URL:
        print("ERROR: DATABASE_URL environment variable not set")
        print("This script needs to connect to the production database.")
        print("Get the DATABASE_URL from Render and set it:")
        print("  export DATABASE_URL='your-database-url'")
        sys.exit(1)

    db = PostgresDB(DATABASE_URL)
    data_dir = Path(__file__).parent.parent / "data"

    print("Importing Niles Township HSD 219 salary data...")

    # Import salary schedule
    schedule_csv = data_dir / "niles_salary_schedule.csv"
    if schedule_csv.exists():
        print(f"  → Importing schedule from {schedule_csv.name}")
        import_salary_schedules(str(schedule_csv), db)
    else:
        print(f"  ✗ Schedule file not found: {schedule_csv}")

    # Import rules
    rules_csv = data_dir / "salary_rules.csv"
    if rules_csv.exists():
        print(f"  → Importing rules from {rules_csv.name}")
        import_salary_rules(str(rules_csv), db)
    else:
        print(f"  ✗ Rules file not found: {rules_csv}")

    print("\n✓ Niles salary data imported successfully!")
    db.close()

if __name__ == "__main__":
    main()
