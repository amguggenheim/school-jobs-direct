"""Artemis — ProPublica Nonprofit Explorer (Form 990) scraper.

Each local teachers' association (DCTA, JCEA, AEA, PEA, etc.) is a
501(c)(5) labor organization that files an annual Form 990. The 990 itself
isn't a CBA, but Schedule O ('Supplemental Information') sometimes carries
narrative excerpts of the master agreement — and a small number of
associations attach the full agreement as an exhibit.

ProPublica's Nonprofit Explorer has a free, no-auth JSON API:
  https://projects.propublica.org/nonprofits/api/v2/

Flow per district:
  1. Search for "<district stem> education association" with CO state filter
  2. Pick the top labor-organization match (NTEE code starts with 'J' or
     classification = 501(c)(5))
  3. Fetch organizations/{ein}.json → filings_with_data
  4. Yield each filing's pdf_url as a candidate

These typically score lower than direct salary PDFs (the URL is generic
"https://projects.propublica.org/nonprofits/.../{ein}.pdf"), so the scorer
relies on title + snippet boost. Worth running because the cost is two
JSON hits per district.
"""
from __future__ import annotations

import logging
import re
import time
from typing import Optional

import requests

logger = logging.getLogger("artemis")


_HEADERS = {
    "User-Agent": "Artemis/1.0 (OneBoard K12 — research)",
    "Accept": "application/json",
}

_API_BASE = "https://projects.propublica.org/nonprofits/api/v2"
_REQUEST_TIMEOUT_S = 20

# Per-API-call delay — be polite, ProPublica is generous but free.
_BETWEEN_CALLS_S = 0.5

# Cap filings we expand per association — the most recent 5 cover ~5 years.
_MAX_FILINGS_PER_EA = 5


def _district_search_stem(district: str) -> str:
    """Reduce a district name to its distinctive prefix for ProPublica search.

    'Denver Public Schools' → 'denver education association'
    'Cherry Creek Schools'  → 'cherry creek education association'
    'Adams 12 Five Star'    → 'adams 12 education association'

    Returns empty string if the input is empty or yields no useful stem.
    """
    if not district:
        return ""
    stop = {
        "public", "schools", "school", "district", "sd", "co", "colorado",
        "the", "of", "and", "&", "five", "star",
    }
    raw = re.split(r"[\s\-_/]+", district.lower().strip())
    distinctive = [t for t in raw if t and t not in stop]
    if not distinctive:
        return ""
    return f"{' '.join(distinctive)} education association"


def _search_propublica(query: str, session: requests.Session) -> list[dict]:
    """Hit /search.json?q={query}&state[id]=CO. Returns organizations[]
    or [] on any failure."""
    if not query:
        return []
    try:
        resp = session.get(
            f"{_API_BASE}/search.json",
            params={"q": query, "state[id]": "CO"},
            headers=_HEADERS,
            timeout=_REQUEST_TIMEOUT_S,
        )
    except Exception as exc:
        logger.debug("propublica_990: search failed: %s", exc)
        return []
    if resp.status_code != 200:
        logger.debug("propublica_990: search returned %d", resp.status_code)
        return []
    try:
        data = resp.json() or {}
    except Exception:
        return []
    return data.get("organizations") or []


def _fetch_org_filings(ein: int | str, session: requests.Session) -> list[dict]:
    """Hit /organizations/{ein}.json. Returns filings_with_data[]."""
    try:
        resp = session.get(
            f"{_API_BASE}/organizations/{ein}.json",
            headers=_HEADERS,
            timeout=_REQUEST_TIMEOUT_S,
        )
    except Exception as exc:
        logger.debug("propublica_990: org fetch %s failed: %s", ein, exc)
        return []
    if resp.status_code != 200:
        return []
    try:
        data = resp.json() or {}
    except Exception:
        return []
    return data.get("filings_with_data") or []


def _is_likely_teacher_assoc(org: dict) -> bool:
    """Heuristic: filter ProPublica search results to organizations that
    look like a teachers' association — not the school district itself or
    an unrelated CO nonprofit that happened to match the keyword."""
    name = (org.get("name") or "").lower()
    if not name:
        return False
    # Has 'education association' or 'teachers association' or one of the
    # common CO union acronyms in the name
    keywords = (
        "education association",
        "teachers association",
        "teachers' association",
        "classroom teachers",
        "federation of teachers",
    )
    if any(k in name for k in keywords):
        return True
    return False


def discover(
    district: str,
    session: Optional[requests.Session] = None,
) -> list[dict]:
    """Return ProPublica 990-PDF candidates for `district`.

    Searches Nonprofit Explorer for the local teachers' association,
    picks plausible matches, fetches recent filings, and yields each
    filing's PDF URL as a candidate.
    """
    if not district:
        return []

    stem = _district_search_stem(district)
    if not stem:
        return []

    if session is None:
        session = requests.Session()

    orgs = _search_propublica(stem, session)
    time.sleep(_BETWEEN_CALLS_S)
    if not orgs:
        return []

    matched = [o for o in orgs if _is_likely_teacher_assoc(o)][:3]
    if not matched:
        logger.info(
            "[%s] propublica_990: %d ProPublica hits but none look like "
            "a teachers' association — skipping",
            district, len(orgs),
        )
        return []

    raw: list[dict] = []
    for org in matched:
        ein = org.get("ein")
        if not ein:
            continue
        filings = _fetch_org_filings(ein, session)
        time.sleep(_BETWEEN_CALLS_S)
        for f in filings[:_MAX_FILINGS_PER_EA]:
            pdf_url = f.get("pdf_url") or ""
            if not pdf_url:
                continue
            tax_year = f.get("tax_prd_yr") or f.get("tax_period") or ""
            raw.append({
                "url":     pdf_url,
                "title":   f"{org.get('name','')} Form 990 ({tax_year})",
                "snippet": f"ProPublica Nonprofit Explorer · EIN {ein} · "
                           f"tax year {tax_year}",
                "source":  "propublica_990",
                "year":    str(tax_year)[:4] if tax_year else "",
            })

    if not raw:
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
    logger.info(
        "[%s] propublica_990: %d 990 PDF(s) across %d association(s)",
        district, len(raw), len(matched),
    )
    return raw
