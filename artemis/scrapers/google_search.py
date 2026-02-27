"""Artemis — Google Custom Search API scraper.

Runs 6 salary/CBA queries per district, downloads every PDF found.
Requires env vars: GOOGLE_API_KEY and GOOGLE_CSE_ID.

Falls back gracefully when the API is unavailable — logs a warning and
returns zero results rather than crashing the run.
"""
from __future__ import annotations

import logging
import os
import re
import time
from pathlib import Path
from typing import Optional

import requests

from artemis.config import (
    GOOGLE_SEARCH_TERMS, GOOGLE_MAX_RESULTS, GOOGLE_DELAY_S, VAULT_ROOT,
)
from artemis.utils.downloader import download_pdf
from artemis.utils.manifest import Manifest
from artemis.utils.logger import log_error

logger = logging.getLogger("artemis")

_SEARCH_URL = "https://www.googleapis.com/customsearch/v1"


def _search(query: str, api_key: str, cse_id: str,
            session: requests.Session) -> list[str]:
    """Return list of PDF URLs from one Google CSE query (up to GOOGLE_MAX_RESULTS)."""
    urls: list[str] = []
    start = 1
    while len(urls) < GOOGLE_MAX_RESULTS:
        try:
            resp = session.get(
                _SEARCH_URL,
                params={
                    "key": api_key,
                    "cx": cse_id,
                    "q": query,
                    "start": start,
                    "num": min(10, GOOGLE_MAX_RESULTS - len(urls)),
                    "fileType": "pdf",
                },
                timeout=15,
            )
            if resp.status_code == 429:
                logger.warning("Google CSE 429 — sleeping 60s")
                time.sleep(60)
                continue
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            logger.warning("Google CSE error for %r: %s", query[:60], exc)
            break

        items = data.get("items") or []
        for item in items:
            link = item.get("link", "")
            if link.lower().endswith(".pdf") or "pdf" in item.get("fileFormat", "").lower():
                urls.append(link)

        # Google CSE uses 10-per-page and won't return past result 100
        if not items or "nextPage" not in data.get("queries", {}):
            break
        start += 10

    return urls[:GOOGLE_MAX_RESULTS]


def run(district: str, domain: str, manifest: Manifest) -> dict:
    """Run Google scraper for one district. Returns {downloaded, errors}."""
    api_key = os.environ.get("GOOGLE_API_KEY", "")
    cse_id = os.environ.get("GOOGLE_CSE_ID", "")

    if not api_key or not cse_id:
        logger.warning("[%s] Google: no GOOGLE_API_KEY or GOOGLE_CSE_ID — skipping", district)
        return {"downloaded": 0, "errors": 0}

    counts = {"downloaded": 0, "errors": 0}
    dest_dir = VAULT_ROOT / _safe_slug(district) / "google"
    session = requests.Session()

    all_urls: set[str] = set()
    for term in GOOGLE_SEARCH_TERMS:
        query = f'site:{domain} filetype:pdf "{term}"'
        logger.debug("[%s] Google: %s", district, query)
        try:
            time.sleep(GOOGLE_DELAY_S)
            found = _search(query, api_key, cse_id, session)
            all_urls.update(found)
        except Exception as exc:
            log_error(logger, district, "google", query, str(exc))
            counts["errors"] += 1

    logger.info("[%s] Google: %d unique PDF URLs", district, len(all_urls))

    for url in all_urls:
        try:
            ok = download_pdf(
                url=url,
                district=district,
                source="google",
                dest_dir=dest_dir,
                manifest=manifest,
                date_str="unknown",
                session=session,
            )
            if ok:
                counts["downloaded"] += 1
        except Exception as exc:
            log_error(logger, district, "google", url, str(exc))
            counts["errors"] += 1

    return counts


def _safe_slug(name: str) -> str:
    return re.sub(r"[^\w\-]", "_", name).strip("_")
