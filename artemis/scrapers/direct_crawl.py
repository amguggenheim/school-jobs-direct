"""Artemis — Direct website crawl scraper.

Finds HR/Employment pages on district websites and downloads any PDFs
linked from those pages. One level of depth only (HR page → linked
subpage → PDFs). Uses requests + BeautifulSoup; no JavaScript required.

Respects robots.txt via urllib.robotparser.

CMS shortcuts:
  Edlio/SharpSchool — many districts store PDFs on a CDN at a predictable
    path: https://{cdn}.sharpschool.com/UserFiles/Servers/Server_{id}/File/
    The CDN hostname and server ID appear in the homepage HTML.  Artemis
    bypasses the JS-rendered pages entirely and probes common salary
    subdirectories on the CDN directly.

  Finalsite — PDFs are at https://resources.finalsite.net/files/v{n}/{hash}/
    Links are embedded in the static HTML so the standard crawl finds them
    automatically once we reach the correct HR sub-page.
"""
from __future__ import annotations

import logging
import os
import random
import re
import threading
import time
import urllib.parse
import urllib.robotparser
from pathlib import Path
from typing import Optional

import requests
from bs4 import BeautifulSoup

try:
    from playwright.sync_api import sync_playwright
    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    PLAYWRIGHT_AVAILABLE = False

from artemis.config import DIRECT_DELAY_S, VAULT_ROOT, MIN_DOWNLOAD_SCORE, PLAYWRIGHT_ARGS, USER_AGENTS
from artemis.utils import safe_slug, scorer
from artemis.utils.downloader import download_pdf
from artemis.utils.manifest import Manifest
from artemis.utils.logger import log_error

logger = logging.getLogger("artemis")

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

# ---------------------------------------------------------------------------
# Edlio / SharpSchool CMS detection
# ---------------------------------------------------------------------------

# Matches embedded CDN URLs that reveal the server ID. Edlio has migrated
# backends multiple times; current and historic patterns include:
#   https://cdnsm5-ss20.sharpschool.com/UserFiles/Servers/Server_3217444/
#   https://cdn-static.edliostatic.com/UserFiles/Servers/Server_NNNN/
#   https://[district-slug].edliostatic.com/UserFiles/Servers/Server_NNNN/
#   https://[district-slug]-ss[NN].schoolblocks.com/UserFiles/Servers/...
_EDLIO_CDN_RE = re.compile(
    r"https?://("
    r"(?:cdn[a-z0-9\-]*\.|[a-z0-9\-]+\.)?"
    r"(?:sharpschool|edlio|edliostatic|schoolblocks)\.(?:com|net)"
    r")/UserFiles/Servers/Server_(\d+)/",
    re.IGNORECASE,
)

# Common salary-related subdirectories to probe on Edlio CDN servers
_EDLIO_SALARY_DIRS = [
    "File/hr/",
    "File/human-resources/",
    "File/humanresources/",
    "File/salary/",
    "File/salary-schedules/",
    "File/salaries/",
    "File/certified-salary/",
    "File/licensed/",
    "File/policies/",
    "File/About/hr/",
    "File/about/human-resources/",
    "File/staff/",
    "File/employees/",
    "File/compensation/",
    "File/contracts/",
    "File/agreements/",
    "File/negotiations/",
    "File/cba/",
    "File/teacher-resources/",
    "File/departments/hr/",
]

# Link text / href patterns that indicate HR pages
_HR_PATTERNS = [
    "human resources", "hr", "employment", "careers",
    "jobs", "staff", "salary", "compensation", "benefits",
    "departments", "our team", "work for us", "join our team",
    "certified staff", "licensed staff", "teacher resources",
    "negotiated", "agreements", "contracts", "labor relations",
]

# Keywords that suggest a sub-page is worth crawling for salary/CBA PDFs.
# Used only for HTML sub-page navigation — NOT for PDF filtering (scorer handles that).
_CONTENT_KEYWORDS = [
    "salary", "compensation", "benefits", "cba", "agreement",
    "negotiated", "collective", "certified", "licensed",
    "pay", "staff", "personnel", "schedule",
    "contract", "bargaining", "master agreement", "stipend",
    "wage", "teacher pay", "placement", "lane",
]


# Per-domain request budget tracker — reset by discover() at start.
# Tracks {netloc: count} for the current run. Tunable via env var so
# operators can dial in based on observed throttle behavior.
_REQUEST_BUDGET_DEFAULT = int(os.environ.get("ARTEMIS_DIRECT_BUDGET", "60"))
_request_count_by_domain: dict[str, int] = {}


def _reset_request_budget() -> None:
    """Clear the per-domain request counter. Called by discover() at start."""
    _request_count_by_domain.clear()


