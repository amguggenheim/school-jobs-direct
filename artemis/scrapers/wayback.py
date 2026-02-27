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
