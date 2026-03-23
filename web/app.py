"""OneBoard - FastAPI web application for K-12 school district job board."""
from __future__ import annotations

import collections
import hashlib
import json
import logging
import os
import sys
import threading
import time as _time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, List, Optional

# Ensure project root is on sys.path so we can import sibling packages.
_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from contextlib import asynccontextmanager
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from starlette.concurrency import run_in_threadpool

from storage.postgres_db import PostgresDB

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

from web.services.job_tracker import JobTracker
job_tracker = JobTracker(db)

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
# Salary calculator routes — extracted to web/routes/salary.py
from web.routes.salary import (
    router as _salary_router,
    init_db as _salary_init_db,
    CURRENT_SCHOOL_YEAR as _CURRENT_SCHOOL_YEAR,
    get_roi_verdict,                     # re-exported for tests
    _PERF_LANE_MAP,                      # re-exported for tests
)
_salary_init_db(db)  # inject db into salary router (avoids circular imports)


# Salary name/lane aliases and lane normalization — extracted to web/utils/salary_names.py
from web.utils.salary_names import _SALARY_NAME_ALIASES, _LANE_ALIASES, _normalize_lane_name  # noqa: E402


# =============================================================================
# ### UTILITY FUNCTIONS ###
# Lane normalization, district name matching, slug helpers, email builder,
# Pydantic request models, rate-limit helpers, misc pure functions.
# =============================================================================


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
            # 1b. Already exists in salary data — it's canonical, don't mangle it
            cur.execute(
                "SELECT DISTINCT district_name FROM salary_rules WHERE LOWER(district_name) = %s LIMIT 1",
                (name_lower,),
            )
            row = cur.fetchone()
            if row:
                return row[0]

            # 2. Exact case-insensitive match in districts (job scraper) table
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
        "skipped_districts": result.skipped_districts,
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
    result.skipped_districts = data.get("skipped_districts", [])
    return result

# ---------------------------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------------------------
@asynccontextmanager
async def _lifespan(app: FastAPI):
    await _startup_event()
    yield
    await _shutdown_event()

app = FastAPI(title="OneBoard", version="1.0.0", lifespan=_lifespan)
app.include_router(_salary_router)
# Artemis routes — extracted to web/routes/artemis.py
from web.routes.artemis import router as _artemis_router, _DIG_VAULT_DIR  # noqa: E402
app.include_router(_artemis_router)
# Gemini extraction routes — extracted to web/routes/gemini.py
from web.routes.gemini import router as _gemini_router  # noqa: E402
app.include_router(_gemini_router)
# Analytics routes — extracted to web/routes/analytics.py
from web.routes.analytics import router as _analytics_router  # noqa: E402
app.include_router(_analytics_router)
# Salary Wizard routes — extracted to web/routes/salary_wizard.py
from web.routes.salary_wizard import router as _salary_wizard_router  # noqa: E402
app.include_router(_salary_wizard_router)
# Scrape audit routes — extracted to web/routes/scrape_audit.py
from web.routes.scrape_audit import router as _scrape_audit_router  # noqa: E402
app.include_router(_scrape_audit_router)
# Subscriber, contact, district-request routes — extracted to web/routes/subscribers.py
from web.routes.subscribers import router as _subscribers_router  # noqa: E402
from web.routes.subscribers import (  # noqa: E402 — re-export for test backwards compat
    SubscriberCreate, ContactMessage, DistrictDetectRequest, DistrictRequestBody,
)
app.include_router(_subscribers_router)
# Reports routes — extracted to web/routes/reports.py
from web.routes.reports import router as _reports_router  # noqa: E402
app.include_router(_reports_router)
# Re-export extraction functions used by remaining app.py routes (lines ~4299, ~4621)
# and by artemis.py auto-submit (_get_app()._run_salary_gemini)
from web.services.gemini_extraction import _annotate_salary_rows, _audit_salary_rows, _run_salary_gemini  # noqa: E402

app.add_middleware(GZipMiddleware, minimum_size=500)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://oneboardk12.com",
        "https://www.oneboardk12.com",
    ],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-Admin-Key"],
)


# ---------------------------------------------------------------------------
# Rate limiter — tiered sliding-window counter per IP
# ---------------------------------------------------------------------------
_RATE_WINDOW = int(os.environ.get("RATE_WINDOW", "60"))  # seconds

