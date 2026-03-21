#!/usr/bin/env python3
"""
Patch Greeley-Evans District 6 salary rules: add experience_to_step bands.

The 2025-26 CBA placement rule maps prior experience to starting step (Steps 1-25).
Uses jsonb_set so only experience_to_step is touched — cba_pdf_key and other fields
are preserved.

Usage:
  DATABASE_URL=postgres://... python scripts/patch_greeley_rules.py
"""
import os, sys, json
import psycopg2
import psycopg2.extras

DATABASE_URL = os.environ.get("DATABASE_URL", "")
if not DATABASE_URL:
    print("ERROR: set DATABASE_URL env var")
    sys.exit(1)

DISTRICT = "Greeley School District 6"
SCHOOL_YEAR = "2025-2026"

# CBA placement rule: years of prior experience → starting step number
# Steps 1-25 in the salary schedule; step number = experience_years in salary_schedules table
EXPERIENCE_TO_STEP = [
    {"min": 0,  "max": 4,   "step": 1},
    {"min": 5,  "max": 7,   "step": 5},
    {"min": 8,  "max": 9,   "step": 8},
    {"min": 10, "max": 10,  "step": 10},
    {"min": 11, "max": 11,  "step": 11},
    {"min": 12, "max": 12,  "step": 12},
    {"min": 13, "max": 13,  "step": 13},
    {"min": 14, "max": 14,  "step": 14},
    {"min": 15, "max": 999, "step": 15},
]

conn = psycopg2.connect(DATABASE_URL)
conn.autocommit = True
cur = conn.cursor()

# Use jsonb_set to update only experience_to_step; leave all other extra_rules intact.
# Also clear max_entry_experience — the step-band IS the cap.
cur.execute(
    r"""
    UPDATE salary_rules
    SET
        extra_rules = jsonb_set(
            COALESCE(extra_rules, '{}'::jsonb),
            '{experience_to_step}',
            %s::jsonb
        ),
        max_entry_experience = NULL,
        updated_at = NOW()
    WHERE district_name = %s
      AND school_year = %s
    """,
    (json.dumps(EXPERIENCE_TO_STEP), DISTRICT, SCHOOL_YEAR),
)

if cur.rowcount == 0:
    print(f"No row found for '{DISTRICT}' / '{SCHOOL_YEAR}' — inserting new rules row.")
    cur.execute(
        r"""
        INSERT INTO salary_rules (district_name, school_year, extra_rules, updated_at)
        VALUES (%s, %s, %s::jsonb, NOW())
        ON CONFLICT (district_name, school_year) DO UPDATE
        SET extra_rules = jsonb_set(
                COALESCE(salary_rules.extra_rules, '{}'::jsonb),
                '{experience_to_step}',
                EXCLUDED.extra_rules -> 'experience_to_step'
            ),
            max_entry_experience = NULL,
            updated_at = NOW()
        """,
        (DISTRICT, SCHOOL_YEAR, json.dumps({"experience_to_step": EXPERIENCE_TO_STEP})),
    )
    print(f"Inserted rules for '{DISTRICT}' / '{SCHOOL_YEAR}'.")
else:
    print(f"Updated experience_to_step for '{DISTRICT}' / '{SCHOOL_YEAR}'.")

# Verify
cur.execute(
    "SELECT max_entry_experience, extra_rules->>'experience_to_step' FROM salary_rules "
    "WHERE district_name = %s AND school_year = %s",
    (DISTRICT, SCHOOL_YEAR),
)
row = cur.fetchone()
if row:
    print(f"  max_entry_experience = {row[0]}")
    bands = json.loads(row[1]) if row[1] else []
    print(f"  experience_to_step   = {len(bands)} bands")
    for b in bands:
        rng = f"{b['min']}+" if b['max'] >= 999 else (f"{b['min']}" if b['min'] == b['max'] else f"{b['min']}-{b['max']}")
        print(f"    {rng} yrs -> step {b['step']}")

cur.close()
conn.close()
print("Done.")
