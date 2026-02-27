"""Artemis — Wayback Machine scraper.

Queries the CDX API for every district domain to find archived PDFs
matching salary/CBA keywords. Downloads unique content via the raw
(id_) endpoint to get original files, not the Wayback HTML wrapper.

Key behaviours:
  - target_year narrows the CDX date window to one school year (YYYY-01-01
    through YYYY+1-12-31) to avoid fetching years of irrelevant rows
  - score_url() replaces a simple keyword match — kill-switch words (-1000)
    prevent classified/mental-health/minutes PDFs from reaching the download
    step; certified/teacher/cba/salary keywords raise the score
  - Only the top _MAX_DOWNLOADS_PER_DISTRICT highest-scoring URLs are
    downloaded per district per run
  - collapse=digest on the CDX side deduplicates identical content
  - 429 → 60-second backoff before retry
  - Paginated with resumeKey if CDX returns > WAYBACK_CDX_LIMIT results
"""
from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Optional

import requests

from artemis.config import (
    WAYBACK_DELAY_S, WAYBACK_BACKOFF_S, WAYBACK_CDX_LIMIT,
    DATE_FROM, DATE_TO, VAULT_ROOT,
)
from artemis.utils.downloader import download_pdf
from artemis.utils.manifest import Manifest
from artemis.utils.logger import log_error

logger = logging.getLogger("artemis")

CDX_API = "https://web.archive.org/cdx/search/cdx"
CDX_HEADERS = {"User-Agent": "ArtemisK12Scraper/1.0 (oneboardk12.com; research)"}

# Cap downloads per district to respect the Wayback API and save time.
_MAX_DOWNLOADS_PER_DISTRICT = 5


# ---------------------------------------------------------------------------
# URL Scoring Engine
# ---------------------------------------------------------------------------

def score_url(url: str, target_year: str = "") -> int:
    """Score a URL for salary/CBA relevance.  Positive scores are downloaded.

    Weights (evaluated against the lowercased URL string):
      +200  per holy-grail keyword: "certified", "teacher", "cba", "negotiated"
      +100  per strong-match keyword: "salary", "schedule"
      +300  if target_year (e.g. "2019", "19-20", "19_20") appears in the URL
     -1000  per kill-switch keyword: "classified", "mental", "bus",
            "substitute", "admin", "minutes"

    Kill-switch words immediately disqualify the URL regardless of positive
    signals — a document named "classified_salary_19_20.pdf" gets
    +200 (certified?) + 100 (salary) - 1000 (classified) = -700.
    """
    u = url.lower()
    score = 0

    # Holy-grail signals
    for kw in ("certified", "teacher", "cba", "negotiated"):
        if kw in u:
            score += 200

    # Strong-match signals
    for kw in ("salary", "schedule"):
        if kw in u:
            score += 100

    # Year match — highest single bonus
    if target_year:
        yr = str(target_year)
        if yr in u:
            score += 300
        elif len(yr) == 4:
            # Also recognise short school-year format: 2019 → "19-20" or "19_20"
            short = yr[-2:]
            next_short = str(int(yr) + 1)[-2:]
            if f"{short}-{next_short}" in u or f"{short}_{next_short}" in u:
                score += 300

    # Kill-switch — wrong category or document type
    for kw in ("classified", "mental", "bus", "substitute", "admin", "minutes"):
        if kw in u:
            score -= 1000

    return score


# ---------------------------------------------------------------------------
# CDX API
# ---------------------------------------------------------------------------

def _cdx_fetch(
    domain: str,
    resume_key: Optional[str] = None,
    target_year: Optional[int] = None,
) -> list[list[str]]:
    """Single CDX API call. Returns list of result rows (each row is a list of fields).

    If target_year is provided (e.g. 2019), the date window is set to
    {target_year}-01-01 through {target_year+1}-12-31.  Without it, the
    global DATE_FROM / DATE_TO constants (full multi-year range) are used.
    """
    if target_year is not None:
        date_from = f"{target_year}0101"
        date_to   = f"{target_year + 1}1231"
    else:
        date_from = DATE_FROM
        date_to   = DATE_TO

    params = {
        "url": f"{domain}/*",
        "output": "json",
        "filter": "mimetype:application/pdf",
        "collapse": "digest",
        "from": date_from,
        "to": date_to,
        "limit": str(WAYBACK_CDX_LIMIT),
        "fl": "timestamp,original,digest",
        "showResumeKey": "true",
    }
    if resume_key:
        params["resumeKey"] = resume_key

    for attempt in range(3):
        try:
            resp = requests.get(CDX_API, params=params, headers=CDX_HEADERS, timeout=30)
            if resp.status_code == 429:
                logger.warning("Wayback CDX 429 — backing off %ds", WAYBACK_BACKOFF_S)
                time.sleep(WAYBACK_BACKOFF_S)
                continue
            resp.raise_for_status()
            rows = resp.json()
            return rows
        except Exception as exc:
            if attempt < 2:
                time.sleep(2 ** attempt * 5)
            else:
                raise exc
    return []


