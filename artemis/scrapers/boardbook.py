"""Artemis — BoardBook board portal scraper.

Handles school districts using meetings.boardbook.org:
  https://meetings.boardbook.org/Public/Organization/{orgId}

Navigation flow (all server-rendered, no auth required):
  1. /Public/Organization/ORGID  → meeting table with meeting IDs and dates
  2. /Public/Agenda/ORGID?meeting=MEETINGID → agenda page with attachment list
  3. If any attachment title scores >= MIN_DOWNLOAD_SCORE, download the
     packaged agenda PDF from /Public/DownloadAgenda/ORGID?meeting=MEETINGID

The packaged agenda PDF is always publicly accessible and contains all
attached documents for that meeting.  Individual attachment files
(/Documents/FileViewerOrPublic/...) require authentication and are skipped.

PDF scoring uses:
  - Attachment titles scraped from the agenda page (rich-tier context)
  - Meeting date extracted from the org table (year field)
"""
from __future__ import annotations

import logging
import re
import time
import urllib.parse
from dataclasses import dataclass, field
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
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
}

_BASE = "https://meetings.boardbook.org"

# Cap meetings to process per org to avoid runaway crawl
_MAX_MEETINGS = 40


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

@dataclass
class _Meeting:
    org_id: str
    meeting_id: str
    date_str: str = ""
    year: str = ""
    attachment_titles: list[str] = field(default_factory=list)


def _fetch(url: str, session: requests.Session, retries: int = 2) -> Optional[str]:
    for attempt in range(retries + 1):
        try:
            r = session.get(url, headers=_HEADERS, timeout=15)
            r.raise_for_status()
            return r.text
        except Exception as exc:
            if attempt < retries:
                wait = 2 ** attempt
                logger.debug("BoardBook fetch retry %d/%d after %.0fs: %s (%s)",
                             attempt + 1, retries, wait, url[:80], exc)
                time.sleep(wait)
            else:
                logger.debug("BoardBook fetch failed after %d attempts: %s", retries + 1, url[:80])
    return None


def _parse_org_id(url: str) -> str:
    """Extract org ID from URL like .../Public/Organization/1502."""
    m = re.search(r"/Organization/(\d+)", url)
    return m.group(1) if m else ""


def _parse_meetings(html: str, org_id: str) -> list[_Meeting]:
    """Parse the org page table for meeting IDs, dates, and years."""
    soup = BeautifulSoup(html, "html.parser")
    meetings: list[_Meeting] = []
    seen: set[str] = set()

    table = soup.find("table", id="PublicMeetingsTable")
    if not table:
        # Fallback: find all agenda links anywhere on the page
        for a in soup.find_all("a", href=re.compile(r"/Public/Agenda/")):
            m = re.search(r"meeting=(\d+)", a.get("href", ""))
            if m and m.group(1) not in seen:
                seen.add(m.group(1))
                meetings.append(_Meeting(org_id=org_id, meeting_id=m.group(1)))
        return meetings

    for row in table.find_all("tr"):
        agenda_link = row.find("a", href=re.compile(r"/Public/Agenda/"))
        if not agenda_link:
            continue
        m = re.search(r"meeting=(\d+)", agenda_link.get("href", ""))
        if not m or m.group(1) in seen:
            continue
        mtg_id = m.group(1)
        seen.add(mtg_id)

        # Date is in the first cell text (e.g. "February 26, 2026 at 4:00 PM - Regular …")
        cells = row.find_all("td")
        date_str = cells[0].get_text(separator=" ", strip=True) if cells else ""
        year_m = re.search(r"\b(20(?:1[5-9]|2[0-9]))\b", date_str)
        year = year_m.group(1) if year_m else ""

        # Only include meetings within our target year window
        if year and int(year) not in TARGET_YEARS:
            continue

        meetings.append(_Meeting(
            org_id=org_id,
            meeting_id=mtg_id,
            date_str=date_str[:40],
            year=year,
        ))

    return meetings[:_MAX_MEETINGS]


