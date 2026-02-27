"""Artemis — Bulk PDF Acquisition Tool for OneBoard K12.

Runs four scrapers in sequence for every Colorado district:
  1. BoardDocs   — board meeting agendas (Playwright)
  2. Wayback     — Internet Archive snapshots (requests + CDX API)
  3. Google      — Custom Search API PDF queries (requests)
  4. Direct      — HR page crawl (requests + BeautifulSoup)

Philosophy:
  Grab everything, sort later. No LLM, no ranking, no content filtering
  beyond URL/title keyword matching. False positives are cheap; false
  negatives are not.

Output:
  ~/Desktop/OneBoard_Vault/
  ├── manifest.csv          — every downloaded file
  ├── error.log             — every failure
  ├── Denver_Public_Schools/
  │   ├── boarddocs/        — boarddocs_YYYY-MM-DD_<name>.pdf
  │   ├── wayback/          — wayback_YYYY-MM-DD_<name>.pdf
  │   ├── google/           — google_unknown_<name>.pdf
  │   └── direct/           — direct_unknown_<name>.pdf
  └── Jeffco_Public_Schools/
      └── ...

Usage:
  # Full run — all 40 districts, all four scrapers
  python3 -m artemis.main

  # Single district
  python3 -m artemis.main --district "Denver Public Schools"

  # Specific scrapers only
  python3 -m artemis.main --scrapers boarddocs wayback

  # Dry-run: show what would be scraped without downloading
  python3 -m artemis.main --dry-run
"""
from __future__ import annotations

import argparse
import csv
import re
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

# Ensure project root is importable
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from artemis import config as cfg
from artemis.utils.logger import setup as setup_logger
from artemis.utils.manifest import Manifest

import logging
logger = logging.getLogger("artemis")


# ---------------------------------------------------------------------------
# District loader
# ---------------------------------------------------------------------------

