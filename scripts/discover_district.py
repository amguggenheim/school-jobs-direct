"""District auto-discovery tool.

Given a district name (or a file of names), discover the canonical website,
board portal URL, salary schedule URL, AND CBA (collective bargaining
agreement) URL — these are often separate pages on a district site. Outputs
a CSV row matching the schema of ``data/colorado_districts.csv`` plus a
``cba_url`` column and a ``confidence`` column for human triage.

Usage:
    python -m scripts.discover_district "Chicago Public Schools"
    python -m scripts.discover_district --file inputs.txt

Output goes to stdout; warnings to stderr. We never write the registry CSV
in-place — the operator copies the row in after a quick review.
"""
from __future__ import annotations

import argparse
import csv
import io
import os
import re
import sys
import time
from html.parser import HTMLParser
from typing import Iterable, Optional
from urllib.parse import urljoin, urlparse

import requests

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

CSV_HEADER = [
    "district",
    "domain",
    "boarddocs_url",
    "diligent_url",
    "boardbook_url",
    "website_url",
    "portal_type",
    "county",
    "coli_index",
    "hr_salary_url",
    "cba_url",
    "confidence",
]

PER_DISTRICT_TIMEOUT = 60  # seconds
HTTP_TIMEOUT = 10

_BAD_DOMAINS = (
    "wikipedia.org",
    "greatschools.org",
    "niche.com",
    "publicschoolreview.com",
    "schooldigger.com",
    "facebook.com",
    "linkedin.com",
    "indeed.com",
    "glassdoor.com",
    "ziprecruiter.com",
    "youtube.com",
    "twitter.com",
    "x.com",
    "instagram.com",
    "ed.gov",
    "usnews.com",
    "schoolspring.com",
    "applitrack.com",
)

_DISTRICT_TLD_HINTS = (".org", ".us", ".edu", ".net")

# Combined HR-page scoring keywords (kept for back-compat with score_hr_link).
_HR_KEYWORDS = {
    "salary schedule": 100,
    "salary schedules": 100,
    "negotiated agreement": 90,
    "master agreement": 90,
    "collective bargaining": 90,
    "cba": 60,
    "compensation": 70,
    "salary": 60,
    "human resources": 40,
    "employee resources": 40,
    "financial transparency": 50,
    "staff resources": 30,
    "careers": 10,
    "benefits": 25,
    "pay scale": 80,
}

# Salary-schedule scoring keywords.
_SALARY_KEYWORDS = {
    "salary schedule": 120,
    "salary schedules": 120,
    "step and lane": 110,
    "pay schedule": 100,
    "pay scale": 100,
    "compensation": 70,
    "salary": 60,
    "financial transparency": 50,
    "human resources": 20,
    "staff resources": 15,
}

# CBA / negotiated-agreement scoring keywords.
_CBA_KEYWORDS = {
    "negotiated agreement": 120,
    "negotiated agreements": 120,
    "master agreement": 120,
    "master agreements": 120,
    "collective bargaining": 110,
    "association agreement": 100,
    "union agreement": 100,
    "cba": 80,
    "contract": 30,
    "human resources": 20,
}

_SALARY_FALLBACK_PATHS = (
    "/staff/salary-schedules",
    "/financial-transparency/salary-schedules",
    "/departments/human-resources/salary-schedules",
    "/human-resources/salary-schedules",
    "/hr/salary-schedules",
)

_CBA_FALLBACK_PATHS = (
    "/departments/human-resources/negotiated-agreements",
    "/board-of-education/master-agreements",
    "/staff/master-agreement",
    "/human-resources/negotiated-agreements",
    "/hr/negotiated-agreements",
)


# ---------------------------------------------------------------------------
# HTTP helpers (with per-run cache)
# ---------------------------------------------------------------------------