def _consume_request_budget(url: str) -> bool:
    """Return True if the request is within the per-domain budget; False
    if budget is exhausted (caller should suppress the request).

    Counts EVERY successful or failed fetch attempt per netloc. Once a
    domain hits its budget, further fetches in the same discover() call
    are suppressed at the warning log level.
    """
    try:
        netloc = urllib.parse.urlparse(url).netloc.lower()
    except Exception:
        return True
    if not netloc:
        return True
    n = _request_count_by_domain.get(netloc, 0) + 1
    _request_count_by_domain[netloc] = n
    return n <= _REQUEST_BUDGET_DEFAULT


def _robots_allows(base_url: str, path: str) -> bool:
    try:
        rp = urllib.robotparser.RobotFileParser()
        rp.set_url(urllib.parse.urljoin(base_url, "/robots.txt"))
        rp.read()
        return rp.can_fetch(_HEADERS["User-Agent"], urllib.parse.urljoin(base_url, path))
    except Exception:
        return True  # if robots.txt unreadable, proceed


def _is_pdf_link(href: str) -> bool:
    lower = href.lower()
    if lower.endswith(".pdf"):
        return True
    # Match query-string PDF indicators precisely. The previous loose
    # `"pdf" in query` flagged URLs like `?sort=pdf_view`, `?format=pdf` (which
    # IS a PDF endpoint), and `?ref=pdfshare` (NOT a PDF). Restrict to:
    #   - .pdf as the value of any param (file=foo.pdf, download=x.pdf)
    #   - format/type/output=pdf (canonical PDF-export hints)
    #   - filename=*.pdf
    query = urllib.parse.urlparse(href).query.lower()
    if query:
        params = urllib.parse.parse_qs(query)
        for k, vs in params.items():
            for v in vs:
                if v.endswith(".pdf"):
                    return True
                if k in ("format", "type", "output", "mimetype") and v == "pdf":
                    return True
    # Streaming PDF endpoints (Mesa County SD51 and similar CMS portals)
    if re.search(r"displayfile\.aspx", lower):
        return True
    # Finalsite resource-manager — serves PDFs at /fs/resource-manager/view/{uuid}
    if "/fs/resource-manager/view/" in lower:
        return True
    return False


def _extract_year(text: str) -> str:
    """Extract a 4-digit school-related year (2015–2030) from a URL or filename."""
    m = re.search(r"\b(20(?:1[5-9]|2[0-9]))\b", text)
    return m.group(1) if m else ""


def _is_hr_link(href: str, text: str) -> bool:
    combined = (href + " " + text).lower()
    return any(pat in combined for pat in _HR_PATTERNS)


def _is_salary_link(href: str, text: str) -> bool:
    combined = (href + " " + text).lower()
    return any(kw in combined for kw in _CONTENT_KEYWORDS)


def _same_domain(url: str, base_netloc: str) -> bool:
    """Return True if url is on the same domain or a subdomain of base_netloc.

    Fixes the strict netloc-equality bug that blocked hr.district.org when the
    district website_url was www.district.org.
    """
    netloc = urllib.parse.urlparse(url).netloc.lower()
    base = base_netloc.lower()
    # Strip leading www. from base for subdomain comparison
    bare_base = base[4:] if base.startswith("www.") else base
    return netloc == base or netloc.endswith("." + bare_base)


def _fetch_html_with_url(
    url: str, session: requests.Session, retries: int = 2
) -> tuple[Optional[str], Optional[str]]:
    """Fetch HTML and return (text, final_url) tuple.

    final_url reflects the post-redirect URL (resp.url). Returns (None, None) on
    final failure. Logs a WARNING (not DEBUG) when the retry loop is exhausted
    so silently broken HR pages are visible to admins.
    """
    # Per-domain request budget — at 50-state scale, an unmetered crawl
    # looks like a DDoS to a small district's webmaster, and we have no
    # admin email to apologize when an individual district IP-bans us.
    # The cap fires only when a single discover() call hammers one domain
    # past the budget. Configurable via ARTEMIS_DIRECT_BUDGET env var
    # (default 60); reset to 0 at the start of each discover() run.
    if not _consume_request_budget(url):
        logger.warning(
            "Direct fetch suppressed (per-domain budget exhausted): %s",
            url[:120],
        )
        return None, None
    last_status: Optional[int] = None
    last_exc_class: str = ""
    for attempt in range(retries + 1):
        try:
            from artemis.utils.rate_limiter import politely
            politely(url)
            resp = session.get(url, headers=_HEADERS, timeout=15)
            last_status = getattr(resp, "status_code", None)
            resp.raise_for_status()
            raw_final = getattr(resp, "url", None)
            final_url = raw_final if isinstance(raw_final, str) and raw_final else url
            return resp.text, final_url
        except Exception as exc:
            last_exc_class = type(exc).__name__
            # Capture status code from HTTPError if present
            inner_resp = getattr(exc, "response", None)
            if inner_resp is not None:
                last_status = getattr(inner_resp, "status_code", last_status)
            if attempt < retries:
                wait = 2 ** attempt
                logger.debug("Direct fetch retry %d/%d after %.0fs: %s (%s)",
                             attempt + 1, retries, wait, url[:80], exc)
                time.sleep(wait)
            else:
                logger.warning(
                    "Direct fetch failed after %d attempts: %s (status=%s, exc=%s)",
                    retries + 1, url[:120], last_status, last_exc_class,
                )
    return None, None


