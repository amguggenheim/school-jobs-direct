"""Populate county and coli_index columns on the districts table.

Source: MIT Living Wage Calculator (1 Adult, 0 Children), Denver County = 100 baseline.
Run once after deploy: python3 scripts/populate_coli.py
"""
import os
import sys

import psycopg2

# District name (as stored in DB) → (county, coli_index)
# Names must match districts.name exactly.
DISTRICT_COLI = {
    # Colorado — Denver metro
    "Denver Public Schools": ("Denver", 100),
    "Denver Public Schools Job Board": ("Denver", 100),
    "Jefferson County Public Schools": ("Jefferson", 103),
    "Cherry Creek School District": ("Arapahoe", 102),
    "Douglas County School District": ("Douglas", 114),
    "Aurora Public Schools": ("Adams", 100),
    "Adams 12 Five Star Schools": ("Adams", 100),
    "Adams County 14": ("Adams", 100),
    "Boulder Valley School District": ("Boulder", 102),
    "St Vrain Valley Schools": ("Boulder", 102),
    "Brighton 27J School District": ("Adams", 100),
    "Littleton Public Schools": ("Arapahoe", 102),
    "Westminster Public Schools": ("Adams", 100),
    "Mapleton Public Schools": ("Adams", 100),
    "Englewood Schools": ("Arapahoe", 102),
    "Sheridan School District": ("Arapahoe", 102),

    # Colorado — Front Range
    "Poudre School District": ("Larimer", 100),
    "Thompson School District": ("Larimer", 100),
    "Greeley-Evans District 6": ("Weld", 92),
    "Weld County RE-4": ("Weld", 92),
    "Weld County SD RE-5J": ("Weld", 92),

    # Colorado — Colorado Springs / Pueblo
    "Academy District 20": ("El Paso", 91),
    "Colorado Springs District 11": ("El Paso", 91),
    "Falcon School District 49": ("El Paso", 91),
    "Harrison District 2": ("El Paso", 91),
    "Widefield District 3": ("El Paso", 91),
    "Fountain-Fort Carson District 8": ("El Paso", 91),
    "Lewis-Palmer District 38": ("El Paso", 91),
    "Pueblo City Schools D60": ("Pueblo", 79),
    "Pueblo County District 70": ("Pueblo", 79),
    "Canon City Schools": ("Fremont", 82),
    "Woodland Park District": ("Teller", 88),

    # Colorado — Western Slope / Mountains
    "Mesa County Valley District 51": ("Mesa", 81),
    "Montrose County RE-1J": ("Montrose", 84),
    "Delta County SD 50J": ("Delta", 83),
    "Eagle County Schools": ("Eagle", 110),
    "Summit School District": ("Summit", 112),
    "Roaring Fork School District": ("Garfield", 97),
    "Garfield School District Re-2": ("Garfield", 97),
    "Durango School District 9-R": ("La Plata", 96),
}


def main():
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        print("ERROR: DATABASE_URL not set")
        sys.exit(1)

    conn = psycopg2.connect(db_url)
    try:
        with conn.cursor() as cur:
            updated = 0
            skipped = []
            for district, (county, coli) in DISTRICT_COLI.items():
                cur.execute(
                    "UPDATE districts SET county = %s, coli_index = %s WHERE name = %s",
                    (county, coli, district),
                )
                if cur.rowcount:
                    updated += 1
                    print(f"  {district} → {county} (COLI {coli})")
                else:
                    skipped.append(district)
            conn.commit()
            print(f"\nUpdated {updated} districts.")
            if skipped:
                print(f"Skipped {len(skipped)} (not in DB):")
                for s in skipped:
                    print(f"  {s}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
