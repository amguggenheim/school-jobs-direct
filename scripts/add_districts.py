#!/usr/bin/env python3
"""
OneBoard District Importer — batch-add districts to config/district_registry.yaml
from a CSV spreadsheet.

Usage:
  python3 scripts/add_districts.py districts.csv
  python3 scripts/add_districts.py districts.csv --dry-run   # preview without saving
  python3 scripts/add_districts.py --template                # print a sample CSV

CSV columns (header row required):
  name        required  Full district name
  region      required  e.g. "Northern Colorado" or "Denver Metro"
  city_state  required  e.g. "Fort Collins, CO"
  url         required  District website or job board URL
  scraper     optional  applitrack | oracle_hcm | workday | redrover |
                        schoolspring | infor_paradox | browser | generic_html
                        (defaults to generic_html if blank)
  notes       optional  Free text — ATS name, slug, anything useful
  active      optional  TRUE or FALSE (defaults to TRUE)
"""
from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

import yaml

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
REGISTRY_PATH = _PROJECT_ROOT / "config" / "district_registry.yaml"

VALID_SCRAPERS = {
    "applitrack", "oracle_hcm", "workday", "redrover",
    "schoolspring", "infor_paradox", "browser", "generic_html",
}

SAMPLE_CSV = """\
name,region,city_state,url,scraper,notes,active
Poudre School District,Northern Colorado,"Fort Collins, CO",https://www.psdschools.org,applitrack,Frontline/AppliTrack,TRUE
Thompson School District,Northern Colorado,"Loveland, CO",https://www.thompsonschools.org,applitrack,Frontline/AppliTrack,TRUE
Greeley-Evans Weld RE-5J,Northern Colorado,"Greeley, CO",https://www.greeleyschools.org,applitrack,,TRUE
Colorado Springs D11,Colorado Springs,"Colorado Springs, CO",https://www.d11.org,oracle_hcm,,TRUE
"""


def load_registry() -> dict:
    if not REGISTRY_PATH.exists():
        return {"districts": {}}
    with open(REGISTRY_PATH, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    if "districts" not in data:
        data["districts"] = {}
    return data


def save_registry(data: dict) -> None:
    with open(REGISTRY_PATH, "w", encoding="utf-8") as f:
        yaml.dump(data, f, default_flow_style=False, allow_unicode=True, sort_keys=False)


def parse_csv(path: Path) -> list[dict]:
    rows = []
    with open(path, encoding="utf-8-sig") as f:  # utf-8-sig handles Excel BOM
        reader = csv.DictReader(f)
        for i, row in enumerate(reader, start=2):  # start=2 because row 1 is header
            # Strip whitespace from all values
            row = {k.strip().lower(): v.strip() for k, v in row.items() if k}

            name = row.get("name", "")
            if not name:
                print(f"  Row {i}: skipping — no district name")
                continue

            url = row.get("url", "")
            if not url:
                print(f"  Row {i}: skipping '{name}' — no URL")
                continue

            region = row.get("region", "")
            city_state = row.get("city_state", "")
            scraper = row.get("scraper", "").lower() or "generic_html"
            notes = row.get("notes", "")
            active_raw = row.get("active", "true").lower()
            active = active_raw not in ("false", "0", "no")

            if scraper not in VALID_SCRAPERS:
                print(f"  Row {i}: '{name}' — unknown scraper '{scraper}', defaulting to generic_html")
                scraper = "generic_html"

            entry: dict = {
                "region": region,
                "city_state": city_state,
                "url": url,
                "scraper": scraper,
            }
            if notes:
                entry["notes"] = notes
            if not active:
                entry["active"] = False

            rows.append({"name": name, "entry": entry})

    return rows


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Batch-add districts to district_registry.yaml from a CSV file",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python3 scripts/add_districts.py new_districts.csv
  python3 scripts/add_districts.py new_districts.csv --dry-run
  python3 scripts/add_districts.py --template > template.csv
""",
    )
    parser.add_argument("csv_file", nargs="?", help="Path to CSV file")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview changes without saving",
    )
    parser.add_argument(
        "--template",
        action="store_true",
        help="Print a sample CSV template and exit",
    )
    args = parser.parse_args()

    if args.template:
        print(SAMPLE_CSV, end="")
        return

    if not args.csv_file:
        parser.print_help()
        sys.exit(1)

    csv_path = Path(args.csv_file)
    if not csv_path.exists():
        print(f"File not found: {csv_path}")
        sys.exit(1)

    registry = load_registry()
    existing = registry["districts"]

    rows = parse_csv(csv_path)
    if not rows:
        print("No valid rows found in CSV.")
        sys.exit(1)

    added = []
    skipped = []

    for row in rows:
        name = row["name"]
        if name in existing:
            skipped.append(name)
        else:
            added.append(name)
            if not args.dry_run:
                existing[name] = row["entry"]

    # Summary
    print(f"\nCSV:      {csv_path}")
    print(f"Registry: {REGISTRY_PATH}")
    print(f"Mode:     {'DRY RUN — no changes saved' if args.dry_run else 'LIVE'}")
    print()

    if added:
        print(f"Adding {len(added)} district(s):")
        for name in added:
            print(f"  + {name}")
    if skipped:
        print(f"\nSkipping {len(skipped)} already in registry:")
        for name in skipped:
            print(f"  ~ {name}")

    if not args.dry_run and added:
        save_registry(registry)
        print(f"\nSaved → {REGISTRY_PATH}")
    elif args.dry_run:
        print("\n(dry run — run without --dry-run to save)")
    else:
        print("\nNothing to add.")


if __name__ == "__main__":
    main()