def _fetch_html(url: str, session: requests.Session, retries: int = 2) -> Optional[str]:
    """Backwards-compatible wrapper that returns only the HTML body."""
    html, _ = _fetch_html_with_url(url, session, retries=retries)
    return html


def _detect_finalsite(url: str, html: Optional[str]) -> bool:
    """Return True if the URL or early HTML hints at a Finalsite-rendered page."""
    if "/fs/" in url.lower() or "finalsite" in url.lower():
        return True
    if html and ("data-fs-" in html[:5000].lower() or "finalsite" in html[:5000].lower()):
        return True
    return False


_PW_LOCK = threading.Lock()
_PW_INSTANCE = None  # Playwright object from sync_playwright().start()
_PW_BROWSER = None   # Chromium browser instance


def _get_pw_browser():
    """Return the shared module-level Chromium instance, creating it on demand.

    Spinning up Chromium per page render OOM-kills Render workers (~256MB
    each, dozens of districts × multiple pages per district). One instance
    per Artemis process; new contexts per page (cheap). Closed via
    `close_pw_browser()` at end of run.
    """
    global _PW_INSTANCE, _PW_BROWSER
    with _PW_LOCK:
        if _PW_BROWSER is None:
            if not PLAYWRIGHT_AVAILABLE:
                return None
            try:
                _PW_INSTANCE = sync_playwright().start()
                _PW_BROWSER = _PW_INSTANCE.chromium.launch(args=PLAYWRIGHT_ARGS)
                logger.info("Artemis: Playwright Chromium singleton started")
            except Exception as exc:
                logger.warning("Failed to start Playwright singleton: %s", exc)
                _PW_INSTANCE = None
                _PW_BROWSER = None
                return None
        return _PW_BROWSER


def close_pw_browser() -> None:
    """Tear down the shared Playwright singleton. Call at end of Artemis run."""
    global _PW_INSTANCE, _PW_BROWSER
    with _PW_LOCK:
        try:
            if _PW_BROWSER is not None:
                _PW_BROWSER.close()
        except Exception:
            pass
        try:
            if _PW_INSTANCE is not None:
                _PW_INSTANCE.stop()
        except Exception:
            pass
        _PW_BROWSER = None
        _PW_INSTANCE = None


def _render_with_playwright(
    url: str,
    timeout_ms: Optional[int] = None,
    html_hint: Optional[str] = None,
) -> Optional[str]:
    """Render a page with Playwright to execute JavaScript.

    Used for sites like Finalsite where PDFs are dynamically loaded.
    Returns rendered HTML or None on failure.

    Uses a process-level Chromium singleton (see `_get_pw_browser`); each
    call gets its own browser context + page so cookies/state don't leak
    across districts. The browser itself stays alive until `close_pw_browser`
    is called by the orchestrator at end of run.

    Timeout selection: explicit timeout_ms wins. Otherwise Finalsite-detected
    URLs get 30s, others get 15s. On timeout we retry once with the longer
    Finalsite timeout (30s) and log clearly which timeout fired.
    """
    if not PLAYWRIGHT_AVAILABLE:
        logger.debug("Playwright not available, skipping JS render for %s", url[:80])
        return None

    browser = _get_pw_browser()
    if browser is None:
        return None

    is_finalsite = _detect_finalsite(url, html_hint)
    if timeout_ms is None:
        timeout_ms = 30000 if is_finalsite else 15000

    def _attempt(t_ms: int) -> tuple[Optional[str], bool]:
        """Return (html, timed_out). html=None on non-timeout failure."""
        context = None
        try:
            context = browser.new_context(user_agent=random.choice(USER_AGENTS))
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=t_ms)
            time.sleep(1)  # Let JS load PDFs
            html = page.content()
            logger.debug("Playwright rendered (timeout=%dms): %s", t_ms, url[:80])
            return html, False
        except Exception as exc:
            msg = str(exc).lower()
            timed_out = "timeout" in msg or "timed out" in msg
            logger.debug(
                "Playwright render failed (timeout=%dms, timed_out=%s) for %s: %s",
                t_ms, timed_out, url[:80], exc,
            )
            return None, timed_out
        finally:
            # Always close the context — keeps the browser process alive but
            # frees the page's tab/RAM. Without this we'd accumulate contexts
            # across the run.
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass

    html, timed_out = _attempt(timeout_ms)
    if html is not None:
        return html

    # Retry once with 30s timeout when first attempt timed out at <30s
    if timed_out and timeout_ms < 30000:
        logger.info(
            "Playwright %dms timeout fired, retrying at 30000ms: %s",
            timeout_ms, url[:80],
        )
        html, _ = _attempt(30000)
        if html is not None:
            return html
    return None


