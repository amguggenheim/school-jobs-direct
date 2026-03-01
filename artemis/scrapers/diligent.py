"""Artemis — Diligent Community / HighBond board portal scraper.

Handles school districts that have migrated from BoardDocs to:
  *.community.highbond.com/Portal/
  *.community.diligentoneplatform.com/portal/

Navigation flow (all pages are server-rendered .aspx, no auth required):
  1. /Portal/MeetingTypeList.aspx        → list of meeting-type IDs
  2. /Portal/MeetingInformation.aspx?Id=TYPEID  → meeting IDs in onclick attrs
  3. /Portal/MeetingAgenda.aspx?Id=MEETINGID    → PDF links (where publicly posted)

Documents that require auth are silently skipped — the scraper fails open.
PDFs are scored with the unified scorer before download.
"""
from __future__ import annotations

import logging
import re
import time
import urllib.parse
from pathlib import Path
from typing import Optional

import requests
from bs4 import BeautifulSoup

from artemis.config import DIRECT_DELAY_S, MIN_DOWNLOAD_SCORE, VAULT_ROOT, TARGET_YEARS
from artemis.utils import safe_slug, scorer
from artemis.utils.downloader import download_pdf
from artemis.utils.manifest import Manifest
from artemis.utils.logger import log_error

logger = logging.getLogger("artemis")

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

# Cap the number of meeting types and meetings per type to avoid runaway crawls
_MAX_MEETING_TYPES = 5
_MAX_MEETINGS_PER_TYPE = 30
_MAX_SUB_LINKS_PER_MEETING = 10
_MAX_SUB_PAGE_DEPTH = 2
_MAX_SUB_PAGES_TOTAL = 20  # total sub-pages fetched per meeting across all depths


# ---------------------------------------------------------------------------
# URL normalisation
# ---------------------------------------------------------------------------

def _normalize_base(url: str) -> str:
    """Return the scheme+host base URL for a Diligent portal.

    Accepts any of these input formats:
      https://dpsk12.community.highbond.com          (already correct)
      https://dpsk12.community.highbond.com/Portal/  (strip path)
      dpsk12.community.highbond.com                  (add https)
    """
    url = url.strip().rstrip("/")
    if not url.startswith("http"):
        url = "https://" + url
    parsed = urllib.parse.urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _fetch(url: str, session: requests.Session, retries: int = 2) -> Optional[str]:
    for attempt in range(retries + 1):
        try:
            r = session.get(url, headers=_HEADERS, timeout=15)
            r.raise_for_status()
            return r.text
        except Exception as exc:
            if attempt < retries:
                wait = 2 ** attempt  # 1s, 2s
                logger.debug("Diligent fetch retry %d/%d after %.0fs: %s (%s)",
                             attempt + 1, retries, wait, url[:80], exc)
                time.sleep(wait)
            else:
                logger.debug("Diligent fetch failed after %d attempts: %s", retries + 1, url[:80])
    return None


def _extract_meeting_type_ids(html: str) -> list[str]:
    """Parse /Portal/MeetingTypeList.aspx for meeting-type IDs."""
    soup = BeautifulSoup(html, "html.parser")
    ids: list[str] = []
    for a in soup.find_all("a", href=True):
        m = re.search(r"/Portal/MeetingInformation\.aspx\?Id=(\d+)", a["href"], re.I)
        if m:
            ids.append(m.group(1))
    return list(dict.fromkeys(ids))  # deduplicate, preserve order


def _extract_meeting_ids(html: str) -> list[str]:
    """Parse /Portal/MeetingInformation.aspx?Id=X for individual meeting IDs.

    Meeting IDs appear in button onclick attributes like:
      Portal.MeetingInformationPage.events.meetingClick(this, 1371, 0, 0)
    """
    return re.findall(
        r"meetingClick\s*\(this\s*,\s*(\d+)\s*,",
        html,
        re.IGNORECASE,
    )


