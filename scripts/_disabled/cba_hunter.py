#!/usr/bin/env python3
"""
OneBoard CBA Hunter — Colorado K-12 deep intelligence system.

Finds 5 years of CBAs and salary schedules for every Colorado school district
using multiple specialized source crawlers.

Sources (independent, deduplicated at the end):
  search       — DDG + Bing filetype:pdf queries by district name
  district     — HR/employment/policy pages on the district's own website
  boarddocs    — go.boarddocs.com portals (best for 3-5 years of history)
  union        — local CEA/NEA affiliate websites
  wayback-cdx  — Wayback Machine CDX index of direct PDF URLs
  wayback-deep — Crawl archived HR/salary pages for dead links (slow)
  cde          — Colorado Dept of Education (cde.state.co.us)
  docplatforms — Google Drive, Scribd, DocumentCloud, Issuu

AI validation (--ai-validate):
  After download, Gemini Flash checks page 1-3 of each PDF:
  - Is this actually for the right district?
  - What type (CBA vs salary schedule)?
  - What SCHOOL YEAR does it cover (e.g. 2024-2025)?
  - Is it a multi-year agreement (e.g. 2023-2026 covering 3 school years)?
  - Is it certified (teachers) or classified (support staff)?
  False positives move to _rejected/; year dirs corrected if needed.

Output:
  {output}/{district_slug}/
    _manifest.txt               ← coverage report + per-source breakdown
    2025-2026/cba_certified.pdf
    2024-2025/salary_schedule.pdf
    wayback_2022-2023/cba.pdf
    _rejected/false_positive.pdf

Usage:
  python scripts/cba_hunter.py --district "Cherry Creek" --years 5
  python scripts/cba_hunter.py --include-inactive --deep --years 5 --output ~/Desktop/CBAs
  python scripts/cba_hunter.py --source boarddocs,union --years 5
  python scripts/cba_hunter.py --ai-validate --district "DPS"
  python scripts/cba_hunter.py --cora-list --include-inactive --years 5
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sys
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any

import requests
from bs4 import BeautifulSoup
import yaml

# ── Path setup ────────────────────────────────────────────────────────────────
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("cba_hunter")

DATA_DIR = _PROJECT_ROOT / "data"
OUTPUT_DIR = DATA_DIR / "cbas"
REGISTRY_PATH = _PROJECT_ROOT / "config" / "district_registry.yaml"

# ── Source names ──────────────────────────────────────────────────────────────
ALL_SOURCES = ["search", "district", "boarddocs", "union",
               "wayback-cdx", "wayback-deep", "cde", "docplatforms"]
DEFAULT_SOURCES = {"search", "district", "wayback-cdx"}    # fast default
DEEP_SOURCES = set(ALL_SOURCES)                             # --deep

# ── CBA keywords ──────────────────────────────────────────────────────────────
CBA_KEYWORDS = [
    "collective bargaining", "negotiated agreement", "master agreement",
    "master contract", "salary schedule", "pay schedule", "compensation schedule",
    "teacher salary", "certified salary", "licensed salary", "classified salary",
    "wage schedule", "cba", "mou", "tentative agreement", "ratified agreement",
    "contract agreement", "employee agreement", "teacher contract", "certificated",
    "step and grade", "lane", "base salary",
]

SEARCH_QUERIES = [
    '"{district}" collective bargaining agreement filetype:pdf',
    '"{district}" salary schedule filetype:pdf',
    '"{district}" teacher salary schedule filetype:pdf',
    '"{district}" negotiated agreement filetype:pdf',
    '"{district}" master agreement filetype:pdf',
    '"{district}" CBA filetype:pdf',
    '"{district}" certified salary schedule filetype:pdf',
    '"{district}" compensation schedule filetype:pdf',
]

UNION_QUERIES = [
    '"{district}" education association agreement filetype:pdf',
    '"{district}" teacher union contract site:.org',
    '"{district}" CEA negotiated agreement filetype:pdf',
]

CDE_QUERIES = [
    'site:cde.state.co.us "{district}" salary',
    'site:cde.state.co.us "{district}" compensation',
]

DOC_PLATFORM_QUERIES = [
    '"{district}" salary schedule site:docs.google.com',
    '"{district}" salary schedule site:scribd.com',
    '"{district}" site:documentcloud.org',
    '"{district}" salary schedule site:issuu.com',
]

HR_PATHS = [
    "/hr", "/hr/", "/human-resources", "/human_resources",
    "/employment", "/staff", "/departments/hr", "/departments/human-resources",
    "/board", "/board-of-education", "/policies", "/documents",
    "/salary", "/compensation", "/careers", "/jobs",
]

HR_PAGE_KEYWORDS = [
    "human resources", "hr", "salary", "compensation", "employment", "careers",
    "staff", "agreement", "bargaining", "contract", "negotiat", "employee",
    "benefits", "cba", "documents", "board", "policies", "certified", "classified",
]

WAYBACK_DEEP_PATHS = [
    "*human-resources*", "*human_resources*", "*/hr/*", "*/salary*",
    "*/compensation*", "*/employment*", "*/staff-resources*",
    "*/bargaining*", "*/negotiated*", "*/contracts*", "*/agreements*",
]

# ── ATS domains (registry URLs on these → need real website lookup) ────────────
ATS_DOMAINS = {
    "oraclecloud.com", "myworkdayjobs.com", "applitrack.com",
    "generalasp.com", "schoolspring.com", "redroverk12.com",
    "tedk12.com", "erecruit.com", "phl.applitrack.com",
}

# ── Skip domains in searches ──────────────────────────────────────────────────
GENERAL_SKIP_DOMAINS = {
    "wikipedia.org", "linkedin.com", "indeed.com", "glassdoor.com",
    "niche.com", "greatschools.org", "facebook.com", "twitter.com",
    "ballotpedia.org", "salary.com", "ziprecruiter.com",
}
UNION_SKIP_DOMAINS = GENERAL_SKIP_DOMAINS | {"nea.org", "cea.org"}  # national, not local

# ── Request headers ───────────────────────────────────────────────────────────
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
}
DDG_HEADERS = {**HEADERS,
               "Accept": "text/html,application/xhtml+xml",
               "Content-Type": "application/x-www-form-urlencoded"}
BING_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "en-US,en;q=0.9",
}

# ── Rate limiting ─────────────────────────────────────────────────────────────
REQUEST_DELAY    = 1.5   # school district servers
DDG_DELAY        = 3.0
BING_DELAY       = 2.5
BOARDDOCS_DELAY  = 2.0
WAYBACK_DELAY    = 1.0
UNION_DELAY      = 2.0
POLITE_FACTOR    = 2.0   # multiply all delays with --polite

# ── Limits ────────────────────────────────────────────────────────────────────
MAX_DEPTH              = 3
MAX_PAGES              = 60
MAX_SEARCH_RESULTS     = 10
MAX_BOARDDOCS_MEETINGS = 120
MAX_WAYBACK_DEEP_PAGES = 50
MIN_PDF_BYTES          = 10_000    # < 10 KB → broken/empty
MAX_PDF_BYTES          = 50_000_000  # > 50 MB → full board packet, skip

# ── URLs ──────────────────────────────────────────────────────────────────────
DDG_SEARCH_URL   = "https://html.duckduckgo.com/html/"
BING_SEARCH_URL  = "https://www.bing.com/search"
BOARDDOCS_BASE   = "https://go.boarddocs.com"
WAYBACK_CDX_URL  = "https://web.archive.org/cdx/search/cdx"
REQUEST_TIMEOUT  = 20

# ── Year regex ────────────────────────────────────────────────────────────────
# (?<!\d)/(?!\d) instead of \b — Python treats _ as word char so \b fails in _2024_
YEAR_RE = re.compile(r"(?<!\d)(20(?:1[5-9]|2[0-9]))(?!\d)")

# ── CDE district directory ─────────────────────────────────────────────────────
# Colorado has ~178 districts.
# This page lists every district + their real website URL (gold for the hunter):
CDE_DIRECTORY_URL = "https://www.cde.state.co.us/districtandboceswebsites"

# ── AI validation prompt ──────────────────────────────────────────────────────
VALIDATION_PROMPT = """\
Examine this document (pages 1-3) and reply with JSON only (no markdown):
{{
  "is_relevant": true,
  "doc_type": "cba",
  "school_year": "2024-2025",
  "year_range": null,
  "employee_group": "certified",
  "confidence": "high",
  "reason": "one sentence"
}}

Rules:
- is_relevant: true only if this is a CBA, salary schedule, MOU, or negotiated agreement
  for {district_name} in Colorado
- doc_type: "cba" | "salary_schedule" | "mou" | "other"
- school_year: the school year this document is effective for, in "YYYY-YYYY" format
  (e.g. "2024-2025" = August 2024 through June 2025). Use null if truly unclear.
