"""Lightweight CBA / salary-schedule hunter for the admin dashboard.

Runs multi-source searches (Bing, DDG, BoardDocs JSON API) and returns
a ranked list of candidate URLs.  Nothing is downloaded or stored —
the admin reviews results and saves the one they want.

Sources (run in order, deduped by URL):
  1. Bing filetype:pdf queries  — most reliable from server IPs
  2. DuckDuckGo HTML endpoint   — secondary / fallback
  3. BoardDocs JSON API          — best for board-approved CBAs w/ history

Returns list[dict]:
  url, title, snippet, source, score (0-100), is_pdf
"""
from __future__ import annotations

import csv as _csv
import logging
import os
import re
import time
import urllib.parse
from pathlib import Path
from typing import Callable, Optional

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
_UA_DESKTOP = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_UA_WIN = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
_BING_HEADERS = {
    "User-Agent": _UA_WIN,
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "en-US,en;q=0.9",
}
_DDG_HEADERS = {
    "User-Agent": _UA_DESKTOP,
    "Accept": "text/html,application/xhtml+xml",
    "Content-Type": "application/x-www-form-urlencoded",
}
_GENERIC_HEADERS = {"User-Agent": _UA_DESKTOP}

_CBA_KEYWORDS = [
    # CBA / contract forms
    "collective bargaining", "negotiated agreement", "master agreement",
    "master contract", "professional agreement", "educator agreement",
    "teacher agreement", "teacher contract", "cba", "mou",
    "tentative agreement", "ratified agreement", "employee agreement",
    "classified agreement", "support staff agreement",
    # Salary / compensation documents
    "salary schedule", "salary grid", "salary matrix", "salary guide",
    "salary placement", "salary scale",
    "pay schedule", "pay plan", "pay scale",
    "compensation schedule", "compensation guide", "compensation manual",
    "wage schedule",
    "teacher salary", "certified salary", "licensed salary", "classified salary",
    "base salary", "step and grade", "step and lane", "lane placement",
    "step schedule", "stipend schedule", "initial placement",
]

# Certified/teacher salary docs — strongly preferred; boost these
_CERTIFIED_SALARY_PRIORITY = [
    "certified salary", "certificated salary", "licensed salary",
    "teacher salary", "teachers salary", "professional salary",
    "certified staff salary", "licensed staff salary",
    "certified compensation", "licensed compensation",
    "teacher compensation", "certificated staff",
    "licensed staff salary", "certified schedule", "licensed schedule",
]

# Wrong-category salary docs — penalise these relative to certified/teacher docs
# Uses two-word phrases so "mental health resource" PDFs are not penalised
_WRONG_CATEGORY_SALARY = [
    "mental health salary", "mental health schedule",
    "classified salary", "classified staff salary", "classified compensation",
    "classified schedule", "classified employee salary",
    "bus driver salary", "bus driver schedule", "bus driver compensation",
    "custodial salary", "custodial schedule", "food service salary",
    "paraprofessional salary", "para salary", "support staff salary",
    "secretary salary", "clerical salary", "maintenance salary",
    "non-certified salary", "non-certificated salary",
    "operations salary", "educational support salary",
]

_BOARDDOCS_RE = re.compile(
    r"https?://go\.boarddocs\.com/([^/]+)/([^/]+)/Board\.nsf",
    re.IGNORECASE,
)

_TIMEOUT = 15
_MAX_RESULTS = 10
_MAX_BOARDDOCS_MEETINGS = 60


# ---------------------------------------------------------------------------
# Known BoardDocs portals (loaded from colorado_districts.csv at import time)
# Lets Artemis skip Bing portal discovery for districts we already know.
# ---------------------------------------------------------------------------

_KNOWN_PORTALS: dict[str, str] = {}  # lowercase district name → boarddocs portal URL
_KNOWN_DISTRICTS: dict[str, dict] = {}  # lowercase district name → all URL fields
_SKIP_WORDS = {"school", "district", "public", "schools", "unified", "county", "the", "of", "city"}

def _load_known_portals() -> None:
    csv_path = Path(__file__).resolve().parent.parent.parent / "data" / "colorado_districts.csv"
    if not csv_path.exists():
        return
    with open(csv_path, newline="", encoding="utf-8") as f:
        for row in _csv.DictReader(f):
            district = (row.get("district") or "").strip()
            if not district:
                continue
            portal = (row.get("boarddocs_url") or "").strip()
            if portal:
                _KNOWN_PORTALS[district.lower()] = portal
            _KNOWN_DISTRICTS[district.lower()] = {
                "name":         district,
                "domain":       (row.get("domain") or "").strip(),
                "boarddocs_url":  (row.get("boarddocs_url") or "").strip(),
                "diligent_url":   (row.get("diligent_url") or "").strip(),
                "boardbook_url":  (row.get("boardbook_url") or "").strip(),
                "website_url":    (row.get("website_url") or "").strip(),
            }