# Inherit the canonical relevance vocabulary from the scorer so the two
# stay in lock-step. URL-form variants (hyphens instead of underscores)
# are added for sitemap-specific matching since site URLs use kebab-case.
def _build_sitemap_keywords() -> frozenset[str]:
    from artemis.utils.scorer import _RELEVANCE_KEYWORDS
    keywords = set(_RELEVANCE_KEYWORDS)
    # Add hyphenated URL-form variants of any underscore-form term
    for kw in list(keywords):
        if "_" in kw:
            keywords.add(kw.replace("_", "-"))
    return frozenset(keywords)


_SITEMAP_SALARY_KEYWORDS = _build_sitemap_keywords()


def _parse_sitemap(website_url: str, session: requests.Session,
                   district: str) -> list[dict]:
    """Fetch sitemap.xml and extract PDF URLs containing salary keywords.

    Many district sites have a sitemap.xml that lists every page and PDF,
    often 4-5 levels deep — deeper than our crawl reaches. This is free,
    fast, and finds buried docs.

    Returns list of {url, title} dicts.
    """
    parsed = urllib.parse.urlparse(website_url)
    sitemap_urls = [
        f"{parsed.scheme}://{parsed.netloc}/sitemap.xml",
        f"{parsed.scheme}://{parsed.netloc}/sitemap_index.xml",
    ]

    found: list[dict] = []
    seen: set[str] = set()

    for sitemap_url in sitemap_urls:
        xml = _fetch_html(sitemap_url, session, retries=1)
        if not xml:
            continue

        # Extract <loc> URLs — works for both sitemap index and regular sitemaps
        loc_urls = re.findall(r"<loc>\s*(.*?)\s*</loc>", xml, re.IGNORECASE)

        # If this is a sitemap index, fetch child sitemaps that look HR-related
        child_sitemaps = [u for u in loc_urls if u.endswith(".xml")]
        regular_urls = [u for u in loc_urls if not u.endswith(".xml")]

        # Check child sitemaps for HR-related ones. The previous bare "hr"
        # match hit chronology/chronicle/hours; "file" hit profile/filed;
        # "page" hit nearly every child sitemap. Use anchored variants so the
        # filter actually narrows the search rather than letting almost
        # everything through.
        _SITEMAP_CHILD_KEYWORDS = (
            "/hr.", "/hr-", "/hr/", "_hr.", "_hr-",
            "human-resources", "humanresources",
            "salary", "staff/", "/staff-", "_staff.",
            "employ", "department",
        )
        for child_url in child_sitemaps:
            child_lower = child_url.lower()
            if any(kw in child_lower for kw in _SITEMAP_CHILD_KEYWORDS):
                child_xml = _fetch_html(child_url, session, retries=1)
                if child_xml:
                    regular_urls.extend(
                        re.findall(r"<loc>\s*(.*?)\s*</loc>", child_xml, re.IGNORECASE)
                    )
                time.sleep(DIRECT_DELAY_S)

        # Filter for PDF URLs with salary keywords
        for url in regular_urls:
            url = url.strip()
            if url in seen:
                continue
            seen.add(url)
            url_lower = url.lower()

            # Direct PDF links with salary keywords
            if _is_pdf_link(url):
                if any(kw in url_lower for kw in _SITEMAP_SALARY_KEYWORDS):
                    filename = url.rsplit("/", 1)[-1] if "/" in url else ""
                    found.append({"url": url, "title": urllib.parse.unquote(filename)})

            # HTML pages with salary keywords (will be crawled for PDFs)
            elif any(kw in url_lower for kw in _SITEMAP_SALARY_KEYWORDS):
                found.append({"url": url, "title": ""})

        if found:
            break  # got results from first sitemap, don't try alternatives

    if found:
        logger.info("[%s] Sitemap: found %d salary-related URLs", district, len(found))
    return found


_EDLIO_SITEMAP_KEYWORDS = (
    "salary", "cba", "compensation", "teacher", "certified", "licensed",
    "negotiated", "agreement", "bargaining", "stipend", "wage", "pay",
    "contract",
)


