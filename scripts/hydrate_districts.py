"""Hydration script: merges district_registry.yaml + colorado_districts.csv into
the unified `districts` PostgreSQL table.

Run once to backfill existing data, then safe to re-run (idempotent upserts).
After this, both ScrapeOrchestrator and Artemis read from the same DB table.

Usage:
    python3 scripts/hydrate_districts.py              # dry-run (default)
    python3 scripts/hydrate_districts.py --apply       # write to DB
"""
from __future__ import annotations

import csv
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from utils.config_loader import load_yaml


# ---------------------------------------------------------------------------
# Name normalization: CSV names don't always match YAML names.
# This map resolves known mismatches.  Keys = CSV "district" column (lowered),
# Values = canonical YAML name.
# ---------------------------------------------------------------------------

_CSV_TO_YAML_NAME: dict[str, str] = {
    "adams 12 five star": "Adams 12 Five Star Schools",
    "jeffco public schools": "Jefferson County Public Schools",
    "cherry creek schools": "Cherry Creek School District",
    "boulder valley sd": "Boulder Valley School District",
    "douglas county sd": "Douglas County School District",
    "st. vrain valley sd": "St Vrain Valley Schools",
    "poudre school district": "Poudre School District",
    "thompson school district": "Thompson School District",
    "brighton sd 27j": "Brighton 27J School District",
    "mesa county valley sd 51": "Mesa County Valley School District 51",
    "pueblo city schools d60": "Pueblo City Schools",
    "littleton public schools": "Littleton Public Schools",
    "academy sd 20": "Academy School District 20",
    "greeley-evans district 6": "Greeley-Evans School District 6",
    "colorado springs sd 11": "Colorado Springs School District 11",
    "falcon sd 49": "Falcon School District 49",
    "harrison sd 2": "Harrison School District 2",
    "cheyenne mountain sd 12": "Cheyenne Mountain School District 12",
    "widefield sd 3": "Widefield School District 3",
    "fountain-fort carson sd 8": "Fountain-Fort Carson School District 8",
    "pueblo county sd 70": "Pueblo County School District 70",
    "adams county sd 14": "Adams County 14",
    "westminster public schools": "Westminster Public Schools",
    "mapleton public schools": "Mapleton Public Schools",
    "englewood schools": "Englewood Schools",
    "montrose county sd re-1j": "Montrose County School District RE-1J",
    "delta county sd 50j": "Delta County School District 50J",
    "eagle county schools re-50j": "Eagle County Schools RE 50J",
    "summit sd re-1": "Summit School District RE-1",
    "roaring fork sd re-1": "Roaring Fork School District RE-1",
    "steamboat springs sd re-2": "Steamboat Springs School District RE-2",
    "durango sd 9-r": "Durango School District 9-R",
    "gunnison watershed sd re-1j": "Gunnison Watershed School District RE-1J",
    "woodland park re-2": "Woodland Park School District RE-2",
    "elizabeth sd c-1": "Elizabeth School District C-1",
    "aspen sd 1": "Aspen School District 1",
    "telluride sd r-1": "Telluride School District R-1",
    "grand valley sd 35j": "Grand Valley School District 35J",
    "weld re-4 (windsor)": "Weld RE-4 School District",
}


def _infer_portal_type(d: dict) -> str:
    """Infer the board meeting portal type from URLs."""
    if d.get("boarddocs_url"):
        return "boarddocs"
    if d.get("diligent_url"):
        url = d["diligent_url"].lower()
        if "highbond" in url or "diligent" in url:
            return "diligent"
    if d.get("boardbook_url"):
        return "boardbook"
    return ""


def _resolve_csv_name(csv_name: str, yaml_names: set[str]) -> str | None:
    """Try to match a CSV district name to a YAML canonical name."""
    # 1. Check explicit alias map
    alias = _CSV_TO_YAML_NAME.get(csv_name.lower().strip())
    if alias and alias in yaml_names:
        return alias

    # 2. Exact match (case-insensitive)
    for yn in yaml_names:
        if yn.lower() == csv_name.lower():
            return yn

    # 3. Substring match (CSV name appears in YAML name or vice versa)
    csv_lower = csv_name.lower()
    for yn in yaml_names:
        yn_lower = yn.lower()
        if csv_lower in yn_lower or yn_lower in csv_lower:
            return yn

    return None


