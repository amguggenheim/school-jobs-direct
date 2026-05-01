"""Artemis — News-archive PDF search.

When a CBA gets ratified, local press releases often link directly to the
ratified document. Chalkbeat Colorado is the dominant K-12 publication in
the state and tends to embed PDFs in their explainer articles. The local
papers (Denver Post, Gazette, Durango Herald, Reporter-Herald) carry
shorter agreements but still link the doc in roughly half the cases.

This scraper does targeted DDG site-restricted searches against a curated
list of CO news sites for each district name + ('negotiated agreement' OR
'salary schedule') + filetype:pdf. Returns scored candidates the same shape
as ddg_search/bing_search.

This complements the v2 "everywhere PDFs live" set — wayback covers the
district's own archive history, union_associations covers what unions
republished, and this covers what journalists archived.
"""
from __future__ import annotations

import logging
import random
import re
import time
from typing import Optional

import requests

logger = logging.getLogger("artemis")


# Curated Colorado news sites that have a track record of linking K-12
# negotiation/CBA documents. Keep this short — broader feeds (chalkbeat,
# Denver Post) cover most districts; the local papers fill regional gaps.
_NEWS_SITES: list[str] = [
    "co.chalkbeat.org",
    "chalkbeat.org",
    "denverpost.com",
    "gazette.com",            # Colorado Springs / D11 / D49
    "durangoherald.com",      # SW Colorado
    "reporterherald.com",     # Thompson / Loveland
    "longmonttimescall.com",  # St Vrain
    "coloradosun.com",
    "boulderweekly.com",      # Boulder Valley
]


# Search-term suffixes per district. The unified scorer cares about
# "negotiated agreement", "master agreement", "salary schedule", etc.
# Two queries per (site, district) — one for CBA-shaped, one for salary.
_QUERY_TERMS: list[str] = [
    "negotiated agreement filetype:pdf",
    "salary schedule filetype:pdf",
    "master agreement filetype:pdf",
]

# DDG soft-blocks rapid queries. Even with rotation across sites, sleep
# between every DDG call to stay under the rate limit.
_DELAY_MIN_S = 3.0
_DELAY_MAX_S = 8.0

_MAX_RESULTS_PER_QUERY = 10
_MAX_CANDIDATES_PER_DISTRICT = 25


def _ddg_text(query: str, max_results: int = _MAX_RESULTS_PER_QUERY) -> list[dict]:
    """Thin wrapper around the ddgs DDGS().text() API. Returns
    [{url, title, snippet}]. Empty list on any failure (DDG soft-block,
    library missing, network issue) — never raises."""
    try:
        from ddgs import DDGS
    except ImportError:
        logger.debug("news_search: ddgs unavailable — skipping")
        return []
    out: list[dict] = []
    try:
        ddgs = DDGS(timeout=20)
        for r in ddgs.text(
            query,
            region="wt-wt",
            safesearch="off",
            max_results=max_results,
        ):
            url = r.get("href") or r.get("url") or ""
            if url:
                out.append({
                    "url":     url,
                    "title":   r.get("title", ""),
                    "snippet": r.get("body", ""),
                })
    except Exception as exc:
        logger.debug("news_search DDG query failed (%s): %s", query[:60], exc)
    return out


def discover(district: str, session: Optional[requests.Session] = None) -> list[dict]:
    """Return scored news-linked PDF candidates for `district`.

    For each (news_site, query_term) pair, run a DDG site-restricted search.
    Aggregate, dedupe by URL, score, return ranked candidates capped at
    `_MAX_CANDIDATES_PER_DISTRICT`.

    `session` is accepted for parity with other scrapers but unused here —
    the DDG library manages its own HTTP. The argument lets the orchestrator
    use a uniform call pattern.
    """
    if not district:
        return []

    seen: set[str] = set()
    raw: list[dict] = []

    for site in _NEWS_SITES:
        for term in _QUERY_TERMS:
            # Quote the district name so DDG treats it as a phrase
            query = f'site:{site} "{district}" {term}'
            results = _ddg_text(query)
            for r in results:
                url = r["url"]
                if url in seen:
                    continue
                # Only keep PDFs — news pages themselves aren't useful candidates
                if not url.lower().split("?", 1)[0].endswith(".pdf"):
                    continue
                seen.add(url)
                raw.append({
                    "url":     url,
                    "title":   r.get("title", ""),
                    "snippet": (r.get("snippet") or "") + f" [{site}]",
                    "source":  "news_search",
                    "year":    "",
                })
            time.sleep(random.uniform(_DELAY_MIN_S, _DELAY_MAX_S))

    if not raw:
        logger.info("[%s] news_search: 0 PDFs across %d sites × %d terms",
                    district, len(_NEWS_SITES), len(_QUERY_TERMS))
        return []

    from artemis.utils.scorer import score as _score
    for c in raw:
        c["score"] = _score(
            url=c["url"],
            title=c["title"],
            snippet=c["snippet"],
            year=c["year"],
        )

    raw.sort(key=lambda c: c["score"], reverse=True)
    out = raw[:_MAX_CANDIDATES_PER_DISTRICT]
    logger.info(
        "[%s] news_search: %d candidate(s) from CO news archives",
        district, len(out),
    )
    return out
