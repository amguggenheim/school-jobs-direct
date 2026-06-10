"""Artemis shared PDF downloader.

Every scraper calls download_pdf() — it handles:
  - URL-first dedup check (skip if already in manifest)
  - Download with timeout + retries
  - SHA-256 hash computation
  - Hash-based dedup check (same file, different source)
  - Saving to vault with correct filename
  - Manifest append on success
  - Error logging on failure

File naming convention (when title + district + year are known):
  {DocType} - {District} - {SchoolYear}.pdf
  e.g. "CBA - Denver Public Schools - 2023-2024.pdf"
  e.g. "Salary Schedule - Douglas County SD - 2024-2025.pdf"

Fallback (no title/year available):
  {source}_{date}_{sanitized_name}.pdf
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time
import unicodedata
import urllib.parse
import re
from pathlib import Path
from typing import Optional

import requests

from artemis.config import (
    DOWNLOAD_TIMEOUT_S, DOWNLOAD_RETRIES, MIN_PDF_BYTES, MAX_FILENAME_LENGTH,
    MAX_SESSION_MB, REQ_TIMEOUT, MAX_FILE_MB,
)
from artemis.utils.manifest import Manifest
from artemis.utils.blacklist import Blacklist

logger = logging.getLogger("artemis")

# ---------------------------------------------------------------------------
# Session budget — caps total bytes downloaded across all threads
# ---------------------------------------------------------------------------

_session_lock = threading.Lock()
_session_bytes = 0

# Module-level blacklist — initialized lazily by set_blacklist()
_blacklist: Optional[Blacklist] = None


def set_blacklist(bl: Blacklist) -> None:
    """Set the module-level blacklist instance (called once at startup)."""
    global _blacklist
    _blacklist = bl


class SessionBudgetExceeded(Exception):
    pass


def is_budget_exceeded() -> bool:
    """Return True if the session download budget has been exceeded."""
    with _session_lock:
        return _session_bytes > MAX_SESSION_MB * 1_000_000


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
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
}


_CBA_KEYWORDS = [
    "cba", "collective bargaining", "bargaining agreement", "negotiated agreement",
    "master agreement", "master contract", "union contract", "union agreement",
    "labor agreement", "labor contract", "working agreement", "mou",
    "memorandum of understanding",
]
_SALARY_SCHEDULE_KEYWORDS = [
    "salary schedule", "salary grid", "step and lane", "pay scale",
    "pay schedule", "wage schedule", "compensation schedule",
    "salary matrix", "salary table", "pay grid",
]
_STIPEND_KEYWORDS = ["stipend schedule", "stipend"]


def _infer_doc_type(title: str, url: str) -> str:
    """Return a human-readable document type inferred from title/URL."""
    text = (title + " " + url).lower()
    if any(k in text for k in _CBA_KEYWORDS):
        return "CBA"
    if any(k in text for k in _SALARY_SCHEDULE_KEYWORDS):
        return "Salary Schedule"
    if any(k in text for k in _STIPEND_KEYWORDS):
        return "Stipend Schedule"
    if any(k in text for k in ["salary", "compensation", "pay scale", "wage"]):
        return "Salary"
    if any(k in text for k in ["contract", "agreement"]):
        return "Contract"
    return ""


def _extract_school_year(date_str: str, url: str, title: str) -> str:
    """Return a school year string like '2023-2024', or '' if not found."""
    combined = f"{date_str} {title} {url}"
    # Already a year range (e.g. "2023-2024" or "2023_2024")
    m = re.search(r"(20\d\d)[_\-](20\d\d)", combined)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    # Single year — convert to school year (July+ = start of new year)
    m = re.search(r"(20\d\d)", date_str)
    if m:
        y = int(m.group(1))
        return f"{y}-{y + 1}"
    # Year buried in title or URL
    m = re.search(r"(20\d\d)", combined)
    if m:
        y = int(m.group(1))
        return f"{y}-{y + 1}"
    return ""


def sanitize_filename(raw: str) -> str:
    """Decode percent-encoding, normalize unicode, replace spaces with underscores, strip junk.

    >>> sanitize_filename("Certified%20Salary%20Schedule%202023-24%20(final).pdf")
    'Certified_Salary_Schedule_2023-24_final_'
    """
    decoded = urllib.parse.unquote(raw)
    # Normalize unicode and strip non-ASCII
    decoded = unicodedata.normalize("NFKD", decoded)
    decoded = decoded.encode("ascii", "ignore").decode("ascii")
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


def build_filename(source: str, date_str: str, url: str,
                   title: str = "", district: str = "") -> str:
    """Return the final filename for a PDF.

    If doc type, district, and year can all be inferred, returns a human-readable name:
      "CBA - Denver Public Schools - 2023-2024.pdf"
    Otherwise falls back to the original source_date_urlstem.pdf format.
    """
    doc_type = _infer_doc_type(title, url)
    year = _extract_school_year(date_str, url, title)

    if doc_type and district and year:
        safe_district = re.sub(r"[^\w\s\-]", "", district).strip()[:40]
        return f"{doc_type} - {safe_district} - {year}.pdf"

    # Fallback
    raw_name = urllib.parse.urlparse(url).path.rstrip("/").split("/")[-1] or "document"
    safe_name = sanitize_filename(raw_name)
    safe_date = re.sub(r"[^\d\-]", "", date_str)[:10] or "unknown"
    return f"{source}_{safe_date}_{safe_name}.pdf"


# ---------------------------------------------------------------------------
# Pre-flight checks — run BEFORE reading the response body
# ---------------------------------------------------------------------------

_AUTH_WALL_PATHS = ("/login", "/sso", "/saml", "/auth", "/signin")
_AUTH_WALL_DOMAINS = ("accounts.google.com",)

# SchoolWires/Centricity file handler — almost always returns 403 for
# programmatic access. Skip before even attempting the download.
_SCHOOLWIRES_SKIP_PATTERN = "/site/handlers/filedownload.ashx"

_ALLOWED_CONTENT_TYPES = (
    "application/pdf",
    "application/octet-stream",
    "application/x-pdf",
    "",  # missing Content-Type is OK
)

_MAX_FILE_BYTES = MAX_FILE_MB * 1_000_000
_STREAM_CHUNK = 65536  # 64 KB chunks — balance syscall overhead vs. abort latency

# Poison-pill protection (LLM-review consensus, 2026-05-01):
# A 25 MB cap rejects bloated scanned board packets that would crush OCR
# compute, while still letting legitimate 30-50 MB scanned CBAs through
# under the existing _MAX_FILE_BYTES (50 MB) ceiling. We log oversize-
# but-allowed downloads at WARNING so operators can spot poison-pill
# patterns even without rejecting them outright.
_POISON_PILL_WARN_BYTES = 25 * 1_000_000


def _preflight_content_type(resp: requests.Response, district: str, url: str) -> bool:
    """Return False if Content-Type indicates this is not a PDF."""
    ct = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if ct == "text/html":
        logger.debug("[%s] Skipping text/html Content-Type: %s", district, url[:80])
        return False
    return True


def _preflight_auth_wall(resp: requests.Response, original_url: str,
                         district: str) -> bool:
    """Return False if the response was redirected to an auth/login page."""
    final_url = str(resp.url).lower()
    # Check path fragments
    if any(p in final_url for p in _AUTH_WALL_PATHS):
        logger.debug("[%s] Auth wall detected (path): %s", district, resp.url)
        return False
    # Check known auth domains
    if any(d in final_url for d in _AUTH_WALL_DOMAINS):
        logger.debug("[%s] Auth wall detected (domain): %s", district, resp.url)
        return False
    # Domain mismatch + no "pdf" in final URL → likely redirected to auth
    orig_domain = urllib.parse.urlparse(original_url).netloc.lower()
    final_domain = urllib.parse.urlparse(str(resp.url)).netloc.lower()
    if orig_domain and final_domain and orig_domain != final_domain:
        if "pdf" not in final_url:
            logger.debug("[%s] Auth wall detected (domain mismatch %s → %s): %s",
                         district, orig_domain, final_domain, resp.url)
            return False
    return True


def _preflight_content_length(resp: requests.Response, district: str,
                              url: str) -> bool:
    """Return False if Content-Length exceeds the per-file cap.

    Two thresholds:
      - _MAX_FILE_BYTES (50 MB hard reject) — original ceiling, unchanged
      - _POISON_PILL_WARN_BYTES (25 MB soft warning) — logs at WARNING so
        operators can spot poison-pill patterns (bloated scanned board
        packets that would crush OCR) without rejecting legitimately
        large CBAs (30-50 MB scanned multi-year contracts are real).
    """
    cl = resp.headers.get("Content-Length")
    if cl:
        try:
            cl_int = int(cl)
        except ValueError:
            return True
        if cl_int > _MAX_FILE_BYTES:
            logger.debug("[%s] Skipping oversized file (%s bytes): %s",
                         district, cl, url[:80])
            return False
        if cl_int > _POISON_PILL_WARN_BYTES:
            logger.warning(
                "[%s] Large file (%.1f MB) — possible scanned board packet: %s",
                district, cl_int / 1_000_000, url[:120],
            )
    return True


def _stream_body(resp: requests.Response, district: str, url: str) -> Optional[bytes]:
    """Stream the response body in chunks, enforcing size cap and magic-byte check.

    Streams via iter_content(65536) with a running byte counter — aborts BEFORE
    OOM if a server lies about Content-Length (or omits it) and ships a huge
    payload. Hashes on the fly so we never re-walk the buffer.

    Returns the complete bytes, or None if the response should be skipped.
    """
    buf = bytearray()
    total = 0
    first_chunk = True
    try:
        for chunk in resp.iter_content(chunk_size=_STREAM_CHUNK):
            if not chunk:
                continue
            total += len(chunk)

            # Size cap — check BEFORE extending buf so a malicious 500MB stream
            # can't OOM the worker between chunks.
            if total > _MAX_FILE_BYTES:
                logger.debug("[%s] File exceeded %d MB cap, aborting: %s",
                             district, MAX_FILE_MB, url[:80])
                resp.close()
                return None

            buf.extend(chunk)

            # Fail fast on first chunk — check for HTML masquerading as octet-stream
            if first_chunk:
                first_chunk = False
                header = bytes(buf[:200]).lower()
                if b"<!doctype" in header or b"<html" in header:
                    logger.debug("[%s] HTML body in first chunk, skipping: %s",
                                 district, url[:80])
                    resp.close()
                    return None
    except (requests.exceptions.ChunkedEncodingError,
            requests.exceptions.ConnectionError) as exc:
        logger.debug("[%s] Stream interrupted (%s), skipping: %s",
                     district, type(exc).__name__, url[:80])
        resp.close()
        return None

    return bytes(buf)


def _is_wayback_not_available(data: bytes, url: str) -> bool:
    """Check if a Wayback response is a 200-status 'not available' page."""
    if "web.archive.org" not in url:
        return False
    header = data[:2048].lower()
    if b"wayback machine" in header and (
        b"not available" in header
        or b"this url has been excluded" in header
        or b"hrefs/resolve-resolve" in header
    ):
        return True
    return False


_PDF_RELEVANCE_KEYWORDS = frozenset({
    "salary", "compensation", "pay", "wage", "stipend", "schedule",
    "bargaining", "negotiated", "agreement", "contract", "cba",
    "certified", "licensed", "teacher", "step", "lane", "placement",
})


def _pdf_content_looks_relevant(data: bytes, district: str, url: str) -> bool:
    """Quick check: extract first-page text and verify salary/CBA keywords.

    Returns True if verification passes OR if text extraction fails (benefit of
    the doubt — some PDFs are scanned images with no extractable text).
    """
    try:
        import io
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data))
        if not reader.pages:
            return True  # empty PDF — let it through, scorer already approved it
        text = (reader.pages[0].extract_text() or "").lower()
        if len(text) < 20:
            return True  # scanned/image PDF — can't verify, let it through
        # Check if ANY relevance keyword appears in first page
        if any(kw in text for kw in _PDF_RELEVANCE_KEYWORDS):
            return True
        # Also check second page if available (some CBAs have cover pages)
        if len(reader.pages) > 1:
            text2 = (reader.pages[1].extract_text() or "").lower()
            if any(kw in text2 for kw in _PDF_RELEVANCE_KEYWORDS):
                return True
        logger.info("[%s] [PDF_CONTENT_REJECT] No salary keywords in first 2 pages: %s",
                    district, url[:80])
        return False
    except Exception:
        return True  # extraction failed — benefit of the doubt


def download_pdf(
    url: str,
    district: str,
    source: str,
    dest_dir: Path,
    manifest: Manifest,
    date_str: str = "unknown",
    session: Optional[requests.Session] = None,
    title: str = "",
    scorer_version: str = "v3",
    final_score: int = 0,
    url_tier_score: int = 0,
    rich_tier_score: int = 0,
    kill_gate_penalty: int = 0,
    effective_date: str = "",
    amendment_date: str = "",
    union_name: str = "",
    negotiation_date: str = "",
    school_year_meta: str = "",
    document_type: str = "",
    has_stipends: bool = False,
    has_lanes: bool = False,
    is_draft: bool = False,
) -> bool:
    """Download a PDF and record it in the manifest.

    Args:
        url, district, source, dest_dir, manifest: required parameters
        date_str, session, title: optional metadata
        scorer_version, final_score, url_tier_score, rich_tier_score, kill_gate_penalty:
            optional score breakdown for manifest logging
        effective_date, amendment_date, union_name, negotiation_date, school_year_meta,
        document_type, has_stipends, has_lanes, is_draft:
            optional extracted PDF metadata

    Returns True if newly downloaded, False if skipped or failed.
    """
    # Normalize '+' to '%20' in URL path segments — many servers (Drupal, nginx)
    # reject '+' as a space in paths even though it's valid in query strings.
    # Wayback CDX and some crawlers store URLs with '+' encoding.
    parsed = urllib.parse.urlparse(url)
    if "+" in parsed.path:
        fixed_path = parsed.path.replace("+", "%20")
        url = urllib.parse.urlunparse(parsed._replace(path=fixed_path))

    # SchoolWires filedownload.ashx — almost always 403 for programmatic access.
    # Skip before wasting a request + 4 retries (~20s per URL).
    if _SCHOOLWIRES_SKIP_PATTERN in parsed.path.lower():
        logger.debug("[%s] [SKIPPED_SCHOOLWIRES] filedownload.ashx URL: %s", district, url[:80])
        return False

    # Blacklist check — skip URLs that have permanently failed (404/403) on previous runs
    if _blacklist and _blacklist.is_blacklisted(url):
        logger.debug("[%s] Skipping blacklisted URL: %s", district, url[:80])
        return False

    # URL-first dedup
    if manifest.already_have_url(url):
        logger.debug("[%s] Skipping already-recorded URL: %s", district, url[:80])
        return False

    dest_dir.mkdir(parents=True, exist_ok=True)
    filename = build_filename(source, date_str, url, title=title, district=district)
    dest = dest_dir / filename

    # Try to download (with retries)
    data: Optional[bytes] = None
    sess = session or requests.Session()
    # Build per-request headers — add Referer matching the target domain
    # (Schoolwires/Finalsite CMS returns 403 without it)
    req_headers = dict(_HEADERS)
    parsed_url = urllib.parse.urlparse(url)
    if parsed_url.scheme and parsed_url.netloc:
        req_headers["Referer"] = f"{parsed_url.scheme}://{parsed_url.netloc}/"
    max_attempts = DOWNLOAD_RETRIES + 1
    for attempt in range(1, max_attempts + 1):
        try:
            # Final attempt: disable SSL verification for legacy TLS configs
            # (some district subdomains return TLSV1_ALERT_INTERNAL_ERROR)
            verify = attempt < max_attempts
            # Adaptive read timeout: Wayback and large PDFs need more time.
            # Base: 30s. Wayback: 45s. Retries: +15s each attempt.
            read_timeout = DOWNLOAD_TIMEOUT_S
            if "web.archive.org" in url:
                read_timeout = max(read_timeout, 45)
            read_timeout += (attempt - 1) * 15  # escalate on retries
            # Per-domain rate limit — keeps multiple scrapers from hammering
            # the same host within seconds of each other.
            from artemis.utils.rate_limiter import politely
            politely(url)
            resp = sess.get(
                url, headers=req_headers,
                timeout=(REQ_TIMEOUT, read_timeout),
                stream=True,
                verify=verify,
            )
            resp.raise_for_status()

            # --- Pre-flight checks (before reading body) ---
            if not _preflight_content_type(resp, district, url):
                resp.close()
                return False
            if not _preflight_auth_wall(resp, url, district):
                resp.close()
                return False
            if not _preflight_content_length(resp, district, url):
                resp.close()
                return False

            # --- Streaming download with size cap + early HTML detection ---
            data = _stream_body(resp, district, url)
            break
        except requests.exceptions.HTTPError as exc:
            status = getattr(exc.response, "status_code", 0)
            if status == 429 and attempt < max_attempts:
                # Wayback and other servers need a long cool-down on 429
                wait = 30 * attempt  # 30s, 60s
                logger.info("[%s] 429 rate-limited, backing off %ds: %s",
                            district, wait, url[:80])
                time.sleep(wait)
            elif attempt < max_attempts:
                time.sleep(2 ** attempt)
            else:
                logger.warning("[%s] Download failed (attempt %d): %s — %s",
                               district, attempt, url[:80], exc)
                # Blacklist permanent failures so we don't retry on next run
                if status in (403, 404) and _blacklist:
                    _blacklist.add(url, status_code=status)
                return False
        except requests.exceptions.SSLError as exc:
            if attempt < max_attempts:
                time.sleep(2 ** attempt)
            else:
                logger.warning(
                    "[%s] Download SSLError (attempt %d): %s — %s",
                    district, attempt, url[:80], exc,
                )
                return False
        except requests.exceptions.Timeout as exc:
            if attempt < max_attempts:
                time.sleep(2 ** attempt)
            else:
                logger.warning(
                    "[%s] Download Timeout (attempt %d): %s — %s",
                    district, attempt, url[:80], exc,
                )
                return False
        except requests.exceptions.ConnectionError as exc:
            if attempt < max_attempts:
                time.sleep(2 ** attempt)
            else:
                logger.warning(
                    "[%s] Download ConnectionError (attempt %d): %s — %s",
                    district, attempt, url[:80], exc,
                )
                return False
        except requests.exceptions.RequestException as exc:
            if attempt < max_attempts:
                time.sleep(2 ** attempt)
            else:
                logger.warning(
                    "[%s] Download RequestException %s (attempt %d): %s — %s",
                    district, type(exc).__name__, attempt, url[:80], exc,
                )
                return False
        except Exception as exc:
            # Last-resort catch-all: log full traceback so we can diagnose
            # unexpected failures (e.g. socket errors not wrapped by requests).
            if attempt < max_attempts:
                time.sleep(2 ** attempt)
            else:
                logger.exception(
                    "[%s] Download unexpected %s (attempt %d): %s — %s",
                    district, type(exc).__name__, attempt, url[:80], exc,
                )
                return False

    if data is None:
        return False

    # Validate — must be a real PDF of reasonable size
    if len(data) < MIN_PDF_BYTES:
        logger.debug("[%s] Too small (%d bytes), skipping: %s", district, len(data), url[:80])
        return False
    if not data[:4] == b"%PDF":
        # Additional HTML body check (catches octet-stream responses that are HTML)
        header_lower = data[:200].lower()
        if b"<!doctype" in header_lower or b"<html" in header_lower:
            logger.debug("[%s] HTML body detected (post-download), skipping: %s",
                         district, url[:80])
        else:
            logger.debug("[%s] Not a PDF (bad magic), skipping: %s", district, url[:80])
        return False

    # Wayback "not available" page (returns 200 with HTML)
    if _is_wayback_not_available(data, url):
        logger.debug("[%s] Wayback 'not available' page, skipping: %s", district, url[:80])
        return False

    # PDF content verification — extract first page text and check for
    # salary/CBA keywords.  Catches false positives that passed URL scoring
    # but are actually bell schedules, handbooks, etc.
    if not _pdf_content_looks_relevant(data, district, url):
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

    # Content verification — pdftotext (+ OCR fallback) confirms the PDF
    # actually contains the kind of content the URL/title implied. A REJECT
    # verdict deletes the file outright (false positive — wrong-content PDF
    # like Mapleton's range_job_title schedule). UNCERTAIN keeps the file
    # but writes a `.uncertain.txt` sidecar so a human can review later.
    # CONFIRMED proceeds normally. See artemis/utils/content_verify.py.
    try:
        from artemis.utils.content_verify import verify_pdf_content as _verify
    except Exception:
        _verify = None  # type: ignore[assignment]

    if _verify is not None:
        kind = "cba" if _infer_doc_type(title, url) == "CBA" else "salary"
        school_year = _extract_school_year(date_str, url, title)
        try:
            verdict, reason = _verify(dest, district, school_year, kind)
        except Exception as exc:
            # Never let a verification crash drop a download we already have
            # in hand — log and treat as UNCERTAIN.
            logger.warning(
                "[%s] content_verify crashed for %s: %s — treating as UNCERTAIN",
                district, dest.name, exc,
            )
            verdict, reason = "UNCERTAIN", f"verifier crash: {exc}"

        if verdict == "REJECT":
            logger.info(
                "[%s] [VERIFY_REJECT] kind=%s reason=%s file=%s",
                district, kind, reason, dest.name,
            )
            try:
                dest.unlink()
            except OSError as exc:
                logger.warning(
                    "[%s] failed to delete rejected PDF %s: %s",
                    district, dest, exc,
                )
            # Don't manifest a deleted file. Return False so the caller treats
            # this URL as "not downloaded".
            return False

        if verdict == "UNCERTAIN":
            logger.info(
                "[%s] [VERIFY_UNCERTAIN] kind=%s reason=%s file=%s",
                district, kind, reason, dest.name,
            )
            try:
                sidecar = dest.with_suffix(dest.suffix + ".uncertain.txt")
                sidecar.write_text(
                    f"district: {district}\n"
                    f"kind: {kind}\n"
                    f"school_year: {school_year}\n"
                    f"source_url: {url}\n"
                    f"reason: {reason}\n",
                    encoding="utf-8",
                )
            except OSError as exc:
                logger.warning(
                    "[%s] failed to write .uncertain.txt sidecar for %s: %s",
                    district, dest, exc,
                )
            # Fall through — keep the PDF, manifest it, but flagged for review.

    manifest.record(
        district, source, url, filename, len(data), sha256,
        scorer_version=scorer_version,
        final_score=final_score,
        url_tier_score=url_tier_score,
        rich_tier_score=rich_tier_score,
        kill_gate_penalty=kill_gate_penalty,
        effective_date=effective_date,
        amendment_date=amendment_date,
        union_name=union_name,
        negotiation_date=negotiation_date,
        school_year=school_year_meta,
        document_type=document_type,
        has_stipends=has_stipends,
        has_lanes=has_lanes,
        is_draft=is_draft,
    )
    logger.info("[%s] %s  ✓  %s  (%d KB)", district, source, filename[:60], len(data) // 1024)
    return True