class _Cache:
    """In-memory per-run cache so batch mode doesn't re-hit the same URLs."""

    def __init__(self) -> None:
        self._get: dict[str, tuple[int, str, str]] = {}
        self._head: dict[str, tuple[int, str]] = {}

    def get(self, url: str, session: requests.Session) -> Optional[tuple[int, str, str]]:
        if url in self._get:
            return self._get[url]
        try:
            r = session.get(url, timeout=HTTP_TIMEOUT, allow_redirects=True)
            final = r.url
            text = r.text if r.status_code == 200 else ""
            self._get[url] = (r.status_code, final, text)
            return self._get[url]
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] GET {url} failed: {exc}", file=sys.stderr)
            self._get[url] = (0, url, "")
            return self._get[url]

    def head(self, url: str, session: requests.Session) -> Optional[tuple[int, str]]:
        if url in self._head:
            return self._head[url]
        try:
            r = session.head(url, timeout=HTTP_TIMEOUT, allow_redirects=True)
            self._head[url] = (r.status_code, r.url)
            return self._head[url]
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] HEAD {url} failed: {exc}", file=sys.stderr)
            self._head[url] = (0, url)
            return self._head[url]


def _make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT, "Accept": "text/html,*/*"})
    return s


# ---------------------------------------------------------------------------
# Step 1: find canonical website
# ---------------------------------------------------------------------------

def ddg_search(query: str, session: requests.Session, cache: _Cache) -> list[str]:
    """Return a list of result URLs from DuckDuckGo HTML endpoint."""
    url = f"https://duckduckgo.com/html/?q={requests.utils.quote(query)}"
    status, _final, text = cache.get(url, session)
    if status != 200 or not text:
        return []
    return _parse_ddg_results(text)


def _parse_ddg_results(html: str) -> list[str]:
    """Extract result URLs from a DDG HTML response."""
    results: list[str] = []
    # DDG HTML uses both <a class="result__a" href=...> and "uddg=" redirects.
    # Match either bare hrefs or the uddg-encoded ones.
    for m in re.finditer(r'href="([^"]+)"', html):
        href = m.group(1)
        if "uddg=" in href:
            try:
                from urllib.parse import parse_qs, unquote, urlparse as _u
                q = parse_qs(_u(href).query)
                if "uddg" in q:
                    href = unquote(q["uddg"][0])
            except Exception:  # noqa: BLE001
                continue
        if href.startswith("http") and href not in results:
            results.append(href)
    return results


def bing_search(query: str, session: requests.Session, cache: _Cache) -> list[str]:
    """Return a list of result URLs from Bing's HTML search page.

    Used as a fallback when DDG is blocked. Bing's HTML endpoint is more
    forgiving of automated traffic than DDG's, so the two together rarely
    fail at the same time.
    """
    url = f"https://www.bing.com/search?q={requests.utils.quote(query)}"
    status, _final, text = cache.get(url, session)
    if status != 200 or not text:
        return []
    return _parse_bing_results(text)


def _parse_bing_results(html: str) -> list[str]:
    """Extract result URLs from a Bing HTML response.

    Bing wraps result links in <h2><a href="..."> inside <li class="b_algo">.
    The href is sometimes a direct URL, sometimes a Bing redirect
    (`bing.com/ck/a?...&u=<base64>`). We grab the direct ones and skip the
    redirect-wrapped ones since decoding Bing's u= param is fragile.
    """
    results: list[str] = []
    # Match h2-anchored result links — these are the actual result rows.
    for m in re.finditer(r'<h2><a [^>]*href="([^"]+)"', html):
        href = m.group(1)
        if href.startswith("http") and "bing.com/ck/" not in href and href not in results:
            results.append(href)
    return results


def filter_district_candidates(urls: Iterable[str]) -> list[str]:
    """Drop wiki/aggregator junk; prefer school-district-style hostnames."""
    keep: list[str] = []
    for u in urls:
        try:
            host = urlparse(u).netloc.lower()
        except Exception:  # noqa: BLE001
            continue
        if not host:
            continue
        if any(bad in host for bad in _BAD_DOMAINS):
            continue
        # Strip leading www.
        host_clean = host[4:] if host.startswith("www.") else host
        if not any(host_clean.endswith(tld) or tld in host_clean for tld in _DISTRICT_TLD_HINTS):
            continue
        keep.append(u)
    # De-dup while preserving order
    seen: set[str] = set()
    out: list[str] = []
    for u in keep:
        host = urlparse(u).netloc.lower()
        if host in seen:
            continue
        seen.add(host)
        out.append(u)
    return out


