"""Artemis — Wayback Machine scraper.

Queries the CDX API for every district domain to find archived PDFs
matching salary/CBA keywords. Downloads unique content via the raw
(id_) endpoint to get original files, not the Wayback HTML wrapper.

Key behaviours:
  - collapse=digest on the CDX side deduplicates identical content
  - URL keyword filtering keeps only salary-related PDFs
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
    DATE_FROM, DATE_TO, URL_KEYWORDS, VAULT_ROOT,
)
from artemis.utils.downloader import download_pdf
from artemis.utils.manifest import Manifest
from artemis.utils.logger import log_error

logger = logging.getLogger("artemis")

CDX_API = "https://web.archive.org/cdx/search/cdx"
CDX_HEADERS = {"User-Agent": "ArtemisK12Scraper/1.0 (oneboardk12.com; research)"}


def _cdx_fetch(domain: str, resume_key: Optional[str] = None) -> list[list[str]]:
    """Single CDX API call. Returns list of result rows (each row is a list of fields)."""
    params = {
        "url": f"{domain}/*",
        "output": "json",
        "filter": "mimetype:application/pdf",
        "collapse": "digest",
        "from": DATE_FROM,
        "to": DATE_TO,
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
            # First row is the header ["timestamp","original","digest"]
            # Last row may be ["resumeKey", ...] marker
            return rows
        except Exception as exc:
            if attempt < 2:
                time.sleep(2 ** attempt * 5)
            else:
                raise exc
    return []


def _keyword_match(url: str) -> bool:
    u = url.lower()
    return any(kw in u for kw in URL_KEYWORDS)


def run(district: str, domain: str, manifest: Manifest) -> dict:
    """Run Wayback scraper for one district. Returns {downloaded, errors}."""
    counts = {"downloaded": 0, "errors": 0}
    dest_dir = VAULT_ROOT / _safe_slug(district) / "wayback"

    session = requests.Session()
    all_rows: list[list[str]] = []
    resume_key: Optional[str] = None

    # Paginate through CDX results
    while True:
        try:
            time.sleep(WAYBACK_DELAY_S)
            rows = _cdx_fetch(domain, resume_key=resume_key)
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

    for row in all_rows:
        if len(row) < 3:
            continue
        timestamp, original_url, _digest = row[0], row[1], row[2]

        if not _keyword_match(original_url):
            continue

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
