"""Artemis — BoardDocs 2026 HTML API scraper.

Replaces the legacy JSON-API scraper with the correct 2026 endpoint flow.

The BoardDocs Domino server requires a specific AJAX sequence for public
meeting data. Key discoveries:
  - All API calls target /{app_path}/ENDPOINT (no /Public in the path)
  - Every POST needs `current_committee_id` injected (jQuery ajaxPrefilter)
  - BD-GetPublicMtgs?open is gone (404); BD-GetMeetingsList?open replaced it
  - BD-GetAgendaItems?open never existed publicly; BD-GetAgenda?open returns HTML
  - BD-GetPublicFiles?open is the anonymous-user file attachment endpoint

Full API flow per district:
  1. GET  /{app_path}/Public
         → parse committee IDs from <a committeeid="..."> elements
  2. POST /{app_path}/BD-GetMeetingsList?open
         body: current_committee_id={cid}
         → JSON array of {unique, name, numberdate(YYYYMMDD), unid}
  3. POST /{app_path}/BD-GetAgenda?open
         body: id={meeting_unique}&current_committee_id={cid}
         → HTML with <li class="item" unique="..." unid="..."><span class="title">
  4. POST /{app_path}/BD-GetPublicFiles?open
         body: id={item_unique}
         → HTML with <a href> links to PDF files (empty if no public attachments)

Two public interfaces:
  run(district, boarddocs_url, manifest, target_years)
      → used by artemis CLI; writes to shared CSV manifest via download_pdf()

  mine_district(district, boarddocs_url, target_years, dry_run, vault_root)
      → drop-in replacement for scripts/boarddocs_bulk.mine_district();
        writes per-district manifest.json for auto-submit compatibility
"""
from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Optional

import requests
from bs4 import BeautifulSoup

from artemis.config import (
    AGENDA_KEYWORDS, BOARDDOCS_DELAY_S, TARGET_YEARS, VAULT_ROOT, MIN_DOWNLOAD_SCORE,
)
from artemis.utils import safe_slug, scorer
from artemis.utils.downloader import download_pdf
from artemis.utils.manifest import Manifest
from artemis.utils.logger import log_error

logger = logging.getLogger("artemis")

_GENERIC_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "X-Requested-With": "XMLHttpRequest",
    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
}
_TIMEOUT = 30
_MIN_PDF_BYTES = 10_000
_MAX_MEETINGS = 200  # safety cap — prevent runaway iteration

# BoardDocs' BD-GetMeetingsList endpoint segments meetings into "category"
# buckets — without a category param, the public portal defaults to the most
# recent slice and older meetings (where multi-year-old CBAs were ratified)
# never appear in the response.  CBAs renew every 2–4 years, so a default-only
# fetch silently misses the historical agreements we most need.
#
# We walk categories 0..N below.  Conventional BoardDocs deployments use:
#   0 = Recent / current school year (default)
#   1 = Prior period
#   2 = Archive
# Some deployments expose more (3, 4); empty / HTML responses for an unknown
# category short-circuit cleanly via the existing guards in _get_meetings.
# Five years comfortably covers the longest CBA cycles we've observed.
_MEETINGS_LOOKBACK_YEARS = 5
_MEETINGS_CATEGORIES = (0, 1, 2, 3, 4)


# ---------------------------------------------------------------------------
# URL helpers
# ---------------------------------------------------------------------------

def _base_url(boarddocs_url: str) -> str:
    """Return the Board.nsf base URL (no /Public suffix).

    The CSV stores URLs like https://go.boarddocs.com/co/d11/Board.nsf/Public.
    API calls must omit the /Public path segment.
    """
    url = boarddocs_url.rstrip("/")
    if not url.startswith("http"):
        url = "https://" + url
    if url.endswith("/Public"):
        url = url[: -len("/Public")]
    return url


def _safe_name(name: str) -> str:
    return "".join(c if c.isalnum() or c in " -_" else "_" for c in name).strip()