def _edlio_sitemap_probe_paths(
    cdn_host: str, session: requests.Session, _cache: dict
) -> Optional[list[str]]:
    """Try the CDN's sitemap.xml first; return matching probe paths or None.

    Returns a list of subpath strings (relative to base) if the sitemap is
    available and contains salary-keyword URLs. Returns None if sitemap is
    unavailable or yields nothing — caller should fall back to the hardcoded
    list. Cached per-cdn_host in _cache for the duration of the run.
    """
    if cdn_host in _cache:
        return _cache[cdn_host]

    sitemap_url = f"https://{cdn_host}/sitemap.xml"
    xml = _fetch_html(sitemap_url, session, retries=1)
    if not xml:
        _cache[cdn_host] = None
        return None

    locs = re.findall(r"<loc>\s*(.*?)\s*</loc>", xml, re.IGNORECASE)
    matches: list[str] = []
    for loc in locs:
        loc_lower = loc.lower()
        if not any(kw in loc_lower for kw in _EDLIO_SITEMAP_KEYWORDS):
            continue
        # Convert absolute URL on this CDN back into a probe subpath
        parsed = urllib.parse.urlparse(loc)
        if cdn_host.lower() not in parsed.netloc.lower():
            continue
        path = parsed.path
        m = re.search(r"/UserFiles/Servers/Server_\d+/(.+)", path)
        if m:
            sub = m.group(1)
            # Trim to a directory if it looks like a file
            if "." in sub.rsplit("/", 1)[-1]:
                sub = sub.rsplit("/", 1)[0] + "/"
            elif not sub.endswith("/"):
                sub = sub + "/"
            if sub and sub not in matches:
                matches.append(sub)

    _cache[cdn_host] = matches if matches else None
    return _cache[cdn_host]


def _edlio_pdf_links(page_html: str, session: requests.Session) -> list[dict]:
    """Detect Edlio/SharpSchool CMS and crawl CDN UserFiles paths directly.

    Many Edlio district sites render content via JavaScript, making the HR
    sub-pages appear empty to requests.  But the physical PDF files live on
    a SharpSchool CDN server whose hostname and ID are embedded in the
    static homepage HTML.  We extract those and probe known salary-related
    subdirectories directly — no JS required.

    Returns list of {url, title} dicts, same format as _collect_pdf_links().
    Returns [] if the site is not Edlio or no PDFs are found.
    """
    m = _EDLIO_CDN_RE.search(page_html)
    if not m:
        return []

    cdn_host  = m.group(1)   # e.g. cdnsm5-ss20.sharpschool.com
    server_id = m.group(2)   # e.g. 3217444
    base = f"https://{cdn_host}/UserFiles/Servers/Server_{server_id}/"
    logger.info("Edlio CDN detected: %s  Server_%s", cdn_host, server_id)

    # Try sitemap-derived probe paths first; fall back to hardcoded list
    if not hasattr(_edlio_pdf_links, "_sitemap_cache"):
        _edlio_pdf_links._sitemap_cache = {}  # type: ignore[attr-defined]
    sitemap_subs = _edlio_sitemap_probe_paths(
        cdn_host, session, _edlio_pdf_links._sitemap_cache,  # type: ignore[attr-defined]
    )
    probe_subs = sitemap_subs if sitemap_subs else _EDLIO_SALARY_DIRS
    if sitemap_subs:
        logger.info("Edlio CDN sitemap.xml: using %d derived paths", len(sitemap_subs))

    found: list[dict] = []
    for subpath in probe_subs:
        url = base + subpath
        html = _fetch_html(url, session)
        if not html:
            continue
        links = _collect_pdf_links(html, url)
        if links:
            logger.info("[DIRECT_FOUND] Edlio CDN %d PDFs at %s", len(links), url)
            found.extend(links)
        time.sleep(DIRECT_DELAY_S)
    return found


def _extract_page_context(html: str, base_url: str) -> str:
    """Extract a short text snippet describing what the parent page is about.

    Pulls the <title> tag and the URL path slug. The result is fed into
    candidate `snippet` fields so the scorer has signal for PDFs whose own
    titles are opaque (e.g. Westminster's "Educational Support Personnel"
    sitting at `/fs/resource-manager/view/{uuid}` on a /salary-schedules
    page — the title alone fails the relevance gate, but the page context
    "Salary Schedules" rescues it).
    """
    parts: list[str] = []
    try:
        soup = BeautifulSoup(html, "html.parser")
        if soup.title and soup.title.string:
            parts.append(soup.title.string.strip())
    except Exception:
        pass
    # URL path slug — e.g. /departments/financialservices/salary-schedules → "salary schedules"
    try:
        path = urllib.parse.urlparse(base_url).path or ""
        slug = path.replace("-", " ").replace("_", " ").replace("/", " ").strip()
        if slug:
            parts.append(slug)
    except Exception:
        pass
    return " | ".join(p for p in parts if p)[:300]


def _collect_pdf_links(html: str, base_url: str, parent_context: str = "") -> list[dict]:
    """Return all absolute PDF link dicts from a page: {url, title, snippet}.

    No salary pre-filter here — the scorer in run() handles filtering.
    Returning the link text as 'title' lets the scorer pick up phrases like
    "Staff Pay Schedules" on a generic URL (/files/document.pdf) that would
    score zero on URL keywords alone.

    `parent_context` is the page context (title + URL slug) — fed into each
    candidate's `snippet` field so the scorer can rescue opaque-URL PDFs
    whose own titles lack salary keywords but sit on an obviously-salary page.
    """
    soup = BeautifulSoup(html, "html.parser")
    found = []
    for tag in soup.find_all("a", href=True):
        href = tag["href"].strip()
        abs_href = urllib.parse.urljoin(base_url, href)
        if _is_pdf_link(abs_href):
            found.append({
                "url": abs_href,
                "title": tag.get_text(strip=True),
                "snippet": parent_context,
            })
    return found


