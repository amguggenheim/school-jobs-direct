"""OneBoard - FastAPI web application for K-12 school district job board."""
from __future__ import annotations

import collections
import hashlib
import json
import logging
import os
import sys
import time as _time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, List, Optional
from urllib.parse import quote

# Ensure project root is on sys.path so we can import sibling packages.
_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from fastapi import BackgroundTasks, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, validator
from starlette.concurrency import run_in_threadpool

from storage.postgres_db import PostgresDB, _generate_job_id, _parse_lane
from storage.models import JobListing
from utils.sender import send_email as _brevo_send
from utils.salary_utils import apply_experience_to_step as _apply_experience_to_step, lane_sort_key as _lane_sort_key, parse_filename_hint as _parse_filename_hint

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("school_jobs_direct")

# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
DATABASE_URL = os.environ.get("DATABASE_URL", "")
db = PostgresDB(DATABASE_URL)

# ---------------------------------------------------------------------------
# Scrape Orchestration & Email Services
# ---------------------------------------------------------------------------
from web.services.scrape_orchestrator import ScrapeOrchestrator, ScrapeResult
from web.services.email_service import EmailService
from web.services.job_ranking import rank_jobs
from web.services.salary_validator import SALARY_MIN, SALARY_MAX

_scrape_orchestrator = ScrapeOrchestrator(db, Path(_PROJECT_ROOT))
_email_service = EmailService()

# ---------------------------------------------------------------------------
# Salary wizard — persistent PDF storage (served back for audit page-linking)
# ---------------------------------------------------------------------------
_WIZARD_PDF_DIR = Path(_PROJECT_ROOT) / "data" / "wizard_pdfs"
_WIZARD_PDF_DIR.mkdir(parents=True, exist_ok=True)
_CURRENT_SCHOOL_YEAR = "2025-2026"  # year shown in the salary calculator


# Performance-based districts (e.g. Falcon D49) use non-standard education lane names.
# This map converts any standard lane selector to the nearest performance lane name.
_PERF_LANE_MAP: dict[str, str] = {
    "BA": "Non-Masters", "BA+12": "Non-Masters", "BA+15": "Non-Masters",
    "BA+20": "Non-Masters", "BA+24": "Non-Masters", "BA+30": "Non-Masters",
    "BA+40": "Non-Masters", "BA+45": "Non-Masters",
    "MA": "Masters", "MA+12": "Masters", "MA+15": "Masters",
    "MA+18": "Masters", "MA+24": "Masters", "MA+30": "Masters",
    "MA+36": "Masters", "MA+45": "Masters", "MA+48": "Masters",
    "MA+50": "Masters", "MA+54": "Masters", "MA+60": "Masters",
    "MA+75": "Masters", "MA+90": "Masters", "PhD": "Masters",
}


# Known alternate/legal names that Gemini may extract → canonical district names.
# Add entries here whenever a PDF uses a name that doesn't substring-match the DB name.
_SALARY_NAME_ALIASES: dict[str, str] = {
    # DPS official legal name on CBAs
    "school district no. 1 in the city and county of denver, state of colorado": "Denver Public Schools",
    "school district no. 1, city and county of denver": "Denver Public Schools",
    "denver public schools district no. 1": "Denver Public Schools",
    # St Vrain — Gemini returns all-caps; filename sometimes missing dash separator
    "st vrain valley schools": "St Vrain Valley Schools",
    "st. vrain valley schools": "St Vrain Valley Schools",
    "saint vrain valley schools": "St Vrain Valley Schools",
}

# Lane name aliases: maps common PDF variants → canonical lane names.
# Keys are lowercase/stripped. Spacing/no-plus variants (e.g. "ba30", "ba + 30")
# are normalised to their canonical form (e.g. "BA+30"). Truly unrecognised
# strings pass through unchanged so the human cleaner can decide.
_LANE_ALIASES: dict[str, str] = {
    # BA variants
    "b": "BA", "ba/bs": "BA", "bs": "BA", "bach": "BA",
    "bachelor": "BA", "bachelors": "BA", "bachelor's": "BA",
    "bachelor of arts": "BA", "bachelor of science": "BA",
    "ba+0": "BA", "bs+0": "BA",
    # BA+N variants (spacing / no-plus forms)
    "ba12": "BA+12", "bs+12": "BA+12", "ba + 12": "BA+12",
    "ba15": "BA+15", "bs+15": "BA+15", "ba + 15": "BA+15",
    "ba18": "BA+18", "bs+18": "BA+18", "ba + 18": "BA+18",
    "ba24": "BA+24", "bs+24": "BA+24", "ba + 24": "BA+24",
    "ba27": "BA+27", "bs+27": "BA+27", "ba + 27": "BA+27",
    "ba30": "BA+30", "bs+30": "BA+30", "ba + 30": "BA+30",
    "ba36": "BA+36", "bs+36": "BA+36", "ba + 36": "BA+36",
    "ba45": "BA+45", "bs+45": "BA+45", "ba + 45": "BA+45",
    "ba60": "BA+60", "bs+60": "BA+60", "ba + 60": "BA+60",
    "ba90": "BA+90", "bs+90": "BA+90", "ba + 90": "BA+90",
    # MA variants
    "m": "MA", "ma/ms": "MA", "ms": "MA",
    "med": "MA", "m.ed": "MA", "m.ed.": "MA",
    "mast": "MA", "masters": "MA", "master's": "MA",
    "master of arts": "MA", "master of science": "MA",
    "master of education": "MA",
    "ma+0": "MA", "ms+0": "MA",
    # MA+N variants (spacing / no-plus forms)
    "ma15": "MA+15", "ms+15": "MA+15", "ma + 15": "MA+15",
    "ma18": "MA+18", "ms+18": "MA+18", "ma + 18": "MA+18",
    "ma24": "MA+24", "ms+24": "MA+24", "ma + 24": "MA+24",
    "ma30": "MA+30", "ms+30": "MA+30", "ma + 30": "MA+30",
    "ma45": "MA+45", "ms+45": "MA+45", "ma + 45": "MA+45",
    "ma60": "MA+60", "ms+60": "MA+60", "ma + 60": "MA+60",
    "ma90": "MA+90", "ms+90": "MA+90", "ma + 90": "MA+90",
    # Doctoral variants
    "doc": "DOC", "doctorate": "DOC", "doctor": "DOC", "doctoral": "DOC",
    "ph.d.": "PhD", "ph.d": "PhD",
    "ed.d.": "EdD", "ed.d": "EdD",
    "ed.s.": "EdS", "ed.s": "EdS", "eds": "EdS",
    "specialist": "EdS", "education specialist": "EdS",
}


# =============================================================================
# ### UTILITY FUNCTIONS ###
# Lane normalization, district name matching, slug helpers, email builder,
# Pydantic request models, rate-limit helpers, misc pure functions.
# =============================================================================

def _normalize_lane_name(lane: str) -> str:
    """Map a raw PDF lane name to the closest canonical calculator lane.

    Handles text aliases ('Bachelors' → 'BA'), spacing variants ('BA + 30' →
    'BA+30'), and no-plus compact forms ('BA140' → 'BA+140', 'MA80' → 'MA+80').
    """
    key = lane.strip().lower()
    if key in _LANE_ALIASES:
        return _LANE_ALIASES[key]
    # Compact no-plus form: "BA140", "MA80", etc. → "BA+140", "MA+80"
    m = re.match(r'^(BA|BS|MA|MS|PhD|EdD|EdS|DOC)(\d+)$', lane.strip(), re.IGNORECASE)
    if m:
        base = m.group(1).upper()
        base = {"BS": "BA", "MS": "MA"}.get(base, base)
        return f"{base}+{m.group(2)}"
    return lane.strip()


def _normalize_district_name(district_name: str) -> str:
    """Match an extracted district name against the canonical districts table.

    Tries (in order):
      1. Hard-coded alias dict (_SALARY_NAME_ALIASES)
      2. Exact case-insensitive DB match
      3. Canonical name contains the extracted name (substring)
      4. Extracted name contains the canonical name (substring)
      5. Fuzzy difflib match against all district names (cutoff 0.6)

    Returns the canonical name if exactly one match is found, otherwise the
    original extracted name unchanged.
    """
    import difflib as _difflib

    if not district_name:
        return district_name
    name_lower = district_name.strip().lower()

    # 1. Alias lookup (for legal names that don't substring-match canonical names)
    if name_lower in _SALARY_NAME_ALIASES:
        return _SALARY_NAME_ALIASES[name_lower]

    try:
        with db._cursor() as cur:
            # 2. Exact case-insensitive
            cur.execute("SELECT name FROM districts WHERE LOWER(name) = %s", (name_lower,))
            row = cur.fetchone()
            if row:
                return row[0]
            # 3 & 4. Substring in either direction
            cur.execute(
                "SELECT name FROM districts WHERE LOWER(name) ILIKE %s OR %s ILIKE CONCAT('%%', LOWER(name), '%%')",
                (f"%{name_lower}%", name_lower),
            )
            rows = cur.fetchall()
            if len(rows) == 1:
                return rows[0][0]
            # 5. Fuzzy match — handles typos and near-misses like
            #    "St. Vrain Public Schools" → "St Vrain Valley Schools"
            cur.execute("SELECT name FROM districts")
            all_names = [r[0] for r in cur.fetchall()]
        matches = _difflib.get_close_matches(
            district_name.strip(), all_names, n=1, cutoff=0.6
        )
        if matches:
            logger.info(
                "District fuzzy match: %r → %r", district_name.strip(), matches[0]
            )
            return matches[0]
    except Exception as exc:
        # Falls back to the original name — log so we know matching is broken
        logger.warning("Fuzzy district name match failed for %r: %s", district_name, exc)
    return district_name


def _district_to_slug(name: str) -> str:
    """Convert a district name to a URL-safe slug."""
    slug = name.lower().strip()
    slug = re.sub(r"[^a-z0-9]+", "-", slug)
    return slug.strip("-")


def _slug_to_district(slug: str) -> Optional[str]:
    """Reverse a slug back to the canonical district name, or None if not found."""
    try:
        with db._cursor() as cur:
            cur.execute("SELECT DISTINCT district_name FROM salary_schedules")
            all_names = [r[0] for r in cur.fetchall()]
        for name in all_names:
            if _district_to_slug(name) == slug:
                return name
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# Last scrape result (in-memory, for admin audit dashboard)
# ---------------------------------------------------------------------------
_last_scrape_result: Optional[ScrapeResult] = None
_last_scrape_timestamp: Optional[str] = None


def _scrape_result_to_dict(result: ScrapeResult, timestamp: Optional[str] = None) -> dict:
    """Serialize a ScrapeResult to a JSON-safe dict."""
    return {
        "timestamp": timestamp,
        "total_new_jobs": result.total_new_jobs,
        "excluded_jobs": [list(x) for x in result.excluded_jobs],
        "missing_location_jobs": [list(x) for x in result.missing_location_jobs],
        "zero_job_districts": result.zero_job_districts,
        "district_job_counts": result.district_job_counts,
        "district_scrapers": result.district_scrapers,
        "stale_districts": [list(x) for x in result.stale_districts],
        "auto_disabled_districts": result.auto_disabled_districts,
        "url_updated_districts": [list(x) for x in result.url_updated_districts],
        "prev_counts": result.prev_counts,
        "district_errors": result.district_errors,
    }


def _dict_to_scrape_result(data: dict):
    """Reconstruct a ScrapeResult from a persisted dict."""
    result = ScrapeResult()
    result.total_new_jobs = data.get("total_new_jobs", 0)
    result.excluded_jobs = [tuple(x) for x in data.get("excluded_jobs", [])]
    result.missing_location_jobs = [tuple(x) for x in data.get("missing_location_jobs", [])]
    result.zero_job_districts = data.get("zero_job_districts", [])
    result.district_job_counts = data.get("district_job_counts", {})
    result.district_scrapers = data.get("district_scrapers", {})
    result.stale_districts = [tuple(x) for x in data.get("stale_districts", [])]
    result.auto_disabled_districts = data.get("auto_disabled_districts", [])
    result.url_updated_districts = [tuple(x) for x in data.get("url_updated_districts", [])]
    result.prev_counts = data.get("prev_counts", {})
    result.district_errors = data.get("district_errors", {})
    return result

# ---------------------------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------------------------
app = FastAPI(title="OneBoard", version="1.0.0")

app.add_middleware(GZipMiddleware, minimum_size=500)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://oneboardk12.com",
        "https://www.oneboardk12.com",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Rate limiter — tiered sliding-window counter per IP
# ---------------------------------------------------------------------------
_RATE_WINDOW = 60  # seconds

# Tiered rate limits: endpoint prefix -> (limit per window, descriptive tier name)
_RATE_LIMITS = {
    # Read-only endpoints (high traffic, safe to be generous)
    "read": {
        "limit": 60,
        "endpoints": ("/api/jobs", "/api/districts", "/api/stats", "/api/positions"),
    },
    # Write endpoints (user actions, moderate limits)
    "write": {
        "limit": 15,
        "endpoints": ("/api/subscribers", "/api/contact", "/api/districts/detect",
                     "/api/districts/request", "/api/unsubscribe"),
    },
    # Salary calculator endpoints (compute-heavy DB + occasional Gemini calls)
    "calc": {
        "limit": 30,
        "endpoints": (
            "/api/calculate-salary",
            "/api/calculate-lifetime-earnings",
            "/api/salary-roi",
            "/api/salary-compare",
        ),
    },
    # Sensitive endpoints (email sending, strict limits)
    "sensitive": {
        "limit": 5,
        "endpoints": ("/api/preview-alert", "/api/test-alert"),
    },
}

_rate_buckets: dict[str, dict[str, collections.deque]] = {}
_rate_request_count = 0  # used to trigger periodic cleanup sweeps


def _get_rate_limit_tier(path: str) -> tuple[int, str] | None:
    """Return (limit, tier_name) for a given path, or None if not rate-limited."""
    for tier_name, config in _RATE_LIMITS.items():
        if any(path.startswith(endpoint) for endpoint in config["endpoints"]):
            return (config["limit"], tier_name)
    return None


@app.middleware("http")
async def https_redirect(request: Request, call_next):
    """Redirect HTTP → HTTPS on Render (detected via X-Forwarded-Proto)."""
    proto = request.headers.get("x-forwarded-proto", "https")
    if proto == "http" and request.url.path != "/health":
        url = request.url.replace(scheme="https")
        return RedirectResponse(url=str(url), status_code=301)
    return await call_next(request)


@app.middleware("http")
async def log_pageviews(request: Request, call_next):
    """Log page views for analytics."""
    response = await call_next(request)

    # Only log successful HTML page loads (not API calls, static files, or errors)
    if (response.status_code == 200 and
        request.url.path in ["/", "/index.html"] and
        request.method == "GET"):
        try:
            # Use X-Forwarded-For (set by Render's proxy) for the real client IP
            forwarded_for = request.headers.get("x-forwarded-for", "")
            client_ip = forwarded_for.split(",")[0].strip() if forwarded_for else (
                request.client.host if request.client else "unknown"
            )
            ip_hash = hashlib.sha256(client_ip.encode()).hexdigest()[:16]
            user_agent = request.headers.get("user-agent", "")[:500]

            # Log asynchronously to avoid blocking
            await run_in_threadpool(db.log_pageview, request.url.path, ip_hash, user_agent)
        except Exception as e:
            logger.error(f"Failed to log pageview: {e}")

    return response


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """Add security headers and cache-control for static assets."""
    response = await call_next(request)
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    # Cache static assets (CSS, JS, images) for 1 day
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "public, max-age=86400"
    return response


@app.middleware("http")
async def rate_limit(request: Request, call_next):
    """Tiered rate limiter with separate limits for read/write/sensitive endpoints."""
    global _rate_request_count
    _rate_request_count += 1

    # Periodic cleanup every 500 requests — purge IPs whose buckets have all expired.
    # Prevents unbounded growth of _rate_buckets for IPs that never revisit.
    if _rate_request_count % 500 == 0:
        now_sweep = _time.monotonic()
        dead_ips = [
            ip for ip, tiers in _rate_buckets.items()
            if all(not dq or dq[-1] < now_sweep - _RATE_WINDOW for dq in tiers.values())
        ]
        for ip in dead_ips:
            del _rate_buckets[ip]

    path = request.url.path
    tier_info = _get_rate_limit_tier(path)

    if tier_info:
        limit, tier_name = tier_info
        ip = request.headers.get("x-forwarded-for", request.client.host or "unknown").split(",")[0].strip()
        now = _time.monotonic()

        # Initialize per-IP, per-tier buckets
        if ip not in _rate_buckets:
            _rate_buckets[ip] = {}
        if tier_name not in _rate_buckets[ip]:
            _rate_buckets[ip][tier_name] = collections.deque()

        bucket = _rate_buckets[ip][tier_name]

        # Expire old entries
        while bucket and bucket[0] < now - _RATE_WINDOW:
            bucket.popleft()

        if len(bucket) >= limit:
            logger.warning(f"Rate limit exceeded for IP {ip} on {tier_name} tier ({path})")
            return JSONResponse(
                {"detail": f"Too many requests. Please wait a minute and try again."},
                status_code=429,
            )
        bucket.append(now)

    return await call_next(request)


# ---------------------------------------------------------------------------
# Global exception handler
# ---------------------------------------------------------------------------
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error("Unhandled exception on %s: %s", request.url.path, exc, exc_info=True)
    return JSONResponse({"detail": "Internal server error."}, status_code=500)


# ---------------------------------------------------------------------------
# In-memory response cache (invalidated after each scrape)
# ---------------------------------------------------------------------------
_response_cache: dict[str, tuple[float, Any]] = {}
_CACHE_TTL = 300  # 5 minutes

def _cache_get(key: str):
    """Return cached value if still valid, else None."""
    entry = _response_cache.get(key)
    if entry and (_time.monotonic() - entry[0]) < _CACHE_TTL:
        return entry[1]
    return None

def _cache_set(key: str, value: Any) -> None:
    _response_cache[key] = (_time.monotonic(), value)

def _cache_clear() -> None:
    _response_cache.clear()