def _is_cba_related(text: str) -> bool:
    t = text.lower()
    return any(kw in t for kw in AGENDA_KEYWORDS)


# BoardDocs serves every attachment from matching agenda items — invoices,
# personnel reports, policy docs, bond contracts, etc.  Pre-filter by
# filename to avoid blowing the session budget on irrelevant PDFs before
# high-value salary/CBA documents get a chance to download.
_BOARDDOCS_JUNK_FILENAME_PATTERNS = re.compile(
    r"(?i)(?:"
    r"employment.{0,5}resignation|"
    r"personnel\s*report|"
    r"invoice|"
    r"purchase\s*order|"
    r"sales\s*order|"
    r"bond\s*contract|"
    r"SRO|"
    r"IGA\b|"
    r"intergovernmental|"
    r"dress\s*code|"
    r"crisis\s*management|"
    r"first\s*aid|"
    r"violent|aggress|"
    r"admission|"
    r"equal\s*(?:educational|employment)|"
    r"criminal\s*history|"
    r"monitoring\s*report|"
    r"external\s*monitoring|"
    r"non.?renewal|"
    r"new\s*member\s*resolution|"
    r"RMP\s*Presentation|"
    r"custodial\s*agreement|"
    r"paying\s*agent|"
    r"registrar\s*and\s*paying|"
    r"kagan|frontline|apple|"
    r"superintendent\s*search"
    r")"
)

# Filenames that SHOULD be kept even if they superficially match junk patterns
_BOARDDOCS_KEEP_FILENAME_PATTERNS = re.compile(
    r"(?i)(?:"
    r"salary|CBA\b|negotiated|bargaining|compensation|"
    r"certified.{0,15}staff|licensed.{0,15}staff|"
    r"master\s*agreement|"
    r"stipend|pay\s*schedule|wage|step.{0,5}lane"
    r")"
)


def _boarddocs_filename_is_junk(filename: str) -> bool:
    """Return True if a BoardDocs attachment filename is clearly not salary/CBA."""
    if _BOARDDOCS_KEEP_FILENAME_PATTERNS.search(filename):
        return False
    return bool(_BOARDDOCS_JUNK_FILENAME_PATTERNS.search(filename))


# ---------------------------------------------------------------------------
# Year parsing
# ---------------------------------------------------------------------------

def _meeting_year(m: dict) -> int:
    """Extract year from a meeting dict.

    2026 API returns numberdate (YYYYMMDD string, e.g. "20250611").
    Legacy formats: year int, ISO date, US date.
    """
    # 2026 format: "numberdate": "20250611"
    nd = str(m.get("numberdate", ""))
    if len(nd) == 8 and nd.isdigit():
        return int(nd[:4])

    # Legacy: explicit year field
    yr = m.get("year")
    if yr:
        try:
            return int(yr)
        except (ValueError, TypeError):
            pass

    # Legacy: ISO date "2019-09-24" or US date "09/24/2019"
    date_str = str(m.get("date") or m.get("meeting_date") or "")
    match = re.search(r"(\d{4})-\d{2}-\d{2}", date_str)
    if match:
        return int(match.group(1))
    match = re.search(r"\d{1,2}/\d{1,2}/(\d{4})", date_str)
    if match:
        return int(match.group(1))
    return 0


# ---------------------------------------------------------------------------
# BoardDocs 2026 API calls
# ---------------------------------------------------------------------------

