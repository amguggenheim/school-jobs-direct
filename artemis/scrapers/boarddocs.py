"""Artemis — BoardDocs JSON API scraper.

Replaces both the legacy Playwright-based scraper (v1 of this file) and
scripts/boarddocs_bulk.py.  Uses the fast BoardDocs public JSON API:

  BD-GetPublicMtgs?open          → full public meeting list
  BD-GetPublicAgendaItems?open   → agenda items per meeting (POST)

Key behaviours:
  - target_years limits scan to specific school years
  - _meeting_year() parses year from multiple API field shapes, with
    regex fallback on meeting_date ("2019-09-24" or "09/24/2019")
  - _extract_attachments() checks BOTH item title AND attachment filename —
    catches CBAs attached to generic "Personnel Report" agenda items
  - Deduplicates by unid across runs; skips if file already on disk
  - Failed downloads are NOT added to seen-unids — they are retried next run
  - ScraperBrain YES/NO/MAYBE pre-filter (fails open without GOOGLE_API_KEY)

Two public interfaces:
  run(district, boarddocs_url, manifest, target_years)
      → used by artemis CLI; writes to shared CSV manifest via download_pdf()

  mine_district(district, boarddocs_url, target_years, dry_run, vault_root)
      → drop-in replacement for scripts/boarddocs_bulk.mine_district();
        writes per-district manifest.json for auto-submit compatibility
"""
from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Optional

import requests

from artemis.config import (
    AGENDA_KEYWORDS, BOARDDOCS_DELAY_S, TARGET_YEARS, VAULT_ROOT, MIN_DOWNLOAD_SCORE,
)
from artemis.utils import safe_slug, scorer
from artemis.utils.downloader import download_pdf
from artemis.utils.manifest import Manifest
from artemis.utils.logger import log_error

logger = logging.getLogger("artemis")