def _collect_pdf_links(html: str, base_url: str) -> list[dict]:
    """Return publicly accessible PDF link dicts {url, title} from a Diligent agenda page.

    Diligent marks publicly posted documents with the CSS class
    "public-document-link".  If that class is present anywhere on the page we
    restrict collection to those links only — any other PDF anchor is behind
    the login wall and is skipped to avoid wasting a download attempt.

    If no "public-document-link" anchors exist (older portal style or a page
    that has no public attachments), we fall back to collecting all PDF hrefs
    so the scraper still works against non-standard portal layouts.
    """
    soup = BeautifulSoup(html, "html.parser")
    found: list[dict] = []

    # Prefer the explicit public-document-link class — skip auth-walled docs
    public_tags = soup.find_all("a", class_="public-document-link", href=True)
    candidates = public_tags if public_tags else soup.find_all("a", href=True)

    for tag in candidates:
        href = tag["href"].strip()
        abs_href = urllib.parse.urljoin(base_url, href)
        low = abs_href.lower()
        if (
            low.endswith(".pdf")
            or "pdf" in urllib.parse.urlparse(abs_href).query.lower()
            or _DILIGENT_DOC_ENDPOINTS.search(abs_href)
        ):
            found.append({"url": abs_href, "title": tag.get_text(strip=True)})

    if public_tags and not found:
        logger.debug("Diligent: public-document-link elements found but none are PDFs at %s",
                     base_url)
    return found


def _year_in_range(year_str: str) -> bool:
    """Return True if a 4-digit year string is within our TARGET_YEARS range."""
    try:
        return int(year_str) in TARGET_YEARS
    except (ValueError, TypeError):
        return False


# ---------------------------------------------------------------------------
# Sub-page traversal — follow detail/attachment links when agenda has no PDFs
# ---------------------------------------------------------------------------

_SUB_PAGE_URL_PATTERNS = re.compile(
    r"MeetingAgendaDetail|Attachments?|DocumentViewer|ViewDocument"
    r"|MeetingAgendaFull|AgendaPacket|FullAgenda|Minutes",
    re.IGNORECASE,
)

# Diligent document-serving endpoints that don't end in .pdf
_DILIGENT_DOC_ENDPOINTS = re.compile(
    r"GetDocument\.aspx|DownloadDocument|GetDocumentPDF|AgendaPacket",
    re.IGNORECASE,
)
_SUB_PAGE_LINK_TEXT = re.compile(
    r"agenda|packet|attachment|document",
    re.IGNORECASE,
)


def _find_sub_page_links(html: str, base_url: str) -> list[str]:
    """Find links to detail/attachment pages on a Diligent agenda page."""
    soup = BeautifulSoup(html, "html.parser")
    base_netloc = urllib.parse.urlparse(base_url).netloc.lower()
    links: list[str] = []
    seen: set[str] = set()

    for tag in soup.find_all("a", href=True):
        href = tag["href"].strip()
        abs_href = urllib.parse.urljoin(base_url, href)
        # Same-domain only
        if urllib.parse.urlparse(abs_href).netloc.lower() != base_netloc:
            continue
        # Skip PDF links (we already collected those)
        if abs_href.lower().endswith(".pdf"):
            continue
        # Match by URL pattern or link text
        text = tag.get_text(strip=True)
        if _SUB_PAGE_URL_PATTERNS.search(abs_href) or _SUB_PAGE_LINK_TEXT.search(text):
            if abs_href not in seen:
                seen.add(abs_href)
                links.append(abs_href)

    return links[:_MAX_SUB_LINKS_PER_MEETING]


def _collect_sub_page_pdfs(
    agenda_url: str,
    agenda_html: str,
    session: requests.Session,
    base_url: str,
) -> list[dict]:
    """Follow sub-page links from a meeting agenda and collect PDFs.

    Multi-level traversal: follows links up to _MAX_SUB_PAGE_DEPTH levels deep.
    Attachments can be buried in meeting notes → detail pages → attachment viewers.
    Only called when the agenda page itself returned zero PDFs.

    Safety: capped at _MAX_SUB_PAGES_TOTAL total fetches per meeting.
    """
    visited: set[str] = {agenda_url}
    found: list[dict] = []
    pages_fetched = 0

    # BFS queue: (url, html, depth)
    queue: list[tuple[str, str, int]] = [(agenda_url, agenda_html, 0)]

    while queue and pages_fetched < _MAX_SUB_PAGES_TOTAL:
        current_url, current_html, depth = queue.pop(0)
        sub_links = _find_sub_page_links(current_html, base_url)
        if not sub_links:
            continue

        logger.debug(
            "Diligent sub-page traversal depth=%d: %d links from %s",
            depth + 1, len(sub_links), current_url,
        )

        for link in sub_links:
            if link in visited or pages_fetched >= _MAX_SUB_PAGES_TOTAL:
                continue
            visited.add(link)
            time.sleep(DIRECT_DELAY_S)
            html = _fetch(link, session)
            pages_fetched += 1
            if not html:
                continue

            pdfs = _collect_pdf_links(html, link)
            found.extend(pdfs)

            # Continue deeper if we're under the depth limit and found no PDFs on this page
            if depth + 1 < _MAX_SUB_PAGE_DEPTH and not pdfs:
                queue.append((link, html, depth + 1))

    return found