def _collect_attachment_titles(html: str) -> list[str]:
    """Return link-text titles of agenda items and attachments from a BoardBook page.

    Collects from three sources:
    1. Any <a> tag whose href contains document/file keywords — link text is
       visible in the static HTML even when the underlying PDF requires auth.
    2. Containers with "attachment" in the CSS class (original logic — fallback).
    3. Any visible heading or cell text that contains salary-related keywords
       (catches agenda item titles where docs are listed but not linked).
    """
    soup = BeautifulSoup(html, "html.parser")
    titles: list[str] = []
    seen: set[str] = set()

    def _add(text: str) -> None:
        t = text.strip()
        if t and t not in seen:
            seen.add(t)
            titles.append(t)

    # Method 1: links pointing to document/file viewer URLs
    for a in soup.find_all("a", href=True):
        href = a.get("href", "").lower()
        if any(p in href for p in (
            "fileviewer", "viewerforpublic", "document", "attachment",
            "download", "viewfile", "getfile", ".pdf",
        )):
            _add(a.get_text(strip=True))

    # Method 2: containers with "attachment" in class. BS4 normalizes the
    # class attribute differently across versions: sometimes a list of class
    # tokens, sometimes the raw string. Coerce both into a single string.
    def _class_has_attachment(c):
        if not c:
            return False
        joined = " ".join(c) if isinstance(c, (list, tuple)) else str(c)
        return "attachment" in joined.lower()

    for container in soup.find_all(class_=_class_has_attachment):
        for a in container.find_all("a"):
            _add(a.get_text(strip=True))

    # Method 3: any td/li/heading text that mentions salary keywords —
    # catches agenda item titles where the PDF links require auth.
    # Only strong CBA/salary signals — generic words like "schedule",
    # "agreement", "teacher", "pay" match nearly every board meeting.
    _SALARY_SIGNALS = (
        "salary", "compensation", "cba", "negotiated agreement",
        "collective bargaining", "ratif", "salary schedule",
        "master agreement", "pay schedule", "wage schedule",
    )
    for tag in soup.find_all(["td", "li", "h3", "h4", "p"]):
        text = tag.get_text(separator=" ", strip=True)
        if (
            text and text not in seen and 5 < len(text) < 250
            and any(kw in text.lower() for kw in _SALARY_SIGNALS)
        ):
            _add(text)

    return titles


_MAX_SUB_PAGES = 5  # max sub-pages to follow per agenda page


def _collect_sub_page_titles(
    agenda_html: str,
    agenda_url: str,
    session: requests.Session,
) -> list[str]:
    """Follow document/item links on a BoardBook agenda page to find more titles.

    Some meetings bury attachments behind detail pages — agenda item links,
    document viewers, or packet pages. This follows those links and scrapes
    additional attachment titles.
    """
    soup = BeautifulSoup(agenda_html, "html.parser")
    base_netloc = urllib.parse.urlparse(agenda_url).netloc.lower()
    sub_links: list[str] = []
    seen: set[str] = {agenda_url}

    # Look for links to item detail / document pages
    _BOARD_SUB_PATTERNS = re.compile(
        r"AgendaItem|ItemDetail|DocumentViewer|Attachment|ViewFile",
        re.IGNORECASE,
    )
    _BOARD_SUB_TEXT = re.compile(
        r"detail|item|attachment|document|packet|view",
        re.IGNORECASE,
    )

    for tag in soup.find_all("a", href=True):
        href = tag["href"].strip()
        abs_href = urllib.parse.urljoin(agenda_url, href)
        if urllib.parse.urlparse(abs_href).netloc.lower() != base_netloc:
            continue
        if abs_href.lower().endswith(".pdf") or abs_href in seen:
            continue
        text = tag.get_text(strip=True)
        if _BOARD_SUB_PATTERNS.search(abs_href) or _BOARD_SUB_TEXT.search(text):
            seen.add(abs_href)
            sub_links.append(abs_href)

    sub_links = sub_links[:_MAX_SUB_PAGES]
    if not sub_links:
        return []

    logger.debug("BoardBook sub-page traversal: %d links from %s", len(sub_links), agenda_url)
    extra_titles: list[str] = []
    for link in sub_links:
        time.sleep(DIRECT_DELAY_S)
        html = _fetch(link, session)
        if html:
            extra_titles.extend(_collect_attachment_titles(html))
    return extra_titles


# ---------------------------------------------------------------------------
# Discovery — returns candidates without downloading
# ---------------------------------------------------------------------------