# Tiered rate limits: endpoint prefix -> (limit per window, descriptive tier name)
# Override per-tier via env: RATE_LIMIT_READ=120, RATE_LIMIT_WRITE=30, etc.
_RATE_LIMITS = {
    "read": {
        "limit": int(os.environ.get("RATE_LIMIT_READ", "60")),
        "endpoints": ("/api/jobs", "/api/districts", "/api/stats", "/api/positions"),
    },
    "write": {
        "limit": int(os.environ.get("RATE_LIMIT_WRITE", "15")),
        "endpoints": ("/api/subscribers", "/api/contact", "/api/districts/detect",
                     "/api/districts/request", "/api/unsubscribe"),
    },
    "calc": {
        "limit": int(os.environ.get("RATE_LIMIT_CALC", "30")),
        "endpoints": (
            "/api/calculate-salary",
            "/api/calculate-lifetime-earnings",
            "/api/salary-roi",
            "/api/salary-compare",
        ),
    },
    "sensitive": {
        "limit": int(os.environ.get("RATE_LIMIT_SENSITIVE", "5")),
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
async def www_redirect(request: Request, call_next):
    """Redirect www.oneboardk12.com → oneboardk12.com (301)."""
    host = request.headers.get("host", "")
    if host.startswith("www."):
        url = str(request.url).replace("://www.", "://", 1)
        return RedirectResponse(url=url, status_code=301)
    return await call_next(request)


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
    _TRACKED_PATHS = {"/", "/index.html", "/salary-calculator"}
    if (response.status_code == 200 and
        request.url.path in _TRACKED_PATHS and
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
    path = request.url.path
    if (
        path == "/admin/salary-guide"
        or path.startswith("/api/admin/cba/pdf/")
        or path.startswith("/api/admin/salary-wizard/pdf/")
    ):
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
    else:
        response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://unpkg.com https://storage.ko-fi.com; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://unpkg.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data: https:; "
        "connect-src 'self'; "
        "frame-src https://ko-fi.com; "
        "object-src 'none'; "
        "base-uri 'self'"
    )
    # Cache static assets (CSS, JS, images) for 1 day
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "public, max-age=86400"
    # HTML pages: short cache + revalidate
    elif not request.url.path.startswith("/api/") and not request.url.path.startswith("/admin"):
        content_type = response.headers.get("content-type", "")
        if "text/html" in content_type:
            response.headers["Cache-Control"] = "public, max-age=300, must-revalidate"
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
# In-memory response cache — extracted to web/cache.py
# ---------------------------------------------------------------------------
from web.cache import _response_cache, _CACHE_TTL, _cache_get, _cache_set, _cache_clear  # noqa: E402


# Static files & templates
_WEB_DIR = Path(__file__).resolve().parent
app.mount("/static", StaticFiles(directory=str(_WEB_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(_WEB_DIR / "templates"))
templates.env.filters["salary"] = lambda v: f"${int(v):,}" if v else "—"
# Cache-busting: injected into all templates as {{ sv }}. Changes on every
# restart/deploy so browsers always fetch the latest JS/CSS.
templates.env.globals["sv"] = str(int(_time.time()))

# ---------------------------------------------------------------------------
# Text processing & serialization — extracted to web/utils/text.py
# ---------------------------------------------------------------------------
import re

from web.utils.text import (  # noqa: E402
    _JS_JUNK_RE, _TITLE_SMALL_WORDS, _TITLE_NOT_ACRONYMS,
    _title_case, _normalize_location, _clean_title,
    _DATE_FORMATS, _validate_date,
    _serialize_row, _serialize_rows,
)

# ---------------------------------------------------------------------------
# Pydantic request/response models
# ---------------------------------------------------------------------------

# Pydantic models re-exported from web.routes.subscribers (see include_router above).

# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

BASE_URL = os.environ.get("BASE_URL", "https://oneboardk12.com")
# Physical mailing address shown in email footers (CAN-SPAM requirement).
# Set EMAIL_PHYSICAL_ADDRESS in your environment to override.
_EMAIL_PHYSICAL_ADDRESS = os.environ.get("EMAIL_PHYSICAL_ADDRESS", "OneBoard, Denver, CO")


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
            bg = "#f5f0eb" if idx % 2 else "#ffffff"
            url = escape(job.get("url", "#"), quote=True)
            job_title = escape(job.get("title", "Untitled"))
            district = escape(job.get("district", ""))
            rows_html += (
                f'<tr style="background:{bg};">'
                f'<td style="padding:10px 14px;border-bottom:1px solid #ede5db;">'
                f'<a href="{url}" style="color:#3a5a78;text-decoration:none;'
                f'font-family:Georgia,serif;">{job_title}</a></td>'
                f'<td style="padding:10px 14px;border-bottom:1px solid #ede5db;color:#6b5c4d;'
                f'font-family:Georgia,serif;">'
                f"{district}</td></tr>"
            )
        truncated_note = ""
        if len(jobs) > max_rows:
            truncated_note = (
                f'<p style="font-size:13px;color:#7d6b5a;margin:8px 0 0;">Showing {max_rows} of '
                f"{len(jobs)} matches.</p>"
            )
        table_html = (
            '<table width="100%" cellpadding="0" cellspacing="0" '
            'style="border-collapse:collapse;margin-top:10px;">'
            '<tr style="background:#f5f0eb;">'
            '<th style="padding:10px 14px;text-align:left;font-size:13px;'
            'color:#56493c;text-transform:uppercase;letter-spacing:0.5px;'
            'font-family:Georgia,serif;">Title</th>'
            '<th style="padding:10px 14px;text-align:left;font-size:13px;'
            'color:#56493c;text-transform:uppercase;letter-spacing:0.5px;'
            'font-family:Georgia,serif;">District</th>'
            f"</tr>{rows_html}</table>{truncated_note}"
        )
    else:
        table_html = (
            '<p style="color:#6b5c4d;font-size:15px;font-family:Georgia,serif;">'
            "No matching jobs right now &mdash; "
            "we'll email you as soon as something comes up.</p>"
        )

    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1.0">'
        "</head><body style=\"margin:0;padding:0;background:#faf8f5;"
        "font-family:Georgia,'Times New Roman',serif;\">"
        '<table width="100%" cellpadding="0" cellspacing="0" style="background:#faf8f5;">'
        "<tr><td align=\"center\" style=\"padding:20px 10px;\">"
        # Container
        '<table width="600" cellpadding="0" cellspacing="0" '
        'style="max-width:600px;width:100%;background:#ffffff;border-radius:8px;'
        'overflow:hidden;box-shadow:0 2px 8px rgba(0,0,0,0.06);'
        'border:1px solid #ede5db;">'
        # Header bar
        "<tr><td style=\"background:#3a5a78;padding:20px 24px;text-align:center;\">"
        f'<img src="{BASE_URL}/static/logo.png" alt="OneBoard" '
        'width="180" height="48" border="0" style="display:block;margin:0 auto;">'
        "</td></tr>"
        # Title + intro
        f"<tr><td style=\"padding:28px 24px 10px;\">"
        f'<h2 style="margin:0 0 10px;color:#3a5a78;font-size:20px;'
        f"font-family:Georgia,serif;\">{escape(title)}</h2>"
        f'<p style="margin:0 0 16px;color:#6b5c4d;font-size:15px;line-height:1.6;'
        f'font-family:Georgia,serif;">'
        f"{intro}</p></td></tr>"
        # Job table
        f'<tr><td style="padding:0 24px 20px;">{table_html}</td></tr>'
        # CTA button
        '<tr><td align="center" style="padding:10px 24px 28px;">'
        f'<a href="{BASE_URL}" style="display:inline-block;background:#3a5a78;color:#ffffff;'
        "padding:12px 28px;border-radius:6px;text-decoration:none;font-size:15px;"
        'font-family:Georgia,serif;font-weight:bold;">View all jobs &rarr;</a></td></tr>'
        # Footer
        '<tr><td style="padding:18px 24px;background:#f5f0eb;'
        'border-top:1px solid #d6cbbf;text-align:center;">'
        f'<span style="font-size:12px;color:#7d6b5a;font-family:Georgia,serif;">'
        f'<a href="{unsub_link}" style="color:#7d6b5a;text-decoration:underline;">Unsubscribe</a>'
        f" &middot; OneBoard</span>"
        f'<br><span style="font-size:9px;color:#f5f0eb;">{_EMAIL_PHYSICAL_ADDRESS}</span>'
        f"</td></tr>"
        "</table></td></tr></table></body></html>"
    )


# =============================================================================
# ### PUBLIC ROUTES ###
# /  /health  /robots.txt  /sitemap.xml  /salary-calculator  /ethics  /privacy
# =============================================================================

@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def index(request: Request):
    """Serve the single-page frontend with server-rendered JobPosting JSON-LD."""
    seo_jobs = []
    try:
        all_districts = await run_in_threadpool(db.get_districts, active_only=True)
        city_state_map = {d["name"]: d.get("city_state", "") for d in all_districts}
        co_names = [d["name"] for d in all_districts if d.get("region", "") in _CO_REGIONS]
        jobs = await run_in_threadpool(db.get_all_jobs, region_districts=co_names)
        for j in jobs:
            j["city_state"] = city_state_map.get(j.get("district", ""), "")
        jobs = rank_jobs(jobs, target_count=100)
        for j in jobs:
            cs = j.get("city_state", "")
            parts = cs.split(",") if cs else []
            seo_jobs.append({
                "title": j.get("title") or "Untitled Position",
                "description": j.get("description_snippet") or f"{j.get('title', 'Position')} at {j.get('district', 'school district')}",
                "district": j.get("district", ""),
                "url": j.get("url", ""),
                "datePosted": j.get("posted_date") or j.get("first_seen") or "",
                "validThrough": j.get("closing_date") or "",
                "addressLocality": (parts[0].strip() if parts else ""),
                "addressRegion": (parts[1].strip() if len(parts) > 1 else "CO"),
            })
    except Exception:
        pass  # Degrade gracefully — page works fine without JSON-LD
    return templates.TemplateResponse(request, "index.html", {"base_url": BASE_URL, "seo_jobs": seo_jobs})


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return FileResponse(str(_WEB_DIR / "static" / "favicon.ico"), media_type="image/x-icon")


@app.get("/health")
async def health_check():
    """Health check endpoint for Render probes."""
    try:
        with db._cursor() as cur:
            cur.execute("SELECT 1")
        pool = db.pool_stats()
        return {"status": "ok", "pool": pool}
    except Exception:
        return JSONResponse({"status": "error"}, status_code=503)


@app.get("/google788cae1bbc37be1c.html", response_class=PlainTextResponse)
async def google_verification():
    """Google Search Console verification file."""
    return "google-site-verification: google788cae1bbc37be1c.html"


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
        (f"{BASE_URL}/#data", lastmod, "weekly", "0.8"),
        (f"{BASE_URL}/#faq", lastmod, "monthly", "0.6"),
        (f"{BASE_URL}/#alerts", lastmod, "monthly", "0.6"),
        (f"{BASE_URL}/#privacy", lastmod, "monthly", "0.5"),
    ]
    # Ghost pages disabled — noindexed and excluded from sitemap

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

_CO_REGIONS = frozenset({
    "Denver Metro", "Northern Colorado", "Pikes Peak",
    "Western Slope", "Southern Colorado", "Central Mountains", "Southwest",
})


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

        # Colorado-only: restrict to CO regions on public frontend
        co_district_names = {d["name"] for d in all_districts if d.get("region", "") in _CO_REGIONS}

        # If region filter is set, get districts in that region and filter
        region_districts = None
        if region:
            region_districts = [d["name"] for d in all_districts if d.get("region", "").lower() == region.lower()]
        else:
            # Default to Colorado districts only
            region_districts = list(co_district_names)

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


@app.get("/api/admin/jobs-by-region")
async def admin_jobs_by_region(
    request: Request,
    region: str = Query(...),
):
    """Return active jobs for a specific region (bypasses Colorado filter). Admin only."""
    import secrets as _secrets
    api_key = request.headers.get("X-Admin-Key", "")
    admin_key = os.environ.get("ADMIN_API_KEY", "")
    if not api_key or not admin_key or not _secrets.compare_digest(api_key, admin_key):
        raise HTTPException(status_code=403, detail="Invalid admin key.")
    categories_filter = request.query_params.get("categories", "")
    title_keywords = request.query_params.get("title_keywords", "")
    try:
        all_districts = await run_in_threadpool(db.get_districts, active_only=True)
        region_districts = [d["name"] for d in all_districts if d.get("region", "") == region]
        cats = [c.strip() for c in categories_filter.split(",") if c.strip()] if categories_filter else None
        jobs = await run_in_threadpool(db.get_all_jobs, region_districts=region_districts, categories=cats)
        # Additional title keyword filter (e.g. "english,ela,language arts")
        if title_keywords:
            kws = [k.strip().lower() for k in title_keywords.split(",") if k.strip()]
            if cats:
                # Include jobs matching categories OR title keywords
                cat_set = set(c.lower() for c in cats)
                jobs = [j for j in jobs if j.get("category", "").lower() in cat_set
                        or any(kw in (j.get("title", "") or "").lower() for kw in kws)]
            else:
                jobs = [j for j in jobs if any(kw in (j.get("title", "") or "").lower() for kw in kws)]
        return JSONResponse(_serialize_rows(jobs))
    except Exception as exc:
        logger.error("admin_jobs_by_region failed: %s", exc)
        raise HTTPException(status_code=500, detail="Internal server error")


@app.get("/api/districts")
async def get_districts():
    """Return all active districts (cached 5 min)."""
    cached = _cache_get("districts")
    if cached is not None:
        return JSONResponse(content=cached)
    try:
        districts = await run_in_threadpool(db.get_districts, active_only=True)
        # Colorado-only on public frontend
        districts = [d for d in districts if d.get("region", "") in _CO_REGIONS]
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
                SELECT DISTINCT ON (ss.district_name) ss.district_name, d.region
                FROM salary_schedules ss
                LEFT JOIN districts d ON d.name = ss.district_name
                LEFT JOIN salary_rules sr ON sr.district_name = ss.district_name
                WHERE COALESCE(sr.hidden_from_calc, FALSE) = FALSE
                  AND COALESCE(sr.status, 'active') = 'active'
                ORDER BY ss.district_name, d.region NULLS LAST
            """)
            rows = cur.fetchall()

            # Districts with a non-zero NBCT stipend in their salary rules
            cur.execute("""
                SELECT DISTINCT district_name FROM salary_rules
                WHERE (stipends ? 'nbct' AND (stipends->>'nbct')::int > 0)
                   OR (stipends ? 'nbct_pct' AND (stipends->>'nbct_pct')::numeric > 0)
            """)
            nbct_districts = {r[0] for r in cur.fetchall()}
    except Exception as exc:
        logger.error("Failed to fetch salary districts: %s", exc)
        raise HTTPException(status_code=500, detail="Could not retrieve salary districts.")

    by_region: dict = {}
    all_names: set = set()
    for name, region in rows:
        r = region or "Colorado"
        by_region.setdefault(r, [])
        if name not in by_region[r]:
            by_region[r].append(name)
        all_names.add(name)

    no_nbct = sorted(all_names - nbct_districts)
    result = {
        "groups": [{"region": r, "districts": by_region[r]} for r in sorted(by_region)],
        "no_nbct_districts": no_nbct,
    }
    _cache_set("salary_districts", result)
    return JSONResponse(content=result)


@app.post("/api/admin/salary-districts/{district_name}/toggle-calc")
async def toggle_salary_calc_visibility(district_name: str, request: Request):
    """Toggle whether a district appears in the public salary calculator."""
    import secrets as _secrets
    api_key = request.headers.get("X-Admin-Key", "")
    admin_key = os.environ.get("ADMIN_API_KEY", "")
    if not api_key or not admin_key or not _secrets.compare_digest(api_key, admin_key):
        raise HTTPException(status_code=403, detail="Invalid admin key.")
    body = await request.json()
    hidden = bool(body.get("hidden", False))
    try:
        await run_in_threadpool(db.set_hidden_from_calc, district_name, hidden)
    except Exception as exc:
        logger.error("toggle_salary_calc_visibility failed for %s: %s", district_name, exc)
        raise HTTPException(status_code=500, detail="Internal server error")
    _response_cache.pop("salary_districts", None)
    logger.info("Salary calc visibility toggled: %s hidden=%s", district_name, hidden)
    return JSONResponse({"ok": True, "district_name": district_name, "hidden": hidden})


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


# Subscriber routes (create, preview, test, unsubscribe) moved to web/routes/subscribers.py


# District detect, request, and contact routes moved to web/routes/subscribers.py


# =============================================================================
# ### SALARY CALCULATOR ###
# /api/salary-rules/{district}  /api/calculate-salary  /api/salary-roi
# /api/calculate-lifetime-earnings  /api/salary-compare
# Floor-match lane logic, step-band conversion, experience cap, stipends.
# =============================================================================

@app.get("/our-data")
async def data_page_redirect(request: Request):
    """Redirect old /our-data URL to the embedded view in index."""
    return RedirectResponse(url="/#data", status_code=301)


@app.get("/api/data-coverage")
async def data_coverage_stats():
    """Public endpoint: returns stats and district list for the Our Data page."""
    # District coordinates for map
    _COORDS = {
        "Denver Public Schools": (39.7392, -104.9903, 88000),
        "Jefferson County Public Schools": (39.7036, -105.0844, 80000),
        "Douglas County SD": (39.3722, -104.8561, 67000),
        "Cherry Creek Schools": (39.6478, -104.8365, 55000),
        "Aurora Public Schools": (39.7294, -104.8319, 38000),
        "Adams 12 Five Star": (39.9205, -104.9903, 36000),
        "St Vrain Valley Schools": (40.1672, -105.1019, 32000),
        "Poudre School District": (40.5853, -105.0844, 30000),
        "Boulder Valley SD": (40.0150, -105.2705, 29000),
        "Academy SD 20": (38.9200, -104.7900, 26000),
        "Colorado Springs District 11": (38.8339, -104.8214, 24000),
        "El Paso County School District 49": (38.8986, -104.7166, 24000),
        "Greeley-Evans District 6": (40.4233, -104.7091, 23000),
        "Mesa County Valley SD 51": (39.0639, -108.5506, 22000),
        "Brighton 27J": (39.9853, -104.8206, 18000),
        "Thompson School District": (40.4233, -105.0766, 16000),
        "Pueblo City Schools D60": (38.2544, -104.6091, 15000),
        "Littleton Public Schools": (39.6133, -105.0166, 14000),
        "Harrison SD 2": (38.7800, -104.7800, 12000),
        "Pueblo County SD 70": (38.3100, -104.5500, 11000),
        "Lewis-Palmer SD 38": (39.0917, -104.8614, 8000),
        "Fountain-Fort Carson SD 8": (38.6822, -104.7007, 7955),
        "Weld County SD RE-4": (40.4748, -104.7714, 8800),
        "Widefield SD 3": (38.7100, -104.7200, 9500),
        "Westminster Public Schools": (39.8367, -105.0372, 9000),
        "Mapleton Public Schools": (39.8186, -104.9572, 9000),
        "Eagle County Schools RE-50J": (39.6403, -106.5217, 7000),
        "Montrose County SD RE-1J": (38.4783, -107.8762, 6000),
        "Delta County SD 50J": (38.7422, -107.8644, 4000),
        "Englewood Schools": (39.6478, -104.9703, 3500),
        "Sheridan SD 2": (39.6469, -105.0244, 5000),
        "Aspen SD 1": (39.1911, -106.8175, 1800),
    }
    _NON_UNION = {
        "Douglas County SD", "Colorado Springs District 11", "Harrison SD 2",
        "Widefield SD 3", "Lewis-Palmer SD 38", "Fountain-Fort Carson SD 8",
        "Weld County SD RE-4",
    }
    try:
        with db._cursor() as cur:
            # Distinct districts
            cur.execute("SELECT DISTINCT district_name FROM salary_schedules")
            all_districts = [r[0] for r in cur.fetchall()]
            # District-years
            cur.execute("SELECT COUNT(DISTINCT district_name || school_year) FROM salary_schedules")
            district_years = cur.fetchone()[0]
            # Total data points
            cur.execute("SELECT COUNT(*) FROM salary_schedules")
            data_points = cur.fetchone()[0]
            # Active districts
            cur.execute("SELECT DISTINCT district_name FROM salary_rules WHERE COALESCE(status, 'active') = 'active'")
            active_set = {r[0] for r in cur.fetchall()}
            # Years per district
            cur.execute("SELECT district_name, COUNT(DISTINCT school_year) FROM salary_schedules GROUP BY district_name")
            years_map = {r[0]: r[1] for r in cur.fetchall()}
    except Exception as exc:
        logger.error("data-coverage query failed: %s", exc)
        raise HTTPException(status_code=500, detail="Internal server error")

    districts_list = []
    for dn in all_districts:
        coords = _COORDS.get(dn)
        if not coords:
            continue
        lat, lon, students = coords
        districts_list.append({
            "name": dn,
            "lat": lat,
            "lon": lon,
            "students": students,
            "years": years_map.get(dn, 0),
            "prod": dn in active_set,
            "nu": dn in _NON_UNION,
        })

    total_students = sum(d["students"] for d in districts_list)
    return JSONResponse({
        "districts": sorted(districts_list, key=lambda d: -d["students"]),
        "stats": {
            "district_count": len(districts_list),
            "district_years": district_years,
            "data_points": data_points,
            # Approximate teacher headcount per district (CDE staffing data)
            # Colorado has ~53,000 total licensed teachers
            "teacher_coverage_pct": min(99, sum(
                {
                    88000:4900, 80000:5200, 67000:3800, 55000:4100, 38000:3200,
                    36000:2800, 32000:2200, 30000:2100, 29000:2400, 26000:1800,
                    24000:1700, 23000:1500, 22000:1400, 18000:1200, 16000:1500,
                    15000:1100, 14000:900, 12000:800, 11000:900, 9500:600,
                    9000:800, 8000:500, 7000:600, 6000:500, 4000:350, 3500:400,
                    1800:200,
                }.get(d["students"], d["students"] // 16) for d in districts_list
            ) * 100 // 53000),
        },
    })


@app.get("/salary-calculator")
async def salary_calculator_page(request: Request):
    """Serve the salary calculator page."""
    return templates.TemplateResponse(request, "salary_calculator.html")


@app.get("/ethics")
@app.get("/privacy")
async def ethics_page_redirect(request: Request):
    """Redirect to embedded privacy view."""
    return RedirectResponse(url="/#privacy", status_code=301)


@app.get("/salary/{district_slug}", response_class=HTMLResponse)
async def salary_district_page(request: Request, district_slug: str):
    """Ghost SEO page for a specific district — minimal CTA to the calculator."""
    district_name = await run_in_threadpool(_slug_to_district, district_slug)
    if not district_name:
        raise HTTPException(status_code=404, detail="District not found")
    # Get other CO salary districts for internal linking
    try:
        with db._cursor() as cur:
            cur.execute("""
                SELECT DISTINCT ss.district_name FROM salary_schedules ss
                LEFT JOIN salary_rules sr ON sr.district_name = ss.district_name
                LEFT JOIN districts d ON d.name = ss.district_name
                WHERE COALESCE(sr.status, 'active') = 'active'
                  AND COALESCE(sr.hidden_from_calc, FALSE) = FALSE
                  AND d.region = ANY(%s)
                  AND ss.district_name != %s
                ORDER BY ss.district_name
            """, (list(_CO_REGIONS), district_name))
            other_districts = [
                {"name": r[0], "slug": _district_to_slug(r[0])}
                for r in cur.fetchall()
            ]
    except Exception:
        other_districts = []
    return templates.TemplateResponse(request, "salary_district.html", {
        "district_name": district_name,
        "district_slug": district_slug,
        "base_url": BASE_URL,
        "other_districts": other_districts,
    })



# Salary calculator endpoints moved to web/routes/salary.py

# _send_district_request_email moved to web/routes/subscribers.py

# =============================================================================
# ### ADMIN PANEL ###
# /admin  /admin/analytics  /admin/scrape  /admin/salary-guide
# /api/admin/scrape-health  /api/admin/scrape-audit  /api/admin/analytics
# /api/admin/trigger-scrape  /api/admin/rescrape  /api/admin/scrape-test
# =============================================================================

@app.get("/admin", response_class=HTMLResponse)
async def admin_dashboard(request: Request):
    """Serve the unified admin dashboard."""
    return templates.TemplateResponse(request, "admin_dashboard.html")


@app.get("/api/admin/role")
async def admin_role(request: Request):
    """Return the user's role (admin or guest) based on their key."""
    from web.auth import get_role
    role = get_role(request)
    return JSONResponse({"role": role})


@app.get("/admin/salary-guide", response_class=HTMLResponse)
async def admin_salary_guide(request: Request):
    return templates.TemplateResponse(request, "admin_salary_guide.html")


@app.get("/admin/analytics")
async def admin_analytics_page(request: Request):
    return RedirectResponse("/admin", status_code=302)


@app.get("/admin/scrape", response_class=HTMLResponse)
async def admin_scrape_page(request: Request):
    return RedirectResponse("/admin", status_code=302)


# Artemis routes moved to web/routes/artemis.py
# Scrape audit routes moved to web/routes/scrape_audit.py


from web.auth import require_admin  # noqa: E402 — FastAPI Depends() auth guard


def _check_admin_key(request: Request) -> None:
    """Legacy wrapper — delegates to the shared require_admin dependency."""
    require_admin(request)


@app.post("/api/admin/send-stats-email")
async def admin_send_stats_email(
    request: Request,
    _: None = Depends(require_admin),
):
    """Admin-only endpoint to trigger daily stats email immediately."""
    try:
        await run_in_threadpool(send_daily_stats_email)
        return {"message": "Stats email sent successfully"}
    except Exception as e:
        logger.error(f"Failed to send stats email: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/admin/import-salary-data")
async def admin_import_salary_data(
    request: Request,
    _: None = Depends(require_admin),
):
    """Admin-only endpoint to import salary data from CSV files."""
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


@app.get("/api/admin/scrape-test")
async def scrape_test(
    request: Request,
    district: str = Query(..., description="District name to test-scrape"),
    _: None = Depends(require_admin),
):
    """Run a scraper for one district without upserting to DB. Returns raw listings."""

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


@app.get("/api/stats")
async def get_stats():
    """Return aggregate stats for the hero section (cached 5 min)."""
    cached = _cache_get("stats")
    if cached is not None:
        return JSONResponse(content=cached)
    try:
        all_dists = await run_in_threadpool(db.get_districts, active_only=True)
        co_names = [d["name"] for d in all_dists if d.get("region", "") in _CO_REGIONS]
        total_districts = len(co_names)

        def _co_job_counts():
            if not co_names:
                return 0, 0
            with db._cursor() as cur:
                ph = ",".join(["%s"] * len(co_names))
                cur.execute(
                    f"SELECT COUNT(*) FROM jobs WHERE is_active = TRUE AND district IN ({ph})",
                    tuple(co_names),
                )
                total = cur.fetchone()[0]
                cur.execute(
                    f"SELECT COUNT(*) FROM jobs WHERE is_active = TRUE AND district IN ({ph}) "
                    f"AND first_seen > NOW() - INTERVAL '7 days'",
                    tuple(co_names),
                )
                new = cur.fetchone()[0]
                return total, new

        total_jobs, new_this_week = await run_in_threadpool(_co_job_counts)
        last_scrape = await run_in_threadpool(db.get_last_scrape_time)
        last_updated = last_scrape.isoformat() if last_scrape else None
    except Exception as exc:
        logger.error("Failed to compute stats: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Could not retrieve stats.")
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

def _load_artemis_csv() -> dict[str, dict]:
    """Load colorado_districts.csv into {lowercase_name: {domain, boarddocs_url, ...}}.

    Used during seeding to merge Artemis portal URLs into the unified districts table.
    """
    import csv as _csv
    csv_path = Path(_PROJECT_ROOT) / "data" / "colorado_districts.csv"
    if not csv_path.exists():
        return {}
    result: dict[str, dict] = {}
    with open(csv_path, newline="", encoding="utf-8") as f:
        for row in _csv.DictReader(f):
            name = (row.get("district") or "").strip()
            if not name:
                continue
            result[name.lower()] = {
                "domain": (row.get("domain") or "").strip(),
                "boarddocs_url": (row.get("boarddocs_url") or "").strip(),
                "diligent_url": (row.get("diligent_url") or "").strip(),
                "boardbook_url": (row.get("boardbook_url") or "").strip(),
                "website_url": (row.get("website_url") or "").strip(),
            }
    return result


# Explicit CSV→YAML name alias map for _match_csv_portal().
# Canonical copy lives in scripts/hydrate_districts.py — keep in sync.
from config.district_aliases import CSV_TO_YAML_NAME as _CSV_TO_YAML_NAME


def _match_csv_portal(name: str, csv_data: dict[str, dict]) -> dict:
    """Match a YAML district name to CSV portal data.  Returns portal dict or empty.

    Uses the explicit alias map rather than substring matching, which could
    silently cross-match similar names (e.g. "Pueblo City Schools" matching
    "Pueblo County School District").
    """
    nl = name.lower()
    # Exact match (YAML name already lowercase in csv_data)
    if nl in csv_data:
        return csv_data[nl]
    # Reverse alias lookup: find CSV names that map to this YAML name
    for csv_lower, yaml_canonical in _CSV_TO_YAML_NAME.items():
        if yaml_canonical == name and csv_lower in csv_data:
            return csv_data[csv_lower]
    return {}


def _infer_portal_type(portal: dict) -> str:
    """Infer board meeting portal type from URLs."""
    if portal.get("boarddocs_url"):
        return "boarddocs"
    if portal.get("diligent_url"):
        return "diligent"
    if portal.get("boardbook_url"):
        return "boardbook"
    return ""


def seed_districts_from_yaml() -> None:
    """Load district_registry.yaml + colorado_districts.csv and upsert into Postgres.

    YAML provides scraper config (all regions). CSV provides Artemis portal URLs
    (Colorado only). Both are merged into the unified districts table.
    """
    from utils.config_loader import load_yaml

    config_dir = Path(_PROJECT_ROOT) / "config"
    registry_path = config_dir / "district_registry.yaml"
    if not registry_path.exists():
        logger.warning("No district_registry.yaml found; skipping seed.")
        return

    registry = load_yaml(str(registry_path))
    all_districts = registry.get("districts", {})

    # Load CSV portal data for merging
    csv_data = _load_artemis_csv()

    count = 0
    for name, info in all_districts.items():
        is_active = info.get("active", True)

        # Merge portal URLs from CSV if available
        portal = _match_csv_portal(name, csv_data)

        added = db.add_district(
            name=name,
            region=info.get("region", ""),
            url=info.get("url", ""),
            scraper=info.get("scraper", "generic_html"),
            notes=info.get("notes", ""),
            city_state=info.get("city_state", ""),
            domain=portal.get("domain", ""),
            boarddocs_url=portal.get("boarddocs_url", ""),
            diligent_url=portal.get("diligent_url", ""),
            boardbook_url=portal.get("boardbook_url", ""),
            website_url=portal.get("website_url", ""),
            portal_type=_infer_portal_type(portal),
        )
        if added:
            count += 1

        # Sync active status from YAML
        db.set_district_active(name, is_active)

    if count:
        logger.info("Seeded %d new districts from YAML.", count)

    # Validate AppliTrack URLs — catch misconfigured districts early
    _validate_applitrack_urls(all_districts)


def _validate_applitrack_urls(all_districts: dict) -> None:
    """Warn on AppliTrack districts whose URL doesn't look like an AppliTrack endpoint."""
    _VALID_DOMAINS = {"applitrack.com", "generalasp.com", "phl.applitrack.com"}
    for name, info in all_districts.items():
        if info.get("scraper") != "applitrack":
            continue
        url = info.get("url", "")
        from urllib.parse import urlparse
        parsed = urlparse(url)
        domain = parsed.netloc.lower()
        if not any(domain == d or domain.endswith("." + d) for d in _VALID_DOMAINS):
            logger.warning(
                "MISCONFIGURED: %s has scraper=applitrack but URL '%s' "
                "doesn't point to an AppliTrack domain. Jobs will likely fail.",
                name, url,
            )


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


_scrape_lock = threading.Lock()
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
    with _scrape_lock:
        if _scrape_running:
            logger.info("Scrape already in progress — skipping.")
            return
        _scrape_running = True

    result = None
    try:
        # Execute scraping via orchestrator
        result = _scrape_orchestrator.run_scrape()
    finally:
        with _scrape_lock:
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

    # Send scrape audit email to admin
    if result is not None:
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

    # Subscriber alert emails are sent once daily via a separate scheduled job,
    # not after every scrape run. See send_subscriber_emails cron job below.


def auto_repair_probe() -> None:
    """Daily probe of NEEDS_REPAIR districts.

    For each broken district, tries a single scrape. If it finds jobs,
    clears the needs_repair flag and re-enables the district for the
    next regular scrape run. If it still fails, does nothing.
    """
    try:
        repair_list = db.get_districts_needing_repair()
    except Exception as exc:
        logger.warning("auto_repair_probe: failed to query repair list: %s", exc)
        return

    if not repair_list:
        return

    logger.info("auto_repair_probe: probing %d broken districts: %s",
                len(repair_list), ", ".join(repair_list))

    for district_name in repair_list:
        try:
            result = _scrape_orchestrator.scrape_single(district_name)
            jobs = result.district_job_counts.get(district_name, 0)
            error = result.district_errors.get(district_name, "")

            if jobs > 0 and not error:
                db.set_district_needs_repair(district_name, False)
                db.set_district_active(district_name, True)
                logger.info("auto_repair_probe: %s recovered (%d jobs) — cleared NEEDS_REPAIR",
                            district_name, jobs)
            else:
                logger.info("auto_repair_probe: %s still broken (jobs=%d, error=%s)",
                            district_name, jobs, error[:80] if error else "none")
        except Exception as exc:
            logger.warning("auto_repair_probe: %s probe failed: %s", district_name, exc)


# Email cron functions extracted to web/services/email_cron.py
from web.services.email_cron import send_subscriber_emails, send_daily_stats_email  # noqa: E402


# ---------------------------------------------------------------------------
# APScheduler startup
# ---------------------------------------------------------------------------

def _restore_scrape_state() -> None:
    """Restore last scrape result from DB so admin dashboard isn't blank after restart."""
    global _last_scrape_result, _last_scrape_timestamp
    try:
        saved = db.load_scrape_summary()
        if saved:
            _last_scrape_result = _dict_to_scrape_result(saved)
            _last_scrape_timestamp = saved.get("timestamp")
            logger.info("Restored scrape summary from DB (timestamp: %s)", _last_scrape_timestamp)
    except Exception as exc:
        logger.warning("Could not restore scrape summary from DB: %s", exc)


def _cleanup_database() -> None:
    """Run startup DB maintenance: clean titles, purge exclusions/old records."""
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

    try:
        purge_excluded_jobs()
    except Exception as exc:
        logger.error("Failed to purge excluded jobs: %s", exc)

    try:
        deleted = db.purge_old_records(days=90)
        if deleted:
            logger.info("Purged %d jobs older than 90 days.", deleted)
    except Exception as exc:
        logger.error("Failed to purge old records: %s", exc)

    try:
        purged = job_tracker.purge_old(48)
        if purged:
            logger.info("Purged %d old job tracking records.", purged)
    except Exception as exc:
        logger.error("Failed to purge job tracking: %s", exc)



def _resume_background_tasks() -> None:
    """Resume interrupted background tasks (extractions, Artemis runs) after deploy."""
    try:
        import web.app as _self_module
        from web.services.task_resumption import resume_interrupted_tasks
        resumed = resume_interrupted_tasks(_self_module)
        if resumed:
            logger.info("Resumed %d interrupted background tasks.", resumed)
    except Exception as exc:
        logger.warning("Task resumption failed (non-fatal): %s", exc)


def _configure_scheduler() -> None:
    """Set up APScheduler with scrape cron, email cron, and maintenance jobs."""
    from apscheduler.schedulers.background import BackgroundScheduler

    global _scheduler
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

    scheduler.add_job(send_daily_stats_email, "cron", hour=7, minute=0, id="daily_stats")
    scheduler.add_job(send_subscriber_emails, "cron", hour=8, minute=30, id="daily_subscriber_emails")
    scheduler.add_job(job_tracker.purge_old, "interval", hours=6, args=[48], id="purge_job_tracking")
    scheduler.add_job(auto_repair_probe, "cron", hour=3, minute=0, id="auto_repair_probe")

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


async def _startup_event() -> None:
    """Seed districts, clean DB, resume tasks, and start the background scraper."""
    try:
        seed_districts_from_yaml()
    except Exception as exc:
        logger.error("Failed to seed districts: %s", exc)

    _restore_scrape_state()
    _cleanup_database()
    _resume_background_tasks()

    if os.environ.get("RUN_SCRAPER", "").lower() != "true":
        logger.info("RUN_SCRAPER is not enabled; background scraper will not run.")
        return

    _configure_scheduler()


async def _shutdown_event() -> None:
    """Gracefully shutdown the background scraper."""
    global _scheduler
    if _scheduler:
        logger.info("Shutting down background scraper...")
        _scheduler.shutdown(wait=False)  # Don't wait for running jobs
        logger.info("Background scraper stopped.")
