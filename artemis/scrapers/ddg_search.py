"""Artemis — DuckDuckGo search scraper.

Replaces (or supplements) the Google Custom Search API when GOOGLE_API_KEY
is unavailable. Uses the ddgs library — no API key required.

Search strategy per district:
  For each GOOGLE_SEARCH_TERMS equivalent, builds:
    site:{domain} "{term}"
  and scores every result URL + title through the unified scorer.

Rate limiting:
  DuckDuckGo will soft-block repeated rapid queries. Each query is separated
  by a random jitter (3–8 seconds). A DDGS context is reused across all
  queries for one district to minimise session overhead.

Output: {downloaded, errors, best_score} — same contract as google_search.run()
"""
from __future__ import annotations

import logging
import random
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

_DDG_DELAY_MIN = 3.0   # seconds between DDG queries (avoids soft-blocks)
_DDG_DELAY_MAX = 8.0


def _ddg_query(query: str, max_results: int = 10) -> list[dict]:
    """Run an arbitrary DDG text query (no site:/filetype: restrictions).

    Used by scout as a DDGS-library replacement for the legacy
    HTML-scraping _search_ddg() function.
    Returns [{url, title, snippet, source}].
    """
    try:
        from ddgs import DDGS
    except ImportError:
        logger.warning("ddgs not installed — DDG search disabled")
        return []
    results = []
    try:
        # Do not use 'with DDGS()' context manager — some versions trigger
        # RuntimeWarning due to async internals.
        ddgs = DDGS(timeout=20)
        for r in ddgs.text(
            query,
            region="wt-wt",
            safesearch="off",
            max_results=max_results,
        ):
            url = r.get("href", "")
            if url:
                results.append({
                    "url":     url,
                    "title":   r.get("title", ""),
                    "snippet": r.get("body", ""),
                    "source":  "ddg",
                })
    except Exception as exc:
        logger.debug("DDG query failed (%s): %s", query[:60], exc)
    return results


def _ddg_search(domain: str, term: str, max_results: int = 10) -> list[dict]:
    """Run one DDG text query. Returns list of {url, title, snippet} dicts.

    Query format: site:{domain} "{term}" filetype:pdf
    Falls back to site:{domain} "{term}" pdf if filetype operator ignored.
    """
    try:
        from ddgs import DDGS
    except ImportError:
        logger.warning("ddgs not installed — DDG scraper disabled")
        return []

    query = f'site:{domain} "{term}"'
    results = []
    _max_retries = 2
    for attempt in range(_max_retries + 1):
        try:
            ddgs = DDGS(timeout=20)
            for r in ddgs.text(
                query,
                region="wt-wt",
                safesearch="off",
                max_results=max_results,
            ):
                results.append({
                    "url":     r.get("href", ""),
                    "title":   r.get("title", ""),
                    "snippet": r.get("body", ""),
                })
            break  # success
        except Exception as exc:
            exc_str = str(exc).lower()
            is_rate_limit = any(k in exc_str for k in (
                "ratelimit", "403", "429", "too many",
                "blocked", "captcha", "unusual traffic",
            ))
            if is_rate_limit and attempt < _max_retries:
                wait = (2 ** attempt) * 10  # 10s, 20s
                logger.info("DDG rate-limited on attempt %d/%d, backing off %.0fs: %s",
                            attempt + 1, _max_retries + 1, wait, query[:60])
                time.sleep(wait)
            else:
                logger.debug("DDG query failed (%s): %s", query[:60], exc)
                break
    return results


