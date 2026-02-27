"""Artemis — BoardDocs Playwright scraper.

Navigates the three-pane BoardDocs UI and downloads EVERY PDF attached to
any agenda item whose title/description contains a salary/CBA keyword.

Philosophy: grab everything, filter nothing. An item titled "Personnel
Report" might have the CBA as Attachment C. We take all attachments from
any item that keyword-matches.

Key implementation details:
  - Persistent browser context to maintain BoardDocs session state
  - Iterates every month July 2019 – June 2025
  - Handles both BoardDocs Pro and LT (different DOM structures)
  - Switches Playwright frame context for iframe-embedded content
  - Shadow DOM: queries inside document.querySelector('iframe').contentDocument
  - Attachment links may be direct <a href> or click-to-reveal buttons
  - 2-second delay between meeting page loads
"""
from __future__ import annotations

import logging
import re
import time
from pathlib import Path
from typing import Optional

import requests

from artemis.config import (
    AGENDA_KEYWORDS, BOARDDOCS_DELAY_S, PLAYWRIGHT_ARGS, USER_AGENTS,
    NAV_TIMEOUT_MS, VAULT_ROOT, iter_months,
)
from artemis.utils.downloader import download_pdf
from artemis.utils.manifest import Manifest
from artemis.utils.logger import log_error

logger = logging.getLogger("artemis")

# Attachment link selectors tried in order
_ATTACHMENT_SELECTORS = [
    "a.public-attachment-link",
    "[id*='view-item-public']",
    "a[href*='/$file/']",
    "a[href*='/files/']",
    "a[href$='.pdf']",
    "a[href*='.pdf']",
]

# Meeting list selectors (BoardDocs Pro vs LT differ)
_MEETING_SELECTORS = [
    "#playlist-item",
    ".playlist-item",
    "li[id*='playlist']",
    "li.meeting-item",
    "[data-meeting-id]",
]

# Agenda item container selectors
_AGENDA_SELECTORS = [
    "#agenda-items-view",
    ".agenda-items-view",
    "#agenda-items",
    ".agenda-item-list",
]


def _keyword_match(text: str) -> bool:
    t = text.lower()
    return any(kw in t for kw in AGENDA_KEYWORDS)


def _safe_slug(name: str) -> str:
    return re.sub(r"[^\w\-]", "_", name).strip("_")


def _month_label(year: int, month: int) -> str:
    import calendar
    return f"{calendar.month_name[month]} {year}"


def run(district: str, boarddocs_url: str, manifest: Manifest) -> dict:
    """Run BoardDocs scraper for one district. Returns {downloaded, errors}."""
    if not boarddocs_url:
        return {"downloaded": 0, "errors": 0}

    counts = {"downloaded": 0, "errors": 0}
    dest_dir = VAULT_ROOT / _safe_slug(district) / "boarddocs"
    dest_dir.mkdir(parents=True, exist_ok=True)

    # Normalise portal URL
    portal = boarddocs_url.rstrip("/")
    if portal.endswith("/Public"):
        portal = portal[:-7]
    if not portal.startswith("http"):
        portal = "https://" + portal

    session = requests.Session()

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        logger.warning("[%s] BoardDocs: playwright not installed — skipping", district)
        return counts

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=PLAYWRIGHT_ARGS)
            # Persistent context maintains session cookies across page loads
            context = browser.new_context(
                user_agent=USER_AGENTS[0],
                viewport={"width": 1280, "height": 900},
            )
            page = context.new_page()
            page.set_default_navigation_timeout(NAV_TIMEOUT_MS)

            # Block images/fonts/media to speed up navigation
            page.route("**/*", lambda route: (
                route.abort()
                if route.request.resource_type in ("image", "stylesheet", "font", "media")
                else route.continue_()
            ))

            # -----------------------------------------------------------
            # Load the portal public page
            # -----------------------------------------------------------
            portal_url = f"{portal}/Public"
            try:
                page.goto(portal_url, wait_until="networkidle")
            except Exception as exc:
                log_error(logger, district, "boarddocs", portal_url, f"Portal load failed: {exc}")
                counts["errors"] += 1
                context.close()
                browser.close()
                return counts

            page.wait_for_timeout(2000)

            # -----------------------------------------------------------
            # Iterate month-by-month, find each meeting, download PDFs
            # -----------------------------------------------------------
            months_scraped = 0
            for year, month in iter_months():
                label = _month_label(year, month)
                _scrape_month(
                    page=page,
                    district=district,
                    portal=portal,
                    year=year,
                    month=month,
                    label=label,
                    dest_dir=dest_dir,
                    manifest=manifest,
                    session=session,
                    counts=counts,
                )
                months_scraped += 1

            logger.info(
                "[%s] BoardDocs: scraped %d months → %d PDFs downloaded",
                district, months_scraped, counts["downloaded"],
            )

            context.close()
            browser.close()

    except Exception as exc:
        log_error(logger, district, "boarddocs", portal, str(exc))
        counts["errors"] += 1

    return counts


