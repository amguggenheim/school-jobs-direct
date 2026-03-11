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
    GOOGLE_SEARCH_TERMS, GOOGLE_MAX_RESULTS, GOOGLE_DELAY_S, VAULT_ROOT, MIN_DOWNLOAD_SCORE,
)
from artemis.utils import safe_slug, scorer
from artemis.utils.downloader import download_pdf
from artemis.utils.manifest import Manifest
from artemis.utils.logger import log_error

logger = logging.getLogger("artemis")

_SEARCH_URL = "https://www.googleapis.com/customsearch/v1"


def _safe_json(resp: requests.Response) -> dict:
    """Parse JSON with Content-Type validation."""
    ct = (resp.headers.get("Content-Type") or "").lower()
    if "text/html" in ct:
        raise ValueError(f"Expected JSON but got text/html from {resp.url}")
    return resp.json()


def _search(query: str, api_key: str, cse_id: str,
            session: requests.Session) -> list[dict]:
    """Return list of PDF result dicts from one Google CSE query (up to GOOGLE_MAX_RESULTS).

    Each dict has keys: url, title, snippet.
    """
    urls: list[dict] = []
    start = 1
    rate_limit_retries = 0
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
                rate_limit_retries += 1
                if rate_limit_retries >= 3:
                    logger.warning("Google CSE 429 — giving up after 3 retries")
                    break
                logger.warning("Google CSE 429 — sleeping 60s (retry %d/3)", rate_limit_retries)
                time.sleep(60)
                continue
            resp.raise_for_status()
            data = _safe_json(resp)
        except Exception as exc:
            logger.warning("Google CSE error for %r: %s", query[:60], exc)
            break

        items = data.get("items") or []
        for item in items:
            link = item.get("link", "")
            if link.lower().endswith(".pdf") or "pdf" in item.get("fileFormat", "").lower():
                urls.append({
                    "url": link,
                    "title": item.get("title", ""),
                    "snippet": item.get("snippet", ""),
                })

        # Google CSE uses 10-per-page and won't return past result 100
        if not items or "nextPage" not in data.get("queries", {}):
            break
        start += 10

    return urls[:GOOGLE_MAX_RESULTS]


def discover(district: str, domain: str,
             session: Optional[requests.Session] = None) -> list[dict]:
    """Run Google CSE site-specific searches; return candidates without downloading.

    Returns [{url, title, snippet, source, year, filename}].
    Requires GOOGLE_API_KEY + GOOGLE_CSE_ID env vars; returns [] if not set.
    """
    api_key = os.environ.get("GOOGLE_API_KEY", "")
    cse_id = os.environ.get("GOOGLE_CSE_ID", "")
    if not api_key or not cse_id or not domain:
        return []

    sess = session or requests.Session()
    seen_urls: set[str] = set()
    candidates: list[dict] = []

    for term in GOOGLE_SEARCH_TERMS:
        query = f'site:{domain} filetype:pdf "{term}"'
        time.sleep(GOOGLE_DELAY_S)
        try:
            results = _search(query, api_key, cse_id, sess)
        except Exception as exc:
            logger.debug("[%s] Google discover error for %r: %s", district, term, exc)
            continue

        for r in results:
            url = r["url"]
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            year_m = re.search(r"\b(20(?:1[5-9]|2[0-9]))\b", url)
            year_str = year_m.group(1) if year_m else ""
            filename = url.rsplit("/", 1)[-1] if "/" in url else ""
            candidates.append({
                "url": url,
                "title": r.get("title", ""),
                "snippet": r.get("snippet", ""),
                "source": "google",
                "year": year_str,
                "filename": filename,
            })

    logger.info("[%s] Google discover: %d candidates", district, len(candidates))
    return candidates


