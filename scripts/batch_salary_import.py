#!/usr/bin/env python3
"""
Batch-import salary schedule PDFs into the production server.

Usage:
    ADMIN_API_KEY=<your-key> python scripts/batch_salary_import.py [--dry-run] [--cleanup]

Options:
    --dry-run   Extract only, don't import to DB
    --cleanup   After importing, delete any districts NOT in the target list

PDFs are read from ~/Desktop/Salary Schedules/.
Filename convention: "District Name - YYYY-YYYY.pdf"
Server: https://oneboardk12.com
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import requests

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
SERVER = "https://oneboardk12.com"
PDF_DIR = Path.home() / "Desktop" / "Salary Schedules"
ADMIN_KEY = os.environ.get("ADMIN_API_KEY", "")

TARGET_DISTRICTS = [
    "Westminster Public Schools",
    "Adams 12 Five Star Schools",
    "Aurora Public Schools",
    "Boulder Valley School District",
    "Cherry Creek School District",
    "Denver Public Schools",
    "Jefferson County Public Schools",
    "Poudre School District",
    "Pueblo City Schools D60",
    "St Vrain Valley Schools",
]

PDF_FILES = [
    "Westminster Public Schools - 2025-2026.pdf",
    "Adams 12 Five Star Schools - 2025-2026.pdf",
    "Aurora Public Schools - 2025-2026.pdf",
    "Boulder Valley School District - 2025-2026.pdf",
    "Cherry Creek School District - 2025-2026.pdf",
    "Denver Public Schools - 2025-2026.pdf",
    "Jefferson County Public Schools - 2025-2026.pdf",
    "Poudre School District - 2025-2026.pdf",
    "Pueblo City Schools D60- 2025-2026.pdf",
    "St Vrain Valley Schools 2025-2026.pdf",
]

EXTRACT_URL = f"{SERVER}/api/admin/salary-wizard/extract"
IMPORT_URL  = f"{SERVER}/api/admin/salary-wizard/import"
HEADERS     = {"X-Admin-Key": ADMIN_KEY}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _log(msg: str, prefix: str = "  ") -> None:
    print(prefix + msg, flush=True)


def extract_pdf(pdf_path: Path) -> dict | None:
    """POST PDF to extract endpoint. Returns parsed JSON or None on failure."""
    _log(f"Extracting {pdf_path.name}…", prefix="  ")
    try:
        with open(pdf_path, "rb") as f:
            resp = requests.post(
                EXTRACT_URL,
                headers=HEADERS,
                files={"file": (pdf_path.name, f, "application/pdf")},
                timeout=180,
            )
        if resp.status_code == 429:
            _log("Rate limited — waiting 30s then retrying…", prefix="  ⏳ ")
            time.sleep(30)
            with open(pdf_path, "rb") as f:
                resp = requests.post(
                    EXTRACT_URL,
                    headers=HEADERS,
                    files={"file": (pdf_path.name, f, "application/pdf")},
                    timeout=180,
                )
        resp.raise_for_status()
        data = resp.json()
        rows = len(data.get("schedule") or [])
        lanes = len({r["education_lane"] for r in (data.get("schedule") or [])})
        audit = data.get("audit", {})
        status = audit.get("status", "?")
        _log(f"✓ {rows} rows · {lanes} lanes · audit {status}", prefix="  ")
        return data
    except Exception as exc:
        _log(f"✗ Extract failed: {exc}", prefix="  ")
        return None


def import_data(extracted: dict) -> bool:
    """POST extracted data to import endpoint."""
    payload = {
        "district_name": extracted.get("district_name", ""),
        "school_year":   extracted.get("school_year", ""),
        "schedule":      extracted.get("schedule", []),
        "rules":         extracted.get("rules", {}),
        "extraction_flags": extracted.get("extraction_flags", {}),
        "pdf_key":       extracted.get("pdf_key", ""),
        "source_file":   extracted.get("source_file", ""),
    }
    try:
        resp = requests.post(
            IMPORT_URL,
            headers={**HEADERS, "Content-Type": "application/json"},
            data=json.dumps(payload),
            timeout=60,
        )
        resp.raise_for_status()
        data = resp.json()
        _log(f"✓ Imported {data.get('rows_inserted', '?')} rows → {payload['district_name']} {payload['school_year']}", prefix="  ")
        return True
    except Exception as exc:
        _log(f"✗ Import failed: {exc}", prefix="  ")
        return False


def cleanup_other_districts() -> None:
    """Delete salary data for districts not in TARGET_DISTRICTS."""
    _log("\nFetching current district list for cleanup…", prefix="")
    try:
        resp = requests.get(
            f"{SERVER}/api/admin/salary-coverage",
            headers=HEADERS,
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        _log(f"Could not fetch coverage: {exc}", prefix="  ✗ ")
        return

    existing = [d["district_name"] for d in data.get("districts", [])]
    to_delete = [d for d in existing if d not in TARGET_DISTRICTS]

    if not to_delete:
        _log("No extra districts to remove.", prefix="  ")
        return

    _log(f"Removing {len(to_delete)} district(s) not in target list:", prefix="  ")
    for name in to_delete:
        _log(name, prefix="    • ")

    confirm = input("\n  Confirm deletion? [y/N] ").strip().lower()
    if confirm != "y":
        _log("Skipped.", prefix="  ")
        return

    for name in to_delete:
        try:
            resp = requests.delete(
                f"{SERVER}/api/admin/salary-wizard/district/{requests.utils.quote(name, safe='')}",
                headers=HEADERS,
                timeout=30,
            )
            resp.raise_for_status()
            _log(f"✓ Deleted {name}", prefix="  ")
        except Exception as exc:
            _log(f"✗ Failed to delete {name}: {exc}", prefix="  ")
        time.sleep(0.5)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    dry_run = "--dry-run" in sys.argv
    cleanup = "--cleanup" in sys.argv

    if not ADMIN_KEY:
        print("ERROR: set ADMIN_API_KEY environment variable first.")
        print("  export ADMIN_API_KEY=your-key-here")
        sys.exit(1)

    print(f"\n{'[DRY RUN] ' if dry_run else ''}Batch salary import — {len(PDF_FILES)} districts")
    print(f"Server: {SERVER}\n")

    succeeded = 0
    failed = 0

    for filename in PDF_FILES:
        pdf_path = PDF_DIR / filename
        print(f"\n[{PDF_FILES.index(filename)+1}/{len(PDF_FILES)}] {filename}")

        if not pdf_path.exists():
            _log(f"File not found: {pdf_path}", prefix="  ✗ ")
            failed += 1
            continue

        extracted = extract_pdf(pdf_path)
        if not extracted:
            failed += 1
            time.sleep(3)
            continue

        if dry_run:
            _log("(dry run — skipping import)", prefix="  ")
            succeeded += 1
        else:
            ok = import_data(extracted)
            if ok:
                succeeded += 1
            else:
                failed += 1

        # Rate-limit buffer between PDFs
        time.sleep(5)

    print(f"\n{'─'*50}")
    print(f"Done: {succeeded} succeeded · {failed} failed")

    if cleanup and not dry_run:
        cleanup_other_districts()


if __name__ == "__main__":
    main()