_GENERIC_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/javascript, */*; q=0.01",
}
_TIMEOUT = 30
_MIN_PDF_BYTES = 10_000
_MAX_MEETINGS = 200  # safety cap — prevent runaway iteration


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _normalize_portal(url: str) -> str:
    """Ensure portal URL ends at /Board.nsf/Public.

    BoardDocs changed its URL scheme in 2025-26: all public API calls now
    require the /Public suffix.  Portals stored with or without it are both
    normalised to the /Public form here.
    """
    url = url.rstrip("/")
    if not url.startswith("http"):
        url = "https://" + url
    # Strip trailing /Public so we can re-add it cleanly
    if url.endswith("/Public"):
        url = url[: -len("/Public")]
    return url + "/Public"


def _safe_name(name: str) -> str:
    return "".join(c if c.isalnum() or c in " -_" else "_" for c in name).strip()


def _is_cba_related(text: str) -> bool:
    t = text.lower()
    return any(kw in t for kw in AGENDA_KEYWORDS)


def _meeting_year(m: dict) -> int:
    """Extract year from a meeting dict.

    Tries in order:
      1. m["year"]  (standard BoardDocs field)
      2. ISO date in m["date"] or m["meeting_date"]: "2019-09-24"
      3. US date in same fields: "09/24/2019"
    Returns 0 if nothing parseable.
    """
    yr = m.get("year")
    if yr:
        try:
            return int(yr)
        except (ValueError, TypeError):
            pass
    date_str = str(m.get("date") or m.get("meeting_date") or "")
    match = re.search(r"(\d{4})-\d{2}-\d{2}", date_str)
    if match:
        return int(match.group(1))
    match = re.search(r"\d{1,2}/\d{1,2}/(\d{4})", date_str)
    if match:
        return int(match.group(1))
    return 0


# ---------------------------------------------------------------------------
# BoardDocs JSON API calls
# ---------------------------------------------------------------------------

def _get_meetings(portal: str, session: requests.Session) -> list[dict]:
    """Fetch the full public meeting list.

    BoardDocs 2025-26: the old BD-GetPublicMtgs?open endpoint returns 404.
    The new endpoint is BD-GetMeetingsList?open (POST), accessed via the
    /Public portal path.  Falls back to a GET attempt on the legacy path if
    the POST returns nothing, so existing portals that have not yet migrated
    still work.
    """
    # Primary: POST to new endpoint under /Public
    try:
        r = session.post(
            f"{portal}/BD-GetMeetingsList?open",
            headers=_GENERIC_HEADERS,
            timeout=_TIMEOUT,
            data={},
        )
        r.raise_for_status()
        if r.content.strip():
            data = r.json()
            if isinstance(data, list) and data:
                return data
            if isinstance(data, dict):
                meetings = data.get("data") or data.get("meetings") or []
                if meetings:
                    return meetings
    except Exception as exc:
        logger.debug("BoardDocs BD-GetMeetingsList failed for %s: %s", portal, exc)

    # Legacy fallback: GET BD-GetPublicMtgs on the bare Board.nsf path
    bare = portal.rstrip("/")
    if bare.endswith("/Public"):
        bare = bare[: -len("/Public")]
    try:
        r = session.get(
            f"{bare}/BD-GetPublicMtgs?open",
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
        logger.warning("BoardDocs meeting API failed for %s: %s", portal, exc)
        return []


def _get_agenda_items(portal: str, meeting_id: str,
                      session: requests.Session) -> list[dict]:
    """Fetch agenda items for a single meeting.

    Tries BD-GetAgendaItems (new 2025-26 path) first, falls back to the
    legacy BD-GetPublicAgendaItems endpoint.
    """
    for endpoint in ("BD-GetAgendaItems", "BD-GetPublicAgendaItems"):
        try:
            r = session.post(
                f"{portal}/{endpoint}?open",
                data={"current_meeting_id": meeting_id},
                headers=_GENERIC_HEADERS,
                timeout=_TIMEOUT,
            )
            r.raise_for_status()
            if not r.content.strip():
                continue
            data = r.json()
            if isinstance(data, list):
                return data
            if isinstance(data, dict):
                return data.get("data") or []
        except Exception:
            continue
    return []


def _extract_attachments(portal: str, items: list[dict]) -> list[dict]:
    """Return salary/CBA PDF attachments from a meeting's agenda items.

    Checks BOTH the agenda item title AND the attachment filename against
    CBA keywords.  This catches PDFs like "certified_salary_19_20.pdf"
    attached to a generic item titled "Personnel Report" — which the old
    title-only check missed entirely.
    """
    found = []
    for item in items:
        if not isinstance(item, dict):
            continue
        item_title = str(item.get("title") or item.get("name") or "")
        for key in ("files", "attachments", "documents"):
            for att in (item.get(key) or []):
                if not isinstance(att, dict):
                    continue
                att_name = str(att.get("name") or att.get("filename") or "document.pdf")
                unid = att.get("unid") or att.get("id")
                if not unid:
                    continue
                # Accept if EITHER item title OR attachment name is CBA-related
                if not _is_cba_related(item_title) and not _is_cba_related(att_name):
                    continue
                pdf_url = f"{portal}/files/{unid}/$file/{att_name}"
                found.append({
                    "url": pdf_url,
                    "title": item_title,
                    "filename": att_name,
                    "unid": unid,
                })
    return found


def _download_pdf_direct(url: str, dest: Path,
                         session: requests.Session) -> bool:
    """Download a PDF to dest. Returns True on success."""
    try:
        resp = session.get(url, headers=_GENERIC_HEADERS,
                           timeout=_TIMEOUT * 2, stream=True)
        resp.raise_for_status()
        data = resp.content
        if len(data) < _MIN_PDF_BYTES:
            return False
        if not data.startswith(b"%PDF"):
            return False
        dest.write_bytes(data)
        return True
    except Exception as exc:
        logger.warning("BoardDocs download failed %s: %s", url, exc)
        return False


# ---------------------------------------------------------------------------
# CLI entry point — uses shared artemis CSV manifest
# ---------------------------------------------------------------------------

def run(district: str, boarddocs_url: str, manifest: Manifest,
        target_years: Optional[list] = None) -> dict:
    """Run BoardDocs scraper for one district.  Returns {downloaded, errors, best_score}."""
    if not boarddocs_url:
        return {"downloaded": 0, "errors": 0, "best_score": 0}

    years = list(target_years) if target_years else list(TARGET_YEARS)
    counts = {"downloaded": 0, "errors": 0, "best_score": 0}
    best_score = 0
    dest_dir = VAULT_ROOT / safe_slug(district) / "boarddocs"
    dest_dir.mkdir(parents=True, exist_ok=True)

    portal = _normalize_portal(boarddocs_url)
    session = requests.Session()

    logger.info("[%s] BoardDocs: fetching meeting list from %s", district, portal)
    all_meetings = _get_meetings(portal, session)
    time.sleep(BOARDDOCS_DELAY_S)

    if not all_meetings:
        logger.warning("[%s] BoardDocs: no meetings returned — portal may be private or down",
                       district)
        return counts

    relevant = [m for m in all_meetings
                if isinstance(m, dict) and _meeting_year(m) in years]

    logger.info("[%s] BoardDocs: %d/%d meetings in target years",
                district, len(relevant), len(all_meetings))

    for mtg in relevant[:_MAX_MEETINGS]:
        mtg_id = mtg.get("unique_id") or mtg.get("id")
        mtg_date = str(mtg.get("date") or mtg.get("meeting_date") or "unknown")
        if not mtg_id:
            continue

        items = _get_agenda_items(portal, mtg_id, session)
        time.sleep(BOARDDOCS_DELAY_S)

        attachments = _extract_attachments(portal, items)
        if not attachments:
            continue

        yr_int = _meeting_year(mtg)
        mtg_year_str = str(yr_int) if yr_int else ""

        for att in attachments:
            s = scorer.score(
                att["url"], att["filename"], att["title"], "",
                district, mtg_year_str,
            )
            if s < MIN_DOWNLOAD_SCORE:
                logger.debug("[%s] [GATE_SKIP] BoardDocs score=%d (<200): %s", district, s, att["url"][:80])
                continue
            best_score = max(best_score, s)
            try:
                ok = download_pdf(
                    url=att["url"],
                    district=district,
                    source="boarddocs",
                    dest_dir=dest_dir,
                    manifest=manifest,
                    date_str=mtg_date,
                    session=session,
                )
                if ok:
                    counts["downloaded"] += 1
            except Exception as exc:
                log_error(logger, district, "boarddocs", att["url"], str(exc))
                counts["errors"] += 1

    counts["best_score"] = best_score
    logger.info("[%s] BoardDocs: %d PDFs downloaded, %d errors (best_score=%d)",
                district, counts["downloaded"], counts["errors"], best_score)
    return counts


# ---------------------------------------------------------------------------
# Web app shim — matches scripts/boarddocs_bulk.mine_district() API exactly
# ---------------------------------------------------------------------------

def mine_district(
    district: str,
    boarddocs_url: str,
    target_years: list,
    dry_run: bool = False,
    vault_root: Optional[Path] = None,
) -> list[dict]:
    """Mine BoardDocs for one district across target_years.

    Drop-in replacement for scripts/boarddocs_bulk.mine_district().
    Writes per-district manifest.json (required by auto-submit in app.py).
    Returns list of manifest entry dicts.

    Failure-retry guarantee: failed downloads are NOT added to existing_unids,
    so they will be retried on the next run.
    """
    if not boarddocs_url:
        return []

    root = vault_root or VAULT_ROOT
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

    # Only deduplicate against successfully downloaded entries.
    # Previously-failed unids are retried rather than permanently skipped.
    existing_unids = {
        e["unid"] for e in existing_manifest
        if "unid" in e and e.get("downloaded") is True
    }

    brain = None
    try:
        from scripts.scraper_brain import ScraperBrain
        brain = ScraperBrain()
    except Exception:
        pass
    logger.info("[%s] BoardDocs: ScraperBrain %s", district, "active" if brain else "disabled")

    _score_fn = None
    try:
        from web.services.cba_hunt import _score as _cba_score
        _score_fn = _cba_score
    except Exception:
        pass

    logger.info("[%s] BoardDocs: fetching meeting list from %s", district, portal)
    all_meetings = _get_meetings(portal, session)
    time.sleep(BOARDDOCS_DELAY_S)

    if not all_meetings:
        logger.warning("[%s] BoardDocs: no meetings returned", district)
        return []

    relevant = [m for m in all_meetings
                if isinstance(m, dict) and _meeting_year(m) in target_years]

    logger.info(
        "[%s] BoardDocs: %d/%d meetings in target years %s–%s",
        district, len(relevant), len(all_meetings),
        min(target_years), max(target_years),
    )

    new_entries: list[dict] = []

    for mtg in relevant[:_MAX_MEETINGS]:
        mtg_id = mtg.get("unique_id") or mtg.get("id")
        mtg_date = str(mtg.get("date") or mtg.get("meeting_date") or "unknown")
        yr_int = _meeting_year(mtg)
        mtg_year = str(yr_int) if yr_int else ""
        if not mtg_id:
            continue

        items = _get_agenda_items(portal, mtg_id, session)
        time.sleep(BOARDDOCS_DELAY_S)

        attachments = _extract_attachments(portal, items)
        if not attachments:
            continue

        logger.info("[%s] Meeting %s (%s): %d attachment(s)",
                    district, mtg_date, mtg_year, len(attachments))

        for att in attachments:
            unid = att["unid"]
            if unid in existing_unids:
                logger.debug("[%s] Already have unid %s — skipping", district, unid)
                continue

            score = (_score_fn(att["url"], att["title"], "", district, mtg_year, "any")
                     if _score_fn else 0)
            safe_filename = "".join(
                c if c.isalnum() or c in "._-" else "_" for c in att["filename"]
            )
            dest_filename = f"{mtg_year}_{mtg_date}_{safe_filename}"
            dest = out_dir / dest_filename

            entry: dict = {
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
                logger.info("[%s] DRY RUN — %s (score=%d)",
                            district, att["filename"], score)
                entry["downloaded"] = "dry_run"
                new_entries.append(entry)
                existing_unids.add(unid)
                continue

            if dest.exists():
                entry["downloaded"] = True
                new_entries.append(entry)
                existing_unids.add(unid)
                continue

            decision = brain.should_download(att["url"], att["title"]) if brain else "YES"
            if decision == "NO":
                logger.debug("[%s] ScraperBrain skipped %s (NO)",
                             district, att["filename"])
                continue

            logger.info("[%s] Downloading %s → %s", district, att["filename"], dest_filename)
            ok = _download_pdf_direct(att["url"], dest, session)
            entry["downloaded"] = ok

            if not ok:
                # Do NOT add to existing_unids — allow retry on next run
                new_entries.append(entry)
                time.sleep(BOARDDOCS_DELAY_S)
                continue

            if decision == "MAYBE" and brain:
                pdf_bytes = dest.read_bytes()
                if not brain.verify_maybe(pdf_bytes):
                    logger.debug("[%s] ScraperBrain verify_maybe rejected %s",
                                 district, dest_filename)
                    dest.unlink(missing_ok=True)
                    entry["downloaded"] = False
                    # Do NOT add to existing_unids — allow retry
                    new_entries.append(entry)
                    time.sleep(BOARDDOCS_DELAY_S)
                    continue

            if brain:
                pdf_bytes = dest.read_bytes()
                meta = brain.extract_metadata(pdf_bytes)
                if meta:
                    entry.update(meta)

            new_entries.append(entry)
            existing_unids.add(unid)
            time.sleep(BOARDDOCS_DELAY_S)

    all_entries = existing_manifest + new_entries
    if not dry_run:
        manifest_path.write_text(json.dumps(all_entries, indent=2))

    downloaded = sum(1 for e in new_entries if e.get("downloaded") is True)
    logger.info("[%s] BoardDocs: %d PDFs downloaded", district, downloaded)
    return new_entries