# Static files & templates
_WEB_DIR = Path(__file__).resolve().parent
app.mount("/static", StaticFiles(directory=str(_WEB_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(_WEB_DIR / "templates"))
templates.env.filters["salary"] = lambda v: f"${int(v):,}" if v else "—"
# Cache-busting: injected into all templates as {{ sv }}. Changes on every
# restart/deploy so browsers always fetch the latest JS/CSS.
templates.env.globals["sv"] = str(int(_time.time()))

# ---------------------------------------------------------------------------
# JSON serialization helper
# ---------------------------------------------------------------------------

import re

_JS_JUNK_RE = re.compile(r"'\);\s*document\.write\('", re.IGNORECASE)

# Small words that stay lowercase in title case (unless first/last word)
_TITLE_SMALL_WORDS = {
    "a", "an", "the", "and", "but", "or", "nor", "for", "in", "on",
    "at", "to", "of", "by", "as", "is", "if", "vs",
}


def _title_case(text: str) -> str:
    """Convert text to proper title case, keeping small words lowercase.

    Handles parenthetical text like ``(K-5)`` by preserving uppercase after
    an opening parenthesis, and strips the leading ``(`` when checking the
    small-words set so ``(the`` is still lowercased.
    """
    words = text.split()
    result = []
    for i, word in enumerate(words):
        # For small-word check, strip a leading paren
        check = word.lstrip("(").lower()
        if i == 0 or i == len(words) - 1 or check not in _TITLE_SMALL_WORDS:
            # If word starts with '(' keep the paren and capitalize the rest
            if word.startswith("("):
                inner = word[1:]
                # Keep fully-uppercase parenthetical tokens like K-5, II, etc.
                if inner.isupper() or re.match(r'^[A-Z0-9][-A-Z0-9]*\)?$', inner):
                    result.append(word.upper())
                else:
                    result.append("(" + inner.capitalize())
            else:
                result.append(word.capitalize())
        else:
            if word.startswith("("):
                result.append("(" + check)
            else:
                result.append(check)
    return " ".join(result)


def _clean_title(title: str) -> str:
    """Strip JavaScript document.write() artifacts and normalize casing."""
    if not title:
        return title
    cleaned = _JS_JUNK_RE.sub(" ", title)
    # Also strip HTML entity leftovers and control chars
    cleaned = cleaned.replace("\r", "").replace("\n", " ")
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    # Normalize ALL CAPS titles to title case
    if cleaned.isupper():
        cleaned = _title_case(cleaned)
    return cleaned

_DATE_FORMATS = [
    "%Y-%m-%d",             # 2026-01-15
    "%Y-%m-%dT%H:%M:%S",   # 2026-01-15T08:00:00
    "%m/%d/%Y",             # 01/15/2026
    "%m/%d/%y",             # 01/15/26
    "%B %d, %Y",            # January 15, 2026
    "%b %d, %Y",            # Jan 15, 2026
    "%B %d %Y",             # January 15 2026
    "%b %d %Y",             # Jan 15 2026
    "%d-%b-%Y",             # 15-Jan-2026
]


def _validate_date(date_str: str | None) -> str | None:
    """Return date_str if it's a plausible job posting date, else None.

    Rejects dates older than 1 year or in the future (> 7 days).
    """
    if not date_str:
        return None
    # Strip timezone suffixes, milliseconds, and extra whitespace
    cleaned = date_str.strip().split("+")[0].split("Z")[0].strip()
    cleaned = re.sub(r'\.\d+$', '', cleaned)
    dt = None
    # Try ISO format first
    try:
        dt = datetime.fromisoformat(cleaned)
    except (ValueError, TypeError):
        pass
    if dt is None:
        for fmt in _DATE_FORMATS:
            try:
                dt = datetime.strptime(cleaned, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return None
    now = datetime.now(timezone.utc)
    dt_aware = dt.replace(tzinfo=timezone.utc)
    # Reject dates older than 1 year
    if dt_aware < now - timedelta(days=365):
        return None
    # Reject dates more than 7 days in the future
    if dt_aware > now + timedelta(days=7):
        return None
    return date_str



def _build_email_html(
    title: str,
    intro: str,
    jobs: list,
    unsub_link: str,
    *,
    max_rows: int = 50,
) -> str:
    """Return a branded HTML email string with an optional job table."""
    from html import escape

    # Job table rows
    if jobs:
        displayed = jobs[:max_rows]
        rows_html = ""
        for idx, job in enumerate(displayed):
            bg = "#f9f9f9" if idx % 2 else "#ffffff"
            url = escape(job.get("url", "#"), quote=True)
            job_title = escape(job.get("title", "Untitled"))
            district = escape(job.get("district", ""))
            rows_html += (
                f'<tr style="background:{bg};">'
                f'<td style="padding:10px 14px;border-bottom:1px solid #eee;">'
                f'<a href="{url}" style="color:#1e3a5f;text-decoration:none;">{job_title}</a></td>'
                f'<td style="padding:10px 14px;border-bottom:1px solid #eee;color:#555;">'
                f"{district}</td></tr>"
            )
        truncated_note = ""
        if len(jobs) > max_rows:
            truncated_note = (
                f'<p style="font-size:13px;color:#888;margin:8px 0 0;">Showing {max_rows} of '
                f"{len(jobs)} matches.</p>"
            )
        table_html = (
            '<table width="100%" cellpadding="0" cellspacing="0" '
            'style="border-collapse:collapse;margin-top:10px;">'
            '<tr style="background:#f0f0f0;">'
            '<th style="padding:10px 14px;text-align:left;font-size:13px;'
            'color:#555;text-transform:uppercase;letter-spacing:0.5px;">Title</th>'
            '<th style="padding:10px 14px;text-align:left;font-size:13px;'
            'color:#555;text-transform:uppercase;letter-spacing:0.5px;">District</th>'
            f"</tr>{rows_html}</table>{truncated_note}"
        )
    else:
        table_html = (
            '<p style="color:#555;font-size:15px;">No matching jobs right now &mdash; '
            "we'll email you as soon as something comes up.</p>"
        )

    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1.0">'
        "</head><body style=\"margin:0;padding:0;background:#f4f4f4;"
        "font-family:Arial,Helvetica,sans-serif;\">"
        '<table width="100%" cellpadding="0" cellspacing="0" style="background:#f4f4f4;">'
        "<tr><td align=\"center\" style=\"padding:20px 10px;\">"
        # Container
        '<table width="600" cellpadding="0" cellspacing="0" '
        'style="max-width:600px;width:100%;background:#ffffff;border-radius:8px;'
        'overflow:hidden;box-shadow:0 2px 8px rgba(0,0,0,0.08);">'
        # Header bar with logo
        "<tr><td style=\"background:#1e3a5f;padding:20px 24px;text-align:center;\">"
        f'<img src="{BASE_URL}/static/logo.png" alt="OneBoard - K-12 Job Board" '
        'width="180" height="48" border="0" style="display:block;margin:0 auto;">'
        "</td></tr>"
        # Title + intro
        f"<tr><td style=\"padding:28px 24px 10px;\">"
        f'<h2 style="margin:0 0 10px;color:#1e3a5f;font-size:20px;">{escape(title)}</h2>'
        f'<p style="margin:0 0 16px;color:#555;font-size:15px;line-height:1.5;">'
        f"{intro}</p></td></tr>"
        # Job table
        f'<tr><td style="padding:0 24px 20px;">{table_html}</td></tr>'
        # CTA button
        '<tr><td align="center" style="padding:10px 24px 28px;">'
        f'<a href="{BASE_URL}" style="display:inline-block;background:#1e3a5f;color:#ffffff;'
        "padding:12px 28px;border-radius:6px;text-decoration:none;font-size:15px;"
        'font-weight:bold;">View all jobs &rarr;</a></td></tr>'
        # Footer
        '<tr><td style="padding:18px 24px;border-top:1px solid #eee;text-align:center;">'
        f'<span style="font-size:12px;color:#999;">'
        f'<a href="{unsub_link}" style="color:#999;text-decoration:underline;">Unsubscribe</a>'
        f" &middot; OneBoard</span>"
        f'<br><span style="font-size:9px;color:#f4f4f4;">{_EMAIL_PHYSICAL_ADDRESS}</span>'
        f"</td></tr>"
        "</table></td></tr></table></body></html>"
    )


def _serialize_row(row: dict) -> dict:
    """Convert datetime objects to ISO strings for JSON serialization."""
    out = {}
    for k, v in row.items():
        if isinstance(v, datetime):
            out[k] = v.isoformat()
        elif k == "title" and isinstance(v, str):
            out[k] = _clean_title(v)
        elif k == "location" and isinstance(v, str) and v.isupper() and len(v) > 2:
            out[k] = _title_case(v)
        elif k == "posted_date":
            out[k] = _validate_date(v) if isinstance(v, str) else v
        else:
            out[k] = v
    return out

def _serialize_rows(rows: list[dict]) -> list[dict]:
    return [_serialize_row(r) for r in rows]

# ---------------------------------------------------------------------------
# Pydantic request/response models
# ---------------------------------------------------------------------------

def _sanitize_email(v: str) -> str:
    """Strip newlines and whitespace from email to prevent header injection."""
    return v.replace("\r", "").replace("\n", "").strip()


class SubscriberCreate(BaseModel):
    email: str
    districts: List[str] = []
    categories: List[str] = []
    keywords: List[str] = []
    exclusions: List[str] = []
    positions: List[str] = []
    frequency: str = "daily"

    @validator("email")
    def validate_email(cls, v):
        v = _sanitize_email(v)
        if not v or "@" not in v or len(v) > 254:
            raise ValueError("Invalid email address")
        return v

    @validator("frequency")
    def validate_frequency(cls, v):
        if v not in ("daily", "weekly"):
            raise ValueError("Frequency must be daily or weekly")
        return v

    @validator("districts", "categories", "keywords", "exclusions", "positions")
    def limit_list_size(cls, v):
        if len(v) > 200:
            raise ValueError("Too many items")
        return v


class ContactMessage(BaseModel):
    email: str = ""
    message: str

    @validator("email")
    def validate_email(cls, v):
        if v:
            v = _sanitize_email(v)
            if "@" not in v or len(v) > 254:
                raise ValueError("Invalid email address")
        return v

    @validator("message")
    def limit_message(cls, v):
        if len(v) > 5000:
            raise ValueError("Message too long (max 5000 characters)")
        return v


class DistrictDetectRequest(BaseModel):
    url: str

    @validator("url")
    def validate_url(cls, v):
        if len(v) > 2000:
            raise ValueError("URL too long")
        return v


class DistrictRequestBody(BaseModel):
    url: str
    name: str = ""
    detected_platform: str = ""
    region: str = ""

    @validator("url")
    def validate_url(cls, v):
        if len(v) > 2000:
            raise ValueError("URL too long")
        return v


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

BASE_URL = os.environ.get("BASE_URL", "https://oneboardk12.com")
# Physical mailing address shown in email footers (CAN-SPAM requirement).
# Set EMAIL_PHYSICAL_ADDRESS in your environment to override.
_EMAIL_PHYSICAL_ADDRESS = os.environ.get("EMAIL_PHYSICAL_ADDRESS", "OneBoard, Denver, CO")


# =============================================================================
# ### PUBLIC ROUTES ###
# /  /health  /robots.txt  /sitemap.xml  /salary-calculator  /ethics  /privacy
# =============================================================================

@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def index(request: Request):
    """Serve the single-page frontend."""
    return templates.TemplateResponse("index.html", {"request": request, "base_url": BASE_URL})


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return FileResponse(str(_WEB_DIR / "static" / "favicon.ico"), media_type="image/x-icon")


@app.get("/health")
async def health_check():
    """Health check endpoint for Render probes."""
    try:
        with db._cursor() as cur:
            cur.execute("SELECT 1")
        return {"status": "ok"}
    except Exception:
        return JSONResponse({"status": "error"}, status_code=503)


@app.get("/robots.txt", response_class=PlainTextResponse)
async def robots_txt():
    """Serve robots.txt for search engine crawlers."""
    return (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /admin\n"
        f"Sitemap: {BASE_URL}/sitemap.xml\n"
    )


@app.get("/sitemap.xml")
async def sitemap_xml():
    """Serve an XML sitemap including per-district salary ghost pages."""
    last_scrape = db.get_last_scrape_time()
    lastmod = last_scrape.strftime("%Y-%m-%d") if last_scrape else datetime.now(timezone.utc).strftime("%Y-%m-%d")

    try:
        with db._cursor() as cur:
            cur.execute("SELECT DISTINCT district_name FROM salary_schedules")
            salary_districts = sorted(r[0] for r in cur.fetchall())
    except Exception:
        salary_districts = []

    urls = [
        (f"{BASE_URL}/", lastmod, "daily", "1.0"),
        (f"{BASE_URL}/salary-calculator", lastmod, "weekly", "0.9"),
        (f"{BASE_URL}/ethics", lastmod, "monthly", "0.5"),
    ]
    for name in salary_districts:
        urls.append((f"{BASE_URL}/salary/{_district_to_slug(name)}", lastmod, "monthly", "0.8"))

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]
    for loc, lm, freq, pri in urls:
        lines.append(
            f"  <url>\n"
            f"    <loc>{loc}</loc>\n"
            f"    <lastmod>{lm}</lastmod>\n"
            f"    <changefreq>{freq}</changefreq>\n"
            f"    <priority>{pri}</priority>\n"
            f"  </url>"
        )
    lines.append("</urlset>")
    return Response(content="\n".join(lines), media_type="application/xml")


# =============================================================================
# ### JOB BOARD API ###
# /api/jobs  /api/districts  /api/positions  /api/subscribers  /api/contact
# /api/unsubscribe  /api/districts/detect  /api/districts/request
# =============================================================================

@app.get("/api/jobs")
async def get_jobs(
    request: Request,
    q: Optional[str] = Query(None, description="Search query (substring match on title)"),
    district: Optional[str] = Query(None, description="Filter by district name"),
    region: Optional[str] = Query(None, description="Filter by region"),
    category: Optional[str] = Query(None, description="Filter by category (comma-separated for multiple)"),
):
    """Return a JSON list of jobs with optional filtering (cached 5 min per query)."""
    cache_key = f"jobs:{request.url.query or ''}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return JSONResponse(content=cached)
    try:
        # Always load districts for region filter and city_state lookup
        all_districts = await run_in_threadpool(db.get_districts, active_only=True)
        city_state_map = {d["name"]: d.get("city_state", "") for d in all_districts}

        # If region filter is set, get districts in that region and filter
        region_districts = None
        if region:
            region_districts = [d["name"] for d in all_districts if d.get("region", "").lower() == region.lower()]

        # Support comma-separated categories for multi-select
        categories = [c.strip() for c in category.split(",") if c.strip()] if category else None
        jobs = await run_in_threadpool(db.get_all_jobs, district=district, search=q, categories=categories, region_districts=region_districts)

        # Enrich jobs with city_state from district lookup
        for job in jobs:
            job["city_state"] = city_state_map.get(job.get("district", ""), "")

        # Apply 70/30 ranking rule for front page (no filters)
        # When filters are present, skip ranking to show all relevant results
        is_front_page = not any([q, district, region, category])
        if is_front_page and jobs:
            jobs = rank_jobs(jobs, target_count=100)

    except Exception as exc:
        logger.error("Failed to fetch jobs: %s", exc)
        raise HTTPException(status_code=500, detail="Could not retrieve jobs.")

    result = _serialize_rows(jobs)
    _cache_set(cache_key, result)
    return JSONResponse(content=result)


@app.get("/api/districts")
async def get_districts():
    """Return all active districts (cached 5 min)."""
    cached = _cache_get("districts")
    if cached is not None:
        return JSONResponse(content=cached)
    try:
        districts = await run_in_threadpool(db.get_districts, active_only=True)
    except Exception as exc:
        logger.error("Failed to fetch districts: %s", exc)
        raise HTTPException(status_code=500, detail="Could not retrieve districts.")
    result = _serialize_rows(districts)
    _cache_set("districts", result)
    return JSONResponse(content=result)


@app.get("/api/salary-districts")
async def get_salary_districts():
    """Return districts that have salary schedule data, grouped by region. Public endpoint."""
    cached = _cache_get("salary_districts")
    if cached is not None:
        return JSONResponse(content=cached)
    try:
        with db._cursor() as cur:
            cur.execute("""
                SELECT DISTINCT ss.district_name, d.region
                FROM salary_schedules ss
                LEFT JOIN districts d ON d.name = ss.district_name
                ORDER BY d.region NULLS LAST, ss.district_name
            """)
            rows = cur.fetchall()
    except Exception as exc:
        logger.error("Failed to fetch salary districts: %s", exc)
        raise HTTPException(status_code=500, detail="Could not retrieve salary districts.")

    _SALARY_CALC_HIDDEN: set = set()  # add district names here to hide from public calc

    by_region: dict = {}
    for name, region in rows:
        if name in _SALARY_CALC_HIDDEN:
            continue
        r = region or "Other"
        by_region.setdefault(r, [])
        if name not in by_region[r]:
            by_region[r].append(name)

    result = [{"region": r, "districts": by_region[r]} for r in sorted(by_region)]
    _cache_set("salary_districts", result)
    return JSONResponse(content=result)


@app.get("/api/positions")
async def get_positions():
    """Return the structured position groupings for the subscription picker."""
    positions_path = Path(_PROJECT_ROOT) / "config" / "positions.json"
    try:
        with open(positions_path) as f:
            data = json.load(f)
        return JSONResponse(content=data)
    except Exception as exc:
        logger.error("Failed to load positions config: %s", exc)
        raise HTTPException(status_code=500, detail="Could not load positions.")


def _send_welcome_email(subscriber: dict) -> None:
    """Send a welcome email with current matching jobs to a new subscriber."""
    email_addr = subscriber.get("email", "")
    if not email_addr:
        logger.warning("Welcome email skipped: subscriber dict missing email field.")
        return

    try:
        matching_jobs = db.get_jobs_for_subscriber(subscriber)
        token = subscriber.get("unsubscribe_token", "")
        unsub_link = f"{BASE_URL}/api/unsubscribe?email={quote(email_addr)}&token={quote(token)}"

        frequency = subscriber.get("frequency", "daily")
        schedule_note = "every morning" if frequency == "daily" else "once a week"

        intro = (
            f"You're all set. Expect an email {schedule_note} with new job "
            "postings that match your preferences."
        )
        html_body = _build_email_html(
            title="Welcome to OneBoard!",
            intro=intro,
            jobs=matching_jobs,
            unsub_link=unsub_link,
        )

        subject = f"Welcome to OneBoard \u2014 {len(matching_jobs)} jobs match your alert"
        if _brevo_send(email_addr, subject, html_body):
            logger.info("Sent welcome email to %s (%d jobs).", email_addr, len(matching_jobs))
    except Exception as exc:
        logger.error("Failed to send welcome email to %s: %s", email_addr, exc)


@app.post("/api/subscribers")
async def create_subscriber(body: SubscriberCreate, background_tasks: BackgroundTasks):
    """Create a new email subscription and send a welcome email."""
    try:
        subscriber = await run_in_threadpool(
            db.add_subscriber,
            email=body.email,
            districts=body.districts,
            categories=body.categories,
            keywords=body.keywords,
            exclusions=body.exclusions,
            positions=body.positions,
            frequency=body.frequency,
        )
    except Exception as exc:
        logger.error("Failed to create subscriber: %s", exc)
        raise HTTPException(status_code=500, detail="Could not create subscription.")

    # Send welcome email with current matching jobs in the background
    background_tasks.add_task(_send_welcome_email, subscriber)

    return JSONResponse(
        content={"message": "Subscription created successfully."},
        status_code=201,
    )


@app.post("/api/preview-alert")
async def preview_alert(body: SubscriberCreate):
    """Return matched jobs for the given alert criteria without saving or emailing."""
    try:
        fake_subscriber = {
            "email": body.email or "preview@example.com",
            "districts": body.districts,
            "categories": body.categories,
            "keywords": body.keywords,
            "exclusions": body.exclusions,
            "positions": body.positions,
        }
        matching_jobs = await run_in_threadpool(db.get_jobs_for_subscriber, fake_subscriber)
        serialized = _serialize_rows(matching_jobs)
        results = [
            {
                "title": j.get("title", "Untitled"),
                "district": j.get("district", ""),
                "url": j.get("url", ""),
                "category": j.get("category", ""),
                "posted_date": j.get("posted_date", ""),
            }
            for j in serialized
        ]
        return JSONResponse(content={"jobs": results, "count": len(results)})
    except Exception as exc:
        logger.error("Preview alert failed: %s", exc)
        raise HTTPException(status_code=500, detail="Could not preview alert.")


@app.post("/api/test-alert")
async def test_alert(body: SubscriberCreate):
    """Match jobs and send a real test email to the provided address."""
    if not body.email:
        raise HTTPException(status_code=400, detail="Email address is required.")

    try:
        fake_subscriber = {
            "email": body.email,
            "districts": body.districts,
            "categories": body.categories,
            "keywords": body.keywords,
            "exclusions": body.exclusions,
            "positions": body.positions,
        }
        matching_jobs = await run_in_threadpool(db.get_jobs_for_subscriber, fake_subscriber)

        if not matching_jobs:
            return JSONResponse(content={"message": "No matching jobs found. No email sent.", "count": 0})

        html_body = _build_email_html(
            title="Test Alert",
            intro=f"This is a test email with {len(matching_jobs)} matching job(s).",
            jobs=matching_jobs,
            unsub_link="#",
        )

        subject = f"OneBoard - Test Alert ({len(matching_jobs)} jobs)"
        if not _brevo_send(body.email, subject, html_body):
            raise HTTPException(status_code=500, detail="Failed to send test email.")

        logger.info("Sent test alert email to %s (%d jobs).", body.email, len(matching_jobs))
        return JSONResponse(content={"message": f"Test email sent to {body.email} with {len(matching_jobs)} jobs.", "count": len(matching_jobs)})
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Test alert failed: %s", exc)
        raise HTTPException(status_code=500, detail="Could not send test alert.")


@app.get("/api/unsubscribe", response_class=HTMLResponse)
async def unsubscribe(
    email: str = Query(..., description="Subscriber email"),
    token: str = Query(..., description="Unsubscribe token"),
):
    """Deactivate a subscriber if email + token match. Returns simple HTML page."""
    try:
        success = await run_in_threadpool(db.deactivate_subscriber, email=email, token=token)
    except Exception as exc:
        logger.error("Unsubscribe error: %s", exc)
        return HTMLResponse(
            content="<html><body><h1>Error</h1><p>Something went wrong.</p></body></html>",
            status_code=500,
        )

    if success:
        return HTMLResponse(
            content=(
                "<html><body>"
                "<h1>Unsubscribed</h1>"
                "<p>You have been successfully unsubscribed from OneBoard notifications.</p>"
                "</body></html>"
            )
        )
    return HTMLResponse(
        content=(
            "<html><body>"
            "<h1>Not Found</h1>"
            "<p>Could not find a matching subscription. You may have already unsubscribed.</p>"
            "</body></html>"
        ),
        status_code=404,
    )


@app.post("/api/districts/detect")
async def detect_district_platform(body: DistrictDetectRequest):
    """Auto-detect the ATS platform from a given URL."""
    url_lower = body.url.lower()

    if "applitrack.com" in url_lower or "generalasp.com" in url_lower:
        platform = "applitrack"
    elif "redroverk12.com" in url_lower:
        platform = "redrover"
    elif "schoolspring.com" in url_lower:
        platform = "schoolspring"
    elif "myworkdayjobs.com" in url_lower or "workday" in url_lower:
        platform = "workday"
    elif "oraclecloud.com" in url_lower:
        platform = "oracle_hcm"
    elif "edjoin.org" in url_lower:
        platform = "edjoin"
    else:
        platform = "unknown"

    supported = platform != "unknown"
    return JSONResponse(content={"platform": platform, "supported": supported})


@app.post("/api/districts/request")
async def request_district(body: DistrictRequestBody):
    """Save a district addition request and notify admin via email."""
    # Detect platform if not provided
    platform = body.detected_platform
    if not platform:
        url_lower = body.url.lower()
        if "applitrack.com" in url_lower or "generalasp.com" in url_lower:
            platform = "applitrack"
        elif "redroverk12.com" in url_lower:
            platform = "redrover"
        elif "schoolspring.com" in url_lower:
            platform = "schoolspring"
        elif "myworkdayjobs.com" in url_lower or "workday" in url_lower:
            platform = "workday"
        elif "oraclecloud.com" in url_lower:
            platform = "oracle_hcm"
        elif "edjoin.org" in url_lower:
            platform = "edjoin"

    try:
        db.add_district_request(
            url=body.url,
            name=body.name,
            detected_platform=platform or "",
        )
    except Exception as exc:
        logger.error("Failed to save district request: %s", exc)
        raise HTTPException(status_code=500, detail="Could not save district request.")

    # Send admin notification email
    _send_district_request_email(
        name=body.name,
        url=body.url,
        region=body.region,
        platform=platform or "unknown",
    )

    return JSONResponse(
        content={"message": "District request submitted for review. We'll add it after verifying jobs import correctly."},
        status_code=201,
    )


@app.post("/api/contact")
async def submit_contact(body: ContactMessage):
    """Receive feedback/feature request and email it to admin."""
    if not body.message.strip():
        raise HTTPException(status_code=400, detail="Message is required.")

    admin_email = os.environ.get("ADMIN_EMAIL")
    from_label = body.email or "Anonymous"

    if not admin_email:
        # Still accept the message — just log it
        logger.info("Contact message from %s (ADMIN_EMAIL not set): %s", from_label, body.message)
        return JSONResponse(content={"message": "Thanks for your feedback!"}, status_code=201)

    from html import escape as _html_escape
    html_body = (
        f"<html><body>"
        f"<h2>OneBoard Feedback</h2>"
        f"<p><strong>From:</strong> {_html_escape(from_label)}</p>"
        f"<p><strong>Message:</strong></p>"
        f"<p style='white-space:pre-wrap;'>{_html_escape(body.message)}</p>"
        f"</body></html>"
    )

    subject = f"OneBoard Feedback{' from ' + body.email if body.email else ''}"
    _brevo_send(admin_email, subject, html_body)
    logger.info("Sent contact email from %s.", from_label)

    return JSONResponse(content={"message": "Thanks for your feedback!"}, status_code=201)


# =============================================================================
# ### SALARY CALCULATOR ###
# /api/salary-rules/{district}  /api/calculate-salary  /api/salary-roi
# /api/calculate-lifetime-earnings  /api/salary-compare
# Floor-match lane logic, step-band conversion, experience cap, stipends.
# =============================================================================

@app.get("/salary-calculator")
async def salary_calculator_page(request: Request):
    """Serve the salary calculator page."""
    return templates.TemplateResponse("salary_calculator.html", {"request": request})


@app.get("/ethics")
@app.get("/privacy")
async def ethics_page(request: Request):
    """Serve the data ethics and privacy page."""
    return templates.TemplateResponse("ethics.html", {"request": request})


@app.get("/salary/{district_slug}", response_class=HTMLResponse)
async def salary_district_page(request: Request, district_slug: str):
    """Ghost SEO page for a specific district — minimal CTA to the calculator."""
    district_name = await run_in_threadpool(_slug_to_district, district_slug)
    if not district_name:
        raise HTTPException(status_code=404, detail="District not found")
    return templates.TemplateResponse("salary_district.html", {
        "request": request,
        "district_name": district_name,
        "district_slug": district_slug,
        "base_url": BASE_URL,
    })


@app.get("/api/salary-rules/{district}")
async def get_salary_rules(district: str):
    """Get salary rules for a specific district."""
    try:
        with db._cursor() as cur:
            cur.execute(
                "SELECT max_entry_experience, lane_definitions, stipends, school_year FROM salary_rules WHERE district_name = %s",
                (district,)
            )
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="District not found")

            return {
                "max_entry_experience": row[0],
                "lane_definitions": row[1] or {},
                "stipends": row[2] or {},
                "school_year": row[3]
            }
    except Exception as e:
        logger.error(f"Failed to get salary rules: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/calculate-salary")
async def calculate_salary(body: dict):
    """Calculate salary based on user inputs."""
    from web.services.salary_validator import (
        validate_experience_years,
        validate_salary_calculation_result,
        SalaryValidationError
    )

    district = body.get("district")
    experience = int(body.get("experience", 0))
    lane = body.get("lane")
    credits = body.get("credits")  # exact graduate credits — enables floor-match when present
    if credits is not None:
        credits = int(credits)
    nbct = body.get("nbct", False)
    bilingual = body.get("bilingual", False)
    sped = body.get("sped", False)
    hard_to_fill = body.get("hard_to_fill", False)

    if not district or not lane:
        raise HTTPException(status_code=400, detail="District and lane are required")

    # Validate input experience before processing
    try:
        validate_experience_years(experience)
    except SalaryValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))

    try:
        # Get rules — always use the current school year for salary calculations
        with db._cursor() as cur:
            cur.execute(
                "SELECT max_entry_experience, stipends, school_year, extra_rules FROM salary_rules "
                "WHERE district_name = %s AND school_year = %s",
                (district, _CURRENT_SCHOOL_YEAR)
            )
            rules = cur.fetchone()
            if rules:
                max_exp, stipends_json, school_year, extra_rules_json = rules
                stipends = stipends_json or {}
                extra_rules = extra_rules_json or {}
            else:
                # No rules row — fall back to salary_schedules for school year
                cur.execute(
                    "SELECT school_year FROM salary_schedules WHERE district_name = %s "
                    "ORDER BY (school_year = %s) DESC, school_year DESC LIMIT 1",
                    (district, _CURRENT_SCHOOL_YEAR),
                )
                sched_row = cur.fetchone()
                if not sched_row:
                    raise HTTPException(status_code=404, detail="District salary data not found")
                school_year = sched_row[0]
                max_exp = None
                stipends = {}
                extra_rules = {}

            # Apply max experience rule — use hard-to-fill max if eligible
            htf_max = extra_rules.get("hard_to_fill_max_experience") if hard_to_fill else None
            if isinstance(htf_max, dict):
                htf_max = htf_max.get("v")
            effective_max = htf_max if (htf_max is not None and isinstance(htf_max, (int, float))) else max_exp
            credited_exp = min(experience, effective_max) if effective_max else experience
            years_credited = credited_exp  # save year-based cap before step conversion
            credited_exp = _apply_experience_to_step(credited_exp, extra_rules)

            # Floor-match lane: when the caller supplies exact graduate credits,
            # resolve to the highest lane whose threshold ≤ user's credits.
            # E.g. user has BA+22 → matches BA+18 if that's the highest ≤ 22 available.
            if credits is not None:
                base_deg, _ = _parse_lane(lane)
                matched_lane = db.resolve_floor_match_lane(district, school_year, base_deg, credits)
                if matched_lane:
                    lane = matched_lane

            # Get base salary with fallback for unavailable lanes
            # If PhD not available, try MA+90, then MA+60, etc.
            lane_fallbacks = {
                "PhD": ["EdD", "MA+90", "MA+60", "MA+45", "MA+30", "MA+15", "MA"],
                "EdD": ["PhD", "MA+90", "MA+60", "MA+45", "MA+30", "MA+15", "MA"],
                "MA+90": ["MA+60", "MA+45", "MA+30", "MA+15", "MA"],
                "MA+60": ["MA+45", "MA+30", "MA+15", "MA"],
                "MA+45": ["MA+30", "MA+15", "MA"],
                "MA+30": ["MA+15", "MA"],
                "MA+15": ["MA"],
                "BA+90": ["BA+60", "BA+45", "BA+30", "BA+15", "BA"],
                "BA+60": ["BA+45", "BA+30", "BA+15", "BA"],
                "BA+45": ["BA+30", "BA+15", "BA"],
                "BA+30": ["BA+15", "BA"],
                "BA+15": ["BA"],
            }

            attempted_lane = lane
            salary_row = None

            # Try requested lane first
            cur.execute(
                "SELECT salary_amount FROM salary_schedules WHERE district_name = %s AND school_year = %s AND experience_years = %s AND education_lane = %s",
                (district, school_year, credited_exp, lane)
            )
            salary_row = cur.fetchone()

            # If not found and fallbacks available, try fallback lanes
            if not salary_row and lane in lane_fallbacks:
                for fallback_lane in lane_fallbacks[lane]:
                    cur.execute(
                        "SELECT salary_amount FROM salary_schedules WHERE district_name = %s AND school_year = %s AND experience_years = %s AND education_lane = %s",
                        (district, school_year, credited_exp, fallback_lane)
                    )
                    salary_row = cur.fetchone()
                    if salary_row:
                        attempted_lane = fallback_lane
                        break

            # Performance-schedule districts (e.g. Falcon D49) use non-standard lane names
            if not salary_row:
                perf_lane = _PERF_LANE_MAP.get(lane)
                if perf_lane:
                    cur.execute(
                        "SELECT salary_amount FROM salary_schedules WHERE district_name = %s "
                        "AND school_year = %s AND experience_years = %s AND education_lane = %s",
                        (district, school_year, credited_exp, perf_lane),
                    )
                    salary_row = cur.fetchone()
                    if salary_row:
                        attempted_lane = perf_lane

            if not salary_row:
                raise HTTPException(status_code=404, detail="Salary data not available for this combination")

            base_salary = salary_row[0]
            total_salary = base_salary
            applied_stipends = []

            # Add qualifying stipends
            _STIPEND_LABELS = {
                "nbct": "NBCT Certification",
                "phd": "PhD/Doctoral Stipend",
                "doctorate": "Doctoral Stipend",
                "edd": "EdD Stipend",
                "bilingual": "Bilingual Stipend",
                "hard_to_fill": "Hard-to-Fill Stipend",
                "national_board": "National Board Stipend",
                "sped": "Special Education Stipend",
                "special_ed": "Special Education Stipend",
                "special_education": "Special Education Stipend",
            }
            if nbct and "nbct" in stipends:
                nbct_amount = int(stipends["nbct"])
                total_salary += nbct_amount
                applied_stipends.append({"name": "NBCT District Bonus", "amount": nbct_amount})
            if nbct and "nbct_pct" in stipends:
                pct = float(stipends["nbct_pct"])
                pct_amount = int(base_salary * pct / 100)
                total_salary += pct_amount
                applied_stipends.append({"name": f"NBCT District Bonus ({pct:.0f}% of base)", "amount": pct_amount})

            # PhD/doctoral stipend applies if the user is in the PhD lane
            if lane == "PhD" or attempted_lane == "PhD":
                for phd_key in ("phd", "doctorate", "edd"):
                    if phd_key in stipends:
                        phd_amount = int(stipends[phd_key])
                        total_salary += phd_amount
                        applied_stipends.append({
                            "name": _STIPEND_LABELS.get(phd_key, phd_key.upper()),
                            "amount": phd_amount,
                        })
                        break  # Only one PhD-type stipend

            # Bilingual stipend applies if user holds a bilingual/EL endorsement
            if bilingual and "bilingual" in stipends:
                bilingual_amount = int(stipends["bilingual"])
                total_salary += bilingual_amount
                applied_stipends.append({"name": "Bilingual Stipend", "amount": bilingual_amount})

            # SpEd flat stipend
            if sped:
                for sped_key in ("sped", "special_ed", "special_education"):
                    if sped_key in stipends:
                        sped_amount = int(stipends[sped_key])
                        total_salary += sped_amount
                        applied_stipends.append({"name": "Special Education Stipend", "amount": sped_amount})
                        break

            # SpEd percentage differential (e.g. 15% of base — stored as integer 15)
            if sped:
                for pct_key in ("sped_pct", "special_ed_pct"):
                    if pct_key in stipends:
                        pct = float(stipends[pct_key])
                        pct_amount = int(base_salary * pct / 100)
                        total_salary += pct_amount
                        applied_stipends.append({"name": f"SpEd Differential ({pct:.0f}% of base)", "amount": pct_amount})
                        break

            # Hard-to-fill stipend applies if user is licensed in a shortage subject
            if hard_to_fill and "hard_to_fill" in stipends:
                htf_amount = int(stipends["hard_to_fill"])
                total_salary += htf_amount
                applied_stipends.append({"name": "Hard-to-Fill Stipend", "amount": htf_amount})

            # Collect sign-on bonuses — displayed separately, never added to annual salary
            signon_bonuses = []
            # General hiring bonus applies to all incoming teachers unconditionally
            if "hiring_bonus" in stipends and int(stipends.get("hiring_bonus") or 0) > 0:
                signon_bonuses.append({"name": "New Teacher Hiring Bonus", "amount": int(stipends["hiring_bonus"])})
            _SIGNON_CHECKS = [
                (sped, ("sped_signon", "special_ed_signon"), "SpEd Sign-On Bonus"),
                (bilingual, ("bilingual_signon",), "Bilingual Sign-On Bonus"),
                (nbct, ("nbct_signon",), "NBCT Sign-On Bonus"),
                (hard_to_fill, ("hard_to_fill_signon", "htf_signon"), "Hard-to-Fill Sign-On Bonus"),
                (lane == "PhD" or attempted_lane == "PhD", ("phd_signon",), "PhD Sign-On Bonus"),
            ]
            for condition, keys, label in _SIGNON_CHECKS:
                if condition:
                    for k in keys:
                        if k in stipends:
                            signon_bonuses.append({"name": label, "amount": int(stipends[k])})
                            break

            # Build notes
            notes = ""
            if experience > years_credited:
                notes = f"Experience capped at {max_exp} years for new hires. Your {experience} years of experience will be credited as {years_credited} years."

            # Add note if lane was adjusted
            if attempted_lane != lane:
                lane_note = f" This district's highest education lane is {attempted_lane}."
                notes = notes + lane_note if notes else lane_note.strip()

            # Add CCSD hard-to-hire note
            if district == "Cherry Creek School District":
                ccsd_note = " If you are in a hard-to-hire position, you may be granted additional years of experience beyond the standard cap."
                notes = notes + ccsd_note if notes else ccsd_note.strip()

            result = {
                "district": district,
                "school_year": school_year,
                "base_salary": base_salary,
                "credited_experience": credited_exp,
                "lane": attempted_lane,
                "stipends": applied_stipends,
                "total_salary": total_salary,
                "signon_bonuses": signon_bonuses,
                "longevity_notes": extra_rules.get("longevity_notes") or "",
                "longevity_bonuses": extra_rules.get("longevity_bonuses") or [],
                "further_incentives_notes": extra_rules.get("further_incentives_notes") or "",
                "notes": notes
            }

            # Validate result before returning to user
            try:
                validate_salary_calculation_result(result)
            except SalaryValidationError as e:
                logger.error(f"Salary validation failed: {e}")
                raise HTTPException(
                    status_code=500,
                    detail=f"Data integrity error: {str(e)}"
                )

            return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to calculate salary: {e}")
        raise HTTPException(status_code=500, detail=str(e))


def get_roi_verdict(
    ba_json: dict,
    ma_json: dict,
    degree_cost: float,
    current_step: int,
    years_left: int,
    cola_rate: float = 0.025,
) -> dict:
    """Calculate degree ROI with compounding COLA and step progression.

    Args:
        ba_json:      {experience_years: salary_amount} for the current (BA) lane.
        ma_json:      {experience_years: salary_amount} for the target (MA) lane.
        degree_cost:  Total out-of-pocket cost of the degree.
        current_step: Teacher's current experience step (e.g. 5).
        years_left:   Years remaining until retirement.
        cola_rate:    Annual cost-of-living adjustment rate (default 2.5%).

    Returns a dict with:
        lifetime_gain     – (total MA earnings) - (total BA earnings) - degree_cost
        break_even_year   – formatted string, e.g. "6.2 years" or "Never"
        break_even_value  – raw float (None if never)
        verdict           – "YES" if lifetime_gain > 0 else "NO"
        total_ba          – projected BA earnings over the career (COLA-adjusted)
        total_ma          – projected MA earnings over the career (COLA-adjusted)
        cola_rate         – the rate used
    """

    def _lookup(schedule: dict, step: int) -> int:
        """Return salary for *step*, clamping to the schedule's max step."""
        if step in schedule:
            return schedule[step]
        max_step = max(schedule)
        if step >= max_step:
            return schedule[max_step]
        # Step is below the schedule minimum — use the lowest available step
        return schedule[min(schedule)]

    total_ba = 0.0
    total_ma = 0.0
    cumulative_gap = 0.0
    break_even_value: float | None = None

    for n in range(years_left):
        step = current_step + n
        cola_factor = (1 + cola_rate) ** n

        salary_ba = _lookup(ba_json, step) * cola_factor
        salary_ma = _lookup(ma_json, step) * cola_factor

        total_ba += salary_ba
        total_ma += salary_ma

        prev_gap = cumulative_gap
        cumulative_gap += salary_ma - salary_ba

        # Interpolate within the year where the gap crosses degree_cost
        if break_even_value is None and cumulative_gap >= degree_cost:
            year_diff = salary_ma - salary_ba
            if year_diff > 0:
                fraction = (degree_cost - prev_gap) / year_diff
                break_even_value = n + fraction
            else:
                break_even_value = float(n)

    lifetime_gain = total_ma - total_ba - degree_cost

    if break_even_value is not None:
        break_even_str = f"{break_even_value:.1f} years"
    else:
        break_even_str = "Never"

    return {
        "lifetime_gain": round(lifetime_gain),
        "break_even_year": break_even_str,
        "break_even_value": round(break_even_value, 2) if break_even_value is not None else None,
        "verdict": "YES" if lifetime_gain > 0 else "NO",
        "total_ba": round(total_ba),
        "total_ma": round(total_ma),
        "cola_rate": cola_rate,
    }


