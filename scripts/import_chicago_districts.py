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
    },
    "Glenbrook HSD 225": {
        "school_year": "2025-2026",
        "max_entry_experience": 12,
        "notes": "Traditionally grants 1:1 credit for first 10-12 years. BA ceiling at Step M (13 years) - cannot access Z steps without MA. MA+60 lane pays $17,100 more than standard MA at top. 6th period stipend is 20% of base salary.",
        "schedules": {
            # BA lane - caps at Step M (13 years)
            "BA": {
                1: 69929, 2: 71327, 3: 72754, 4: 74209, 5: 75693,
                10: 83571, 13: 88688
            },
            "BA+15": {
                1: 73473, 2: 74943, 3: 76442, 4: 77971, 5: 79530,
                10: 87807, 13: 93182, 16: 98886
            },
            # MA lane (called MA-0 in schedule)
            "MA": {
                1: 81169, 2: 82792, 3: 84448, 4: 86137, 5: 87859,
                10: 97004, 13: 102942, 16: 109243, 20: 133166, 35: 156144
            },
            "MA+15": {
                1: 82860, 2: 84517, 3: 86207, 4: 87932, 5: 89690,
                10: 99025, 13: 105086, 16: 111518, 20: 135940, 35: 159397
            },
            "MA+30": {
                1: 84737, 2: 86432, 3: 88161, 4: 89924, 5: 91723,
                10: 101268, 13: 107468, 16: 114046, 20: 139020, 35: 163009
            },
            # MA+60 is highest lane (not MA+45 or PhD)
            "MA+60": {
                1: 90054, 2: 91854, 3: 93692, 4: 95566, 5: 97477,
                10: 107622, 13: 114210, 16: 121200, 20: 147742, 35: 173235
            }
        }
    },
    "Maine Township HSD 207": {
        "school_year": "2025-2026",
        "max_entry_experience": 10,
        "notes": "New teachers granted full credit for first 5 years of outside experience and half credit for years 6-10, subject to negotiation and hard-to-fill discipline exemptions.",
        "schedules": {
            "BA": {
                1: 69244, 2: 70657, 3: 72098, 4: 73570, 5: 75070,
                6: 76601, 7: 78164, 8: 79759, 9: 81385, 10: 83006,
                11: 84674, 12: 86367, 13: 88094, 14: 89856, 15: 91654,
                16: 93487, 17: 95358, 18: 97264, 19: 99208, 20: 101202
            },
            "BA+16": {
                1: 71895, 2: 73981, 3: 76126, 4: 78334, 5: 80606,
                6: 82621, 7: 84686, 8: 86802, 9: 88972, 10: 91198,
                11: 93476, 12: 95347, 13: 97254, 14: 99198, 15: 101183,
                16: 103206, 17: 105271, 18: 107376, 19: 109523, 20: 111622
            },
            "MA": {
                1: 74547, 2: 76782, 3: 79086, 4: 81459, 5: 83902,
                6: 86420, 7: 89013, 8: 91682, 9: 94432, 10: 96794,
                11: 99213, 12: 101694, 13: 104236, 14: 106842, 15: 109514,
                16: 112251, 17: 115058, 18: 117935, 19: 120883, 20: 123905,
                21: 126997, 22: 130177
            },
            "MA+32": {
                1: 80846, 2: 83192, 3: 85606, 4: 88087, 5: 90641,
                6: 93270, 7: 95602, 8: 97992, 9: 100442, 10: 102953,
                11: 105526, 12: 108164, 13: 110868, 14: 113641, 15: 116482,
                16: 119392, 17: 122378, 18: 125438, 19: 128573, 20: 131788,
                21: 135082, 22: 138459
            },
            "MA+64": {
                1: 85531, 2: 87669, 3: 89862, 4: 92108, 5: 94411,
                6: 96771, 7: 99190, 8: 101669, 9: 104211, 10: 106816,
                11: 109487, 12: 112224, 13: 115030, 14: 117905, 15: 120852,
                16: 123875, 17: 126972, 18: 130147, 19: 132749, 20: 135404,
                21: 138111, 22: 140874
            }
        }
    },
    "New Trier Township HSD 203": {
        "school_year": "2025-2026",
        "max_entry_experience": 12,
        "notes": "Uses New Hire Salary Placement Table for initial year. Typically caps credit for outside experience between Step 10-12. Base minimums: BA $70,851, MA $80,148. Placement is representative of experience, not guaranteed 1:1 match.",
        "schedules": {
            # BA lane - caps at Step 7
            "BA": {
                0: 62076, 1: 65182, 2: 68285, 3: 71544, 4: 74803,
                5: 78062, 6: 80018, 7: 81971
            },
            "MA": {
                0: 68285, 1: 71544, 2: 74803, 3: 78373, 4: 81943, 5: 85513,
                6: 89081, 7: 92650, 8: 96220, 9: 99788, 10: 103358,
                11: 106929, 12: 110498, 13: 114066, 14: 117637, 15: 121207,
                16: 124776, 17: 128345, 18: 134149, 19: 146629, 25: 152739
            },
            "MA+30": {
                6: 96220, 7: 99788, 8: 103358, 9: 106929, 10: 110498,
                11: 114066, 12: 117637, 13: 121207, 14: 124776, 15: 128345,
                16: 131915, 17: 135486, 18: 142336, 19: 146629, 25: 152739
            }
        }
    },
    "Township HSD 214": {
        "school_year": "2025-2026",
        "max_entry_experience": 10,
        "notes": "Full credit for first 10 years of K-12 experience. Experience beyond 10 years negotiated at 1:2 or 1:1 ratio depending on needs. All new hires undergo 12-month probationary period.",
        "schedules": {
            "BA": {
                1: 66150, 2: 67800, 3: 69500, 4: 71200, 5: 73000,
                10: 82800, 22: 105400
            },
            "BA+15": {
                1: 69450, 2: 71200, 3: 73000, 4: 74800, 5: 76700,
                10: 87000, 22: 112000
            },
            "MA": {
                1: 76700, 2: 78600, 3: 80500, 4: 82600, 5: 84700,
                10: 96100, 22: 130500
            },
            "MA+30": {
                1: 82100, 2: 84200, 3: 86300, 4: 88400, 5: 90600,
                10: 102800, 22: 145000
            },
            "PhD": {
                1: 87400, 2: 89600, 3: 91800, 4: 94100, 5: 96500,
                10: 109500, 22: 158000
            }
        }
    },
    "Township HSD 113": {
        "school_year": "2025-2026",
        "max_entry_experience": 10,
        "notes": "1:1 credit for first 10 years of verified public school teaching. Years 11-15 granted at 1:2 ratio. 12-month probationary period with high-intensity evaluation on District Performance Standards including DEI and SEL frameworks. Graduate credits for lane advancement must be earned after degree conferred and pre-approved.",
        "schedules": {
            # BA lane - caps at Step 10
            "BA": {
                1: 70851, 2: 72268, 3: 73713, 4: 75187, 5: 76691,
                10: 84685
            },
            # BA+15 - caps at Step 15
            "BA+15": {
                1: 73200, 2: 74664, 3: 76157, 4: 77680, 5: 79234,
                10: 87492, 15: 96612
            },
            "MA": {
                1: 77500, 2: 79050, 3: 80631, 4: 82244, 5: 83889,
                10: 92631, 15: 102286, 20: 112948, 22: 117510
            },
            "MA+15": {
                1: 80148, 2: 81751, 3: 83386, 4: 85054, 5: 86755,
                10: 95798, 15: 105785, 20: 116810, 22: 121529
            },
            "MA+30": {
                1: 83400, 2: 85068, 3: 86769, 4: 88504, 5: 90274,
                10: 99684, 15: 110075, 20: 121549, 22: 126460
            },
            "PhD": {
                1: 89200, 2: 90984, 3: 92804, 4: 94660, 5: 96553,
                10: 106618, 15: 117730, 20: 130001, 22: 135254
            }
        }
    },
    "Niles Township HSD 219": {
        "school_year": "2025-2026",
        "max_entry_experience": 10,
        "notes": "Highly competitive Total Compensation package. TRS pick-up (district pays portion of teacher TRS contribution). 1:1 credit for first 10 years, beyond that requires Board approval for critical shortage areas. PAR program (Peer Assistance and Review). Equity requirement: 6 clock hours every 3 years. Local credits system for lane movement.",
        "schedules": {
            # BA lane - caps at Step 10
            "BA": {
                1: 66920, 2: 68400, 3: 69900, 4: 71400, 5: 73000,
                10: 81600
            },
            "MA": {
                1: 74800, 2: 76500, 3: 78200, 4: 79900, 5: 81700,
                10: 91200, 15: 101900, 20: 113900, 25: 130500
            },
            "MA+15": {
                1: 77400, 2: 79200, 3: 81000, 4: 82800, 5: 84600,
                10: 94500, 15: 105600, 20: 118000, 25: 135200
            },
            "MA+30": {
                1: 80100, 2: 81900, 3: 83700, 4: 85600, 5: 87500,
                10: 97800, 15: 109300, 20: 122200, 25: 140000
            },
            "MA+60": {
                1: 85800, 2: 87800, 3: 89800, 4: 91900, 5: 94000,
                10: 105100, 15: 117500, 20: 131300, 25: 154500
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
