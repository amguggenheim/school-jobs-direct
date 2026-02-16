#!/usr/bin/env python3
"""
Import all salary schedule data from CSV files in data/ directory.
"""

import os
import sys
from pathlib import Path

# Add parent directory to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from import_salary_data import import_salary_schedules, import_salary_rules
from storage.postgres_db import PostgresDB

def main():
    DATABASE_URL = os.environ.get("DATABASE_URL")
    if not DATABASE_URL:
        print("ERROR: DATABASE_URL environment variable not set")
        sys.exit(1)

    db = PostgresDB(DATABASE_URL)
    data_dir = Path(__file__).parent.parent / "data"

    # Import all individual salary schedules
    schedule_files = sorted(data_dir.glob("*_salary_schedule.csv"))
    print(f"Found {len(schedule_files)} salary schedule files\n")

    for csv_file in schedule_files:
        district_name = csv_file.stem.replace("_salary_schedule", "")
        print(f"Importing {district_name}...")
        try:
            import_salary_schedules(str(csv_file), db)
        except Exception as e:
            print(f"  ✗ Error importing {district_name}: {e}")

    # Import salary rules
    rules_file = data_dir / "salary_rules.csv"
    if rules_file.exists():
        print("\nImporting salary rules...")
        try:
            import_salary_rules(str(rules_file), db)
        except Exception as e:
            print(f"  ✗ Error importing rules: {e}")

    print("\n✓ All imports complete!")
    db.close()

if __name__ == "__main__":
    main()