def load_districts(only: str | None = None) -> list[dict]:
    districts = []
    with open(cfg.DISTRICTS_CSV, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            # Support both 'district' and 'district_name' column names
            name = (row.get("district") or row.get("district_name") or "").strip()
            if not name:
                continue
            if only and name.lower() != only.lower():
                continue
            districts.append({
                "name": name,
                "domain": row.get("domain", "").strip(),
                "boarddocs_url": row.get("boarddocs_url", "").strip(),
                "diligent_url": row.get("diligent_url", "").strip(),
                "boardbook_url": row.get("boardbook_url", "").strip(),
                "website_url": row.get("website_url", "").strip(),
            })
    return districts


# ---------------------------------------------------------------------------
# Per-district runner
# ---------------------------------------------------------------------------

def run_district(d: dict, manifest: Manifest, scrapers: list[str],
                 dry_run: bool) -> dict:
    name = d["name"]
    totals: dict[str, dict] = {}

    if dry_run:
        logger.info("DRY RUN [%s] — would run scrapers: %s", name, ", ".join(scrapers))
        return {s: {"downloaded": 0, "errors": 0, "best_score": 0} for s in scrapers}

    best_overall = 0

    # ---- BoardDocs --------------------------------------------------------
    if "boarddocs" in scrapers and d["boarddocs_url"]:
        logger.info("[%s] ── BoardDocs ──────────────────────────", name)
        try:
            from artemis.scrapers.boarddocs import run as bd_run
            result = bd_run(name, d["boarddocs_url"], manifest)
            totals["boarddocs"] = result
            best_overall = max(best_overall, result.get("best_score", 0))
        except Exception as exc:
            logger.error("[%s] BoardDocs fatal: %s", name, exc)
            totals["boarddocs"] = {"downloaded": 0, "errors": 1, "best_score": 0}
        if best_overall >= cfg.INSTANT_WIN_SCORE:
            logger.info("[%s] INSTANT WIN (score=%d) — skipping remaining scrapers",
                        name, best_overall)
            return totals

    # ---- Diligent Community ---------------------------------------------
    if "diligent" in scrapers and d.get("diligent_url"):
        logger.info("[%s] ── Diligent ──────────────────────────", name)
        try:
            from artemis.scrapers.diligent import run as dil_run
            result = dil_run(name, d["diligent_url"], manifest)
            totals["diligent"] = result
            best_overall = max(best_overall, result.get("best_score", 0))
        except Exception as exc:
            logger.error("[%s] Diligent fatal: %s", name, exc)
            totals["diligent"] = {"downloaded": 0, "errors": 1, "best_score": 0}
        if best_overall >= cfg.INSTANT_WIN_SCORE:
            logger.info("[%s] INSTANT WIN (score=%d) — skipping remaining scrapers",
                        name, best_overall)
            return totals

    # ---- BoardBook -------------------------------------------------------
    if "boardbook" in scrapers and d.get("boardbook_url"):
        logger.info("[%s] ── BoardBook ──────────────────────────", name)
        try:
            from artemis.scrapers.boardbook import run as bb_run
            result = bb_run(name, d["boardbook_url"], manifest)
            totals["boardbook"] = result
            best_overall = max(best_overall, result.get("best_score", 0))
        except Exception as exc:
            logger.error("[%s] BoardBook fatal: %s", name, exc)
            totals["boardbook"] = {"downloaded": 0, "errors": 1, "best_score": 0}
        if best_overall >= cfg.INSTANT_WIN_SCORE:
            logger.info("[%s] INSTANT WIN (score=%d) — skipping remaining scrapers",
                        name, best_overall)
            return totals

    # ---- Wayback ----------------------------------------------------------
    if "wayback" in scrapers and d["domain"]:
        logger.info("[%s] ── Wayback ──────────────────────────", name)
        try:
            from artemis.scrapers.wayback import run as wb_run
            result = wb_run(name, d["domain"], manifest)
            totals["wayback"] = result
            best_overall = max(best_overall, result.get("best_score", 0))
        except Exception as exc:
            logger.error("[%s] Wayback fatal: %s", name, exc)
            totals["wayback"] = {"downloaded": 0, "errors": 1, "best_score": 0}
        if best_overall >= cfg.INSTANT_WIN_SCORE:
            logger.info("[%s] INSTANT WIN (score=%d) — skipping remaining scrapers",
                        name, best_overall)
            return totals

    # ---- Google -----------------------------------------------------------
    if "google" in scrapers and d["domain"]:
        logger.info("[%s] ── Google ──────────────────────────", name)
        try:
            from artemis.scrapers.google_search import run as goog_run
            result = goog_run(name, d["domain"], manifest)
            totals["google"] = result
            best_overall = max(best_overall, result.get("best_score", 0))
        except Exception as exc:
            logger.error("[%s] Google fatal: %s", name, exc)
            totals["google"] = {"downloaded": 0, "errors": 1, "best_score": 0}
        if best_overall >= cfg.INSTANT_WIN_SCORE:
            logger.info("[%s] INSTANT WIN (score=%d) — skipping remaining scrapers",
                        name, best_overall)
            return totals

    # ---- DDG (DuckDuckGo) ------------------------------------------------
    if "ddg" in scrapers and d["domain"]:
        logger.info("[%s] ── DDG Search ───────────────────────", name)
        try:
            from artemis.scrapers.ddg_search import run as ddg_run
            result = ddg_run(name, d["domain"], manifest)
            totals["ddg"] = result
            best_overall = max(best_overall, result.get("best_score", 0))
        except Exception as exc:
            logger.error("[%s] DDG fatal: %s", name, exc)
            totals["ddg"] = {"downloaded": 0, "errors": 1, "best_score": 0}
        if best_overall >= cfg.INSTANT_WIN_SCORE:
            logger.info("[%s] INSTANT WIN (score=%d) — skipping remaining scrapers",
                        name, best_overall)
            return totals

    # ---- Direct -----------------------------------------------------------
    if "direct" in scrapers and d["website_url"]:
        logger.info("[%s] ── Direct crawl ────────────────────", name)
        try:
            from artemis.scrapers.direct_crawl import run as dc_run
            result = dc_run(name, d["website_url"], manifest)
            totals["direct"] = result
            best_overall = max(best_overall, result.get("best_score", 0))
        except Exception as exc:
            logger.error("[%s] Direct fatal: %s", name, exc)
            totals["direct"] = {"downloaded": 0, "errors": 1, "best_score": 0}

    return totals


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Artemis — bulk K-12 salary/CBA PDF acquisition"
    )
    parser.add_argument(
        "--district", metavar="NAME",
        help="Run only this district (exact name from CSV)",
    )
    parser.add_argument(
        "--scrapers", nargs="+",
        choices=["boarddocs", "diligent", "boardbook", "wayback", "google", "ddg", "direct"],
        default=["boarddocs", "diligent", "boardbook", "wayback", "ddg", "direct"],
        help="Which scrapers to run (default: all except google which needs API key)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Print what would be scraped without downloading",
    )
    args = parser.parse_args(argv)

    # Setup output directories and logger
    cfg.VAULT_ROOT.mkdir(parents=True, exist_ok=True)
    log = setup_logger(cfg.ERROR_LOG_PATH)
    manifest = Manifest(cfg.MANIFEST_PATH)

    log.info("=" * 60)
    log.info("Artemis — OneBoard K12 Bulk PDF Acquisition")
    log.info("Vault:    %s", cfg.VAULT_ROOT)
    log.info("Manifest: %s", cfg.MANIFEST_PATH)
    log.info("Scrapers: %s", ", ".join(args.scrapers))
    log.info("Gate:     MIN_DOWNLOAD_SCORE=%d  INSTANT_WIN=%d",
             cfg.MIN_DOWNLOAD_SCORE, cfg.INSTANT_WIN_SCORE)
    log.info("=" * 60)

    districts = load_districts(only=args.district)
    if not districts:
        log.error("No districts found. Check %s", cfg.DISTRICTS_CSV)
        sys.exit(1)

    log.info("Districts: %d", len(districts))

    grand_totals: dict[str, int] = defaultdict(int)
    per_district: dict[str, dict] = {}

    run_start = time.time()

    with ThreadPoolExecutor(max_workers=cfg.MAX_WORKERS) as pool:
        futures = {
            pool.submit(run_district, d, manifest, args.scrapers, args.dry_run): d
            for d in districts
        }
        for fut in as_completed(futures):
            d = futures[fut]
            try:
                result = fut.result()
            except Exception as exc:
                log.error("[%s] Unhandled error: %s", d["name"], exc)
                result = {}
            per_district[d["name"]] = result

            for scraper, counts in result.items():
                grand_totals["downloaded"] += counts.get("downloaded", 0)
                grand_totals["errors"]     += counts.get("errors", 0)

    elapsed = time.time() - run_start
    m, s = divmod(int(elapsed), 60)

    # ---- Summary ----------------------------------------------------------
    log.info("")
    log.info("=" * 60)
    log.info("ARTEMIS COMPLETE — %02d:%02d elapsed", m, s)
    log.info("=" * 60)
    log.info("Total PDFs downloaded : %d", grand_totals["downloaded"])
    log.info("Total errors          : %d", grand_totals["errors"])
    log.info("")
    log.info("Per-district breakdown:")
    for dname, result in per_district.items():
        total_dl = sum(c.get("downloaded", 0) for c in result.values())
        total_er = sum(c.get("errors", 0) for c in result.values())
        if total_dl or total_er:
            log.info("  %-40s  %3d PDFs  %2d errors", dname[:40], total_dl, total_er)

    log.info("")
    log.info("Vault location: %s", cfg.VAULT_ROOT)
    log.info("Manifest:       %s", cfg.MANIFEST_PATH)
    log.info("Error log:      %s", cfg.ERROR_LOG_PATH)


if __name__ == "__main__":
    main()
