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
import random
import re
import time
import urllib.parse
import urllib.robotparser
from pathlib import Path
from typing import Optional

import requests
from bs4 import BeautifulSoup

from artemis.config import DIRECT_DELAY_S, VAULT_ROOT, MIN_DOWNLOAD_SCORE
from artemis.utils import safe_slug, scorer
from artemis.utils.downloader import download_pdf
from artemis.utils.manifest import Manifest
from artemis.utils.logger import log_error

logger = logging.getLogger("artemis")

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

# ---------------------------------------------------------------------------
# Edlio / SharpSchool CMS detection
# ---------------------------------------------------------------------------

# Matches embedded CDN URLs that reveal the server ID, e.g.:
#   https://cdnsm5-ss20.sharpschool.com/UserFiles/Servers/Server_3217444/
_EDLIO_CDN_RE = re.compile(
    r"https?://(cdn[a-z0-9\-]+\.(?:sharpschool|edlio)\.(?:com|net))"
    r"/UserFiles/Servers/Server_(\d+)/",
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
]

# Link text / href patterns that indicate HR pages
_HR_PATTERNS = [
    "human resources", "hr", "employment", "careers",
    "jobs", "staff", "salary", "compensation", "benefits",
]

# Keywords that suggest a sub-page is worth crawling for salary/CBA PDFs.
# Used only for HTML sub-page navigation — NOT for PDF filtering (scorer handles that).
_CONTENT_KEYWORDS = [
    "salary", "compensation", "benefits", "cba", "agreement",
    "negotiated", "collective", "certified", "licensed",
    "pay", "staff", "personnel", "schedule",
]


def _robots_allows(base_url: str, path: str) -> bool:
    try:
        rp = urllib.robotparser.RobotFileParser()
        rp.set_url(urllib.parse.urljoin(base_url, "/robots.txt"))
        rp.read()
        return rp.can_fetch(_HEADERS["User-Agent"], urllib.parse.urljoin(base_url, path))
    except Exception:
        return True  # if robots.txt unreadable, proceed


def _is_pdf_link(href: str) -> bool:
    return href.lower().endswith(".pdf") or "pdf" in urllib.parse.urlparse(href).query.lower()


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


def _fetch_html(url: str, session: requests.Session) -> Optional[str]:
    try:
        resp = session.get(url, headers=_HEADERS, timeout=15)
        resp.raise_for_status()
        return resp.text
    except Exception:
        return None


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

    found: list[dict] = []
    for subpath in _EDLIO_SALARY_DIRS:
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


def _collect_pdf_links(html: str, base_url: str) -> list[dict]:
    """Return all absolute PDF link dicts from a page: {url, title}.

    No salary pre-filter here — the scorer in run() handles filtering.
    Returning the link text as 'title' lets the scorer pick up phrases like
    "Staff Pay Schedules" on a generic URL (/files/document.pdf) that would
    score zero on URL keywords alone.
    """
    soup = BeautifulSoup(html, "html.parser")
    found = []
    for tag in soup.find_all("a", href=True):
        href = tag["href"].strip()
        abs_href = urllib.parse.urljoin(base_url, href)
        if _is_pdf_link(abs_href):
            found.append({"url": abs_href, "title": tag.get_text(strip=True)})
    return found


def run(district: str, website_url: str, manifest: Manifest) -> dict:
    """Run direct crawl for one district. Returns {downloaded, errors, best_score}."""
    if not website_url:
        return {"downloaded": 0, "errors": 0, "best_score": 0}

    counts = {"downloaded": 0, "errors": 0, "best_score": 0}
    best_score = 0
    dest_dir = VAULT_ROOT / safe_slug(district) / "direct"
    session = requests.Session()

    # ----------------------------------------------------------------
    # Step 1: Fetch the district home page and find HR/Employment links
    # ----------------------------------------------------------------
    html = _fetch_html(website_url, session)
    if not html:
        logger.debug("[%s] Direct: could not fetch home page", district)
        return counts

    soup = BeautifulSoup(html, "html.parser")
    hr_links: list[str] = []
    for tag in soup.find_all("a", href=True):
        href = tag["href"].strip()
        text = tag.get_text(strip=True)
        abs_href = urllib.parse.urljoin(website_url, href)
        if abs_href.startswith("http") and _is_hr_link(abs_href, text):
            hr_links.append(abs_href)

    # Deduplicate, keep same domain or subdomain only
    parsed_base = urllib.parse.urlparse(website_url)
    hr_links = list({
        l for l in hr_links
        if _same_domain(l, parsed_base.netloc)
    })[:10]  # cap at 10 HR pages

    logger.info("[%s] Direct: %d HR/employment pages found", district, len(hr_links))

    # pdf_links: url → link_text (dedup by URL; first title seen wins)
    pdf_links: dict[str, str] = {}
    for item in _collect_pdf_links(html, website_url):
        pdf_links.setdefault(item["url"], item["title"])

    # ----------------------------------------------------------------
    # Step 2: Visit each HR page (and one sub-level) for PDF links
    # ----------------------------------------------------------------
    visited: set[str] = {website_url}
    for hr_url in hr_links:
        if not _robots_allows(website_url, urllib.parse.urlparse(hr_url).path):
            logger.debug("[%s] robots.txt blocked: %s", district, hr_url)
            continue

        time.sleep(DIRECT_DELAY_S)
        hr_html = _fetch_html(hr_url, session)
        if not hr_html:
            continue
        visited.add(hr_url)

        # Collect PDFs from this HR page
        for item in _collect_pdf_links(hr_html, hr_url):
            pdf_links.setdefault(item["url"], item["title"])

        # One level deeper: sub-links from HR page that are salary-related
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
                time.sleep(DIRECT_DELAY_S)
                sub_html = _fetch_html(sub_href, session)
                if sub_html:
                    for item in _collect_pdf_links(sub_html, sub_href):
                        pdf_links.setdefault(item["url"], item["title"])
                visited.add(sub_href)

    # ----------------------------------------------------------------
    # Step 2b: Edlio / SharpSchool CMS shortcut
    # Bypass JS-rendered sub-pages by probing the CDN UserFiles paths
    # directly.  Only fires when the homepage HTML reveals an Edlio CDN.
    # ----------------------------------------------------------------
    edlio_links = _edlio_pdf_links(html, session)
    for item in edlio_links:
        pdf_links.setdefault(item["url"], item.get("title", ""))

    logger.info("[%s] Direct: %d PDFs discovered", district, len(pdf_links))

    # ----------------------------------------------------------------
    # Step 3: Download
    # ----------------------------------------------------------------
    for url, link_title in pdf_links.items():
        year = _extract_year(url)
        s = scorer.score(url, title=link_title, district=district, year=year)
        if s < MIN_DOWNLOAD_SCORE:
            logger.debug("[%s] [GATE_SKIP] Direct score=%d (<200): %s", district, s, url[:80])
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


