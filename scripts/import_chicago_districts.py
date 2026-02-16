#!/usr/bin/env python3
"""
Quick import script for Chicago metro salary data.
Converts salary schedule data directly to database.
"""
import os
import sys
from pathlib import Path

# Add parent to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from storage.postgres_db import PostgresDB

DATABASE_URL = os.environ.get("DATABASE_URL")
if not DATABASE_URL:
    print("ERROR: DATABASE_URL not set")
    sys.exit(1)

db = PostgresDB(DATABASE_URL)

# Chicago Districts - Direct salary data
chicago_districts = {
    "Community HSD 128": {
        "school_year": "2025-2026",
        "max_entry_experience": None,
        "notes": "Salary placement at Board discretion. May not grant credit for all previous years.",
        "schedules": {
            # BA lane
            "BA": {
                1: 66328, 2: 67654, 3: 69008, 4: 70387, 5: 71795,
                6: 73231, 7: 74696, 8: 76189, 9: 77713, 10: 79268,
                11: 80854, 12: 82471, 13: 84120, 14: 85802, 15: 87518,
                16: 89269, 17: 91054
            },
            "BA+15": {
                1: 69976, 2: 71376, 3: 72803, 4: 74259, 5: 75744,
                6: 77259, 7: 78804, 8: 80380, 9: 81988, 10: 83628,
                11: 85300, 12: 87006, 13: 88746, 14: 90521, 15: 92331,
                16: 94178, 17: 96061, 18: 97983
            },
            "MA": {
                1: 74287, 2: 75773, 3: 77289, 4: 78834, 5: 80411,
                6: 82019, 7: 83659, 8: 85333, 9: 87039, 10: 88780,
                11: 90555, 12: 92367, 13: 94214, 14: 96098, 15: 98020,
                16: 99981, 17: 101981, 18: 104020, 25: 119487, 35: 145653
            },
            "MA+15": {
                1: 78267, 2: 79832, 3: 81429, 4: 83058, 5: 84719,
                6: 86413, 7: 88141, 8: 89904, 9: 91702, 10: 93536,
                11: 95407, 12: 97315, 13: 99261, 14: 101246, 15: 103271,
                16: 105337, 17: 107444, 18: 109593, 25: 125887, 35: 153456
            },
            "MA+30": {
                1: 81584, 2: 83214, 3: 84879, 4: 86576, 5: 88308,
                6: 90074, 7: 91876, 8: 93713, 9: 95587, 10: 97499,
                11: 99449, 12: 101439, 13: 103467, 14: 105537, 15: 107647,
                16: 109800, 17: 111996, 18: 114236, 25: 131221, 35: 159958
            },
            "MA+45": {
                1: 84236, 2: 85922, 3: 87639, 4: 89392, 5: 91179,
                6: 93004, 7: 94864, 8: 96761, 9: 98696, 10: 100670,
                11: 102683, 12: 104737, 13: 106832, 14: 108969, 15: 111148,
                16: 113371, 17: 115639, 18: 117951, 25: 135489, 35: 165160
            },
            "PhD": {
                1: 88449, 2: 90217, 3: 92022, 4: 93861, 5: 95739,
                6: 97654, 7: 99607, 8: 101599, 9: 103631, 10: 105704,
                11: 107817, 12: 109974, 13: 112174, 14: 114418, 15: 116705,
                16: 119040, 17: 121421, 18: 123848, 25: 142263, 35: 193578
            }
        }
    },
    "Evanston Township HSD 202": {
        "school_year": "2025-2026",
        "max_entry_experience": 12,
        "notes": "New hires placed on Hire Schedule. Typically grants year-for-year credit for outside experience up to 10-12 years.",
        "schedules": {
            "BA": {0: 63876, 1: 67072, 2: 70265, 3: 73619, 4: 76972, 5: 80326, 6: 82339, 7: 84348},
            "MA": {
                0: 70265, 1: 73619, 2: 76972, 3: 80646, 4: 84319, 5: 87993,
                6: 91664, 7: 95337, 8: 99010, 9: 102682, 10: 106355,
                11: 110030, 12: 113702, 13: 117374, 14: 121048, 15: 124722,
                16: 128395, 17: 132067, 18: 138039, 19: 150881, 25: 157168
            },
            "MA+30": {
                6: 99010, 7: 102682, 8: 106355, 9: 110030, 10: 113702,
                11: 117374, 12: 121048, 13: 124722, 14: 128395, 15: 132067,
                16: 135741, 17: 139415, 18: 146464, 19: 150881, 25: 157168
            }
        }
    }
}

def import_districts():
    """Import all Chicago districts"""
    for district_name, data in chicago_districts.items():
        print(f"\n{'='*60}")
        print(f"Importing: {district_name}")
        print(f"{'='*60}")

        # Import salary rules
        with db._cursor() as cur:
            cur.execute(
                """INSERT INTO salary_rules
                   (district_name, school_year, max_entry_experience, stipends, lane_definitions, notes)
                   VALUES (%s, %s, %s, %s, %s, %s)
                   ON CONFLICT (district_name)
                   DO UPDATE SET
                     school_year = EXCLUDED.school_year,
                     max_entry_experience = EXCLUDED.max_entry_experience,
                     notes = EXCLUDED.notes""",
                (district_name, data["school_year"], data["max_entry_experience"], '{}', '{}', data["notes"])
            )
        print(f"✓ Imported rules for {district_name}")

        # Import salary schedules
        count = 0
        for lane, salaries in data["schedules"].items():
            for experience, amount in salaries.items():
                with db._cursor() as cur:
                    cur.execute(
                        """INSERT INTO salary_schedules
                           (district_name, school_year, experience_years, education_lane, salary_amount)
                           VALUES (%s, %s, %s, %s, %s)
                           ON CONFLICT (district_name, school_year, experience_years, education_lane)
                           DO UPDATE SET salary_amount = EXCLUDED.salary_amount""",
                        (district_name, data["school_year"], experience, lane, amount)
                    )
                count += 1
        print(f"✓ Imported {count} salary entries")

    print(f"\n{'='*60}")
    print(f"✅ All districts imported successfully!")
    print(f"{'='*60}\n")

if __name__ == "__main__":
    import_districts()
    db.close()
