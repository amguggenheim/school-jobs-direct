"""Artemis — NCTQ Teacher Contract Database scraper.

The National Council on Teacher Quality (NCTQ) maintains a database of
teacher contracts, salary schedules, and evaluation materials for ~145
large US districts:
  https://teacherquality.nctq.org/contract-database

Colorado districts in the database:
  - Denver Public Schools
  - Jeffco Public Schools
  - Aurora Public Schools
  - Cherry Creek School District  (CSV: "Cherry Creek Schools")
  - Douglas County School District (CSV: "Douglas County SD")

Navigation flow:
  1. Map district name to NCTQ URL slug
  2. GET /contract-database/district/{slug}
  3. Collect all /dmsView/{doc-id} links (these serve PDFs directly)
  4. Return as candidates for the unified scorer pipeline

No auth required. Documents are public PDFs served inline.
"""
from __future__ import annotations

import logging
import re
import time
import urllib.parse
from typing import Optional

import requests
from bs4 import BeautifulSoup

from artemis.config import DIRECT_DELAY_S, MIN_DOWNLOAD_SCORE, VAULT_ROOT
from artemis.utils import safe_slug, scorer
from artemis.utils.downloader import download_pdf
from artemis.utils.manifest import Manifest
from artemis.utils.logger import log_error

logger = logging.getLogger("artemis")

_BASE = "https://teacherquality.nctq.org"

# NCTQ pages link to every document for a district — evaluation training decks,
# health insurance rate sheets, HR newsletters, etc.  Pre-filter by title/URL
# to avoid wasting download budget on irrelevant documents.
_NCTQ_JUNK_PATTERNS = re.compile(
    r"(?i)(?:"
    r"evaluation.{0,20}training|"
    r"evaluation.{0,10}at.{0,5}glance|"
    r"training.{0,10}deck|"
    r"training.{0,10}for.{0,10}educator|"
    r"health.{0,10}(?:insurance|premium|rate)|"
    r"rubric.{0,5}calculator|"
    r"induction|"
    r"HR.{0,5}News|"
    r"newsletter|"
    r"SMES|"  # State Model Evaluation System
    r"systems?\s*change\s*overview|"
    r"users?.{0,5}guide"
    r")"
)

_NCTQ_KEEP_PATTERNS = re.compile(
    r"(?i)(?:"
    r"salary|schedule|agreement|contract|bargaining|CBA|"
    r"compensation|pay|wage|stipend|master|negotiated|rate"
    r")"
)

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
}

# Map CSV district names → NCTQ URL slugs
# NCTQ uses their own naming convention which doesn't always match our CSV.
_DISTRICT_SLUG_MAP: dict[str, str] = {
    "denver public schools":       "Denver-Public-Schools",
    "jeffco public schools":       "Jeffco-Public-Schools",
    "aurora public schools":       "Aurora-Public-Schools",
    "cherry creek schools":        "Cherry-Creek-School-District",
    "douglas county sd":           "Douglas-County-School-District",
}


def _get_nctq_slug(district: str) -> str:
    """Map a district name to its NCTQ URL slug, or return empty."""
    return _DISTRICT_SLUG_MAP.get(district.lower().strip(), "")


def _fetch(url: str, session: requests.Session) -> Optional[str]:
    try:
        r = session.get(url, headers=_HEADERS, timeout=15)
        r.raise_for_status()
        return r.text
    except Exception:
        return None


def _extract_doc_links(html: str) -> list[dict]:
    """Parse district page for /dmsView/ document links.

    Returns [{url, title}] where url is the full /dmsView/ URL.
    NCTQ doc links are typically icon buttons with no link text — the document
    title lives in the parent row.  Walk up the DOM to find it.
    """
    soup = BeautifulSoup(html, "html.parser")
    found: list[dict] = []
    seen: set[str] = set()

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if "/dmsView/" not in href:
            continue
        abs_url = urllib.parse.urljoin(_BASE, href)
        if abs_url in seen:
            continue
        seen.add(abs_url)

        # Try the link text first; fall back to parent row text
        title = a.get_text(strip=True)
        if not title:
            # Walk up looking for a <tr> or meaningful container
            for parent in a.parents:
                if parent.name in ("tr", "li", "div", "td"):
                    row_text = parent.get_text(" ", strip=True)
                    # Strip boilerplate button labels
                    row_text = re.sub(r"\b(view|download|pdf|open)\b", "", row_text, flags=re.I).strip()
                    if row_text:
                        title = row_text[:120]
                        break

        found.append({"url": abs_url, "title": title})

    return found