def _get_committees(base: str, session: requests.Session) -> list[dict]:
    """GET /Public page (with fallback to base URL) and parse committee IDs.

    Returns list of {"id": "AB2MAN5A5366", "name": "Main Governing Board"}.

    Some districts return 404 on the /Public path; in that case we retry
    against the bare Board.nsf URL, which may serve the same HTML.
    """
    _page_headers = {k: v for k, v in _GENERIC_HEADERS.items()
                     if k not in ("X-Requested-With", "Content-Type")}
    candidates = [f"{base}/Public", base]

    r = None
    for url in candidates:
        try:
            from artemis.utils.rate_limiter import politely
            politely(url)
            resp = session.get(url, headers=_page_headers, timeout=_TIMEOUT)
            if resp.status_code == 404 and url.endswith("/Public"):
                logger.debug("BoardDocs /Public 404 at %s — retrying base URL", url)
                continue
            resp.raise_for_status()
            r = resp
            break
        except Exception as exc:
            if url == candidates[-1]:
                logger.warning("BoardDocs: could not fetch committees page %s: %s", url, exc)
                return []

    if r is None:
        return []

    soup = BeautifulSoup(r.text, "html.parser")
    committees: list[dict] = []
    seen: set[str] = set()

    # Primary: <a committeeid="AB2MAN5A5366" ...>Name</a>
    for a in soup.find_all("a", attrs={"committeeid": True}):
        cid = a.attrs["committeeid"].strip()
        if cid and cid not in seen:
            seen.add(cid)
            committees.append({"id": cid, "name": a.get_text(strip=True)})

    # Fallback: <option value="AB2MAN5A5366">Name</option>
    if not committees:
        for opt in soup.find_all("option"):
            cid = (opt.get("value") or "").strip()
            if cid and cid not in seen and len(cid) >= 8:
                seen.add(cid)
                committees.append({"id": cid, "name": opt.get_text(strip=True)})

    return committees


def _fetch_meetings_page(base: str, committee_id: str, category: Optional[int],
                         session: requests.Session) -> list[dict]:
    """POST BD-GetMeetingsList?open for a single (committee, category) pair.

    `category` is the BoardDocs time-bucket selector (see _MEETINGS_CATEGORIES).
    Pass None to fetch with no category param (legacy default behavior).
    """
    payload = {"current_committee_id": committee_id}
    if category is not None:
        payload["category"] = str(category)
    try:
        from artemis.utils.rate_limiter import politely
        meetings_url = f"{base}/BD-GetMeetingsList?open"
        politely(meetings_url)
        r = session.post(
            meetings_url,
            data=payload,
            headers=_GENERIC_HEADERS,
            timeout=_TIMEOUT,
        )
        r.raise_for_status()
        if not r.content.strip():
            return []
        # Guard: if server returned HTML instead of JSON, bail out
        if r.text.lstrip().startswith("<"):
            logger.debug("BoardDocs BD-GetMeetingsList returned HTML for %s (cid=%s, cat=%s)",
                         base, committee_id, category)
            return []
        ct = (r.headers.get("Content-Type") or "").lower()
        if "text/html" in ct:
            logger.debug("BoardDocs BD-GetMeetingsList Content-Type is HTML for %s (cat=%s)",
                         base, category)
            return []
        data = r.json()
        if not isinstance(data, list):
            return []
        # Filter to valid meeting dicts only
        return [m for m in data if isinstance(m, dict) and (m.get("unique") or m.get("unid"))]
    except Exception as exc:
        logger.debug("BoardDocs BD-GetMeetingsList failed for %s (cid=%s, cat=%s): %s",
                     base, committee_id, category, exc)
        return []


def _get_meetings(base: str, committee_id: str,
                  session: requests.Session) -> list[dict]:
    """Return all meetings for a committee, walking every category bucket.

    Default BoardDocs returns only the current-period bucket; CBAs renewed
    multiple years ago live in archive categories (1/2/3/...).  We iterate
    _MEETINGS_CATEGORIES, dedupe by `unique`, and also issue a no-category
    request for deployments that ignore the param (additive — strictly grows
    the set vs. the legacy single call).
    """
    collected: list[dict] = []
    seen: set[str] = set()

    # Legacy / no-category call first — preserves prior behavior for portals
    # that don't honor `category` and lets us detect duplicates cheaply.
    pages = [(None, _fetch_meetings_page(base, committee_id, None, session))]
    for cat in _MEETINGS_CATEGORIES:
        pages.append((cat, _fetch_meetings_page(base, committee_id, cat, session)))

    consecutive_empty = 0
    for cat, page in pages:
        if not page:
            # Stop early once we've seen a couple of consecutive empties beyond
            # category 0 — it means this deployment only exposes a few buckets.
            if cat is not None and cat >= 1:
                consecutive_empty += 1
                if consecutive_empty >= 2:
                    continue
            continue
        consecutive_empty = 0
        added = 0
        for m in page:
            key = m.get("unique") or m.get("unid") or ""
            if key and key not in seen:
                seen.add(key)
                collected.append(m)
                added += 1
        logger.debug("BoardDocs BD-GetMeetingsList cid=%s cat=%s: %d returned, %d new",
                     committee_id, cat, len(page), added)

    logger.info(
        "BoardDocs BD-GetMeetingsList cid=%s: %d meetings collected across %d category pages",
        committee_id, len(collected), len(pages),
    )
    return collected