def discover(
    district: str,
    boardbook_url: str,
    session: Optional[requests.Session] = None,
) -> list[dict]:
    """Return meeting download URL candidates from BoardBook without downloading.

    Returns [{url, title, snippet, source, year}] dicts where url is the
    DownloadAgenda URL.  Used by main.py's unified pipeline.
    """
    if not boardbook_url:
        return []

    org_id = _parse_org_id(boardbook_url)
    if not org_id:
        logger.warning("[%s] BoardBook discover: no org ID in %s", district, boardbook_url)
        return []

    if session is None:
        session = requests.Session()

    org_html = _fetch(boardbook_url, session)
    if not org_html:
        logger.warning("[%s] BoardBook discover: could not fetch org page", district)
        return []

    meetings = _parse_meetings(org_html, org_id)
    logger.info("[%s] BoardBook discover: %d meetings in target years", district, len(meetings))

    for mtg in meetings:
        time.sleep(DIRECT_DELAY_S)
        agenda_url = f"{_BASE}/Public/Agenda/{org_id}?meeting={mtg.meeting_id}"
        agenda_html = _fetch(agenda_url, session)
        if agenda_html:
            mtg.attachment_titles = _collect_attachment_titles(agenda_html)
            # Follow sub-page links if no titles found on the main agenda page
            if not mtg.attachment_titles:
                extra = _collect_sub_page_titles(agenda_html, agenda_url, session)
                mtg.attachment_titles = extra

    candidates: list[dict] = []
    for mtg in meetings:
        # Only emit candidates where we found salary-related attachment titles.
        # Meetings with no visible titles can't be pre-scored and would flood
        # the BigDig pipeline with low-signal entries.
        if not mtg.attachment_titles:
            continue
        download_url = f"{_BASE}/Public/DownloadAgenda/{org_id}?meeting={mtg.meeting_id}"
        best_title = " | ".join(mtg.attachment_titles[:3])
        path = urllib.parse.urlparse(download_url).path
        filename = path.split("/")[-1] if path else ""
        candidates.append({
            "url":     download_url,
            "title":   best_title,
            "snippet": f"BoardBook meeting {mtg.date_str}",
            "source":  "boardbook",
            "year":    mtg.year,
            "filename": filename,
        })

    logger.info(
        "[%s] BoardBook discover: %d/%d meetings have salary-related content",
        district, len(candidates), len(meetings),
    )
    return candidates


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def run(district: str, boardbook_url: str, manifest: Manifest) -> dict:
    """Run BoardBook scraper for one district.

    Returns {downloaded, errors, best_score}.
    """
    if not boardbook_url:
        return {"downloaded": 0, "errors": 0, "best_score": 0}

    org_id = _parse_org_id(boardbook_url)
    if not org_id:
        logger.warning("[%s] BoardBook: could not extract org ID from %s", district, boardbook_url)
        return {"downloaded": 0, "errors": 0, "best_score": 0}

    counts = {"downloaded": 0, "errors": 0, "best_score": 0}
    best_score = 0
    dest_dir = VAULT_ROOT / safe_slug(district) / "boardbook"
    session = requests.Session()

    logger.info("[%s] BoardBook: fetching org page %s", district, boardbook_url)

    # Step 1: Parse meeting list
    org_html = _fetch(boardbook_url, session)
    if not org_html:
        logger.warning("[%s] BoardBook: could not fetch org page", district)
        return counts

    meetings = _parse_meetings(org_html, org_id)
    logger.info("[%s] BoardBook: %d meetings in target years", district, len(meetings))

    # Step 2: For each meeting, fetch agenda page and collect attachment titles
    for mtg in meetings:
        time.sleep(DIRECT_DELAY_S)
        agenda_url = f"{_BASE}/Public/Agenda/{org_id}?meeting={mtg.meeting_id}"
        agenda_html = _fetch(agenda_url, session)
        if agenda_html:
            mtg.attachment_titles = _collect_attachment_titles(agenda_html)
            # Follow sub-page links if no titles found on the main agenda page
            if not mtg.attachment_titles:
                extra = _collect_sub_page_titles(agenda_html, agenda_url, session)
                mtg.attachment_titles = extra

    # Step 3: Score each meeting based on its attachment titles; download if >= threshold
    for mtg in meetings:
        # Score using the concatenated attachment titles as rich context
        combined_titles = " | ".join(mtg.attachment_titles)
        download_url = f"{_BASE}/Public/DownloadAgenda/{org_id}?meeting={mtg.meeting_id}"

        # Score against each attachment title individually; use the best score
        meeting_best = 0
        best_title = ""
        for title in mtg.attachment_titles:
            s = scorer.score(
                url=download_url,
                title=title,
                snippet=f"BoardBook meeting {mtg.date_str}",
                district=district,
                year=mtg.year,
            )
            if s > meeting_best:
                meeting_best = s
                best_title = title

        if not mtg.attachment_titles:
            # No salary-related content visible in agenda — skip.
            # We can't tell what's in the packaged PDF without attachment titles,
            # and downloading every board meeting PDF would be wasteful.
            logger.debug(
                "[%s] BoardBook meeting %s: no salary content visible, skipping",
                district, mtg.meeting_id,
            )
            continue

        if meeting_best < MIN_DOWNLOAD_SCORE:
            logger.info(
                "[%s] [DISCARDED_NOISE] BoardBook score=%d (<%d) meeting %s: %s",
                district, meeting_best, MIN_DOWNLOAD_SCORE, mtg.meeting_id,
                (best_title or mtg.date_str)[:60],
            )
            continue

        best_score = max(best_score, meeting_best)
        logger.info(
            "[%s] [BOARDBOOK_FOUND] score=%d  meeting=%s  trigger=%s",
            district, meeting_best, mtg.meeting_id, (best_title or mtg.date_str)[:60],
        )

        try:
            ok = download_pdf(
                url=download_url,
                district=district,
                source="boardbook",
                dest_dir=dest_dir,
                manifest=manifest,
                date_str=mtg.year or "unknown",
                session=session,
            )
            if ok:
                counts["downloaded"] += 1
        except Exception as exc:
            log_error(logger, district, "boardbook", download_url, str(exc))
            counts["errors"] += 1

    counts["best_score"] = best_score
    logger.info(
        "[%s] BoardBook: %d downloaded, %d errors (best_score=%d)",
        district, counts["downloaded"], counts["errors"], best_score,
    )
    return counts
