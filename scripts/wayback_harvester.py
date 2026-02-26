"""Wayback Machine CDX harvester for historical salary schedules.

Uses the Internet Archive CDX API to find and download PDFs from archived
school district websites. Filters for salary/CBA-related URLs, deduplicates
with collapse=urlkey so you never download 50 versions of the same file.

Output:
    ~/Desktop/OneBoard_Vault/{District}/wayback/
    ~/Desktop/OneBoard_Vault/{District}/wayback/manifest.json

Usage:
    python3 scripts/wayback_harvester.py
    python3 scripts/wayback_harvester.py --dry-run
    python3 scripts/wayback_harvester.py --district "Denver Public Schools"
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import sys
import time
from pathlib import Path

import requests

# ---------------------------------------------------------------------------
# Wired to Artemis: reuse constants from cba_hunt
# ---------------------------------------------------------------------------
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from web.services.cba_hunt import _GENERIC_HEADERS, _TIMEOUT, _is_cba_related, _score

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
_VAULT_ROOT = Path.home() / "Desktop" / "OneBoard_Vault"
_DISTRICTS_CSV = _PROJECT_ROOT / "data" / "colorado_districts.csv"
_YEARS = list(range(2019, 2027))          # Wayback: look back to 2019
_CDX_LIMIT = 500                           # Max snapshots per domain query
_RATE_LIMIT_S = 1.0                        # Be polite to the Archive
_MIN_PDF_BYTES = 10_000                    # Skip suspiciously small "PDFs"

# URL keyword filter — must contain at least one of these to be considered
_URL_KEYWORDS = [
    "salary", "cba", "negotiated", "agreement", "compensation",
    "master_agreement", "master-agreement", "certified", "licensed",
    "pay_schedule", "pay-schedule", "teacher_contract",
]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _safe_name(name: str) -> str:
    """Convert district name to a safe folder name."""
    return "".join(c if c.isalnum() or c in " -_" else "_" for c in name).strip()


def _url_is_salary_related(url: str) -> bool:
    u = url.lower()
    return any(kw in u for kw in _URL_KEYWORDS)


def _load_districts(csv_path: Path, only: str | None = None) -> list[dict]:
    with open(csv_path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if only:
        rows = [r for r in rows if r["district"].lower() == only.lower()]
    return rows


# ---------------------------------------------------------------------------
# CDX API
# ---------------------------------------------------------------------------

def _cdx_search(domain: str, session: requests.Session) -> list[dict]:
    """
    Query the Wayback CDX API for all PDFs under a domain.

    Returns list of dicts: {original_url, timestamp, digest}
    Uses collapse=urlkey so each unique URL appears once (no duplicate snapshots).
    """
    params = {
        "url": f"{domain}/*",
        "output": "json",
        "fl": "original,timestamp,digest",
        "filter": ["statuscode:200", "mimetype:application/pdf"],
        "collapse": "urlkey",
        "limit": str(_CDX_LIMIT),
    }
    try:
        resp = session.get(
            "http://web.archive.org/cdx/search/cdx",
            params=params,
            headers=_GENERIC_HEADERS,
            timeout=30,
        )
        resp.raise_for_status()
        rows = resp.json()
        if not rows or len(rows) < 2:
            return []
        # First row is headers: [original, timestamp, digest]
        return [
            {"original_url": r[0], "timestamp": r[1], "digest": r[2]}
            for r in rows[1:]
        ]
    except Exception as exc:
        logger.warning("CDX API error for %s: %s", domain, exc)
        return []


def _wayback_download_url(timestamp: str, original_url: str) -> str:
    """Build the Wayback raw-file URL (if_ = no toolbar injection)."""
    return f"https://web.archive.org/web/{timestamp}if_/{original_url}"


def _download_pdf(url: str, dest: Path, session: requests.Session) -> bool:
    """Download a PDF to dest. Returns True on success."""
    try:
        resp = session.get(url, headers=_GENERIC_HEADERS, timeout=_TIMEOUT * 2, stream=True)
        resp.raise_for_status()
        data = resp.content
        if len(data) < _MIN_PDF_BYTES:
            logger.debug("Skipping tiny response (%d bytes): %s", len(data), url)
            return False
        if not data.startswith(b"%PDF"):
            logger.debug("Not a PDF (wrong magic bytes): %s", url)
            return False
        dest.write_bytes(data)
        return True
    except Exception as exc:
        logger.warning("Download failed %s: %s", url, exc)
        return False


# ---------------------------------------------------------------------------
# Main harvester
# ---------------------------------------------------------------------------

def harvest_district(
    district: str,
    domain: str,
    dry_run: bool = False,
    vault_root: Path | None = None,
) -> list[dict]:
    """
    Harvest historical salary PDFs for one district from Wayback Machine.
    Returns list of manifest entries.

    vault_root: override the default ~/Desktop/OneBoard_Vault (e.g. for server-side use).
    """
    root = vault_root or _VAULT_ROOT
    safe = _safe_name(district)
    out_dir = root / safe / "wayback"
    out_dir.mkdir(parents=True, exist_ok=True)

    session = requests.Session()
    manifest_path = out_dir / "manifest.json"
    existing_manifest = []
    if manifest_path.exists():
        try:
            existing_manifest = json.loads(manifest_path.read_text())
        except Exception:
            pass
    existing_digests = {e["digest"] for e in existing_manifest}

    try:
        from scripts.scraper_brain import ScraperBrain
        brain: ScraperBrain | None = ScraperBrain()
    except Exception:
        brain = None

    logger.info("[%s] Querying Wayback CDX for domain: %s", district, domain)
    snapshots = _cdx_search(domain, session)
    logger.info("[%s] CDX returned %d snapshots", district, len(snapshots))

    # Filter to salary-related URLs
    candidates = [s for s in snapshots if _url_is_salary_related(s["original_url"])]
    logger.info("[%s] %d salary-related PDFs after URL filter", district, len(candidates))

    new_entries = []
    for snap in candidates:
        digest = snap["digest"]
        if digest in existing_digests:
            logger.debug("[%s] Already have digest %s — skipping", district, digest)
            continue

        original_url = snap["original_url"]
        timestamp = snap["timestamp"]
        year_hint = timestamp[:4]

        # Score using Artemis scoring
        score = _score(original_url, "", "", district, year_hint, "any")

        # Derive a filename from the original URL
        url_path = original_url.split("?")[0].rstrip("/")
        raw_filename = url_path.split("/")[-1] or "document.pdf"
        safe_filename = "".join(c if c.isalnum() or c in "._-" else "_" for c in raw_filename)
        if not safe_filename.lower().endswith(".pdf"):
            safe_filename += ".pdf"
        dest_filename = f"{timestamp}_{safe_filename}"
        dest = out_dir / dest_filename

        entry = {
            "district": district,
            "source": "wayback",
            "original_url": original_url,
            "timestamp": timestamp,
            "year_hint": year_hint,
            "digest": digest,
            "filename": dest_filename,
            "score": score,
            "downloaded": False,
        }

        if dry_run:
            logger.info("[%s] DRY RUN — would download: %s (score=%d)", district, original_url, score)
            entry["downloaded"] = "dry_run"
            new_entries.append(entry)
            continue

        if dest.exists():
            logger.debug("[%s] File exists: %s", district, dest_filename)
            entry["downloaded"] = True
            new_entries.append(entry)
            existing_digests.add(digest)
            continue

        # ScraperBrain pre-download filter
        title = raw_filename
        decision = brain.should_download(original_url, title) if brain else "YES"
        if decision == "NO":
            logger.debug("[%s] ScraperBrain skipped %s (NO)", district, original_url[:80])
            continue

        dl_url = _wayback_download_url(timestamp, original_url)
        logger.info("[%s] Downloading %s → %s (score=%d)", district, original_url, dest_filename, score)
        ok = _download_pdf(dl_url, dest, session)
        entry["downloaded"] = ok

        if not ok:
            new_entries.append(entry)
            existing_digests.add(digest)
            time.sleep(_RATE_LIMIT_S)
            continue

        # MAYBE: verify with first 2 pages
        if decision == "MAYBE" and brain:
            pdf_bytes = dest.read_bytes()
            if not brain.verify_maybe(pdf_bytes):
                logger.debug("[%s] ScraperBrain verify_maybe rejected %s", district, dest_filename)
                dest.unlink(missing_ok=True)
                entry["downloaded"] = False
                new_entries.append(entry)
                existing_digests.add(digest)
                time.sleep(_RATE_LIMIT_S)
                continue

        # Post-confirm metadata extraction
        if brain:
            pdf_bytes = dest.read_bytes()
            meta = brain.extract_metadata(pdf_bytes)
            if meta:
                entry.update(meta)

        new_entries.append(entry)
        existing_digests.add(digest)
        time.sleep(_RATE_LIMIT_S)

    # Merge and save manifest
    all_entries = existing_manifest + new_entries
    if not dry_run:
        manifest_path.write_text(json.dumps(all_entries, indent=2))

    downloaded = sum(1 for e in new_entries if e.get("downloaded") is True)
    logger.info("[%s] Done — %d new PDFs downloaded, %d skipped (already had)",
                district, downloaded, len(candidates) - len(new_entries))
    return new_entries


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    parser = argparse.ArgumentParser(description="Wayback salary schedule harvester")
    parser.add_argument("--dry-run", action="store_true", help="List candidates without downloading")
    parser.add_argument("--district", help="Only process this district (exact name)")
    args = parser.parse_args()

    districts = _load_districts(_DISTRICTS_CSV, only=args.district)
    if not districts:
        logger.error("No districts found. Check %s", _DISTRICTS_CSV)
        sys.exit(1)

    totals = {"districts": 0, "candidates": 0, "downloaded": 0}
    for row in districts:
        entries = harvest_district(row["district"], row["domain"], dry_run=args.dry_run)
        totals["districts"] += 1
        totals["candidates"] += len(entries)
        totals["downloaded"] += sum(1 for e in entries if e.get("downloaded") is True)

    print(f"\n{'='*60}")
    print(f"Wayback harvest complete")
    print(f"  Districts processed : {totals['districts']}")
    print(f"  PDFs found          : {totals['candidates']}")
    print(f"  PDFs downloaded     : {totals['downloaded']}")
    print(f"  Vault location      : {_VAULT_ROOT}")
    print(f"{'='*60}")


if __name__ == "__main__":
    main()
