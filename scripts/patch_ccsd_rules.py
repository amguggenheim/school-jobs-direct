#!/usr/bin/env python3
"""
One-time script: patch Cherry Creek SD salary rules (NBCT stipends, placement rules).

Salary rules are stored as one row per district. This stores the current-year
rules (2025-2026) as the primary record, with historical placement context in notes.

Usage:
  ADMIN_API_KEY=xxx python scripts/patch_ccsd_rules.py
  ADMIN_API_KEY=xxx ADMIN_URL=https://your-app.onrender.com python scripts/patch_ccsd_rules.py
"""
import os, sys, json, urllib.request

BASE_URL = os.environ.get("ADMIN_URL", "https://school-jobs-direct.onrender.com")
API_KEY  = os.environ.get("ADMIN_API_KEY", "")

if not API_KEY:
    print("ERROR: set ADMIN_API_KEY env var")
    sys.exit(1)

LANE_NOTE = (
    "Horizontal movement (lane change) granted for credits earned beyond degree. "
    "Lanes: BA, BA+30, MA, MA+30, MA+60, MA+90, PhD."
)

NOTES = (
    "2023-2024 to 2025-2026: Max 6 years experience at hire; "
    "up to 11 years for hard-to-fill positions; up to 13 years for extremely hard-to-fill. "
    "2021-2022 to 2022-2023: Max 5 years experience at hire (Step 6); "
    "up to 10 years for hard-to-fill. "
    "Starting salary (BA/0 exp): 2021-2022 ~$41,000-$44,130; "
    "2022-2023 ~$44,130-$45,686; 2023-2024 $57,000; 2025-2026 $62,000. "
    "Experience verification: New hires must submit official verification from previous "
    "districts within 30 days of hire to receive retroactive credit."
)

payload = json.dumps({
    "school_year": "2025-2026",
    "rules": {
        "max_entry_experience": 6,
        "notes": NOTES,
        "stipends": {
            "National Board (district)": "5% of base salary annually (life of certificate) + $1,000 one-time bonus at initial certification",
            "National Board (state)": "$1,600/year state stipend; $4,800/year ($3,200 additional) if teaching in a high-need school (Priority Improvement or Turnaround rated)",
        },
        "lane_advancement_note": LANE_NOTE,
        "placement_guarantee": (
            "Max 6 years experience credit at hire. "
            "Hard-to-fill positions: max 11 years. "
            "Extremely hard-to-fill positions: max 13 years. "
            "NBCTs eligible for Colorado Master Teacher certificate (extends license renewal from 5 to 7 years)."
        ),
    }
}).encode()

url = f"{BASE_URL}/api/admin/salary-wizard/district/Cherry%20Creek%20School%20District/rules"
print(f"PATCH {url}")
req = urllib.request.Request(url, data=payload, method="PATCH", headers={
    "Content-Type": "application/json",
    "X-Admin-Key": API_KEY,
})
try:
    with urllib.request.urlopen(req, timeout=20) as resp:
        result = json.loads(resp.read())
        print(f"✓ Done: {result}")
except urllib.error.HTTPError as e:
    print(f"✗ HTTP {e.code}: {e.read().decode()}")
    sys.exit(1)