def discover(
    district: str,
    website_url: str,
    session: Optional[requests.Session] = None,
    hr_salary_url: Optional[str] = None,
) -> list[dict]:
    """Crawl district website for PDF and HTML salary page links without scoring or downloading.

    Returns [{url, title, source}] candidates. Used by
    main.py's unified download pipeline. Includes HTML salary/HR
    hub pages as candidates alongside PDF links.

    If hr_salary_url is provided, crawl directly from that HR/salary page
    instead of discovering from the main website.
    """
    logger.info("[%s] >>> DISCOVER START: %s", district, website_url[:80])
    if not website_url:
        return []

    if session is None:
        session = requests.Session()

    # Reset per-domain request budget at the start of every discover() call.
    # The budget is process-global so paranoid; resetting per-call ensures
    # the next district gets a fresh budget regardless of what the previous
    # one consumed. Set ARTEMIS_DIRECT_BUDGET=200 to relax for big districts.
    _reset_request_budget()

    # If hr_salary_url is provided, start directly from there for faster discovery
    if hr_salary_url and hr_salary_url != website_url:
        logger.info("[%s] Direct discover: starting from HR/salary URL: %s",
                   district, hr_salary_url[:80])
        candidates = []
        hr_html = _fetch_html(hr_salary_url, session)
        if hr_html:
            # Capture page title + URL slug as context — fed into each
            # candidate's snippet so opaque-URL PDFs (Westminster-style
            # `/fs/resource-manager/view/{uuid}`) inherit the salary-page
            # signal and pass the scorer's relevance gate.
            page_ctx = _extract_page_context(hr_html, hr_salary_url)
            # Collect PDFs from salary page
            for item in _collect_pdf_links(hr_html, hr_salary_url, parent_context=page_ctx):
                candidates.append({
                    "url": item["url"],
                    "title": item["title"],
                    "snippet": item.get("snippet", ""),
                    "source": "direct",
                    "year": _extract_year(item["url"]),
                    "filename": item["title"],
                })
            # Try Playwright if page is JS-heavy
            if not candidates and "finalsite" in hr_html.lower():
                logger.info("[%s] HR/salary page is Finalsite, rendering with Playwright", district)
                rendered = _render_with_playwright(hr_salary_url)
                if rendered:
                    rendered_ctx = _extract_page_context(rendered, hr_salary_url) or page_ctx
                    for item in _collect_pdf_links(rendered, hr_salary_url, parent_context=rendered_ctx):
                        candidates.append({
                            "url": item["url"],
                            "title": item["title"],
                            "snippet": item.get("snippet", ""),
                            "source": "direct",
                            "year": _extract_year(item["url"]),
                            "filename": item["title"],
                        })
            if candidates:
                logger.info("[%s] Direct discover from HR URL: %d PDFs found",
                           district, len(candidates))
                return candidates
            # Fall back to standard discovery if HR URL yielded nothing
            logger.info("[%s] No PDFs from HR URL, falling back to standard discovery", district)
        website_url_to_crawl = website_url
    else:
        website_url_to_crawl = website_url

    html, final_url = _fetch_html_with_url(website_url_to_crawl, session)
    if not html:
        logger.debug("[%s] Direct discover: could not fetch home page", district)
        return []

    # Honor cross-domain redirects (district migrated, e.g. westminsterpublicschools.org → wps.org)
    effective_url = final_url or website_url_to_crawl
    requested_netloc = urllib.parse.urlparse(website_url_to_crawl).netloc.lower()
    final_netloc = urllib.parse.urlparse(effective_url).netloc.lower()
    if final_netloc and requested_netloc and final_netloc != requested_netloc:
        # Same registrable domain (just www. ↔ apex)?  Don't warn.
        bare_req = requested_netloc[4:] if requested_netloc.startswith("www.") else requested_netloc
        bare_fin = final_netloc[4:] if final_netloc.startswith("www.") else final_netloc
        if bare_req != bare_fin:
            logger.warning(
                "[%s] Domain migration detected: %s → %s (CSV may be stale)",
                district, requested_netloc, final_netloc,
            )

    soup = BeautifulSoup(html, "html.parser")
    parsed_base = urllib.parse.urlparse(effective_url)

    hr_links: list[str] = []
    for tag in soup.find_all("a", href=True):
        href = tag["href"].strip()
        text = tag.get_text(strip=True)
        abs_href = urllib.parse.urljoin(effective_url, href)
        if abs_href.startswith("http") and _is_hr_link(abs_href, text):
            hr_links.append(abs_href)

    # `dict.fromkeys` preserves first-seen order so the cap-at-10 is deterministic
    # across runs. Set comprehension here loses iteration order, which made the
    # same district dig different sub-trees on consecutive runs.
    hr_links = list(dict.fromkeys(
        l for l in hr_links if _same_domain(l, parsed_base.netloc)
    ))[:10]

    logger.info("[%s] Direct discover: %d HR pages found", district, len(hr_links))

    # url -> {"title": str, "snippet": str (parent page context)}
    # Carrying snippet through dedup lets opaque-URL PDFs inherit the
    # signal of the page they were found on (e.g. PDFs found on a
    # /salary-schedules page get "Salary Schedules" as snippet, which
    # is enough to clear the scorer's relevance gate).
    pdf_links: dict[str, dict] = {}
    html_candidates: list[dict] = []
    seen_html_urls: set[str] = set()

    home_ctx = _extract_page_context(html, effective_url)
    for item in _collect_pdf_links(html, effective_url, parent_context=home_ctx):
        pdf_links.setdefault(item["url"], {"title": item["title"], "snippet": item.get("snippet", "")})

    visited: set[str] = {effective_url, website_url}
    for hr_url in hr_links:
        if not _robots_allows(effective_url, urllib.parse.urlparse(hr_url).path):
            logger.debug("[%s] robots.txt blocked: %s", district, hr_url)
            continue
        time.sleep(DIRECT_DELAY_S)
        hr_html = _fetch_html(hr_url, session)
        if not hr_html:
            logger.info("[%s] >>> HR page fetch failed: %s", district, hr_url[:80])
            continue
        visited.add(hr_url)
        logger.info("[%s] >>> Crawling HR page: %s", district, hr_url[:80])
        hr_ctx = _extract_page_context(hr_html, hr_url)
        # Snapshot pdf_links count BEFORE this page's processing so the Finalsite
        # fallback can tell whether *this* page (vs an earlier one) yielded zero.
        pdf_links_before = len(pdf_links)
        for item in _collect_pdf_links(hr_html, hr_url, parent_context=hr_ctx):
            pdf_links.setdefault(item["url"], {"title": item["title"], "snippet": item.get("snippet", "")})

        # If THIS page added no PDFs and appears JS-heavy (Finalsite), try Playwright
        if len(pdf_links) == pdf_links_before and (
            "finalsite" in hr_html.lower() or "resources.finalsite.net" in hr_html.lower()
        ):
            logger.info("[%s] Finalsite CMS detected in HR page, rendering with Playwright: %s",
                        district, hr_url[:80])
            rendered = _render_with_playwright(hr_url)
            if rendered:
                rendered_ctx = _extract_page_context(rendered, hr_url) or hr_ctx
                for item in _collect_pdf_links(rendered, hr_url, parent_context=rendered_ctx):
                    pdf_links.setdefault(item["url"], {"title": item["title"], "snippet": item.get("snippet", "")})

        hr_soup = BeautifulSoup(hr_html, "html.parser")
        for tag in hr_soup.find_all("a", href=True):
            sub_href = urllib.parse.urljoin(hr_url, tag["href"].strip())
            sub_text = tag.get_text(strip=True)
            if (
                sub_href not in visited
                and _same_domain(sub_href, parsed_base.netloc)
                and _is_salary_link(sub_href, sub_text)
                and not _is_pdf_link(sub_href)
            ):
                logger.info("[%s] >>> Salary sub-page detected: %s", district, sub_href[:80])
                # Capture the salary/HR sub-page itself as an HTML candidate
                if sub_href not in seen_html_urls:
                    html_candidates.append({
                        "url": sub_href,
                        "title": sub_text or "Salary/HR Portal",
                        "source": "direct",
                        "year": None,
                        "filename": None,
                    })
                    seen_html_urls.add(sub_href)

                time.sleep(DIRECT_DELAY_S)
                sub_html = _fetch_html(sub_href, session)
                sub_ctx = _extract_page_context(sub_html, sub_href) if sub_html else ""
                collected = _collect_pdf_links(sub_html, sub_href, parent_context=sub_ctx) if sub_html else []
                if not collected:
                    # Try Playwright if standard fetch yields no PDFs
                    logger.debug("[%s] No PDFs on %s, trying Playwright...", district, sub_href[:80])
                    rendered = _render_with_playwright(sub_href)
                    if rendered:
                        sub_html = rendered
                        sub_ctx = _extract_page_context(sub_html, sub_href) or sub_ctx
                        collected = _collect_pdf_links(sub_html, sub_href, parent_context=sub_ctx)
                        logger.info("[%s] Playwright found %d PDFs on: %s", district, len(collected), sub_href[:80])
                for item in collected:
                    pdf_links.setdefault(item["url"], {"title": item["title"], "snippet": item.get("snippet", "")})

                # Level 3: follow salary links one level deeper.
                # Parse + iterate ONCE per sub-page (not once per PDF found).
                if sub_html:
                    sub_soup = BeautifulSoup(sub_html, "html.parser")
                    for deep_tag in sub_soup.find_all("a", href=True):
                        deep_href = urllib.parse.urljoin(sub_href, deep_tag["href"].strip())
                        deep_text = deep_tag.get_text(strip=True)
                        if (
                            deep_href not in visited
                            and _same_domain(deep_href, parsed_base.netloc)
                            and _is_salary_link(deep_href, deep_text)
                            and not _is_pdf_link(deep_href)
                        ):
                            # Capture deeper salary page as HTML candidate
                            if deep_href not in seen_html_urls:
                                html_candidates.append({
                                    "url": deep_href,
                                    "title": deep_text or "Salary/HR Portal",
                                    "source": "direct",
                                    "year": None,
                                    "filename": None,
                                })
                                seen_html_urls.add(deep_href)

                            time.sleep(DIRECT_DELAY_S)
                            deep_html = _fetch_html(deep_href, session)
                            if deep_html:
                                deep_ctx = _extract_page_context(deep_html, deep_href)
                                for deep_item in _collect_pdf_links(deep_html, deep_href, parent_context=deep_ctx):
                                    pdf_links.setdefault(
                                        deep_item["url"],
                                        {"title": deep_item["title"], "snippet": deep_item.get("snippet", "")},
                                    )
                            visited.add(deep_href)
                visited.add(sub_href)

    edlio_links = _edlio_pdf_links(html, session)
    for item in edlio_links:
        pdf_links.setdefault(
            item["url"],
            {"title": item.get("title", ""), "snippet": item.get("snippet", "")},
        )

    # Sitemap.xml — finds PDFs buried 4-5 levels deep that the crawl misses
    sitemap_links = _parse_sitemap(website_url, session, district)
    for item in sitemap_links:
        url = item["url"]
        if _is_pdf_link(url):
            pdf_links.setdefault(url, {"title": item.get("title", ""), "snippet": ""})
        elif url not in seen_html_urls:
            # HTML salary page from sitemap — crawl it for PDFs
            time.sleep(DIRECT_DELAY_S)
            page_html = _fetch_html(url, session)
            if page_html:
                page_ctx = _extract_page_context(page_html, url)
                for pitem in _collect_pdf_links(page_html, url, parent_context=page_ctx):
                    pdf_links.setdefault(
                        pitem["url"],
                        {"title": pitem["title"], "snippet": pitem.get("snippet", "")},
                    )
            seen_html_urls.add(url)

    logger.info("[%s] Direct discover: %d PDF links + %d HTML pages found",
                district, len(pdf_links), len(html_candidates))
    candidates = []
    for url, info in pdf_links.items():
        year_str = _extract_year(url)
        path = urllib.parse.urlparse(url).path
        filename = path.split("/")[-1] if path else ""
        candidates.append({
            "url": url,
            "title": info.get("title", ""),
            "snippet": info.get("snippet", ""),
            "source": "direct",
            "year": year_str,
            "filename": filename,
        })
    # Append HTML salary/HR pages — scorer will filter irrelevant ones
    for hc in html_candidates:
        if hc["url"] not in pdf_links:
            candidates.append({
                "url": hc["url"],
                "title": hc["title"],
                "snippet": "Salary/HR page on district website",
                "source": "direct",
                "year": hc.get("year") or "",
                "filename": hc.get("filename") or "",
            })
    return candidates