def run(district: str, domain: str, manifest: Manifest) -> dict:
    """Run Google scraper for one district. Returns {downloaded, errors, best_score}."""
    api_key = os.environ.get("GOOGLE_API_KEY", "")
    cse_id = os.environ.get("GOOGLE_CSE_ID", "")

    if not api_key or not cse_id:
        logger.warning("[%s] Google: no GOOGLE_API_KEY or GOOGLE_CSE_ID — skipping", district)
        return {"downloaded": 0, "errors": 0, "best_score": 0}

    counts = {"downloaded": 0, "errors": 0, "best_score": 0}
    best_score = 0
    dest_dir = VAULT_ROOT / safe_slug(district) / "google"
    session = requests.Session()

    # Collect unique result dicts (deduplicate by URL)
    seen_urls: set[str] = set()
    all_results: list[dict] = []
    for term in GOOGLE_SEARCH_TERMS:
        query = f'site:{domain} filetype:pdf "{term}"'
        logger.debug("[%s] Google: %s", district, query)
        try:
            time.sleep(GOOGLE_DELAY_S)
            found = _search(query, api_key, cse_id, session)
            for r in found:
                if r["url"] not in seen_urls:
                    seen_urls.add(r["url"])
                    all_results.append(r)
        except Exception as exc:
            log_error(logger, district, "google", query, str(exc))
            counts["errors"] += 1

    logger.info("[%s] Google: %d unique PDF URLs", district, len(all_results))

    for r in all_results:
        url = r["url"]
        _year_m = re.search(r"\b(20(?:1[5-9]|2[0-9]))\b", url)
        _year = _year_m.group(1) if _year_m else ""
        _fname = url.rsplit("/", 1)[-1] if "/" in url else ""
        s = scorer.score(url, filename=_fname, title=r["title"], snippet=r["snippet"],
                         district=district, year=_year)
        if s < MIN_DOWNLOAD_SCORE:
            logger.debug("[%s] [GATE_SKIP] Google score=%d (<200): %s", district, s, url[:80])
            continue
        best_score = max(best_score, s)
        try:
            ok = download_pdf(
                url=url,
                district=district,
                source="google",
                dest_dir=dest_dir,
                manifest=manifest,
                date_str=_year,
                session=session,
                title=r["title"],
            )
            if ok:
                counts["downloaded"] += 1
        except Exception as exc:
            log_error(logger, district, "google", url, str(exc))
            counts["errors"] += 1

    counts["best_score"] = best_score
    return counts




# ---------------------------------------------------------------------------
# Domain-restricted dorker — replaces scripts/google_dorker.dork_district()
# ---------------------------------------------------------------------------

def dork_district(
    district: str,
    domain: str,
    year: str,
) -> list[dict]:
    """Domain-restricted Google CSE search for salary/CBA PDFs.

    Drop-in replacement for scripts/google_dorker.dork_district() without
    the Tavily dependency.  Requires GOOGLE_API_KEY + GOOGLE_CSE_ID.
    Returns [] (not an error) if neither key is set.

    Returns list of {url, title, snippet, source, score, is_pdf} dicts,
    sorted by score descending — same shape as hunt() results.
    """
    api_key = os.environ.get("GOOGLE_CSE_KEY") or os.environ.get("GOOGLE_API_KEY", "")
    cse_id  = os.environ.get("GOOGLE_CSE_ID", "")

    if not api_key or not cse_id:
        logger.info("[%s] Dorker: no GOOGLE_CSE_KEY/GOOGLE_CSE_ID — skipping", district)
        return []

    year_start = year.split("-")[0] if "-" in year else year
    queries = [
        f"salary schedule {year_start} filetype:pdf",
        f'"negotiated agreement" OR "master agreement" {year_start} filetype:pdf',
        f'"collective bargaining" certified staff {year_start} filetype:pdf',
        f'"compensation schedule" OR "pay schedule" teacher {year_start} filetype:pdf',
        f'"salary grid" OR "salary matrix" teacher {year_start} filetype:pdf',
    ]

    results: list[dict] = []
    seen: set[str] = set()
    session = requests.Session()

    for query in queries:
        try:
            resp = session.get(
                _SEARCH_URL,
                params={
                    "key": api_key,
                    "cx": cse_id,
                    "q": query,
                    "siteSearch": domain,
                    "siteSearchFilter": "i",
                    "num": 10,
                    "fileType": "pdf",
                },
                timeout=15,
            )
            if resp.status_code != 200:
                logger.debug("Dorker CSE %s for %s: %s",
                             resp.status_code, domain, resp.text[:80])
                continue
            for item in (_safe_json(resp).get("items") or []):
                url = item.get("link", "").strip()
                if url and url not in seen:
                    seen.add(url)
                    results.append({
                        "url": url,
                        "title": item.get("title", ""),
                        "snippet": item.get("snippet", ""),
                        "source": "dorker",
                    })
        except Exception as exc:
            logger.debug("Dorker CSE error: %s", exc)
        time.sleep(GOOGLE_DELAY_S)

    # Score and mark is_pdf — use unified Artemis scorer
    try:
        from artemis.utils import scorer as _unified_scorer
        scorer_year = year.split("-")[0] if "-" in year else year
        for r in results:
            r["score"] = _unified_scorer.score(
                r["url"],
                filename=r["url"].rsplit("/", 1)[-1].split("?")[0],
                title=r["title"], snippet=r["snippet"],
                district=district, year=scorer_year,
            )
            r["is_pdf"] = r["url"].lower().endswith(".pdf")
    except ImportError:
        for r in results:
            r.setdefault("score", 0)
            r.setdefault("is_pdf", r["url"].lower().endswith(".pdf"))

    results.sort(key=lambda r: r["score"], reverse=True)
    logger.info("[%s] Dorker: %d candidates on %s", district, len(results), domain)
    return results
