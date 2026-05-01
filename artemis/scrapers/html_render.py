"""Artemis — HTML salary table render fallback.

Some districts (Brighton 27J was the trigger case) migrated away from
publishing PDFs to publishing salary tables as HTML — `<table>` rows
embedded in a CMS page, no downloadable PDF anywhere on the site. The
existing scrapers can't capture these because they're hunting for `.pdf`
links that don't exist.

This module is a tier-3 fallback: when the orchestrator hands us a
candidate page URL that looks salary-shaped (year token + role token +
detectable table) but isn't a PDF, we render the page to PDF via
Playwright (already a project dep) and return that as a downloadable
candidate. The unified scorer then evaluates it like any other PDF.

Trigger heuristic — the page must contain ALL of:
  - year token (e.g. "2024-25", "2024-2025", or a 4-digit year in 2018+)
  - a role/category token (teacher, certified, licensed, professional)
  - a `<table>` with at least 5 rows (cheap proxy for "this is a real
    schedule, not a navbar")

Output PDF lands in `{vault}/{safe_slug(district)}/html_render/` and
its candidate dict carries `source="html_render"` so the manifest +
content-verify gate can distinguish it.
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

logger = logging.getLogger("artemis")


_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
}

# Tokens that mark a page as plausibly a teacher salary schedule. Substring
# matched on the lowercased page text. We require at least one role token
# AND one year token AND at least 5 table rows.
_ROLE_TOKENS = (
    "teacher", "certified", "licensed", "professional",
    "salary schedule", "step and lane", "step & lane",
)
_YEAR_RE = re.compile(
    r"\b("
    r"20[2-9][0-9]-(?:20)?[2-9][0-9]"   # 2024-25 or 2024-2025
    r"|20[2-9][0-9]/(?:20)?[2-9][0-9]"  # 2024/25 etc
    r")\b"
)
_ANY_YEAR_RE = re.compile(r"\b20(?:1[8-9]|2[0-9])\b")  # 2018-2029

_REQUEST_TIMEOUT_S = 20
_MIN_TABLE_ROWS = 5


def looks_salary_shaped(html: str) -> tuple[bool, str]:
    """Quick text-only heuristic — does this page plausibly contain a
    teacher salary schedule? Returns (verdict, reason)."""
    if not html:
        return False, "empty html"
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(" ", strip=True).lower()

    has_role = any(tok in text for tok in _ROLE_TOKENS)
    if not has_role:
        return False, "no role token (teacher/certified/licensed/...)"

    has_year = bool(_YEAR_RE.search(text) or _ANY_YEAR_RE.search(text))
    if not has_year:
        return False, "no year token"

    # Table sniff — require at least one table with >= _MIN_TABLE_ROWS rows.
    # Avoids false-positives on a page that just mentions "teacher" + a year
    # but has no actual schedule data.
    big_table = False
    for tbl in soup.find_all("table"):
        if len(tbl.find_all("tr")) >= _MIN_TABLE_ROWS:
            big_table = True
            break
    if not big_table:
        return False, f"no <table> with >= {_MIN_TABLE_ROWS} rows"

    return True, "year+role+table"


def _slug_from_url(url: str) -> str:
    """Build a filesystem-safe slug from a URL (for the rendered PDF name)."""
    parsed = urllib.parse.urlparse(url)
    base = parsed.netloc + parsed.path
    safe = re.sub(r"[^\w.-]+", "_", base).strip("_")
    return safe[:80] or "page"


def render_page_to_pdf(url: str, dest_dir: Path) -> Optional[Path]:
    """Render `url` to PDF using Playwright (project dep already installed
    via the Dockerfile + requirements.txt). Returns the PDF path on success,
    None on any failure.

    Why Playwright vs the Chrome subprocess approach mentioned in the v2
    notes: we already ship Playwright Chromium in the container, so
    spawning a separate `Google Chrome` process is redundant and platform-
    dependent (the manual Mac-only path doesn't work on Linux). Playwright
    gives us the same `--print-to-pdf` capability cross-platform.
    """
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:
        logger.warning("html_render: Playwright unavailable: %s", exc)
        return None

    dest_dir.mkdir(parents=True, exist_ok=True)
    out = dest_dir / f"{_slug_from_url(url)}.pdf"

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
            ])
            try:
                ctx = browser.new_context()
                page = ctx.new_page()
                page.goto(url, wait_until="networkidle", timeout=30_000)
                # Give late-loading JS-rendered tables a beat to settle.
                # 1500ms covers most salary-table widgets we've seen.
                page.wait_for_timeout(1500)
                page.pdf(path=str(out), format="Letter",
                         print_background=True, prefer_css_page_size=False)
            finally:
                browser.close()
    except Exception as exc:
        logger.warning("html_render: render of %s failed: %s", url, exc)
        return None

    if not out.exists() or out.stat().st_size < 1000:
        logger.warning(
            "html_render: rendered PDF for %s is missing or suspiciously small",
            url,
        )
        return None
    return out


def discover(
    district: str,
    candidate_urls: list[str],
    session: Optional[requests.Session] = None,
) -> list[dict]:
    """Tier-3 fallback: for each `candidate_urls` entry that's an HTML page
    (not already a PDF), check if it's salary-shaped and render to PDF.

    Returns a list of candidate dicts compatible with the unified scorer.
    Each dict carries `source="html_render"` and the local file path lives
    at `local_pdf_path` so the orchestrator can move it into the vault
    instead of re-downloading.

    NOTE: this scraper is unusual — it doesn't have its own "go find URLs"
    step. The orchestrator passes in URLs that other scrapers (direct,
    DDG/Bing) flagged but couldn't download as PDFs. The trigger is
    explicit: "tried to download as PDF, got HTML".
    """
    if not candidate_urls:
        return []

    if session is None:
        session = requests.Session()

    from artemis.config import VAULT_ROOT
    from artemis.utils import safe_slug
    dest_dir = VAULT_ROOT / safe_slug(district) / "html_render"

    out: list[dict] = []
    for url in candidate_urls:
        if url.lower().rstrip("/").endswith(".pdf"):
            # Already a PDF — not our tier
            continue
        try:
            resp = session.get(url, headers=_HEADERS, timeout=_REQUEST_TIMEOUT_S)
        except Exception as exc:
            logger.debug("html_render: %s fetch failed: %s", url, exc)
            continue
        if resp.status_code != 200:
            continue
        ct = (resp.headers.get("Content-Type") or "").lower()
        if "html" not in ct:
            continue

        verdict, reason = looks_salary_shaped(resp.text)
        if not verdict:
            logger.debug("html_render: %s rejected: %s", url, reason)
            continue

        logger.info("[%s] html_render: rendering %s (%s)", district, url, reason)
        pdf_path = render_page_to_pdf(url, dest_dir)
        if not pdf_path:
            continue

        # Build the candidate dict. We attach `local_pdf_path` so the
        # orchestrator can copy the rendered PDF into the manifest pipeline
        # without a redundant HTTP fetch (we already have the bytes).
        title = url.split("/")[-1] or "rendered_page"
        out.append({
            "url":            url,            # for scoring + manifest dedup
            "title":          title,
            "filename":       pdf_path.name,
            "snippet":        f"HTML render of {url}",
            "source":         "html_render",
            "year":           "",
            "local_pdf_path": str(pdf_path),
        })
        time.sleep(0.5)

    if not out:
        return []

    # Late import to avoid circular dependencies
    from artemis.utils.scorer import score as _score
    for c in out:
        c["score"] = _score(
            url=c["url"],
            title=c["title"],
            snippet=c["snippet"],
            year=c["year"],
        )
    out.sort(key=lambda c: c["score"], reverse=True)
    logger.info("[%s] html_render: %d page(s) rendered", district, len(out))
    return out