@app.post("/api/salary-roi")
async def salary_roi(body: dict):
    """Degree ROI with compounding COLA and step progression.

    Accepts:
        district      (str)   – canonical district name
        current_lane  (str)   – e.g. "BA"
        target_lane   (str)   – e.g. "MA"
        current_step  (int)   – current experience step
        years_left    (int)   – years remaining until retirement
        degree_cost   (float) – total out-of-pocket degree cost
        cola_rate     (float) – annual COLA rate, default 0.025
    """
    district = (body.get("district") or "").strip()
    current_lane = (body.get("current_lane") or "BA").strip()
    target_lane = (body.get("target_lane") or "MA").strip()
    current_step = int(body.get("current_step", 0))
    years_left = int(body.get("years_left", 20))
    degree_cost = float(body.get("degree_cost", 35000))
    cola_rate = float(body.get("cola_rate", 0.025))

    if not district:
        raise HTTPException(status_code=400, detail="district is required")
    if years_left < 1 or years_left > 50:
        raise HTTPException(status_code=400, detail="years_left must be 1–50")
    if cola_rate < 0 or cola_rate > 0.15:
        raise HTTPException(status_code=400, detail="cola_rate must be 0–15%")

    try:
        with db._cursor() as cur:
            # Prefer the current school year; fall back to the most recent available year.
            cur.execute(
                "SELECT school_year FROM salary_schedules WHERE district_name = %s "
                "ORDER BY (school_year = %s) DESC, school_year DESC LIMIT 1",
                (district, _CURRENT_SCHOOL_YEAR),
            )
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="District salary data not found")
            school_year = row[0]

            def _fetch_lane(lane: str) -> dict:
                cur.execute(
                    "SELECT experience_years, salary_amount FROM salary_schedules "
                    "WHERE district_name = %s AND school_year = %s AND education_lane = %s "
                    "ORDER BY experience_years",
                    (district, school_year, lane),
                )
                rows = cur.fetchall()
                return {r[0]: r[1] for r in rows}

            _lane_fallbacks = {
                "BA": [], "BA+15": ["BA"], "BA+30": ["BA+15", "BA"],
                "BA+45": ["BA+30", "BA+15", "BA"],
                "BA+60": ["BA+45", "BA+30", "BA+15", "BA"],
                "BA+90": ["BA+60", "BA+45", "BA+30", "BA+15", "BA"],
                "MA": [], "MA+15": ["MA"], "MA+30": ["MA+15", "MA"],
                "MA+45": ["MA+30", "MA+15", "MA"],
                "MA+60": ["MA+45", "MA+30", "MA+15", "MA"],
                "MA+90": ["MA+60", "MA+45", "MA+30", "MA+15", "MA"],
                "PhD": ["MA+90", "MA+60", "MA+45", "MA+30", "MA+15", "MA"],
                "EdD": ["MA+90", "MA+60", "MA+45", "MA+30", "MA+15", "MA"],
                "DOC": ["MA+90", "MA+60", "MA+45", "MA+30", "MA+15", "MA"],
            }

            ba_schedule = _fetch_lane(current_lane)
            # Fallback for current lane — e.g. district stores BA but user is at BA+15
            if not ba_schedule:
                for fb in _lane_fallbacks.get(current_lane, []):
                    ba_schedule = _fetch_lane(fb)
                    if ba_schedule:
                        current_lane = fb
                        break

            ma_schedule = _fetch_lane(target_lane)
            # Fallback for target lane
            if not ma_schedule:
                for fb in _lane_fallbacks.get(target_lane, []):
                    ma_schedule = _fetch_lane(fb)
                    if ma_schedule:
                        target_lane = fb
                        break

        if not ba_schedule:
            raise HTTPException(status_code=404, detail=f"No schedule found for lane {current_lane!r}")
        if not ma_schedule:
            raise HTTPException(status_code=404, detail=f"No schedule found for lane {target_lane!r} (or fallbacks)")

        result = get_roi_verdict(
            ba_json=ba_schedule,
            ma_json=ma_schedule,
            degree_cost=degree_cost,
            current_step=current_step,
            years_left=years_left,
            cola_rate=cola_rate,
        )
        result["district"] = district
        result["current_lane"] = current_lane
        result["target_lane"] = target_lane
        result["school_year"] = school_year
        result["degree_cost"] = degree_cost
        result["years_left"] = years_left
        return result

    except HTTPException:
        raise
    except Exception as exc:
        logger.error("salary_roi failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Calculation failed. Please try again.")