def discover(district: str, domain: str) -> list[dict]:
    """Run DDG site-specific searches; return candidates without downloading.

    Returns [{url, title, snippet, source, year}] for use in the unified pipeline.
    Includes both PDF and HTML results — the scorer filters downstream.
    """
    if not domain:
        return []

    jitter = random.uniform(2, 6)
    logger.debug("[%s] DDG discover: jitter %.1fs before first query", district, jitter)
    time.sleep(jitter)

    seen_urls: set[str] = set()
    candidates: list[dict] = []
    consecutive_blocks = 0
    total_successes = 0

    for term in GOOGLE_SEARCH_TERMS:
        # Circuit breaker: 3 consecutive empty results, but only if we've
        # never had a success (total block). If we've had at least one success,
        # allow up to 5 consecutive blocks before giving up (DDG may just not
        # have results for niche terms like "step and lane").
        cb_threshold = 3 if total_successes == 0 else 5
        if consecutive_blocks >= cb_threshold:
            logger.warning("[%s] DDG circuit breaker: %d consecutive blocks (threshold=%d), aborting remaining terms",
                           district, consecutive_blocks, cb_threshold)
            break

        time.sleep(random.uniform(_DDG_DELAY_MIN, _DDG_DELAY_MAX))
        results = _ddg_search(domain, term, max_results=GOOGLE_MAX_RESULTS)

        if not results:
            consecutive_blocks += 1
        else:
            consecutive_blocks = 0
            total_successes += 1

        for r in results:
            url = r["url"]
            if not url:
                continue
            if url in seen_urls:
                continue
            seen_urls.add(url)
            year_m = re.search(r"\b(20(?:1[5-9]|2[0-9]))\b", url)
            year_str = year_m.group(1) if year_m else ""
            path_parts = url.rsplit("/", 1)
            filename = path_parts[-1] if len(path_parts) > 1 else ""
            candidates.append({
                "url":     url,
                "title":   r.get("title", ""),
                "snippet": r.get("snippet", ""),
                "source":  "ddg",
                "year":    year_str,
                "filename": filename,
            })

    logger.info("[%s] DDG discover: %d candidates", district, len(candidates))
    return candidates


def run(district: str, domain: str, manifest: Manifest) -> dict:
    """Run DDG search scraper for one district. Returns {downloaded, errors, best_score}."""
    if not domain:
        return {"downloaded": 0, "errors": 0, "best_score": 0}

    counts = {"downloaded": 0, "errors": 0, "best_score": 0}
    best_score = 0
    dest_dir = VAULT_ROOT / safe_slug(district) / "ddg"
    session = requests.Session()

    # Jitter entry so parallel workers don't all hit DDG simultaneously
    jitter = random.uniform(2, 6)
    logger.debug("[%s] DDG: jitter %.1fs before first query", district, jitter)
    time.sleep(jitter)

    seen_urls: set[str] = set()
    consecutive_blocks = 0
    total_successes = 0

    for term in GOOGLE_SEARCH_TERMS:
        cb_threshold = 3 if total_successes == 0 else 5
        if consecutive_blocks >= cb_threshold:
            logger.warning("[%s] DDG circuit breaker: %d consecutive blocks (threshold=%d), aborting remaining terms",
                           district, consecutive_blocks, cb_threshold)
            break

        time.sleep(random.uniform(_DDG_DELAY_MIN, _DDG_DELAY_MAX))
        results = _ddg_search(domain, term, max_results=GOOGLE_MAX_RESULTS)

        if not results:
            consecutive_blocks += 1
        else:
            consecutive_blocks = 0
            total_successes += 1

        for r in results:
            url = r["url"]
            if not url or not url.lower().endswith(".pdf"):
                continue
            if url in seen_urls:
                continue
            seen_urls.add(url)

            year_m = re.search(r"\b(20(?:1[5-9]|2[0-9]))\b", url)
            _year = year_m.group(1) if year_m else ""
            _fname = url.rsplit("/", 1)[-1] if "/" in url else ""
            s = scorer.score(
                url=url,
                filename=_fname,
                title=r["title"],
                snippet=r["snippet"],
                district=district,
                year=_year,
            )
            if s < MIN_DOWNLOAD_SCORE:
                logger.info("[%s] [DISCARDED_NOISE] DDG score=%d (<%d): %s",
                            district, s, MIN_DOWNLOAD_SCORE, url[:80])
                continue

            best_score = max(best_score, s)
            logger.info("[%s] [DDG_FOUND] score=%d  %s", district, s, r["title"][:80])

            try:
                ok = download_pdf(
                    url=url,
                    district=district,
                    source="ddg",
                    dest_dir=dest_dir,
                    manifest=manifest,
                    date_str=_year,
                    session=session,
                    title=r["title"],
                )
                if ok:
                    counts["downloaded"] += 1
                    # Extra cooldown after a successful DDG download — prevents
                    # rapid-fire requests that trigger DDG soft-403 blocks.
                    time.sleep(5)
            except Exception as exc:
                log_error(logger, district, "ddg", url, str(exc))
                counts["errors"] += 1

    counts["best_score"] = best_score
    logger.info("[%s] DDG: %d PDFs downloaded, %d errors (best_score=%d)",
                district, counts["downloaded"], counts["errors"], best_score)
    return counts
