"""BoardDocs bulk miner for historical salary schedules (2020-2026).

Uses the BoardDocs JSON API — same approach as Artemis's cba_hunt.py but
in bulk mode: iterates every board meeting across 6 years for each district
in colorado_districts.csv, downloads every salary/CBA attachment found.

Since we already have the portal URL in the CSV, we skip the Bing discovery
step and hit the API directly. Much faster and more reliable.

Output:
    ~/Desktop/OneBoard_Vault/{District}/boarddocs/
    ~/Desktop/OneBoard_Vault/{District}/boarddocs/manifest.json

Usage:
    python3 scripts/boarddocs_bulk.py
    python3 scripts/boarddocs_bulk.py --dry-run
    python3 scripts/boarddocs_bulk.py --district "Denver Public Schools"
    python3 scripts/boarddocs_bulk.py --years 2022 2023 2024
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
# Wired to Artemis
# ---------------------------------------------------------------------------
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from web.services.cba_hunt import (
    _GENERIC_HEADERS, _TIMEOUT, _is_cba_related, _score,
    _MAX_BOARDDOCS_MEETINGS,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
_VAULT_ROOT = Path.home() / "Desktop" / "OneBoard_Vault"
_DISTRICTS_CSV = _PROJECT_ROOT / "data" / "colorado_districts.csv"
_TARGET_YEARS = list(range(2020, 2027))    # 2020-21 through 2026-27
_RATE_LIMIT_S = 1.2
_MIN_PDF_BYTES = 10_000


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _safe_name(name: str) -> str:
    return "".join(c if c.isalnum() or c in " -_" else "_" for c in name).strip()


def _load_districts(csv_path: Path, only: str | None = None) -> list[dict]:
    with open(csv_path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if only:
        rows = [r for r in rows if r["district"].lower() == only.lower()]
    return rows


def _normalize_portal(url: str) -> str:
    """Ensure the portal URL ends at /Board.nsf (no /Public suffix)."""
    url = url.rstrip("/")
    if url.endswith("/Public"):
        url = url[: -len("/Public")]
    if not url.startswith("http"):
        url = "https://" + url
    return url


def _download_pdf(url: str, dest: Path, session: requests.Session) -> bool:
    try:
        resp = session.get(url, headers=_GENERIC_HEADERS, timeout=_TIMEOUT * 2, stream=True)
        resp.raise_for_status()
        data = resp.content
        if len(data) < _MIN_PDF_BYTES:
            return False
        if not data.startswith(b"%PDF"):
            return False
        dest.write_bytes(data)
        return True
    except Exception as exc:
        logger.warning("Download failed %s: %s", url, exc)
        return False


# ---------------------------------------------------------------------------
# BoardDocs API calls (extends Artemis cba_hunt logic)
# ---------------------------------------------------------------------------

def _get_meetings(portal: str, session: requests.Session) -> list[dict]:
    """Fetch the full public meeting list from BoardDocs JSON API."""
    try:
        r = session.get(
            f"{portal}/BD-GetPublicMtgs?open",
            headers=_GENERIC_HEADERS,
            timeout=_TIMEOUT,
        )
        r.raise_for_status()
        data = r.json()
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            return data.get("data") or []
        return []
    except Exception as exc:
        logger.warning("Meeting API failed for %s: %s", portal, exc)
        return []


def _get_agenda_items(portal: str, meeting_id: str, session: requests.Session) -> list[dict]:
    """Fetch agenda items for a single meeting."""
    try:
        r = session.post(
            f"{portal}/BD-GetPublicAgendaItems?open",
            data={"current_meeting_id": meeting_id},
            headers=_GENERIC_HEADERS,
            timeout=_TIMEOUT,
        )
        r.raise_for_status()
        data = r.json()
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            return data.get("data") or []
        return []
    except Exception:
        return []


def _extract_attachments(portal: str, items: list[dict]) -> list[dict]:
    """
    Walk agenda items and return salary/CBA attachments.
    Each attachment: {url, title, filename, meeting_id, item_title}
    """
    found = []
    for item in items:
        if not isinstance(item, dict):
            continue
        item_title = str(item.get("title") or item.get("name") or "")
        if not _is_cba_related(item_title):
            continue
        for key in ("files", "attachments", "documents"):
            for att in (item.get(key) or []):
                if not isinstance(att, dict):
                    continue
                att_name = str(att.get("name") or att.get("filename") or "document.pdf")
                unid = att.get("unid") or att.get("id")
                if not unid:
                    continue
                # BoardDocs PDF attachment URL pattern
                pdf_url = f"{portal}/files/{unid}/$file/{att_name}"
                found.append({
                    "url": pdf_url,
                    "title": item_title,
                    "filename": att_name,
                    "unid": unid,
                })
    return found


# ---------------------------------------------------------------------------
# Main miner
# ---------------------------------------------------------------------------

def mine_district(
    district: str,
    boarddocs_url: str,
    target_years: list[int],
    dry_run: bool = False,
    vault_root: Path | None = None,
) -> list[dict]:
    """
    Mine BoardDocs for one district across all target years.
    Returns list of manifest entries.

    vault_root: override the default ~/Desktop/OneBoard_Vault (e.g. for server-side use).
    """
    root = vault_root or _VAULT_ROOT
    safe = _safe_name(district)
    out_dir = root / safe / "boarddocs"
    out_dir.mkdir(parents=True, exist_ok=True)

    portal = _normalize_portal(boarddocs_url)
    session = requests.Session()

    manifest_path = out_dir / "manifest.json"
    existing_manifest: list[dict] = []
    if manifest_path.exists():
        try:
            existing_manifest = json.loads(manifest_path.read_text())
        except Exception:
            pass
    existing_unids = {e["unid"] for e in existing_manifest if "unid" in e}

    try:
        from scripts.scraper_brain import ScraperBrain
        brain: ScraperBrain | None = ScraperBrain()
    except Exception:
        brain = None

    logger.info("[%s] Fetching meeting list from %s", district, portal)
    all_meetings = _get_meetings(portal, session)
    time.sleep(_RATE_LIMIT_S)

    if not all_meetings:
        logger.warning("[%s] No meetings returned — portal may be private or down", district)
        return []

    # Filter to target years
    relevant_meetings = [
        m for m in all_meetings
        if isinstance(m, dict)
        and int(m.get("year", 0) or 0) in target_years
    ]

    logger.info(
        "[%s] %d total meetings → %d in target years %s–%s",
        district, len(all_meetings), len(relevant_meetings),
        min(target_years), max(target_years),
    )

    new_entries = []
    for mtg in relevant_meetings[:_MAX_BOARDDOCS_MEETINGS]:
        mtg_id = mtg.get("unique_id") or mtg.get("id")
        mtg_date = mtg.get("date") or mtg.get("meeting_date") or "unknown"
        mtg_year = str(mtg.get("year", ""))
        if not mtg_id:
            continue

        items = _get_agenda_items(portal, mtg_id, session)
        time.sleep(_RATE_LIMIT_S)

        attachments = _extract_attachments(portal, items)
        if not attachments:
            continue

        logger.info("[%s] Meeting %s (%s): %d salary/CBA attachment(s)",
                    district, mtg_date, mtg_year, len(attachments))

        for att in attachments:
            unid = att["unid"]
            if unid in existing_unids:
                logger.debug("[%s] Already have unid %s — skipping", district, unid)
                continue

            score = _score(att["url"], att["title"], "", district, mtg_year, "any")
            safe_filename = "".join(
                c if c.isalnum() or c in "._-" else "_" for c in att["filename"]
            )
            dest_filename = f"{mtg_year}_{mtg_date}_{safe_filename}"
            dest = out_dir / dest_filename

            entry = {
                "district": district,
                "source": "boarddocs",
                "url": att["url"],
                "title": att["title"],
                "filename": dest_filename,
                "unid": unid,
                "meeting_date": mtg_date,
                "year": mtg_year,
                "score": score,
                "downloaded": False,
            }

            if dry_run:
                logger.info("[%s] DRY RUN — %s (score=%d)", district, att["filename"], score)
                entry["downloaded"] = "dry_run"
                new_entries.append(entry)
                existing_unids.add(unid)
                continue

            if dest.exists():
                entry["downloaded"] = True
                new_entries.append(entry)
                existing_unids.add(unid)
                continue

            # ScraperBrain pre-download filter
            decision = brain.should_download(att["url"], att["title"]) if brain else "YES"
            if decision == "NO":
                logger.debug("[%s] ScraperBrain skipped %s (NO)", district, att["filename"])
                continue

            logger.info("[%s] Downloading %s → %s", district, att["filename"], dest_filename)
            ok = _download_pdf(att["url"], dest, session)
            entry["downloaded"] = ok
            if not ok:
                logger.warning("[%s] Failed to download %s", district, att["url"])
                new_entries.append(entry)
                existing_unids.add(unid)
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
                    existing_unids.add(unid)
                    time.sleep(_RATE_LIMIT_S)
                    continue

            # Post-confirm metadata extraction
            if brain:
                pdf_bytes = dest.read_bytes()
                meta = brain.extract_metadata(pdf_bytes)
                if meta:
                    entry.update(meta)

            new_entries.append(entry)
            existing_unids.add(unid)
            time.sleep(_RATE_LIMIT_S)

    # Merge and save manifest
    all_entries = existing_manifest + new_entries
    if not dry_run:
        manifest_path.write_text(json.dumps(all_entries, indent=2))

    downloaded = sum(1 for e in new_entries if e.get("downloaded") is True)
    logger.info("[%s] Done — %d PDFs downloaded", district, downloaded)
    return new_entries


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    parser = argparse.ArgumentParser(description="BoardDocs bulk salary PDF miner")
    parser.add_argument("--dry-run", action="store_true", help="List candidates without downloading")
    parser.add_argument("--district", help="Only process this district (exact name)")
    parser.add_argument("--years", nargs="+", type=int, default=_TARGET_YEARS,
                        help="Years to scan (default: 2020-2026)")
    args = parser.parse_args()

    districts = _load_districts(_DISTRICTS_CSV, only=args.district)
    if not districts:
        logger.error("No districts found. Check %s", _DISTRICTS_CSV)
        sys.exit(1)

    totals = {"districts": 0, "meetings_checked": 0, "downloaded": 0}
    for row in districts:
        entries = mine_district(
            row["district"],
            row["boarddocs_url"],
            target_years=args.years,
            dry_run=args.dry_run,
        )
        totals["districts"] += 1
        totals["downloaded"] += sum(1 for e in entries if e.get("downloaded") is True)

    print(f"\n{'='*60}")
    print(f"BoardDocs mine complete")
    print(f"  Districts processed : {totals['districts']}")
    print(f"  PDFs downloaded     : {totals['downloaded']}")
    print(f"  Vault location      : {_VAULT_ROOT}")
    print(f"{'='*60}")


if __name__ == "__main__":
    main()