# ---------------------------------------------------------------------------
# Discovery — returns candidates without downloading
# ---------------------------------------------------------------------------

def discover(
    district: str,
    diligent_url: str,
    session: Optional[requests.Session] = None,
) -> list[dict]:
    """Collect PDF link candidates from Diligent portal without downloading.

    Returns [{url, title, source}] dicts. Used by cba_hunt (Scout) and
    main.py's unified download pipeline.
    """
    if not diligent_url:
        return []

    base = _normalize_base(diligent_url)
    if session is None:
        session = requests.Session()

    logger.info("[%s] Diligent discover: %s", district, base)

    type_list_html = _fetch(f"{base}/Portal/MeetingTypeList.aspx", session)
    if not type_list_html:
        logger.warning("[%s] Diligent discover: could not fetch MeetingTypeList", district)
        return []

    type_ids = _extract_meeting_type_ids(type_list_html)[:_MAX_MEETING_TYPES]

    all_meeting_ids: list[str] = []
    for type_id in type_ids:
        time.sleep(DIRECT_DELAY_S)
        html = _fetch(f"{base}/Portal/MeetingInformation.aspx?Id={type_id}", session)
        if html:
            mtg_ids = _extract_meeting_ids(html)[:_MAX_MEETINGS_PER_TYPE]
            all_meeting_ids.extend(mtg_ids)

    all_meeting_ids = list(dict.fromkeys(all_meeting_ids))
    logger.info("[%s] Diligent discover: %d meeting IDs", district, len(all_meeting_ids))

    pdf_links: dict[str, str] = {}
    for mtg_id in all_meeting_ids:
        time.sleep(DIRECT_DELAY_S)
        agenda_url = f"{base}/Portal/MeetingAgenda.aspx?Id={mtg_id}"
        html = _fetch(agenda_url, session)
        if html:
            direct_pdfs = _collect_pdf_links(html, agenda_url)
            if direct_pdfs:
                for item in direct_pdfs:
                    pdf_links.setdefault(item["url"], item["title"])
            else:
                # No direct PDFs — follow sub-page links
                for item in _collect_sub_page_pdfs(agenda_url, html, session, base):
                    pdf_links.setdefault(item["url"], item["title"])

    logger.info("[%s] Diligent discover: %d PDF links found", district, len(pdf_links))
    candidates = []
    for url, title in pdf_links.items():
        year_m = re.search(r"\b(20(?:1[5-9]|2[0-9]))\b", url)
        year_str = year_m.group(1) if year_m else ""
        path = urllib.parse.urlparse(url).path
        filename = path.split("/")[-1] if path else ""
        candidates.append({
            "url": url,
            "title": title,
            "snippet": "",
            "source": "diligent",
            "year": year_str,
            "filename": filename,
        })
    return candidates


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def run(district: str, diligent_url: str, manifest: Manifest) -> dict:
    """Run Diligent Community scraper for one district.

    Returns {downloaded, errors, best_score}.
    """
    if not diligent_url:
        return {"downloaded": 0, "errors": 0, "best_score": 0}

    counts = {"downloaded": 0, "errors": 0, "best_score": 0}
    best_score = 0
    dest_dir = VAULT_ROOT / safe_slug(district) / "diligent"
    session = requests.Session()

    pdf_links = discover(district, diligent_url, session)

    for item in pdf_links:
        url = item["url"]
        link_title = item.get("title", "")
        year_str = item.get("year", "")
        filename = item.get("filename", "")
        s = scorer.score(url, filename=filename, title=link_title, district=district, year=year_str)
        if s < MIN_DOWNLOAD_SCORE:
            logger.info(
                "[%s] [DISCARDED_NOISE] Diligent score=%d (<%d): %s",
                district, s, MIN_DOWNLOAD_SCORE, url[:80],
            )
            continue
        best_score = max(best_score, s)
        logger.info("[%s] [DILIGENT_FOUND] score=%d  %s",
                    district, s, (link_title or url)[:80])
        try:
            ok = download_pdf(
                url=url,
                district=district,
                source="diligent",
                dest_dir=dest_dir,
                manifest=manifest,
                date_str="unknown",
                session=session,
            )
            if ok:
                counts["downloaded"] += 1
        except Exception as exc:
            log_error(logger, district, "diligent", url, str(exc))
            counts["errors"] += 1

    counts["best_score"] = best_score
    logger.info(
        "[%s] Diligent: %d downloaded, %d errors (best_score=%d)",
        district, counts["downloaded"], counts["errors"], best_score,
    )
    return counts