def _scrape_month(
    page, district: str, portal: str, year: int, month: int, label: str,
    dest_dir: Path, manifest: Manifest, session: requests.Session, counts: dict,
) -> None:
    """Find and scrape all meetings in a given month."""

    # Find meeting elements on the playlist
    for sel in _MEETING_SELECTORS:
        elements = page.query_selector_all(sel)
        if elements:
            break
    else:
        elements = []

    # Filter to meetings in target month/year
    target_meetings = []
    for el in elements:
        text = (el.inner_text() or "").strip()
        # Skip executive sessions entirely
        if "executive session" in text.lower():
            continue
        # Check year/month match
        if str(year) in text and (
            _month_abbrev(month).lower() in text.lower()
            or _month_full(month).lower() in text.lower()
        ):
            target_meetings.append((el, text))

    if not target_meetings:
        return

    logger.debug("[%s] BoardDocs: %s — %d meetings", district, label, len(target_meetings))

    for el, mtg_text in target_meetings:
        time.sleep(BOARDDOCS_DELAY_S)
        _scrape_meeting(
            page=page,
            element=el,
            district=district,
            portal=portal,
            mtg_text=mtg_text,
            year=year,
            month=month,
            dest_dir=dest_dir,
            manifest=manifest,
            session=session,
            counts=counts,
        )


def _scrape_meeting(
    page, element, district: str, portal: str, mtg_text: str,
    year: int, month: int, dest_dir: Path, manifest: Manifest,
    session: requests.Session, counts: dict,
) -> None:
    """Click a meeting, find keyword-matching agenda items, download all their PDFs."""

    # Extract date from meeting text for filename
    date_match = re.search(r"(\d{1,2})[/\-](\d{1,2})[/\-](\d{2,4})", mtg_text)
    if date_match:
        mo, dy, yr = date_match.groups()
        yr = yr if len(yr) == 4 else f"20{yr}"
        date_str = f"{yr}-{int(mo):02d}-{int(dy):02d}"
    else:
        date_str = f"{year}-{month:02d}-01"

    try:
        element.click()
        # Wait for agenda items panel
        for sel in _AGENDA_SELECTORS:
            try:
                page.wait_for_selector(sel, timeout=10_000)
                break
            except Exception:
                pass
        try:
            page.wait_for_load_state("networkidle", timeout=8_000)
        except Exception:
            pass
    except Exception as exc:
        logger.debug("[%s] Could not click meeting %s: %s", district, date_str, exc)
        counts["errors"] += 1
        return

    # Find agenda items
    agenda_container = None
    for sel in _AGENDA_SELECTORS:
        agenda_container = page.query_selector(sel)
        if agenda_container:
            break

    item_els = agenda_container.query_selector_all("[id]") if agenda_container else []

    for item_el in item_els:
        item_text = (item_el.inner_text() or "").strip()
        if not item_text or not _keyword_match(item_text):
            continue

        # Click this agenda item to reveal attachments
        item_id = item_el.get_attribute("id") or ""
        try:
            if item_id:
                page.click(f"#{item_id}", timeout=8_000)
            else:
                item_el.click()
            page.wait_for_timeout(1500)
            try:
                page.wait_for_load_state("networkidle", timeout=5_000)
            except Exception:
                pass
        except Exception:
            pass

        # Collect attachment links — check main frame and any iframes
        pdf_links = _collect_attachment_links(page, portal)

        for href, link_text in pdf_links:
            try:
                ok = download_pdf(
                    url=href,
                    district=district,
                    source="boarddocs",
                    dest_dir=dest_dir,
                    manifest=manifest,
                    date_str=date_str,
                    session=session,
                )
                if ok:
                    counts["downloaded"] += 1
            except Exception as exc:
                log_error(logger, district, "boarddocs", href, str(exc))
                counts["errors"] += 1


def _collect_attachment_links(page, portal: str) -> list[tuple[str, str]]:
    """Collect (href, text) pairs from the current page + any iframes."""
    from urllib.parse import urlparse

    found: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _extract_from_frame(frame_or_page):
        for sel in _ATTACHMENT_SELECTORS:
            try:
                els = frame_or_page.query_selector_all(sel)
                for el in els:
                    href = el.get_attribute("href") or ""
                    if not href:
                        continue
                    # Make absolute
                    if href.startswith("/"):
                        parsed = urlparse(portal)
                        href = f"{parsed.scheme}://{parsed.netloc}{href}"
                    if href not in seen:
                        text = (el.inner_text() or "").strip()
                        found.append((href, text))
                        seen.add(href)
            except Exception:
                pass

    # Main frame
    _extract_from_frame(page)

    # Check inside iframes (BoardDocs shadow DOM / PDF viewer iframes)
    try:
        for frame in page.frames:
            if frame == page.main_frame:
                continue
            _extract_from_frame(frame)
    except Exception:
        pass

    return found


def _month_abbrev(month: int) -> str:
    import calendar
    return calendar.month_abbr[month]


def _month_full(month: int) -> str:
    import calendar
    return calendar.month_name[month]