_load_known_portals()


def _lookup_district(district: str) -> dict:
    """Fuzzy-match a district name to the known districts CSV data.

    Returns a dict with keys: name, domain, boarddocs_url, diligent_url,
    boardbook_url, website_url.  Returns {} if no match.
    """
    words = [w for w in district.lower().split() if len(w) > 3 and w not in _SKIP_WORDS]
    if not words:
        return {}
    for known_name, info in _KNOWN_DISTRICTS.items():
        if any(word in known_name for word in words):
            return info
    return {}


def _portal_fuzzy_match(district: str) -> Optional[str]:
    """Return BoardDocs portal for a district by fuzzy name match against known portals."""
    words = [w for w in district.lower().split() if len(w) > 3 and w not in _SKIP_WORDS]
    if not words:
        return None
    for known_name, portal_url in _KNOWN_PORTALS.items():
        if any(word in known_name for word in words):
            url = portal_url.rstrip("/")
            if url.endswith("/Public"):
                url = url[:-7]
            if not url.startswith("http"):
                url = "https://" + url
            return url
    return None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _is_cba_related(text: str) -> bool:
    t = text.lower()
    return any(kw in t for kw in _CBA_KEYWORDS)


def _is_pdf_url(url: str) -> bool:
    p = urllib.parse.urlparse(url.lower())
    return p.path.endswith(".pdf") or "pdf" in p.query.lower()


