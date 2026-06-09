"""Artemis — Public Google Drive folder enumeration.

Some districts (Weld RE-4 was the trigger case) publish salary schedules
in a public Google Drive folder rather than on a CMS page. The folder web
view exposes file IDs in the page HTML — we can parse those out and build
direct download URLs without needing Drive API auth.

Two file kinds we care about:
  - Drive files (PDFs, DOCXs):
      https://drive.google.com/uc?export=download&id={FILE_ID}
  - Google Sheets (which may contain salary grids natively):
      https://docs.google.com/spreadsheets/d/{SHEET_ID}/export?format=pdf

The folder HTML embeds files in `<div data-id="...">` blocks. We sniff
the file kind from the data-mimeType / data-tooltip / surrounding text
when present, falling back to "drive_file" + the uc?export=download
download URL.

Inputs accepted by `discover`:
  - A folder URL: https://drive.google.com/drive/folders/{FOLDER_ID}
  - A direct shared file URL: https://drive.google.com/file/d/{FILE_ID}/view
  - A Sheets URL: https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit
  - A naked folder ID

This scraper is OPTIONAL — it's only invoked when a district has a
known Drive folder URL configured in the registry (or, in the future,
when direct_crawl detects a Drive embed on the district homepage).
"""
from __future__ import annotations

import logging
import re
import time
import urllib.parse
from typing import Optional

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger("artemis")


_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
}

_REQUEST_TIMEOUT_S = 20

# Drive file IDs are alphanumeric + dash + underscore, typically 25-44 chars.
# We require >= 20 to filter out short attribute values that aren't real IDs.
_FILE_ID_RE = re.compile(r"\b[A-Za-z0-9_-]{20,}\b")

_FOLDER_URL_RE = re.compile(
    r"^https?://drive\.google\.com/drive/(?:u/\d+/)?folders/([A-Za-z0-9_-]+)"
)
_FILE_URL_RE = re.compile(
    r"^https?://drive\.google\.com/file/d/([A-Za-z0-9_-]+)"
)
_SHEET_URL_RE = re.compile(
    r"^https?://docs\.google\.com/spreadsheets/d/([A-Za-z0-9_-]+)"
)


def _build_download_url(file_id: str, kind: str = "drive_file") -> str:
    """Build a direct-download URL for a Drive file or a Sheets-as-PDF export."""
    if kind == "sheet":
        return f"https://docs.google.com/spreadsheets/d/{file_id}/export?format=pdf"
    return f"https://drive.google.com/uc?export=download&id={file_id}"


def _classify_input(input_url: str) -> tuple[str, str]:
    """Return (kind, identifier) for the given input.

    Kinds:
      'folder' — enumerate via _enumerate_folder
      'file'   — single direct-download URL
      'sheet'  — single Sheets-PDF export
      'unknown' — bail
    """
    if not input_url:
        return "unknown", ""
    m = _FOLDER_URL_RE.match(input_url)
    if m:
        return "folder", m.group(1)
    m = _FILE_URL_RE.match(input_url)
    if m:
        return "file", m.group(1)
    m = _SHEET_URL_RE.match(input_url)
    if m:
        return "sheet", m.group(1)
    # Naked ID — assume folder (the most common entry point).
    if re.match(r"^[A-Za-z0-9_-]{20,}$", input_url):
        return "folder", input_url
    return "unknown", ""


