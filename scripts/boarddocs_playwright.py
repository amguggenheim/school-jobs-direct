"""BoardDocs Playwright scraper with LLM-guided navigation.

Complements boarddocs_bulk.py for portals that restrict the JSON API or only
expose salary attachments through the three-pane browser UI.

Uses Gemini in two places:
1. Item identification — reads agenda item titles, picks which ones to click
2. Attachment verification — confirms which discovered links are salary/CBA PDFs

Falls back gracefully when GOOGLE_API_KEY is absent:
- _llm_identify_items: keyword matching instead of LLM
- _llm_verify_attachments: returns all links (fail-open)

Usage:
    python3 scripts/boarddocs_playwright.py --dry-run
    python3 scripts/boarddocs_playwright.py --dry-run --district "Denver Public Schools" \\
        --url "https://go.boarddocs.com/co/dpsk12/Board.nsf"
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import random
import re
import sys
import time
from pathlib import Path

import requests

# ---------------------------------------------------------------------------
# Project root wiring
# ---------------------------------------------------------------------------
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from web.services.cba_hunt import (
    _GENERIC_HEADERS,
    _TIMEOUT,
    _is_cba_related,
    _score,
    _MAX_BOARDDOCS_MEETINGS,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
_VAULT_ROOT = Path.home() / "Desktop" / "OneBoard_Vault"
_RATE_LIMIT_S = 1.0
_MIN_PDF_BYTES = 10_000

_LLM_ITEM_KEYWORDS = [
    "ratification", "ratified",
    "licensed personnel", "certified staff", "certified personnel",
    "financial services",
    "human resources",
    "negotiated agreement", "collective bargaining",
    "salary", "salary schedule",
    "mou", "memorandum",
    "teacher contract", "teacher agreement",
    "classified",
]

_USER_AGENTS = [
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/119.0.0.0 Safari/537.36",
]


def _random_ua() -> str:
    return random.choice(_USER_AGENTS)


def _safe_name(name: str) -> str:
    return "".join(c if c.isalnum() or c in " -_" else "_" for c in name).strip()


def _normalize_portal(url: str) -> str:
    """Ensure the portal URL ends at /Board.nsf (no /Public suffix)."""
    url = url.rstrip("/")
    if url.endswith("/Public"):
        url = url[: -len("/Public")]
    if not url.startswith("http"):
        url = "https://" + url
    return url


def _download_pdf(url: str, dest: Path, session: requests.Session) -> bool:
    try:
        resp = session.get(
            url, headers=_GENERIC_HEADERS, timeout=_TIMEOUT * 2, stream=True
        )
        resp.raise_for_status()
        data = resp.content
        if len(data) < _MIN_PDF_BYTES:
            return False
        if not data.startswith(b"%PDF"):
            return False
        dest.write_bytes(data)
        return True
    except Exception as exc:
        logger.warning("Download failed %s: %s", url, exc)
        return False


def _parse_unid_from_url(url: str) -> str | None:
    """Extract unid from BoardDocs file URL pattern: /files/{unid}/$file/..."""
    m = re.search(r"/files/([A-F0-9]{32})/\$file/", url, re.IGNORECASE)
    return m.group(1) if m else None


# ---------------------------------------------------------------------------
# LLM helpers
# ---------------------------------------------------------------------------

def _llm_identify_items(items: list[dict], district: str) -> list[str]:
    """Given agenda item dicts [{id, title}], return list of IDs to investigate.

    Uses Gemini if GOOGLE_API_KEY is set; otherwise falls back to keyword matching.
    Fails open: returns all IDs on any error.
    """
    if not items:
        return []

    all_ids = [it["id"] for it in items if it.get("id")]
    api_key = os.environ.get("GOOGLE_API_KEY", "")

    if not api_key:
        # Keyword fallback
        matched = [
            it["id"]
            for it in items
            if it.get("id")
            and any(kw in (it.get("title") or "").lower() for kw in _LLM_ITEM_KEYWORDS)
        ]
        logger.debug(
            "[%s] LLM identify: no API key — keyword match returned %d/%d items",
            district, len(matched), len(items),
        )
        return matched if matched else all_ids

    try:
        from google import genai
        from google.genai import types

        items_text = "\n".join(
            f"{it['id']}: {it.get('title', '(no title)')}" for it in items
        )
        prompt = (
            f"District: {district}\n\n"
            "These are agenda items from a school board meeting. "
            "Which item IDs likely contain salary schedules or collective bargaining agreements (CBAs)?\n\n"
            "Look for: Ratification, Licensed Personnel, Financial Services, Human Resources, "
            "Certified Staff, Negotiated Agreement, Salary Schedule, MOU, Teacher Contract, Classified.\n"
            "Ignore: Executive Session, Facilities, Transportation, Food Service, Student Discipline.\n\n"
            f"Items:\n{items_text}\n\n"
            "Return ONLY a JSON array of matching IDs (strings). Example: [\"ABC123\", \"DEF456\"]\n"
            "If none match, return []."
        )
        client = genai.Client(api_key=api_key)
        resp = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
            config=types.GenerateContentConfig(
                thinking_config=types.ThinkingConfig(thinking_budget=0)
            ),
        )
        raw = (resp.text or "").strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0]
        matched_ids = json.loads(raw)
        if not isinstance(matched_ids, list):
            return all_ids
        logger.debug(
            "[%s] LLM identify: Gemini selected %d/%d items",
            district, len(matched_ids), len(items),
        )
        return [str(i) for i in matched_ids] if matched_ids else all_ids
    except Exception as exc:
        logger.debug("[%s] LLM identify error: %s — returning all", district, exc)
        return all_ids


def _llm_verify_attachments(links: list[dict], district: str) -> list[dict]:
    """Given [{href, text}], return the subset that are likely salary/CBA PDFs.

    Uses Gemini if GOOGLE_API_KEY is set; otherwise returns all (fail-open).
    """
    if not links:
        return []

    api_key = os.environ.get("GOOGLE_API_KEY", "")
    if not api_key:
        logger.debug("[%s] LLM verify: no API key — returning all %d links", district, len(links))
        return links

    try:
        from google import genai
        from google.genai import types

        links_text = "\n".join(
            f"{i + 1}. [{link.get('text', '')}] {link.get('href', '')}"
            for i, link in enumerate(links)
        )
        prompt = (
            f"District: {district}\n\n"
            "These are attachment links found on a school board agenda item. "
            "Which ones are likely K-12 teacher salary schedules or collective bargaining agreements (PDFs)?\n\n"
            f"Links:\n{links_text}\n\n"
            "Return ONLY a JSON array of 1-based indices of matching links. Example: [1, 3]\n"
            "If none match, return [].\n"
            "If unsure, include it (err on the side of inclusion)."
        )
        client = genai.Client(api_key=api_key)
        resp = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
            config=types.GenerateContentConfig(
                thinking_config=types.ThinkingConfig(thinking_budget=0)
            ),
        )
        raw = (resp.text or "").strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0]
        indices = json.loads(raw)
        if not isinstance(indices, list):
            return links
        verified = [links[i - 1] for i in indices if isinstance(i, int) and 1 <= i <= len(links)]
        logger.debug(
            "[%s] LLM verify: Gemini selected %d/%d links",
            district, len(verified), len(links),
        )
        return verified if verified else links
    except Exception as exc:
        logger.debug("[%s] LLM verify error: %s — returning all", district, exc)
        return links


# ---------------------------------------------------------------------------
# Main browser scraper
# ---------------------------------------------------------------------------

def harvest_district_browser(
    district: str,
    boarddocs_url: str,
    target_years: list[int],
    dry_run: bool = False,
    vault_root: Path | None = None,
) -> list[dict]:
    """Scrape a BoardDocs portal using Playwright + LLM-guided navigation.

    Returns a list of manifest entries in the same shape as boarddocs_bulk.py.
    Uses a standalone sync_playwright() session (not BaseScraper).
    """
    root = vault_root or _VAULT_ROOT
    safe = _safe_name(district)
    out_dir = root / safe / "boarddocs_browser"
    out_dir.mkdir(parents=True, exist_ok=True)

    portal = _normalize_portal(boarddocs_url)
    session = requests.Session()

    # Load existing manifest to skip already-downloaded unids
    manifest_path = out_dir / "manifest.json"
    existing_manifest: list[dict] = []
    if manifest_path.exists():
        try:
            existing_manifest = json.loads(manifest_path.read_text())
        except Exception:
            pass
    existing_unids: set[str] = {e["unid"] for e in existing_manifest if "unid" in e}
    seen_urls: set[str] = {e["url"] for e in existing_manifest if "url" in e}

    try:
        from scripts.scraper_brain import ScraperBrain
        brain: ScraperBrain | None = ScraperBrain()
    except Exception:
        brain = None

    new_entries: list[dict] = []

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        logger.warning(
            "[%s] playwright not installed — skipping browser scrape (pip install playwright)",
            district,
        )
        return []

    logger.info("[%s] Starting browser scrape of %s", district, portal)

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
            )
            context = browser.new_context(user_agent=_random_ua())
            page = context.new_page()
            page.set_default_navigation_timeout(45_000)

            # Block non-essential resource types to speed up navigation
            def _route_handler(route):
                if route.request.resource_type in ("image", "stylesheet", "font", "media"):
                    route.abort()
                else:
                    route.continue_()

            page.route("**/*", _route_handler)

            # ----------------------------------------------------------------
            # 1. Load the portal
            # ----------------------------------------------------------------
            portal_url = f"{portal}/Public"
            try:
                page.goto(portal_url, wait_until="networkidle")
            except Exception as exc:
                logger.warning("[%s] Portal load failed: %s", district, exc)
                context.close()
                browser.close()
                return []

            # ----------------------------------------------------------------
            # 2. Parse meeting list from #playlist-item elements
            # ----------------------------------------------------------------
            page.wait_for_timeout(2000)
            playlist_items = page.query_selector_all("#playlist-item, .playlist-item, li[id*='playlist']")
            if not playlist_items:
                # Try alternative selectors used by some BoardDocs versions
                playlist_items = page.query_selector_all(
                    "li.meeting-item, div.meeting-row, [data-meeting-id]"
                )

            logger.info("[%s] Found %d meeting elements", district, len(playlist_items))

            # Build a sortable list: [{element, year, month, text}]
            meetings_meta: list[dict] = []
            for el in playlist_items:
                text = (el.inner_text() or "").strip()
                if not text:
                    continue
                if "executive session" in text.lower():
                    logger.debug("[%s] Skipping Executive Session: %s", district, text[:60])
                    continue

                # Parse year from text (e.g. "2024", "2023-2024")
                year_match = re.search(r"\b(20\d{2})\b", text)
                year = int(year_match.group(1)) if year_match else 0
                if year not in target_years:
                    continue

                # Parse month for priority sorting (May=5, June=6 first)
                month_match = re.search(
                    r"\b(January|February|March|April|May|June|July|August|"
                    r"September|October|November|December)\b",
                    text, re.IGNORECASE,
                )
                month_names = {
                    "january": 1, "february": 2, "march": 3, "april": 4,
                    "may": 5, "june": 6, "july": 7, "august": 8,
                    "september": 9, "october": 10, "november": 11, "december": 12,
                }
                month = month_names.get((month_match.group(1) or "").lower(), 0) if month_match else 0

                meetings_meta.append({
                    "element": el,
                    "year": year,
                    "month": month,
                    "text": text,
                })

            # Sort: May/June first (month 5/6), then other months descending by date
            def _sort_key(m: dict) -> tuple:
                priority = 0 if m["month"] in (5, 6) else 1
                return (priority, -m["year"], -m["month"])

            meetings_meta.sort(key=_sort_key)
            logger.info(
                "[%s] %d meetings in target years %s",
                district, len(meetings_meta), target_years,
            )

            # ----------------------------------------------------------------
            # 3. Navigate each meeting
            # ----------------------------------------------------------------
            for mtg in meetings_meta[:_MAX_BOARDDOCS_MEETINGS]:
                mtg_text = mtg["text"]
                mtg_year = mtg["year"]
                # Try to extract a date string from text
                date_match = re.search(
                    r"(January|February|March|April|May|June|July|August|"
                    r"September|October|November|December)\s+\d{1,2},?\s+20\d{2}",
                    mtg_text, re.IGNORECASE,
                )
                mtg_date = date_match.group(0) if date_match else mtg_text[:30]

                logger.info("[%s] Clicking meeting: %s", district, mtg_date)
                try:
                    mtg["element"].click()
                    # Wait for agenda items panel to appear
                    try:
                        page.wait_for_selector(
                            "#agenda-items-view, .agenda-items-view, #agenda-items",
                            timeout=15_000,
                        )
                        page.wait_for_load_state("networkidle", timeout=15_000)
                    except Exception:
                        page.wait_for_timeout(3000)
                except Exception as exc:
                    logger.warning("[%s] Failed to click meeting %s: %s", district, mtg_date, exc)
                    continue

                # ----------------------------------------------------------------
                # 4. Extract agenda items
                # ----------------------------------------------------------------
                agenda_container = page.query_selector(
                    "#agenda-items-view, .agenda-items-view, #agenda-items"
                )
                if agenda_container:
                    item_els = agenda_container.query_selector_all("[id]")
                else:
                    item_els = page.query_selector_all(
                        "#agenda-items-view [id], .agenda-item[id]"
                    )

                agenda_items: list[dict] = []
                seen_item_ids: set[str] = set()
                for el in item_els:
                    item_id = el.get_attribute("id") or ""
                    if not item_id or item_id in seen_item_ids:
                        continue
                    # Filter: BoardDocs item IDs tend to be 6–32 alphanumeric chars
                    if not re.match(r"^[A-Za-z0-9]{4,}", item_id):
                        continue
                    title = (el.inner_text() or "").strip()[:200]
                    if title:
                        agenda_items.append({"id": item_id, "title": title})
                        seen_item_ids.add(item_id)

                logger.info(
                    "[%s] Meeting %s: %d agenda items found",
                    district, mtg_date, len(agenda_items),
                )

                # ----------------------------------------------------------------
                # 5. LLM identifies which items to investigate
                # ----------------------------------------------------------------
                item_ids_to_check = _llm_identify_items(agenda_items, district)
                logger.info(
                    "[%s] LLM identified %d items to check", district, len(item_ids_to_check)
                )

                for item_id in item_ids_to_check:
                    # Find item title for logging
                    item_title = next(
                        (it["title"] for it in agenda_items if it["id"] == item_id),
                        item_id,
                    )

                    # ----------------------------------------------------------------
                    # 6. Click item, wait for right pane / attachments
                    # ----------------------------------------------------------------
                    try:
                        page.click(f"#{item_id}", timeout=10_000)
                        page.wait_for_timeout(1500)
                        try:
                            page.wait_for_load_state("networkidle", timeout=8_000)
                        except Exception:
                            pass
                    except Exception as exc:
                        logger.debug(
                            "[%s] Could not click item %s: %s", district, item_id, exc
                        )
                        continue

                    # ----------------------------------------------------------------
                    # 7. Find attachment links
                    # ----------------------------------------------------------------
                    link_els = page.query_selector_all(
                        ".public-attachment-link, "
                        "[id*='view-item-public'], "
                        "a[href*='/$file/'], "
                        "a[href*='.pdf'], "
                        "a[href*='/files/']"
                    )

                    raw_links: list[dict] = []
                    seen_hrefs: set[str] = set()
                    for lel in link_els:
                        href = lel.get_attribute("href") or ""
                        if not href or href in seen_hrefs:
                            continue
                        # Make absolute
                        if href.startswith("/"):
                            from urllib.parse import urlparse
                            parsed = urlparse(portal)
                            href = f"{parsed.scheme}://{parsed.netloc}{href}"
                        link_text = (lel.inner_text() or "").strip()[:200]
                        raw_links.append({"href": href, "text": link_text})
                        seen_hrefs.add(href)

                    if not raw_links:
                        logger.debug(
                            "[%s] Item %s (%s): no attachment links", district, item_id, item_title[:40]
                        )
                        continue

                    logger.info(
                        "[%s] Item %s: %d attachment link(s)", district, item_id, len(raw_links)
                    )

                    # ----------------------------------------------------------------
                    # 8. LLM verifies which links are salary/CBA PDFs
                    # ----------------------------------------------------------------
                    verified_links = _llm_verify_attachments(raw_links, district)

                    # ----------------------------------------------------------------
                    # 9. Download / record each verified link
                    # ----------------------------------------------------------------
                    for link in verified_links:
                        href = link["href"]
                        link_text = link.get("text", "")

                        if href in seen_urls:
                            logger.debug("[%s] Already seen URL %s", district, href[:80])
                            continue
                        seen_urls.add(href)

                        # Check if unid already downloaded by boarddocs_bulk.py
                        unid = _parse_unid_from_url(href)
                        if unid and unid in existing_unids:
                            logger.debug("[%s] Unid %s already in manifest", district, unid)
                            continue

                        # Build filename
                        fname_part = href.rstrip("/").split("/")[-1] or "document.pdf"
                        fname_part = "".join(
                            c if c.isalnum() or c in "._-" else "_" for c in fname_part
                        )
                        dest_filename = f"{mtg_year}_{re.sub(r'[^A-Za-z0-9_-]', '_', mtg_date[:20])}_{fname_part}"
                        dest = out_dir / dest_filename

                        score = _score(href, link_text or item_title, "", district, str(mtg_year), "any")

                        entry: dict = {
                            "district": district,
                            "source": "boarddocs_browser",
                            "url": href,
                            "title": link_text or item_title,
                            "filename": dest_filename,
                            "unid": unid or "",
                            "meeting_date": mtg_date,
                            "year": str(mtg_year),
                            "score": score,
                            "downloaded": False,
                        }

                        if dry_run:
                            logger.info(
                                "[%s] DRY RUN — %s (score=%d)", district, fname_part, score
                            )
                            entry["downloaded"] = "dry_run"
                            new_entries.append(entry)
                            if unid:
                                existing_unids.add(unid)
                            continue

                        if dest.exists():
                            entry["downloaded"] = True
                            new_entries.append(entry)
                            if unid:
                                existing_unids.add(unid)
                            continue

                        # ScraperBrain pre-download filter
                        decision = brain.should_download(href, link_text or item_title) if brain else "YES"
                        if decision == "NO":
                            logger.debug(
                                "[%s] ScraperBrain skipped %s (NO)", district, fname_part
                            )
                            continue

                        logger.info("[%s] Downloading %s → %s", district, fname_part, dest_filename)
                        ok = _download_pdf(href, dest, session)
                        entry["downloaded"] = ok

                        if not ok:
                            logger.warning("[%s] Failed to download %s", district, href)
                            new_entries.append(entry)
                            if unid:
                                existing_unids.add(unid)
                            continue

                        # MAYBE: verify with first 2 pages
                        if decision == "MAYBE" and brain:
                            pdf_bytes = dest.read_bytes()
                            if not brain.verify_maybe(pdf_bytes):
                                logger.debug(
                                    "[%s] ScraperBrain verify_maybe rejected %s", district, dest_filename
                                )
                                dest.unlink(missing_ok=True)
                                entry["downloaded"] = False
                                new_entries.append(entry)
                                if unid:
                                    existing_unids.add(unid)
                                continue

                        # Post-confirm metadata extraction
                        if brain:
                            pdf_bytes = dest.read_bytes()
                            meta = brain.extract_metadata(pdf_bytes)
                            if meta:
                                entry.update(meta)

                        new_entries.append(entry)
                        if unid:
                            existing_unids.add(unid)

                time.sleep(_RATE_LIMIT_S)

            context.close()
            browser.close()

    except Exception as exc:
        logger.warning("[%s] Browser scrape failed: %s", district, exc)
        return []

    # Merge and save manifest
    all_entries = existing_manifest + new_entries
    if not dry_run:
        manifest_path.write_text(json.dumps(all_entries, indent=2))

    downloaded = sum(1 for e in new_entries if e.get("downloaded") is True)
    logger.info(
        "[%s] Browser scrape done — %d new entries, %d downloaded",
        district, len(new_entries), downloaded,
    )
    return new_entries


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    parser = argparse.ArgumentParser(
        description="BoardDocs Playwright scraper with LLM navigation"
    )
    parser.add_argument("--dry-run", action="store_true", help="List candidates without downloading")
    parser.add_argument("--district", default="Denver Public Schools", help="District display name")
    parser.add_argument(
        "--url",
        default="https://go.boarddocs.com/co/dpsk12/Board.nsf",
        help="BoardDocs portal URL",
    )
    parser.add_argument(
        "--years", nargs="+", type=int, default=[2024, 2025],
        help="School years to scan (default: 2024 2025)",
    )
    args = parser.parse_args()

    entries = harvest_district_browser(
        district=args.district,
        boarddocs_url=args.url,
        target_years=args.years,
        dry_run=args.dry_run,
    )
    print(f"\n{'=' * 60}")
    print(f"BoardDocs browser scrape complete")
    print(f"  District : {args.district}")
    print(f"  Entries  : {len(entries)}")
    print(f"  Years    : {args.years}")
    if entries:
        print(f"\n  Sample entries:")
        for e in entries[:5]:
            print(f"    [{e.get('score', 0):3d}] {e['title'][:60]}")
            print(f"         {e['url'][:80]}")
    print(f"{'=' * 60}")


if __name__ == "__main__":
    main()