def _score(url: str, title: str, snippet: str,
           district: str, year: str, doc_type: str) -> int:
    """Score 0–100. Higher = more likely to be the right document."""
    score = 0
    text = (url + " " + title + " " + snippet).lower()

    # District name — award points per meaningful word
    skip = {"school", "district", "public", "schools", "unified", "county", "the", "of"}
    dist_words = [w for w in district.lower().split() if len(w) > 3 and w not in skip]
    for word in dist_words:
        if word in text:
            score += 12

    # Year match — most important signal: current-year docs must rank above older ones
    if year:
        parts = year.split("-") if "-" in year else [year, str(int(year) + 1)]
        year_start, year_end = parts[0], parts[1] if len(parts) > 1 else str(int(parts[0]) + 1)
        if year_start in text:
            score += 30
        if year_end[-2:] in text or year_end in text:
            score += 8
        # Extra bonus for exact "YYYY-YY" or "YYYY-YYYY" format in the title specifically
        title_lower = title.lower()
        short_fmt = f"{year_start}-{year_end[-2:]}"   # e.g. "2024-25"
        long_fmt  = f"{year_start}-{year_end}"         # e.g. "2024-2025"
        if short_fmt in title_lower or long_fmt in title_lower:
            score += 10

    # Doc-type keyword match
    # These two keyword sets are mutually exclusive signals:
    #   _CBA_SIGNALS  → language found in full union contracts
    #   _SCHED_SIGNALS → language found in salary grids/schedules
    _CBA_SIGNALS = [
        "collective bargaining", "negotiated agreement",
        "master agreement", "master contract", "professional agreement",
        "educator agreement", "teacher agreement", "teacher contract",
        "classified agreement", "cba", "mou", "tentative agreement",
    ]
    _SCHED_SIGNALS = [
        "salary schedule", "salary grid", "salary matrix", "salary guide",
        "salary scale", "salary placement",
        "pay schedule", "pay plan", "pay scale",
        "compensation schedule", "compensation guide", "wage schedule",
        "step and lane", "step and grade", "lane placement",
    ]
    has_cba_signal  = any(k in text for k in _CBA_SIGNALS)
    has_sched_signal = any(k in text for k in _SCHED_SIGNALS)

    if doc_type == "cba":
        if has_cba_signal:
            score += 40
        # Penalise docs that look like a pure salary grid with no contract language
        if has_sched_signal and not has_cba_signal:
            score -= 30
    elif doc_type == "salary":
        if has_sched_signal:
            score += 40
        # Penalise docs that look like a full contract with no salary-grid language
        if has_cba_signal and not has_sched_signal:
            score -= 30
    else:
        if _is_cba_related(text):
            score += 10

    # PDF URL bonus
    if _is_pdf_url(url):
        score += 15

    # Trusted domain bonuses
    domain = urllib.parse.urlparse(url).netloc.lower()
    if "boarddocs.com" in domain:
        score += 12
    if "nctq.org" in domain or "teacherquality.org" in domain:
        score += 12
    if re.search(r"k12\.|\.k12\.", domain):
        score += 8
    if domain.endswith(".edu"):
        score += 5

    # Penalise obvious non-CBA document types in title/snippet
    title_lower = title.lower()
    if any(k in title_lower for k in [
        "financial report", "annual report", "comprehensive annual",
        "audit report", "budget", "substitute handbook", "newsletter",
        "board minutes", "meeting minutes", "agenda", "acfr",
        "facilities", "transportation", "food service",
        # Non-salary "schedule" documents
        "rental fee", "facility rental", "fee schedule",
        "assessment schedule", "bell schedule", "game schedule",
        "event schedule", "community requester",
        # Job/position descriptions — "APS Code: CBA/CBC" style codes
        # trigger CBA signal even on superintendent job descriptions
        "job description", "position description", "job summary",
        "qualifications and responsibilities", "powers and responsibilities",
    ]):
        score -= 40

    # Penalise substitute/parapro-only documents (not teacher CBAs)
    if "substitute" in title_lower and "teacher" not in title_lower:
        score -= 30

    # Penalise non-K12 labor agreements (window cleaners, janitors, hotels, etc.)
    non_k12_sectors = [
        "window clean", "janitorial", "hotel", "restaurant", "retail",
        "airport", "hospital", "healthcare", "nursing", "security guard",
        "building service", "maintenance worker", "parking", "grocery",
        "staffing, llc", "staffing llc", "temp agenc",
    ]
    if any(k in text for k in non_k12_sectors):
        score -= 50

    # Reward results that explicitly mention teachers / schools / K-12
    k12_signals = ["teacher", "certified staff", "licensed staff", "teaching",
                   "elementary", "secondary", "k-12", "k12", "classroom",
                   "educator", "instructional", "certified", "licensed"]
    if any(k in text for k in k12_signals):
        score += 15

    # Prefer certified/teacher salary docs over classified/support/wrong-category docs.
    # Checked against title+snippet only (not URL) to avoid over-penalising district
    # HR pages that list multiple schedule types.
    title_snip = (title + " " + snippet).lower()
    if any(k in title_snip for k in _CERTIFIED_SALARY_PRIORITY):
        score += 20
    if any(k in title_snip for k in _WRONG_CATEGORY_SALARY):
        score -= 60  # kill switch — wrong-category docs must fall below the filter threshold

    # Penalise financial transparency portal pages (non-PDF HTML listings).
    # These rank highly on keywords but are just indexes — we want the actual PDFs.
    # Set penalty high enough that portal pages always rank below direct PDF links.
    if not _is_pdf_url(url):
        url_path = (urllib.parse.urlparse(url).netloc
                    + urllib.parse.urlparse(url).path).lower()
        if "transparency" in url_path or "financetransparency" in url_path:
            score -= 80

    # Penalise known irrelevant domains
    bad = {"indeed.com", "glassdoor.com", "linkedin.com", "ziprecruiter.com",
           "salary.com", "niche.com", "greatschools.org", "s3.amazonaws.com"}
    if any(b in domain for b in bad):
        score -= 30

    return max(0, min(score, 150))


# ---------------------------------------------------------------------------
# Search engines
# ---------------------------------------------------------------------------

def _search_bing(query: str, session: requests.Session,
                 max_results: int = _MAX_RESULTS) -> list[dict]:
    try:
        resp = session.get(
            "https://www.bing.com/search",
            params={"q": query, "count": max_results + 2},
            headers=_BING_HEADERS,
            timeout=_TIMEOUT,
        )
        if resp.status_code in (429, 403):
            logger.warning("Bing rate-limited (%s) for: %s", resp.status_code, query[:60])
            return []
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        results = []
        for li in soup.select("li.b_algo"):
            a = li.select_one("h2 a[href]")
            if not a:
                continue
            href = a["href"]
            if "bing.com/ck/a" in href or not href.startswith("http"):
                cite = li.select_one("cite")
                if cite:
                    raw = cite.get_text(strip=True)
                    href = raw if raw.startswith("http") else "https://" + raw
            if not href.startswith("http"):
                continue
            title = a.get_text(strip=True)
            snip_el = li.select_one(".b_caption p, .b_snippet")
            snippet = snip_el.get_text(strip=True) if snip_el else ""
            results.append({"url": href.split("#")[0], "title": title,
                             "snippet": snippet, "source": "bing"})
            if len(results) >= max_results:
                break
        return results
    except Exception as exc:
        logger.warning("Bing search error: %s", exc)
        return []