def _enumerate_folder(
    folder_id: str,
    session: requests.Session,
) -> list[tuple[str, str, str]]:
    """Fetch the public folder web view and parse out the embedded files.

    Returns a list of (file_id, file_name, file_kind) tuples. file_kind is
    'sheet' for Google Sheets entries (we can export those to PDF) and
    'drive_file' for everything else (PDF, DOCX, etc.)

    Returns [] on any HTTP error or if the folder's public view doesn't
    expose file metadata (Drive sometimes serves a JS-only shell).
    """
    folder_url = f"https://drive.google.com/drive/folders/{folder_id}"
    try:
        resp = session.get(folder_url, headers=_HEADERS, timeout=_REQUEST_TIMEOUT_S)
    except Exception as exc:
        logger.warning("google_drive: folder fetch %s failed: %s", folder_id, exc)
        return []
    if resp.status_code != 200:
        logger.warning(
            "google_drive: folder %s returned %d", folder_id, resp.status_code,
        )
        return []

    html = resp.text
    soup = BeautifulSoup(html, "html.parser")

    # Strategy 1: <div data-id="..."> blocks — Drive's modern public folder
    # view emits these for each file. Each div carries the ID and often a
    # data-tooltip attribute with the filename and file kind.
    found: dict[str, tuple[str, str]] = {}
    for div in soup.find_all(attrs={"data-id": True}):
        fid = (div.get("data-id") or "").strip()
        if not _FILE_ID_RE.fullmatch(fid):
            continue
        # Skip the folder's own ID (which appears as the page-root data-id)
        if fid == folder_id:
            continue
        name = (
            div.get("data-tooltip")
            or div.get("aria-label")
            or div.get_text(" ", strip=True)
            or fid
        )[:200]
        # Sheets are detected by mimeType attr or by file-extension pattern
        mime = (div.get("data-mime-type") or "").lower()
        kind = "sheet" if "spreadsheet" in mime else "drive_file"
        found[fid] = (name, kind)

    # Strategy 2: regex-grep for /file/d/{id} or /spreadsheets/d/{id}
    # patterns in the raw HTML. Some Drive views embed file links as anchors
    # rather than data-id divs.
    for pattern, kind in (
        (r'/file/d/([A-Za-z0-9_-]{20,})', "drive_file"),
        (r'/spreadsheets/d/([A-Za-z0-9_-]{20,})', "sheet"),
    ):
        for fid in re.findall(pattern, html):
            if fid == folder_id or fid in found:
                continue
            found[fid] = (fid, kind)  # name unknown — fall back to ID

    return [(fid, name, kind) for fid, (name, kind) in found.items()]


def discover(
    district: str,
    drive_url: str,
    session: Optional[requests.Session] = None,
) -> list[dict]:
    """Return scored Drive-hosted PDF candidates for `district`.

    `drive_url` is a folder URL, file URL, sheet URL, or a naked file ID.
    Folder URLs are enumerated; single-file inputs return one candidate.

    Returns [] if drive_url is empty, classification fails, or the folder
    yields nothing.
    """
    if not drive_url:
        return []

    if session is None:
        session = requests.Session()

    kind, ident = _classify_input(drive_url)
    if kind == "unknown":
        logger.debug("google_drive: cannot classify %s — skipping", drive_url)
        return []

    raw: list[dict] = []
    if kind == "folder":
        entries = _enumerate_folder(ident, session)
        for fid, name, fkind in entries:
            raw.append({
                "url":      _build_download_url(fid, fkind),
                "title":    name,
                "filename": name if name.lower().endswith((".pdf", ".docx")) else f"{name}.pdf",
                "snippet":  f"Drive folder {ident[:12]}…",
                "source":   "google_drive",
                "year":     "",
            })
    elif kind == "file":
        raw.append({
            "url":      _build_download_url(ident, "drive_file"),
            "title":    f"drive_file_{ident[:8]}",
            "filename": f"drive_file_{ident[:8]}.pdf",
            "snippet":  "Direct Drive file link",
            "source":   "google_drive",
            "year":     "",
        })
    elif kind == "sheet":
        raw.append({
            "url":      _build_download_url(ident, "sheet"),
            "title":    f"sheet_{ident[:8]}",
            "filename": f"sheet_{ident[:8]}.pdf",
            "snippet":  "Google Sheets exported to PDF",
            "source":   "google_drive",
            "year":     "",
        })

    if not raw:
        return []

    # Late import to avoid circular dependencies
    from artemis.utils.scorer import score as _score
    for c in raw:
        c["score"] = _score(
            url=c["url"],
            title=c["title"],
            snippet=c["snippet"],
            year=c["year"],
        )
    raw.sort(key=lambda c: c["score"], reverse=True)
    logger.info(
        "[%s] google_drive: %d candidate(s) from %s input",
        district, len(raw), kind,
    )
    return raw