def _get_agenda_items(base: str, meeting_unique: str, committee_id: str,
                      session: requests.Session) -> list[dict]:
    """POST BD-GetAgenda?open — parse HTML for agenda items.

    Returns list of {"unique": ..., "unid": ..., "title": ...}.
    """
    try:
        from artemis.utils.rate_limiter import politely
        agenda_url = f"{base}/BD-GetAgenda?open"
        politely(agenda_url)
        r = session.post(
            agenda_url,
            data={"id": meeting_unique, "current_committee_id": committee_id},
            headers=_GENERIC_HEADERS,
            timeout=_TIMEOUT,
        )
        r.raise_for_status()
        if not r.content.strip():
            return []
    except Exception as exc:
        logger.debug("BoardDocs BD-GetAgenda failed (mtg=%s): %s", meeting_unique, exc)
        return []

    soup = BeautifulSoup(r.text, "html.parser")
    items: list[dict] = []
    for li in soup.find_all("li", class_="item"):
        unique = (li.get("unique") or "").strip()
        unid = (li.get("unid") or "").strip()
        title_el = li.find("span", class_="title")
        title = title_el.get_text(strip=True) if title_el else ""
        if unique:
            items.append({"unique": unique, "unid": unid, "title": title})
    return items


def _get_item_files(base: str, item_unique: str,
                    session: requests.Session) -> list[dict]:
    """POST BD-GetPublicFiles?open — parse HTML for PDF file links.

    This is the anonymous-user endpoint (bd.user_is_anonymous path in main.js).
    Returns list of {"url": ..., "filename": ..., "unid": ...}.
    """
    try:
        from artemis.utils.rate_limiter import politely
        files_url = f"{base}/BD-GetPublicFiles?open"
        politely(files_url)
        r = session.post(
            files_url,
            data={"id": item_unique},
            headers=_GENERIC_HEADERS,
            timeout=_TIMEOUT,
        )
        r.raise_for_status()
        if not r.content.strip():
            return []
    except Exception:
        return []

    soup = BeautifulSoup(r.text, "html.parser")
    files: list[dict] = []
    for a in soup.find_all("a", href=True):
        href = str(a["href"])
        name = a.get_text(strip=True) or href.split("/")[-1]
        # Skip non-PDF links
        if not (href.lower().endswith(".pdf") or "/$file/" in href
                or "/files/" in href.lower()):
            continue
        # Extract unid from URL pattern: /files/{UNID}/$file/{name}
        unid = ""
        m = re.search(r"/files/([A-F0-9]{32})/\$file/", href, re.IGNORECASE)
        if m:
            unid = m.group(1)
        # Make absolute
        if href.startswith("/"):
            href = "https://go.boarddocs.com" + href
        files.append({"url": href, "filename": name, "unid": unid})
    return files


# ---------------------------------------------------------------------------
# Discovery — returns candidates without downloading (used by both modes)
# ---------------------------------------------------------------------------

