"""Artemis — Colorado Department of Education (CDE) financial transparency.

CDE's Public School Finance Unit publishes per-district financial
transparency pages. Most of what's there is aggregate (per-pupil
spending, total compensation, audit reports) rather than step-and-lane
salary schedules — the user's expectation is correct that this won't
be a primary gap-filler. But districts occasionally post their CBA or
salary doc to the CDE-hosted transparency page when they don't have a
strong document home of their own, and those are findable here.

Strategy:
  1. Build a CDE Financial Transparency URL by district name slug
  2. Fetch the page, extract PDF/XLSX links
  3. Return scored candidates

This is best-effort. The page layout can change (CDE has redesigned the
transparency portal twice since 2020), so the scraper degrades to "no
candidates" if it can't recognize the page structure rather than
crashing.
"""
from __future__ import annotations

import logging
import re
import time
import urllib.parse
from typing import Optional

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger("artemis")


_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
}

# CDE's Financial Transparency portal lists a page per district. The URL
# pattern uses a district slug we approximate from the canonical name.
_CDE_TRANSPARENCY_BASE = "https://www.cde.state.co.us/cdefinance"

# Known landing pages worth probing per district. Multiple paths exist
# because CDE has redesigned the transparency portal a couple of times;
# we try them in order and keep whichever returns something.
_CDE_PATHS_TO_TRY: list[str] = [
    "/financial-transparency-search",
    "/financialtransparency",
    "/sfconducthome",
]

_REQUEST_TIMEOUT_S = 20
_MAX_CANDIDATES_PER_DISTRICT = 10


def _district_slug(district: str) -> str:
    """Build a URL-safe slug from a district name. CDE's preferred form
    is a lowercase hyphenated district name."""
    if not district:
        return ""
    s = re.sub(r"[^a-z0-9]+", "-", district.lower()).strip("-")
    return s[:80]


def _fetch_html(url: str, session: requests.Session) -> Optional[str]:
    """GET `url`, return text on 200 + HTML content type, else None."""
    try:
        resp = session.get(url, headers=_HEADERS, timeout=_REQUEST_TIMEOUT_S)
    except Exception as exc:
        logger.debug("cde_transparency: %s fetch failed: %s", url, exc)
        return None
    if resp.status_code != 200:
        return None
    ct = (resp.headers.get("Content-Type") or "").lower()
    if "html" not in ct:
        return None
    return resp.text


def _extract_doc_links(html: str, base_url: str, district: str) -> list[tuple[str, str]]:
    """Pull (absolute_url, link_text) pairs for PDF / XLSX links whose
    surrounding text mentions the district name (case-insensitive)."""
    soup = BeautifulSoup(html, "html.parser")
    out: list[tuple[str, str]] = []
    district_lower = (district or "").lower()
    district_tokens = [t for t in re.split(r"\s+", district_lower) if len(t) >= 4]

    for a in soup.find_all("a", href=True):
        href = (a.get("href") or "").strip()
        if not href:
            continue
        url_lower = href.lower().split("?", 1)[0]
        if not (url_lower.endswith(".pdf") or url_lower.endswith(".xlsx")
                or url_lower.endswith(".xls")):
            continue
        text = (a.get_text(" ", strip=True) or "")[:200]
        # Only keep links whose URL OR surrounding text contains a
        # district-name token. Avoids harvesting unrelated CDE docs.
        haystack = (text + " " + href).lower()
        if district_tokens and not any(t in haystack for t in district_tokens):
            continue
        out.append((urllib.parse.urljoin(base_url, href), text))
    return out


def discover(
    district: str,
    session: Optional[requests.Session] = None,
) -> list[dict]:
    """Return CDE-hosted financial transparency PDF candidates for `district`.

    Honest expectation: most districts won't have salary-schedule-shaped
    docs here, but a small minority do — the run is cheap (one or two
    HTTP fetches) and content-verify will reject anything that isn't a
    real teacher salary doc.
    """
    if not district:
        return []
    slug = _district_slug(district)
    if not slug:
        return []

    if session is None:
        session = requests.Session()

    seen_urls: set[str] = set()
    raw: list[dict] = []

    for path in _CDE_PATHS_TO_TRY:
        url = _CDE_TRANSPARENCY_BASE + path
        html = _fetch_html(url, session)
        if not html:
            continue
        for absolute, text in _extract_doc_links(html, url, district):
            if absolute in seen_urls:
                continue
            seen_urls.add(absolute)
            filename = absolute.rstrip("/").split("/")[-1]
            raw.append({
                "url":     absolute,
                "title":   text or filename,
                "snippet": "CDE Financial Transparency portal",
                "source":  "cde_transparency",
                "year":    "",
            })
        time.sleep(0.5)

    if not raw:
        logger.debug("[%s] cde_transparency: 0 doc links found", district)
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
        "[%s] cde_transparency: %d doc(s) on CDE portal",
        district, len(out),
    )
    return out
