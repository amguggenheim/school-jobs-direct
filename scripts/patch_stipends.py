#!/usr/bin/env python3
"""
Patch salary_rules.stipends for Colorado districts with known stipend data.

Run from the Render shell:
  python scripts/patch_stipends.py

Districts updated:
  - Falcon School District 49     → nbct $1,750 (midpoint), sped_pct 15 (15% differential)
  - Pueblo City Schools D60       → sped_signon $5,000 (one-time sign-on)
  - Poudre School District        → phd $1,500
  - Douglas County School District→ sped $3,900 (midpoint of $2,600–$5,200)
  - Mesa County Valley District 51→ notes updated (non-recurring 2025-26 lump sum)

Inactive (no salary_rules row yet — update when schedule is imported):
  - Colorado Springs District 11  → bilingual $3,000 (250/mo), sped_center $3,000
  - Academy District 20           → sped_signon $10,000
"""

import os, sys, json
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

try:
    import psycopg2
    import psycopg2.extras
except ImportError:
    print("ERROR: psycopg2 not installed")
    sys.exit(1)

DATABASE_URL = os.environ.get("DATABASE_URL")
if not DATABASE_URL:
    print("ERROR: DATABASE_URL not set")
    sys.exit(1)

SCHOOL_YEAR = "2025-2026"

# Each entry: (district_name, stipend_patch, notes_append)
# stipend_patch is merged into (not replacing) existing stipends
PATCHES = [
    (
        "Falcon School District 49",
        {"nbct": 1750, "sped_pct": 15},
        None,
    ),
    (
        "Pueblo City Schools D60",
        {"sped_signon": 5000},
        None,
    ),
    (
        "Poudre School District",
        {"phd": 1500},
        None,
    ),
    (
        "Douglas County School District",
        {"sped": 3900},
        None,
    ),
    (
        "Mesa County Valley District 51",
        {},
        "2025-26 includes non-recurring lump sum of 2.3% of base (max $3,000) in addition to regular salary.",
    ),
]

conn = psycopg2.connect(DATABASE_URL)
cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

ok, skipped = 0, 0
for district, stipend_patch, notes_append in PATCHES:
    cur.execute(
        "SELECT stipends, notes FROM salary_rules WHERE district_name = %s AND school_year = %s",
        (district, SCHOOL_YEAR),
    )
    row = cur.fetchone()
    if not row:
        print(f"  SKIP  {district} — no salary_rules row for {SCHOOL_YEAR}")
        skipped += 1
        continue

    existing_stipends = row["stipends"] or {}
    merged = {**existing_stipends, **stipend_patch}

    existing_notes = row["notes"] or ""
    new_notes = existing_notes
    if notes_append and notes_append not in existing_notes:
        new_notes = (existing_notes + " " + notes_append).strip()

    cur.execute(
        "UPDATE salary_rules SET stipends = %s, notes = %s WHERE district_name = %s AND school_year = %s",
        (json.dumps(merged), new_notes, district, SCHOOL_YEAR),
    )
    changes = []
    if stipend_patch:
        changes.append(f"stipends: {stipend_patch}")
    if notes_append:
        changes.append("notes updated")
    print(f"  OK    {district} — {', '.join(changes)}")
    ok += 1

conn.commit()
cur.close()
conn.close()
print(f"\nDone: {ok} updated, {skipped} skipped (no row)")
