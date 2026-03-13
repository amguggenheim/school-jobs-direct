"""Populate county and coli_index columns on the districts table.

Source: MIT Living Wage Calculator (1 Adult, 0 Children), Denver County = 100 baseline.
Run once after deploy: python3 scripts/populate_coli.py
"""
import csv
import os
import sys

import psycopg2

# District → (county, coli_index) mapping from data/colorado_districts.csv
DISTRICT_COLI = {
    "Denver Public Schools": ("Denver", 100),
    "Jeffco Public Schools": ("Jefferson", 103),
    "Cherry Creek Schools": ("Arapahoe", 102),
    "Douglas County SD": ("Douglas", 114),
    "Aurora Public Schools": ("Adams", 100),
    "Adams 12 Five Star": ("Adams", 100),
    "Boulder Valley SD": ("Boulder", 102),
    "Poudre School District": ("Larimer", 100),
    "St. Vrain Valley SD": ("Boulder", 102),
    "Thompson School District": ("Larimer", 100),
    "Academy SD 20": ("El Paso", 91),
    "Greeley-Evans District 6": ("Weld", 92),
    "Mesa County Valley SD 51": ("Mesa", 81),
    "Littleton Public Schools": ("Arapahoe", 102),
    "Brighton SD 27J": ("Adams", 100),
    "Pueblo City Schools D60": ("Pueblo", 79),
    "Colorado Springs SD 11": ("El Paso", 91),
    "Falcon SD 49": ("El Paso", 91),
    "Harrison SD 2": ("El Paso", 91),
    "Cheyenne Mountain SD 12": ("El Paso", 91),
    "Widefield SD 3": ("El Paso", 91),
    "Fountain-Fort Carson SD 8": ("El Paso", 91),
    "Pueblo County SD 70": ("Pueblo", 79),
    "Adams County SD 14": ("Adams", 100),
    "Westminster Public Schools": ("Adams", 100),
    "Mapleton Public Schools": ("Adams", 100),
    "Englewood Schools": ("Arapahoe", 102),
    "Montrose County SD RE-1J": ("Montrose", 84),
    "Delta County SD 50J": ("Delta", 83),
    "Eagle County Schools RE-50J": ("Eagle", 110),
    "Summit SD RE-1": ("Summit", 112),
    "Roaring Fork SD RE-1": ("Garfield", 97),
    "Steamboat Springs SD RE-2": ("Routt", 112),
    "Durango SD 9-R": ("La Plata", 96),
    "Gunnison Watershed SD RE-1J": ("Gunnison", 87),
    "Woodland Park RE-2": ("Teller", 88),
    "Elizabeth SD C-1": ("Elbert", 99),
    "Aspen SD 1": ("Pitkin", 106),
    "Telluride SD R-1": ("San Miguel", 95),
    "Grand Valley SD 35J": ("Garfield", 97),
    "Weld RE-4 (Windsor)": ("Weld", 92),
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
            for district, (county, coli) in DISTRICT_COLI.items():
                cur.execute(
                    "UPDATE districts SET county = %s, coli_index = %s WHERE name = %s",
                    (county, coli, district),
                )
                if cur.rowcount:
                    updated += 1
                    print(f"  {district} → {county} (COLI {coli})")
                else:
                    print(f"  SKIP {district} (not in DB)")
            conn.commit()
            print(f"\nUpdated {updated} districts.")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
