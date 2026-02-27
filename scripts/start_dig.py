"""OneBoard Historical Salary Vault — Dig Orchestrator.

Runs wayback_harvester and boarddocs_bulk in sequence for every district
in data/colorado_districts.csv. After the dig, prints a vault summary and
optionally auto-submits high-scoring PDFs to the local salary wizard for
Gemini extraction.

This IS the brains behind Artemis's historical data sourcing.

Usage:
    # Full dig (both sources, all districts)
    python3 scripts/start_dig.py

    # Dry run — see what would be found without downloading
    python3 scripts/start_dig.py --dry-run

    # One district only
    python3 scripts/start_dig.py --district "Denver Public Schools"

    # BoardDocs only (skip Wayback)
    python3 scripts/start_dig.py --source boarddocs

    # After digging, auto-submit top-scoring PDFs to local wizard
    python3 scripts/start_dig.py --submit --wizard-url http://localhost:8000 --admin-key YOUR_KEY

    # Specific year range
    python3 scripts/start_dig.py --years 2022 2023 2024
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

import requests

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from artemis.scrapers.wayback import harvest_district
from artemis.scrapers.boarddocs import mine_district, _safe_name
from artemis.scrapers.google_search import dork_district
from artemis.config import TARGET_YEARS as _TARGET_YEARS
from artemis.main import load_districts as _load_districts

logger = logging.getLogger(__name__)

_VAULT_ROOT = Path.home() / "Desktop" / "OneBoard_Vault"
_DISTRICTS_CSV = _PROJECT_ROOT / "data" / "colorado_districts.csv"

# Only auto-submit PDFs scoring above this threshold
_SUBMIT_MIN_SCORE = 40


# ---------------------------------------------------------------------------
# Vault summary
# ---------------------------------------------------------------------------

def _print_vault_summary():
    """Walk the vault and print a district-by-district count."""
    if not _VAULT_ROOT.exists():
        print("Vault is empty.")
        return

    print(f"\n{'='*60}")
    print(f"VAULT SUMMARY  —  {_VAULT_ROOT}")
    print(f"{'='*60}")
    total_pdfs = 0
    for district_dir in sorted(_VAULT_ROOT.iterdir()):
        if not district_dir.is_dir():
            continue
        counts = {}
        for source_dir in district_dir.iterdir():
            if not source_dir.is_dir():
                continue
            pdfs = list(source_dir.glob("*.pdf"))
            counts[source_dir.name] = len(pdfs)
        total = sum(counts.values())
        total_pdfs += total
        parts = "  |  ".join(f"{src}: {n}" for src, n in counts.items())
        print(f"  {district_dir.name:<35} {total:>4} PDFs    ({parts})")
    print(f"{'='*60}")
    print(f"  TOTAL: {total_pdfs} PDFs across all districts")
    print(f"{'='*60}\n")


# ---------------------------------------------------------------------------
# Wizard submission
# ---------------------------------------------------------------------------

def _submit_to_wizard(
    wizard_url: str,
    admin_key: str,
    min_score: int = _SUBMIT_MIN_SCORE,
    district_filter: str | None = None,
):
    """
    POST high-scoring PDFs from the vault to the local salary wizard.

    The wizard will queue them for Gemini extraction. Results appear
    in the admin dashboard salary wizard tab.
    """
    submitted = 0
    errors = 0

    for district_dir in sorted(_VAULT_ROOT.iterdir()):
        if not district_dir.is_dir():
            continue
        if district_filter and district_dir.name.lower() != _safe_name(district_filter).lower():
            continue

        for source_dir in district_dir.iterdir():
            manifest_path = source_dir / "manifest.json"
            if not manifest_path.exists():
                continue

            try:
                entries = json.loads(manifest_path.read_text())
            except Exception:
                continue

            for entry in entries:
                if not entry.get("downloaded") is True:
                    continue
                if entry.get("score", 0) < min_score:
                    continue
                if entry.get("wizard_submitted"):
                    continue

                pdf_path = source_dir / entry["filename"]
                if not pdf_path.exists():
                    continue

                try:
                    with open(pdf_path, "rb") as f:
                        resp = requests.post(
                            f"{wizard_url}/api/admin/salary-wizard",
                            headers={"X-Admin-Key": admin_key},
                            files={"file": (entry["filename"], f, "application/pdf")},
                            timeout=60,
                        )
                        resp.raise_for_status()
                        job_id = resp.json().get("job_id")
                        logger.info("Submitted %s → wizard job %s", entry["filename"], job_id)
                        entry["wizard_submitted"] = True
                        entry["wizard_job_id"] = job_id
                        submitted += 1
                except Exception as exc:
                    logger.warning("Failed to submit %s: %s", entry["filename"], exc)
                    errors += 1

                time.sleep(0.5)  # Don't hammer the wizard

            # Update manifest with submission status
            manifest_path.write_text(json.dumps(entries, indent=2))

    print(f"\nWizard submission: {submitted} submitted, {errors} errors")


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    parser = argparse.ArgumentParser(description="OneBoard historical salary vault dig")
    parser.add_argument("--dry-run", action="store_true",
                        help="List candidates without downloading")
    parser.add_argument("--district", help="Only process this district (exact name)")
    parser.add_argument("--source", choices=["wayback", "boarddocs", "dorker", "both", "all"],
                        default="both",
                        help="Which source(s) to run (default: both = wayback+boarddocs; all = all three)")
    parser.add_argument("--years", nargs="+", type=int, default=_TARGET_YEARS,
                        help="Years for BoardDocs (default: 2020-2026)")
    parser.add_argument("--submit", action="store_true",
                        help="After digging, submit high-scoring PDFs to the salary wizard")
    parser.add_argument("--wizard-url", default="http://localhost:8000",
                        help="Base URL of the salary wizard (default: http://localhost:8000)")
    parser.add_argument("--admin-key", default="",
                        help="ADMIN_API_KEY for wizard submission")
    parser.add_argument("--min-score", type=int, default=_SUBMIT_MIN_SCORE,
                        help=f"Minimum score to auto-submit (default: {_SUBMIT_MIN_SCORE})")
    args = parser.parse_args()

    districts = _load_districts(_DISTRICTS_CSV, only=args.district)
    if not districts:
        logger.error("No districts found. Check %s", _DISTRICTS_CSV)
        sys.exit(1)

    total_wb = 0
    total_bd = 0
    total_dk = 0

    for i, row in enumerate(districts, 1):
        district = row["district"]
        print(f"\n[{i}/{len(districts)}] {district}")
        print("-" * 50)

        # ── Wayback ────────────────────────────────────────────────────────────
        if args.source in ("wayback", "both", "all"):
            print(f"  → Wayback Machine…")
            wb_entries = harvest_district(district, row["domain"], dry_run=args.dry_run)
            wb_new = sum(1 for e in wb_entries if e.get("downloaded") is True)
            total_wb += wb_new
            print(f"  ✓ Wayback: {wb_new} new PDFs")

        # ── BoardDocs ──────────────────────────────────────────────────────────
        if args.source in ("boarddocs", "both", "all"):
            print(f"  → BoardDocs JSON API…")
            bd_entries = mine_district(
                district,
                row["boarddocs_url"],
                target_years=args.years,
                dry_run=args.dry_run,
            )
            bd_new = sum(1 for e in bd_entries if e.get("downloaded") is True)
            total_bd += bd_new
            print(f"  ✓ BoardDocs: {bd_new} new PDFs")

        # ── Google Dorker ──────────────────────────────────────────────────────
        if args.source in ("dorker", "all"):
            print(f"  → Google Dorker (domain-restricted search)…")
            for yr in args.years:
                dk_results = dork_district(district, row["domain"], str(yr))
                dk_pdfs = sum(1 for r in dk_results if r.get("is_pdf"))
                total_dk += dk_pdfs
                if dk_results:
                    print(f"  ✓ Dorker {yr}: {len(dk_results)} candidates ({dk_pdfs} PDFs)")
                    for r in dk_results[:5]:  # show top 5
                        print(f"    [{r['score']:>3}] {r['title'][:60]}")
                        print(f"          {r['url']}")

    # ── Vault summary ──────────────────────────────────────────────────────────
    _print_vault_summary()

    # ── Optional wizard submission ─────────────────────────────────────────────
    if args.submit:
        if not args.admin_key:
            print("⚠️  --admin-key required for --submit. Skipping.")
        else:
            print(f"Submitting high-scoring PDFs to wizard at {args.wizard_url}…")
            _submit_to_wizard(
                wizard_url=args.wizard_url,
                admin_key=args.admin_key,
                min_score=args.min_score,
                district_filter=args.district,
            )

    if args.dry_run:
        print("\nDRY RUN — nothing was downloaded. Re-run without --dry-run to fetch.")


if __name__ == "__main__":
    main()
