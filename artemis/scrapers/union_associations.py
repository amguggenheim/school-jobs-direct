"""Artemis — Education Association (union site) scraper.

Many Colorado district contracts and salary schedules are published on the
local teachers' union website months before they appear on the district's
own page. The unions own copies of the negotiated agreements, sometimes
back to 2010+. Patterns codified from manual gap-fill sessions:

  auroraea.org           → Aurora Public Schools (AEA)
  denverteachers.org     → Denver Public Schools (DCTA)
  poudreea.org           → Poudre School District (PEA)
  cseateacher.org        → Colorado Springs District 11 (CSEA)
  eaglecountyea.com      → Eagle County Schools RE-50J (ECEA)
  jcea-jc.org            → Jefferson County (JCEA)
  bvea.org               → Boulder Valley (BVEA)
  cheaonline.org         → Cherry Creek (CCEA)

Most are WordPress sites that store PDFs under /wp-content/uploads/YYYY/MM/.
The reliable harvest pattern is to crawl a handful of likely content pages
(homepage, /contracts, /agreements, /resources) and extract PDF links from
the HTML. WP `autoindex` is rarely on, so directly listing /wp-content/
doesn't usually work.

Adding a new union: append to `_UNION_REGISTRY`. The values are looked up
case-insensitively and partial-substring; "Aurora" and "Aurora Public
Schools" both resolve to AEA.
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
    "Accept-Language": "en-US,en;q=0.9",
}


# District canonical-name → list of union association seed URLs.
# Lookups are case-insensitive substring matches against the district name
# the caller passes, so callers don't need to know the exact registry key.
_UNION_REGISTRY: dict[str, list[str]] = {
    "Aurora Public Schools":            ["https://auroraea.org/"],
    "Denver Public Schools":            ["https://denverteachers.org/"],
    "Poudre School District":           ["https://poudreea.org/"],
    "Colorado Springs District 11":     ["https://cseateacher.org/"],
    "Eagle County Schools RE-50J":      ["https://eaglecountyea.com/"],
    "Jefferson County Public Schools":  ["https://jcea-jc.org/"],
    "Boulder Valley SD":                ["https://bvea.org/"],
    "Cherry Creek Schools":             ["https://cheaonline.org/"],
}


# Pages to fetch per seed URL. Most union WP sites file their CBA/salary
# PDFs under one of these conventional slugs; we try them all and harvest
# the union of unique PDF URLs found across responses.
_PAGES_TO_TRY: list[str] = [
    "",                          # homepage
    "contracts/",
    "contract/",
    "agreements/",
    "negotiated-agreement/",
    "negotiated-agreements/",
    "master-agreement/",
    "salary/",
    "salary-schedule/",
    "salary-schedules/",
    "resources/",
    "documents/",
    "members/",
]


_REQUEST_TIMEOUT_S = 15
_BETWEEN_PAGE_DELAY_S = 0.5
_MAX_CANDIDATES_PER_DISTRICT = 25


def _resolve_seeds(district: str) -> list[str]:
    """Look up `district` in the registry. Case-insensitive substring match.

    Returns [] if no match. `Aurora Public Schools`, `aurora public schools`,
    and `Aurora` all resolve to AEA via the substring match.
    """
    if not district:
        return []
    target = district.lower().strip()
    # Exact (case-insensitive) wins
    for key, urls in _UNION_REGISTRY.items():
        if key.lower() == target:
            return list(urls)
    # Substring fallback — first match in iteration order
    for key, urls in _UNION_REGISTRY.items():
        if target in key.lower() or key.lower() in target:
            return list(urls)
    return []


def _fetch_html(url: str, session: requests.Session) -> Optional[str]:
    """GET `url` and return its HTML body, or None on any failure.

    Returns None silently for 404s — most _PAGES_TO_TRY paths don't exist
    on a given site, that's expected and not worth a warning per page.
    """
    try:
        resp = session.get(url, headers=_HEADERS, timeout=_REQUEST_TIMEOUT_S)
    except Exception as exc:
        logger.debug("union_associations: %s fetch failed: %s", url, exc)
        return None
    if resp.status_code == 404:
        return None
    if resp.status_code != 200:
        logger.debug(
            "union_associations: %s returned %d", url, resp.status_code,
        )
        return None
    ct = (resp.headers.get("Content-Type") or "").lower()
    if "html" not in ct:
        return None
    return resp.text


def _extract_pdf_links(html: str, base_url: str) -> list[tuple[str, str]]:
    """Pull every `<a href="*.pdf">` link out of `html`.

    Returns list of (absolute_url, link_text) tuples. Relative URLs are
    resolved against `base_url`. Duplicates are NOT collapsed here — the
    caller dedupes across multiple pages.
    """
    soup = BeautifulSoup(html, "html.parser")
    out: list[tuple[str, str]] = []
    for a in soup.find_all("a", href=True):
        href = (a.get("href") or "").strip()
        if not href:
            continue
        # We accept anything that ends in .pdf (with or without query string)
        # OR contains "/wp-content/uploads/" anywhere — some WP themes link
        # to a viewer page that 302s to the file.
        href_lower = href.lower().split("?", 1)[0]
        if not (href_lower.endswith(".pdf") or "/wp-content/uploads/" in href_lower):
            continue
        absolute = urllib.parse.urljoin(base_url, href)
        text = (a.get_text(" ", strip=True) or "")[:200]
        out.append((absolute, text))
    return out


def discover(district: str, session: Optional[requests.Session] = None) -> list[dict]:
    """Return scored union-site PDF candidates for `district`.

    Looks the district up in the registry, fetches a curated set of likely
    content pages on the matching union site(s), extracts every PDF link,
    runs them through the unified scorer, and returns ranked candidates.

    No downloads — discovery only. The orchestrator's Phase 3 download
    pipeline does the actual file fetch.

    Returns [] if the district has no registry entry, all sites are
    unreachable, or no PDFs are linked.
    """
    seeds = _resolve_seeds(district)
    if not seeds:
        logger.debug("[%s] no union association entry — skipping", district)
        return []

    if session is None:
        session = requests.Session()

    seen_urls: set[str] = set()
    raw: list[dict] = []

    for seed in seeds:
        # Normalize trailing slash so urljoin behaves
        base = seed if seed.endswith("/") else seed + "/"
        for page in _PAGES_TO_TRY:
            page_url = urllib.parse.urljoin(base, page) if page else base
            html = _fetch_html(page_url, session)
            time.sleep(_BETWEEN_PAGE_DELAY_S)
            if not html:
                continue
            for url, text in _extract_pdf_links(html, page_url):
                if url in seen_urls:
                    continue
                seen_urls.add(url)
                filename = urllib.parse.unquote(url.rstrip("/").split("/")[-1])
                raw.append({
                    "url":      url,
                    "title":    text or filename,
                    "filename": filename,
                    "snippet":  f"From {urllib.parse.urlparse(seed).netloc}",
                    "source":   "union_associations",
                    "year":     "",
                })

    if not raw:
        logger.info("[%s] union_associations: 0 PDF links across %d seed(s)",
                    district, len(seeds))
        return []

    # Late import to avoid circular dependencies at module import time
    from artemis.utils.scorer import score as _score

    for c in raw:
        c["score"] = _score(
            url=c["url"],
            title=c["title"],
            snippet=c["snippet"],
            year=c["year"],
        )

    # Sort by score DESC, dedupe was already done above
    raw.sort(key=lambda c: c["score"], reverse=True)
    out = raw[:_MAX_CANDIDATES_PER_DISTRICT]
    logger.info(
        "[%s] union_associations: %d candidates (best score: %d)",
        district, len(out), out[0]["score"] if out else 0,
    )
    return out