def _search_ddg(query: str, session: requests.Session,
                max_results: int = _MAX_RESULTS) -> list[dict]:
    try:
        resp = session.post(
            "https://html.duckduckgo.com/html/",
            data={"q": query},
            headers=_DDG_HEADERS,
            timeout=_TIMEOUT,
        )
        if resp.status_code in (202, 429):
            return []
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        results = []
        for a in soup.select("a.result__a"):
            href = a.get("href", "").split("#")[0]
            if not href.startswith("http"):
                continue
            title = a.get_text(strip=True)
            snip = a.find_next("a", class_="result__snippet")
            snippet = snip.get_text(strip=True) if snip else ""
            results.append({"url": href, "title": title,
                             "snippet": snippet, "source": "ddg"})
            if len(results) >= max_results:
                break
        return results
    except Exception as exc:
        logger.warning("DDG search error: %s", exc)
        return []


def _search_tavily(queries: list[str], api_key: str,
                   max_results: int = _MAX_RESULTS) -> list[dict]:
    """Tavily Search API — reliable from server IPs, 1000 free req/month."""
    results = []
    seen: set[str] = set()
    try:
        for query in queries:
            resp = requests.post(
                "https://api.tavily.com/search",
                json={"api_key": api_key, "query": query,
                      "search_depth": "basic", "max_results": min(max_results, 10)},
                timeout=_TIMEOUT,
            )
            if resp.status_code != 200:
                logger.warning("Tavily error %s: %s", resp.status_code, resp.text[:200])
                continue
            for item in (resp.json().get("results") or []):
                url = item.get("url", "")
                if url and url not in seen:
                    seen.add(url)
                    results.append({
                        "url": url,
                        "title": item.get("title", ""),
                        "snippet": item.get("content", ""),
                        "source": "tavily",
                    })
            time.sleep(0.3)
    except Exception as exc:
        logger.warning("Tavily error: %s", exc)
    return results


def _search_google_cse(query: str, session: requests.Session,
                       api_key: str, cse_id: str,
                       max_results: int = _MAX_RESULTS) -> list[dict]:
    """Google Programmable Search Engine — best quality, 100 free queries/day."""
    try:
        resp = session.get(
            "https://www.googleapis.com/customsearch/v1",
            params={"key": api_key, "cx": cse_id, "q": query, "num": min(max_results, 10)},
            timeout=_TIMEOUT,
        )
        if resp.status_code != 200:
            try:
                err = resp.json().get("error", {})
                logger.warning("Google CSE error %s: %s — %s",
                               resp.status_code, err.get("status", ""), err.get("message", resp.text[:200]))
            except Exception:
                logger.warning("Google CSE error %s: %s", resp.status_code, resp.text[:200])
            return []
        resp.raise_for_status()
        results = []
        for item in (resp.json().get("items") or []):
            results.append({
                "url": item.get("link", ""),
                "title": item.get("title", ""),
                "snippet": item.get("snippet", ""),
                "source": "google",
            })
        return results
    except Exception as exc:
        logger.warning("Google CSE error: %s", exc)
        return []


def _search_brave(query: str, session: requests.Session, api_key: str,
                  max_results: int = _MAX_RESULTS) -> list[dict]:
    """Brave Search API — reliable from server IPs, free tier 2000 req/month."""
    try:
        resp = session.get(
            "https://api.search.brave.com/res/v1/web/search",
            params={"q": query, "count": min(max_results + 2, 20), "search_lang": "en"},
            headers={
                "Accept": "application/json",
                "Accept-Encoding": "gzip",
                "X-Subscription-Token": api_key,
            },
            timeout=_TIMEOUT,
        )
        if resp.status_code in (401, 403, 429):
            logger.warning("Brave Search API status %s for: %s", resp.status_code, query[:60])
            return []
        resp.raise_for_status()
        data = resp.json()
        results = []
        for item in (data.get("web", {}).get("results") or []):
            results.append({
                "url": item.get("url", ""),
                "title": item.get("title", ""),
                "snippet": item.get("description", ""),
                "source": "brave",
            })
            if len(results) >= max_results:
                break
        return results
    except Exception as exc:
        logger.warning("Brave Search error: %s", exc)
        return []


# ---------------------------------------------------------------------------
# BoardDocs
# ---------------------------------------------------------------------------

