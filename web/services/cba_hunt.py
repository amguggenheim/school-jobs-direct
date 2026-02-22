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

import logging
import re
import time
import urllib.parse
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
    "collective bargaining", "negotiated agreement", "master agreement",
    "master contract", "salary schedule", "pay schedule", "compensation schedule",
    "teacher salary", "certified salary", "licensed salary", "classified salary",
    "cba", "mou", "tentative agreement", "ratified agreement",
    "employee agreement", "teacher contract", "step and grade", "base salary",
]

_BOARDDOCS_RE = re.compile(
    r"https?://go\.boarddocs\.com/([^/]+)/([^/]+)/Board\.nsf",
    re.IGNORECASE,
)

_TIMEOUT = 15
_MAX_RESULTS = 10
_MAX_BOARDDOCS_MEETINGS = 60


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

    # Year match
    if year:
        parts = year.split("-") if "-" in year else [year, str(int(year) + 1)]
        year_start, year_end = parts[0], parts[1] if len(parts) > 1 else str(int(parts[0]) + 1)
        if year_start in text:
            score += 20
        if year_end[-2:] in text or year_end in text:
            score += 8

    # Doc-type keyword match
    if doc_type == "cba":
        if any(k in text for k in ["collective bargaining", "negotiated agreement",
                                    "master agreement", "master contract", "cba"]):
            score += 20
    elif doc_type == "salary":
        if any(k in text for k in ["salary schedule", "pay schedule",
                                    "compensation schedule", "salary guide"]):
            score += 20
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
    ]):
        score -= 40

    # Penalise substitute/parapro-only documents (not teacher CBAs)
    if "substitute" in title_lower and "teacher" not in title_lower:
        score -= 30

    # Penalise known irrelevant domains
    bad = {"indeed.com", "glassdoor.com", "linkedin.com", "ziprecruiter.com",
           "salary.com", "niche.com", "greatschools.org", "s3.amazonaws.com"}
    if any(b in domain for b in bad):
        score -= 30

    return max(0, min(score, 100))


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


# ---------------------------------------------------------------------------
# BoardDocs
# ---------------------------------------------------------------------------

def _find_boarddocs_portal(district: str, session: requests.Session) -> Optional[str]:
    """Return the BoardDocs portal base URL for a district, or None."""
    queries = [
        f'"{district}" site:go.boarddocs.com',
        f'{district} boarddocs go.boarddocs.com',
    ]
    for q in queries:
        results = _search_bing(q, session, max_results=6)
        time.sleep(1.5)
        for r in results:
            m = _BOARDDOCS_RE.search(r["url"])
            if m:
                return f"https://go.boarddocs.com/{m.group(1)}/{m.group(2)}/Board.nsf"
    return None


def _search_boarddocs(district: str, year: str, session: requests.Session,
                      progress_cb: Optional[Callable] = None) -> list[dict]:
    if progress_cb:
        progress_cb("Locating BoardDocs portal…")

    portal = _find_boarddocs_portal(district, session)
    if not portal:
        logger.info("BoardDocs: no portal found for %s", district)
        return []

    logger.info("BoardDocs portal: %s", portal)
    if progress_cb:
        progress_cb(f"BoardDocs portal found — scanning meetings…")

    year_start = int(year.split("-")[0]) if "-" in year else int(year)

    try:
        r = session.get(f"{portal}/BD-GetPublicMtgs?open",
                        headers=_GENERIC_HEADERS, timeout=_TIMEOUT)
        r.raise_for_status()
        meetings = r.json()
        time.sleep(1.5)
    except Exception as exc:
        logger.warning("BoardDocs meeting API failed: %s", exc)
        return []

    if not isinstance(meetings, list):
        meetings = (meetings.get("data") or []) if isinstance(meetings, dict) else []

    # Keep meetings in target year range (year_start-1 to year_start+1)
    relevant = [
        m for m in meetings
        if isinstance(m, dict) and int(m.get("year", 0) or 0) >= year_start - 1
    ][:_MAX_BOARDDOCS_MEETINGS]

    candidates: list[dict] = []
    for mtg in relevant:
        mtg_id = mtg.get("unique_id") or mtg.get("id")
        if not mtg_id:
            continue
        try:
            r = session.post(
                f"{portal}/BD-GetPublicAgendaItems?open",
                data={"current_meeting_id": mtg_id},
                headers=_GENERIC_HEADERS,
                timeout=_TIMEOUT,
            )
            r.raise_for_status()
            items = r.json()
            time.sleep(1.0)
        except Exception:
            time.sleep(1.0)
            continue

        if isinstance(items, dict):
            items = items.get("data") or []
        if not isinstance(items, list):
            continue

        for item in items:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or item.get("name") or "")
            if not _is_cba_related(title):
                continue
            for key in ("files", "attachments", "documents"):
                for att in (item.get(key) or []):
                    if not isinstance(att, dict):
                        continue
                    att_name = str(att.get("name") or att.get("filename") or "")
                    unid = att.get("unid") or att.get("id")
                    if not unid:
                        continue
                    pdf_url = f"{portal}/files/{unid}/$file/{att_name}"
                    candidates.append({
                        "url": pdf_url,
                        "title": f"{title[:60]} / {att_name}",
                        "snippet": f"BoardDocs board meeting attachment",
                        "source": "boarddocs",
                    })

    return candidates