def find_website(district: str, session: requests.Session, cache: _Cache) -> tuple[str, str]:
    """Returns (domain, website_url) or ('', '') if nothing plausible.

    Tries DDG first; falls back to Bing if DDG returns nothing (DDG is
    intermittently blocked). Both backends rarely fail simultaneously,
    which is the whole point of the fallback.
    """
    queries = [
        f'"{district}" official website',
        f'"{district}" salary schedule',
        f'"{district}" school district',
    ]
    candidates: list[str] = []
    for q in queries:
        candidates.extend(ddg_search(q, session, cache))

    # DDG is being blocked frequently. If we got nothing back, try Bing.
    if not candidates:
        for q in queries:
            candidates.extend(bing_search(q, session, cache))

    candidates = filter_district_candidates(candidates)
    for url in candidates:
        status, final, _text = cache.get(url, session)
        if status == 200:
            host = urlparse(final).netloc.lower()
            domain = host[4:] if host.startswith("www.") else host
            scheme = urlparse(final).scheme or "https"
            base = f"{scheme}://{host}/"
            return domain, base
    return "", ""


# ---------------------------------------------------------------------------
# Step 2: probe board portals
# ---------------------------------------------------------------------------

def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def probe_boarddocs(district: str, state_codes: Iterable[str], session: requests.Session, cache: _Cache) -> str:
    slug = _slug(district)
    if not slug:
        return ""
    for code in state_codes:
        url = f"https://go.boarddocs.com/{code}/{slug}/Board.nsf/Public"
        status, _final = cache.head(url, session)
        if status == 200:
            return url
    return ""


def detect_portal_in_html(html: str) -> tuple[str, str]:
    """Look at homepage HTML for diligent/boardbook embed URLs.

    Returns (portal_type, portal_url) or ('', '').
    """
    if not html:
        return "", ""
    # Diligent: community.highbond.com or community.diligentoneplatform.com
    m = re.search(
        r"https?://[a-z0-9.-]+\.community\.(?:highbond|diligentoneplatform)\.com[^\s\"'<>]*",
        html,
        re.IGNORECASE,
    )
    if m:
        return "diligent", m.group(0).rstrip("/")
    # BoardBook: meetings.boardbook.org/Public/Organization/{N}
    m = re.search(
        r"https?://meetings\.boardbook\.org/Public/Organization/[A-Za-z0-9]+",
        html,
        re.IGNORECASE,
    )
    if m:
        return "boardbook", m.group(0)
    # BoardDocs sometimes embedded too
    m = re.search(
        r"https?://go\.boarddocs\.com/[a-z]{2}/[a-z0-9]+/Board\.nsf/Public",
        html,
        re.IGNORECASE,
    )
    if m:
        return "boarddocs", m.group(0)
    return "", ""


def guess_state_codes(district: str) -> list[str]:
    """Cheap heuristic: map keywords in the name to state codes."""
    name = district.lower()
    hints: list[str] = []
    if "chicago" in name or "illinois" in name:
        hints.append("il")
    if "boston" in name or "massachusetts" in name:
        hints.append("ma")
    if "colorado" in name or "denver" in name or "boulder" in name:
        hints.append("co")
    if "new york" in name or "nyc" in name:
        hints.append("ny")
    # Always try CO first in this codebase, plus a few common ones.
    default = ["co", "il", "ma", "ny", "ca", "tx", "fl"]
    for d in default:
        if d not in hints:
            hints.append(d)
    return hints


# ---------------------------------------------------------------------------
# Step 3: HR salary page
# ---------------------------------------------------------------------------

class _LinkExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self._href: Optional[str] = None
        self._text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        if tag.lower() == "a":
            for k, v in attrs:
                if k.lower() == "href" and v:
                    self._href = v
                    self._text_parts = []
                    return

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._href is not None:
            text = " ".join(self._text_parts).strip()
            self.links.append((self._href, text))
            self._href = None
            self._text_parts = []

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._text_parts.append(data)