def _find_boarddocs_portal(district: str, session: requests.Session,
                           brave_key: str = "") -> Optional[str]:
    """Return the BoardDocs portal base URL for a district, or None."""
    # Check known portals first — no network request needed
    known = _portal_fuzzy_match(district)
    if known:
        logger.info("BoardDocs: known portal for %s → %s", district, known)
        return known

    # Fall back to search engine discovery
    queries = [
        f'"{district}" site:go.boarddocs.com',
        f'{district} boarddocs go.boarddocs.com',
    ]
    for q in queries:
        # Try Brave first (works from server IPs), then Bing
        results = (_search_brave(q, session, brave_key, max_results=6) if brave_key
                   else _search_bing(q, session, max_results=6))
        time.sleep(1.0)
        for r in results:
            m = _BOARDDOCS_RE.search(r["url"])
            if m:
                return f"https://go.boarddocs.com/{m.group(1)}/{m.group(2)}/Board.nsf"
    return None


def _search_boarddocs(district: str, year: str, session: requests.Session,
                      progress_cb: Optional[Callable] = None,
                      brave_key: str = "") -> list[dict]:
    if progress_cb:
        progress_cb("Locating BoardDocs portal…")

    portal = _find_boarddocs_portal(district, session, brave_key=brave_key)
    if not portal:
        logger.info("BoardDocs: no portal found for %s", district)
        return []

    logger.info("BoardDocs portal: %s", portal)
    if progress_cb:
        progress_cb("BoardDocs portal found — scanning meetings (2026 API)…")

    # Use the Artemis 2026 BoardDocs API implementation (committees → meetings →
    # agenda → files). The old BD-GetPublicMtgs / BD-GetPublicAgendaItems endpoints
    # are gone; all calls now require current_committee_id injected into every POST.
    try:
        from artemis.scrapers.boarddocs import (
            _get_committees, _get_meetings, _get_agenda_items, _get_item_files,
            _meeting_year,
        )
    except ImportError:
        logger.warning("BoardDocs: artemis scrapers not importable — skipping")
        return []

    year_start = int(year.split("-")[0]) if "-" in year else int(year)
    target_years = {year_start - 1, year_start, year_start + 1}

    # Step 1: committees
    committees = _get_committees(portal, session)
    if not committees:
        logger.info("BoardDocs: no committees found for %s at %s", district, portal)
        return []

    # Step 2: collect all meetings across committees
    all_meetings: list[dict] = []
    seen_uniques: set[str] = set()
    for comm in committees:
        for m in _get_meetings(portal, comm["id"], session):
            u = m.get("unique", "")
            if u and u not in seen_uniques:
                seen_uniques.add(u)
                m["_committee_id"] = comm["id"]
                all_meetings.append(m)
        time.sleep(1.5)

    relevant = [m for m in all_meetings
                if _meeting_year(m) in target_years][:_MAX_BOARDDOCS_MEETINGS]
    logger.info("BoardDocs: %d/%d meetings in target years for %s",
                len(relevant), len(all_meetings), district)

    # Step 3: agenda items → files
    candidates: list[dict] = []
    for mtg in relevant:
        mtg_unique = mtg.get("unique", "")
        comm_id = mtg.get("_committee_id", "")
        items = _get_agenda_items(portal, mtg_unique, comm_id, session)
        time.sleep(1.0)

        for item in items:
            if not _is_cba_related(item["title"]):
                continue
            files = _get_item_files(portal, item["unique"], session)
            time.sleep(1.0)
            for f in files:
                candidates.append({
                    "url": f["url"],
                    "title": f'{item["title"][:60]} / {f["filename"]}',
                    "snippet": "BoardDocs board meeting attachment",
                    "source": "boarddocs",
                })

    return candidates


# ---------------------------------------------------------------------------
# Transparency / salary-portal page crawler
# ---------------------------------------------------------------------------

_TRANSPARENCY_SIGNALS = [
    "transparency", "salary-schedule", "salary_schedule",
    "salaries", "financetransparency", "compensation-schedule",
]


def _is_salary_portal_url(url: str) -> bool:
    """True if this non-PDF URL looks like a salary/transparency portal listing."""
    if _is_pdf_url(url):
        return False
    u = url.lower()
    parsed = urllib.parse.urlparse(u)
    path_domain = parsed.netloc + parsed.path
    return any(sig in path_domain for sig in _TRANSPARENCY_SIGNALS)