# ---------------------------------------------------------------------------
# Main hunt function
# ---------------------------------------------------------------------------

def hunt(
    district: str,
    year: str,
    doc_type: str = "any",
    progress_cb: Optional[Callable[[str], None]] = None,
) -> list[dict]:
    """
    Hunt for a CBA or salary schedule.

    Args:
        district:    Full district name, e.g. "Denver Public Schools"
        year:        School year, e.g. "2022-2023"
        doc_type:    "cba" | "salary" | "any"
        progress_cb: Optional callable(str) for live status updates

    Returns:
        List of candidate dicts sorted by relevance score (highest first).
        Each dict: {url, title, snippet, source, score, is_pdf}
    """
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

    # ── Bing (primary) ────────────────────────────────────────────────────────
    _prog("Searching Bing…")
    bing_queries = [
        f'"{district}" {year_start}-{year_short} {doc_terms[0]} filetype:pdf',
        f'"{district}" {year_start} {doc_terms[0]} filetype:pdf',
        f'"{district}" {year_start} {doc_terms[1] if len(doc_terms) > 1 else doc_terms[0]} filetype:pdf',
        # Broader fallback — catches districts where union posts the doc
        f'"{district}" education association {year_start} agreement filetype:pdf',
        f'"{district}" {year_start} agreement salary site:.org OR site:.edu OR site:k12.co.us filetype:pdf',
        f'site:nctq.org "{district}" {year_start}',
    ]
    for q in bing_queries:
        _add(_search_bing(q, session))
        time.sleep(1.2)

    # ── DDG (secondary) ───────────────────────────────────────────────────────
    _prog("Searching DuckDuckGo…")
    ddg_queries = [
        f'"{district}" {year_start} {doc_terms[0]} filetype:pdf',
        f'"{district}" {year_start} salary schedule filetype:pdf',
    ]
    for q in ddg_queries:
        results = _search_ddg(q, session)
        if results:   # DDG often rate-limits from server IPs; skip silently if empty
            _add(results)
        time.sleep(2.0)

    # ── BoardDocs ─────────────────────────────────────────────────────────────
    _prog("Checking BoardDocs…")
    _add(_search_boarddocs(district, year, session, _prog))

    # ── Score, filter, sort ───────────────────────────────────────────────────
    _prog(f"Scoring {len(all_results)} candidates…")
    for r in all_results:
        r["score"] = _score(r["url"], r.get("title", ""), r.get("snippet", ""),
                            district, year, doc_type)
        r["is_pdf"] = _is_pdf_url(r["url"])

    # Keep results that score well AND are CBA-related — being a PDF isn't enough alone
    filtered = [
        r for r in all_results
        if r["score"] >= 30
        or (r["is_pdf"] and _is_cba_related(r["url"] + " " + r.get("title", "") + " " + r.get("snippet", "")))
    ]
    filtered.sort(key=lambda r: r["score"], reverse=True)

    _prog(f"Done — {len(filtered)} relevant result(s) found")
    return filtered[:20]
