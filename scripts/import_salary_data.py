#!/usr/bin/env python3
"""
Import salary schedule data from CSV files.

CSV Format for salary grid (salary_schedule.csv):
district_name,school_year,experience_years,education_lane,salary_amount
Boulder Valley School District,2024-2026,0,BA,50000
Boulder Valley School District,2024-2026,0,MA,55000
...

CSV Format for rules (salary_rules.csv):
district_name,school_year,max_entry_experience,nbct_stipend,notes
Boulder Valley School District,2024-2026,15,2000,"Graduate credits must be from accredited institution"
...
"""

import csv
import json
import os
import sys
from pathlib import Path

# Add parent directory to path
sys.path.insert(0, str(Path(__file__).parent.parent))

import psycopg2.extras
from storage.postgres_db import PostgresDB

def import_salary_schedules(csv_file: str, db: PostgresDB):
    """Import salary grid from CSV with validation."""
    # Validation bounds
    SALARY_MIN = 25_000
    SALARY_MAX = 250_000
    EXPERIENCE_MAX = 50

    with open(csv_file, 'r') as f:
        reader = csv.DictReader(f)
        count = 0
        skipped = 0
        for row_num, row in enumerate(reader, start=2):  # Start at 2 (1 is header)
            try:
                experience = int(row['experience_years'])
                salary = int(row['salary_amount'])

                # Validate experience
                if experience < 0 or experience > EXPERIENCE_MAX:
                    print(f"⚠️  Row {row_num}: Invalid experience {experience}, skipping")
                    skipped += 1
                    continue

                # Validate salary
                if salary < SALARY_MIN or salary > SALARY_MAX:
                    print(
                        f"⚠️  Row {row_num}: Invalid salary ${salary:,} for "
                        f"{row['district_name']}, skipping"
                    )
                    skipped += 1
                    continue

                with db._cursor() as cur:
                    cur.execute(
                        """INSERT INTO salary_schedules
                           (district_name, school_year, experience_years, education_lane, salary_amount)
                           VALUES (%s, %s, %s, %s, %s)
                           ON CONFLICT (district_name, school_year, experience_years, education_lane)
                           DO UPDATE SET salary_amount = EXCLUDED.salary_amount""",
                        (
                            row['district_name'],
                            row['school_year'],
                            experience,
                            row['education_lane'],
                            salary
                        )
                    )
                count += 1
            except (ValueError, KeyError) as e:
                print(f"⚠️  Row {row_num}: Parse error - {e}, skipping")
                skipped += 1
                continue

        print(f"✓ Imported {count} salary schedule entries")
        if skipped > 0:
            print(f"⚠️  Skipped {skipped} invalid rows")

def import_salary_rules(csv_file: str, db: PostgresDB):
    """Import salary rules from CSV."""
    with open(csv_file, 'r') as f:
        reader = csv.DictReader(f)
        count = 0
        for row in reader:
            stipends = {}
            if row.get('nbct_stipend'):
                stipends['nbct'] = int(row['nbct_stipend'])

            lane_defs = {}
            # Add lane definitions if provided in future

            with db._cursor() as cur:
                cur.execute(
                    """INSERT INTO salary_rules
                       (district_name, school_year, max_entry_experience, stipends, lane_definitions, notes)
                       VALUES (%s, %s, %s, %s, %s, %s)
                       ON CONFLICT (district_name)
                       DO UPDATE SET
                         school_year = EXCLUDED.school_year,
                         max_entry_experience = EXCLUDED.max_entry_experience,
                         stipends = EXCLUDED.stipends,
                         notes = EXCLUDED.notes""",
                    (
                        row['district_name'],
                        row['school_year'],
                        int(row.get('max_entry_experience', 0)) if row.get('max_entry_experience') else None,
                        psycopg2.extras.Json(stipends),
                        psycopg2.extras.Json(lane_defs),
                        row.get('notes', '')
                    )
                )
            count += 1
        print(f"✓ Imported {count} district rules")

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python import_salary_data.py <schedule_csv> [rules_csv]")
        print("\nExample:")
        print("  python scripts/import_salary_data.py data/salary_schedule.csv data/salary_rules.csv")
        sys.exit(1)

    DATABASE_URL = os.environ.get("DATABASE_URL")
    if not DATABASE_URL:
        print("ERROR: DATABASE_URL environment variable not set")
        sys.exit(1)

    db = PostgresDB(DATABASE_URL)

    schedule_csv = sys.argv[1]
    if os.path.exists(schedule_csv):
        print(f"Importing salary schedules from {schedule_csv}...")
        import_salary_schedules(schedule_csv, db)
    else:
        print(f"Schedule CSV not found: {schedule_csv}")

    if len(sys.argv) > 2:
        rules_csv = sys.argv[2]
        if os.path.exists(rules_csv):
            print(f"Importing salary rules from {rules_csv}...")
            import_salary_rules(rules_csv, db)
        else:
            print(f"Rules CSV not found: {rules_csv}")

    print("\n✓ Import complete!")
    db.close()