@app.post("/api/calculate-lifetime-earnings")
async def calculate_lifetime_earnings(body: dict):
    """Calculate lifetime earnings with step increases over time."""
    district = body.get("district")
    current_experience = int(body.get("experience", 0))
    lane = body.get("lane")
    credits = body.get("credits")  # exact graduate credits — enables floor-match when present
    if credits is not None:
        credits = int(credits)
    years_remaining = int(body.get("years_remaining", 20))
    nbct = body.get("nbct", False)
    bilingual = body.get("bilingual", False)
    sped = body.get("sped", False)
    hard_to_fill = body.get("hard_to_fill", False)

    if not district or not lane:
        raise HTTPException(status_code=400, detail="District and lane are required")

    try:
        with db._cursor() as cur:
            # Prefer the current school year; fall back to the most recent available.
            # Prevents 404 for districts whose salary_rules only have older years loaded.
            cur.execute(
                "SELECT max_entry_experience, stipends, school_year FROM salary_rules "
                "WHERE district_name = %s "
                "ORDER BY (school_year = %s) DESC, school_year DESC LIMIT 1",
                (district, _CURRENT_SCHOOL_YEAR)
            )
            rules = cur.fetchone()
            if not rules:
                raise HTTPException(status_code=404, detail="District salary data not found")

            max_exp, stipends_json, school_year = rules
            stipends = stipends_json or {}

            # Floor-match lane resolution (same logic as calculate_salary)
            if credits is not None:
                base_deg, _ = _parse_lane(lane)
                matched_lane = db.resolve_floor_match_lane(district, school_year, base_deg, credits)
                if matched_lane:
                    lane = matched_lane

            # Get all salary data for this district and lane
            cur.execute(
                "SELECT experience_years, salary_amount FROM salary_schedules WHERE district_name = %s AND school_year = %s AND education_lane = %s ORDER BY experience_years",
                (district, school_year, lane)
            )
            salary_schedule = {row[0]: row[1] for row in cur.fetchall()}

            if not salary_schedule:
                raise HTTPException(status_code=404, detail="Salary schedule not available for this lane")

            # Calculate lifetime earnings year by year
            total_lifetime = 0
            max_schedule_exp = max(salary_schedule.keys())

            for year in range(years_remaining):
                # Experience for this year
                exp_this_year = current_experience + year

                # Use salary for this experience level, or max if beyond schedule
                if exp_this_year in salary_schedule:
                    annual_salary = salary_schedule[exp_this_year]
                elif exp_this_year > max_schedule_exp:
                    # Once you hit the top of the scale, stay there
                    annual_salary = salary_schedule[max_schedule_exp]
                else:
                    # Shouldn't happen, but fallback to closest lower step
                    available_steps = [e for e in salary_schedule.keys() if e <= exp_this_year]
                    if available_steps:
                        annual_salary = salary_schedule[max(available_steps)]
                    else:
                        annual_salary = salary_schedule[min(salary_schedule.keys())]

                # Add applicable stipends (same logic as calculate_salary)
                base_this_year = annual_salary
                if nbct and "nbct" in stipends:
                    annual_salary += int(stipends["nbct"])
                if nbct and "nbct_pct" in stipends:
                    annual_salary += int(base_this_year * float(stipends["nbct_pct"]) / 100)
                if lane == "PhD":
                    for phd_key in ("phd", "doctorate", "edd"):
                        if phd_key in stipends:
                            annual_salary += int(stipends[phd_key])
                            break
                if bilingual and "bilingual" in stipends:
                    annual_salary += int(stipends["bilingual"])
                if sped:
                    for sped_key in ("sped", "special_ed", "special_education"):
                        if sped_key in stipends:
                            annual_salary += int(stipends[sped_key])
                            break
                    for pct_key in ("sped_pct", "special_ed_pct"):
                        if pct_key in stipends:
                            # Use base_this_year (not annual_salary) to avoid double-counting
                            annual_salary += int(base_this_year * float(stipends[pct_key]) / 100)
                            break
                if hard_to_fill and "hard_to_fill" in stipends:
                    annual_salary += int(stipends["hard_to_fill"])
                # _signon keys are one-time bonuses — intentionally excluded from lifetime projections

                total_lifetime += annual_salary

            return {
                "district": district,
                "lane": lane,
                "current_experience": current_experience,
                "years_remaining": years_remaining,
                "lifetime_earnings": total_lifetime,
                "school_year": school_year
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to calculate lifetime earnings: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/salary-compare")
async def salary_compare_all(
    lane: str = Query(...),
    experience: int = Query(0, ge=0, le=35),
    nbct: bool = Query(False),
    bilingual: bool = Query(False),
    sped: bool = Query(False),
    hard_to_fill: bool = Query(False),
):
    """Compare salary across all districts for given credentials."""
    lane_fallbacks = {
        "PhD": ["EdD", "MA+90", "MA+60", "MA+45", "MA+30", "MA+15", "MA"],
        "EdD": ["PhD", "MA+90", "MA+60", "MA+45", "MA+30", "MA+15", "MA"],
        "MA+90": ["MA+60", "MA+45", "MA+30", "MA+15", "MA"],
        "MA+60": ["MA+45", "MA+30", "MA+15", "MA"],
        "MA+45": ["MA+30", "MA+15", "MA"],
        "MA+30": ["MA+15", "MA"],
        "MA+15": ["MA"],
        "BA+90": ["BA+60", "BA+45", "BA+30", "BA+15", "BA"],
        "BA+60": ["BA+45", "BA+30", "BA+15", "BA"],
        "BA+45": ["BA+30", "BA+15", "BA"],
        "BA+30": ["BA+15", "BA"],
        "BA+15": ["BA"],
    }
    _stipend_labels = {
        "nbct": "NBCT", "phd": "PhD", "doctorate": "PhD/EdD", "edd": "EdD",
        "bilingual": "Bilingual", "hard_to_fill": "Hard-to-Fill",
        "national_board": "Nat'l Board",
        "sped": "SpEd", "special_ed": "SpEd", "special_education": "SpEd",
    }
    try:
        with db._cursor() as cur:
            cur.execute(
                "SELECT DISTINCT ON (district_name) "
                "district_name, max_entry_experience, stipends, school_year, extra_rules "
                "FROM salary_rules "
                "ORDER BY district_name, (school_year = %s) DESC, school_year DESC",
                (_CURRENT_SCHOOL_YEAR,)
            )
            districts = cur.fetchall()

            results = []
            for d_name, max_exp, stipends_json, school_year, extra_rules_json in districts:
                stipends = stipends_json or {}
                extra_rules = extra_rules_json or {}
                htf_max = extra_rules.get("hard_to_fill_max_experience") if hard_to_fill else None
                if isinstance(htf_max, dict):
                    htf_max = htf_max.get("v")
                eff_max = htf_max if (htf_max is not None and isinstance(htf_max, (int, float))) else max_exp
                credited_exp = min(experience, eff_max) if eff_max else experience
                years_credited = credited_exp  # save year-based cap before step conversion
                credited_exp = _apply_experience_to_step(credited_exp, extra_rules)

                # Find salary with lane fallback
                salary_amount = None
                actual_lane = lane
                cur.execute(
                    "SELECT salary_amount FROM salary_schedules "
                    "WHERE district_name = %s AND school_year = %s "
                    "AND experience_years = %s AND education_lane = %s",
                    (d_name, school_year, credited_exp, lane),
                )
                row = cur.fetchone()
                if row:
                    salary_amount = row[0]
                elif lane in lane_fallbacks:
                    for fb in lane_fallbacks[lane]:
                        cur.execute(
                            "SELECT salary_amount FROM salary_schedules "
                            "WHERE district_name = %s AND school_year = %s "
                            "AND experience_years = %s AND education_lane = %s",
                            (d_name, school_year, credited_exp, fb),
                        )
                        row = cur.fetchone()
                        if row:
                            salary_amount = row[0]
                            actual_lane = fb
                            break

                # Performance-schedule districts (Falcon D49) use non-standard lane names
                if salary_amount is None:
                    perf_lane = _PERF_LANE_MAP.get(lane)
                    if perf_lane:
                        cur.execute(
                            "SELECT salary_amount FROM salary_schedules "
                            "WHERE district_name = %s AND school_year = %s "
                            "AND experience_years = %s AND education_lane = %s",
                            (d_name, school_year, credited_exp, perf_lane),
                        )
                        row = cur.fetchone()
                        if row:
                            salary_amount = row[0]
                            actual_lane = perf_lane

                if salary_amount is None:
                    continue

                # Apply stipends the user qualifies for
                applied_stipends: list[dict] = []
                total = int(salary_amount)

                if nbct and "nbct" in stipends:
                    amt = int(stipends["nbct"])
                    total += amt
                    applied_stipends.append({"key": "nbct", "name": "NBCT", "amount": amt})
                if nbct and "nbct_pct" in stipends:
                    pct = float(stipends["nbct_pct"])
                    amt = int(int(salary_amount) * pct / 100)
                    total += amt
                    applied_stipends.append({"key": "nbct_pct", "name": f"NBCT ({pct:.0f}% of base)", "amount": amt})

                # PhD stipend applies if user selected PhD lane
                if lane == "PhD":
                    for k in ("phd", "doctorate", "edd"):
                        if k in stipends:
                            amt = int(stipends[k])
                            total += amt
                            applied_stipends.append({
                                "key": k,
                                "name": _stipend_labels.get(k, k.upper()),
                                "amount": amt,
                            })
                            break  # only apply one PhD-type stipend

                if bilingual and "bilingual" in stipends:
                    amt = int(stipends["bilingual"])
                    total += amt
                    applied_stipends.append({"key": "bilingual", "name": "Bilingual", "amount": amt})

                if sped:
                    for k in ("sped", "special_ed", "special_education"):
                        if k in stipends:
                            amt = int(stipends[k])
                            total += amt
                            applied_stipends.append({"key": k, "name": "SpEd", "amount": amt})
                            break
                    for k in ("sped_pct", "special_ed_pct"):
                        if k in stipends:
                            pct = float(stipends[k])
                            amt = int(int(salary_amount) * pct / 100)
                            total += amt
                            applied_stipends.append({"key": k, "name": f"SpEd Diff ({pct:.0f}%)", "amount": amt})
                            break

                if hard_to_fill and "hard_to_fill" in stipends:
                    amt = int(stipends["hard_to_fill"])
                    total += amt
                    applied_stipends.append({"key": "hard_to_fill", "name": "Hard-to-Fill", "amount": amt})

                # Collect sign-on bonuses — shown in results but not counted in salary
                signon_bonuses = []
                if "hiring_bonus" in stipends and int(stipends.get("hiring_bonus") or 0) > 0:
                    signon_bonuses.append({"name": "New Teacher Hiring Bonus", "amount": int(stipends["hiring_bonus"])})
                _signon_checks = [
                    (sped, ("sped_signon", "special_ed_signon"), "SpEd Sign-On"),
                    (bilingual, ("bilingual_signon",), "Bilingual Sign-On"),
                    (nbct, ("nbct_signon",), "NBCT Sign-On"),
                    (hard_to_fill, ("hard_to_fill_signon",), "Hard-to-Fill Sign-On"),
                ]
                for condition, keys, label in _signon_checks:
                    if condition:
                        for k in keys:
                            if k in stipends:
                                signon_bonuses.append({"name": label, "amount": int(stipends[k])})
                                break

                applied_keys = {s["key"] for s in applied_stipends}
                # Exclude seniority-based and sign-on keys from available display
                _SENIORITY_KEYS = {"longevity", "retention", "tenure", "seniority"}
                _SIGNON_SUFFIX = "_signon"
                available_stipends = [
                    {"key": k, "name": _stipend_labels.get(k, k.upper()), "amount": int(v)}
                    for k, v in stipends.items()
                    if k not in applied_keys and k not in _SENIORITY_KEYS
                    and not k.endswith(_SIGNON_SUFFIX) and not k.endswith("_pct")
                    and int(v or 0) > 0
                ]

                notes = ""
                if experience > years_credited:
                    notes = f"Exp capped at {max_exp} yrs"
                if actual_lane != lane:
                    n = f"Placed in {actual_lane}"
                    notes = (notes + "; " + n) if notes else n

                results.append({
                    "district": d_name,
                    "school_year": school_year,
                    "base_salary": int(salary_amount),
                    "total_salary": total,
                    "credited_experience": credited_exp,
                    "lane": actual_lane,
                    "stipends_applied": applied_stipends,
                    "stipends_available": available_stipends,
                    "signon_bonuses": signon_bonuses,
                    "longevity_notes": extra_rules.get("longevity_notes") or "",
                    "longevity_bonuses": extra_rules.get("longevity_bonuses") or [],
                    "further_incentives_notes": extra_rules.get("further_incentives_notes") or "",
                    "notes": notes,
                })

        results.sort(key=lambda x: x["total_salary"], reverse=True)
        return JSONResponse({"results": results, "count": len(results)})
    except Exception as exc:
        logger.error("salary_compare_all failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Comparison failed. Please try again.")


def _send_district_request_email(name: str, url: str, region: str, platform: str) -> None:
    """Send an email to the admin with a district addition request."""
    admin_email = os.environ.get("ADMIN_EMAIL")
    if not admin_email:
        logger.warning("ADMIN_EMAIL not configured; cannot send district request email.")
        return

    html_body = (
        f"<html><body>"
        f"<h2>New District Request</h2>"
        f"<table style='border-collapse:collapse;'>"
        f"<tr><td style='padding:8px;font-weight:bold;'>District Name:</td>"
        f"<td style='padding:8px;'>{name}</td></tr>"
        f"<tr><td style='padding:8px;font-weight:bold;'>URL:</td>"
        f"<td style='padding:8px;'><a href='{url}'>{url}</a></td></tr>"
        f"<tr><td style='padding:8px;font-weight:bold;'>Region:</td>"
        f"<td style='padding:8px;'>{region}</td></tr>"
        f"<tr><td style='padding:8px;font-weight:bold;'>Detected Platform:</td>"
        f"<td style='padding:8px;'>{platform}</td></tr>"
        f"</table>"
        f"</body></html>"
    )

    subject = f"OneBoard - District Request: {name}"
    if _brevo_send(admin_email, subject, html_body):
        logger.info("Sent district request email for %s to %s.", name, admin_email)


# =============================================================================
# ### ADMIN PANEL ###
# /admin  /admin/analytics  /admin/scrape  /admin/salary-guide
# /api/admin/scrape-health  /api/admin/scrape-audit  /api/admin/analytics
# /api/admin/trigger-scrape  /api/admin/rescrape  /api/admin/scrape-test
# =============================================================================

@app.get("/admin", response_class=HTMLResponse)
async def admin_dashboard(request: Request):
    """Serve the unified admin dashboard."""
    return templates.TemplateResponse("admin_dashboard.html", {"request": request})


@app.get("/admin/salary-guide", response_class=HTMLResponse)
async def admin_salary_guide(request: Request):
    return templates.TemplateResponse("admin_salary_guide.html", {"request": request})


@app.get("/admin/analytics")
async def admin_analytics_page(request: Request):
    return RedirectResponse("/admin", status_code=302)


@app.get("/admin/scrape", response_class=HTMLResponse)
async def admin_scrape_page(request: Request):
    return RedirectResponse("/admin", status_code=302)


@app.get("/api/admin/artemis-log")
async def artemis_error_log(request: Request, lines: int = 200):
    """Return recent entries from the Artemis error.log and in-memory dig logs."""
    _check_admin_key(request)
    _err_path = Path.home() / "Desktop" / "OneBoard_Vault" / "error.log"

    file_entries: list[dict] = []
    file_info: dict = {"exists": False, "size": 0, "last_modified": None, "total_lines": 0}
    summary: dict[str, int] = {}

    if _err_path.exists():
        stat = _err_path.stat()
        file_info["exists"] = True
        file_info["size"] = stat.st_size
        file_info["last_modified"] = datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat()

        with open(_err_path, encoding="utf-8", errors="replace") as fh:
            all_lines = fh.readlines()
        file_info["total_lines"] = len(all_lines)

        for raw in all_lines[-lines:]:
            raw = raw.strip()
            if not raw:
                continue
            parts = raw.split("\t")
            # log_error() format: timestamp  artemis  district  source  url  error
            if len(parts) >= 5:
                src = parts[3].lower() if len(parts) > 3 else "unknown"
                summary[src] = summary.get(src, 0) + 1
                file_entries.append({
                    "timestamp": parts[0],
                    "district":  parts[2] if len(parts) > 2 else "",
                    "source":    parts[3] if len(parts) > 3 else "",
                    "url":       parts[4] if len(parts) > 4 else "",
                    "error":     "\t".join(parts[5:]) if len(parts) > 5 else "",
                    "kind":      "error",
                })
            else:
                # Plain warning line
                file_entries.append({
                    "timestamp": parts[0] if parts else "",
                    "district":  "",
                    "source":    "",
                    "url":       "",
                    "error":     raw,
                    "kind":      "warning",
                })

    # Recent dig job logs (last 5 jobs, newest first)
    recent_digs = [
        {
            "job_id":           jid,
            "status":           job.get("status"),
            "districts_done":   job.get("districts_done", 0),
            "total_districts":  job.get("total_districts", 0),
            "log_tail":         job.get("log", [])[-100:],
        }
        for jid, job in list(_dig_jobs.items())[-5:]
    ]

    return JSONResponse({
        "file":        file_info,
        "entries":     file_entries,
        "summary":     summary,
        "recent_digs": recent_digs,
    })


@app.post("/api/admin/artemis-calibrate")
async def artemis_calibrate(request: Request):
    """Run the Artemis Tuner calibration over all available log data.

    Combines artemis.log (CLI runs) and in-memory _dig_jobs logs (web runs).
    Returns the full calibration report including paste-ready JSON.
    """
    _check_admin_key(request)

    _artemis_log = Path.home() / "Desktop" / "OneBoard_Vault" / "artemis.log"
    _error_log   = Path.home() / "Desktop" / "OneBoard_Vault" / "error.log"
    disk_lines: list[str] = []
    for p in (_artemis_log, _error_log):
        if p.exists():
            with open(p, encoding="utf-8", errors="replace") as fh:
                disk_lines.extend(fh.readlines())

    # Collect log lines from in-memory dig jobs
    mem_lines: list[str] = []
    for job in _dig_jobs.values():
        mem_lines.extend(job.get("log", []))

    all_lines = disk_lines + mem_lines

    if not all_lines:
        return JSONResponse({
            "summary": {
                "total_discarded_noise": 0,
                "near_misses_300_399": 0,
                "kill_switch_false_negatives": 0,
            },
            "near_miss_details": [],
            "false_negative_details": [],
            "kill_switch_review": [],
            "all_candidate_words": [],
            "calibration_json": {"new_keywords": {}, "adjustments": {}},
            "_note": (
                "No log data found. Run a Big Dig first to generate DISCARDED_NOISE entries, "
                "then re-run calibration."
            ),
        })

    try:
        from artemis.tuner import calibrate as _calibrate
        report = await run_in_threadpool(_calibrate, all_lines)
        report["_sources"] = {
            "disk_lines":   len(disk_lines),
            "memory_lines": len(mem_lines),
        }
        return JSONResponse(report)
    except Exception as exc:
        logger.error("Artemis calibration failed: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/admin/scrape-health")
async def admin_scrape_health(request: Request):
    """Lightweight health status for the last scrape run (used by admin dashboard badge)."""
    _check_admin_key(request)
    if _last_scrape_result is None:
        return JSONResponse({"status": "no_data", "timestamp": None})
    r = _last_scrape_result
    has_critical = len(r.auto_disabled_districts) > 0
    has_issues = len(r.stale_districts) + len(r.zero_job_districts) > 0
    status = "critical" if has_critical else ("issues" if has_issues else "healthy")
    return JSONResponse({
        "status": status,
        "timestamp": _last_scrape_timestamp,
        "counts": {
            "auto_disabled": len(r.auto_disabled_districts),
            "stale": len(r.stale_districts),
            "zero": len(r.zero_job_districts),
        },
    })


@app.get("/api/admin/scrape-audit")
async def admin_scrape_audit(
    request: Request,
):
    """Admin-only endpoint to view last scrape audit data."""
    _check_admin_key(request)

    if _last_scrape_result is None:
        return JSONResponse({
            "status": "no_data",
            "message": "No scrape has run since server start. Trigger one via /api/admin/trigger-scrape.",
        })

    result = _last_scrape_result

    try:
        total_subscribers = await run_in_threadpool(db.count_subscribers)
        ninety_days_ago = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
        total_active_jobs = await run_in_threadpool(db.count_jobs_since, ninety_days_ago)
        last_scrape_db = await run_in_threadpool(db.get_last_scrape_time)
        last_scrape_db_str = last_scrape_db.isoformat() if last_scrape_db else None
    except Exception as exc:
        logger.error("Failed to query DB for scrape audit: %s", exc)
        total_subscribers = 0
        total_active_jobs = 0
        last_scrape_db_str = None

    # Maintenance intelligence (silent failures, last new job, 24h delta)
    try:
        intelligence = await run_in_threadpool(db.get_district_intelligence)
    except Exception as exc:
        logger.warning("Failed to get district intelligence: %s", exc)
        intelligence = {}

    def _severity(d: dict) -> int:
        """Sort key: errors first, then silent failures, then stale/zero, then OK."""
        if d["error"]:         return 0
        if d["silent_failure"]: return 1
        if d["disabled"]:      return 2
        if d["stale"]:         return 3
        if d["zero"]:          return 4
        return 5

    # Build district health table
    district_health = []
    for name, curr in sorted(result.district_job_counts.items()):
        prev = result.prev_counts.get(name, 0)
        change = curr - prev
        pct_change = round((change / prev * 100) if prev else 0, 1)
        stale = any(s[0] == name for s in result.stale_districts)
        disabled = name in result.auto_disabled_districts
        intel = intelligence.get(name, {})
        last_new_job = intel.get("last_new_job_found")
        district_health.append({
            "name": name,
            "jobs": curr,
            "previous": prev,
            "change": change,
            "pct_change": pct_change,
            "scraper": result.district_scrapers.get(name, ""),
            "stale": stale,
            "disabled": disabled,
            "zero": curr == 0,
            "error": getattr(result, "district_errors", {}).get(name, ""),
            "silent_failure": bool(intel.get("silent_failure", False)),
            "last_new_job": last_new_job.isoformat() if last_new_job else None,
            "new_24h": int(intel.get("new_24h", 0)),
            "new_prev_24h": int(intel.get("new_prev_24h", 0)),
        })

    district_health.sort(key=_severity)

    return JSONResponse({
        "status": "ok",
        "timestamp": _last_scrape_timestamp,
        "summary": {
            "new_jobs": result.total_new_jobs,
            "excluded_count": len(result.excluded_jobs),
            "missing_location_count": len(result.missing_location_jobs),
            "zero_district_count": len(result.zero_job_districts),
            "stale_district_count": len(result.stale_districts),
            "auto_disabled_count": len(result.auto_disabled_districts),
            "url_updates_count": len(result.url_updated_districts),
        },
        "excluded_jobs": [
            {"title": t, "district": d, "reason": r}
            for t, d, r in result.excluded_jobs
        ],
        "missing_location_jobs": [
            {"title": t, "district": d}
            for t, d in result.missing_location_jobs
        ],
        "zero_job_districts": result.zero_job_districts,
        "stale_districts": [
            {"name": n, "previous": p, "current": c}
            for n, p, c in result.stale_districts
        ],
        "auto_disabled_districts": result.auto_disabled_districts,
        "url_updated_districts": [
            {"name": n, "old_url": o, "new_url": nw}
            for n, o, nw in result.url_updated_districts
        ],
        "district_health": district_health,
        "db": {
            "total_subscribers": total_subscribers,
            "total_active_jobs": total_active_jobs,
            "last_scrape_time": last_scrape_db_str,
        },
    })


@app.get("/api/admin/analytics")
async def admin_analytics(
    request: Request,
    days: int = Query(30, description="Number of days to analyze"),
):
    """Admin-only endpoint to view site analytics."""
    _check_admin_key(request)

    try:
        stats = await run_in_threadpool(db.get_pageview_stats, days)
        # Augment with subscriber + active-job counts for the header stat cards
        try:
            stats["total_subscribers"] = await run_in_threadpool(db.count_subscribers)
        except Exception:
            stats["total_subscribers"] = 0
        try:
            ninety_days_ago = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
            stats["active_jobs"] = await run_in_threadpool(db.count_jobs_since, ninety_days_ago)
        except Exception:
            stats["active_jobs"] = 0
        return JSONResponse(stats)
    except Exception as e:
        logger.error(f"Failed to get analytics: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================================
# ### ANALYTICS API ###
# /api/analytics/jobs-by-district  /api/analytics/posting-trends
# /api/analytics/top-titles  /api/analytics/top-categories
# /api/analytics/salary-comparison  /api/analytics/job-lifecycle
# /api/analytics/ask  (Gemini-powered NL query)
# =============================================================================

def _check_admin_key(request: Request) -> None:
    import secrets as _secrets
    key = request.headers.get("x-admin-key", "")
    admin_api_key = os.environ.get("ADMIN_API_KEY", "")
    if not admin_api_key or not _secrets.compare_digest(key, admin_api_key):
        raise HTTPException(status_code=403, detail="Invalid admin key.")


@app.get("/api/analytics/jobs-by-district")
async def analytics_jobs_by_district(
    request: Request,
    days: int = Query(90, ge=1, le=730),
    start_date: str = Query(None, description="YYYY-MM-DD, overrides days when paired with end_date"),
    end_date: str = Query(None, description="YYYY-MM-DD exclusive"),
):
    """Posting counts per district. Pass start_date+end_date for school-year queries."""
    _check_admin_key(request)
    try:
        return JSONResponse(
            await run_in_threadpool(db.get_jobs_by_district, days, start_date, end_date)
        )
    except Exception as exc:
        logger.error("analytics_jobs_by_district: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/analytics/posting-trends")
async def analytics_posting_trends(
    request: Request,
    days: int = Query(90, ge=1, le=730),
    start_date: str = Query(None, description="YYYY-MM-DD, overrides days when paired with end_date"),
    end_date: str = Query(None, description="YYYY-MM-DD exclusive"),
):
    """Daily new-job counts. Pass start_date+end_date for school-year queries."""
    _check_admin_key(request)
    try:
        return JSONResponse(
            await run_in_threadpool(db.get_posting_trends, days, start_date, end_date)
        )
    except Exception as exc:
        logger.error("analytics_posting_trends: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/analytics/top-titles")
async def analytics_top_titles(
    request: Request,
    days: int = Query(90, ge=1, le=730),
    limit: int = Query(20, ge=1, le=100),
    start_date: str = Query(None),
    end_date: str = Query(None),
):
    """Most-posted job titles. Pass start_date+end_date for school-year queries."""
    _check_admin_key(request)
    try:
        return JSONResponse(
            await run_in_threadpool(db.get_top_job_titles, days, limit, start_date, end_date)
        )
    except Exception as exc:
        logger.error("analytics_top_titles: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/analytics/top-categories")
async def analytics_top_categories(
    request: Request,
    days: int = Query(90, ge=1, le=730),
    limit: int = Query(10, ge=1, le=50),
    start_date: str = Query(None),
    end_date: str = Query(None),
):
    """Job counts by category. Pass start_date+end_date for school-year queries."""
    _check_admin_key(request)
    try:
        return JSONResponse(
            await run_in_threadpool(db.get_top_categories, days, limit, start_date, end_date)
        )
    except Exception as exc:
        logger.error("analytics_top_categories: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/analytics/district-history")
async def analytics_district_history(
    request: Request,
    district: str = Query(...),
    months: int = Query(12, ge=1, le=60),
):
    """Monthly posting counts for a single district."""
    _check_admin_key(request)
    try:
        return JSONResponse(
            await run_in_threadpool(db.get_district_posting_history, district, months)
        )
    except Exception as exc:
        logger.error("analytics_district_history: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/admin/subscribers")
async def admin_list_subscribers(request: Request):
    """Return all active subscribers for admin view."""
    _check_admin_key(request)
    try:
        rows = await run_in_threadpool(db.get_all_subscribers)
        for row in rows:
            for k, v in row.items():
                if hasattr(v, "isoformat"):
                    row[k] = v.isoformat()
        return JSONResponse(rows)
    except Exception as exc:
        logger.error("admin_list_subscribers: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/analytics/subscriber-growth")
async def analytics_subscriber_growth(
    request: Request,
    days: int = Query(90, ge=1, le=730),
):
    """Daily subscriber signups over the last N days."""
    _check_admin_key(request)
    try:
        return JSONResponse(await run_in_threadpool(db.get_subscriber_growth, days))
    except Exception as exc:
        logger.error("analytics_subscriber_growth: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/analytics/salary-comparison")
async def analytics_salary_comparison(
    request: Request,
    lane: str = Query("BA"),
    experience: int = Query(0, ge=0, le=35),
):
    """Compare entry salaries across all districts for a given lane + experience step."""
    _check_admin_key(request)
    try:
        return JSONResponse(
            await run_in_threadpool(db.get_salary_comparison, lane, experience)
        )
    except Exception as exc:
        logger.error("analytics_salary_comparison: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/analytics/job-lifecycle")
async def analytics_job_lifecycle(
    request: Request,
    district: str = Query(None),
):
    """Active/inactive job counts and average days-active (all districts or one)."""
    _check_admin_key(request)
    try:
        return JSONResponse(
            await run_in_threadpool(db.get_job_lifecycle_stats, district)
        )
    except Exception as exc:
        logger.error("analytics_job_lifecycle: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


# ---------------------------------------------------------------------------
# Gemini query-picker  POST /api/analytics/ask
# ---------------------------------------------------------------------------

# The 8 pre-built queries Gemini can route to. Each entry describes the query
# so Gemini understands what data it returns and what params it needs.
_ANALYTICS_QUERIES: dict = {
    "jobs_by_district": {
        "description": (
            "How many jobs were posted per district. "
            "Accepts: days (int, default 90), start_date (str YYYY-MM-DD), end_date (str YYYY-MM-DD). "
            "For a school year use start_date/end_date: school year 2024-2025 = start_date '2024-07-01', end_date '2025-07-01'."
        ),
        "params": {"days": int, "start_date": str, "end_date": str},
        "defaults": {"days": 90},
    },
    "posting_trends": {
        "description": (
            "Daily new job postings over time. "
            "Accepts: days (int, default 90), start_date (str YYYY-MM-DD), end_date (str YYYY-MM-DD). "
            "For a school year use start_date/end_date: school year 2024-2025 = start_date '2024-07-01', end_date '2025-07-01'."
        ),
        "params": {"days": int, "start_date": str, "end_date": str},
        "defaults": {"days": 90},
    },
    "top_titles": {
        "description": (
            "Most common job titles posted. "
            "Accepts: days (int, default 90), limit (int, default 20), "
            "start_date (str YYYY-MM-DD), end_date (str YYYY-MM-DD)."
        ),
        "params": {"days": int, "limit": int, "start_date": str, "end_date": str},
        "defaults": {"days": 90, "limit": 20},
    },
    "top_categories": {
        "description": (
            "Jobs grouped by category (teacher, admin, para, etc). "
            "Accepts: days (int, default 90), limit (int, default 10), "
            "start_date (str YYYY-MM-DD), end_date (str YYYY-MM-DD)."
        ),
        "params": {"days": int, "limit": int, "start_date": str, "end_date": str},
        "defaults": {"days": 90, "limit": 10},
    },
    "district_history": {
        "description": (
            "Monthly posting history for a single district. "
            "Accepts: district (str, partial name OK — e.g. 'Aurora' matches 'Aurora Public Schools'), "
            "months (int, default 12)."
        ),
        "params": {"district": str, "months": int},
        "defaults": {"months": 12},
    },
    "subscriber_growth": {
        "description": "Daily subscriber signups over time. Accepts: days (int, default 90).",
        "params": {"days": int},
        "defaults": {"days": 90},
    },
    "salary_comparison": {
        "description": (
            "Compare salary amounts across districts for a specific education lane, years of experience, "
            "and optionally a specific school year. "
            "Accepts: lane (str, e.g. BA, MA, MA+30, PhD), experience (int 0-35), "
            "school_year (str, e.g. '2024-2025' or '2025-2026'). Default: BA lane, 0 years, all years."
        ),
        "params": {"lane": str, "experience": int, "school_year": str},
        "defaults": {"lane": "BA", "experience": 0},
    },
    "salary_yoy": {
        "description": (
            "Side-by-side comparison of 2024-2025 vs 2025-2026 salaries per district for a specific "
            "education lane and years of experience. Shows dollar amounts for both years and % change. "
            "Accepts: lane (str, e.g. BA, MA, MA+30, PhD), experience (int 0-35). Default: BA, 0 years. "
            "Use this when the user asks to compare years, see raises, or year-over-year salary changes."
        ),
        "params": {"lane": str, "experience": int},
        "defaults": {"lane": "BA", "experience": 0},
    },
    "salary_lane_compare": {
        "description": (
            "Compare BA, MA, MA+30, and PhD salaries side by side across all districts at a specific "
            "years-of-experience step and school year. Great for showing how much a degree upgrade is worth. "
            "Accepts: experience (int 0-35), school_year (str, default '2025-2026'). "
            "Use this when the user asks to compare degrees/lanes against each other, asks how much a "
            "master's degree is worth, or wants to see all lanes at once for a given experience level."
        ),
        "params": {"experience": int, "school_year": str},
        "defaults": {"experience": 0, "school_year": "2025-2026"},
    },
    "job_lifecycle": {
        "description": (
            "Active vs inactive job counts and average days a posting stays active. "
            "Accepts: district (str, partial name OK — omit for all districts)."
        ),
        "params": {"district": str},
        "defaults": {},
    },
}

_ANALYTICS_QUERY_PICKER_PROMPT = """\
You are a query-routing assistant for a K-12 school district job board analytics platform.

Available pre-built queries:
{query_catalog}

User question: {question}

Rules:
1. Pick the single best query_id from the list above.
2. Extract any parameters mentioned (district name, days, lane, experience, school year).
3. For school year references like "2024-2025 school year", set:
   start_date = "2024-07-01", end_date = "2025-07-01"
4. For district params, use the EXACT name fragment the user gave — the system
   will fuzzy-match it to the real district name. Do NOT guess the full name.
5. Use defaults for any parameters not mentioned.
6. Lane (education_lane) translation — always output the canonical form:
   bachelor | bachelor's | BA | "4-year degree" | "undergrad" → "BA"
   master | master's | MA | "graduate degree" → "MA"
   "master's +30" | "MA+30" | "master plus 30" | "master's 30" → "MA+30"
   PhD | doctorate | EdD | "doctoral" → "PhD"
7. Experience (years) translation:
   "entry" | "starting" | "year 0" | "0 years" → 0
   "5 years" | "step 5" | "year 5" → 5
   "10 years" | "step 10" | "10th year" → 10
   etc.
8. When the user wants to compare MULTIPLE lanes/degrees at one experience level,
   use salary_lane_compare (not salary_comparison).
9. When the user asks about year-over-year raises or compares 2024-2025 to 2025-2026,
   use salary_yoy.

Respond ONLY with a JSON object in this exact structure:
{{
  "query_id": "<one of the query_ids above>",
  "params": {{}},
  "explanation": "<one sentence describing what data this returns>"
}}

No markdown fences, no extra keys, no commentary outside the JSON.
"""

# Pre-built "starter questions" shown on the frontend to guide users
ANALYTICS_STARTER_QUESTIONS = [
    "Compare BA, MA, and MA+30 entry salaries across districts in 2025-2026",
    "Compare BA, MA, and MA+30 salaries at 10 years experience in 2025-2026",
    "Compare 2024-2025 vs 2025-2026 BA entry salaries — who gave the biggest raises?",
    "Which districts pay the most for a master's degree teacher at year 5?",
    "Compare MA+30 salary at step 15 across all districts in 2025-2026",
    "Which districts posted the most jobs in the last 90 days?",
    "Show Cherry Creek's monthly posting history for the past year",
    "What are the most common job titles posted this year?",
]

_ANALYTICS_QUERY_HANDLERS = {
    "jobs_by_district": lambda db, p: db.get_jobs_by_district(
        p.get("days", 90), p.get("start_date"), p.get("end_date")
    ),
    "posting_trends": lambda db, p: db.get_posting_trends(
        p.get("days", 90), p.get("start_date"), p.get("end_date")
    ),
    "top_titles": lambda db, p: db.get_top_job_titles(
        p.get("days", 90), p.get("limit", 20), p.get("start_date"), p.get("end_date")
    ),
    "top_categories": lambda db, p: db.get_top_categories(
        p.get("days", 90), p.get("limit", 10), p.get("start_date"), p.get("end_date")
    ),
    "district_history": lambda db, p: db.get_district_posting_history(
        p.get("district", ""), p.get("months", 12)
    ),
    "subscriber_growth": lambda db, p: db.get_subscriber_growth(p.get("days", 90)),
    "salary_comparison": lambda db, p: db.get_salary_comparison(
        p.get("lane", "BA"), p.get("experience", 0), p.get("school_year")
    ),
    "salary_yoy": lambda db, p: db.get_salary_yoy(
        p.get("lane", "BA"), p.get("experience", 0)
    ),
    "salary_lane_compare": lambda db, p: db.get_salary_lane_compare(
        p.get("experience", 0), p.get("school_year", "2025-2026")
    ),
    "job_lifecycle": lambda db, p: db.get_job_lifecycle_stats(p.get("district")),
}


def _run_query_picker(question: str) -> dict:
    """Call Gemini to map a natural-language question to a pre-built query. Synchronous."""
    try:
        from google import genai  # type: ignore
    except ImportError:
        raise HTTPException(status_code=503, detail="google-genai package not installed on server.")

    api_key = os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        raise HTTPException(status_code=503, detail="GOOGLE_API_KEY not configured.")

    catalog_lines = []
    for qid, meta in _ANALYTICS_QUERIES.items():
        catalog_lines.append(f'  "{qid}": {meta["description"]}')
    catalog_text = "\n".join(catalog_lines)

    prompt = _ANALYTICS_QUERY_PICKER_PROMPT.format(
        query_catalog=catalog_text,
        question=question,
    )

    client = genai.Client(api_key=api_key)
    try:
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=[prompt],
        )
        raw_text = response.text.strip()
    except Exception as exc:
        # Gemini API failure (rate limit, network, quota) — surface as 502 not 500
        logger.error("Gemini query picker API call failed: %s", exc)
        raise HTTPException(status_code=502, detail="Analytics query service unavailable. Please try again.")

    # Strip markdown fences if present
    if raw_text.startswith("```"):
        raw_text = raw_text.split("```")[1]
        if raw_text.startswith("json"):
            raw_text = raw_text[4:]
        raw_text = raw_text.strip()

    try:
        result = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Gemini returned unparseable response: {raw_text[:200]}"
        ) from exc

    allowed_keys = {"query_id", "params", "explanation"}
    return {k: v for k, v in result.items() if k in allowed_keys}


@app.post("/api/analytics/ask")
async def analytics_ask(
    request: Request,
):
    """Natural-language analytics question → Gemini picks a query → returns data.

    Body: {"question": "How many jobs did Cherry Creek post this year?"}
    Response: {"query_id", "params", "explanation", "data", "starter_questions"}
    """
    _check_admin_key(request)

    body = await request.json()
    question = str(body.get("question", "")).strip()
    if not question:
        raise HTTPException(status_code=400, detail="question is required.")
    if len(question) > 500:
        raise HTTPException(status_code=400, detail="question must be under 500 characters.")

    # Step 1: Gemini picks the query
    try:
        picked = await run_in_threadpool(_run_query_picker, question)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Query picker failed: %s", exc)
        raise HTTPException(status_code=500, detail=f"Query picker failed: {exc}")

    query_id = picked.get("query_id", "")
    params = picked.get("params") or {}
    explanation = picked.get("explanation", "")

    handler = _ANALYTICS_QUERY_HANDLERS.get(query_id)
    if not handler:
        raise HTTPException(
            status_code=422,
            detail=f"Gemini returned unknown query_id: {query_id!r}. Valid: {list(_ANALYTICS_QUERY_HANDLERS)}",
        )

    # Coerce params to expected types
    meta_params = _ANALYTICS_QUERIES.get(query_id, {}).get("params", {})
    coerced: dict = {}
    for k, v in params.items():
        if k in meta_params:
            try:
                coerced[k] = meta_params[k](v)
            except (ValueError, TypeError):
                coerced[k] = v
        else:
            coerced[k] = v

    # Step 2: Fuzzy-match any district parameter to actual DB names
    # Gemini returns whatever fragment the user said — resolve it before the query runs.
    district_raw = coerced.get("district")
    if district_raw:
        try:
            matches = await run_in_threadpool(db.fuzzy_match_district, str(district_raw))
        except Exception:
            matches = []

        if len(matches) == 1:
            # Unambiguous — rewrite the param silently
            coerced["district"] = matches[0]
        elif len(matches) > 1:
            # Ambiguous — return disambiguation, skip the DB query
            return JSONResponse({
                "query_id": query_id,
                "params": coerced,
                "explanation": None,
                "data": None,
                "disambiguation": {
                    "field": "district",
                    "input": district_raw,
                    "matches": matches,
                    "message": f"'{district_raw}' matches {len(matches)} districts. Which did you mean?",
                },
                "starter_questions": ANALYTICS_STARTER_QUESTIONS,
            })
        else:
            # No match — return a helpful error without crashing
            return JSONResponse({
                "query_id": query_id,
                "params": coerced,
                "explanation": None,
                "data": None,
                "error": f"No district found matching '{district_raw}'. Try a shorter name fragment.",
                "starter_questions": ANALYTICS_STARTER_QUESTIONS,
            })

    # Step 3: Run the pre-built query
    try:
        data = await run_in_threadpool(handler, db, coerced)
    except Exception as exc:
        logger.error("Analytics query %s failed: %s", query_id, exc)
        raise HTTPException(status_code=500, detail=f"Query execution failed: {exc}")

    return JSONResponse({
        "query_id": query_id,
        "params": coerced,
        "explanation": explanation,
        "data": data,
        "starter_questions": ANALYTICS_STARTER_QUESTIONS,
    })


@app.get("/api/analytics/starter-questions")
async def analytics_starter_questions(request: Request):
    """Return the pre-built starter questions for the analytics chatbot UI."""
    _check_admin_key(request)
    return JSONResponse({"questions": ANALYTICS_STARTER_QUESTIONS})


@app.post("/api/admin/send-stats-email")
async def admin_send_stats_email(
    request: Request,
):
    """Admin-only endpoint to trigger daily stats email immediately."""
    _check_admin_key(request)

    try:
        await run_in_threadpool(send_daily_stats_email)
        return {"message": "Stats email sent successfully"}
    except Exception as e:
        logger.error(f"Failed to send stats email: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/admin/import-salary-data")
async def admin_import_salary_data(
    request: Request,
):
    """Admin-only endpoint to import salary data from CSV files."""
    _check_admin_key(request)
    import sys
    from pathlib import Path


    try:
        # Import the script functions
        sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
        from import_salary_data import import_salary_schedules, import_salary_rules

        data_dir = Path(__file__).parent.parent / "data"

        # Import all salary schedules
        await run_in_threadpool(import_salary_schedules, str(data_dir / "bvsd_salary_schedule.csv"), db)
        await run_in_threadpool(import_salary_schedules, str(data_dir / "ccsd_salary_schedule.csv"), db)
        await run_in_threadpool(import_salary_schedules, str(data_dir / "dps_salary_schedule.csv"), db)
        await run_in_threadpool(import_salary_schedules, str(data_dir / "niles_salary_schedule.csv"), db)

        # Import rules
        await run_in_threadpool(import_salary_rules, str(data_dir / "salary_rules.csv"), db)

        return {"message": "Salary data imported successfully! Calculator is now live."}
    except Exception as e:
        logger.error(f"Failed to import salary data: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/admin/scrape-status")
async def admin_scrape_status(request: Request):
    """Return whether a scrape is currently running."""
    _check_admin_key(request)
    return JSONResponse({"running": _scrape_running})


@app.post("/api/admin/trigger-scrape")
async def trigger_scrape(
    request: Request,
    background_tasks: BackgroundTasks,
):
    """Admin-only endpoint to manually trigger a full scrape run."""
    _check_admin_key(request)

    # Check if scrape is already running
    global _scrape_running
    if _scrape_running:
        return {"message": "Scrape already in progress. Please wait for it to complete."}

    # run_scrape is synchronous/blocking — must run in a thread to avoid blocking the event loop
    async def _run_scrape_in_thread():
        await run_in_threadpool(run_scrape)

    background_tasks.add_task(_run_scrape_in_thread)
    return {"message": "Scrape triggered successfully. This will take several minutes to complete."}


@app.post("/api/admin/rescrape")
async def admin_rescrape_district(
    request: Request,
    district: str = Query(..., description="District name"),
):
    """Re-scrape a single district and partially update the last scrape result."""
    _check_admin_key(request)

    try:
        result = await run_in_threadpool(_scrape_orchestrator.scrape_single, district)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        logger.error("Rescrape failed for %s: %s", district, exc)
        raise HTTPException(status_code=500, detail=str(exc))

    # Partially update the in-memory last scrape result so the dashboard reflects the fix
    global _last_scrape_result
    if _last_scrape_result is not None:
        _last_scrape_result.district_job_counts[district] = result.district_job_counts.get(district, 0)
        errors = getattr(_last_scrape_result, "district_errors", {})
        if district in result.district_errors:
            errors[district] = result.district_errors[district]
        else:
            errors.pop(district, None)
        _last_scrape_result.district_errors = errors
        if district in result.zero_job_districts:
            if district not in _last_scrape_result.zero_job_districts:
                _last_scrape_result.zero_job_districts.append(district)
        else:
            _last_scrape_result.zero_job_districts = [
                d for d in _last_scrape_result.zero_job_districts if d != district
            ]
        _last_scrape_result.stale_districts = [
            s for s in _last_scrape_result.stale_districts if s[0] != district
        ]
        _last_scrape_result.stale_districts.extend(
            s for s in result.stale_districts if s[0] == district
        )

    jobs = result.district_job_counts.get(district, 0)
    prev = result.prev_counts.get(district, 0)

    # Fetch updated intelligence for the re-scraped district
    try:
        intel = await run_in_threadpool(db.get_district_intelligence)
        d_intel = intel.get(district, {})
    except Exception:
        d_intel = {}

    last_new_job = d_intel.get("last_new_job_found")
    return JSONResponse({
        "district": district,
        "jobs": jobs,
        "previous": prev,
        "change": jobs - prev,
        "scraper": result.district_scrapers.get(district, ""),
        "error": result.district_errors.get(district, ""),
        "stale": any(s[0] == district for s in result.stale_districts),
        "zero": jobs == 0,
        "disabled": district in result.auto_disabled_districts,
        "silent_failure": bool(d_intel.get("silent_failure", False)),
        "last_new_job": last_new_job.isoformat() if last_new_job else None,
        "new_24h": int(d_intel.get("new_24h", 0)),
        "new_prev_24h": int(d_intel.get("new_prev_24h", 0)),
    })


@app.post("/api/admin/dismiss-stale")
async def admin_dismiss_stale(request: Request):
    """Remove a district from the in-memory stale list without re-scraping."""
    _check_admin_key(request)
    body = await request.json()
    district = (body.get("district") or "").strip()
    if not district:
        raise HTTPException(status_code=400, detail="district required")
    global _last_scrape_result
    if _last_scrape_result is not None:
        _last_scrape_result.stale_districts = [
            s for s in _last_scrape_result.stale_districts if s[0] != district
        ]
    logger.info("Admin dismissed stale alert for: %s", district)
    return JSONResponse({"ok": True, "district": district})


@app.post("/api/admin/enable-district")
async def admin_enable_district(
    request: Request,
    district: str = Query(..., description="District name to re-enable"),
):
    """Re-enable a district that was auto-disabled after consecutive zero-job runs."""
    _check_admin_key(request)

    try:
        await run_in_threadpool(db.set_district_active, district, True)
        logger.info("Admin re-enabled district: %s", district)
        return JSONResponse({"success": True, "district": district, "message": f"{district} re-enabled."})
    except Exception as exc:
        logger.error("Failed to re-enable district %s: %s", district, exc)
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/admin/scrape-test")
async def scrape_test(
    request: Request,
    district: str = Query(..., description="District name to test-scrape"),
):
    """Run a scraper for one district without upserting to DB. Returns raw listings."""
    _check_admin_key(request)

    try:
        from scrapers.registry import get_scraper

        # Find the district in DB
        districts = await run_in_threadpool(db.get_districts, active_only=True)
        dist = next((d for d in districts if d["name"] == district), None)
        if not dist:
            raise HTTPException(status_code=404, detail=f"District '{district}' not found.")

        from scrapers.base import _random_ua

        district_config = {
            "name": dist["name"],
            "url": dist["url"],
            "scraper": dist["scraper"],
        }
        scraping_settings = {
            "request_delay_seconds": 2,
            "request_timeout_seconds": 30,
            "user_agent": _random_ua(),
            "max_retries": 2,
        }

        scraper = get_scraper(district_config, scraping_settings)
        raw_listings = scraper.fetch_listings()

        results = []
        empty_count = 0
        for listing in raw_listings:
            listing.title = _clean_title(listing.title)
            has_location = bool(listing.location and listing.location.strip())
            if not has_location:
                empty_count += 1
            results.append({
                "title": listing.title,
                "location": listing.location or "",
                "url": listing.url,
                "posted_date": listing.posted_date or "",
                "location_missing": not has_location,
            })

        return JSONResponse(content={
            "district": district,
            "total": len(results),
            "missing_location": empty_count,
            "listings": results,
        })
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Scrape test failed for %s: %s", district, exc)
        raise HTTPException(status_code=500, detail=f"Scrape test failed: {exc}")


_SALARY_GEMINI_PROMPT = """Extract all teacher salary schedules from this PDF.

CRITICAL — if this document covers MULTIPLE school years (e.g. a multi-year CBA covering 2024-2025, 2025-2026, and 2026-2027), extract EACH year as a separate entry. If only one year is present, return a "years" array with exactly one element. Order entries chronologically.

Return a JSON object with EXACTLY this structure — no extra keys, no markdown, no explanation:
{
  "district_name": "Full official district name as shown in the document",
  "years": [
    {
      "school_year": "e.g. 2025-2026",
      "schedule": [
        [0, "BA", 55000],
        [0, "MA", 58000]
      ],
      "extraction_flags": {
        "salary_table_pages": [4, 5],
        "employee_classification": "Certified/Licensed Classroom Teacher",
        "document_status": "Adopted",
        "effective_date": "",
        "board_approval_date": "",
        "confidence": "high",
        "concerns": ""
      }
    }
  ]
}

Rules:
- schedule rows are compact 3-element arrays: [experience_years, "education_lane", salary_amount]
  e.g. [0,"BA",55000] — NOT objects. This compact format is REQUIRED to fit all rows in the output.
- experience_years: integer (start at 0 or 1 depending on the document — use whatever the table shows)
- education_lane: normalize to the canonical name where unambiguous. Supported canonical names: BA, BA+12, BA+15, BA+18, BA+24, BA+27, BA+30, BA+36, BA+45, BA+60, BA+90, MA, MA+15, MA+18, MA+24, MA+30, MA+45, MA+60, MA+90, PhD, EdD, DOC, EdS. Text aliases must be normalized: "Bachelors"/"Bachelor's"/"Bachelor of Arts" → "BA"; "Masters"/"Master's"/"Master of Education" → "MA"; "Doctorate"/"Doctor" → "DOC"; "Ph.D."/"Ph.D" → "PhD"; "Ed.D."/"Ed.D" → "EdD"; "Ed.S."/"Ed.S" → "EdS". Credit-hour lanes must use the canonical format "BA+N" or "MA+N" (e.g. "BA + 18 semester hours" → "BA+18", "Masters + 30 credits" → "MA+30"). For credit-hour lanes not in the supported set (e.g. "BA+75", "MA+75"), use the exact numeric label from the document in the same format — do not guess a mapping.
- salary_amount: integer dollars only, no decimals or symbols
- CRITICAL: Extract EVERY row and EVERY column from the table — do NOT stop early. If the table has 30 steps, return all 30. If it has a DOC/Doctorate/PhD column, that column MUST be included.
- CRITICAL: The rightmost columns (Doctorate/DOC/PhD/EdD) are often missed — always include them.
- Extract ALL rows from ALL lanes and ALL steps shown in each year's schedule
- SALARY FLOOR RULE: If the document mentions a "salary floor", "minimum salary", or "base guarantee" as a note or footnote (not as a numbered row in the grid), do NOT add it as a step-0 row. Record it in extraction_flags.concerns instead (e.g. "Salary floor: $62,500"). Only add step 0 if the table itself has an explicit row labelled "0" or "Year 0".
- salary_table_pages: list of 1-based PDF page numbers where the salary grid appears. If it spans two pages, return both (e.g. [4, 5]). Use [] only if you cannot determine the page numbers.
- employee_classification: "Certified/Licensed Classroom Teacher" for the standard teacher schedule, or the exact group name if it is another employee category.
- document_status: "Adopted" / "Approved" / "Ratified" / "Proposed" / "Unknown"
- effective_date: YYYY-MM-DD when this schedule took effect, or empty string
- board_approval_date: YYYY-MM-DD when the board approved it, or empty string
- confidence: "high" / "medium" / "low"
- concerns: one-sentence note about anything uncertain, or empty string
- CRITICAL: Return ONLY the JSON object above. No markdown fences, no commentary, no keys outside the structure shown.
- CRITICAL: Output COMPACT/MINIFIED JSON — no spaces after colons or commas, no indentation, no newlines between fields. Every byte saved means more rows fit within the output limit.
"""

_SALARY_GEMINI_DOC_PROMPT = """This salary schedule PDF has a Doctorate/DOC/PhD/EdD column that was missed in a previous extraction.

Find the rightmost education lane column in the salary table (it may be labelled DOC, Doctorate, Ph.D., EdD, or similar).

Return ONLY this compact JSON — no markdown, no explanation:
{"lane_name":"DOC","rows":[[0,71052],[1,72073],[2,73837]]}

Rules:
- lane_name: exact column header from the document (e.g. "DOC", "Doctorate", "PhD")
- rows: compact 2-element arrays [experience_years, salary_amount]
- salary_amount: integer dollars only
- Include ALL experience year rows shown in the column
- CRITICAL: Return ONLY the JSON object. No markdown fences, no extra keys.
- CRITICAL: Output COMPACT/MINIFIED JSON — no spaces after colons or commas.
"""

_DOC_LANE_MARKERS = {"doc", "phd", "edd", "doctorate", "dr."}


def _pdf_table_hint(pdf_bytes: bytes) -> str:
    """Use pdfplumber to detect the salary table dimensions and return a hint string.

    Handles multi-page tables by merging consecutive pages that appear to be
    continuations of the same table (same column count, no re-appearing header).

    Returns a short string like:
      'HINT: The salary table has 30 rows (steps 1–30) with 13 education-lane columns: BA, BA20, …'

    Returns empty string if pdfplumber isn't available or extraction fails.
    """
    try:
        import io
        import pdfplumber  # type: ignore

        def _is_numeric(val) -> bool:
            try:
                int(str(val or "").strip().replace(",", ""))
                return True
            except (ValueError, TypeError):
                return False

        def _col_count(table) -> int:
            return len(table[0]) if table else 0

        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            # Collect all tables from all pages with their page index
            page_tables: list[tuple[int, list]] = []
            for page_idx, page in enumerate(pdf.pages):
                for tbl in (page.extract_tables() or []):
                    if tbl and len(tbl) >= 3:
                        page_tables.append((page_idx, tbl))

            if not page_tables:
                return ""

            # Find the "anchor" table — the one with the most numeric data cells
            def _numeric_density(tbl) -> float:
                flat = [c for row in tbl[1:] for c in row]
                if not flat:
                    return 0.0
                return sum(1 for c in flat if _is_numeric(c)) / len(flat)

            anchor_idx, anchor_tbl = max(page_tables, key=lambda pt: _numeric_density(pt[1]))
            anchor_cols = _col_count(anchor_tbl)
            headers = [str(h or "").strip() for h in anchor_tbl[0]]

            # Merge continuation pages: same column count, first row looks like
            # data (not a repeated header), and appears on the next page.
            merged_data_rows = list(anchor_tbl[1:])
            seen_page_idxs = {anchor_idx}

            for page_idx, tbl in sorted(page_tables, key=lambda pt: pt[0]):
                if page_idx in seen_page_idxs:
                    continue
                if _col_count(tbl) != anchor_cols:
                    continue
                # Skip if the first data row looks like a repeated header
                first_data = tbl[1] if len(tbl) > 1 else tbl[0]
                if not any(_is_numeric(c) for c in first_data):
                    continue
                # Only merge if adjacent page or immediately after anchor
                if abs(page_idx - anchor_idx) <= 2:
                    merged_data_rows.extend(tbl[1:])
                    seen_page_idxs.add(page_idx)

            # Extract step numbers from the first column
            steps = []
            for row in merged_data_rows:
                try:
                    steps.append(int(str(row[0] or "").strip().replace(",", "")))
                except (ValueError, TypeError):
                    pass

            if not steps:
                return ""

            step_min, step_max = min(steps), max(steps)
            lane_headers = [h for h in headers[1:] if h]
            n_pages = len(seen_page_idxs)
            page_note = f" (spanning {n_pages} PDF pages)" if n_pages > 1 else ""

            hint = (
                f"HINT: pdfplumber detected the salary table has {len(merged_data_rows)} rows "
                f"(steps {step_min}–{step_max}) with {len(lane_headers)} education-lane columns: "
                f"{', '.join(lane_headers[:16])}{'…' if len(lane_headers) > 16 else ''}{page_note}. "
                f"Extract ALL {len(merged_data_rows)} rows across ALL {len(lane_headers)} lanes — "
                f"do NOT stop before step {step_max}."
            )
            return hint
    except Exception:
        return ""


# Keys allowed in the Gemini response.
_GEMINI_TOP_KEYS = {"district_name", "years"}
_GEMINI_YEAR_KEYS = {"school_year", "schedule", "extraction_flags"}
_GEMINI_SCHEDULE_KEYS = {"experience_years", "education_lane", "salary_amount"}
_GEMINI_FLAGS_KEYS = {
    "salary_table_pages", "employee_classification", "document_status",
    "effective_date", "board_approval_date", "confidence", "concerns",
}


def _sanitize_year_entry(entry: dict) -> dict:
    cleaned = {k: v for k, v in entry.items() if k in _GEMINI_YEAR_KEYS}
    if "schedule" in cleaned and isinstance(cleaned["schedule"], list):
        sanitized = []
        for row in cleaned["schedule"]:
            if isinstance(row, list) and len(row) >= 3:
                sanitized.append(row)  # compact [y, lane, salary] array — pass through
            elif isinstance(row, dict):
                sanitized.append({k: v for k, v in row.items() if k in _GEMINI_SCHEDULE_KEYS})
        cleaned["schedule"] = sanitized
    if "extraction_flags" in cleaned and isinstance(cleaned["extraction_flags"], dict):
        cleaned["extraction_flags"] = {k: v for k, v in cleaned["extraction_flags"].items() if k in _GEMINI_FLAGS_KEYS}
    return cleaned


def _sanitize_gemini_response(raw: dict) -> dict:
    """Strip any keys Gemini added outside the expected schema.

    Handles both new multi-year format {years: [...]} and legacy {school_year: ...}.
    """
    # Legacy single-year format — wrap so the rest of the code only deals with years[]
    if "years" not in raw and "school_year" in raw:
        raw = {"district_name": raw.get("district_name", ""), "years": [raw]}

    cleaned = {k: v for k, v in raw.items() if k in _GEMINI_TOP_KEYS}

    if "years" in cleaned and isinstance(cleaned["years"], list):
        cleaned["years"] = [_sanitize_year_entry(e) for e in cleaned["years"] if isinstance(e, dict)]

    extra = set(raw.keys()) - _GEMINI_TOP_KEYS
    if extra:
        logger.warning("Gemini response contained unexpected keys (stripped): %s", extra)

    return cleaned


def _close_truncated_json(text: str) -> "str | None":
    """Try to close a truncated JSON string (e.g. Gemini hit its output token limit).

    Tracks bracket/brace depth and open strings, then appends the minimum
    closing characters needed to produce syntactically complete JSON.
    Returns the closed string, or None if the text already appears complete.
    """
    stack: list = []
    in_string = False
    escaped = False
    for ch in text:
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_string:
            escaped = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]" and stack:
            stack.pop()
    if not stack:
        return None  # already structurally complete
    body = text.rstrip()
    if in_string:
        body += '"'
        body = body.rstrip()
    if body.endswith(","):
        body = body[:-1].rstrip()
    return body + "".join(reversed(stack))