def extract_links(html: str, base_url: str) -> list[tuple[str, str]]:
    """Return [(absolute_url, anchor_text), ...]."""
    p = _LinkExtractor()
    try:
        p.feed(html)
    except Exception:  # noqa: BLE001
        return []
    out: list[tuple[str, str]] = []
    for href, text in p.links:
        if not href or href.startswith(("#", "javascript:", "mailto:")):
            continue
        try:
            absolute = urljoin(base_url, href)
        except Exception:  # noqa: BLE001
            continue
        out.append((absolute, text))
    return out


def _score_with(keywords: dict[str, int], url: str, text: str) -> int:
    haystack = f"{url} {text}".lower()
    score = 0
    for kw, pts in keywords.items():
        if kw in haystack:
            score += pts
    return score


def score_hr_link(url: str, text: str) -> int:
    """Combined salary+CBA scorer (kept for back-compat / tests)."""
    return _score_with(_HR_KEYWORDS, url, text)


def score_salary_link(url: str, text: str) -> int:
    return _score_with(_SALARY_KEYWORDS, url, text)


def score_cba_link(url: str, text: str) -> int:
    return _score_with(_CBA_KEYWORDS, url, text)


def _has_salary_signal(html: str) -> bool:
    h = (html or "").lower()
    return any(kw in h for kw in ("salary schedule", "pay schedule", "step and lane", "pay scale"))


def _has_cba_signal(html: str) -> bool:
    h = (html or "").lower()
    return any(kw in h for kw in (
        "negotiated agreement", "master agreement", "collective bargaining",
        "association agreement", "union agreement",
    ))


def _find_page(
    website_url: str,
    session: requests.Session,
    cache: _Cache,
    scorer,
    fallback_paths: Iterable[str],
) -> str:
    if not website_url:
        return ""
    status, final, html = cache.get(website_url, session)
    if status != 200 or not html:
        return ""
    links = extract_links(html, final)
    scored = [(scorer(u, t), u) for u, t in links]
    scored = [(s, u) for s, u in scored if s > 0]
    scored.sort(key=lambda x: -x[0])
    for _score, url in scored[:5]:
        st, _f, body = cache.get(url, session)
        if st == 200 and body:
            return url
    for path in fallback_paths:
        candidate = urljoin(final, path)
        st, _f, body = cache.get(candidate, session)
        if st == 200 and body:
            return candidate
    return ""


def find_salary_page(website_url: str, session: requests.Session, cache: _Cache) -> str:
    return _find_page(website_url, session, cache, score_salary_link, _SALARY_FALLBACK_PATHS)


def find_cba_page(website_url: str, session: requests.Session, cache: _Cache) -> str:
    return _find_page(website_url, session, cache, score_cba_link, _CBA_FALLBACK_PATHS)


def find_hr_page(
    website_url: str,
    session: requests.Session,
    cache: _Cache,
) -> str:
    """Back-compat: returns the salary page (preferred) or CBA page if no salary."""
    salary = find_salary_page(website_url, session, cache)
    if salary:
        return salary
    return find_cba_page(website_url, session, cache)


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------