# ---------------------------------------------------------------------------
# Main run function
# ---------------------------------------------------------------------------

def run(
    district: str,
    domain: str,
    manifest: Manifest,
    target_year: Optional[int] = None,
) -> dict:
    """Run Wayback scraper for one district. Returns {downloaded, errors}.

    target_year: if provided (e.g. 2019), the CDX window is limited to that
    school year and only the top _MAX_DOWNLOADS_PER_DISTRICT highest-scoring
    URLs are downloaded.  Without it the global date range and keyword filter
    are used (backwards-compatible with artemis.main).
    """
    counts = {"downloaded": 0, "errors": 0}
    dest_dir = VAULT_ROOT / _safe_slug(district) / "wayback"

    session = requests.Session()
    all_rows: list[list[str]] = []
    resume_key: Optional[str] = None

    # Paginate through CDX results
    while True:
        try:
            time.sleep(WAYBACK_DELAY_S)
            rows = _cdx_fetch(domain, resume_key=resume_key, target_year=target_year)
        except Exception as exc:
            log_error(logger, district, "wayback", CDX_API, str(exc))
            counts["errors"] += 1
            break

        if not rows or len(rows) <= 1:
            break

        # Strip header row (first row = ["timestamp","original","digest"])
        data_rows = rows[1:]

        # Check for resumeKey at the end
        resume_key = None
        if data_rows and len(data_rows[-1]) == 1:
            resume_key = data_rows[-1][0]
            data_rows = data_rows[:-1]

        all_rows.extend(data_rows)

        if resume_key is None or len(data_rows) < WAYBACK_CDX_LIMIT:
            break  # no more pages

    logger.info("[%s] Wayback: %d CDX results", district, len(all_rows))

    # Score every row and discard anything that scores <= 0.
    yr_str = str(target_year) if target_year is not None else ""
    scored: list[tuple[int, list[str]]] = []
    for row in all_rows:
        if len(row) < 3:
            continue
        original_url = row[1]
        s = score_url(original_url, yr_str)
        if s > 0:
            scored.append((s, row))

    # Sort descending and cap to the top N to be polite to the Archive.
    scored.sort(key=lambda t: t[0], reverse=True)
    candidates = scored[:_MAX_DOWNLOADS_PER_DISTRICT]

    logger.info(
        "[%s] Wayback: %d/%d URLs scored > 0 (top %d selected)",
        district, len(scored), len(all_rows), len(candidates),
    )

    for _score_val, row in candidates:
        timestamp, original_url, _digest = row[0], row[1], row[2]

        # Build the raw download URL (id_ = original file, no HTML wrapper)
        wayback_url = f"https://web.archive.org/web/{timestamp}id_/{original_url}"
        date_str = timestamp[:8]  # YYYYMMDD → YYYY-MM-DD
        if len(date_str) == 8:
            date_str = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}"

        try:
            time.sleep(0.3)  # light rate-limit on actual downloads
            ok = download_pdf(
                url=wayback_url,
                district=district,
                source="wayback",
                dest_dir=dest_dir,
                manifest=manifest,
                date_str=date_str,
                session=session,
            )
            if ok:
                counts["downloaded"] += 1
        except Exception as exc:
            log_error(logger, district, "wayback", wayback_url, str(exc))
            counts["errors"] += 1

    return counts


def _safe_slug(name: str) -> str:
    import re
    return re.sub(r"[^\w\-]", "_", name).strip("_")


def _safe_name(name: str) -> str:
    import re
    return re.sub(r"[^\w \-]", "_", name).strip()


# ---------------------------------------------------------------------------
# Web app shim — matches scripts/wayback_harvester.harvest_district() API
# ---------------------------------------------------------------------------