def _parse_gemini_json(text: str, sidecar_path: "Path | None" = None,
                       _truncated_out: "list | None" = None) -> dict:
    """Parse Gemini JSON output, recovering from common malformations.

    Cleanup steps applied before json.loads():
      1. Strip markdown fences (```json … ```)
      2. Remove trailing commas before ] or }
    If json.loads() still fails, retry up to 20 times by escaping the
    unescaped quote at the exact error position (json.JSONDecodeError.pos).
    On final failure: write a .raw.txt sidecar (if sidecar_path given) and
    raise ValueError with line/col context so we can see what Gemini returned.
    """
    import re as _re
    original = text
    text = text.strip()

    # 1. Strip markdown fences
    text = _re.sub(r"^```(?:json)?\s*\n?", "", text, flags=_re.IGNORECASE)
    text = _re.sub(r"\n?```\s*$", "", text)
    text = text.strip()

    # 2. Remove trailing commas before ] or }
    text = _re.sub(r",(\s*[}\]])", r"\1", text)

    # 3. Try to parse; on JSONDecodeError near an unescaped quote, escape it and retry.
    # Strategy: if the error is at a `"`, escape it directly. Otherwise, scan backwards
    # through any whitespace to find the nearest unescaped `"` — JSON parsers skip
    # whitespace before reporting "Expecting ',' delimiter", so the rogue quote may be
    # 1-N chars before exc.pos.
    attempt = text
    first_exc: "json.JSONDecodeError | None" = None
    for _ in range(21):  # 1 initial attempt + up to 20 quote-escape retries
        try:
            return json.loads(attempt)
        except json.JSONDecodeError as exc:
            if first_exc is None:
                first_exc = exc
            pos = exc.pos
            if pos < len(attempt) and attempt[pos] == '"' and (pos == 0 or attempt[pos - 1] != "\\"):
                # Error landed directly on the rogue quote
                attempt = attempt[:pos] + '\\"' + attempt[pos + 1:]
            else:
                # Scan backwards past whitespace for the nearest unescaped quote
                lb = pos - 1
                while lb > 0 and attempt[lb] in " \t\r\n":
                    lb -= 1
                if attempt[lb] == '"' and (lb == 0 or attempt[lb - 1] != "\\"):
                    attempt = attempt[:lb] + '\\"' + attempt[lb + 1:]
                else:
                    break  # no fixable quote found; stop retrying

    # ── Extra data after valid JSON (Gemini appended text/brackets) ─────────
    if first_exc and "extra data" in (first_exc.msg or "").lower():
        try:
            result, _ = json.JSONDecoder().raw_decode(attempt)
            logger.warning("[Gemini] Extra data after JSON ignored — extracted first valid object")
            return result
        except json.JSONDecodeError:
            pass

    # ── Last resort: close truncated JSON (Gemini hit output token limit) ─────
    closed = _close_truncated_json(attempt)
    if closed:
        try:
            result = json.loads(closed)
            logger.warning("[Gemini] Repaired truncated JSON response — some trailing data may be missing")
            if _truncated_out is not None:
                _truncated_out.append(True)
            return result
        except json.JSONDecodeError:
            # closed is still invalid (e.g. truncated after ':' → "salary_amount":})
            # Strip backward to the last ',' to drop the incomplete trailing entry
            for i in range(len(attempt) - 1, max(0, len(attempt) - 500), -1):
                if attempt[i] == ",":
                    reclosed = _close_truncated_json(attempt[:i])
                    if reclosed:
                        try:
                            result = json.loads(reclosed)
                            logger.warning("[Gemini] Repaired truncated JSON (stripped incomplete trailing entry)")
                            if _truncated_out is not None:
                                _truncated_out.append(True)
                            return result
                        except json.JSONDecodeError:
                            continue
            pass

    # ── All recovery attempts failed ─────────────────────────────────────────
    if sidecar_path is not None:
        try:
            Path(sidecar_path).write_text(original, encoding="utf-8", errors="replace")
            logger.error("[Gemini] Raw response saved to: %s", sidecar_path)
        except Exception as _se:
            logger.warning("[Gemini] Could not save raw response to %s: %s", sidecar_path, _se)

    exc = first_exc  # type: ignore[assignment]
    lines = text.splitlines()
    ctx: list[str] = []
    if exc.lineno and 1 <= exc.lineno <= len(lines):
        lo, hi = max(0, exc.lineno - 3), min(len(lines), exc.lineno + 2)
        for i in range(lo, hi):
            marker = ">>>" if i == exc.lineno - 1 else "   "
            ctx.append(f"  {marker} {i + 1}: {lines[i]}")
    raise ValueError(
        f"Gemini JSON parse error at line {exc.lineno}, col {exc.colno}: {exc.msg}\n"
        + ("\n".join(ctx) + "\n" if ctx else "")
        + f"--- raw (first 400 chars) ---\n{original[:400]}"
    ) from exc


def _run_salary_gemini(pdf_bytes: bytes, filename: str, sidecar_path: "Path | None" = None, progress_cb=None) -> dict:
    """Upload PDF bytes to Gemini, extract salary data, return raw parsed dict.

    Runs synchronously — call via run_in_threadpool from async context.
    """
    import tempfile
    import time

    try:
        from google import genai
        from google.genai import types
    except ImportError:
        raise HTTPException(status_code=503, detail="google-genai package not installed on server.")

    api_key = os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        raise HTTPException(status_code=503, detail="GOOGLE_API_KEY not configured.")

    client = genai.Client(api_key=api_key)

    # Write to temp file (Gemini SDK requires a file path)
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
        tmp.write(pdf_bytes)
        tmp_path = Path(tmp.name)

    try:
        uploaded = client.files.upload(
            file=str(tmp_path),
            config=types.UploadFileConfig(
                mime_type="application/pdf",
                display_name=filename,
            ),
        )

        def _state_name(f) -> str:
            """Return state as string regardless of whether it's an enum or str."""
            s = f.state
            return s.name if hasattr(s, "name") else str(s)

        max_wait = 120
        start = time.time()
        while _state_name(uploaded) == "PROCESSING":
            if time.time() - start > max_wait:
                raise RuntimeError("Gemini file processing timed out.")
            time.sleep(3)
            uploaded = client.files.get(name=uploaded.name)

        state = _state_name(uploaded)
        if state != "ACTIVE":
            raise RuntimeError(f"Gemini processing failed: {state}")

        if progress_cb:
            progress_cb("📊 Extracting salary grid…")

        def _call_gemini(prompt: str, max_tokens: int = 32768) -> str:
            """Call Gemini with retry on 429. Returns response text."""
            last_exc = None
            for attempt_num in range(4):
                if attempt_num > 0:
                    wait = 15 * (2 ** (attempt_num - 1))
                    logger.warning("[Gemini] 429 — retrying in %ds (attempt %d/4)", wait, attempt_num + 1)
                    time.sleep(wait)
                try:
                    resp = client.models.generate_content(
                        model="gemini-2.5-flash",
                        contents=[uploaded, prompt],
                        config=types.GenerateContentConfig(
                            response_mime_type="application/json",
                            max_output_tokens=max_tokens,
                            # Disable thinking tokens — extraction tasks don't benefit
                            # from reasoning and thinking eats into the output budget.
                            thinking_config=types.ThinkingConfig(thinking_budget=0),
                        ),
                    )
                    return resp.text
                except Exception as exc:
                    last_exc = exc
                    if "429" in str(exc) or "RESOURCE_EXHAUSTED" in str(exc):
                        continue
                    raise
            raise RuntimeError(f"Gemini still rate-limited after 4 attempts: {last_exc}")

        # Pre-extract table dimensions with pdfplumber to anchor the prompt
        table_hint = _pdf_table_hint(pdf_bytes)
        if table_hint:
            logger.info("[Gemini] pdfplumber hint: %s", table_hint)

        main_prompt = _SALARY_GEMINI_PROMPT
        if table_hint:
            main_prompt = main_prompt.rstrip() + f"\n\n{table_hint}\n"

        try:
            # ── Main extraction pass ──────────────────────────────────────────
            _truncated = []  # set to [True] by _parse_gemini_json on truncation recovery
            result = _sanitize_gemini_response(
                _parse_gemini_json(_call_gemini(main_prompt), sidecar_path, _truncated_out=_truncated)
            )
            _was_truncated = bool(_truncated)

            if progress_cb:
                progress_cb("🔎 Checking for missing columns…")

            # ── Second pass: catch missing DOC/Doctorate column ───────────────
            for year_entry in (result.get("years") or []):
                schedule = year_entry.get("schedule") or []
                extracted_lanes = set()
                for row in schedule:
                    lane = row[1] if isinstance(row, list) else row.get("education_lane", "")
                    extracted_lanes.add(str(lane).lower())

                has_doc = any(
                    any(m in lane for m in _DOC_LANE_MARKERS)
                    for lane in extracted_lanes
                )
                if not has_doc:
                    logger.info("[Gemini] DOC column missing — running follow-up extraction pass")
                    try:
                        time.sleep(2)
                        doc_text = _call_gemini(_SALARY_GEMINI_DOC_PROMPT, max_tokens=4096)
                        doc_data = json.loads(doc_text)
                        lane_name = str(doc_data.get("lane_name") or "DOC").strip()
                        doc_rows = doc_data.get("rows") or []
                        if doc_rows:
                            for r in doc_rows:
                                if isinstance(r, list) and len(r) >= 2:
                                    schedule.append([int(r[0]), lane_name, int(r[1])])
                            year_entry["schedule"] = schedule
                            logger.info("[Gemini] Added %d DOC rows (%s)", len(doc_rows), lane_name)
                    except Exception as exc:
                        logger.warning("[Gemini] DOC follow-up failed: %s", exc)

            if progress_cb:
                progress_cb("✅ Verifying row completeness…")

            # ── Third pass: catch missing bottom rows ─────────────────────────
            # If pdfplumber detected more steps than Gemini extracted, request the gap.
            if table_hint:
                import re as _re

                def _parse_gap_response(text: str) -> list:
                    """Parse the compact gap-row JSON, handling markdown fences and
                    multiple possible key names / full nested format."""
                    cleaned = text.strip()
                    for fence in ("```json", "```JSON", "```"):
                        if cleaned.startswith(fence):
                            cleaned = cleaned[len(fence):].lstrip()
                    if cleaned.endswith("```"):
                        cleaned = cleaned[:-3].rstrip()
                    data = json.loads(cleaned)
                    # Compact format: {"rows": [[step, lane, salary], ...]}
                    rows = data.get("rows") or data.get("schedule") or []
                    # Full nested format: {"years": [{"schedule": [...]}]}
                    if not rows and data.get("years"):
                        for ye in (data["years"] or []):
                            rows.extend(ye.get("schedule") or [])
                    return rows

                m = _re.search(r"steps (\d+)[–\-](\d+)", table_hint)
                if m:
                    expected_max = int(m.group(2))
                    for year_entry in (result.get("years") or []):
                        schedule = year_entry.get("schedule") or []
                        if not schedule:
                            continue

                        def _sched_max(sched):
                            return max(
                                (r[0] if isinstance(r, list) else r.get("experience_years", 0))
                                for r in sched
                            )

                        extracted_max = _sched_max(schedule)
                        if extracted_max >= expected_max:
                            continue

                        # Collect context so the prompt is precise
                        extracted_steps = sorted(set(
                            (r[0] if isinstance(r, list) else r.get("experience_years", 0))
                            for r in schedule
                        ))
                        lane_names = sorted(set(
                            (str(r[1]) if isinstance(r, list) else str(r.get("education_lane", "")))
                            for r in schedule
                        ))

                        # If truncation recovery was used, back off by 1 —
                        # the last extracted row may be incomplete/wrong
                        missing_from = max(1, extracted_max - (1 if _was_truncated else 0))
                        logger.info(
                            "[Gemini] Missing rows detected: extracted up to step %d, expected %d — requesting steps %d–%d",
                            extracted_max, expected_max, missing_from, expected_max,
                        )

                        for gap_attempt in range(2):   # try up to twice
                            gap_prompt = (
                                f"This salary schedule PDF has already been partially extracted.\n"
                                f"Steps already captured: {extracted_steps}.\n"
                                f"Education lane names already identified: {lane_names}.\n\n"
                                f"The salary table CONTINUES past step {extracted_max} — it goes all the way to step {expected_max}.\n"
                                f"Extract ONLY the rows for steps {missing_from} through {expected_max}.\n"
                                f"Use EXACTLY these lane names (match spelling and capitalisation): {lane_names}\n\n"
                                f"Return ONLY this compact JSON — no markdown fences, no explanation:\n"
                                f'{{\"rows\":[[{missing_from},\"{lane_names[0] if lane_names else "BA"}\",62000]]}}\n\n'
                                f"Rules:\n"
                                f"- rows: compact 3-element arrays [experience_step, \"lane_name\", salary_amount]\n"
                                f"- Include ALL lanes for EVERY step from {missing_from} to {expected_max}\n"
                                f"- salary_amount: integer dollars, no commas\n"
                                f"- CRITICAL: Return ONLY the JSON object."
                            )
                            try:
                                time.sleep(2)
                                gap_text = _call_gemini(gap_prompt, max_tokens=8192)
                                gap_rows = _parse_gap_response(gap_text)
                                if gap_rows:
                                    added = 0
                                    for r in gap_rows:
                                        if isinstance(r, list) and len(r) >= 3:
                                            schedule.append(r)
                                            added += 1
                                        elif isinstance(r, dict) and "experience_years" in r:
                                            schedule.append(r)
                                            added += 1
                                    year_entry["schedule"] = schedule
                                    logger.info("[Gemini] Gap pass %d: added %d rows (steps %d–%d)",
                                                gap_attempt + 1, added, missing_from, expected_max)
                                    # Check if we still have a gap
                                    new_max = _sched_max(schedule)
                                    if new_max >= expected_max:
                                        break  # done
                                    # Still short — update missing_from and retry
                                    missing_from = max(1, new_max)
                                    logger.info("[Gemini] Still missing steps after gap pass %d (max=%d); retrying…",
                                                gap_attempt + 1, new_max)
                                else:
                                    logger.warning("[Gemini] Gap pass %d returned no rows", gap_attempt + 1)
                                    break
                            except Exception as exc:
                                logger.warning("[Gemini] Gap row pass %d failed: %s", gap_attempt + 1, exc)
                                break

            return result
        finally:
            try:
                client.files.delete(name=uploaded.name)
            except Exception:
                pass
    finally:
        tmp_path.unlink(missing_ok=True)


def _annotate_salary_rows(rows: list, overrides: dict = None) -> list:
    """Attach a per-row validation object to every row in the grid.

    Returns a new list of dicts with a 'validation' key added to each row:
      {"status": "ok"|"error"|"warning"|"verified", "type": str|None, "msg": str|None}

    Priority order: verified > monotonic error > range error/warning > ok
    """
    if overrides is None:
        overrides = {}

    # Pre-build per-lane sorted step list for monotonicity lookups
    by_lane: dict = {}
    for r in rows:
        by_lane.setdefault(r["education_lane"], []).append(
            (r["experience_years"], r["salary_amount"])
        )
    for lane in by_lane:
        by_lane[lane].sort()

    # (lane, exp) → (prev_exp, prev_salary)
    prev_map: dict = {}
    for lane, steps in by_lane.items():
        for i in range(1, len(steps)):
            exp, _ = steps[i]
            prev_exp, prev_sal = steps[i - 1]
            prev_map[(lane, exp)] = (prev_exp, prev_sal)

    annotated = []
    for r in rows:
        lane = r["education_lane"]
        step = r["experience_years"]
        amt = r["salary_amount"]
        key = f"{lane}_{step}"

        if key in overrides:
            note = overrides[key].get("note", "") or ""
            validation = {
                "status": "verified",
                "type": "override",
                "msg": f"Manually verified.{(' ' + note) if note else ''}",
            }
        elif (lane, step) in prev_map:
            prev_exp, prev_sal = prev_map[(lane, step)]
            if amt < prev_sal:
                validation = {
                    "status": "error",
                    "type": "monotonic",
                    "msg": f"Step {step} (${amt:,}) < Step {prev_exp} (${prev_sal:,}) — salary decreased",
                }
            else:
                ceiling = SALARY_MAX
                floor = SALARY_MIN
                if amt > ceiling:
                    validation = {
                        "status": "error",
                        "type": "range",
                        "msg": f"${amt:,} exceeds ceiling ${ceiling:,} for {lane} step {step}",
                    }
                elif amt < floor:
                    validation = {
                        "status": "error",
                        "type": "range",
                        "msg": f"${amt:,} below floor ${floor:,} for {lane} step {step}",
                    }
                else:
                    validation = {"status": "ok", "type": None, "msg": None}
        else:
            ceiling = SALARY_MAX
            floor = SALARY_MIN
            if amt > ceiling:
                validation = {
                    "status": "error",
                    "type": "range",
                    "msg": f"${amt:,} exceeds ceiling ${ceiling:,} for {lane} step {step}",
                }
            elif amt < floor:
                validation = {
                    "status": "error",
                    "type": "range",
                    "msg": f"${amt:,} below floor ${floor:,} for {lane} step {step}",
                }
            else:
                validation = {"status": "ok", "type": None, "msg": None}

        annotated.append({**r, "validation": validation})

    return annotated


def _audit_salary_rows(rows: list, region: str = "", overrides: dict = None) -> dict:
    """Auditor — returns {status, issues, warnings, stats}.

    *issues*   → hard blocks (import disabled until resolved)
    *warnings* → soft flags (import allowed, human should review)
    *overrides*→ dict of {lane_step: {verified, note}} that silence specific flags.
                 E.g. {"PhD_35": {"verified": True, "note": "Confirmed pg.12"}}
    """
    if overrides is None:
        overrides = {}

    if not rows:
        return {"status": "NEEDS_REVIEW", "issues": ["No rows extracted"], "warnings": [], "stats": {}}

    salaries = [r["salary_amount"] for r in rows]
    lanes = sorted(set(r["education_lane"] for r in rows), key=_lane_sort_key)
    experiences = sorted(set(r["experience_years"] for r in rows))
    issues = []
    warnings = []

    # Hard check: values outside context-aware bounds
    for r in rows:
        override_key = f"{r['education_lane']}_{r['experience_years']}"
        if override_key in overrides:
            continue  # Manually verified — skip
        ceiling = SALARY_MAX
        floor = SALARY_MIN
        amt = r["salary_amount"]
        if amt < floor or amt > ceiling:
            issues.append({
                "key": override_key,
                "lane": r["education_lane"],
                "step": r["experience_years"],
                "message": (
                    f"Out of bounds: {r['education_lane']} step {r['experience_years']} "
                    f"= ${amt:,} (expected ${floor:,}–${ceiling:,})"
                ),
            })

    # Hard check: monotonicity — each step must be >= previous step in same lane
    by_lane: dict = {}
    for r in rows:
        by_lane.setdefault(r["education_lane"], []).append((r["experience_years"], r["salary_amount"]))

    for lane, steps in by_lane.items():
        sorted_steps = sorted(steps)

        # Detect salary-floor pattern: step 0 is higher than steps 1–3, but
        # steps 1–N are themselves monotonically increasing. This is a real
        # district policy (e.g. Adams 12 $60,320 floor) — not an extraction error.
        # Suppress non-monotonic flags that are solely caused by the floor step.
        floor_step_val = None
        if len(sorted_steps) >= 3:
            s0_exp, s0_sal = sorted_steps[0]
            s1_exp, s1_sal = sorted_steps[1]
            s2_exp, s2_sal = sorted_steps[2]
            rest_monotonic = all(
                sorted_steps[i][1] <= sorted_steps[i + 1][1]
                for i in range(1, len(sorted_steps) - 1)
            )
            if s0_sal > s1_sal and s1_sal <= s2_sal and rest_monotonic:
                floor_step_val = s0_exp  # mark this step as a salary-floor anchor

        for a, b in zip(sorted_steps, sorted_steps[1:]):
            override_key = f"{lane}_{b[0]}"
            if override_key in overrides:
                continue
            if b[1] < a[1]:
                # Suppress if the only reason is the salary-floor step
                if floor_step_val is not None and a[0] == floor_step_val:
                    continue
                issues.append({
                    "key": override_key,
                    "lane": lane,
                    "step": b[0],
                    "message": (
                        f"Non-monotonic: {lane} step {b[0]} (${b[1]:,}) < step {a[0]} (${a[1]:,})"
                    ),
                })

    # Hard check: completeness (schedule-level — no per-cell key)
    expected = len(lanes) * len(experiences)
    completeness = len(rows) / expected if expected else 1.0
    if completeness < 0.80:
        issues.append({
            "key": None,
            "lane": None,
            "step": None,
            "message": f"Only {completeness:.0%} complete ({len(rows)}/{expected} expected cells)",
        })

    # Soft check: anchor range for Year-0 BA salary by region
    _ANCHOR_RANGES = {
        "Denver Metro":    (40_000, 65_000),
        "Chicago Suburbs": (44_000, 75_000),
        "Boston Metro":    (48_000, 78_000),
    }
    anchor_range = _ANCHOR_RANGES.get(region)
    if anchor_range:
        ba_step0 = next(
            (r["salary_amount"] for r in rows
             if r["education_lane"].upper() in ("BA", "BACHELOR'S", "BA/BS")
             and r["experience_years"] == 0),
            None,
        )
        if ba_step0 is not None:
            lo, hi = anchor_range
            if not (lo <= ba_step0 <= hi):
                warnings.append(
                    f"BA step 0 (${ba_step0:,}) outside expected {region} range "
                    f"(${lo:,}–${hi:,}). Verify against PDF."
                )

    # Also return flat message strings for backward compatibility
    issue_messages = [i["message"] for i in issues]

    return {
        "status": "NEEDS_REVIEW" if issues else "OK",
        "issues": issue_messages,
        "issue_objects": issues,
        "warnings": warnings,
        "stats": {
            "total_rows": len(rows),
            "lanes": lanes,
            "max_experience": max(experiences) if experiences else 0,
            "min_salary": min(salaries),
            "max_salary": max(salaries),
            "completeness_pct": round(completeness * 100, 1),
        },
    }


# =============================================================================
# ### SALARY WIZARD ###
# Gemini PDF extraction pipeline + admin review/import endpoints.
# /api/admin/salary-wizard  /api/admin/salary-wizard/import
# /api/admin/salary-wizard/district/{name}  /api/admin/cba-rules-extract
# /api/admin/salary-coverage  /api/admin/salary-history/{district}
# Extraction jobs tracked in _extract_jobs (in-memory, lost on restart).
# =============================================================================

_extract_jobs: dict[str, dict] = {}


@app.post("/api/admin/salary-wizard")
async def salary_wizard_extract(
    request: Request,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
):
    """Upload a salary schedule PDF, start async Gemini extraction, return {job_id}."""
    _check_admin_key(request)

    if not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported.")

    pdf_bytes = await file.read()
    if len(pdf_bytes) > 20 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="PDF must be under 20 MB.")

    # Persist the PDF so the audit UI can link directly to pay-relevant pages.
    pdf_key = hashlib.md5(pdf_bytes).hexdigest()
    pdf_storage_path = _WIZARD_PDF_DIR / f"{pdf_key}.pdf"
    if not pdf_storage_path.exists():
        pdf_storage_path.write_bytes(pdf_bytes)
    sidecar_path = _WIZARD_PDF_DIR / f"{pdf_key}.raw.txt"

    filename = file.filename
    job_id = _uuid.uuid4().hex[:10]
    _extract_jobs[job_id] = {"status": "running", "progress": "📤 Uploading to Gemini…", "result": None, "error": None}

    async def _run():
        try:
            def _cb(msg: str):
                _extract_jobs[job_id]["progress"] = msg

            raw = await run_in_threadpool(_run_salary_gemini, pdf_bytes, filename, sidecar_path, _cb)

            _extract_jobs[job_id]["progress"] = "🏁 Wrapping up…"

            district_name = raw.get("district_name", "").strip()
            year_entries = raw.get("years") or []
            all_years = [e.get("school_year", "") for e in year_entries if e.get("school_year")]

            fn_district, fn_year = _parse_filename_hint(filename)
            if fn_district:
                normalized = _normalize_district_name(fn_district)
                district_name = normalized or fn_district
                logger.info("Filename hint: district=%r → normalized=%r, year=%r", fn_district, district_name, fn_year)

            region = ""
            try:
                with db._cursor() as _cur:
                    _cur.execute("SELECT region FROM districts WHERE LOWER(name) = LOWER(%s)", (district_name,))
                    _row = _cur.fetchone()
                    if _row:
                        region = _row[0] or ""
            except Exception as exc:
                # Non-fatal: region defaults to "" but salary audit rules may be wrong
                logger.warning("Failed to load district region for %s: %s", district_name, exc)

            overrides = {}
            if district_name:
                try:
                    overrides = await run_in_threadpool(db.get_audit_overrides, district_name)
                except Exception as exc:
                    # Non-fatal: overrides default to {} but salary adjustments will be skipped
                    logger.warning("Failed to load audit overrides for %s: %s", district_name, exc)

            def _build_year(entry: dict) -> dict:
                sy = entry.get("school_year", "")
                rows: list[dict] = []
                for item in (entry.get("schedule") or []):
                    try:
                        if isinstance(item, list) and len(item) >= 3:
                            exp_yr, edu_lane, sal_amt = item[0], item[1], item[2]
                        elif isinstance(item, dict):
                            exp_yr = item["experience_years"]
                            edu_lane = item["education_lane"]
                            sal_amt = item["salary_amount"]
                        else:
                            continue
                        rows.append({
                            "district_name": district_name,
                            "school_year": sy,
                            "experience_years": int(exp_yr),
                            "education_lane": _normalize_lane_name(str(edu_lane)),
                            "salary_amount": int(sal_amt),
                        })
                    except (KeyError, ValueError, TypeError, IndexError):
                        pass
                rules = {"max_entry_experience": None, "stipends": {}, "notes": ""}
                raw_flags = entry.get("extraction_flags") or {}
                extraction_flags = {
                    "salary_table_pages": [int(p) for p in (raw_flags.get("salary_table_pages") or []) if str(p).isdigit()],
                    "employee_classification": str(raw_flags.get("employee_classification") or "").strip(),
                    "document_status": str(raw_flags.get("document_status") or "Unknown").strip(),
                    "effective_date": str(raw_flags.get("effective_date") or "").strip(),
                    "board_approval_date": str(raw_flags.get("board_approval_date") or "").strip(),
                    "confidence": str(raw_flags.get("confidence") or "high").strip(),
                    "concerns": str(raw_flags.get("concerns") or "").strip(),
                }
                return {
                    "school_year": sy,
                    "schedule": rows,
                    "rules": rules,
                    "audit": _audit_salary_rows(rows, region=region, overrides=overrides),
                    "extraction_flags": extraction_flags,
                }

            year_schedules = [_build_year(e) for e in year_entries]

            primary = None
            if fn_year:
                primary = next((y for y in year_schedules if y["school_year"] == fn_year), None)
                if primary is None and year_schedules:
                    stub = dict(year_schedules[-1]) if year_schedules else {"schedule": [], "rules": {}, "audit": {}, "extraction_flags": {}}
                    stub["school_year"] = fn_year
                    year_schedules.append(stub)
                    primary = stub
            if primary is None:
                primary = next((y for y in year_schedules if y["school_year"] == _CURRENT_SCHOOL_YEAR), None)
            if primary is None and year_schedules:
                primary = year_schedules[-1]
            primary = primary or {"school_year": "", "schedule": [], "rules": {}, "audit": {}, "extraction_flags": {}}

            _extract_jobs[job_id]["status"] = "done"
            _extract_jobs[job_id]["result"] = {
                "district_name": district_name,
                "school_year": primary["school_year"],
                "all_years": all_years,
                "schedule": primary["schedule"],
                "rules": primary["rules"],
                "extraction_flags": primary["extraction_flags"],
                "pdf_key": pdf_key,
                "source_file": filename,
                "audit": primary["audit"],
                "year_schedules": year_schedules,
            }
        except Exception as exc:
            logger.error("Gemini salary extraction failed: %s", exc)
            _extract_jobs[job_id]["status"] = "error"
            _extract_jobs[job_id]["error"] = str(exc)

    background_tasks.add_task(_run)
    return JSONResponse({"job_id": job_id})