def discover_district(
    district: str,
    session: Optional[requests.Session] = None,
    cache: Optional[_Cache] = None,
) -> dict[str, str]:
    """Run the full discovery pipeline for one district. Returns a row dict."""
    session = session or _make_session()
    cache = cache or _Cache()
    deadline = time.monotonic() + PER_DISTRICT_TIMEOUT

    row = {k: "" for k in CSV_HEADER}
    row["district"] = district
    row["coli_index"] = "100"
    row["confidence"] = "none"

    def _timed_out() -> bool:
        return time.monotonic() > deadline

    # Step 1 — website
    try:
        if _timed_out():
            return row
        domain, website = find_website(district, session, cache)
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] {district}: website discovery failed: {exc}", file=sys.stderr)
        domain, website = "", ""
    if not website:
        return row  # confidence stays "none"
    row["domain"] = domain
    row["website_url"] = website

    # Step 2 — portal
    portal_type = ""
    if not _timed_out():
        _s, _f, html = cache.get(website, session)
        ptype, purl = detect_portal_in_html(html or "")
        if ptype:
            portal_type = ptype
            if ptype == "diligent":
                row["diligent_url"] = purl
            elif ptype == "boardbook":
                row["boardbook_url"] = purl
            elif ptype == "boarddocs":
                row["boarddocs_url"] = purl
    if not portal_type and not _timed_out():
        bd = probe_boarddocs(district, guess_state_codes(district), session, cache)
        if bd:
            portal_type = "boarddocs"
            row["boarddocs_url"] = bd
    row["portal_type"] = portal_type

    # Step 3a — salary schedule page
    salary_url = ""
    if not _timed_out():
        try:
            salary_url = find_salary_page(website, session, cache)
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] {district}: salary-page discovery failed: {exc}", file=sys.stderr)
    row["hr_salary_url"] = salary_url

    # Step 3b — CBA / negotiated agreements page
    cba_url = ""
    if not _timed_out():
        try:
            cba_url = find_cba_page(website, session, cache)
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] {district}: CBA-page discovery failed: {exc}", file=sys.stderr)

    # Same-page combined detection: if salary and CBA discovery returned different
    # pages but one of them contains both signals, prefer the combined page for both.
    for candidate in (salary_url, cba_url):
        if not candidate:
            continue
        _st, _f, body = cache.get(candidate, session)
        if body and _has_salary_signal(body) and _has_cba_signal(body):
            if not salary_url:
                salary_url = candidate
                row["hr_salary_url"] = salary_url
            if not cba_url:
                cba_url = candidate
            break
    # If salary was found but CBA wasn't, check whether the salary page itself is combined.
    if salary_url and not cba_url:
        _st, _f, body = cache.get(salary_url, session)
        if body and _has_cba_signal(body):
            cba_url = salary_url
    # And vice versa.
    if cba_url and not salary_url:
        _st, _f, body = cache.get(cba_url, session)
        if body and _has_salary_signal(body):
            salary_url = cba_url
            row["hr_salary_url"] = salary_url

    row["cba_url"] = cba_url

    # Confidence
    have_portal = bool(portal_type)
    have_salary = bool(salary_url)
    have_cba = bool(cba_url)
    if have_portal and have_salary and have_cba:
        row["confidence"] = "high"
    elif domain and (have_salary or have_cba or have_portal):
        row["confidence"] = "medium"
    elif domain:
        row["confidence"] = "low"
    else:
        row["confidence"] = "none"
    return row


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def write_row(row: dict[str, str], out: io.TextIOBase) -> None:
    w = csv.DictWriter(out, fieldnames=CSV_HEADER, quoting=csv.QUOTE_MINIMAL)
    w.writerow(row)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Discover district website / portal / HR page.")
    parser.add_argument("district", nargs="?", help="District name (use --file for batch).")
    parser.add_argument("--file", help="Path to file with one district name per line.")
    parser.add_argument("--no-header", action="store_true", help="Skip CSV header row.")
    args = parser.parse_args(argv)

    if not args.district and not args.file:
        parser.error("Provide a district name or --file")

    names: list[str] = []
    if args.file:
        with open(args.file, "r", encoding="utf-8") as f:
            for line in f:
                stripped = line.strip()
                if stripped:
                    names.append(stripped)
    else:
        names.append(args.district)

    out = sys.stdout
    if not args.no_header:
        out.write(",".join(CSV_HEADER) + "\n")

    session = _make_session()
    cache = _Cache()
    for name in names:
        try:
            row = discover_district(name, session=session, cache=cache)
        except Exception as exc:  # noqa: BLE001
            print(f"[error] {name}: {exc}", file=sys.stderr)
            row = {k: "" for k in CSV_HEADER}
            row["district"] = name
            row["coli_index"] = "100"
            row["confidence"] = "none"
        write_row(row, out)
        out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