def run(district: str, website_url: str, manifest: Manifest) -> dict:
    """Run direct crawl for one district. Returns {downloaded, errors, best_score}."""
    if not website_url:
        return {"downloaded": 0, "errors": 0, "best_score": 0}

    counts = {"downloaded": 0, "errors": 0, "best_score": 0}
    best_score = 0
    dest_dir = VAULT_ROOT / safe_slug(district) / "direct"
    session = requests.Session()

    pdf_links = discover(district, website_url, session)

    for item in pdf_links:
        url = item["url"]
        link_title = item.get("title", "")
        year = item.get("year", "") or _extract_year(url)
        filename = item.get("filename", "")
        s = scorer.score(url, filename=filename, title=link_title, district=district, year=year)
        if s < MIN_DOWNLOAD_SCORE:
            logger.info("[%s] [DISCARDED_NOISE] Direct score=%d (<%d): %s",
                        district, s, MIN_DOWNLOAD_SCORE, (link_title or url)[:80])
            continue
        best_score = max(best_score, s)
        logger.info("[%s] [DIRECT_FOUND] score=%d  %s", district, s, (link_title or url)[:80])
        try:
            ok = download_pdf(
                url=url,
                district=district,
                source="direct",
                dest_dir=dest_dir,
                manifest=manifest,
                date_str="unknown",
                session=session,
            )
            if ok:
                counts["downloaded"] += 1
        except Exception as exc:
            log_error(logger, district, "direct", url, str(exc))
            counts["errors"] += 1

    counts["best_score"] = best_score
    return counts