@app.get("/api/admin/salary-wizard/job/{job_id}")
async def salary_wizard_job_status(job_id: str, request: Request):
    """Poll the status of an async salary extraction job."""
    _check_admin_key(request)
    job = _extract_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return JSONResponse(job)


@app.get("/api/admin/salary-wizard/pdf/{pdf_key}")
async def salary_wizard_serve_pdf(
    pdf_key: str,
    request: Request,
    key: str = Query(None),
):
    """Serve a previously-uploaded salary schedule PDF by its MD5 key.

    Accepts the admin key from either the X-Admin-Key header (preferred) or
    the ?key= query parameter (needed for browser <a href> links that open
    PDFs in a new tab — browsers cannot set custom headers on anchor navigation).
    """
    import secrets as _secrets
    provided_key = request.headers.get("x-admin-key", "") or (key or "")
    admin_api_key = os.environ.get("ADMIN_API_KEY", "")
    if not admin_api_key or not _secrets.compare_digest(provided_key, admin_api_key):
        raise HTTPException(status_code=403, detail="Invalid admin key.")

    # Sanitise key — only hex chars allowed
    if not all(c in "0123456789abcdef" for c in pdf_key.lower()) or len(pdf_key) != 32:
        raise HTTPException(status_code=400, detail="Invalid PDF key.")

    pdf_path = _WIZARD_PDF_DIR / f"{pdf_key}.pdf"
    if not pdf_path.exists():
        raise HTTPException(status_code=404, detail="PDF not found. Re-upload the file.")

    return FileResponse(
        str(pdf_path),
        media_type="application/pdf",
        headers={"Content-Disposition": f"inline; filename={pdf_key}.pdf"},
    )


@app.get("/api/admin/cba/pdf/{cba_pdf_key}")
async def cba_serve_pdf(
    cba_pdf_key: str,
    request: Request,
    key: str = Query(None),
):
    """Serve a stored CBA PDF by its MD5 key."""
    import secrets as _secrets
    provided_key = request.headers.get("x-admin-key", "") or (key or "")
    admin_api_key = os.environ.get("ADMIN_API_KEY", "")
    if not admin_api_key or not _secrets.compare_digest(provided_key, admin_api_key):
        raise HTTPException(status_code=403, detail="Invalid admin key.")
    if not all(c in "0123456789abcdef" for c in cba_pdf_key.lower()) or len(cba_pdf_key) != 32:
        raise HTTPException(status_code=400, detail="Invalid PDF key.")
    pdf_path = _WIZARD_PDF_DIR / f"cba_{cba_pdf_key}.pdf"
    if not pdf_path.exists():
        raise HTTPException(status_code=404, detail="CBA PDF not found. Re-upload the file.")
    return FileResponse(
        str(pdf_path),
        media_type="application/pdf",
        headers={"Content-Disposition": f"inline; filename=cba_{cba_pdf_key}.pdf"},
    )


@app.post("/api/admin/cba/store-pdf")
async def cba_store_pdf(
    request: Request,
    file: UploadFile = File(...),
):
    """Store a CBA PDF for later reference without running Gemini extraction.

    Returns the cba_pdf_key which can be used to view:
      /api/admin/cba/pdf/{cba_pdf_key}
    """
    _check_admin_key(request)
    if not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported.")
    pdf_bytes = await file.read()
    if len(pdf_bytes) > 50 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="PDF must be under 50 MB.")
    cba_pdf_key = hashlib.md5(pdf_bytes).hexdigest()
    pdf_path = _WIZARD_PDF_DIR / f"cba_{cba_pdf_key}.pdf"
    if not pdf_path.exists():
        pdf_path.write_bytes(pdf_bytes)
    logger.info("Stored CBA PDF %s (%d bytes) as key %s", file.filename, len(pdf_bytes), cba_pdf_key)
    return JSONResponse({
        "cba_pdf_key": cba_pdf_key,
        "url": f"/api/admin/cba/pdf/{cba_pdf_key}",
        "filename": file.filename,
    })


@app.post("/api/admin/salary-wizard/store-pdf")
async def salary_wizard_store_pdf(
    request: Request,
    file: UploadFile = File(...),
):
    """Store a PDF for later reference without running Gemini extraction.

    Returns the pdf_key which can be used to build a source_url:
      /api/admin/salary-wizard/pdf/{pdf_key}
    """
    _check_admin_key(request)
    if not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported.")
    pdf_bytes = await file.read()
    if len(pdf_bytes) > 50 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="PDF must be under 50 MB.")
    pdf_key = hashlib.md5(pdf_bytes).hexdigest()
    pdf_path = _WIZARD_PDF_DIR / f"{pdf_key}.pdf"
    if not pdf_path.exists():
        pdf_path.write_bytes(pdf_bytes)
    logger.info("Stored PDF %s (%d bytes) as key %s", file.filename, len(pdf_bytes), pdf_key)
    return JSONResponse({
        "pdf_key": pdf_key,
        "url": f"/api/admin/salary-wizard/pdf/{pdf_key}",
        "filename": file.filename,
    })


_CBA_RULES_GEMINI_PROMPT = """You are a JSON-only Labor Auditor specializing in K-12 Collective Bargaining Agreements.

CRITICAL RULES:
1. Extract ONLY values explicitly stated in the document.
2. If a value is not found, return null — never guess or infer.
3. For every non-null value, provide a "c" field — a SHORT citation: article/section + page number. FORMAT: "Art. X.Y, p. N" or "§X.Y (p. N)". Count page numbers from the PDF viewer. DO NOT quote the full sentence. Max 70 characters.
4. Do not calculate, estimate, or assume any values.
5. Return valid JSON only. No markdown, no commentary, no keys outside the schema below.
6. Output COMPACT/MINIFIED JSON — no spaces after colons or commas, no indentation.
7. Multi-year CBAs: if the agreement covers multiple years (e.g. 2023-24, 2024-25, 2025-26), extract values for the MOST RECENT year only. Note the year in extraction_confidence.concerns if ambiguous.

Return ONLY this JSON structure:
{"meta":{"district":"string","effective_years":"string","document_title":"string","bargaining_unit":"string"},"rules":{"max_entry_experience":{"v":null,"c":null},"hard_to_fill_max_experience":{"v":null,"roles":[],"c":null},"new_hire_placement":{"max_experience_credited":null,"out_of_field_credit_pct":null,"notes":"","c":null},"bilingual_stipend":{"v":null,"c":null},"masters_stipend":{"v":null,"c":null},"doctorate_stipend":{"v":null,"c":null},"hard_to_fill_stipend":{"v":null,"roles":[],"c":null},"longevity_bonuses":[],"other_direct_stipends":[],"hiring_bonus":{"v":null,"c":null},"further_incentives_notes":""},"extraction_confidence":{"overall":"high","fields_not_found":[],"concerns":null}}

Field definitions:
- max_entry_experience.v: integer — maximum years of prior teaching experience credited at hire for GENERAL roles (null if not stated OR if credit is granted "at the district's discretion" with no stated cap — discretionary/unlimited credit = null, not a large number)
- hard_to_fill_max_experience.v: integer — higher max years of experience CREDITED at hire for hard-to-fill/shortage roles (e.g. 17 for SpEd, Math, Science when the general max is 12); roles: JSON array of qualifying subjects/titles e.g. ["SpEd","Math","Science"]; null if the district does not offer elevated credit for specific roles. IMPORTANT: this field is strictly about years of experience credited — do NOT use it for placement flexibility rules (e.g. "may be placed above step 8 for hard-to-fill positions") — those go in new_hire_placement.notes instead.
- new_hire_placement: rules governing where new hires are placed on the salary schedule:
  - max_experience_credited: integer — same as max_entry_experience for general roles (repeat here for clarity)
  - out_of_field_credit_pct: number — if out-of-field experience is credited at a reduced rate, the percentage credited (e.g. 50 means 50% credit). null if not stated or if all experience is credited equally.
  - notes: free-text summary of any other placement rules (e.g. "new hires may negotiate placement above step 5 with approval", "military service counts as teaching experience", "experience from accredited private schools accepted", "outside experience credited at district's discretion — no stated maximum")
  - c: citation from the CBA
- bilingual_stipend.v: dollar amount for bilingual/EL/dual-language endorsement stipend (recurring annual)
- masters_stipend.v: flat dollar add-on for holding a Master's degree, paid on top of base salary regardless of lane placement (null if MA is only reflected as a salary grid lane column with no separate add-on)
- doctorate_stipend.v: flat dollar add-on for holding a Doctorate (PhD, EdD, or equivalent), paid on top of base salary regardless of lane placement. Look for footnotes on the salary schedule as well as in the CBA body — these are frequently listed as footnotes like "Doctorate: +$X,XXX". null if not stated or if doctoral pay is only reflected as a salary grid lane column with no separate add-on.
- hard_to_fill_stipend.v: dollar amount for hard-to-fill/shortage subject stipend; roles: JSON array of qualifying subjects/titles e.g. ["SpEd","Math","Science"] — MUST be an array, never a string
- longevity_bonuses: array of {"years_threshold":int,"amount":number,"type":"flat|percent","recurring":boolean,"c":"citation"}; years_threshold is YEARS OF SERVICE (not step number); recurring true = paid every year after threshold, false = one-time bonus. ALSO capture "maximum salary bonus" or "top-of-schedule bonus" — a bonus paid to teachers who have reached the maximum step or maximum lane — as a longevity entry with years_threshold set to the minimum years required (if stated) or 0 if paid to all max-step teachers. IMPORTANT: longevity_bonuses are ONLY for payments made to ACTIVELY EMPLOYED teachers. Do NOT include retirement payouts, resignation stipends, separation bonuses, or any payment that is contingent on the teacher LEAVING the district — those go in other_direct_stipends instead (with one_time:true and a descriptive name like "Retirement Separation Stipend").
- other_direct_stipends: catch-all for any other stipend or one-time payment that directly increases a classroom teacher's compensation — INCLUDING role-specific sign-on/recruitment bonuses, contract-year one-time payments (e.g. "1.2% one-time salary payment", "lump sum of $500"), AND retirement/resignation/separation payouts (e.g. a stipend paid to teachers who leave after 20+ years of service). Each: {"name":"string","v":number,"is_pct":boolean,"one_time":boolean,"c":"string"}. Set one_time true for non-recurring payments, false for recurring annual stipends. is_pct true if expressed as a percentage of base salary. For separation payouts, use a descriptive name like "Retirement Separation Stipend (pre-2007 hires, 20+ yrs)" and set one_time:true.
- hiring_bonus.v: one-time signing/recruitment bonus paid to ALL incoming teachers regardless of subject or credential (null if it only applies to specific positions — those go in other_direct_stipends instead)
- further_incentives_notes: free-text description of any school-type or location-based incentives — e.g. Title I school bonuses, high-needs school supplements, hard-to-staff building stipends, turnaround school pay. Include dollar amounts if stated. Empty string if none found.
- extraction_confidence.fields_not_found: list of field names where the document did not contain the information
- extraction_confidence.concerns: any ambiguity, contradictions, multi-year values used, or footnotes that affect interpretation

SCOPE: Extract ONLY compensation for licensed classroom teachers (K-12 instructional staff). Do NOT extract stipends or bonuses specific to: Special Services Providers (SSPs), school psychologists, counselors, social workers, physical therapists, occupational therapists, speech-language pathologists, nurses, or other non-teaching licensed staff — even if they are in the same bargaining unit.
INCLUDE in other_direct_stipends: credential-based additions, role-specific recruitment/sign-on bonuses, and contract-year one-time salary payments that apply to classroom teachers.
EXCLUDE from all fields: coaching, athletic director, club advisor, department chair, extracurricular supplements, per-diem payments, vehicle/transportation certifications (e.g. MFSAB driver, CDL, bus certification), one-time NBCT certification reimbursements or test-fee payments (not ongoing stipends), SSP/support staff national certification stipends, and any pay for duties outside classroom instruction.
SCAN THE ENTIRE DOCUMENT including appendices, side letters, and memoranda of understanding — stipends and bonuses are often buried in appendices far from the main salary article.
"""


def _normalize_cba_result(data: dict) -> dict:
    """Coerce Gemini CBA output to correct types so downstream code never silently fails."""
    rules = data.get("rules") or {}

    def _to_num(v):
        """Coerce string numbers like '$5,000' or '5000' to float."""
        if v is None:
            return None
        if isinstance(v, (int, float)):
            return v
        try:
            return float(str(v).replace("$", "").replace(",", "").strip())
        except (ValueError, TypeError):
            return None

    # Scalar stipend fields
    for field in ("bilingual_stipend", "masters_stipend", "doctorate_stipend", "hiring_bonus"):
        r = rules.get(field)
        if isinstance(r, dict):
            r["v"] = _to_num(r.get("v"))
        elif r is not None:
            rules[field] = {"v": _to_num(r), "c": None}

    # hard_to_fill_max_experience normalization
    htfme = rules.get("hard_to_fill_max_experience")
    if isinstance(htfme, dict):
        if htfme.get("v") is not None:
            try:
                htfme["v"] = int(htfme["v"])
            except (ValueError, TypeError):
                htfme["v"] = None
        roles = htfme.get("roles")
        if isinstance(roles, str):
            htfme["roles"] = [r.strip() for r in roles.split(",") if r.strip()]
        elif roles is None:
            htfme["roles"] = []
    elif htfme is not None:
        rules["hard_to_fill_max_experience"] = {"v": None, "roles": [], "c": None}

    # new_hire_placement numeric fields
    nhp = rules.get("new_hire_placement")
    if isinstance(nhp, dict):
        if nhp.get("max_experience_credited") is not None:
            try:
                nhp["max_experience_credited"] = int(nhp["max_experience_credited"])
            except (ValueError, TypeError):
                nhp["max_experience_credited"] = None
        if nhp.get("out_of_field_credit_pct") is not None:
            nhp["out_of_field_credit_pct"] = _to_num(nhp.get("out_of_field_credit_pct"))

    # hard_to_fill roles must be an array
    htf = rules.get("hard_to_fill_stipend")
    if isinstance(htf, dict):
        htf["v"] = _to_num(htf.get("v"))
        roles = htf.get("roles")
        if isinstance(roles, str):
            htf["roles"] = [r.strip() for r in roles.split(",") if r.strip()]
        elif roles is None:
            htf["roles"] = []

    # longevity_bonuses — ensure array of proper dicts
    lon = rules.get("longevity_bonuses")
    if not isinstance(lon, list):
        rules["longevity_bonuses"] = []
    else:
        clean = []
        for b in lon:
            if not isinstance(b, dict):
                continue
            yrs = b.get("years_threshold") or b.get("step")
            amt = _to_num(b.get("amount"))
            if yrs is None or amt is None:
                continue
            try:
                yrs = int(yrs)
            except (ValueError, TypeError):
                continue
            clean.append({
                "years_threshold": yrs,
                "amount": amt,
                "type": b.get("type", "flat") if b.get("type") in ("flat", "percent") else "flat",
                "recurring": b.get("recurring", True) if isinstance(b.get("recurring"), bool) else True,
                "c": b.get("c"),
            })
        rules["longevity_bonuses"] = clean

    # other_direct_stipends — ensure array of proper dicts
    ods = rules.get("other_direct_stipends")
    if not isinstance(ods, list):
        rules["other_direct_stipends"] = []
    else:
        clean = []
        for s in ods:
            if not isinstance(s, dict):
                continue
            v = _to_num(s.get("v"))
            if not s.get("name") or v is None:
                continue
            clean.append({
                "name": str(s["name"]),
                "v": v,
                "is_pct": bool(s.get("is_pct", False)),
                "one_time": bool(s.get("one_time", False)),
                "c": s.get("c"),
            })
        rules["other_direct_stipends"] = clean

    data["rules"] = rules
    return data


def _run_cba_gemini(pdf_bytes: bytes, filename: str) -> dict:
    """Upload CBA PDF to Gemini, extract rules with citations. Synchronous."""
    import tempfile
    import time

    try:
        from google import genai
        from google.genai import types
    except ImportError:
        raise HTTPException(status_code=503, detail="google-genai package not installed.")

    api_key = os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        raise HTTPException(status_code=503, detail="GOOGLE_API_KEY not configured.")

    client = genai.Client(api_key=api_key)

    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
        tmp.write(pdf_bytes)
        tmp_path = Path(tmp.name)

    try:
        uploaded = client.files.upload(
            file=str(tmp_path),
            config=types.UploadFileConfig(mime_type="application/pdf", display_name=filename),
        )

        def _state(f):
            s = f.state
            return s.name if hasattr(s, "name") else str(s)

        start = time.time()
        while _state(uploaded) == "PROCESSING":
            if time.time() - start > 120:
                raise RuntimeError("Gemini file processing timed out.")
            time.sleep(3)
            uploaded = client.files.get(name=uploaded.name)

        if _state(uploaded) != "ACTIVE":
            raise RuntimeError(f"Gemini processing failed: {_state(uploaded)}")

        last_exc = None
        for attempt in range(4):
            if attempt > 0:
                wait = 15 * (2 ** (attempt - 1))
                time.sleep(wait)
            try:
                resp = client.models.generate_content(
                    model="gemini-2.5-flash",
                    contents=[uploaded, _CBA_RULES_GEMINI_PROMPT],
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        max_output_tokens=16384,
                        thinking_config=types.ThinkingConfig(thinking_budget=1024),
                    ),
                )
                return _normalize_cba_result(_parse_gemini_json(resp.text))
            except Exception as exc:
                last_exc = exc
                if "429" in str(exc) or "RESOURCE_EXHAUSTED" in str(exc):
                    continue
                raise
        raise RuntimeError(f"Gemini rate-limited after 4 attempts: {last_exc}")
    finally:
        try:
            client.files.delete(name=uploaded.name)
        except Exception:
            pass
        tmp_path.unlink(missing_ok=True)


def _format_cba_notes(data: dict) -> str:
    """Turn Gemini CBA extraction into a compact human-readable notes block."""
    rules = data.get("rules") or {}
    lines = []

    def _c(c):
        return f" [{c}]" if c else ""

    r = rules.get("max_entry_experience") or {}
    if r.get("v") is not None:
        lines.append(f"• Max entry: {r['v']} yrs{_c(r.get('c'))}")

    r = rules.get("hard_to_fill_max_experience") or {}
    if r.get("v") is not None:
        roles_str = f" ({', '.join(r['roles'])})" if r.get("roles") else ""
        lines.append(f"• HTF max entry{roles_str}: {r['v']} yrs{_c(r.get('c'))}")

    nhp = rules.get("new_hire_placement") or {}
    if nhp.get("out_of_field_credit_pct") is not None:
        lines.append(f"• Out-of-field credit: {nhp['out_of_field_credit_pct']}%{_c(nhp.get('c'))}")
    if nhp.get("notes"):
        lines.append(f"• Placement: {nhp['notes']}")

    r = rules.get("bilingual_stipend") or {}
    if r.get("v") is not None:
        lines.append(f"• Bilingual/EL: +${int(r['v']):,}/yr{_c(r.get('c'))}")

    r = rules.get("masters_stipend") or {}
    if r.get("v") is not None:
        lines.append(f"• MA add-on: +${int(r['v']):,}/yr{_c(r.get('c'))}")

    r = rules.get("doctorate_stipend") or {}
    if r.get("v") is not None:
        lines.append(f"• Doctorate add-on: +${int(r['v']):,}/yr{_c(r.get('c'))}")

    r = rules.get("hard_to_fill_stipend") or {}
    if r.get("v") is not None:
        roles_str = f" ({', '.join(r['roles'])})" if r.get("roles") else ""
        lines.append(f"• HTF stipend{roles_str}: +${int(r['v']):,}/yr{_c(r.get('c'))}")

    r = rules.get("hiring_bonus") or {}
    if r.get("v") is not None:
        lines.append(f"• Signing bonus: ${int(r['v']):,}{_c(r.get('c'))}")

    for bonus in (rules.get("longevity_bonuses") or []):
        try:
            recur = "" if bonus.get("recurring") else " (one-time)"
            typ = f"{bonus['amount']}%" if bonus.get("type") == "percent" else f"${int(bonus['amount']):,}"
            lines.append(f"• Longevity @{bonus['years_threshold']} yrs: +{typ}/yr{recur}{_c(bonus.get('c'))}")
        except (KeyError, TypeError, ValueError):
            pass

    for s in (rules.get("other_direct_stipends") or []):
        try:
            val = f"{s['v']}% of base" if s.get("is_pct") else f"${int(s['v']):,}"
            tag = "" if s.get("one_time") else "/yr"
            lines.append(f"• {s['name']}: +{val}{tag}{_c(s.get('c'))}")
        except (KeyError, TypeError, ValueError):
            pass

    fi = rules.get("further_incentives_notes") or ""
    if fi.strip():
        lines.append(f"• Location incentives: {fi.strip()}")

    conf = data.get("extraction_confidence") or {}
    if conf.get("concerns"):
        lines.append(f"\nNote: {conf['concerns']}")

    return "\n".join(lines)


@app.post("/api/admin/cba-rules-extract")
async def cba_rules_extract(
    request: Request,
    file: UploadFile = File(...),
):
    """Upload a CBA PDF, extract rules with citations via Gemini."""
    _check_admin_key(request)

    if not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported.")

    pdf_bytes = await file.read()
    if len(pdf_bytes) > 50 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="PDF must be under 50 MB.")

    # Persist the CBA PDF to disk (same bucket as salary PDFs)
    import hashlib as _hashlib
    cba_pdf_key = _hashlib.md5(pdf_bytes).hexdigest()
    cba_pdf_path = _WIZARD_PDF_DIR / f"cba_{cba_pdf_key}.pdf"
    if not cba_pdf_path.exists():
        cba_pdf_path.write_bytes(pdf_bytes)

    try:
        raw = await run_in_threadpool(_run_cba_gemini, pdf_bytes, file.filename)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("CBA Gemini extraction failed: %s", exc)
        raise HTTPException(status_code=500, detail=f"CBA extraction failed: {exc}")

    formatted_notes = _format_cba_notes(raw)

    return JSONResponse({
        "meta": raw.get("meta") or {},
        "rules": raw.get("rules") or {},
        "extraction_confidence": raw.get("extraction_confidence") or {},
        "formatted_notes": formatted_notes,
        "cba_pdf_key": cba_pdf_key,
    })


@app.patch("/api/admin/salary-wizard/district/{district_name}/source-url")
async def salary_wizard_patch_source_url(district_name: str, request: Request):
    """Update only the source_url for a district+year without touching other rules fields."""
    _check_admin_key(request)
    body = await request.json()
    school_year = (body.get("school_year") or "").strip()
    source_url = (body.get("source_url") or "").strip()
    if not school_year:
        raise HTTPException(status_code=400, detail="school_year is required.")
    try:
        await run_in_threadpool(db.update_source_url, district_name, school_year, source_url)
    except Exception as exc:
        logger.error("patch_source_url failed for %s %s: %s", district_name, school_year, exc)
        raise HTTPException(status_code=500, detail=str(exc))
    logger.info("Source URL patched for %s %s", district_name, school_year)
    return JSONResponse({"ok": True, "district_name": district_name, "school_year": school_year})


@app.get("/api/admin/salary-source-urls")
async def salary_source_urls(request: Request):
    """Return all stored source URLs keyed by district_name → list of {school_year, source_url}."""
    _check_admin_key(request)
    try:
        rows = await run_in_threadpool(db.get_source_urls)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    # Group by district
    by_district: dict = {}
    for r in rows:
        by_district.setdefault(r["district_name"], []).append({
            "school_year": r["school_year"],
            "source_url": r["source_url"],
        })
    return JSONResponse({"source_urls": by_district})


# =============================================================================
# ### CBA HUNT ###
# Multi-source async search for CBAs and salary schedule PDFs.
# /api/admin/cba-hunt  /api/admin/cba-hunt/{job_id}
# Sources: Bing filetype:pdf, DuckDuckGo, BoardDocs JSON API.
# Hunt jobs tracked in _hunt_jobs (in-memory, lost on restart).
# =============================================================================

import uuid as _uuid

# ---------------------------------------------------------------------------
# District registry helpers — targeted Artemis scraper mode.
# Lets Artemis run surgical scrapers (dorker + wayback + boarddocs) for any
# district in colorado_districts.csv, falling back to web search for others.
# ---------------------------------------------------------------------------

_DISTRICT_REGISTRY: list | None = None
_DISTRICT_REGISTRY_CSV = Path(__file__).resolve().parent.parent / "data" / "colorado_districts.csv"
_HUNT_SKIP_WORDS = {"school", "district", "public", "schools", "unified", "county", "the", "of", "city"}


def _load_district_registry() -> list:
    global _DISTRICT_REGISTRY
    if _DISTRICT_REGISTRY is not None:
        return _DISTRICT_REGISTRY
    try:
        import csv as _c
        with open(_DISTRICT_REGISTRY_CSV, newline="", encoding="utf-8") as f:
            _DISTRICT_REGISTRY = list(_c.DictReader(f))
    except Exception:
        _DISTRICT_REGISTRY = []
    return _DISTRICT_REGISTRY


def _match_district_row(name: str) -> dict | None:
    """Fuzzy-match a typed district name against the CSV registry. Returns the row or None."""
    rows = _load_district_registry()
    name_lower = name.lower().strip()
    # Exact match first
    for row in rows:
        if row["district"].lower() == name_lower:
            return row
    # Fuzzy: any meaningful word from input appears in the known name
    words = [w for w in name_lower.split() if len(w) > 3 and w not in _HUNT_SKIP_WORDS]
    if not words:
        return None
    for row in rows:
        known = row["district"].lower()
        if any(word in known for word in words):
            return row
    return None


def _entry_to_hunt_result(entry: dict, district: str, year: str, doc_type: str) -> dict:
    """Convert a wayback/boarddocs manifest entry into hunt() result shape."""
    from web.services.cba_hunt import _score as _hs, _is_pdf_url
    url     = entry.get("url", "")
    title   = entry.get("title", entry.get("filename", ""))
    snippet = entry.get("snippet", "")

    # Wayback entries store the original (possibly broken) URL.
    # Use the archived copy so the download link always works.
    if entry.get("source") == "wayback" and entry.get("timestamp"):
        url = f"https://web.archive.org/web/{entry['timestamp']}id_/{url}"

    score   = entry.get("score")
    if score is None:
        score = _hs(url, title, snippet, district, year, doc_type)
    return {
        "url":     url,
        "title":   title,
        "snippet": snippet,
        "source":  entry.get("source", "unknown"),
        "score":   score,
        "is_pdf":  _is_pdf_url(url),
    }


# ---------------------------------------------------------------------------
# LLM re-ranking for CBA hunt results
# ---------------------------------------------------------------------------

