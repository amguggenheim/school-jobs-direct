"""Auto-tag colorado_districts.csv with portal_type based on URL fingerprinting.

Run once to add/update the portal_type column:
    python3 scripts/tag_districts.py

Fingerprint rules:
    go.boarddocs.com                    → boarddocs
    community.highbond.com              → diligent
    community.diligentoneplatform.com   → diligent
    meetings.boardbook.org              → boardbook
    (no recognised URL in any portal column) → unknown

Writes the updated CSV in-place.  Original is backed up as
data/colorado_districts.csv.bak before writing.
"""
from __future__ import annotations

import csv
import shutil
import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_CSV_PATH = _PROJECT_ROOT / "data" / "colorado_districts.csv"

_BOARDDOCS_FP  = "go.boarddocs.com"
_DILIGENT_FPS  = ("community.highbond.com", "community.diligentoneplatform.com")
_BOARDBOOK_FP  = "meetings.boardbook.org"


def _detect_portal(row: dict) -> str:
    bdu = (row.get("boarddocs_url") or "").lower()
    dlu = (row.get("diligent_url")  or "").lower()
    bbu = (row.get("boardbook_url") or "").lower()

    # Direct match in the correct column
    if _BOARDDOCS_FP in bdu:
        return "boarddocs"
    if any(fp in dlu for fp in _DILIGENT_FPS):
        return "diligent"
    if _BOARDBOOK_FP in bbu:
        return "boardbook"

    # Cross-contamination: look in all columns
    all_urls = bdu + " " + dlu + " " + bbu
    if _BOARDDOCS_FP in all_urls:
        return "boarddocs"
    if any(fp in all_urls for fp in _DILIGENT_FPS):
        return "diligent"
    if _BOARDBOOK_FP in all_urls:
        return "boardbook"

    return "unknown"


def main() -> None:
    if not _CSV_PATH.exists():
        print(f"ERROR: CSV not found at {_CSV_PATH}", file=sys.stderr)
        sys.exit(1)

    # Backup
    bak = _CSV_PATH.with_suffix(".csv.bak")
    shutil.copy2(_CSV_PATH, bak)
    print(f"Backup created: {bak}")

    rows: list[dict] = []
    with open(_CSV_PATH, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        rows = list(reader)

    # Ensure portal_type column exists
    if "portal_type" not in fieldnames:
        fieldnames.append("portal_type")

    counts: dict[str, int] = {}
    for row in rows:
        pt = _detect_portal(row)
        row["portal_type"] = pt
        counts[pt] = counts.get(pt, 0) + 1

    with open(_CSV_PATH, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    print(f"Tagged {len(rows)} districts:")
    for pt, n in sorted(counts.items()):
        print(f"  {pt:12s}  {n}")
    print(f"Updated: {_CSV_PATH}")


if __name__ == "__main__":
    main()
