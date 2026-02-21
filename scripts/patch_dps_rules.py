#!/usr/bin/env python3
"""
One-time script: patch DPS salary rules (longevity, National Board, max entry).

Salary rules are stored as one row per district. This stores the current-year
rules (2022-2025) as the primary record, with historical context in notes.

Usage:
  ADMIN_API_KEY=xxx python scripts/patch_dps_rules.py
  ADMIN_API_KEY=xxx ADMIN_URL=https://your-app.onrender.com python scripts/patch_dps_rules.py
"""
import os, sys, json, urllib.request

BASE_URL = os.environ.get("ADMIN_URL", "https://school-jobs-direct.onrender.com")
API_KEY  = os.environ.get("ADMIN_API_KEY", "")

if not API_KEY:
    print("ERROR: set ADMIN_API_KEY env var")
    sys.exit(1)

LANE_NOTE = (
    "Longevity (10 yrs DCTA service in last 15 yrs): 1 lane change, cap MA+54, "
    "or $2,000 base increase if already at MA+54/Doctorate. Once per career. "
    "National Board / Advanced License: 1 lane change, cap MA+54, "
    "or $2,000 base increase if already at MA+54/Doctorate. Once per career. "
    "| 2017-2022 rules were identical except Longevity was based on years of service "
    "without the 15-year window requirement."
)

NOTES = (
    "2022-2025: Max 10 yrs experience at hire (12 yrs for hard-to-fill positions "
    "hired after Aug 1 2019). "
    "2017-2022: Max 10 yrs experience at hire."
)

payload = json.dumps({
    "school_year": "2024-2025",
    "rules": {
        "max_entry_experience": 10,
        "notes": NOTES,
        "stipends": {},
        "lane_advancement_note": LANE_NOTE,
        "placement_guarantee": (
            "Max 10 years experience credit at hire. "
            "Hard-to-fill positions hired after Aug 1, 2019: max 12 years."
        ),
    }
}).encode()

url = f"{BASE_URL}/api/admin/salary-wizard/district/Denver%20Public%20Schools/rules"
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