- year_range: ONLY for multi-year master agreements (e.g. a 3-year CBA). Provide the full
  span as "YYYY-YYYY" calendar years (e.g. "2023-2026" for a deal covering school years
  2023-24, 2024-25, and 2025-26). Use null for single-year documents and salary schedules.
- employee_group: "certified" (teachers/licensed staff), "classified" (support staff /
  paraprofessionals / custodians), "both", or "unknown"
- confidence: "high" if district name and year both appear clearly; "low" otherwise
- reason: one sentence explaining your determination

If the district name in the document doesn't match {district_name}, set is_relevant=false.
"""


# ══════════════════════════════════════════════════════════════════════════════
# Core helpers
# ══════════════════════════════════════════════════════════════════════════════

def slugify(name: str) -> str:
    slug = re.sub(r"[^\w\s-]", "", name.lower())
    return re.sub(r"[\s_]+", "_", slug).strip("_")


def is_cba_related(text: str) -> bool:
    t = text.lower()
    return any(kw in t for kw in CBA_KEYWORDS)


def is_pdf_url(url: str) -> bool:
    p = urllib.parse.urlparse(url.lower())
    return p.path.endswith(".pdf") or "pdf" in p.query.lower()


def is_ats_url(url: str) -> bool:
    if not url:
        return True
    domain = urllib.parse.urlparse(url).netloc.lower()
    return any(ats in domain for ats in ATS_DOMAINS)


def normalize_url(base: str, href: str) -> str | None:
    try:
        resolved = urllib.parse.urljoin(base, href)
        if resolved.startswith(("http://", "https://")):
            return resolved.split("#")[0]
    except Exception:
        pass
    return None


# ── Filename / year helpers ───────────────────────────────────────────────────

def extract_year_from_url(url: str) -> str | None:
    """Extract a 4-digit year (2015–2029) from a URL path/filename."""
    path = urllib.parse.unquote(urllib.parse.urlparse(url).path)
    filename = os.path.basename(path)
    for text in (filename, path):
        m = YEAR_RE.search(text)
        if m:
            return m.group(1)
    # Contracted school-year: 2526 → 2025, 2425 → 2024
    for text in (filename, path):
        m = re.search(r"(?<!\d)(2[0-9])([2-9][0-9])(?!\d)", text)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if b == a + 1:
                return f"20{a:02d}"
    return None


def normalize_filename(url: str, slug: str) -> str:
    """Clean, normalized filename — years stripped (they go in the dir name)."""
    path = urllib.parse.unquote(urllib.parse.urlparse(url).path)
    name = os.path.basename(path)
    if not name or not name.lower().endswith(".pdf"):
        name = f"{slug}_{hashlib.md5(url.encode()).hexdigest()[:8]}.pdf"
    stem = os.path.splitext(name)[0]
    stem = re.sub(r"[-_]?20(?:1[5-9]|2[0-9])(?:[-_]?(?:1[5-9]|2[0-9])(?:[0-9]{2})?)?[-_]?", "_", stem)
    stem = re.sub(r"[-_]?(2[0-9])([2-9][0-9])[-_]?",
                  lambda m: "_" if int(m.group(2)) == int(m.group(1)) + 1 else m.group(0), stem)
    stem = re.sub(r"[^\w]+", "_", stem).lower().strip("_")
    return f"{(stem or hashlib.md5(url.encode()).hexdigest()[:8])}.pdf"


def get_year_dir(entry: dict) -> str:
    """Year subdirectory name in school-year format: 2024-2025, wayback_2024-2025, or current."""
    source = entry.get("source", "")
    is_wayback = source.startswith("wayback")

    # Prefer the explicit 'year' field set by wayback sources (archive timestamp year)
    year = entry.get("year", "")
    # But always prefer URL-extracted year over archive timestamp year — it's more accurate
    url_year = extract_year_from_url(entry["url"])
    best_year = url_year or year

    if best_year:
        sy = to_school_year(best_year)
        return f"wayback_{sy}" if is_wayback else sy

    return "current"


def file_hash(path: Path) -> str:
    with open(path, "rb") as f:
        return hashlib.md5(f.read()).hexdigest()


def get_current_school_year_start() -> int:
    """Return the start year of the current school year.

    School year starts in August: month >= 8 → current calendar year is the start.
    """
    now = datetime.now()
    return now.year if now.month >= 8 else now.year - 1


def to_school_year(year: str | int) -> str:
    """Convert a school year start to "YYYY-YYYY" format: 2024 → '2024-2025'."""
    y = int(year)
    return f"{y}-{y + 1}"


def expand_year_range(year_range: str) -> list[str]:
    """Expand a multi-year CBA range to all school years it covers.

    '2023-2026' → ['2023-2024', '2024-2025', '2025-2026']
    A 3-year deal running 2023–2026 covers 3 school years (start years 2023, 2024, 2025).
    """
    m = re.match(r"(20\d{2})[-\u2013](20\d{2})", str(year_range))
    if not m:
        return []
    start, end = int(m.group(1)), int(m.group(2))
    if end <= start or end - start > 10:
        return []
    return [to_school_year(y) for y in range(start, end)]


# ══════════════════════════════════════════════════════════════════════════════
# Web search engines
# ══════════════════════════════════════════════════════════════════════════════

def search_duckduckgo(query: str, session: requests.Session,
                      max_results: int = 10, delay: float = DDG_DELAY) -> list[str]:
    """DDG HTML endpoint. Returns list of result URLs, empty on rate-limit after retries."""
    for attempt in range(3):
        try:
            resp = session.post(DDG_SEARCH_URL, data={"q": query},
                                headers=DDG_HEADERS, timeout=REQUEST_TIMEOUT)
            if resp.status_code in (202, 429):
                wait = 20 * (attempt + 1)
                print(f"    ⚠ DDG rate-limited ({resp.status_code}) — waiting {wait}s")
                time.sleep(wait)
                continue
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")
            urls = []
            for a in soup.select("a.result__a"):
                href = a.get("href", "")
                if href and href.startswith("http") and href not in urls:
                    urls.append(href)
                    if len(urls) >= max_results:
                        break
            if not urls and attempt < 2:
                time.sleep(10)
                continue
            return urls
        except Exception as exc:
            logger.warning("DDG error: %s", exc)
            time.sleep(5)
    return []


def search_bing(query: str, session: requests.Session,
                max_results: int = 10, delay: float = BING_DELAY) -> list[str]:
    """Bing HTML search. Parses li.b_algo results."""
    try:
        resp = session.get(BING_SEARCH_URL,
                           params={"q": query, "count": max_results + 2},
                           headers=BING_HEADERS, timeout=REQUEST_TIMEOUT)
        if resp.status_code in (429, 403):
            logger.warning("Bing rate-limited (%s)", resp.status_code)
            return []
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        urls = []
        for li in soup.select("li.b_algo"):
            a = li.select_one("h2 a[href]")
            if not a:
                continue
            href = a["href"]
            if "bing.com/ck/a" in href or not href.startswith("http"):
                cite = li.select_one("cite")
                if cite:
                    text = cite.get_text(strip=True)
                    href = text if text.startswith("http") else "https://" + text
            if href and href.startswith("http") and href not in urls:
                urls.append(href)
                if len(urls) >= max_results:
                    break
        return urls
    except Exception as exc:
        logger.warning("Bing error: %s", exc)
        return []


def search_web(query: str, session: requests.Session, max_results: int = 10,
               engine: str = "both", polite_delay: float = 0.0) -> tuple[list[str], str]:
    """Unified DDG + Bing. Returns (urls, engine_used). Bing auto-activates when DDG is empty."""
    extra = polite_delay
    if engine in ("ddg", "both"):
        urls = search_duckduckgo(query, session, max_results, DDG_DELAY + extra)
        if urls:
            time.sleep(DDG_DELAY + extra)
            return urls, "ddg"
        if engine == "ddg":
            time.sleep(DDG_DELAY + extra)
            return [], "ddg"
        print(f"    DDG empty — falling back to Bing")

    urls = search_bing(query, session, max_results, BING_DELAY + extra)
    time.sleep(BING_DELAY + extra)
    return urls, "bing"


# ══════════════════════════════════════════════════════════════════════════════
# District website resolution
# ══════════════════════════════════════════════════════════════════════════════

def find_district_website(district_name: str, session: requests.Session,
                           engine: str = "both", polite: float = 0.0) -> str | None:
    """Find the real district website (not an ATS job board) via web search."""
    for q in [f'"{district_name}" official website', f'{district_name} school district Colorado']:
        print(f"    Site lookup [{engine}]: {q[:70]}")
        urls, _ = search_web(q, session, max_results=5, engine=engine, polite_delay=polite)
        time.sleep(DDG_DELAY + polite)
        for url in urls:
            if is_ats_url(url):
                continue
            parsed = urllib.parse.urlparse(url)
            domain = parsed.netloc.lower()
            if any(skip in domain for skip in GENERAL_SKIP_DOMAINS):
                continue
            return f"{parsed.scheme}://{parsed.netloc}"
    return None


# ══════════════════════════════════════════════════════════════════════════════
# Source: Web search (DDG + Bing filetype:pdf)
# ══════════════════════════════════════════════════════════════════════════════

def source_search(district_name: str, session: requests.Session,
                  engine: str = "both", polite: float = 0.0) -> list[dict]:
    """Run all filetype:pdf queries through DDG/Bing."""
    found: list[str] = []
    last_engine = engine
    for tmpl in SEARCH_QUERIES:
        query = tmpl.format(district=district_name)
        urls, used = search_web(query, session, MAX_SEARCH_RESULTS,
                                engine=engine, polite_delay=polite)
        last_engine = used
        print(f"    [{used.upper()}] {query[:70]}")
        for url in urls:
            if url not in found:
                found.append(url)
        time.sleep(DDG_DELAY + polite if used == "ddg" else BING_DELAY + polite)

    entries = []
    for url in found:
        src = last_engine
        entries.append({"url": url, "context": url, "source": src})
    return entries


# ══════════════════════════════════════════════════════════════════════════════
# Source: District HR/employment site crawl
# ══════════════════════════════════════════════════════════════════════════════

def crawl_site(start_url: str, session: requests.Session,
               source_tag: str | None = None, polite: float = 0.0) -> list[dict]:
    """Crawl a website for CBA-related PDFs."""
    domain = urllib.parse.urlparse(start_url).netloc
    src = source_tag or f"district:{domain}"
    visited: set[str] = set()
    to_visit = [(start_url, 0)]
    found: list[dict] = []

    print(f"    Crawling {domain} (max {MAX_PAGES} pages, depth {MAX_DEPTH})")

    while to_visit and len(visited) < MAX_PAGES:
        current, depth = to_visit.pop(0)
        if current in visited:
            continue
        visited.add(current)
        try:
            r = session.get(current, headers=HEADERS, timeout=REQUEST_TIMEOUT)
            r.raise_for_status()
            time.sleep(REQUEST_DELAY + polite)
        except Exception:
            continue
        if "html" not in r.headers.get("Content-Type", "").lower():
            continue

        soup = BeautifulSoup(r.text, "html.parser")
        for link in soup.find_all("a", href=True):
            href = link["href"]
            resolved = normalize_url(current, href)
            if not resolved:
                continue
            link_text = link.get_text(strip=True)
            title = link.get("title", "")
            ctx = f"{link_text} {title} {href}"

            if is_pdf_url(resolved) and is_cba_related(ctx):
                if resolved not in [p["url"] for p in found]:
                    found.append({"url": resolved,
                                  "context": link_text or title or os.path.basename(href),
                                  "source": src})
                    print(f"      Found: {(link_text or href)[:80]}")

            elif depth < MAX_DEPTH:
                link_domain = urllib.parse.urlparse(resolved).netloc
                if link_domain == domain and resolved not in visited:
                    ctx_lower = ctx.lower()
                    if any(kw in ctx_lower for kw in HR_PAGE_KEYWORDS):
                        to_visit.insert(0, (resolved, depth + 1))
                    elif depth < MAX_DEPTH - 1:
                        to_visit.append((resolved, depth + 1))
    return found


def source_district(real_website: str, session: requests.Session,
                    extra_seeds: list[str] | None = None,
                    polite: float = 0.0) -> list[dict]:
    """Crawl district website, prioritizing HR/salary/policy paths."""
    domain = urllib.parse.urlparse(real_website).netloc
    seeds: list[str] = []

    # Prioritise known HR paths before doing a full crawl
    for path in HR_PATHS:
        url = f"https://{domain}{path}"
        seeds.append(url)
    seeds.append(real_website)  # root last (broadest)
    if extra_seeds:
        seeds.extend(extra_seeds[:5])

    found: list[dict] = []
    seen_urls: set[str] = set()
    seen_domains: set[str] = set()

    for seed in seeds[:8]:  # cap seeds to avoid excessive crawling
        seed_domain = urllib.parse.urlparse(seed).netloc
        if seed_domain in seen_domains:
            continue
        seen_domains.add(seed_domain)
        for entry in crawl_site(seed, session, polite=polite):
            if entry["url"] not in seen_urls:
                seen_urls.add(entry["url"])
                found.append(entry)
    return found


# ══════════════════════════════════════════════════════════════════════════════
# Source: BoardDocs
# ══════════════════════════════════════════════════════════════════════════════

def _crawl_boarddocs_portal(portal_base: str, session: requests.Session,
                             years_back: int, polite: float = 0.0) -> list[dict]:
    """Crawl a BoardDocs portal for CBA-related attachments.

    BoardDocs renders its public board agenda UI entirely in JavaScript, so
    requests + BeautifulSoup cannot scrape the visible HTML.  Instead we call
    the two internal JSON endpoints that the JS frontend itself uses:
      BD-GetPublicMtgs?open       — list of all public meetings
      BD-GetPublicAgendaItems?open — agenda items for one meeting (POST, meeting id)
    These endpoints return plain JSON and work without a browser.
    """
    found: list[dict] = []
    cutoff = datetime.now().year - max(years_back, 1)

    # Try JSON API first
    try:
        r = session.get(f"{portal_base}/BD-GetPublicMtgs?open",
                        headers=HEADERS, timeout=REQUEST_TIMEOUT)
        r.raise_for_status()
        meetings = r.json()
        time.sleep(BOARDDOCS_DELAY + polite)
    except Exception as exc:
        logger.warning("BoardDocs meeting API failed (%s): %s", portal_base, exc)
        # Fallback: plain HTML crawl
        return crawl_site(portal_base, session, source_tag="boarddocs", polite=polite)

    if not isinstance(meetings, list):
        meetings = (meetings.get("data") or []) if isinstance(meetings, dict) else []

    recent = [m for m in meetings
              if isinstance(m, dict) and int(m.get("year", 0) or 0) >= cutoff]
    recent = recent[:MAX_BOARDDOCS_MEETINGS]
    print(f"      {len(recent)} BoardDocs meeting(s) in {cutoff}–{datetime.now().year}")

    for mtg in recent:
        mtg_id = mtg.get("unique_id") or mtg.get("id")
        if not mtg_id:
            continue
        try:
            r = session.post(f"{portal_base}/BD-GetPublicAgendaItems?open",
                             data={"current_meeting_id": mtg_id},
                             headers=HEADERS, timeout=REQUEST_TIMEOUT)
            r.raise_for_status()
            items = r.json()
            time.sleep(BOARDDOCS_DELAY + polite)
        except Exception:
            time.sleep(BOARDDOCS_DELAY + polite)
            continue

        if isinstance(items, dict):
            items = items.get("data") or []
        if not isinstance(items, list):
            continue

        for item in items:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or item.get("name") or "")
            if not is_cba_related(title):
                continue
            for key in ("files", "attachments", "documents"):
                for att in (item.get(key) or []):
                    if not isinstance(att, dict):
                        continue
                    att_name = str(att.get("name") or att.get("filename") or "")
                    unid = att.get("unid") or att.get("id")
                    if not unid:
                        continue
                    pdf_url = f"{portal_base}/files/{unid}/$file/{att_name}"
                    found.append({
                        "url": pdf_url,
                        "context": f"BoardDocs: {title[:60]} / {att_name}",
                        "source": "boarddocs",
                    })
                    print(f"      BoardDocs: {att_name[:60]}")
    return found


_BOARDDOCS_RE = re.compile(
    r"https?://go\.boarddocs\.com/([^/]+)/([^/]+)/Board\.nsf",
    re.IGNORECASE,
)


def source_boarddocs(district_name: str, session: requests.Session,
                     engine: str = "both", years_back: int = 1,
                     polite: float = 0.0) -> list[dict]:
    """Find and crawl a district's BoardDocs portal.

    We search for the district on go.boarddocs.com to discover their org code
    (the /state/orgcode/ path segment).  The org code is required to call the
    JSON API endpoints:
      /Board.nsf/BD-GetPublicMtgs?open
      /Board.nsf/BD-GetPublicAgendaItems?open

    Two search queries are tried so that either DDG or Bing can surface the
    correct portal URL even if the first engine rate-limits or returns noise.
    """
    portal_base: str | None = None
    queries = [
        f'"{district_name}" site:go.boarddocs.com',
        f'{district_name} Colorado boarddocs go.boarddocs.com/co',
    ]
    for q in queries:
        if portal_base:
            break
        print(f"    BoardDocs search: {q}")
        urls, _ = search_web(q, session, max_results=8, engine=engine,
                             polite_delay=polite)
        time.sleep(DDG_DELAY + polite)
        for url in urls:
            # re.search (not re.match) handles any URL prefix/tracker wrapping
            m = _BOARDDOCS_RE.search(url)
            if m:
                state_code = m.group(1)   # e.g. "co"
                org_code   = m.group(2)   # e.g. "ccsd"
                portal_base = (
                    f"https://go.boarddocs.com/{state_code}/{org_code}/Board.nsf"
                )
                print(f"    BoardDocs org code: {org_code} (state: {state_code})")
                break

    if not portal_base:
        print(f"    BoardDocs: no portal found for {district_name}")
        return []

    print(f"    BoardDocs portal: {portal_base}")
    return _crawl_boarddocs_portal(portal_base, session, years_back, polite)


# ══════════════════════════════════════════════════════════════════════════════
# Source: Union websites
# ══════════════════════════════════════════════════════════════════════════════

def source_union(district_name: str, session: requests.Session,
                 engine: str = "both", polite: float = 0.0) -> list[dict]:
    """Find local CEA/NEA affiliate websites and crawl them."""
    raw_urls: list[str] = []
    for tmpl in UNION_QUERIES:
        q = tmpl.format(district=district_name)
        print(f"    Union [{engine}]: {q[:70]}")
        urls, _ = search_web(q, session, MAX_SEARCH_RESULTS, engine=engine, polite_delay=polite)
        raw_urls.extend(u for u in urls if u not in raw_urls)
        time.sleep(UNION_DELAY + polite)

    entries: list[dict] = []
    crawl_seeds: list[str] = []
    seen_domains: set[str] = set()

    for url in raw_urls:
        parsed = urllib.parse.urlparse(url)
        domain = parsed.netloc.lower()
        if is_ats_url(url) or any(s in domain for s in UNION_SKIP_DOMAINS):
            continue
        if is_pdf_url(url) and is_cba_related(url):
            entries.append({"url": url, "context": url, "source": f"union:{domain}"})
        elif domain not in seen_domains:
            seen_domains.add(domain)
            crawl_seeds.append(url)

    for seed in crawl_seeds[:3]:
        domain = urllib.parse.urlparse(seed).netloc
        print(f"    Crawling union site: {domain}")
        entries.extend(crawl_site(seed, session,
                                   source_tag=f"union:{domain}", polite=polite))
    return entries


# ══════════════════════════════════════════════════════════════════════════════
# Source: Wayback Machine CDX (direct PDF URLs)
# ══════════════════════════════════════════════════════════════════════════════

def source_wayback_cdx(district_url: str, years_back: int,
                        session: requests.Session) -> list[dict]:
    """Wayback CDX API — find archived PDFs directly indexed by URL."""
    domain = urllib.parse.urlparse(district_url).netloc
    if not domain:
        return []
    current_year = datetime.now().year
    start_year = current_year - years_back
    print(f"    Wayback CDX: {domain} ({start_year}–{current_year})")

    params = {
        "url": f"{domain}/*", "output": "json",
        "fl": "original,timestamp,statuscode",
        "filter": "mimetype:application/pdf",
        "from": f"{start_year}0101", "to": f"{current_year}1231",
        "collapse": "original", "limit": "300",
    }
    try:
        r = session.get(WAYBACK_CDX_URL, params=params, timeout=30, headers=HEADERS)
        r.raise_for_status()
        rows = r.json()
        time.sleep(WAYBACK_DELAY)
    except Exception as exc:
        logger.warning("Wayback CDX failed (%s): %s", domain, exc)
        return []

    if not rows or len(rows) <= 1:
        print(f"    Wayback CDX: no PDFs in archive for {domain}")
        return []

    found: list[dict] = []
    seen: set[str] = set()
    for row in rows[1:]:
        if len(row) < 3:
            continue
        orig, ts, status = row[0], row[1], row[2]
        if status not in ("200", "-") or orig in seen:
            continue
        seen.add(orig)
        filename = os.path.basename(urllib.parse.urlparse(orig).path.lower())
        if not is_cba_related(filename) and not is_cba_related(orig):
            continue
        # Prefer year extracted from the original URL/filename (document year) over
        # the archive timestamp (which is just when Wayback captured the page).
        url_year = extract_year_from_url(orig)
        year = url_year if url_year else ts[:4]
        found.append({
            "url": f"https://web.archive.org/web/{ts}/{orig}",
            "original_url": orig,
            "context": f"{filename} (archived {year})",
            "source": f"wayback-cdx",
            "year": year,
        })
        print(f"      CDX {year}: {filename[:70]}")

    if not found:
        print(f"    Wayback CDX: no CBA PDFs found (checked {len(rows)-1} archived URLs)")
    return found


# ══════════════════════════════════════════════════════════════════════════════
# Source: Wayback Machine deep (crawl archived HTML for dead links)
# ══════════════════════════════════════════════════════════════════════════════

def source_wayback_deep(district_url: str, years_back: int,
                         session: requests.Session, polite: float = 0.0) -> list[dict]:
    """Find archived HR/salary HTML pages and parse them for PDF links."""
    domain = urllib.parse.urlparse(district_url).netloc
    if not domain:
        return []
    current_year = datetime.now().year
    start_year = current_year - years_back
    print(f"    Wayback deep: {domain} HTML pages ({start_year}–{current_year})")

    # Query CDX for HR-related HTML pages
    archived: list[tuple[str, str, str]] = []
    seen_per_year: dict[str, set] = {}

    for pattern in WAYBACK_DEEP_PATHS[:8]:
        params = {
            "url": f"{domain}/{pattern}", "output": "json",
            "fl": "original,timestamp,statuscode",
            "filter": ["mimetype:text/html", "statuscode:200"],
            "from": f"{start_year}0101", "to": f"{current_year}1231",
            "collapse": "timestamp:6", "limit": "40",
        }
        try:
            r = session.get(WAYBACK_CDX_URL, params=params, timeout=30, headers=HEADERS)
            r.raise_for_status()
            rows = r.json()
            time.sleep(WAYBACK_DELAY)
        except Exception:
            continue
        if not rows or len(rows) <= 1:
            continue
        for row in rows[1:]:
            if len(row) < 3:
                continue
            orig, ts, status = row[0], row[1], row[2]
            if status != "200":
                continue
            year = ts[:4]
            seen_per_year.setdefault(year, set())
            if orig not in seen_per_year[year]:
                seen_per_year[year].add(orig)
                archived.append((orig, ts, year))

    # Deduplicate: one per (orig_url, year)
    seen_keys: set[str] = set()
    deduped = []
    for orig, ts, year in archived:
        key = f"{year}:{orig}"
        if key not in seen_keys:
            seen_keys.add(key)
            deduped.append((orig, ts, year))

    if not deduped:
        print(f"    Wayback deep: no archived HR pages found")
        return []

    print(f"    Wayback deep: crawling {len(deduped)} archived page(s)")
    found: list[dict] = []
    seen_pdfs: set[str] = set()

    for orig_url, ts, year in deduped[:MAX_WAYBACK_DEEP_PAGES]:
        wayback_page = f"https://web.archive.org/web/{ts}/{orig_url}"
        try:
            r = session.get(wayback_page, headers=HEADERS, timeout=REQUEST_TIMEOUT)
            r.raise_for_status()
            time.sleep(REQUEST_DELAY + polite)
        except Exception:
            continue
        if "html" not in r.headers.get("Content-Type", "").lower():
            continue

        soup = BeautifulSoup(r.text, "html.parser")
        for a in soup.find_all("a", href=True):
            href = a["href"]
            # Strip Wayback rewrite prefix to get original URL
            orig_href = re.sub(r"https?://web\.archive\.org/web/\d+/", "", href)
            if not orig_href.startswith("http"):
                orig_href = urllib.parse.urljoin(orig_url, orig_href)
            link_text = a.get_text(strip=True)
            if is_pdf_url(orig_href) and is_cba_related(f"{link_text} {href}"):
                if orig_href not in seen_pdfs:
                    seen_pdfs.add(orig_href)
                    found.append({
                        "url": orig_href,
                        "context": f"{link_text} (archived {year} page)",
                        "source": "wayback-deep",
                        "year": year,
                        "wayback_fallback": f"https://web.archive.org/web/{ts}/{orig_href}",
                    })
                    print(f"      Deep [{year}]: {(link_text or os.path.basename(orig_href))[:60]}")

    if not found:
        print(f"    Wayback deep: no new PDFs found in archived pages")
    return found


# ══════════════════════════════════════════════════════════════════════════════
# Source: Colorado Dept of Education (CDE)
# ══════════════════════════════════════════════════════════════════════════════

def source_cde(district_name: str, session: requests.Session,
               engine: str = "both", polite: float = 0.0) -> list[dict]:
    """Search CDE (cde.state.co.us) for district salary/compensation documents."""
    found: list[dict] = []
    seen: set[str] = set()
    for tmpl in CDE_QUERIES:
        q = tmpl.format(district=district_name)
        print(f"    CDE [{engine}]: {q[:70]}")
        urls, _ = search_web(q, session, MAX_SEARCH_RESULTS, engine=engine, polite_delay=polite)
        for url in urls:
            if "cde.state.co.us" in url and url not in seen:
                seen.add(url)
                found.append({"url": url, "context": url, "source": "cde"})
        time.sleep(DDG_DELAY + polite)
    return found


# ══════════════════════════════════════════════════════════════════════════════
# Source: Document platforms (Drive, Scribd, DocumentCloud, Issuu)
# ══════════════════════════════════════════════════════════════════════════════

def source_docplatforms(district_name: str, session: requests.Session,
                         engine: str = "both", polite: float = 0.0) -> list[dict]:
    """Search Google Drive, Scribd, DocumentCloud, Issuu."""
    found: list[dict] = []
    seen: set[str] = set()
    for tmpl in DOC_PLATFORM_QUERIES:
        q = tmpl.format(district=district_name)
        print(f"    DocPlatforms [{engine}]: {q[:70]}")
        urls, _ = search_web(q, session, MAX_SEARCH_RESULTS, engine=engine, polite_delay=polite)
        for url in urls:
            if url not in seen and is_cba_related(url + " " + q):
                seen.add(url)
                domain = urllib.parse.urlparse(url).netloc
                found.append({
                    "url": url, "context": f"DocPlatform ({domain}): {url[:80]}",
                    "source": f"docplatform:{domain}",
                })
        time.sleep(DDG_DELAY + polite)
    if found:
        print(f"    DocPlatforms: {len(found)} link(s)")
    return found


# ══════════════════════════════════════════════════════════════════════════════
# AI validation
# ══════════════════════════════════════════════════════════════════════════════

def _extract_pdf_text(path: Path, max_pages: int = 3) -> str:
    """Extract text from first N pages of a PDF. Falls back to empty string."""
    try:
        import pypdf
        reader = pypdf.PdfReader(str(path))
        pages = reader.pages[:max_pages]
        return "\n".join(p.extract_text() or "" for p in pages)[:4000]
    except ImportError:
        pass
    try:
        import pdfplumber
        with pdfplumber.open(str(path)) as pdf:
            text = ""
            for page in pdf.pages[:max_pages]:
                text += (page.extract_text() or "") + "\n"
            return text[:4000]
    except ImportError:
        pass
    return ""


def validate_pdf_with_ai(path: Path, district_name: str) -> dict:
    """Use Gemini Flash to validate a downloaded PDF.

    Returns dict with keys: is_relevant, doc_type, school_year, year_range,
    employee_group, confidence, reason.
    Returns None-equivalent defaults on error.
    """
    default = {
        "is_relevant": True, "doc_type": "unknown",
        "school_year": None, "year_range": None,
        "employee_group": "unknown",
        "confidence": "low", "reason": "validation unavailable",
    }
    try:
        import google.generativeai as genai
        api_key = os.environ.get("GEMINI_API_KEY", "")
        if not api_key:
            logger.warning("GEMINI_API_KEY not set — skipping AI validation")
            return default

        genai.configure(api_key=api_key)
        model = genai.GenerativeModel("gemini-1.5-flash")

        text = _extract_pdf_text(path)
        if not text.strip():
            # Fall back to uploading the PDF file directly
            with open(path, "rb") as f:
                pdf_data = f.read()
            # Only validate if reasonable size
            if len(pdf_data) > 5_000_000:
                return {**default, "reason": "PDF too large for validation, skipped"}
            part = {"mime_type": "application/pdf", "data": pdf_data}
            prompt = VALIDATION_PROMPT.format(district_name=district_name)
            resp = model.generate_content([prompt, part])
        else:
            prompt = VALIDATION_PROMPT.format(district_name=district_name)
            resp = model.generate_content(f"{prompt}\n\nDocument text (first 3 pages):\n{text}")

        raw = resp.text.strip()
        # Strip markdown code fences if present
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.MULTILINE).strip()
        result = json.loads(raw)
        return {
            "is_relevant": bool(result.get("is_relevant", True)),
            "doc_type": str(result.get("doc_type", "unknown")),
            "school_year": result.get("school_year"),
            "year_range": result.get("year_range"),
            "employee_group": str(result.get("employee_group", "unknown")),
            "confidence": str(result.get("confidence", "low")),
            "reason": str(result.get("reason", "")),
        }
    except Exception as exc:
        logger.warning("AI validation failed for %s: %s", path.name, exc)
        return default


# ══════════════════════════════════════════════════════════════════════════════
# Download
# ══════════════════════════════════════════════════════════════════════════════

def download_pdf(url: str, dest: Path, session: requests.Session) -> bool:
    """Download and verify a PDF. Returns True on success."""
    try:
        r = session.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT, stream=True)
        r.raise_for_status()
        ct = r.headers.get("Content-Type", "").lower()
        # Accept if Content-Type says PDF, or URL ends with .pdf
        if "pdf" not in ct and not url.lower().split("?")[0].endswith(".pdf"):
            # Try anyway — some servers return wrong content-type
            pass
        with open(dest, "wb") as f:
            total = 0
            for chunk in r.iter_content(8192):
                f.write(chunk)
                total += len(chunk)
                if total > MAX_PDF_BYTES:
                    dest.unlink(missing_ok=True)
                    return False
        if dest.stat().st_size < MIN_PDF_BYTES:
            dest.unlink(missing_ok=True)
            return False
        with open(dest, "rb") as f:
            if f.read(5) != b"%PDF-":
                dest.unlink(missing_ok=True)
                return False
        return True
    except Exception:
        dest.unlink(missing_ok=True)
        return False


def download_all(
    pdf_entries: list[dict],
    district_dir: Path,
    slug: str,
    session: requests.Session,
    ai_validate: bool = False,
    district_name: str = "",
    polite: float = 0.0,
) -> tuple[list[str], set[str], list[dict]]:
    """Download PDFs into year subdirs. Returns (paths, downloaded_urls, validation_results)."""
    downloaded: list[str] = []
    downloaded_urls: set[str] = set()
    validations: list[dict] = []
    seen_hashes: set[str] = set()

    for existing in district_dir.rglob("*.pdf"):
        seen_hashes.add(file_hash(existing))

    rejected_dir = district_dir / "_rejected"
    print(f"    Downloading {len(pdf_entries)} candidate(s)...")

    for entry in pdf_entries:
        url = entry["url"]
        year_dir = district_dir / get_year_dir(entry)
        year_dir.mkdir(parents=True, exist_ok=True)
        filename = normalize_filename(url, slug)
        dest = year_dir / filename

        if dest.exists():
            print(f"      Skip (exists): {year_dir.name}/{filename}")
            downloaded.append(str(dest))
            downloaded_urls.add(url)
            continue

        print(f"      [{year_dir.name}] {filename[:52]}... ", end="", flush=True)
        ok = download_pdf(url, dest, session)

        # Try Wayback fallback for deep-crawled dead links
        if not ok and entry.get("wayback_fallback"):
            print(f"(dead, trying Wayback)... ", end="", flush=True)
            ok = download_pdf(entry["wayback_fallback"], dest, session)

        if not ok:
            print("FAIL")
            time.sleep(REQUEST_DELAY + polite)
            continue

        h = file_hash(dest)
        if h in seen_hashes:
            dest.unlink()
            print("(duplicate)")
            time.sleep(REQUEST_DELAY + polite)
            continue

        seen_hashes.add(h)
        kb = dest.stat().st_size / 1024

        # AI validation
        if ai_validate and district_name:
            val = validate_pdf_with_ai(dest, district_name)
            val["url"] = url
            val["filename"] = str(dest.relative_to(district_dir))
            validations.append(val)

            if not val["is_relevant"] and val["confidence"] == "high":
                # Move to _rejected
                rejected_dir.mkdir(exist_ok=True)
                rejected_path = rejected_dir / filename
                dest.rename(rejected_path)
                print(f"REJECTED ({val['reason'][:60]})")
                time.sleep(REQUEST_DELAY + polite)
                continue

            # Correct year dir based on validated school year
            if val.get("school_year") and val["confidence"] == "high":
                ai_year = str(val["school_year"])  # e.g. "2024-2025"
                current_dir_name = year_dir.name
                expected_dir = ("wayback_" + ai_year if "wayback" in current_dir_name
                                else ai_year)
                if expected_dir != current_dir_name:
                    correct_dir = district_dir / expected_dir
                    correct_dir.mkdir(parents=True, exist_ok=True)
                    dest.rename(correct_dir / filename)
                    dest = correct_dir / filename
                    print(f"OK ({kb:.0f} KB) [year corrected → {expected_dir}]")
                    downloaded.append(str(dest))
                    downloaded_urls.add(url)
                    time.sleep(REQUEST_DELAY + polite)
                    continue

        print(f"OK ({kb:.0f} KB)")
        downloaded.append(str(dest))
        downloaded_urls.add(url)
        time.sleep(REQUEST_DELAY + polite)

    return downloaded, downloaded_urls, validations


# ══════════════════════════════════════════════════════════════════════════════
# Coverage report
# ══════════════════════════════════════════════════════════════════════════════

def build_coverage_report(district_dir: Path, district_name: str,
                           years_back: int, validations: list[dict]) -> str:
    """Summarise CBA/salary coverage by SCHOOL YEAR.

    School year directories are named YYYY-YYYY (e.g. 2024-2025).
    Multi-year CBAs (found via AI validation) fill multiple school years.
    CBA and salary schedule are tracked separately; employee group noted when known.
    """
    sy_start = get_current_school_year_start()
    # Target school years from current back N years
    target_sys: list[str] = [to_school_year(sy_start - i) for i in range(years_back + 1)]

    # Coverage: school_year → {cba: [labels], salary: [labels], other: [labels]}
    coverage: dict[str, dict[str, list[str]]] = {
        sy: {"cba": [], "salary": [], "other": []} for sy in target_sys
    }

    def _bucket(doc_type: str) -> str:
        dt = doc_type.lower()
        if any(k in dt for k in ("cba", "agreement", "mou", "contract", "bargaining")):
            return "cba"
        if any(k in dt for k in ("salary", "compensation", "schedule", "wage", "pay")):
            return "salary"
        return "other"

    def _label(fname: str, employee_group: str = "") -> str:
        base = os.path.basename(fname)
        if employee_group and employee_group not in ("unknown", "both", ""):
            return f"{base} [{employee_group}]"
        return base

    # Phase 1: AI validation results are the most accurate source
    # Multi-year CBAs fill every school year in the range.
    validated_rels: set[str] = set()
    for v in validations:
        if not v.get("is_relevant"):
            continue
        fname = v.get("filename", "")
        doc_type = v.get("doc_type", "other")
        employee_group = v.get("employee_group", "unknown")
        year_range = v.get("year_range")
        school_year = v.get("school_year")

        if year_range:
            covered_sys = expand_year_range(year_range)
        elif school_year:
            covered_sys = [school_year]
        else:
            covered_sys = []

        bucket = _bucket(doc_type)
        label = _label(fname, employee_group)
        validated_rels.add(fname)

        for sy in covered_sys:
            if sy not in coverage:
                coverage[sy] = {"cba": [], "salary": [], "other": []}
            if label not in coverage[sy][bucket]:
                coverage[sy][bucket].append(label)

    # Phase 2: scan remaining downloaded files (no AI result available)
    for pdf in district_dir.rglob("*.pdf"):
        if "_rejected" in str(pdf):
            continue
        rel = str(pdf.relative_to(district_dir))
        if rel in validated_rels:
            continue
        dir_name = pdf.parent.name
        # Match school year dirs: "2024-2025" or "wayback_2024-2025"
        m_sy = re.match(r"(?:wayback_)?(20\d{2}-20\d{2})", dir_name)
        sy = m_sy.group(1) if m_sy else to_school_year(sy_start)
        if sy not in coverage:
            coverage[sy] = {"cba": [], "salary": [], "other": []}

        fname_lower = pdf.name.lower()
        if any(k in fname_lower for k in
               ("cba", "bargaining", "agreement", "contract", "negotiated", "mou")):
            bucket = "cba"
        elif any(k in fname_lower for k in
                 ("salary", "compensation", "schedule", "wage", "pay")):
            bucket = "salary"
        else:
            bucket = "other"

        if pdf.name not in coverage[sy][bucket]:
            coverage[sy][bucket].append(pdf.name)

    # Build report text
    lines = [f"\nCOVERAGE REPORT — {district_name}", "─" * 50]
    has_gap = False
    all_sys = sorted(set(list(coverage.keys()) + target_sys), reverse=True)
    for sy in all_sys:
        c = coverage.get(sy, {"cba": [], "salary": [], "other": []})
        in_target = sy in target_sys
        has_content = any(c[k] for k in c)
        if not in_target and not has_content:
            continue
        cba_mark = "✅" if c["cba"] else ("❌" if in_target else "  ")
        sal_mark = "✅" if c["salary"] else ("⚠️ " if in_target else "   ")
        if in_target and not c["cba"] and not c["salary"]:
            has_gap = True
        details = []
        if c["cba"]:
            details.append(f"CBA: {', '.join(c['cba'][:2])}")
        if c["salary"]:
            details.append(f"Salary: {', '.join(c['salary'][:2])}")
        if c["other"] and not c["cba"] and not c["salary"]:
            details.append(f"other: {', '.join(c['other'][:2])}")
        detail_str = "  —  " + "; ".join(details) if details else ""
        lines.append(f"  {sy}: {cba_mark} CBA  {sal_mark} Salary{detail_str}")

    if has_gap:
        lines.append("\n  ⚠️  Coverage gaps found — CORA request recommended")
    lines.append("")
    return "\n".join(lines)


def write_manifest(
    district_dir: Path,
    district_name: str,
    district_url: str | None,
    real_website: str | None,
    years_back: int,
    deep: bool,
    search_engine: str,
    ai_validate: bool,
    sources_used: set[str],
    all_entries: list[dict],
    downloaded: list[str],
    downloaded_urls: set[str],
    validations: list[dict],
) -> None:
    slug = slugify(district_name)
    coverage = build_coverage_report(district_dir, district_name, years_back, validations)

    manifest = district_dir / "_manifest.txt"
    with open(manifest, "w", encoding="utf-8") as f:
        f.write(f"District:      {district_name}\n")
        f.write(f"Website:       {real_website or 'N/A'}\n")
        f.write(f"Registry URL:  {district_url or 'N/A'}\n")
        f.write(f"Hunt date:     {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        f.write(f"Config:        years={years_back}  deep={deep}  engine={search_engine}"
                f"  ai_validate={ai_validate}\n")
        f.write(f"Sources run:   {', '.join(sorted(sources_used))}\n")
        subdirs = sorted(p.name for p in district_dir.iterdir() if p.is_dir())
        if subdirs:
            f.write(f"Year dirs:     {', '.join(subdirs)}\n")
        f.write(f"Found:         {len(all_entries)} PDF URL(s)\n")
        f.write(f"Downloaded:    {len(downloaded)} file(s)\n")

        f.write(coverage)

        # Phase breakdown
        by_source: dict[str, list] = {}
        for e in all_entries:
            by_source.setdefault(e.get("source", "unknown"), []).append(e)
        f.write("Phase breakdown:\n")
        for src, entries in sorted(by_source.items()):
            ok = sum(1 for e in entries if e["url"] in downloaded_urls)
            f.write(f"  {src:<32s}  {ok}/{len(entries)} downloaded\n")

        # AI validation summary
        if validations:
            f.write("\nAI validation:\n")
            for v in validations:
                mark = "✅" if v.get("is_relevant") else "❌"
                sy = v.get("school_year") or "?"
                yr_range = f" (multi-year: {v['year_range']})" if v.get("year_range") else ""
                eg = v.get("employee_group", "")
                eg_str = f" [{eg}]" if eg and eg not in ("unknown", "") else ""
                f.write(f"  {mark} [{v.get('doc_type','?')} {sy}{yr_range}{eg_str}]"
                        f" {v.get('filename','?')} — {v.get('reason','')[:80]}\n")

        # Full URL listing
        f.write("\n")
        for src, entries in sorted(by_source.items()):
            f.write(f"\n[{src}]\n")
            for e in entries:
                mark = "OK" if e["url"] in downloaded_urls else "--"
                yr = get_year_dir(e)
                fn = normalize_filename(e["url"], slug)
                f.write(f"  [{mark}] {yr}/{fn}\n")
                f.write(f"       {e['url']}\n")


# ══════════════════════════════════════════════════════════════════════════════
# Main orchestrator
# ══════════════════════════════════════════════════════════════════════════════

def hunt_district(
    district_name: str,
    district_url: str | None,
    output_dir: Path,
    session: requests.Session,
    sources: set[str] | None = None,
    search_engine: str = "both",
    years_back: int = 0,
    ai_validate: bool = False,
    polite: float = 0.0,
) -> list[str]:
    """Hunt for CBAs and salary schedules for one district. Returns list of downloaded paths."""
    if sources is None:
        sources = DEFAULT_SOURCES

    slug = slugify(district_name)
    district_dir = output_dir / slug
    district_dir.mkdir(parents=True, exist_ok=True)

    print(f"\n{'─'*60}")
    print(f"  {district_name}")
    if district_url:
        ats_flag = " [ATS — will find real site]" if is_ats_url(district_url) else ""
        print(f"  {district_url}{ats_flag}")
    active_src = sorted(sources & set(ALL_SOURCES))
    print(f"  Sources: {', '.join(active_src)}  |  engine: {search_engine}"
          + (f"  |  {years_back}yr Wayback" if years_back else "")
          + ("  |  AI ✓" if ai_validate else ""))
    print(f"{'─'*60}")

    all_entries: list[dict] = []
    seen_urls: set[str] = set()
    sources_run: set[str] = set()

    def _add(entries: list[dict], source_name: str) -> None:
        sources_run.add(source_name)
        for e in entries:
            if e["url"] not in seen_urls:
                seen_urls.add(e["url"])
                all_entries.append(e)

    # ── Resolve real district website ─────────────────────────────────────────
    if district_url and not is_ats_url(district_url):
        real_website: str | None = district_url
    elif "search" in sources or "district" in sources:
        print("  Finding district website...")
        real_website = find_district_website(district_name, session,
                                              engine=search_engine, polite=polite)
        if real_website:
            print(f"  Website: {real_website}")
        else:
            print("  Could not find district website — crawl phases skipped")
    else:
        real_website = None

    # ── Source: web search ────────────────────────────────────────────────────
    if "search" in sources:
        print("  ── Source: web search")
        _add(source_search(district_name, session, search_engine, polite), "search")

    # ── Source: district site crawl ───────────────────────────────────────────
    if "district" in sources and real_website:
        print("  ── Source: district site")
        # Seed with non-ATS page results from web search
        extra = [e["url"] for e in all_entries
                 if not is_pdf_url(e["url"]) and not is_ats_url(e["url"])]
        _add(source_district(real_website, session, extra_seeds=extra[:5], polite=polite),
             "district")
    elif "district" in sources:
        print("  ── Source: district site — skipped (no website found)")

    # ── Source: BoardDocs ─────────────────────────────────────────────────────
    if "boarddocs" in sources:
        print("  ── Source: BoardDocs")
        _add(source_boarddocs(district_name, session, search_engine,
                               max(years_back, 1), polite), "boarddocs")
    else:
        print("  ── Source: BoardDocs — skipped (add to --source)")

    # ── Source: union websites ────────────────────────────────────────────────
    if "union" in sources:
        print("  ── Source: Union sites")
        _add(source_union(district_name, session, search_engine, polite), "union")
    else:
        print("  ── Source: Union sites — skipped (add to --source)")

    # ── Source: Wayback CDX ───────────────────────────────────────────────────
    wayback_url = real_website or district_url
    if "wayback-cdx" in sources and years_back > 0 and wayback_url:
        print(f"  ── Source: Wayback CDX ({years_back}yr)")
        _add(source_wayback_cdx(wayback_url, years_back, session), "wayback-cdx")
    elif "wayback-cdx" in sources and years_back == 0:
        print("  ── Source: Wayback CDX — skipped (add --years N)")
    else:
        print("  ── Source: Wayback CDX — skipped")

    # ── Source: Wayback deep ──────────────────────────────────────────────────
    if "wayback-deep" in sources and years_back > 0 and wayback_url:
        print(f"  ── Source: Wayback deep ({years_back}yr)")
        _add(source_wayback_deep(wayback_url, years_back, session, polite), "wayback-deep")
    elif "wayback-deep" in sources:
        print("  ── Source: Wayback deep — skipped (need --years N and district URL)")
    else:
        print("  ── Source: Wayback deep — skipped (add to --source)")

    # ── Source: CDE ───────────────────────────────────────────────────────────
    if "cde" in sources:
        print("  ── Source: CDE (cde.state.co.us)")
        _add(source_cde(district_name, session, search_engine, polite), "cde")
    else:
        print("  ── Source: CDE — skipped (add to --source)")

    # ── Source: document platforms ────────────────────────────────────────────
    if "docplatforms" in sources:
        print("  ── Source: Document platforms")
        _add(source_docplatforms(district_name, session, search_engine, polite),
             "docplatforms")
    else:
        print("  ── Source: Doc platforms — skipped (add to --source)")

    # ── Download ──────────────────────────────────────────────────────────────
    print(f"  ── Download ({len(all_entries)} candidate(s))")
    downloaded, downloaded_urls, validations = download_all(
        all_entries, district_dir, slug, session,
        ai_validate=ai_validate, district_name=district_name, polite=polite,
    )

    # ── Manifest ──────────────────────────────────────────────────────────────
    deep = (sources == DEEP_SOURCES)
    write_manifest(
        district_dir, district_name, district_url, real_website,
        years_back, deep, search_engine, ai_validate,
        sources_run, all_entries, downloaded, downloaded_urls, validations,
    )

    print(f"  → {len(downloaded)} file(s) in {district_dir}")
    return downloaded


# ══════════════════════════════════════════════════════════════════════════════
# Registry & CORA
# ══════════════════════════════════════════════════════════════════════════════

def load_registry(include_inactive: bool = False) -> list[dict[str, Any]]:
    if not REGISTRY_PATH.exists():
        logger.error("Registry not found: %s", REGISTRY_PATH)
        return []
    with open(REGISTRY_PATH, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    districts = []
    for name, cfg in (data.get("districts") or {}).items():
        if cfg.get("active") is False and not include_inactive:
            continue
        districts.append({
            "name": name,
            "url": cfg.get("url", ""),
            "active": cfg.get("active", True),
            "website": cfg.get("website", ""),  # optional override
        })
    return districts


# Non-district external links that appear on the CDE district-websites page
# (state agencies, login portals, social media, platform vendors, etc.)
_CDE_SKIP_DOMAINS = {
    "randasolutions.com",   # COOL educator licensing login
    "go.boarddocs.com",     # CDE's own board agenda (not a district)
    "cdec.colorado.gov",    # Dept of Early Childhood
    "cdhe.colorado.gov",    # Dept of Higher Education
    "colorado.gov",         # State portal
    "csi.state.co.us",      # Charter School Institute (state agency)
    "facebook.com",
    "instagram.com",
    "linkedin.com",
    "twitter.com",
    "x.com",
    "finalsite.com",        # Web platform vendor (page footer)
}


def load_cde_districts(session: requests.Session) -> list[dict]:
    """Fetch all ~178 Colorado school districts from the CDE district-websites page.

    https://www.cde.state.co.us/districtandboceswebsites lists every Colorado
    district and BOCES with their actual public website URL — not ATS job board
    URLs.  This solves two problems at once: the complete district list AND
    correct crawl domains.

    The page uses no tables; districts are plain <a href="http://..."> links
    pointing to external domains.  A small skip-list filters the handful of
    non-district external links (state agency pages, social media footer links,
    vendor links) that also appear on the page.

    Returns list of dicts: {name, url (empty — no ATS URL known), website}.
    Falls back to empty list on failure; caller should fall back to registry.
    """
    logger.info("Fetching CDE district list: %s", CDE_DIRECTORY_URL)
    try:
        r = session.get(CDE_DIRECTORY_URL, headers=HEADERS, timeout=30)
        r.raise_for_status()
    except Exception as exc:
        logger.warning("CDE district list fetch failed: %s", exc)
        return []

    soup = BeautifulSoup(r.text, "html.parser")
    districts: list[dict] = []
    seen_names: set[str] = set()

    for a in soup.find_all("a", href=True):
        name = a.get_text(strip=True)
        href = a["href"]

        # External links only (districts point away from cde.state.co.us)
        if not href.startswith("http"):
            continue
        if "cde.state.co.us" in href:
            continue

        # Skip known non-district pages by domain
        parsed_domain = urllib.parse.urlparse(href).netloc.lower().lstrip("www.")
        if any(parsed_domain == skip or parsed_domain.endswith("." + skip)
               for skip in _CDE_SKIP_DOMAINS):
            continue

        # Skip obviously bad names (icons, empty text, very long descriptions)
        if not name or len(name) < 3 or len(name) > 100:
            continue
        # Skip names that look like navigation/UI text
        if name.lower().startswith(("powered by", "opens in", "log in", "sign in")):
            continue

        if name in seen_names:
            continue
        seen_names.add(name)

        website = href.rstrip("/")
        districts.append({"name": name, "url": "", "website": website})

    if not districts:
        logger.warning(
            "CDE district list: 0 entries parsed — page structure may have changed. "
            "Verify %s manually and update load_cde_districts().", CDE_DIRECTORY_URL
        )
    else:
        logger.info("CDE district list: %d district(s) loaded", len(districts))
    return districts


def generate_cora_list(output_dir: Path, min_years: int = 2) -> str:
    """Scan output_dir for districts with insufficient coverage; format as CORA targets."""
    targets = []
    for manifest in sorted(output_dir.glob("*/_manifest.txt")):
        district_dir = manifest.parent
        district_name = district_dir.name.replace("_", " ").title()

        # Count school years with at least one PDF
        years_with_docs = set()
        for pdf in district_dir.rglob("*.pdf"):
            if "_rejected" in str(pdf):
                continue
            # Match school year dirs: "2024-2025" or "wayback_2024-2025"
            m = re.match(r"(?:wayback_)?(20\d{2}-20\d{2})", pdf.parent.name)
            if m:
                years_with_docs.add(m.group(1))

        if len(years_with_docs) < min_years:
            # Try to read real name from manifest
            try:
                first_line = manifest.read_text(encoding="utf-8").split("\n")[0]
                if "District:" in first_line:
                    district_name = first_line.split("District:")[1].strip()
            except Exception:
                pass
            targets.append((district_name, len(years_with_docs)))

    lines = [
        f"CORA Request Targets — {len(targets)} district(s) with < {min_years} year(s) of documents",
        f"Generated: {datetime.now().strftime('%Y-%m-%d')}",
        "=" * 60,
        "",
        "Template: 'Pursuant to the Colorado Open Records Act (CORA), §24-72-201 et seq.,",
        "I request copies of all Collective Bargaining Agreements, negotiated agreements,",
        "and teacher/staff salary schedules effective 2020 through present.'",
        "",
    ]
    for name, found in sorted(targets):
        lines.append(f"  {name}")
        lines.append(f"    Years found: {found}  |  Address CORA to: District Clerk/Records Custodian")
        lines.append("")
    return "\n".join(lines)


# ══════════════════════════════════════════════════════════════════════════════
# CLI
# ══════════════════════════════════════════════════════════════════════════════

def parse_sources(arg: str | None, deep: bool) -> set[str]:
    """Parse --source flag or apply --deep default."""
    if deep:
        return DEEP_SOURCES
    if arg:
        requested = {s.strip() for s in arg.split(",")}
        valid = requested & set(ALL_SOURCES)
        invalid = requested - valid
        if invalid:
            print(f"Warning: unknown source(s): {', '.join(invalid)}")
            print(f"Valid sources: {', '.join(ALL_SOURCES)}")
        return valid | DEFAULT_SOURCES  # always include defaults
    return DEFAULT_SOURCES


def main() -> None:
    parser = argparse.ArgumentParser(
        description="OneBoard CBA Hunter — Colorado K-12 deep intelligence system",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""
Sources:  {', '.join(ALL_SOURCES)}
Default:  {', '.join(sorted(DEFAULT_SOURCES))}  (fast)
Deep:     all sources  (--deep)

Examples:
  # Standard single district
  python scripts/cba_hunter.py --district "Cherry Creek" --years 5

  # Full deep run — all inactive CO districts, AI validation
  python scripts/cba_hunter.py --include-inactive --deep --years 5 --ai-validate --output ~/Desktop/CBAs

  # BoardDocs + union only (add to defaults)
  python scripts/cba_hunter.py --source boarddocs,union --district "DPS" --years 5

  # Bing only (DDG rate-limited)
  python scripts/cba_hunter.py --search-engine bing --district "Adams 12"

  # CORA list for districts with < 2 years of docs
  python scripts/cba_hunter.py --cora-list --output ~/Desktop/CBAs

  # One-off with explicit URL (skips ATS detection)
  python scripts/cba_hunter.py --name "Poudre SD" --url https://www.psdschools.org --deep --years 5

  # All 178 CO districts via CDE directory (instead of registry)
  python scripts/cba_hunter.py --cde-districts --deep --years 5 --output ~/Desktop/CBAs

PDFs: {{output}}/{{district_slug}}/{{school_year}}/{{filename}}.pdf
Manifest: {{output}}/{{district_slug}}/_manifest.txt  (coverage report + per-source breakdown)
""",
    )
    parser.add_argument("--district", metavar="NAME",
                        help="Partial district name filter (case-insensitive)")
    parser.add_argument("--name", metavar="NAME",
                        help="Explicit district name for one-off hunt (use with --url)")
    parser.add_argument("--url", metavar="URL",
                        help="District website URL for one-off hunt (use with --name)")
    parser.add_argument("--output", metavar="DIR", default=str(OUTPUT_DIR),
                        help=f"Output directory (default: {OUTPUT_DIR})")
    parser.add_argument("--source", metavar="S1,S2,...",
                        help=f"Comma-separated sources to enable (on top of defaults): "
                             f"{', '.join(ALL_SOURCES)}")
    parser.add_argument("--deep", action="store_true",
                        help="Enable all sources (BoardDocs, union, Wayback deep, CDE, doc platforms)")
    parser.add_argument("--years", dest="years_back", type=int, default=0, metavar="N",
                        help="Years of history to pursue (e.g. --years 5)")
    parser.add_argument("--search-engine", dest="search_engine",
                        choices=["ddg", "bing", "both"], default="both",
                        help="Search engine (default: both — Bing auto-activates if DDG rate-limits)")
    parser.add_argument("--ai-validate", dest="ai_validate", action="store_true",
                        help="Use Gemini Flash to validate PDFs after download (requires GEMINI_API_KEY)")
    parser.add_argument("--polite", action="store_true",
                        help="Double all request delays (be extra nice to school servers)")
    parser.add_argument("--include-inactive", dest="include_inactive", action="store_true",
                        help="Include districts marked active:false in the registry")
    parser.add_argument("--no-search", dest="no_search", action="store_true",
                        help="Remove web search from active sources (crawl + Wayback only)")
    parser.add_argument("--cora-list", dest="cora_list", action="store_true",
                        help="Print CORA request targets for districts with < 2 years coverage and exit")
    parser.add_argument("--cde-districts", dest="cde_districts", action="store_true",
                        help="Fetch the full ~178-district list from CDE (cde.state.co.us) "
                             "instead of the local registry; use with --district to filter")

    args = parser.parse_args()
    output_dir = Path(args.output).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    # --cora-list mode (no hunting, just scan existing output)
    if args.cora_list:
        print(generate_cora_list(output_dir))
        return

    sources = parse_sources(args.source, args.deep)
    if args.no_search:
        sources.discard("search")

    polite = POLITE_FACTOR if args.polite else 0.0
    session = requests.Session()
    session.headers.update(HEADERS)

    print(f"\nOneBoard CBA Hunter")
    print(f"  Sources:  {', '.join(sorted(sources))}")
    print(f"  Engine:   {args.search_engine}")
    print(f"  Years:    {args.years_back}")
    print(f"  AI:       {'yes' if args.ai_validate else 'no'}")
    print(f"  Output:   {output_dir}")

    # One-off mode
    if args.name:
        hunt_district(args.name, args.url or None, output_dir, session,
                      sources=sources, search_engine=args.search_engine,
                      years_back=args.years_back, ai_validate=args.ai_validate,
                      polite=polite)
        return

    # District list — registry or CDE directory
    if args.cde_districts:
        print("  Loading districts from CDE directory (~178 CO districts)...")
        districts = load_cde_districts(session)
        if not districts:
            print("  Warning: CDE directory fetch failed — falling back to registry")
            districts = load_registry(include_inactive=args.include_inactive)
    else:
        districts = load_registry(include_inactive=args.include_inactive)

    if not districts:
        print("No districts found in registry.")
        sys.exit(1)

    if args.district:
        needle = args.district.lower()
        districts = [d for d in districts if needle in d["name"].lower()]
        if not districts:
            print(f"No district matching '{args.district}'.")
            sys.exit(1)

    print(f"\n  Hunting {len(districts)} district(s)\n")

    total = 0
    for d in districts:
        url = d.get("website") or d.get("url") or None
        files = hunt_district(
            d["name"], url, output_dir, session,
            sources=sources, search_engine=args.search_engine,
            years_back=args.years_back, ai_validate=args.ai_validate,
            polite=polite,
        )
        total += len(files)

    print(f"\n{'═'*60}")
    print(f"  Done — {total} PDF(s) across {len(districts)} district(s)")
    print(f"  Saved to: {output_dir}")
    if args.years_back >= 2:
        print(f"\n  Run --cora-list to see districts needing CORA requests.")
    print(f"{'═'*60}\n")


if __name__ == "__main__":
    main()
