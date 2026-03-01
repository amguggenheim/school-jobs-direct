"""Artemis shared PDF downloader.

Every scraper calls download_pdf() — it handles:
  - URL-first dedup check (skip if already in manifest)
  - Download with timeout + retries
  - SHA-256 hash computation
  - Hash-based dedup check (same file, different source)
  - Saving to vault with correct filename
  - Manifest append on success
  - Error logging on failure

File naming convention:
  {source}_{date}_{sanitized_name}.pdf
  source: boarddocs | wayback | google | direct
  date: YYYY-MM-DD or "unknown"
  sanitized_name: urllib.parse.unquote → spaces=underscores → strip special
                  chars → truncate to MAX_FILENAME_LENGTH chars
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time
import urllib.parse
import re
from pathlib import Path
from typing import Optional

import requests

from artemis.config import (
    DOWNLOAD_TIMEOUT_S, DOWNLOAD_RETRIES, MIN_PDF_BYTES, MAX_FILENAME_LENGTH,
    MAX_SESSION_MB, REQ_TIMEOUT,
)
from artemis.utils.manifest import Manifest

logger = logging.getLogger("artemis")

# ---------------------------------------------------------------------------
# Session budget — caps total bytes downloaded across all threads
# ---------------------------------------------------------------------------

_session_lock = threading.Lock()
_session_bytes = 0


class SessionBudgetExceeded(Exception):
    pass


def _check_budget(n: int) -> None:
    """Add n bytes to the session counter and raise if the budget is exceeded."""
    global _session_bytes
    with _session_lock:
        _session_bytes += n
        if _session_bytes > MAX_SESSION_MB * 1_000_000:
            raise SessionBudgetExceeded(
                f"Session budget {MAX_SESSION_MB} MB exceeded "
                f"({_session_bytes / 1_000_000:.1f} MB downloaded)"
            )


_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
}


def sanitize_filename(raw: str) -> str:
    """Decode percent-encoding, replace spaces with underscores, strip junk.

    >>> sanitize_filename("Certified%20Salary%20Schedule%202023-24%20(final).pdf")
    'Certified_Salary_Schedule_2023-24_final_'
    """
    decoded = urllib.parse.unquote(raw)
    # Strip extension — we'll add .pdf back
    stem = decoded
    for ext in (".pdf", ".PDF"):
        if stem.lower().endswith(ext.lower()):
            stem = stem[: -len(ext)]
            break
    # Spaces → underscores; keep alphanumeric, dash, dot, underscore
    stem = re.sub(r"\s+", "_", stem)
    stem = re.sub(r"[^\w.\-]", "_", stem)
    # Collapse multiple underscores; only strip leading (not trailing) underscores
    stem = re.sub(r"_+", "_", stem).lstrip("_")
    # Truncate
    return stem[:MAX_FILENAME_LENGTH]


def build_filename(source: str, date_str: str, url: str) -> str:
    """Return the final filename for a PDF."""
    raw_name = urllib.parse.urlparse(url).path.rstrip("/").split("/")[-1] or "document"
    safe_name = sanitize_filename(raw_name)
    safe_date = re.sub(r"[^\d\-]", "", date_str)[:10] or "unknown"
    return f"{source}_{safe_date}_{safe_name}.pdf"


def download_pdf(
    url: str,
    district: str,
    source: str,
    dest_dir: Path,
    manifest: Manifest,
    date_str: str = "unknown",
    session: Optional[requests.Session] = None,
) -> bool:
    """Download a PDF and record it in the manifest.

    Returns True if newly downloaded, False if skipped or failed.
    """
    # URL-first dedup
    if manifest.already_have_url(url):
        logger.debug("[%s] Skipping already-recorded URL: %s", district, url[:80])
        return False

    dest_dir.mkdir(parents=True, exist_ok=True)
    filename = build_filename(source, date_str, url)
    dest = dest_dir / filename

    # Try to download (with retries)
    data: Optional[bytes] = None
    sess = session or requests.Session()
    for attempt in range(1, DOWNLOAD_RETRIES + 2):
        try:
            resp = sess.get(
                url, headers=_HEADERS,
                timeout=(REQ_TIMEOUT, DOWNLOAD_TIMEOUT_S),
                stream=True,
            )
            resp.raise_for_status()
            data = resp.content
            break
        except Exception as exc:
            if attempt <= DOWNLOAD_RETRIES:
                time.sleep(2 ** attempt)
            else:
                logger.warning("[%s] Download failed (attempt %d): %s — %s",
                               district, attempt, url[:80], exc)
                return False

    if data is None:
        return False

    # Validate — must be a real PDF of reasonable size
    if len(data) < MIN_PDF_BYTES:
        logger.debug("[%s] Too small (%d bytes), skipping: %s", district, len(data), url[:80])
        return False
    if not data[:4] == b"%PDF":
        logger.debug("[%s] Not a PDF (bad magic), skipping: %s", district, url[:80])
        return False

    # Hash-based dedup
    sha256 = hashlib.sha256(data).hexdigest()
    if manifest.already_have_hash(district, sha256):
        logger.debug("[%s] Duplicate content (hash match), skipping: %s", district, url[:80])
        # Mark URL seen in-memory only — no manifest row, no file written.
        # The URL will be re-checked on the next run, hit the hash gate again,
        # and skip cleanly.  This avoids phantom CSV rows pointing to no file.
        manifest.skip_url(url)
        return False

    # Budget check BEFORE writing to avoid orphaned files on budget breach
    _check_budget(len(data))
    dest.write_bytes(data)
    manifest.record(district, source, url, filename, len(data), sha256)
    logger.info("[%s] %s  ✓  %s  (%d KB)", district, source, filename[:60], len(data) // 1024)
    return True