def harvest_district(
    district: str,
    domain: str,
    dry_run: bool = False,
    vault_root=None,
) -> list[dict]:
    """Harvest Wayback Machine PDFs for one district.

    Drop-in replacement for scripts/wayback_harvester.harvest_district().
    Writes per-district manifest.json for auto-submit compatibility.
    Returns list of manifest entry dicts.

    Fixes applied vs. the legacy script:
      - Uses id_/ (raw bytes) not if_/ (archived view)          [bug 2]
      - Kill-switch scoring filters classified/mental/bus PDFs    [bug 5]
      - Failed downloads excluded from existing_digests — retried [bug 1]
    """
    import json, time as _time
    from pathlib import Path as _Path

    root = (_Path(vault_root) if vault_root else
            _Path.home() / "Desktop" / "OneBoard_Vault")
    safe = _safe_name(district)
    out_dir = root / safe / "wayback"
    out_dir.mkdir(parents=True, exist_ok=True)

    import requests as _req
    session = _req.Session()

    manifest_path = out_dir / "manifest.json"
    existing_manifest: list[dict] = []
    if manifest_path.exists():
        try:
            existing_manifest = json.loads(manifest_path.read_text())
        except Exception:
            pass

    # Only deduplicate against successfully downloaded entries (bug 1 fix).
    existing_digests = {
        e["digest"] for e in existing_manifest
        if e.get("downloaded") is True and "digest" in e
    }

    brain = None
    try:
        from scripts.scraper_brain import ScraperBrain
        brain = ScraperBrain()
    except Exception:
        pass

    _score_fn = None
    try:
        from web.services.cba_hunt import _score as _cba_score
        _score_fn = _cba_score
    except Exception:
        pass

    logger.info("[%s] Wayback: querying CDX for domain %s", district, domain)
    rows = _cdx_fetch(domain)           # uses global DATE_FROM / DATE_TO
    logger.info("[%s] Wayback: %d CDX rows before scoring", district, len(rows))

    if not rows or len(rows) <= 1:
        return existing_manifest

    # Skip header row, score every candidate
    yr_str = ""
    scored: list[tuple[int, list[str]]] = []
    for row in rows[1:]:
        if len(row) < 3:
            continue
        original_url = row[1]
        timestamp = row[0]
        s = score_url(original_url, yr_str)
        if s > 0:
            scored.append((s, row))

    scored.sort(key=lambda t: t[0], reverse=True)
    logger.info("[%s] Wayback: %d URLs scored > 0", district, len(scored))

    new_entries: list[dict] = []
    _rate = 1.0

    for _s, row in scored:
        timestamp, original_url, digest = row[0], row[1], row[2]
        year_hint = timestamp[:4]

        if digest in existing_digests:
            logger.debug("[%s] Already have digest %s — skipping", district, digest)
            continue

        score = (_score_fn(original_url, "", "", district, year_hint, "any")
                 if _score_fn else _s)

        url_path = original_url.split("?")[0].rstrip("/")
        raw_filename = url_path.split("/")[-1] or "document.pdf"
        safe_filename = "".join(
            c if c.isalnum() or c in "._-" else "_" for c in raw_filename
        )
        if not safe_filename.lower().endswith(".pdf"):
            safe_filename += ".pdf"
        dest_filename = f"{timestamp}_{safe_filename}"
        dest = out_dir / dest_filename

        # Build raw Wayback download URL using id_ (original bytes, no HTML wrapper)
        dl_url = f"https://web.archive.org/web/{timestamp}id_/{original_url}"

        entry: dict = {
            "district": district,
            "source": "wayback",
            "url": original_url,        # use "url" key (not "original_url") for app.py compat
            "original_url": original_url,
            "timestamp": timestamp,
            "year_hint": year_hint,
            "digest": digest,
            "filename": dest_filename,
            "score": score,
            "downloaded": False,
        }

        if dry_run:
            logger.info("[%s] DRY RUN — would download: %s (score=%d)",
                        district, original_url, score)
            entry["downloaded"] = "dry_run"
            new_entries.append(entry)
            continue

        if dest.exists():
            entry["downloaded"] = True
            new_entries.append(entry)
            existing_digests.add(digest)
            continue

        decision = brain.should_download(original_url, raw_filename) if brain else "YES"
        if decision == "NO":
            logger.debug("[%s] ScraperBrain skipped %s (NO)", district, original_url[:80])
            continue

        logger.info("[%s] Downloading %s (score=%d)", district, original_url, score)
        try:
            resp = session.get(dl_url, timeout=60, stream=True)
            resp.raise_for_status()
            data = resp.content
            if len(data) < 10_000 or not data.startswith(b"%PDF"):
                logger.debug("[%s] Skipping: not a valid PDF (%d bytes)", district, len(data))
                # Do NOT add to existing_digests — retry on next run (bug 1 fix)
                new_entries.append(entry)
                _time.sleep(_rate)
                continue
            dest.write_bytes(data)
            entry["downloaded"] = True
        except Exception as exc:
            logger.warning("[%s] Wayback download failed %s: %s", district, original_url, exc)
            # Do NOT add to existing_digests — retry on next run (bug 1 fix)
            new_entries.append(entry)
            _time.sleep(_rate)
            continue

        if decision == "MAYBE" and brain:
            pdf_bytes = dest.read_bytes()
            if not brain.verify_maybe(pdf_bytes):
                logger.debug("[%s] ScraperBrain verify_maybe rejected %s",
                             district, dest_filename)
                dest.unlink(missing_ok=True)
                entry["downloaded"] = False
                # Do NOT add to existing_digests — retry on next run (bug 1 fix)
                new_entries.append(entry)
                _time.sleep(_rate)
                continue

        if brain:
            pdf_bytes = dest.read_bytes()
            meta = brain.extract_metadata(pdf_bytes)
            if meta:
                entry.update(meta)

        new_entries.append(entry)
        existing_digests.add(digest)
        _time.sleep(_rate)

    all_entries = existing_manifest + new_entries
    if not dry_run:
        manifest_path.write_text(json.dumps(all_entries, indent=2))

    downloaded = sum(1 for e in new_entries if e.get("downloaded") is True)
    logger.info("[%s] Wayback: %d new PDFs downloaded", district, downloaded)
    return new_entries