def _crawl_salary_portal(
    url: str,
    session: requests.Session,
    year: str,
) -> list[dict]:
    """Crawl a salary/transparency portal page and return direct salary PDF links.

    Looks for:
    - Any PDF link with "salary", "certified", "licensed", or "teacher" in the text
    - Prioritises the requested year (year param) and 2019-2020 historical year
    - Filters out wrong-category docs (mental health, classified, bus driver, etc.)
    """
    try:
        resp = session.get(url, headers=_GENERIC_HEADERS, timeout=_TIMEOUT)
        resp.raise_for_status()
    except Exception as exc:
        logger.warning("Salary portal crawl failed for %s: %s", url, exc)
        return []

    soup = BeautifulSoup(resp.text, "html.parser")
    parsed_base = urllib.parse.urlparse(url)
    base_url = f"{parsed_base.scheme}://{parsed_base.netloc}"

    year_start = year.split("-")[0] if "-" in year else year

    # Keywords that indicate this link is a certified/teacher salary schedule
    _WANT = [
        "certified", "certificated", "licensed", "teacher", "professional staff",
        "salary schedule", "salary grid",
    ]

    results = []
    seen: set[str] = set()

    for a in soup.find_all("a", href=True):
        href = a.get("href", "").strip()
        if not href:
            continue
        # Resolve relative URLs
        if href.startswith("/"):
            href = base_url + href
        elif not href.startswith("http"):
            href = urllib.parse.urljoin(url, href)
        href = href.split("#")[0]
        if href in seen:
            continue

        link_text = a.get_text(strip=True)
        combined = (link_text + " " + href).lower()

        # Must look like a PDF or have strong salary signals in the link text
        looks_like_pdf = _is_pdf_url(href)
        has_salary_signal = any(k in combined for k in _WANT)
        if not (looks_like_pdf or has_salary_signal):
            continue

        # Skip wrong-category docs
        if any(k in combined for k in _WRONG_CATEGORY_SALARY):
            logger.debug("Transparency crawl: skipping wrong-category link: %s", link_text[:60])
            continue

        # Determine year relevance for the title suffix
        year_tag = ""
        if year_start in combined:
            year_tag = f" [{year_start}]"
        elif "2019" in combined or "2020" in combined:
            year_tag = " [2019-2020]"

        title = f"{link_text}{year_tag}" if link_text else href.split("/")[-1]
        seen.add(href)
        results.append({
            "url": href,
            "title": title,
            "snippet": f"From salary schedule page: {url[:80]}",
            "source": "dorker",
        })

    logger.info("Transparency crawl of %s → %d salary links found", url[:80], len(results))
    return results[:20]


# ---------------------------------------------------------------------------
# Main hunt function
# ---------------------------------------------------------------------------