def _llm_rerank(results: list, district: str, year: str, doc_type: str) -> list:
    """Re-rank top-20 hunt results using Gemini relevance scores (0–100).

    Blends LLM score with heuristic score: final = orig*0.4 + llm*0.6
    Returns results unchanged on any error or if no API key is set.
    """
    if not results:
        return results
    api_key = os.environ.get("GOOGLE_API_KEY", "")
    if not api_key:
        return results
    try:
        from google import genai
        from google.genai import types
        import json as _json

        top = results[:20]
        numbered = "\n".join(
            f"{i+1}. {r.get('title', '')} | {r.get('url', '')} | {r.get('snippet', '')[:100]}"
            for i, r in enumerate(top)
        )
        prompt = (
            f"Score each result 0-100: how likely is this to be {district}'s teacher salary "
            f"schedule or CBA for {year}?\n\n{numbered}\n\n"
            "Respond ONLY with a JSON array of integers, one per result."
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
        scores = _json.loads(raw)
        if not isinstance(scores, list) or len(scores) != len(top):
            return results
        for i, r in enumerate(top):
            llm = int(scores[i])
            orig = r.get("score", 0)
            r["score"] = round(orig * 0.4 + llm * 0.6)
        top.sort(key=lambda r: r["score"], reverse=True)
        return top + results[20:]
    except Exception as exc:
        logger.warning("LLM re-rank failed: %s", exc)
        return results


# In-memory job store: job_id → {status, progress, results, error}
# Survives for the lifetime of the process; jobs are small and transient.
_hunt_jobs: dict[str, dict] = {}


@app.post("/api/admin/cba-hunt")
async def cba_hunt_start(request: Request, background_tasks: BackgroundTasks):
    """Start an async CBA/salary-schedule hunt. Returns {job_id} immediately."""
    _check_admin_key(request)
    body = await request.json()
    district = str(body.get("district", "")).strip()
    year = str(body.get("year", "")).strip()
    doc_type = str(body.get("doc_type", "any")).strip()

    if not district or not year:
        raise HTTPException(status_code=422, detail="district and year are required")

    job_id = _uuid.uuid4().hex[:10]
    _hunt_jobs[job_id] = {
        "status": "running",
        "progress": "Starting hunt…",
        "results": None,
        "error": None,
    }

    def _run():
        import sys as _sys
        _sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from web.services.cba_hunt import hunt

        def _upd(msg: str):
            if job_id in _hunt_jobs:
                _hunt_jobs[job_id]["progress"] = msg

        try:
            row = _match_district_row(district)
            if row:
                # Known district — run all three targeted scrapers
                d_name = row["district"]
                domain = row.get("domain", "")
                bd_url = row.get("boarddocs_url", "")
                results: list = []

                # 1. Google Dorker — domain-restricted Google CSE search
                _upd(f"Dorking {d_name}'s website…")
                try:
                    from artemis.scrapers.google_search import dork_district
                    results.extend(dork_district(d_name, domain, year, doc_type))
                except Exception as exc:
                    logger.warning("[Hunt:%s] Dorker: %s", job_id, exc)

                # 2. Wayback Machine — archived/deleted files
                _upd(f"Scanning Wayback Machine for {d_name}…")
                try:
                    from artemis.scrapers.wayback import harvest_district
                    wb = harvest_district(d_name, domain, dry_run=True,
                                         vault_root=_DIG_VAULT_DIR)
                    results.extend(
                        _entry_to_hunt_result(e, d_name, year, doc_type) for e in wb
                    )
                except Exception as exc:
                    logger.warning("[Hunt:%s] Wayback: %s", job_id, exc)

                # 3. BoardDocs — official board meeting attachments
                _upd(f"Scanning BoardDocs for {d_name}…")
                try:
                    from artemis.scrapers.boarddocs import mine_district
                    y0 = int(year.split("-")[0]) if "-" in year else int(year)
                    bd = mine_district(d_name, bd_url,
                                      target_years=[y0, y0 + 1],
                                      dry_run=True, vault_root=_DIG_VAULT_DIR)
                    results.extend(
                        _entry_to_hunt_result(e, d_name, year, doc_type) for e in bd
                    )
                except Exception as exc:
                    logger.warning("[Hunt:%s] BoardDocs: %s", job_id, exc)

                # 4. NCTQ contract database — explicit search, always runs
                _upd(f"Checking NCTQ contract database for {d_name}…")
                try:
                    from web.services.cba_hunt import (
                        _search_google_cse, _search_brave, _search_tavily, _search_bing,
                    )
                    import requests as _req
                    _nctq_session = _req.Session()
                    _nctq_q = f'site:teacherquality.nctq.org OR site:nctq.org "{d_name}"'
                    _gk  = os.environ.get("GOOGLE_CSE_KEY", "") or os.environ.get("GOOGLE_API_KEY", "")
                    _cse = os.environ.get("GOOGLE_CSE_ID", "5395e20e0cee3445d")
                    _bk  = os.environ.get("BRAVE_SEARCH_KEY", "")
                    _tk  = os.environ.get("TAVILY_API_KEY", "")
                    if _gk and _cse:
                        nctq_hits = _search_google_cse(_nctq_q, _nctq_session, _gk, _cse)
                    elif _bk:
                        nctq_hits = _search_brave(_nctq_q, _nctq_session, _bk)
                    elif _tk:
                        nctq_hits = _search_tavily([_nctq_q], _tk)
                    else:
                        nctq_hits = _search_bing(_nctq_q, _nctq_session)
                    for r in nctq_hits:
                        r.setdefault("source", "nctq")
                    results.extend(nctq_hits)
                except Exception as exc:
                    logger.warning("[Hunt:%s] NCTQ: %s", job_id, exc)

                # Deduplicate, apply score threshold, and sort by score descending.
                # Mirror the same filter used in hunt() for the unknown-district path.
                _upd("Scoring…")
                from web.services.cba_hunt import _is_cba_related, _is_pdf_url as _is_pdf
                seen: set = set()
                deduped = []
                for r in results:
                    u = r.get("url", "")
                    if not u or u in seen:
                        continue
                    seen.add(u)
                    s = r.get("score", 0)
                    text = u + " " + r.get("title", "") + " " + r.get("snippet", "")
                    # Keep if it scores well OR is a PDF with CBA-related content
                    if s >= 30 or (_is_pdf(u) and _is_cba_related(text)):
                        deduped.append(r)
                deduped.sort(key=lambda r: r["score"], reverse=True)

                _upd("Re-ranking with AI…")
                deduped = _llm_rerank(deduped, d_name, year, doc_type)

                _hunt_jobs[job_id]["status"]  = "done"
                _hunt_jobs[job_id]["results"] = deduped
                _hunt_jobs[job_id]["meta"]    = {
                    "bing_blocked":    False,
                    "known_district":  True,
                    "matched_name":    d_name,
                }
            else:
                # Unknown district — fall back to web search
                results, meta = hunt(district, year, doc_type, progress_cb=_upd)
                _upd("Re-ranking with AI…")
                results = _llm_rerank(results, district, year, doc_type)
                _hunt_jobs[job_id]["status"]  = "done"
                _hunt_jobs[job_id]["results"] = results
                _hunt_jobs[job_id]["meta"]    = meta

        except Exception as exc:
            logger.error("CBA hunt failed for %s %s: %s", district, year, exc)
            _hunt_jobs[job_id]["status"] = "error"
            _hunt_jobs[job_id]["error"]  = str(exc)

    background_tasks.add_task(_run)
    return JSONResponse({"job_id": job_id})


@app.get("/api/admin/cba-hunt/{job_id}")
async def cba_hunt_poll(job_id: str, request: Request):
    """Poll status/results for a running or completed hunt job."""
    _check_admin_key(request)
    job = _hunt_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Hunt job not found")
    return JSONResponse(job)


@app.get("/api/admin/proxy-pdf")
async def proxy_pdf(url: str, request: Request):
    """Fetch a remote PDF and stream it back as a download.

    Used by the admin hunt results UI so PDFs can be saved locally without
    the browser CORS-blocking cross-origin PDF fetches.
    Only PDFs are proxied (Content-Type or first bytes must be application/pdf).
    """
    _check_admin_key(request)

    import urllib.parse as _urlparse
    parsed = _urlparse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="Only http/https URLs are supported")

    import requests as _req
    try:
        resp = _req.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; OneBoard/1.0)"},
            timeout=30,
            stream=True,
        )
        resp.raise_for_status()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Failed to fetch URL: {exc}")

    content_type = resp.headers.get("Content-Type", "").lower()
    raw = resp.content

    # Verify it's actually a PDF (Content-Type or magic bytes %PDF-)
    is_pdf_ct = "pdf" in content_type
    is_pdf_magic = raw[:4] == b"%PDF"
    if not (is_pdf_ct or is_pdf_magic):
        raise HTTPException(status_code=415, detail="Remote resource is not a PDF")

    # Derive a sensible filename from the URL path
    path_part = parsed.path.rstrip("/").split("/")[-1]
    import urllib.parse as _up
    filename = _up.unquote(path_part) or "document.pdf"
    if not filename.lower().endswith(".pdf"):
        filename += ".pdf"
    # Strip unsafe chars
    import re as _re
    filename = _re.sub(r'[^\w.\-]', '_', filename)[:120]

    from fastapi.responses import Response as _Resp
    return _Resp(
        content=raw,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---------------------------------------------------------------------------
# Artemis Live Search — discovery + scoring via admin UI
# Runs all 7 scrapers (NCTQ first) for a single district, streams log lines
# and scored PDF results back to the frontend via polling.
# ---------------------------------------------------------------------------

_artemis_jobs: dict[str, dict] = {}


class _ArtemisLogHandler(logging.Handler):
    """Captures log records from the 'artemis' logger into a job's deque."""

    def __init__(self, job: dict):
        super().__init__(level=logging.DEBUG)
        self._job = job

    def emit(self, record):
        try:
            msg = self.format(record)
            self._job["log_lines"].append(msg)
        except Exception:
            pass


@app.post("/api/admin/artemis-run")
async def artemis_run_start(request: Request, background_tasks: BackgroundTasks):
    """Start an Artemis live search for a single district. Returns {job_id}."""
    _check_admin_key(request)
    body = await request.json()
    district = str(body.get("district", "")).strip()
    years_back = int(body.get("years_back", 3))

    if not district:
        raise HTTPException(status_code=422, detail="district is required")
    if years_back < 1 or years_back > 7:
        years_back = 3

    job_id = _uuid.uuid4().hex[:10]
    _artemis_jobs[job_id] = {
        "status": "running",
        "progress": "Starting Artemis...",
        "log_lines": collections.deque(maxlen=500),
        "results": [],
        "error": None,
        "district": district,
        "started_at": _time.time(),
    }

    def _run():
        import sys as _sys
        _sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from artemis.main import load_districts, run_district_for_web

        job = _artemis_jobs[job_id]

        # Attach a custom log handler to capture artemis logger output
        art_logger = logging.getLogger("artemis")
        handler = _ArtemisLogHandler(job)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S"))
        art_logger.addHandler(handler)
        art_logger.setLevel(logging.DEBUG)

        try:
            # Fuzzy match district
            row = _match_district_row(district)
            if row:
                matched_name = row["district"]
            else:
                matched_name = district

            job["progress"] = f"Matched: {matched_name}"
            job["log_lines"].append(f"District: {matched_name}")

            # Load full district profile via Artemis CSV (runs _dna_check)
            loaded = load_districts(only=matched_name)
            if not loaded:
                job["status"] = "error"
                job["error"] = f"District '{district}' not found in registry"
                return

            d = loaded[0]
            portal = d.get("portal_type") or "web-only"
            job["log_lines"].append(f"Portal type: {portal}")

            # Build target years from years_back
            current_year = 2026
            target_years = list(range(current_year - years_back, current_year + 1))
            job["log_lines"].append(f"Target years: {target_years}")

            all_scrapers = ["nctq", "boarddocs", "diligent", "boardbook", "wayback", "ddg", "direct"]

            def _progress(msg):
                if job_id in _artemis_jobs:
                    _artemis_jobs[job_id]["progress"] = msg

            def _result(cand):
                if job_id in _artemis_jobs:
                    _artemis_jobs[job_id]["results"].append(cand)

            result = run_district_for_web(
                d,
                scrapers=all_scrapers,
                target_years=target_years,
                progress_cb=_progress,
                result_cb=_result,
            )

            elapsed = _time.time() - job["started_at"]
            m, s = divmod(int(elapsed), 60)
            job["log_lines"].append(f"")
            job["log_lines"].append(f"{'='*50}")
            job["log_lines"].append(f"ARTEMIS COMPLETE — {m:02d}:{s:02d} elapsed")
            job["log_lines"].append(f"Total candidates: {result['total_candidates']}")
            job["log_lines"].append(f"Scored above threshold: {result['scored_candidates']}")
            job["log_lines"].append(f"Best score: {result['best_score']}")
            job["status"] = "done"
            job["progress"] = f"Done — {result['scored_candidates']} PDFs found in {m:02d}:{s:02d}"

        except Exception as exc:
            logger.error("Artemis run failed for %s: %s", district, exc)
            job["status"] = "error"
            job["error"] = str(exc)
        finally:
            art_logger.removeHandler(handler)

    background_tasks.add_task(_run)
    return JSONResponse({"job_id": job_id})


@app.get("/api/admin/artemis-log/{job_id}")
async def artemis_log_poll(job_id: str, request: Request):
    """Poll status, log lines, and results for a running Artemis job."""
    _check_admin_key(request)
    job = _artemis_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Artemis job not found")

    elapsed = _time.time() - job.get("started_at", _time.time())
    m, s = divmod(int(elapsed), 60)

    return JSONResponse({
        "status": job["status"],
        "progress": job["progress"],
        "log_lines": list(job["log_lines"]),
        "results": job["results"],
        "error": job["error"],
        "elapsed": f"{m:02d}:{s:02d}",
    })


# ---------------------------------------------------------------------------
# Historical Dig  —  bulk vault harvester (Wayback + BoardDocs)
# Wires the CLI scripts into the admin UI as a background job.
# ---------------------------------------------------------------------------

_DIG_VAULT_DIR = _WIZARD_PDF_DIR.parent / "vault"
_DIG_VAULT_DIR.mkdir(parents=True, exist_ok=True)

_dig_jobs: dict[str, dict] = {}


@app.post("/api/admin/bulk-dig")
async def bulk_dig_start(request: Request, background_tasks: BackgroundTasks):
    """Start a historical salary vault dig (Wayback + BoardDocs bulk harvest)."""
    _check_admin_key(request)

    body = await request.json()
    districts = body.get("districts", [])      # list of {district, domain, boarddocs_url}
    years = [int(y) for y in body.get("years", list(range(2020, 2027)))]
    source = body.get("source", "both")        # "both" | "wayback" | "boarddocs"
    auto_submit = bool(body.get("auto_submit", False))

    if not districts:
        raise HTTPException(status_code=400, detail="No districts specified")

    import uuid as _uuid
    job_id = _uuid.uuid4().hex[:10]
    _dig_jobs[job_id] = {
        "status": "running",
        "log": [],
        "summary": {},
        "error": None,
        "current_district": None,
        "districts_done": 0,
        "districts_total": len(districts),
        "started_at": _time.time(),
    }

    def _run():
        import sys as _sys
        import threading as _threading
        _sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from artemis.main import load_districts, run_district as _art_run_district
        from artemis.utils.manifest import Manifest as _ArtManifest
        from artemis.utils import safe_slug as _safe_slug

        _ALL_SCRAPERS = ["boarddocs", "diligent", "boardbook", "wayback", "ddg", "direct"]

        def _log(msg: str):
            logger.info("[BulkDig:%s] %s", job_id, msg)
            if job_id in _dig_jobs:
                _dig_jobs[job_id]["log"].append(msg)

        art_manifest = _ArtManifest(_DIG_VAULT_DIR / "manifest.csv")
        summary = {}
        try:
            for row in districts:
                name = row["district"]
                summary[name] = {"total": 0, "queued": 0}
                _dig_jobs[job_id]["current_district"] = name

                # Load full district profile from Artemis CSV —
                # this has the correct portal URLs (Diligent / BoardDocs / BoardBook)
                # and runs _dna_check() to set portal_type so the right scraper fires.
                loaded = load_districts(only=name)
                if not loaded:
                    _log(f"[{name}] Not found in Artemis district CSV — skipping")
                    _dig_jobs[job_id]["districts_done"] += 1
                    _dig_jobs[job_id]["summary"] = dict(summary)
                    continue

                d = loaded[0]
                portal = d.get("portal_type") or "web-only"
                _log(f"[{name}] Portal: {portal} — running all scrapers…")

                try:
                    result = _art_run_district(
                        d, art_manifest, _ALL_SCRAPERS,
                        dry_run=False, vault_root=_DIG_VAULT_DIR,
                    )
                    n = sum(c.get("downloaded", 0) for c in result.values())
                    summary[name]["total"] = n
                    detail = " · ".join(
                        f"{src}:{c['downloaded']}"
                        for src, c in result.items() if c.get("downloaded", 0) > 0
                    )
                    _log(f"[{name}] {n} PDFs downloaded" + (f" ({detail})" if detail else ""))
                except Exception as exc:
                    _log(f"[{name}] Error: {exc}")

                # Auto-submit to wizard extraction queue
                if auto_submit:
                    _log(f"[{name}] Queuing PDFs for Gemini extraction…")
                    queued = 0
                    district_dir = _DIG_VAULT_DIR / _safe_slug(name)
                    if district_dir.exists():
                        for pdf_path in sorted(district_dir.rglob("*.pdf")):
                            try:
                                pdf_bytes = pdf_path.read_bytes()
                                wiz_job_id = _uuid.uuid4().hex[:10]
                                _extract_jobs[wiz_job_id] = {
                                    "status": "running",
                                    "progress": "Queued from historical dig…",
                                    "result": None,
                                    "error": None,
                                }

                                def _extract(wjid=wiz_job_id, pb=pdf_bytes, fn=pdf_path.name):
                                    def _upd(msg):
                                        if wjid in _extract_jobs:
                                            _extract_jobs[wjid]["progress"] = msg
                                    try:
                                        res = _run_salary_gemini(pb, fn, progress_cb=_upd)
                                        _extract_jobs[wjid]["status"] = "done"
                                        _extract_jobs[wjid]["result"] = res
                                    except Exception as exc:
                                        _extract_jobs[wjid]["status"] = "error"
                                        _extract_jobs[wjid]["error"] = str(exc)

                                _threading.Thread(target=_extract, daemon=True).start()
                                queued += 1
                            except Exception as exc:
                                _log(f"[{name}] Queue error for {pdf_path.name}: {exc}")

                    summary[name]["queued"] = queued
                    _log(f"[{name}] {queued} PDFs queued for wizard extraction")

                # Write partial progress after each district
                _dig_jobs[job_id]["districts_done"] += 1
                _dig_jobs[job_id]["summary"] = dict(summary)

            _dig_jobs[job_id]["current_district"] = None
            _dig_jobs[job_id]["status"] = "done"
            _dig_jobs[job_id]["summary"] = summary
            total = sum(v["total"] for v in summary.values())
            _log(f"Dig complete — {total} total PDFs harvested across {len(districts)} districts")

        except Exception as exc:
            logger.error("Bulk dig job %s failed: %s", job_id, exc, exc_info=True)
            _dig_jobs[job_id]["status"] = "error"
            _dig_jobs[job_id]["error"] = str(exc)

    background_tasks.add_task(_run)
    return JSONResponse({"job_id": job_id})


@app.get("/api/admin/bulk-dig/{job_id}")
async def bulk_dig_poll(job_id: str, request: Request):
    """Poll status and live log for a running or completed dig job."""
    _check_admin_key(request)
    job = _dig_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Dig job not found")
    return JSONResponse(job)


@app.post("/api/admin/salary-wizard/import")
async def salary_wizard_import(
    request: Request,
):
    """Import extracted salary data into the database."""
    _check_admin_key(request)

    body = await request.json()
    # district_name_override is set by the editable name field in the admin UI;
    # fall back to the Gemini-extracted name, then normalize both against districts table.
    raw_name = (body.get("district_name_override") or body.get("district_name") or "").strip()
    district_name = _normalize_district_name(raw_name) or raw_name
    if district_name != raw_name:
        logger.info("District name normalized: %r → %r", raw_name, district_name)
    school_year = body.get("school_year", "").strip()
    schedule = body.get("schedule", [])
    rules = body.get("rules") or {}
    source_file = (body.get("source_file") or rules.get("source_file") or "").strip()
    pdf_key = body.get("pdf_key", "").strip()
    extraction_flags = body.get("extraction_flags") or rules.get("extraction_flags") or {}
    effective_date = (extraction_flags.get("effective_date") or "").strip()
    pay_model = str(rules.get("pay_model") or "standard").strip().lower() or "standard"
    force_reason = body.get("force_reason", "").strip()
    extra_rules = {
        "longevity_notes": rules.get("longevity_notes") or "",
        "longevity_bonuses": rules.get("longevity_bonuses") or [],
        "lane_advancement_note": rules.get("lane_advancement_note") or "",
        "cola_applied": rules.get("cola_applied") or "",
        "placement_guarantee": rules.get("placement_guarantee") or "",
        "compensation_addons": rules.get("compensation_addons") or {},
        "cba_pdf_key": rules.get("cba_pdf_key") or "",
        "hard_to_fill_max_experience": rules.get("hard_to_fill_max_experience"),
        "further_incentives_notes": rules.get("further_incentives_notes") or "",
    }

    if not district_name or not schedule:
        raise HTTPException(status_code=400, detail="district_name and schedule are required.")

    # Ensure every schedule row carries the (possibly normalized) district name
    for row in schedule:
        row["district_name"] = district_name

    # ── Live re-audit gate ────────────────────────────────────────────────────
    # Import the audit function fresh every request (script not loaded as module at startup)
    try:
        import sys as _sys
        from pathlib import Path as _Path
        _sys.path.insert(0, str(_Path(__file__).parent.parent / "scripts"))
        from wizard import (
            audit_district as _audit_district,
            _outlier_check as _outlier_check_fn,
            _check_yoy as _check_yoy_fn,
        )
    except ImportError as _ie:
        logger.error("Could not import audit_district from wizard: %s", _ie)
        _audit_district = None  # type: ignore
        _outlier_check_fn = None  # type: ignore
        _check_yoy_fn = None  # type: ignore

    live_issues: list[str] = []
    if _audit_district:
        live_audit = _audit_district(schedule, rules, extraction_flags)
        live_issues = live_audit.get("issues", [])

        # Cross-district outlier check (BA + MA, IQR-based, returns list)
        if _outlier_check_fn:
            try:
                outlier_msgs = await run_in_threadpool(_outlier_check_fn, schedule, db)
                if outlier_msgs:
                    live_issues.extend(outlier_msgs)
            except Exception as exc:
                logger.warning("Outlier check failed for %s: %s", district_name, exc)

        # YoY continuity check
        if _check_yoy_fn:
            try:
                prior = await run_in_threadpool(
                    db.get_prior_year_entry_salary, district_name, school_year
                )
                if prior and schedule:
                    entry_step = min(r["experience_years"] for r in schedule)
                    curr_ba = next(
                        (r["salary_amount"] for r in schedule
                         if r["education_lane"].upper().startswith("BA")
                         and r["experience_years"] == entry_step),
                        None,
                    )
                    if curr_ba:
                        yoy_msg = _check_yoy_fn(curr_ba, prior)
                        if yoy_msg:
                            live_issues.append(yoy_msg)
            except Exception as exc:
                logger.warning("YoY check failed for %s: %s", district_name, exc)

        if live_issues:
            logger.warning(
                "Salary Wizard: importing %s with %d audit issue(s): %s",
                district_name, len(live_issues), "; ".join(live_issues)
            )

    # Save a versioned snapshot of the CURRENT data before overwriting it.
    # This preserves history for YoY salary trend analysis.
    try:
        existing_rows = await run_in_threadpool(
            db.get_salary_schedule, district_name
        )
        existing_rules_row = await run_in_threadpool(
            db.get_salary_rules, district_name
        )
        if existing_rows:
            await run_in_threadpool(
                db.save_salary_history_snapshot,
                district_name,
                existing_rules_row.get("school_year", school_year) if existing_rules_row else school_year,
                existing_rows,
                existing_rules_row or {},
                pdf_key,
            )
    except Exception as exc:
        logger.warning("Could not save salary history snapshot for %s: %s", district_name, exc)

    try:
        sched_count = await run_in_threadpool(
            db.replace_salary_schedule, district_name, school_year, schedule
        )
    except Exception as exc:
        logger.error("Failed to replace salary schedule for %s: %s", district_name, exc)
        raise HTTPException(status_code=500, detail=f"Failed to import salary schedule: {exc}")

    if rules:
        stipends = rules.get("stipends") or {}
        source_url = (rules.get("source_url") or "").strip()
        # pdf_key present → this is a PDF import; preserve existing manually-entered rules.
        # No pdf_key → this is a manual save from the detail view; write all fields.
        is_pdf_import = bool(body.get("pdf_key"))
        try:
            if is_pdf_import:
                existing_rules = await run_in_threadpool(
                    db.get_salary_rules, district_name, school_year
                )
            else:
                existing_rules = None

            if is_pdf_import and existing_rules:
                # Re-import of existing data: only update technical/extraction metadata,
                # leave manually-entered fields (notes, stipends, max_entry_experience,
                # pay_model, etc.) untouched.
                await run_in_threadpool(
                    db.update_salary_rules_technical,
                    district_name,
                    school_year,
                    source_file,
                    extraction_flags,
                    effective_date,
                )
            else:
                await run_in_threadpool(
                    db.upsert_salary_rules,
                    district_name,
                    school_year,
                    rules.get("max_entry_experience"),
                    rules.get("notes") or "",
                    stipends,
                    None,
                    source_file,
                    extraction_flags,
                    extra_rules,
                    force_reason,
                    effective_date,
                    pay_model,
                    source_url,
                )
        except Exception as exc:
            logger.error("Failed to upsert salary rules for %s: %s", district_name, exc)
            raise HTTPException(status_code=500, detail=f"Salary rules save failed: {exc}")

    # Prune overrides whose lane_step key no longer exists in the new schedule
    try:
        valid_keys = [
            f"{row['education_lane']}_{row['experience_years']}"
            for row in schedule
        ]
        pruned = await run_in_threadpool(db.prune_audit_overrides, district_name, valid_keys)
        if pruned:
            logger.info("Pruned %d orphaned audit overrides for %s", pruned, district_name)
    except Exception as exc:
        logger.warning("Could not prune audit overrides for %s: %s", district_name, exc)

    logger.info("Salary Wizard: imported %d rows for %s (%s)", sched_count, district_name, school_year)
    return JSONResponse({
        "imported": sched_count,
        "district_name": district_name,
        "audit_issues": live_issues,
    })


@app.get("/api/admin/salary-wizard/district/{district_name}")
async def salary_wizard_get_district(
    district_name: str,
    request: Request,
    school_year: Optional[str] = Query(None),
):
    """Return the full annotated salary grid for one district (for the visual auditor)."""
    _check_admin_key(request)

    try:
        data = await run_in_threadpool(db.get_district_salary_full, district_name, school_year)
    except Exception as exc:
        logger.error("get_district_salary_full failed for %s: %s", district_name, exc)
        raise HTTPException(status_code=500, detail=str(exc))

    if not data["schedule"]:
        raise HTTPException(status_code=404, detail=f"No salary data found for '{district_name}'.")

    overrides = data["overrides"]
    annotated = _annotate_salary_rows(data["schedule"], overrides)

    lanes = sorted(set(r["education_lane"] for r in annotated), key=_lane_sort_key)
    experiences = sorted(set(r["experience_years"] for r in annotated))
    school_year = annotated[0]["school_year"] if annotated else ""

    error_count = sum(1 for r in annotated if r["validation"]["status"] == "error")
    warning_count = sum(1 for r in annotated if r["validation"]["status"] == "warning")
    verified_count = sum(1 for r in annotated if r["validation"]["status"] == "verified")

    return JSONResponse({
        "district_name": district_name,
        "school_year": school_year,
        "schedule": annotated,
        "lanes": lanes,
        "experiences": experiences,
        "rules": data["rules"],
        "overrides": overrides,
        "audit_cleared_at": (overrides or {}).get("audit_cleared_at"),
        "audit_summary": {
            "status": "NEEDS_REVIEW" if error_count > 0 else "OK",
            "error_count": error_count,
            "warning_count": warning_count,
            "verified_count": verified_count,
        },
    })


@app.post("/api/admin/salary-wizard/district/{district_name}/clear-audit")
async def salary_wizard_clear_audit(
    district_name: str,
    request: Request,
    school_year: str = Query(...),
):
    """Mark the audit as manually cleared for this district+year."""
    _check_admin_key(request)
    try:
        await run_in_threadpool(db.set_audit_cleared, district_name, school_year, True)
        _response_cache.pop("salary_districts", None)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    return JSONResponse({"ok": True})


@app.delete("/api/admin/salary-wizard/district/{district_name}/clear-audit")
async def salary_wizard_unset_audit_cleared(
    district_name: str,
    request: Request,
    school_year: str = Query(...),
):
    """Remove the manual audit-cleared flag for this district+year."""
    _check_admin_key(request)
    try:
        await run_in_threadpool(db.set_audit_cleared, district_name, school_year, False)
        _response_cache.pop("salary_districts", None)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    return JSONResponse({"ok": True})


@app.delete("/api/admin/salary-wizard/district/{district_name}")
async def salary_wizard_delete_district(
    district_name: str,
    request: Request,
    school_year: Optional[str] = Query(None),
):
    """Delete salary data for a district. If school_year is given, deletes only that year."""
    _check_admin_key(request)

    try:
        if school_year:
            counts = await run_in_threadpool(db.wipe_district_year_salary_data, district_name, school_year)
        else:
            counts = await run_in_threadpool(db.wipe_district_salary_data, district_name)
    except Exception as exc:
        logger.error("wipe salary data failed for %s: %s", district_name, exc)
        raise HTTPException(status_code=500, detail=str(exc))

    logger.info("Wiped salary data for %s %s: %s", district_name, school_year or "all years", counts)
    return JSONResponse({"ok": True, "deleted": counts, "district_name": district_name, "school_year": school_year})


@app.patch("/api/admin/salary-wizard/district/{district_name}/rules")
async def salary_wizard_patch_rules(district_name: str, request: Request):
    """Update salary rules for a district without touching the schedule rows."""
    _check_admin_key(request)
    body = await request.json()

    def _pi(v):
        try:
            return int(str(v).strip().replace(",", "")) if v else None
        except (ValueError, TypeError):
            return None

    rules = body.get("rules") or {}
    stipends = {k: _pi(v) for k, v in (rules.get("stipends") or {}).items() if _pi(v) is not None}
    extra_rules = {
        "longevity_notes": rules.get("longevity_notes") or "",
        "longevity_bonuses": rules.get("longevity_bonuses") or [],
        "lane_advancement_note": rules.get("lane_advancement_note") or "",
        "cola_applied": rules.get("cola_applied") or "",
        "placement_guarantee": rules.get("placement_guarantee") or "",
        "compensation_addons": rules.get("compensation_addons") or {},
        "cba_pdf_key": rules.get("cba_pdf_key") or "",
        "hard_to_fill_max_experience": rules.get("hard_to_fill_max_experience"),
        "further_incentives_notes": rules.get("further_incentives_notes") or "",
    }
    source_url = (rules.get("source_url") or "").strip()
    try:
        await run_in_threadpool(
            db.upsert_salary_rules,
            district_name,
            body.get("school_year", ""),
            _pi(rules.get("max_entry_experience")),
            rules.get("notes") or "",
            stipends,
            None,
            "",
            {},
            extra_rules,
            "",
            "",
            "standard",
            source_url,
        )
    except Exception as exc:
        logger.error("patch_rules failed for %s: %s", district_name, exc)
        raise HTTPException(status_code=500, detail=str(exc))

    logger.info("Rules patched for %s", district_name)
    return JSONResponse({"ok": True, "district_name": district_name})


@app.post("/api/admin/salary-wizard/rename-district")
async def salary_wizard_rename_district(request: Request):
    """Rename a district across all salary tables (schedules, rules, history)."""
    _check_admin_key(request)
    body = await request.json()
    old_name = (body.get("old_name") or "").strip()
    new_name = (body.get("new_name") or "").strip()
    if not old_name or not new_name:
        raise HTTPException(status_code=400, detail="old_name and new_name are required.")
    if old_name == new_name:
        raise HTTPException(status_code=400, detail="old_name and new_name are the same.")

    def _do_rename():
        with db.transaction() as cur:
            cur.execute("UPDATE salary_schedules SET district_name = %s WHERE district_name = %s", (new_name, old_name))
            sched = cur.rowcount
            cur.execute("UPDATE salary_rules SET district_name = %s WHERE district_name = %s", (new_name, old_name))
            rules = cur.rowcount
            cur.execute("UPDATE salary_history SET district_name = %s WHERE district_name = %s", (new_name, old_name))
            hist = cur.rowcount
        return {"schedules": sched, "rules": rules, "history": hist}

    try:
        counts = await run_in_threadpool(_do_rename)
    except Exception as exc:
        logger.error("rename_district failed %r → %r: %s", old_name, new_name, exc)
        raise HTTPException(status_code=500, detail=str(exc))

    logger.info("District renamed: %r → %r  (%s)", old_name, new_name, counts)
    return JSONResponse({"ok": True, "old_name": old_name, "new_name": new_name, "updated": counts})


@app.patch("/api/admin/salary-wizard/district/{district_name}/rename-lane")
async def salary_wizard_rename_lane(district_name: str, request: Request):
    """Rename an education lane for a specific district+year."""
    _check_admin_key(request)
    body = await request.json()
    school_year = (body.get("school_year") or "").strip()
    old_lane = (body.get("old_lane") or "").strip()
    new_lane = (body.get("new_lane") or "").strip()

    if not old_lane or not new_lane:
        raise HTTPException(status_code=400, detail="old_lane and new_lane are required.")
    if old_lane == new_lane:
        raise HTTPException(status_code=400, detail="old_lane and new_lane are the same.")

    try:
        rows = await run_in_threadpool(
            db.rename_salary_lane, district_name, school_year, old_lane, new_lane
        )
    except Exception as exc:
        logger.error("rename_lane failed %r → %r for %s: %s", old_lane, new_lane, district_name, exc)
        raise HTTPException(status_code=500, detail=str(exc))

    logger.info("Lane renamed: %s %s  %r → %r  (%d rows)", district_name, school_year, old_lane, new_lane, rows)
    return JSONResponse({"ok": True, "rows_updated": rows, "old_lane": old_lane, "new_lane": new_lane})


@app.get("/api/admin/salary-history/{district_name}")
async def salary_history_list(
    district_name: str,
    request: Request,
):
    """List all version snapshots for a district (metadata only, no schedule blob)."""
    _check_admin_key(request)

    try:
        snapshots = await run_in_threadpool(db.get_salary_history_snapshots, district_name)
    except Exception as exc:
        logger.error("get_salary_history_snapshots failed for %s: %s", district_name, exc)
        raise HTTPException(status_code=500, detail=str(exc))

    return JSONResponse({"district_name": district_name, "snapshots": snapshots})


@app.delete("/api/admin/salary-history/{snapshot_id}")
async def salary_history_delete(
    snapshot_id: int,
    request: Request,
):
    """Delete one version snapshot from salary_history by id."""
    _check_admin_key(request)

    try:
        deleted = await run_in_threadpool(db.delete_salary_history_snapshot, snapshot_id)
    except Exception as exc:
        logger.error("delete_salary_history_snapshot failed for id %s: %s", snapshot_id, exc)
        raise HTTPException(status_code=500, detail=str(exc))

    if not deleted:
        raise HTTPException(status_code=404, detail=f"Snapshot {snapshot_id} not found.")

    logger.info("Deleted salary history snapshot id=%s", snapshot_id)
    return JSONResponse({"ok": True, "snapshot_id": snapshot_id})


@app.post("/api/admin/salary-wizard/verify-override")
async def salary_wizard_set_override(
    request: Request,
):
    """Mark a specific lane+step cell as manually verified, silencing audit flags for it."""
    _check_admin_key(request)

    body = await request.json()
    district_name = body.get("district_name", "").strip()
    lane = body.get("lane", "").strip()
    step = body.get("step")
    note = body.get("note", "").strip()

    if not district_name or not lane or step is None:
        raise HTTPException(status_code=400, detail="district_name, lane, and step are required.")

    try:
        step_int = int(step)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="step must be an integer.")

    try:
        await run_in_threadpool(db.set_audit_override, district_name, lane, step_int, note)
    except Exception as exc:
        logger.error("Failed to set audit override for %s %s_%s: %s", district_name, lane, step_int, exc)
        raise HTTPException(status_code=500, detail=f"Failed to set override: {exc}")

    logger.info("Audit override SET: %s %s_%s — %s", district_name, lane, step_int, note or "(no note)")
    return JSONResponse({"ok": True, "key": f"{lane}_{step_int}"})