def load_csv_data(csv_path: Path) -> dict[str, dict]:
    """Load CSV into {csv_district_name: {domain, boarddocs_url, ...}}."""
    rows = {}
    with open(csv_path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            name = (row.get("district") or "").strip()
            if not name:
                continue
            rows[name] = {
                "domain": (row.get("domain") or "").strip(),
                "boarddocs_url": (row.get("boarddocs_url") or "").strip(),
                "diligent_url": (row.get("diligent_url") or "").strip(),
                "boardbook_url": (row.get("boardbook_url") or "").strip(),
                "website_url": (row.get("website_url") or "").strip(),
            }
    return rows


def hydrate(dry_run: bool = True) -> None:
    """Main hydration logic."""
    # --- Load YAML (source of truth for scraper config) ---
    yaml_path = PROJECT_ROOT / "config" / "district_registry.yaml"
    registry = load_yaml(str(yaml_path))
    yaml_districts = registry.get("districts", {})
    yaml_names = set(yaml_districts.keys())

    # --- Load CSV (source of truth for Artemis portal URLs) ---
    csv_path = PROJECT_ROOT / "data" / "colorado_districts.csv"
    csv_data = load_csv_data(csv_path) if csv_path.exists() else {}

    # --- Match CSV rows to YAML names ---
    csv_matched: dict[str, dict] = {}  # yaml_name -> csv portal data
    csv_unmatched: list[str] = []

    for csv_name, portal_data in csv_data.items():
        yaml_name = _resolve_csv_name(csv_name, yaml_names)
        if yaml_name:
            csv_matched[yaml_name] = portal_data
        else:
            csv_unmatched.append(csv_name)

    # --- Build merged records ---
    merged: list[dict] = []
    for name, info in yaml_districts.items():
        record = {
            "name": name,
            "region": info.get("region", ""),
            "city_state": info.get("city_state", ""),
            "url": info.get("url", ""),
            "scraper": info.get("scraper", "generic_html"),
            "notes": info.get("notes", ""),
            "active": info.get("active", True),
            # Portal URLs from CSV (empty if not a Colorado district)
            "domain": "",
            "boarddocs_url": "",
            "diligent_url": "",
            "boardbook_url": "",
            "website_url": "",
            "portal_type": "",
        }
        if name in csv_matched:
            portal = csv_matched[name]
            record.update(portal)
            record["portal_type"] = _infer_portal_type(portal)

        merged.append(record)

    # --- Report ---
    print(f"\nYAML districts:    {len(yaml_districts)}")
    print(f"CSV districts:     {len(csv_data)}")
    print(f"CSV matched:       {len(csv_matched)}")
    print(f"CSV unmatched:     {len(csv_unmatched)}")
    if csv_unmatched:
        print(f"  Unmatched CSV names (need alias in _CSV_TO_YAML_NAME):")
        for n in csv_unmatched:
            print(f"    - {n!r}")
    print(f"Total merged:      {len(merged)}")
    print()

    if dry_run:
        print("DRY RUN — no database changes. Pass --apply to write.\n")
        for r in merged[:5]:
            portal = r["portal_type"] or "none"
            print(f"  {r['name']:40s} scraper={r['scraper']:15s} portal={portal}")
        if len(merged) > 5:
            print(f"  ... and {len(merged) - 5} more")
        return

    # --- Write to DB ---
    from storage.postgres_db import PostgresDB
    DATABASE_URL = os.environ.get("DATABASE_URL", "")
    if not DATABASE_URL:
        print("ERROR: DATABASE_URL not set.")
        sys.exit(1)

    db = PostgresDB(DATABASE_URL)

    # Ensure new columns exist
    with db._cursor() as cur:
        for col in ("domain", "boarddocs_url", "diligent_url", "boardbook_url", "website_url", "portal_type"):
            cur.execute(f"ALTER TABLE districts ADD COLUMN IF NOT EXISTS {col} TEXT DEFAULT '';")

    # Upsert all records
    sql = """
        INSERT INTO districts (name, region, city_state, url, scraper, notes, active,
                               domain, boarddocs_url, diligent_url, boardbook_url, website_url, portal_type)
        VALUES (%(name)s, %(region)s, %(city_state)s, %(url)s, %(scraper)s, %(notes)s, %(active)s,
                %(domain)s, %(boarddocs_url)s, %(diligent_url)s, %(boardbook_url)s, %(website_url)s, %(portal_type)s)
        ON CONFLICT (name) DO UPDATE SET
            region        = EXCLUDED.region,
            city_state    = EXCLUDED.city_state,
            url           = EXCLUDED.url,
            scraper       = EXCLUDED.scraper,
            notes         = EXCLUDED.notes,
            active        = EXCLUDED.active,
            domain        = EXCLUDED.domain,
            boarddocs_url = EXCLUDED.boarddocs_url,
            diligent_url  = EXCLUDED.diligent_url,
            boardbook_url = EXCLUDED.boardbook_url,
            website_url   = EXCLUDED.website_url,
            portal_type   = EXCLUDED.portal_type;
    """

    count = 0
    with db._cursor() as cur:
        for r in merged:
            cur.execute(sql, r)
            count += 1

    print(f"Upserted {count} districts into PostgreSQL.")


if __name__ == "__main__":
    apply = "--apply" in sys.argv
    hydrate(dry_run=not apply)