def discover(
    district: str,
    boarddocs_url: str,
    session: Optional[requests.Session] = None,
    target_years: Optional[list] = None,
) -> list[dict]:
    """Collect all CBA-related file candidates from BoardDocs without downloading.

    Returns list of {url, filename, title, snippet, source, year} dicts.
    Used by main.py's unified download pipeline.
    """
    if not boarddocs_url:
        return []

    years = set(target_years) if target_years else set(TARGET_YEARS)
    base = _base_url(boarddocs_url)
    if session is None:
        session = requests.Session()

    committees = _get_committees(base, session)
    if not committees:
        logger.warning("[%s] BoardDocs discover: no committees at %s", district, base)
        return []

    all_meetings: list[dict] = []
    seen_uniques: set[str] = set()
    for comm in committees:
        for m in _get_meetings(base, comm["id"], session):
            u = m.get("unique", "")
            if u and u not in seen_uniques:
                seen_uniques.add(u)
                m["_committee_id"] = comm["id"]
                all_meetings.append(m)
        time.sleep(BOARDDOCS_DELAY_S)

    relevant = [m for m in all_meetings if _meeting_year(m) in years]
    logger.info("[%s] BoardDocs discover: %d/%d meetings in target years",
                district, len(relevant), len(all_meetings))

    candidates: list[dict] = []
    capped = relevant[:_MAX_MEETINGS]
    total_to_scan = len(capped)
    for mtg_idx, mtg in enumerate(capped, 1):
        mtg_unique = mtg.get("unique", "")
        comm_id    = mtg.get("_committee_id", "")
        mtg_year   = _meeting_year(mtg)
        mtg_date   = str(mtg.get("numberdate") or mtg.get("date") or "unknown")

        if mtg_idx % 25 == 0 or mtg_idx == 1:
            logger.info("[%s] BoardDocs scanning meeting %d/%d (%d candidates so far)",
                        district, mtg_idx, total_to_scan, len(candidates))

        items = _get_agenda_items(base, mtg_unique, comm_id, session)
        time.sleep(BOARDDOCS_DELAY_S)

        for item in items:
            if not _is_cba_related(item["title"]):
                continue
            files = _get_item_files(base, item["unique"], session)
            time.sleep(BOARDDOCS_DELAY_S)
            for f in files:
                if _boarddocs_filename_is_junk(f["filename"]):
                    logger.debug("[%s] BoardDocs pre-filter: skipping junk file %s",
                                 district, f["filename"][:60])
                    continue
                candidates.append({
                    "url":      f["url"],
                    "filename": f["filename"],
                    "title":    item["title"],
                    "snippet":  f"BoardDocs meeting {mtg_date}",
                    "source":   "boarddocs",
                    "year":     str(mtg_year),
                })

    logger.info("[%s] BoardDocs discover: %d file candidates", district, len(candidates))
    return candidates


# ---------------------------------------------------------------------------
# CLI entry point — uses shared artemis CSV manifest
# ---------------------------------------------------------------------------

def run(district: str, boarddocs_url: str, manifest: Manifest,
        target_years: Optional[list] = None) -> dict:
    """Run BoardDocs scraper for one district.  Returns {downloaded, errors, best_score}."""
    if not boarddocs_url:
        return {"downloaded": 0, "errors": 0, "best_score": 0}

    counts = {"downloaded": 0, "errors": 0, "best_score": 0}
    best_score = 0
    dest_dir = VAULT_ROOT / safe_slug(district) / "boarddocs"
    dest_dir.mkdir(parents=True, exist_ok=True)
    session = requests.Session()

    candidates = discover(district, boarddocs_url, session, target_years)

    for cand in candidates:
        s = scorer.score(
            cand["url"], cand.get("filename", ""), cand.get("title", ""),
            cand.get("snippet", ""), district, cand.get("year", ""),
        )
        if s < MIN_DOWNLOAD_SCORE:
            logger.info("[%s] [DISCARDED_NOISE] BoardDocs score=%d (<%d): %s",
                        district, s, MIN_DOWNLOAD_SCORE,
                        (cand.get("title") or cand["url"])[:80])
            continue

        best_score = max(best_score, s)
        logger.info("[%s] [BOARDDOCS_FOUND] score=%d  %s",
                    district, s,
                    (cand.get("filename") or cand.get("title") or cand["url"])[:80])
        try:
            ok = download_pdf(
                url=cand["url"],
                district=district,
                source="boarddocs",
                dest_dir=dest_dir,
                manifest=manifest,
                date_str=cand.get("year", "unknown"),
                session=session,
                title=cand.get("title", ""),
            )
            if ok:
                counts["downloaded"] += 1
        except Exception as exc:
            log_error(logger, district, "boarddocs", cand["url"], str(exc))
            counts["errors"] += 1

    counts["best_score"] = best_score
    logger.info("[%s] BoardDocs: %d PDFs downloaded, %d errors (best_score=%d)",
                district, counts["downloaded"], counts["errors"], best_score)
    return counts