def hunt(
    district: str,
    year: str,
    doc_type: str = "any",
    progress_cb: Optional[Callable[[str], None]] = None,
) -> tuple[list[dict], dict]:
    """
    Hunt for a CBA or salary schedule.

    Args:
        district:    Full district name, e.g. "Denver Public Schools"
        year:        School year, e.g. "2022-2023"
        doc_type:    "cba" | "salary" | "any"
        progress_cb: Optional callable(str) for live status updates

    Returns:
        (results, meta) where results is a list of candidate dicts sorted by
        relevance score (highest first), and meta is {"bing_blocked": bool,
        "brave_used": bool}.
    """
    tavily_key = os.environ.get("TAVILY_API_KEY", "")
    brave_key  = os.environ.get("BRAVE_SEARCH_KEY", "")
    # Only use a dedicated CSE key — GOOGLE_API_KEY is the Gemini key and has no
    # Custom Search API access; falling back to it always 403s and blocks DDG fallback.
    google_key = os.environ.get("GOOGLE_CSE_KEY", "")
    google_cse = os.environ.get("GOOGLE_CSE_ID", "5395e20e0cee3445d")
    def _prog(msg: str):
        logger.info("[CBAHunt] %s %s — %s", district, year, msg)
        if progress_cb:
            progress_cb(msg)

    session = requests.Session()
    session.headers.update(_GENERIC_HEADERS)

    all_results: list[dict] = []
    seen: set[str] = set()

    def _add(items: list[dict]):
        for item in items:
            url = item.get("url", "").strip()
            if url and url not in seen:
                seen.add(url)
                all_results.append(item)

    # Build query variants
    year_start = year.split("-")[0] if "-" in year else year
    year_short = year.split("-")[1][-2:] if "-" in year else str(int(year_start) + 1)[-2:]

    if doc_type == "cba":
        doc_terms = [
            '"collective bargaining agreement"',
            '"negotiated agreement"',
            '"master agreement"',
        ]
    elif doc_type == "salary":
        doc_terms = [
            '"salary schedule"',
            '"compensation schedule"',
            '"pay schedule"',
        ]
    else:
        doc_terms = [
            '"collective bargaining agreement"',
            '"salary schedule"',
            '"negotiated agreement"',
        ]

    # Standard queries (Bing/Google/Brave — filetype:pdf operator supported)
    search_queries = [
        f'"{district}" {year_start}-{year_short} {doc_terms[0]} filetype:pdf',
        f'"{district}" {year_start} {doc_terms[0]} filetype:pdf',
        f'"{district}" {year_start} {doc_terms[1] if len(doc_terms) > 1 else doc_terms[0]} filetype:pdf',
        f'"{district}" education association {year_start} agreement filetype:pdf',
        f'"{district}" {year_start} agreement salary site:.org OR site:.edu OR site:k12.co.us filetype:pdf',
        f'site:nctq.org "{district}" {year_start}',
    ]
    # Tavily queries — no filetype: operator, add explicit K-12 context
    tavily_queries = [
        f'"{district}" {year_start} teacher {doc_terms[0]} PDF',
        f'"{district}" {year_start} teacher {doc_terms[1] if len(doc_terms) > 1 else doc_terms[0]} PDF',
        f'"{district}" {year_start} certified staff salary schedule PDF',
        f'"{district}" teachers union {year_start} agreement PDF',
        # NCTQ contract database — always search regardless of primary search engine
        f'site:teacherquality.nctq.org "{district}"',
    ]
    # NCTQ-specific query — run via any available search engine
    nctq_query = f'site:teacherquality.nctq.org OR site:nctq.org "{district}"'

    # ── Tavily (primary — reliable from server IPs, 1k free/month) ───────────
    tavily_used = False
    if tavily_key:
        _prog("Searching Tavily…")
        _add(_search_tavily(tavily_queries, tavily_key))
        tavily_used = True

    # ── Google CSE (secondary) ─────────────────────────────────────────────────
    google_used = False
    if google_key and google_cse and not tavily_used:
        _prog("Searching Google…")
        google_result_count = 0
        for q in search_queries[:4]:
            res = _search_google_cse(q, session, google_key, google_cse)
            _add(res)
            google_result_count += len(res)
            time.sleep(0.3)
        # Only mark google_used if it actually returned results — otherwise DDG fallback fires
        google_used = google_result_count > 0

    # ── NCTQ — always run via best available engine ───────────────────────────
    _prog("Checking NCTQ contract database…")
    if google_key and google_cse:
        _add(_search_google_cse(nctq_query, session, google_key, google_cse))
    elif brave_key:
        _add(_search_brave(nctq_query, session, brave_key))
    elif tavily_key:
        _add(_search_tavily([nctq_query], tavily_key))
    else:
        _add(_search_bing(nctq_query, session))

    # ── Brave (tertiary) ──────────────────────────────────────────────────────
    if brave_key and not tavily_used and not google_used:
        _prog("Searching Brave…")
        for q in search_queries[:4]:
            _add(_search_brave(q, session, brave_key))
            time.sleep(0.5)

    # ── Bing (fallback scraping — often blocked from server IPs) ──────────────
    _prog("Searching Bing…")
    bing_hit_count = 0
    for q in search_queries:
        res = _search_bing(q, session)
        bing_hit_count += len(res)
        _add(res)
        time.sleep(1.2)
    bing_blocked = (bing_hit_count == 0)

    if bing_blocked and not tavily_used and not google_used and not brave_key:
        _prog("Bing blocked — add TAVILY_API_KEY for reliable search. BoardDocs only.")

    # ── DDG (fallback scraping) ────────────────────────────────────────────────
    if not tavily_used and not google_used and not brave_key:
        _prog("Searching DuckDuckGo…")
        for q in [
            f'"{district}" {year_start} {doc_terms[0]} filetype:pdf',
            f'"{district}" {year_start} salary schedule filetype:pdf',
        ]:
            res = _search_ddg(q, session)
            if res:
                _add(res)
            time.sleep(2.0)

    # ── BoardDocs ─────────────────────────────────────────────────────────────
    _prog("Checking BoardDocs…")
    _add(_search_boarddocs(district, year, session, _prog, brave_key=brave_key))

    # ── Artemis portal scrapers — same scrapers used by the Big Dig ───────────
    # Calls discover() on each artemis scraper; results join the same pool as
    # web-search results and pass through the same scorer + filter below.
    dist_info = _lookup_district(district)
    if dist_info:
        # Diligent Community / HighBond portal
        if dist_info.get("diligent_url"):
            _prog("Checking Diligent portal…")
            try:
                from artemis.scrapers.diligent import discover as _dil_disc
                for item in _dil_disc(district, dist_info["diligent_url"], session):
                    _add([item])
            except Exception as exc:
                logger.warning("[CBAHunt] Diligent discover error for %s: %s", district, exc)

        # BoardBook portal
        if dist_info.get("boardbook_url"):
            _prog("Checking BoardBook portal…")
            try:
                from artemis.scrapers.boardbook import discover as _bb_disc
                for item in _bb_disc(district, dist_info["boardbook_url"], session):
                    _add([item])
            except Exception as exc:
                logger.warning("[CBAHunt] BoardBook discover error for %s: %s", district, exc)

        # Wayback Machine
        if dist_info.get("domain"):
            _prog("Checking Wayback Machine…")
            try:
                from artemis.scrapers.wayback import discover as _wb_disc
                for item in _wb_disc(district, dist_info["domain"]):
                    _add([item])
            except Exception as exc:
                logger.warning("[CBAHunt] Wayback discover error for %s: %s", district, exc)

        # Direct website crawl
        if dist_info.get("website_url"):
            _prog("Crawling district website…")
            try:
                from artemis.scrapers.direct_crawl import discover as _dc_disc
                for item in _dc_disc(district, dist_info["website_url"], session):
                    _add([item])
            except Exception as exc:
                logger.warning("[CBAHunt] Direct crawl error for %s: %s", district, exc)

        # DDG site-specific search (via DDGS library, no API key needed)
        if dist_info.get("domain"):
            _prog("DDG site search…")
            try:
                from artemis.scrapers.ddg_search import _ddg_search as _ddg_site
                for term in ["salary schedule", "negotiated agreement", "collective bargaining"]:
                    for item in _ddg_site(dist_info["domain"], term, max_results=5):
                        _add([{**item, "source": "ddg"}])
                    time.sleep(2.0)
            except Exception as exc:
                logger.warning("[CBAHunt] DDG site search error for %s: %s", district, exc)

    # ── Crawl salary/transparency portals for direct PDF links ────────────────
    # Financial transparency pages often rank highly on keywords but are HTML
    # index pages.  Crawl them to surface the actual PDF links they contain,
    # filtered to certified/teacher schedules and the requested + 2019-2020 years.
    portal_urls = [
        r["url"] for r in all_results
        if _is_salary_portal_url(r["url"])
    ]
    if portal_urls:
        _prog(f"Scanning {len(portal_urls)} salary portal page(s) for direct PDF links…")
        for p_url in portal_urls[:3]:  # cap at 3 portal pages
            _add(_crawl_salary_portal(p_url, session, year))
            time.sleep(0.5)

    # ── Score, filter, sort ───────────────────────────────────────────────────
    # Use the unified Artemis scorer (v3) — same scorer as the Big Dig — so
    # scores are comparable across both modes.  Gate uses MIN_DOWNLOAD_SCORE.
    _prog(f"Scoring {len(all_results)} candidates…")
    try:
        from artemis.utils import scorer as _unified_scorer
        _use_unified = True
    except ImportError:
        _use_unified = False

    for r in all_results:
        if _use_unified:
            # Extract filename from URL for opaque URLs (DisplayFile.aspx etc.)
            _path = r["url"].rsplit("/", 1)[-1].split("?")[0] if "/" in r["url"] else ""
            # Unified scorer expects a single year ("2022"), not school-year
            # format ("2022-2023"). Split to avoid missing year bonuses.
            _scorer_year = year.split("-")[0] if "-" in year else year
            r["score"] = _unified_scorer.score(
                r["url"],
                filename=_path,
                title=r.get("title", ""),
                snippet=r.get("snippet", ""),
                district=district,
                year=_scorer_year,
            )
        else:
            r["score"] = _score(r["url"], r.get("title", ""), r.get("snippet", ""),
                                district, year, doc_type)
        r["is_pdf"] = _is_pdf_url(r["url"])

    # Hard-exclude wrong-category salary docs regardless of score.
    def _is_wrong_category(r: dict) -> bool:
        ts = (r.get("title", "") + " " + r.get("snippet", "")).lower()
        return any(k in ts for k in _WRONG_CATEGORY_SALARY)

    # Scout gate: same threshold as the Big Dig's MIN_DOWNLOAD_SCORE.
    # Wrong-category docs (classified salary, mental health salary, etc.) always excluded.
    try:
        from artemis.config import MIN_DOWNLOAD_SCORE as _MIN_SCORE
    except ImportError:
        _MIN_SCORE = 100
    filtered = [
        r for r in all_results
        if r["score"] >= _MIN_SCORE
        and not _is_wrong_category(r)
    ]
    filtered.sort(key=lambda r: r["score"], reverse=True)

    _prog(f"Done — {len(filtered)} relevant result(s) found")
    meta = {
        "bing_blocked": bing_blocked,
        "tavily_used": tavily_used,
        "google_used": google_used,
        "brave_used": bool(brave_key) and not tavily_used and not google_used,
    }
    return filtered[:20], meta
