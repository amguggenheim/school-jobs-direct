"""Artemis — Bing Web Search API scraper.

Supplements DDG search when BING_API_KEY is available.
Uses the Bing Web Search API v7.

Search strategy per district:
  For each GOOGLE_SEARCH_TERMS equivalent, builds:
    site:{domain} "{term}" filetype:pdf
  and scores every result through the unified scorer.

Output: {downloaded, errors, best_score} — same contract as ddg_search.run()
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
    GOOGLE_SEARCH_TERMS, GOOGLE_MAX_RESULTS,
    VAULT_ROOT, MIN_DOWNLOAD_SCORE,
)
from artemis.utils import safe_slug, scorer
from artemis.utils.downloader import download_pdf
from artemis.utils.manifest import Manifest
from artemis.utils.logger import log_error

logger = logging.getLogger("artemis")

_BING_ENDPOINT = "https://api.bing.microsoft.com/v7.0/search"
_BING_DELAY = 1.5  # seconds between queries


def _bing_search(query: str, api_key: str, max_results: int = 20) -> list[dict]:
    """Run one Bing Web Search query. Returns list of {url, title, snippet}."""
    results = []
    try:
        resp = requests.get(
            _BING_ENDPOINT,
            headers={"Ocp-Apim-Subscription-Key": api_key},
            params={"q": query, "count": min(max_results, 50), "responseFilter": "Webpages"},
            timeout=15,
        )
        if resp.status_code == 401:
            logger.debug("Bing API key invalid or expired")
            return []
        if resp.status_code == 429:
            logger.debug("Bing rate-limited: %s", query[:60])
            return []
        resp.raise_for_status()
        data = resp.json()
        for item in data.get("webPages", {}).get("value", []):
            url = item.get("url", "")
            if url:
                results.append({
                    "url": url,
                    "title": item.get("name", ""),
                    "snippet": item.get("snippet", ""),
                })
    except Exception as exc:
        logger.debug("Bing query failed (%s): %s", query[:60], exc)
    return results


def discover(district: str, domain: str) -> list[dict]:
    """Run Bing site-specific searches; return candidates without downloading.

    Returns [{url, title, snippet, source, year, filename}].
    """
    api_key = os.environ.get("BING_API_KEY", "")
    if not api_key or not domain:
        return []

    seen_urls: set[str] = set()
    candidates: list[dict] = []
    consecutive_blocks = 0
    total_successes = 0

    for term in GOOGLE_SEARCH_TERMS:
        cb_threshold = 3 if total_successes == 0 else 5
        if consecutive_blocks >= cb_threshold:
            logger.warning("[%s] Bing circuit breaker: %d consecutive blocks",
                           district, consecutive_blocks)
            break

        time.sleep(_BING_DELAY)
        query = f'site:{domain} "{term}" filetype:pdf'
        results = _bing_search(query, api_key, max_results=GOOGLE_MAX_RESULTS)

        if not results:
            consecutive_blocks += 1
        else:
            consecutive_blocks = 0
            total_successes += 1

        for r in results:
            url = r["url"]
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            year_m = re.search(r"\b(20(?:1[5-9]|2[0-9]))\b", url)
            year_str = year_m.group(1) if year_m else ""
            path_parts = url.rsplit("/", 1)
            filename = path_parts[-1] if len(path_parts) > 1 else ""
            candidates.append({
                "url": url,
                "title": r.get("title", ""),
                "snippet": r.get("snippet", ""),
                "source": "bing",
                "year": year_str,
                "filename": filename,
            })

    logger.info("[%s] Bing discover: %d candidates", district, len(candidates))
    return candidates


def run(district: str, domain: str, manifest: Manifest) -> dict:
    """Run Bing search scraper for one district. Returns {downloaded, errors, best_score}."""
    api_key = os.environ.get("BING_API_KEY", "")
    if not api_key or not domain:
        return {"downloaded": 0, "errors": 0, "best_score": 0}

    counts = {"downloaded": 0, "errors": 0, "best_score": 0}
    best_score = 0
    dest_dir = VAULT_ROOT / safe_slug(district) / "bing"
    session = requests.Session()

    candidates = discover(district, domain)
    for cand in candidates:
        url = cand["url"]
        if not url.lower().endswith(".pdf"):
            continue
        s = scorer.score(
            url=url,
            filename=cand.get("filename", ""),
            title=cand["title"],
            snippet=cand["snippet"],
            district=district,
            year=cand.get("year", ""),
        )
        if s < MIN_DOWNLOAD_SCORE:
            continue

        best_score = max(best_score, s)
        logger.info("[%s] [BING_FOUND] score=%d  %s", district, s, cand["title"][:80])

        try:
            ok = download_pdf(
                url=url,
                district=district,
                source="bing",
                dest_dir=dest_dir,
                manifest=manifest,
                date_str=cand.get("year", ""),
                session=session,
                title=cand["title"],
            )
            if ok:
                counts["downloaded"] += 1
        except Exception as exc:
            log_error(logger, district, "bing", url, str(exc))
            counts["errors"] += 1

    counts["best_score"] = best_score
    logger.info("[%s] Bing: %d PDFs downloaded, %d errors (best_score=%d)",
                district, counts["downloaded"], counts["errors"], best_score)
    return counts