# ---------------------------------------------------------------------------
# Discovery — returns candidates without downloading
# ---------------------------------------------------------------------------

def discover(
    district: str,
    session: Optional[requests.Session] = None,
) -> list[dict]:
    """Collect salary/CBA document candidates from NCTQ.

    Returns [{url, title, snippet, source, year, filename}] for the unified pipeline.
    Only works for districts in _DISTRICT_SLUG_MAP.
    """
    slug = _get_nctq_slug(district)
    if not slug:
        return []

    if session is None:
        session = requests.Session()

    page_url = f"{_BASE}/contract-database/district/{slug}"
    logger.info("[%s] NCTQ discover: %s", district, page_url)

    html = _fetch(page_url, session)
    if not html:
        logger.warning("[%s] NCTQ discover: could not fetch district page", district)
        return []

    doc_links = _extract_doc_links(html)
    logger.info("[%s] NCTQ discover: %d document links found", district, len(doc_links))

    candidates = []
    for doc in doc_links:
        url = doc["url"]
        title = doc["title"]
        combined = f"{title} {url}"
        # Pre-filter: skip NCTQ documents that are clearly not salary/CBA
        if _NCTQ_JUNK_PATTERNS.search(combined) and not _NCTQ_KEEP_PATTERNS.search(combined):
            logger.debug("[%s] NCTQ pre-filter: skipping %s", district, (title or url)[:60])
            continue
        # Extract year from URL or title
        year_m = re.search(r"\b(20(?:1[5-9]|2[0-9]))\b", url + " " + title)
        year_str = year_m.group(1) if year_m else ""
        # Also check for school year patterns like 24-25
        if not year_str:
            sy_m = re.search(r"\b(2[0-9])[-_](2[0-9])\b", url + " " + title)
            if sy_m:
                year_str = f"20{sy_m.group(1)}"
        # Filename from the URL doc-id
        path = urllib.parse.urlparse(url).path
        filename = path.split("/")[-1] if path else ""
        candidates.append({
            "url": url,
            "title": title,
            "snippet": f"NCTQ Teacher Contract Database — {district}",
            "source": "nctq",
            "year": year_str,
            "filename": filename,
        })

    return candidates


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def run(district: str, manifest: Manifest) -> dict:
    """Run NCTQ scraper for one district. Returns {downloaded, errors, best_score}."""
    slug = _get_nctq_slug(district)
    if not slug:
        return {"downloaded": 0, "errors": 0, "best_score": 0}

    counts = {"downloaded": 0, "errors": 0, "best_score": 0}
    best_score = 0
    dest_dir = VAULT_ROOT / safe_slug(district) / "nctq"
    session = requests.Session()

    candidates = discover(district, session)

    for cand in candidates:
        url = cand["url"]
        s = scorer.score(
            url,
            filename=cand.get("filename", ""),
            title=cand.get("title", ""),
            snippet=cand.get("snippet", ""),
            district=district,
            year=cand.get("year", ""),
        )
        if s < MIN_DOWNLOAD_SCORE:
            logger.info("[%s] [DISCARDED_NOISE] NCTQ score=%d (<%d): %s",
                        district, s, MIN_DOWNLOAD_SCORE,
                        (cand.get("title") or url)[:80])
            continue

        best_score = max(best_score, s)
        logger.info("[%s] [NCTQ_FOUND] score=%d  %s",
                    district, s, (cand.get("title") or url)[:80])
        try:
            ok = download_pdf(
                url=url,
                district=district,
                source="nctq",
                dest_dir=dest_dir,
                manifest=manifest,
                date_str=cand.get("year", "unknown"),
                session=session,
            )
            if ok:
                counts["downloaded"] += 1
        except Exception as exc:
            log_error(logger, district, "nctq", url, str(exc))
            counts["errors"] += 1

        time.sleep(DIRECT_DELAY_S)

    counts["best_score"] = best_score
    logger.info("[%s] NCTQ: %d downloaded, %d errors (best_score=%d)",
                district, counts["downloaded"], counts["errors"], best_score)
    return counts