# ---------------------------------------------------------------------------
# Web app shim — matches scripts/boarddocs_bulk.mine_district() API exactly
# ---------------------------------------------------------------------------

def mine_district(
    district: str,
    boarddocs_url: str,
    target_years: list,
    dry_run: bool = False,
    vault_root: Optional[Path] = None,
) -> list[dict]:
    """Mine BoardDocs for one district across target_years.

    Drop-in replacement for scripts/boarddocs_bulk.mine_district().
    Writes per-district manifest.json (required by auto-submit in app.py).
    Returns list of manifest entry dicts.
    """
    if not boarddocs_url:
        return []

    root = vault_root or VAULT_ROOT
    safe = _safe_name(district)
    out_dir = root / safe / "boarddocs"
    out_dir.mkdir(parents=True, exist_ok=True)

    base = _base_url(boarddocs_url)
    session = requests.Session()

    manifest_path = out_dir / "manifest.json"
    existing_manifest: list[dict] = []
    if manifest_path.exists():
        try:
            existing_manifest = json.loads(manifest_path.read_text())
        except Exception:
            pass

    existing_unids = {
        e["unid"] for e in existing_manifest
        if "unid" in e and e.get("downloaded") is True
    }

    brain = None
    try:
        from scripts.scraper_brain import ScraperBrain
        brain = ScraperBrain()
    except Exception:
        pass
    logger.info("[%s] BoardDocs: ScraperBrain %s", district, "active" if brain else "disabled")

    _score_fn = None
    try:
        from artemis.utils import scorer as _unified_scorer
        _score_fn = lambda url, title, snip, dist, yr, dt: _unified_scorer.score(
            url, filename=url.rsplit("/", 1)[-1].split("?")[0],
            title=title, snippet=snip, district=dist,
            year=yr.split("-")[0] if "-" in yr else yr,
        )
    except ImportError:
        pass

    # Get committees → meetings
    committees = _get_committees(base, session)
    if not committees:
        logger.warning("[%s] BoardDocs: no committees found at %s", district, base)
        return []

    all_meetings: list[dict] = []
    seen_uniques: set[str] = set()
    for comm in committees:
        for m in _get_meetings(base, comm["id"], session):
            u = m.get("unique", "")
            if u and u not in seen_uniques:
                seen_uniques.add(u)
                m["_committee_id"] = comm["id"]
                all_meetings.append(m)
        time.sleep(BOARDDOCS_DELAY_S)

    years_set = set(target_years)
    relevant = [m for m in all_meetings if _meeting_year(m) in years_set]

    logger.info(
        "[%s] BoardDocs: %d/%d meetings in target years %s–%s",
        district, len(relevant), len(all_meetings),
        min(target_years), max(target_years),
    )

    new_entries: list[dict] = []

    for mtg in relevant[:_MAX_MEETINGS]:
        mtg_unique = mtg.get("unique", "")
        comm_id = mtg.get("_committee_id", "")
        yr_int = _meeting_year(mtg)
        mtg_year = str(yr_int) if yr_int else ""
        mtg_date = str(mtg.get("numberdate") or mtg.get("date") or "unknown")

        items = _get_agenda_items(base, mtg_unique, comm_id, session)
        time.sleep(BOARDDOCS_DELAY_S)

        salary_items = [i for i in items if _is_cba_related(i["title"])]
        if not salary_items:
            continue

        logger.info("[%s] Meeting %s (%s): %d salary-related item(s)",
                    district, mtg_date, mtg_year, len(salary_items))

        for item in salary_items:
            files = _get_item_files(base, item["unique"], session)
            time.sleep(BOARDDOCS_DELAY_S)

            for f in files:
                if _boarddocs_filename_is_junk(f["filename"]):
                    logger.debug("[%s] BoardDocs pre-filter: skipping junk file %s",
                                 district, f["filename"][:60])
                    continue
                unid = f["unid"] or item["unique"]
                if unid in existing_unids:
                    logger.debug("[%s] Already have unid %s — skipping", district, unid)
                    continue

                score = (_score_fn(f["url"], item["title"], "", district, mtg_year, "any")
                         if _score_fn else 0)
                safe_filename = "".join(
                    c if c.isalnum() or c in "._-" else "_" for c in f["filename"]
                )
                dest_filename = f"{mtg_year}_{mtg_date}_{safe_filename}"
                dest = out_dir / dest_filename

                entry: dict = {
                    "district": district,
                    "source": "boarddocs",
                    "url": f["url"],
                    "title": item["title"],
                    "filename": dest_filename,
                    "unid": unid,
                    "meeting_date": mtg_date,
                    "year": mtg_year,
                    "score": score,
                    "downloaded": False,
                }

                if dry_run:
                    logger.info("[%s] DRY RUN — %s (score=%d)", district, f["filename"], score)
                    entry["downloaded"] = "dry_run"
                    new_entries.append(entry)
                    existing_unids.add(unid)
                    continue

                if dest.exists():
                    entry["downloaded"] = True
                    new_entries.append(entry)
                    existing_unids.add(unid)
                    continue

                decision = brain.should_download(f["url"], item["title"]) if brain else "YES"
                if decision == "NO":
                    logger.debug("[%s] ScraperBrain skipped %s (NO)", district, f["filename"])
                    continue

                logger.info("[%s] Downloading %s → %s", district, f["filename"], dest_filename)
                try:
                    from artemis.utils.rate_limiter import politely
                    politely(f["url"])
                    resp = session.get(f["url"], headers=_GENERIC_HEADERS,
                                       timeout=_TIMEOUT * 2, stream=True)
                    resp.raise_for_status()
                    data = resp.content
                    ok = len(data) >= _MIN_PDF_BYTES and data.startswith(b"%PDF")
                    if ok:
                        dest.write_bytes(data)
                except Exception as exc:
                    logger.warning("[%s] BoardDocs download failed %s: %s", district, f["url"], exc)
                    ok = False

                entry["downloaded"] = ok

                if not ok:
                    new_entries.append(entry)
                    time.sleep(BOARDDOCS_DELAY_S)
                    continue

                if decision == "MAYBE" and brain:
                    pdf_bytes = dest.read_bytes()
                    if not brain.verify_maybe(pdf_bytes):
                        logger.debug("[%s] ScraperBrain verify_maybe rejected %s",
                                     district, dest_filename)
                        dest.unlink(missing_ok=True)
                        entry["downloaded"] = False
                        new_entries.append(entry)
                        time.sleep(BOARDDOCS_DELAY_S)
                        continue

                if brain:
                    pdf_bytes = dest.read_bytes()
                    meta = brain.extract_metadata(pdf_bytes)
                    if meta:
                        entry.update(meta)

                new_entries.append(entry)
                existing_unids.add(unid)
                time.sleep(BOARDDOCS_DELAY_S)

    all_entries = existing_manifest + new_entries
    if not dry_run:
        manifest_path.write_text(json.dumps(all_entries, indent=2))

    downloaded = sum(1 for e in new_entries if e.get("downloaded") is True)
    logger.info("[%s] BoardDocs: %d PDFs downloaded", district, downloaded)
    return new_entries