@app.delete("/api/admin/salary-wizard/verify-override")
async def salary_wizard_delete_override(
    request: Request,
    district_name: str = Query(...),
    lane: str = Query(...),
    step: int = Query(...),
):
    """Remove a manually verified override, re-enabling audit checks for that cell."""
    _check_admin_key(request)

    try:
        await run_in_threadpool(db.delete_audit_override, district_name, lane, step)
    except Exception as exc:
        logger.error("Failed to delete audit override for %s %s_%s: %s", district_name, lane, step, exc)
        raise HTTPException(status_code=500, detail=f"Failed to delete override: {exc}")

    logger.info("Audit override DELETED: %s %s_%s", district_name, lane, step)
    return JSONResponse({"ok": True, "key": f"{lane}_{step}"})


@app.get("/api/admin/salary-coverage")
async def admin_salary_coverage(request: Request):
    """Return salary schedule coverage + per-district audit status from the DB."""
    _check_admin_key(request)

    try:
        summary_rows = await run_in_threadpool(db.get_salary_coverage)
        all_schedule_rows = await run_in_threadpool(db.get_all_salary_schedules)
        district_count = await run_in_threadpool(db.count_salary_districts)
    except Exception as exc:
        logger.error("Failed to fetch salary coverage: %s", exc)
        raise HTTPException(status_code=500, detail="Could not retrieve salary coverage.")

    # Group schedule rows by district for audit
    from collections import defaultdict
    by_district: dict = defaultdict(list)
    for r in all_schedule_rows:
        by_district[r["district_name"]].append(r)

    # Load regions for anchor-range validation in auditor
    district_regions: dict = {}
    try:
        with db._cursor() as _cur:
            _cur.execute("SELECT name, region FROM districts")
            for _drow in _cur.fetchall():
                district_regions[_drow[0]] = _drow[1] or ""
    except Exception as exc:
        # Non-fatal: coverage view will show empty regions, audit flags may be wrong
        logger.warning("Failed to load district regions for coverage view: %s", exc)

    # Load all audit overrides in one query
    all_overrides: dict = {}
    try:
        all_overrides = await run_in_threadpool(db.get_all_audit_overrides)
    except Exception as exc:
        # Non-fatal: salary audit overrides will be skipped for all districts
        logger.warning("Failed to load audit overrides for coverage view: %s", exc)

    result = []
    for r in summary_rows:
        name = r["district_name"]
        district_rows = by_district.get(name, [])
        audit = _audit_salary_rows(
            district_rows,
            region=district_regions.get(name, ""),
            overrides=all_overrides.get(name, {}),
        )
        updated_at = r.get("updated_at")
        if updated_at:
            from zoneinfo import ZoneInfo
            mt = ZoneInfo("America/Denver")
            if updated_at.tzinfo is None:
                from datetime import timezone as _tz
                updated_at = updated_at.replace(tzinfo=_tz.utc)
            updated_at_local = updated_at.astimezone(mt)
            updated_at_str = updated_at_local.strftime("%b %-d, %Y %-I:%M %p MT")
        else:
            updated_at_str = ""
        result.append({
            "district_name": name,
            "school_year": r["school_year"],
            "row_count": r["row_count"],
            "lane_count": r["lane_count"],
            "max_experience": r["max_experience"],
            "min_salary": r["min_salary"],
            "max_salary": r["max_salary"],
            "has_rules": bool(r["has_rules"]),
            "max_entry_experience": r.get("max_entry_experience"),
            "notes": r.get("notes") or "",
            "updated_at": updated_at_str,
            "audit_status": audit["status"],
            "audit_issues": audit["issues"],
            "audit_issue_objects": audit.get("issue_objects", []),
            "audit_warnings": audit.get("warnings", []),
            "audit_cleared_at": (r.get("audit_overrides") or {}).get("audit_cleared_at"),
        })

    return JSONResponse({"district_count": district_count, "districts": result})


@app.get("/api/stats")
async def get_stats():
    """Return aggregate stats for the hero section (cached 5 min)."""
    cached = _cache_get("stats")
    if cached is not None:
        return JSONResponse(content=cached)
    try:
        ninety_days_ago = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
        one_week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        total_jobs = await run_in_threadpool(db.count_jobs_since, ninety_days_ago)
        total_districts = await run_in_threadpool(db.count_active_districts)
        new_this_week = await run_in_threadpool(db.count_jobs_since, one_week_ago)
        last_scrape = await run_in_threadpool(db.get_last_scrape_time)
        last_updated = last_scrape.isoformat() if last_scrape else None
    except Exception as exc:
        logger.error("Failed to compute stats: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail=f"Could not retrieve stats: {exc}")
    result = {
        "total_jobs": total_jobs,
        "total_districts": total_districts,
        "new_this_week": new_this_week,
        "last_updated": last_updated,
    }
    _cache_set("stats", result)
    return JSONResponse(content=result)


# =============================================================================
# ### BACKGROUND JOBS & STARTUP ###
# APScheduler cron jobs: scrape, exclusion audit, subscriber emails, stats email.
# on_event("startup"): DB init, district seed, scheduler launch.
# on_event("shutdown"): graceful scheduler stop.
# =============================================================================

# ---------------------------------------------------------------------------
# Seed districts from YAML on startup
# ---------------------------------------------------------------------------

def seed_districts_from_yaml() -> None:
    """Load district_registry.yaml and insert any missing districts into Postgres."""
    from utils.config_loader import load_yaml

    config_dir = Path(_PROJECT_ROOT) / "config"
    registry_path = config_dir / "district_registry.yaml"
    if not registry_path.exists():
        logger.warning("No district_registry.yaml found; skipping seed.")
        return

    registry = load_yaml(str(registry_path))
    all_districts = registry.get("districts", {})

    count = 0
    for name, info in all_districts.items():
        is_active = info.get("active", True)
        added = db.add_district(
            name=name,
            region=info.get("region", ""),
            url=info.get("url", ""),
            scraper=info.get("scraper", "generic_html"),
            notes=info.get("notes", ""),
            city_state=info.get("city_state", ""),
        )
        if added:
            count += 1

        # Sync active status from YAML
        db.set_district_active(name, is_active)

    if count:
        logger.info("Seeded %d new districts from YAML.", count)


# ---------------------------------------------------------------------------
# Background scraper
# ---------------------------------------------------------------------------

def purge_excluded_jobs() -> None:
    """Delete any existing jobs that match current exclusion terms.

    Respects the allowlist so jobs like 'instructional coach' aren't
    purged even though 'coach' is an exclusion term.
    """
    from utils.config_loader import load_job_titles
    from utils.text_match import _ALLOWLIST

    config_dir = Path(_PROJECT_ROOT) / "config"
    title_patterns = load_job_titles(str(config_dir / "job_titles.txt"))
    exclusions = title_patterns.get("_exclusions", [])

    if not exclusions:
        return

    # Build exclusion clauses
    excl_clauses = []
    params = []
    for term in exclusions:
        excl_clauses.append("LOWER(title) LIKE %s")
        params.append(f"%{term}%")

    # Build allowlist clauses (these jobs are protected)
    allow_clauses = []
    for phrase in _ALLOWLIST:
        allow_clauses.append("LOWER(title) NOT LIKE %s")
        params.append(f"%{phrase}%")

    where = f"({' OR '.join(excl_clauses)})"
    if allow_clauses:
        where += f" AND ({' AND '.join(allow_clauses)})"

    # Safety: f-string only assembles SQL structure (count of %s placeholders, AND/OR).
    # All exclusion term values are in `params` and passed to execute() separately.
    sql = f"DELETE FROM jobs WHERE {where};"

    with db._cursor() as cur:
        cur.execute(sql, params)
        deleted = cur.rowcount

    if deleted:
        logger.info("Purged %d jobs matching exclusion terms.", deleted)


_scrape_running = False
_scheduler = None


def run_scrape() -> None:
    """
    Execute a full scrape cycle across all active districts.

    REFACTORED: This function now delegates to ScrapeOrchestrator service.
    The original 286-line God function has been decomposed into:
    - ScrapeOrchestrator: Manages scrape lifecycle
    - DistrictScraper: Handles individual district scraping with retry logic
    - PlaywrightContext: Manages browser lifecycle
    - ScrapeResult: Encapsulates scrape metrics
    """
    global _scrape_running, _last_scrape_result, _last_scrape_timestamp
    if _scrape_running:
        logger.info("Scrape already in progress — skipping.")
        return
    _scrape_running = True

    result = None
    try:
        # Execute scraping via orchestrator
        result = _scrape_orchestrator.run_scrape()
    finally:
        _scrape_running = False

    # Store result for admin audit dashboard (in-memory + persisted to DB)
    if result is not None:
        _last_scrape_result = result
        _last_scrape_timestamp = datetime.now(timezone.utc).isoformat()
        try:
            db.save_scrape_summary(_scrape_result_to_dict(result, _last_scrape_timestamp))
        except Exception as exc:
            logger.warning("Failed to persist scrape summary: %s", exc)

    # Invalidate response cache so fresh data is served immediately
    _cache_clear()

    # Subscriber alert emails are sent once daily via a separate scheduled job,
    # not after every scrape run. See send_subscriber_emails cron job below.

    # Query aged-out jobs (hidden from site but still in DB)
    aged_out_jobs: list[dict] = []
    try:
        aged_out_jobs = db.get_aged_out_jobs()
    except Exception as exc:
        logger.error("Failed to query aged-out jobs: %s", exc)

    # Query subscriber snapshot for audit
    subscribers_snapshot: list[dict] = []
    try:
        subscribers_snapshot = db.get_all_subscribers()
    except Exception as exc:
        logger.error("Failed to query subscribers for audit: %s", exc)

    # Send comprehensive audit email to admin using EmailService
    try:
        _email_service.send_scrape_audit_email(
            excluded_jobs=result.excluded_jobs,
            missing_location_jobs=result.missing_location_jobs,
            zero_job_districts=result.zero_job_districts,
            district_job_counts=result.district_job_counts,
            stale_districts=result.stale_districts,
            auto_disabled_districts=result.auto_disabled_districts,
            url_updated_districts=result.url_updated_districts,
            district_scrapers=result.district_scrapers,
            prev_counts=result.prev_counts,
            aged_out_jobs=aged_out_jobs,
            subscribers=subscribers_snapshot,
        )
    except Exception as exc:
        logger.error("Failed to send exclusion audit email: %s", exc)


# ---------------------------------------------------------------------------
# Email notifications
# ---------------------------------------------------------------------------

def send_exclusion_audit(
    excluded_jobs: list[tuple[str, str, str]],
    missing_location_jobs: list[tuple[str, str]] | None = None,
    zero_job_districts: list[str] | None = None,
    district_job_counts: dict[str, int] | None = None,
    stale_districts: list[tuple[str, int, int]] | None = None,
    auto_disabled_districts: list[str] | None = None,
    url_updated_districts: list[tuple[str, str, str]] | None = None,
    district_scrapers: dict[str, str] | None = None,
    prev_counts: dict[str, int] | None = None,
    aged_out_jobs: list[dict] | None = None,
    subscribers: list[dict] | None = None,
) -> None:
    """
    Email the admin a scrape audit report.

    REFACTORED: This function now delegates to EmailService.
    The original 354-line God function has been decomposed into:
    - EmailReportBuilder: Composable HTML section builders
    - EmailService: SMTP communication and email sending
    - EmailConfig: Environment variable configuration

    Sections (in order, each optional):
    - Auto-disabled districts (5 consecutive 0-job runs)
    - URL redirects detected and updated
    - Scraper health: districts that returned 0 jobs
    - Staleness alerts: districts with >50% job count drop
    - Per-district job count summary table
    - Exclusion audit: jobs excluded and the matching term
    - Missing locations: jobs with no location extracted
    - Aged-out jobs (>90 days old)
    - Subscriber snapshot
    """
    _email_service.send_scrape_audit_email(
        excluded_jobs=excluded_jobs,
        missing_location_jobs=missing_location_jobs,
        zero_job_districts=zero_job_districts,
        district_job_counts=district_job_counts,
        stale_districts=stale_districts,
        auto_disabled_districts=auto_disabled_districts,
        url_updated_districts=url_updated_districts,
        district_scrapers=district_scrapers,
        prev_counts=prev_counts,
        aged_out_jobs=aged_out_jobs,
        subscribers=subscribers,
    )


def send_subscriber_emails() -> None:
    """Send email notifications to active subscribers with matching jobs."""
    try:
        subscribers = db.get_active_subscribers()
    except Exception as exc:
        logger.error("Could not load subscribers: %s", exc)
        return

    if not subscribers:
        logger.info("No active subscribers to notify.")
        return

    for sub in subscribers:
        try:
            matching_jobs = db.get_jobs_for_subscriber(sub)

            if not matching_jobs:
                continue

            email_addr = sub["email"]
            token = sub.get("unsubscribe_token", "")
            unsub_link = f"{BASE_URL}/api/unsubscribe?email={quote(email_addr)}&token={quote(token)}"

            html_body = _build_email_html(
                title="Your Job Listings",
                intro="Here are today's job listings matching your alert.",
                jobs=matching_jobs,
                unsub_link=unsub_link,
            )

            subject = f"OneBoard \u2014 {len(matching_jobs)} new job listings"
            if _brevo_send(email_addr, subject, html_body):
                logger.info("Sent notification email to %s (%d jobs).", email_addr, len(matching_jobs))
        except Exception as exc:
            logger.error("Failed to send email to %s: %s", sub.get("email"), exc)


# ---------------------------------------------------------------------------
# Daily stats email (admin-only)
# ---------------------------------------------------------------------------

def send_daily_stats_email() -> None:
    """Send a daily summary email to the admin with key metrics."""
    admin_email = os.environ.get("ADMIN_EMAIL")
    if not admin_email:
        logger.warning("ADMIN_EMAIL not configured; skipping daily stats email.")
        return

    try:
        ninety_days_ago = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
        one_week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        one_day_ago = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()

        total_jobs = db.count_jobs_since(ninety_days_ago)
        new_this_week = db.count_jobs_since(one_week_ago)
        new_today = db.count_jobs_since(one_day_ago)
        total_districts = db.count_active_districts()
        total_subscribers = db.count_subscribers()

        # Analytics stats
        analytics = db.get_pageview_stats(days=30)
        total_pageviews = analytics.get('total_pageviews', 0)
        unique_visitors = analytics.get('unique_visitors', 0)

        # New signups in last 24 hours
        with db._cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM subscribers WHERE created_at >= NOW() - INTERVAL '1 day'"
            )
            new_signups_today = cur.fetchone()[0]

        # Scraper health — errors and silent failures from recent runs
        intel = db.get_district_intelligence()
        error_rows = ""
        for name, info in sorted(intel.items()):
            err = (getattr(_last_scrape_result, "district_errors", {}) or {}).get(name, "")
            silent = info.get("silent_failure", False)
            if err:
                error_rows += (
                    f"<tr>"
                    f"<td style='padding:6px 10px;border-bottom:1px solid #eee;font-weight:600;color:#c53030;'>{name}</td>"
                    f"<td style='padding:6px 10px;border-bottom:1px solid #eee;font-family:monospace;font-size:12px;color:#c53030;'>{err}</td>"
                    f"</tr>"
                )
            elif silent:
                error_rows += (
                    f"<tr>"
                    f"<td style='padding:6px 10px;border-bottom:1px solid #eee;font-weight:600;color:#b7791f;'>{name}</td>"
                    f"<td style='padding:6px 10px;border-bottom:1px solid #eee;font-size:12px;color:#b7791f;'>Silent failure — 3 successful runs returning 0 jobs</td>"
                    f"</tr>"
                )

        scraper_health_section = ""
        if error_rows:
            scraper_health_section = (
                f"<h3 style='color:#c53030;margin-top:20px;'>⚠️ Scraper Issues</h3>"
                f"<table style='border-collapse:collapse;width:100%;margin-bottom:24px;'>"
                f"<tr style='background:#fff5f5;'>"
                f"<th style='padding:6px 10px;text-align:left;'>District</th>"
                f"<th style='padding:6px 10px;text-align:left;'>Error</th>"
                f"</tr>"
                f"{error_rows}"
                f"</table>"
            )

        # Per-district breakdown
        districts = db.get_districts()
        district_rows = ""
        for d in sorted(districts, key=lambda x: x.get("name", "")):
            name = d.get("name", "Unknown")
            scraper = d.get("scraper", "?")
            active = "Active" if d.get("active", True) else "Disabled"
            district_rows += (
                f"<tr>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>{name}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>{scraper}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>{active}</td>"
                f"</tr>"
            )

        today_str = datetime.now(timezone.utc).strftime("%B %d, %Y")
        html_body = (
            f"<html><body style='font-family:sans-serif;color:#333;'>"
            f"<h2 style='color:#1e3a5f;'>OneBoard Daily Stats &mdash; {today_str}</h2>"
            f"<h3 style='color:#2c5282;margin-top:20px;'>Site Analytics (30 days)</h3>"
            f"<table style='border-collapse:collapse;margin-bottom:24px;'>"
            f"<tr><td style='padding:8px 16px;font-weight:600;'>Total Pageviews</td>"
            f"<td style='padding:8px 16px;'>{total_pageviews}</td></tr>"
            f"<tr><td style='padding:8px 16px;font-weight:600;'>Unique Visitors</td>"
            f"<td style='padding:8px 16px;'>{unique_visitors}</td></tr>"
            f"<tr><td style='padding:8px 16px;font-weight:600;'>New Signups Today</td>"
            f"<td style='padding:8px 16px;'>{new_signups_today}</td></tr>"
            f"<tr><td style='padding:8px 16px;font-weight:600;'>Total Subscribers</td>"
            f"<td style='padding:8px 16px;'>{total_subscribers}</td></tr>"
            f"</table>"
            f"<h3 style='color:#2c5282;margin-top:20px;'>Job Listings</h3>"
            f"<table style='border-collapse:collapse;margin-bottom:24px;'>"
            f"<tr><td style='padding:8px 16px;font-weight:600;'>Total Jobs (90d)</td>"
            f"<td style='padding:8px 16px;'>{total_jobs}</td></tr>"
            f"<tr><td style='padding:8px 16px;font-weight:600;'>New Today</td>"
            f"<td style='padding:8px 16px;'>{new_today}</td></tr>"
            f"<tr><td style='padding:8px 16px;font-weight:600;'>New This Week</td>"
            f"<td style='padding:8px 16px;'>{new_this_week}</td></tr>"
            f"<tr><td style='padding:8px 16px;font-weight:600;'>Active Districts</td>"
            f"<td style='padding:8px 16px;'>{total_districts}</td></tr>"
            f"</table>"
            f"{scraper_health_section}"
            f"<h3 style='color:#1e3a5f;'>Districts ({len(districts)})</h3>"
            f"<table style='border-collapse:collapse;width:100%;'>"
            f"<tr style='background:#f5f5f5;'>"
            f"<th style='padding:6px 10px;text-align:left;'>District</th>"
            f"<th style='padding:6px 10px;text-align:left;'>Platform</th>"
            f"<th style='padding:6px 10px;text-align:left;'>Status</th>"
            f"</tr>"
            f"{district_rows}"
            f"</table>"
            f"</body></html>"
        )

        subject = f"{'⚠️ ' if error_rows else ''}OneBoard Daily Stats - {today_str}"
        if _brevo_send(admin_email, subject, html_body):
            logger.info("Sent daily stats email to %s.", admin_email)
    except Exception as exc:
        logger.error("Failed to send daily stats email: %s", exc)


# ---------------------------------------------------------------------------
# APScheduler startup
# ---------------------------------------------------------------------------

@app.on_event("startup")
async def startup_event() -> None:
    """Seed districts and start the background scraper if enabled."""
    # Always seed districts from YAML
    try:
        seed_districts_from_yaml()
    except Exception as exc:
        logger.error("Failed to seed districts: %s", exc)

    # Restore last scrape result from DB so admin dashboard isn't blank after restart
    global _last_scrape_result, _last_scrape_timestamp
    try:
        saved = db.load_scrape_summary()
        if saved:
            _last_scrape_result = _dict_to_scrape_result(saved)
            _last_scrape_timestamp = saved.get("timestamp")
            logger.info("Restored scrape summary from DB (timestamp: %s)", _last_scrape_timestamp)
    except Exception as exc:
        logger.warning("Could not restore scrape summary from DB: %s", exc)

    # Clean corrupted job titles (JavaScript document.write artifacts)
    try:
        with db._cursor() as cur:
            cur.execute(
                "UPDATE jobs SET title = regexp_replace(title, E'\\'\\);\\s*document\\.write\\(\\'', ' ', 'gi') "
                "WHERE title LIKE '%document.write%';"
            )
            cur.execute(
                "UPDATE jobs SET title = regexp_replace(title, E'\\s{2,}', ' ', 'g') "
                "WHERE title LIKE '%  %';"
            )
            cleaned = cur.rowcount
            if cleaned:
                logger.info("Cleaned %d corrupted job titles.", cleaned)
    except Exception as exc:
        logger.error("Failed to clean corrupted titles: %s", exc)

    # Purge jobs matching current exclusion terms
    try:
        purge_excluded_jobs()
    except Exception as exc:
        logger.error("Failed to purge excluded jobs: %s", exc)

    # Purge jobs older than 90 days
    try:
        deleted = db.purge_old_records(days=90)
        if deleted:
            logger.info("Purged %d jobs older than 90 days.", deleted)
    except Exception as exc:
        logger.error("Failed to purge old records: %s", exc)

    if os.environ.get("RUN_SCRAPER", "").lower() != "true":
        logger.info("RUN_SCRAPER is not enabled; background scraper will not run.")
        return

    from apscheduler.schedulers.background import BackgroundScheduler

    global _scheduler
    # Support multiple scrape times via SCRAPE_TIMES (comma-separated) or legacy SCRAPE_TIME
    scrape_times_raw = os.environ.get("SCRAPE_TIMES", "") or os.environ.get("SCRAPE_TIME", "08:00")
    scrape_entries = [t.strip() for t in scrape_times_raw.split(",") if t.strip()]
    if not scrape_entries:
        scrape_entries = ["08:00"]

    _scheduler = BackgroundScheduler()
    scheduler = _scheduler
    for idx, entry in enumerate(scrape_entries):
        try:
            hour, minute = (int(part) for part in entry.split(":"))
        except ValueError:
            logger.warning("Invalid scrape time '%s'; skipping.", entry)
            continue
        scheduler.add_job(run_scrape, "cron", hour=hour, minute=minute, id=f"scrape_{idx}")
        logger.info("Scheduled scrape at %02d:%02d UTC.", hour, minute)

    # Daily stats email at 07:00 UTC (before most US users wake up)
    scheduler.add_job(send_daily_stats_email, "cron", hour=7, minute=0, id="daily_stats")
    logger.info("Scheduled daily stats email at 07:00 UTC.")

    # Subscriber alert emails once daily at 08:30 UTC (after morning scrape finishes)
    scheduler.add_job(send_subscriber_emails, "cron", hour=8, minute=30, id="daily_subscriber_emails")
    logger.info("Scheduled subscriber alert emails at 08:30 UTC.")

    # Also run once at startup after a 30-second delay.
    scheduler.add_job(
        run_scrape,
        "date",
        run_date=datetime.now(timezone.utc) + timedelta(seconds=30),
        id="startup_scrape",
    )
    scheduler.start()
    logger.info(
        "Background scraper scheduled: %d daily runs, initial run in 30 seconds.",
        len(scrape_entries),
    )


@app.on_event("shutdown")
async def shutdown_event() -> None:
    """Gracefully shutdown the background scraper."""
    global _scheduler
    if _scheduler:
        logger.info("Shutting down background scraper...")
        _scheduler.shutdown(wait=False)  # Don't wait for running jobs
        logger.info("Background scraper stopped.")
