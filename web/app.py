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

from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, validator
from starlette.concurrency import run_in_threadpool

from storage.postgres_db import PostgresDB, _generate_job_id
from storage.models import JobListing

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
# Rate limiter — simple sliding-window counter per IP
# ---------------------------------------------------------------------------
_RATE_LIMIT = 10          # max requests per window
_RATE_WINDOW = 60         # seconds
_rate_buckets: dict[str, collections.deque] = {}
_RATE_LIMITED_PREFIXES = ("/api/jobs", "/api/subscribers", "/api/preview-alert",
                          "/api/test-alert", "/api/contact", "/api/districts/detect",
                          "/api/districts/request", "/api/unsubscribe")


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
            # Hash IP for privacy
            client_ip = request.client.host if request.client else "unknown"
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
    """Leaky-bucket rate limiter for search/subscribe endpoints."""
    path = request.url.path
    if any(path.startswith(p) for p in _RATE_LIMITED_PREFIXES):
        ip = request.headers.get("x-forwarded-for", request.client.host or "unknown").split(",")[0].strip()
        now = _time.monotonic()

        if ip not in _rate_buckets:
            _rate_buckets[ip] = collections.deque()
        bucket = _rate_buckets[ip]

        # Expire old entries
        while bucket and bucket[0] < now - _RATE_WINDOW:
            bucket.popleft()

        if len(bucket) >= _RATE_LIMIT:
            return JSONResponse(
                {"detail": "Too many requests. Please try again in a minute."},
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


def _email_from(address: str) -> str:
    """Format a display-name From header for outbound emails."""
    return f"OneBoard Alerts <{address}>"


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
        f" &middot; OneBoard</span></td></tr>"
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
        f"Sitemap: {BASE_URL}/sitemap.xml\n"
    )


@app.get("/sitemap.xml")
async def sitemap_xml():
    """Serve a basic XML sitemap."""
    last_scrape = db.get_last_scrape_time()
    lastmod = last_scrape.strftime("%Y-%m-%d") if last_scrape else datetime.now(timezone.utc).strftime("%Y-%m-%d")
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        "  <url>\n"
        f"    <loc>{BASE_URL}/</loc>\n"
        f"    <lastmod>{lastmod}</lastmod>\n"
        "    <changefreq>daily</changefreq>\n"
        "  </url>\n"
        "</urlset>\n"
    )
    return Response(content=xml, media_type="application/xml")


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
    import smtplib
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText

    gmail_address = os.environ.get("GMAIL_ADDRESS")
    gmail_password = os.environ.get("GMAIL_APP_PASSWORD")
    if not gmail_address or not gmail_password:
        return

    email_addr = subscriber.get("email", "")
    if not email_addr:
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

        msg = MIMEMultipart("alternative")
        msg["Subject"] = f"Welcome to OneBoard \u2014 {len(matching_jobs)} jobs match your alert"
        msg["From"] = _email_from(gmail_address)
        msg["To"] = email_addr
        msg.attach(MIMEText(html_body, "html"))

        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(gmail_address, gmail_password)
            server.sendmail(gmail_address, email_addr, msg.as_string())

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
    import smtplib
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText

    gmail_address = os.environ.get("GMAIL_ADDRESS")
    gmail_password = os.environ.get("GMAIL_APP_PASSWORD")

    if not gmail_address or not gmail_password:
        raise HTTPException(status_code=500, detail="Email credentials not configured on server.")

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

        msg = MIMEMultipart("alternative")
        msg["Subject"] = f"OneBoard - Test Alert ({len(matching_jobs)} jobs)"
        msg["From"] = _email_from(gmail_address)
        msg["To"] = body.email
        msg.attach(MIMEText(html_body, "html"))

        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(gmail_address, gmail_password)
            server.sendmail(gmail_address, body.email, msg.as_string())

        logger.info("Sent test alert email to %s (%d jobs).", body.email, len(matching_jobs))
        return JSONResponse(content={"message": f"Test email sent to {body.email} with {len(matching_jobs)} jobs.", "count": len(matching_jobs)})
    except smtplib.SMTPException as exc:
        logger.error("Failed to send test alert email: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to send test email.")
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

    import smtplib
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText

    gmail_address = os.environ.get("GMAIL_ADDRESS")
    gmail_password = os.environ.get("GMAIL_APP_PASSWORD")
    admin_email = os.environ.get("ADMIN_EMAIL", gmail_address)

    if not gmail_address or not gmail_password:
        logger.warning("Gmail credentials not configured; cannot send contact email.")
        # Still accept the message — just log it
        logger.info("Contact message from %s: %s", body.email or "(anonymous)", body.message)
        return JSONResponse(content={"message": "Thanks for your feedback!"}, status_code=201)

    from_label = body.email or "Anonymous"
    html_body = (
        f"<html><body>"
        f"<h2>OneBoard Feedback</h2>"
        f"<p><strong>From:</strong> {from_label}</p>"
        f"<p><strong>Message:</strong></p>"
        f"<p style='white-space:pre-wrap;'>{body.message}</p>"
        f"</body></html>"
    )

    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = f"OneBoard Feedback{' from ' + body.email if body.email else ''}"
        msg["From"] = _email_from(gmail_address)
        msg["To"] = admin_email
        if body.email:
            msg["Reply-To"] = body.email
        msg.attach(MIMEText(html_body, "html"))

        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(gmail_address, gmail_password)
            server.sendmail(gmail_address, admin_email, msg.as_string())

        logger.info("Sent contact email from %s.", from_label)
    except Exception as exc:
        logger.error("Failed to send contact email: %s", exc)

    return JSONResponse(content={"message": "Thanks for your feedback!"}, status_code=201)


# ---------------------------------------------------------------------------
# Salary Calculator
# ---------------------------------------------------------------------------

@app.get("/salary-calculator")
async def salary_calculator_page(request: Request):
    """Serve the salary calculator page."""
    return templates.TemplateResponse("salary_calculator.html", {"request": request})


@app.get("/ethics")
@app.get("/privacy")
async def ethics_page(request: Request):
    """Serve the data ethics and privacy page."""
    return templates.TemplateResponse("ethics.html", {"request": request})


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
    from services.salary_validator import (
        validate_experience_years,
        validate_salary_calculation_result,
        SalaryValidationError
    )

    district = body.get("district")
    experience = int(body.get("experience", 0))
    lane = body.get("lane")
    nbct = body.get("nbct", False)

    if not district or not lane:
        raise HTTPException(status_code=400, detail="District and lane are required")

    # Validate input experience before processing
    try:
        validate_experience_years(experience)
    except SalaryValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))

    try:
        # Get rules
        with db._cursor() as cur:
            cur.execute(
                "SELECT max_entry_experience, stipends, school_year FROM salary_rules WHERE district_name = %s",
                (district,)
            )
            rules = cur.fetchone()
            if not rules:
                raise HTTPException(status_code=404, detail="District salary data not found")

            max_exp, stipends_json, school_year = rules
            stipends = stipends_json or {}

            # Apply max experience rule
            credited_exp = min(experience, max_exp) if max_exp else experience

            # Get base salary with fallback for unavailable lanes
            # If PhD not available, try MA+60, then MA+45, etc.
            lane_fallbacks = {
                "PhD": ["MA+60", "MA+45", "MA+30", "MA+15", "MA"],
                "MA+60": ["MA+45", "MA+30", "MA+15", "MA"],
                "MA+45": ["MA+30", "MA+15", "MA"],
                "MA+30": ["MA+15", "MA"],
                "MA+15": ["MA"],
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

            if not salary_row:
                raise HTTPException(status_code=404, detail="Salary data not available for this combination")

            base_salary = salary_row[0]
            total_salary = base_salary
            applied_stipends = []

            # Add stipends
            if nbct and "nbct" in stipends:
                nbct_amount = stipends["nbct"]
                total_salary += nbct_amount
                applied_stipends.append({"name": "NBCT Certification", "amount": nbct_amount})

            # Build notes
            notes = ""
            if experience > credited_exp:
                notes = f"Experience capped at {max_exp} years for new hires. Your {experience} years of experience will be credited as {credited_exp} years."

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


def _send_district_request_email(name: str, url: str, region: str, platform: str) -> None:
    """Send an email to the admin with a district addition request."""
    import smtplib
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText

    gmail_address = os.environ.get("GMAIL_ADDRESS")
    gmail_password = os.environ.get("GMAIL_APP_PASSWORD")
    admin_email = os.environ.get("ADMIN_EMAIL", gmail_address)

    if not gmail_address or not gmail_password:
        logger.warning("Gmail credentials not configured; cannot send district request email.")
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

    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = f"OneBoard - District Request: {name}"
        msg["From"] = _email_from(gmail_address)
        msg["To"] = admin_email
        msg.attach(MIMEText(html_body, "html"))

        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(gmail_address, gmail_password)
            server.sendmail(gmail_address, admin_email, msg.as_string())

        logger.info("Sent district request email for %s to %s.", name, admin_email)
    except Exception as exc:
        logger.error("Failed to send district request email: %s", exc)


@app.get("/admin/analytics")
async def admin_analytics_page(request: Request):
    """Serve the admin analytics dashboard page."""
    return templates.TemplateResponse("admin_analytics.html", {"request": request})


@app.get("/api/admin/analytics")
async def admin_analytics(
    key: str = Query(..., description="Admin API key"),
    days: int = Query(30, description="Number of days to analyze"),
):
    """Admin-only endpoint to view site analytics."""
    import secrets as _secrets
    admin_api_key = os.environ.get("ADMIN_API_KEY", "")
    if not admin_api_key or not _secrets.compare_digest(key, admin_api_key):
        raise HTTPException(status_code=403, detail="Invalid admin key.")

    try:
        stats = await run_in_threadpool(db.get_pageview_stats, days)
        return JSONResponse(stats)
    except Exception as e:
        logger.error(f"Failed to get analytics: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/admin/send-stats-email")
async def admin_send_stats_email(
    key: str = Query(..., description="Admin API key"),
):
    """Admin-only endpoint to trigger daily stats email immediately."""
    import secrets as _secrets
    admin_api_key = os.environ.get("ADMIN_API_KEY", "")
    if not admin_api_key or not _secrets.compare_digest(key, admin_api_key):
        raise HTTPException(status_code=403, detail="Invalid admin key.")

    try:
        await run_in_threadpool(send_daily_stats_email)
        return {"message": "Stats email sent successfully"}
    except Exception as e:
        logger.error(f"Failed to send stats email: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/admin/import-salary-data")
async def admin_import_salary_data(
    key: str = Query(..., description="Admin API key"),
):
    """Admin-only endpoint to import salary data from CSV files."""
    import secrets as _secrets
    import sys
    from pathlib import Path

    admin_api_key = os.environ.get("ADMIN_API_KEY", "")
    if not admin_api_key or not _secrets.compare_digest(key, admin_api_key):
        raise HTTPException(status_code=403, detail="Invalid admin key.")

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


@app.post("/api/admin/trigger-scrape")
async def trigger_scrape(
    background_tasks: BackgroundTasks,
    key: str = Query(..., description="Admin API key"),
):
    """Admin-only endpoint to manually trigger a full scrape run."""
    import secrets as _secrets
    admin_api_key = os.environ.get("ADMIN_API_KEY", "")
    if not admin_api_key or not _secrets.compare_digest(key, admin_api_key):
        raise HTTPException(status_code=403, detail="Invalid admin key.")

    # Check if scrape is already running
    global _scrape_running
    if _scrape_running:
        return {"message": "Scrape already in progress. Please wait for it to complete."}

    # Trigger scrape in background
    background_tasks.add_task(run_scrape)
    return {"message": "Scrape triggered successfully. This will take several minutes to complete."}


@app.get("/api/admin/scrape-test")
async def scrape_test(
    district: str = Query(..., description="District name to test-scrape"),
    key: str = Query(..., description="Admin API key"),
):
    """Run a scraper for one district without upserting to DB. Returns raw listings."""
    import secrets as _secrets
    admin_api_key = os.environ.get("ADMIN_API_KEY", "")
    if not admin_api_key or not _secrets.compare_digest(key, admin_api_key):
        raise HTTPException(status_code=403, detail="Invalid admin key.")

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
        ninety_days_ago = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
        one_week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        total_jobs = await run_in_threadpool(db.count_jobs_since, ninety_days_ago)
        total_districts = await run_in_threadpool(db.count_active_districts)
        new_this_week = await run_in_threadpool(db.count_new_jobs_since, one_week_ago)
        last_scrape = await run_in_threadpool(db.get_last_scrape_time)
        last_updated = last_scrape.isoformat() if last_scrape else None
    except Exception as exc:
        logger.error("Failed to compute stats: %s", exc)
        raise HTTPException(status_code=500, detail="Could not retrieve stats.")
    result = {
        "total_jobs": total_jobs,
        "total_districts": total_districts,
        "new_this_week": new_this_week,
        "last_updated": last_updated,
    }
    _cache_set("stats", result)
    return JSONResponse(content=result)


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

    sql = f"DELETE FROM jobs WHERE {where};"

    with db._cursor() as cur:
        cur.execute(sql, params)
        deleted = cur.rowcount

    if deleted:
        logger.info("Purged %d jobs matching exclusion terms.", deleted)


_scrape_running = False
_scheduler = None


def run_scrape() -> None:
    """Execute a full scrape cycle across all active districts."""
    global _scrape_running
    if _scrape_running:
        logger.info("Scrape already in progress — skipping.")
        return
    _scrape_running = True

    import random
    import time
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError

    _DISTRICT_TIMEOUT = 120  # seconds per district
    _MAX_RETRIES = 3         # retries on TimeoutError before giving up

    logger.info("Starting scheduled scrape run.")
    try:
        from scrapers.base import BaseScraper
        from scrapers.registry import get_scraper
        from utils.config_loader import load_job_titles, load_yaml
        from utils.text_match import matches_any_title, is_excluded, get_exclusion_reason

        config_dir = Path(_PROJECT_ROOT) / "config"
        title_patterns = load_job_titles(str(config_dir / "job_titles.txt"))

        # Launch a shared Playwright browser for all browser-based scrapers
        # so we don't spin up 4 separate Chromium processes on Render.
        _pw_context = None
        try:
            from playwright.sync_api import sync_playwright
            _pw_context = sync_playwright().start()
            BaseScraper._shared_browser = _pw_context.chromium.launch(headless=True)
            logger.info("Shared Playwright browser launched for scrape run.")
        except Exception as exc:
            logger.info("Playwright not available — browser scrapers will self-manage: %s", exc)
            _pw_context = None

        # Get active districts from the database
        districts = db.get_districts(active_only=True)
        total_new = 0
        excluded_jobs = []  # collect (title, district, exclusion_term) tuples
        missing_location_jobs = []  # collect (title, district) tuples
        zero_job_districts = []  # districts that returned 0 jobs
        district_job_counts = {}  # {district_name: jobs_found} for summary
        district_scrapers = {}  # {district_name: scraper_type} for audit
        stale_districts = []  # (name, prev_count, curr_count) for >50% drops
        auto_disabled_districts = []  # districts auto-disabled after 3 consecutive 0-job runs
        url_updated_districts = []  # (name, old_url, new_url) for redirect updates

        # Get previous run counts for staleness detection
        try:
            prev_counts = db.get_previous_scrape_counts()
        except Exception:
            prev_counts = {}

        from scrapers.base import _random_ua, ScraperBlocked

        # Default scraping settings
        scraping_settings = {
            "request_delay_seconds": 2,
            "request_timeout_seconds": 30,
            "user_agent": _random_ua(),
            "max_retries": 2,
        }

        for dist in districts:
            name = dist["name"]
            scraper_type = dist["scraper"]
            url = dist["url"]

            # Build a district_config dict matching what get_scraper expects
            district_config = {
                "name": name,
                "url": url,
                "scraper": scraper_type,
            }

            # Inter-district jitter to avoid platform-wide bot detection
            if dist is not districts[0]:
                jitter = random.uniform(5, 15)
                logger.info("Waiting %.1fs before next district...", jitter)
                time.sleep(jitter)

            logger.info("Scraping %s (%s)...", name, scraper_type)
            start_time = time.time()
            try:
                def _scrape_district():
                    s = get_scraper(district_config, scraping_settings)
                    return s, s.fetch_listings()

                # Browser-based scrapers must run in the same thread as the
                # shared Playwright browser — run them directly with no executor.
                # Non-browser scrapers use a ThreadPoolExecutor for timeout safety.
                uses_browser = scraper_type in ("browser", "redrover")

                scraper = None
                raw_listings = []
                for attempt in range(1, _MAX_RETRIES + 1):
                    try:
                        if uses_browser:
                            scraper, raw_listings = _scrape_district()
                        else:
                            with ThreadPoolExecutor(max_workers=1) as executor:
                                future = executor.submit(_scrape_district)
                                scraper, raw_listings = future.result(timeout=_DISTRICT_TIMEOUT)
                        break  # success
                    except FuturesTimeoutError:
                        if attempt < _MAX_RETRIES:
                            logger.warning(
                                "Scrape attempt %d/%d timed out for %s — retrying",
                                attempt, _MAX_RETRIES, name,
                            )
                            time.sleep(random.uniform(3, 8))
                        else:
                            raise  # final attempt — propagate to outer handler

                matched = 0

                district_job_counts[name] = len(raw_listings)
                district_scrapers[name] = scraper_type

                # Check for URL redirect and persist if meaningful
                if getattr(scraper, "_redirected_url", None):
                    new_url = scraper._redirected_url
                    if new_url != url:
                        logger.info(
                            "%s: URL updated %s → %s", name, url, new_url,
                        )
                        db.update_district_url(name, new_url)
                        url_updated_districts.append((name, url, new_url))

                if not raw_listings:
                    zero_job_districts.append(name)
                    # Auto-disable after 5 consecutive 0-job runs
                    try:
                        consecutive_zeros = db.get_consecutive_zero_runs(name)
                        # +1 because the current run hasn't been logged yet
                        if consecutive_zeros + 1 >= 5:
                            db.set_district_active(name, False)
                            auto_disabled_districts.append(name)
                            logger.warning(
                                "%s: auto-disabled after %d consecutive 0-job runs",
                                name, consecutive_zeros + 1,
                            )
                    except Exception as exc:
                        logger.error("Failed to check consecutive zeros for %s: %s", name, exc)

                # Staleness detection: flag >50% drop from previous run
                prev = prev_counts.get(name)
                if prev and prev >= 10 and len(raw_listings) < prev * 0.5:
                    stale_districts.append((name, prev, len(raw_listings)))
                    logger.warning(
                        "%s: job count dropped %d → %d (>50%% decrease)",
                        name, prev, len(raw_listings),
                    )

                # Track jobs with empty locations
                empty_loc = sum(1 for l in raw_listings if not (l.location and l.location.strip()))
                if empty_loc:
                    logger.warning("%s: %d of %d jobs have no location", name, empty_loc, len(raw_listings))
                    for l in raw_listings:
                        if not (l.location and l.location.strip()):
                            missing_location_jobs.append((_clean_title(l.title), name))

                for listing in raw_listings:
                    # Clean up JavaScript artifacts in titles
                    listing.title = _clean_title(listing.title)

                    # Check exclusions first — capture the reason
                    reason = get_exclusion_reason(listing.title, title_patterns, listing.location or "")
                    if reason:
                        excluded_jobs.append((listing.title, name, reason))
                        continue

                    # Categorize if possible, otherwise "other"
                    cat = matches_any_title(
                        listing.title, title_patterns, listing.location or ""
                    )
                    listing.category = cat if cat else "other"
                    matched += 1

                    inserted = db.upsert_job(listing)
                    if inserted:
                        total_new += 1

                duration = time.time() - start_time
                db.log_scrape_run(
                    district=name,
                    jobs_found=len(raw_listings),
                    jobs_matched=matched,
                    new_jobs=total_new,
                    duration_seconds=duration,
                )
            except FuturesTimeoutError:
                duration = time.time() - start_time
                logger.error("Scrape timed out for %s after %ds", name, _DISTRICT_TIMEOUT)
                db.log_scrape_run(
                    district=name,
                    errors=f"Timed out after {_DISTRICT_TIMEOUT}s",
                    duration_seconds=duration,
                )
            except ScraperBlocked as exc:
                duration = time.time() - start_time
                logger.warning("Scraper blocked for %s: %s — skipping", name, exc)
                db.log_scrape_run(
                    district=name,
                    errors=f"Blocked: {exc}",
                    duration_seconds=duration,
                )
            except Exception as exc:
                duration = time.time() - start_time
                logger.error("Scrape failed for %s: %s", name, exc)
                db.log_scrape_run(
                    district=name,
                    errors=str(exc),
                    duration_seconds=duration,
                )

        ok_count = len(districts) - len(zero_job_districts)
        logger.info(
            "Scrape complete. %d new jobs upserted. "
            "Scrape health: %d districts OK, %d returned 0 jobs%s",
            total_new,
            ok_count,
            len(zero_job_districts),
            f": {zero_job_districts}" if zero_job_districts else "",
        )
    except Exception as exc:
        logger.error("Fatal error during scrape run: %s", exc)
        zero_job_districts = []
        district_job_counts = {}
        stale_districts = []
    finally:
        # Clean up shared Playwright browser
        try:
            if BaseScraper._shared_browser:
                BaseScraper._shared_browser.close()
                BaseScraper._shared_browser = None
            if _pw_context:
                _pw_context.stop()
        except Exception:
            pass
        _scrape_running = False

    # Invalidate response cache so fresh data is served immediately.
    _cache_clear()

    # After scraping, send email notifications.
    try:
        send_subscriber_emails()
    except Exception as exc:
        logger.error("Failed to send subscriber emails: %s", exc)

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

    # Send exclusion audit email to admin
    try:
        send_exclusion_audit(
            excluded_jobs, missing_location_jobs, zero_job_districts,
            district_job_counts, stale_districts,
            auto_disabled_districts, url_updated_districts,
            district_scrapers=district_scrapers,
            prev_counts=prev_counts,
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
    """Email the admin a scrape audit report.

    Sections (in order, each optional):
    - Auto-disabled districts (5 consecutive 0-job runs)
    - URL redirects detected and updated
    - Scraper health: districts that returned 0 jobs
    - Staleness alerts: districts with >50% job count drop
    - Per-district job count summary table
    - Exclusion audit: jobs excluded and the matching term
    - Missing locations: jobs with no location extracted
    """
    if (not excluded_jobs and not missing_location_jobs
            and not zero_job_districts and not district_job_counts
            and not stale_districts and not auto_disabled_districts
            and not url_updated_districts and not aged_out_jobs):
        return

    import smtplib
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText

    gmail_address = os.environ.get("GMAIL_ADDRESS")
    gmail_password = os.environ.get("GMAIL_APP_PASSWORD")
    admin_email = os.environ.get("ADMIN_EMAIL", gmail_address)

    if not gmail_address or not gmail_password:
        logger.warning("Gmail credentials not configured; skipping exclusion audit email.")
        return

    rows_html = ""
    for title, district, term in sorted(excluded_jobs, key=lambda x: x[1]):
        rows_html += (
            f"<tr>"
            f"<td style='padding:8px;border-bottom:1px solid #eee;'>{title}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #eee;'>{district}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #eee;'><code>{term}</code></td>"
            f"</tr>"
        )

    # Build missing-locations section
    missing_loc_html = ""
    if missing_location_jobs:
        missing_rows = ""
        for title, district in sorted(missing_location_jobs, key=lambda x: x[1]):
            missing_rows += (
                f"<tr>"
                f"<td style='padding:8px;border-bottom:1px solid #eee;'>{title}</td>"
                f"<td style='padding:8px;border-bottom:1px solid #eee;'>{district}</td>"
                f"</tr>"
            )
        missing_loc_html = (
            f"<h2 style='color:#1e3a5f;margin-top:32px;'>Missing Locations &mdash; {len(missing_location_jobs)} Jobs</h2>"
            f"<p style='color:#666;'>These jobs had no location/school extracted from the source.</p>"
            f"<table style='border-collapse:collapse;width:100%;'>"
            f"<tr style='background:#f5f5f5;'>"
            f"<th style='padding:8px;text-align:left;'>Title</th>"
            f"<th style='padding:8px;text-align:left;'>District</th>"
            f"</tr>"
            f"{missing_rows}"
            f"</table>"
        )

    # Build exclusion section (may be empty if only missing locations)
    exclusion_html = ""
    if excluded_jobs:
        exclusion_html = (
            f"<h2 style='color:#1e3a5f;'>Exclusion Audit &mdash; {len(excluded_jobs)} Jobs Excluded</h2>"
            f"<p style='color:#666;'>The following jobs were excluded during the latest scrape. "
            f"Review this list to catch any accidental exclusions.</p>"
            f"<table style='border-collapse:collapse;width:100%;'>"
            f"<tr style='background:#f5f5f5;'>"
            f"<th style='padding:8px;text-align:left;'>Title</th>"
            f"<th style='padding:8px;text-align:left;'>District</th>"
            f"<th style='padding:8px;text-align:left;'>Excluded By</th>"
            f"</tr>"
            f"{rows_html}"
            f"</table>"
        )

    # Build scraper health section
    health_html = ""
    if zero_job_districts:
        district_items = "".join(f"<li>{d}</li>" for d in sorted(zero_job_districts))
        health_html = (
            f"<h2 style='color:#c0392b;margin-top:32px;'>Scraper Health &mdash; "
            f"{len(zero_job_districts)} Districts Returned 0 Jobs</h2>"
            f"<p style='color:#666;'>These districts returned zero job listings. "
            f"The scraper URL may have changed or the site may be down.</p>"
            f"<ul>{district_items}</ul>"
        )

    # Build staleness alert section
    stale_html = ""
    if stale_districts:
        stale_rows = ""
        for name, prev, curr in sorted(stale_districts, key=lambda x: x[0]):
            pct = round((1 - curr / prev) * 100) if prev else 0
            stale_rows += (
                f"<tr>"
                f"<td style='padding:8px;border-bottom:1px solid #eee;'>{name}</td>"
                f"<td style='padding:8px;border-bottom:1px solid #eee;'>{prev}</td>"
                f"<td style='padding:8px;border-bottom:1px solid #eee;'>{curr}</td>"
                f"<td style='padding:8px;border-bottom:1px solid #eee;color:#c0392b;'>-{pct}%</td>"
                f"</tr>"
            )
        stale_html = (
            f"<h2 style='color:#e67e22;margin-top:32px;'>Staleness Alert &mdash; "
            f"{len(stale_districts)} Districts With Large Drop</h2>"
            f"<p style='color:#666;'>These districts returned significantly fewer jobs than "
            f"the previous run (&gt;50% decrease). Pagination may be broken or the site may have changed.</p>"
            f"<table style='border-collapse:collapse;width:100%;'>"
            f"<tr style='background:#f5f5f5;'>"
            f"<th style='padding:8px;text-align:left;'>District</th>"
            f"<th style='padding:8px;text-align:left;'>Previous</th>"
            f"<th style='padding:8px;text-align:left;'>Current</th>"
            f"<th style='padding:8px;text-align:left;'>Change</th>"
            f"</tr>"
            f"{stale_rows}"
            f"</table>"
        )

    # Build per-district health dashboard with color-coded status
    summary_html = ""
    if district_job_counts:
        _prev = prev_counts or {}
        _scrapers = district_scrapers or {}
        _zero = set(zero_job_districts or [])
        _stale_names = {s[0] for s in (stale_districts or [])}
        _disabled = set(auto_disabled_districts or [])
        total = sum(district_job_counts.values())

        green_count = 0
        yellow_count = 0
        red_count = 0
        summary_rows = ""
        for name in sorted(district_job_counts.keys()):
            count = district_job_counts[name]
            scraper = _scrapers.get(name, "unknown")
            prev = _prev.get(name)

            # Determine health status
            if name in _disabled:
                flag = "\U0001F534"  # red circle
                status = "Auto-disabled"
                row_bg = "#fde8e8"
                red_count += 1
            elif count == 0:
                flag = "\U0001F534"  # red circle
                status = "0 jobs"
                row_bg = "#fde8e8"
                red_count += 1
            elif name in _stale_names:
                flag = "\U0001F7E1"  # yellow circle
                pct = round((1 - count / prev) * 100) if prev else 0
                status = f"{count} jobs (-{pct}%)"
                row_bg = "#fef9e7"
                yellow_count += 1
            else:
                flag = "\U0001F7E2"  # green circle
                change = ""
                if prev is not None and prev > 0:
                    diff = count - prev
                    if diff != 0:
                        sign = "+" if diff > 0 else ""
                        change = f" ({sign}{diff})"
                status = f"{count} jobs{change}"
                row_bg = "#e8f8e8"
                green_count += 1

            summary_rows += (
                f"<tr style='background:{row_bg};'>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #e0e0e0;font-size:16px;width:30px;'>{flag}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #e0e0e0;font-weight:600;'>{name}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #e0e0e0;color:#666;'>{scraper}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #e0e0e0;'>{status}</td>"
                f"</tr>"
            )

        header_flags = (
            f"\U0001F7E2 {green_count} healthy"
            + (f" &nbsp; \U0001F7E1 {yellow_count} warning" if yellow_count else "")
            + (f" &nbsp; \U0001F534 {red_count} down" if red_count else "")
        )
        summary_html = (
            f"<h2 style='color:#1e3a5f;margin-top:32px;'>Scraper Health &mdash; {total} Total Jobs</h2>"
            f"<p style='color:#555;font-size:0.95rem;'>{header_flags}</p>"
            f"<table style='border-collapse:collapse;width:100%;'>"
            f"<tr style='background:#f5f5f5;'>"
            f"<th style='padding:8px;text-align:left;width:30px;'></th>"
            f"<th style='padding:8px;text-align:left;'>District</th>"
            f"<th style='padding:8px;text-align:left;'>Platform</th>"
            f"<th style='padding:8px;text-align:left;'>Status</th>"
            f"</tr>"
            f"{summary_rows}"
            f"</table>"
        )

    # Build auto-disabled section
    disabled_html = ""
    if auto_disabled_districts:
        disabled_items = "".join(f"<li>{d}</li>" for d in sorted(auto_disabled_districts))
        disabled_html = (
            f"<h2 style='color:#c0392b;margin-top:32px;'>Auto-Disabled &mdash; "
            f"{len(auto_disabled_districts)} District(s)</h2>"
            f"<p style='color:#666;'>These districts were automatically disabled after "
            f"5 consecutive scrape runs that returned 0 jobs. "
            f"To re-enable, set <code>active = TRUE</code> in the districts table.</p>"
            f"<ul>{disabled_items}</ul>"
        )

    # Build URL-updated section
    url_updated_html = ""
    if url_updated_districts:
        url_rows = ""
        for name, old_url, new_url in sorted(url_updated_districts, key=lambda x: x[0]):
            url_rows += (
                f"<tr>"
                f"<td style='padding:8px;border-bottom:1px solid #eee;'>{name}</td>"
                f"<td style='padding:8px;border-bottom:1px solid #eee;'><code>{old_url}</code></td>"
                f"<td style='padding:8px;border-bottom:1px solid #eee;'><code>{new_url}</code></td>"
                f"</tr>"
            )
        url_updated_html = (
            f"<h2 style='color:#2980b9;margin-top:32px;'>URL Updates &mdash; "
            f"{len(url_updated_districts)} Redirect(s) Detected</h2>"
            f"<p style='color:#666;'>These district URLs were automatically updated after "
            f"detecting a redirect or fallback endpoint.</p>"
            f"<table style='border-collapse:collapse;width:100%;'>"
            f"<tr style='background:#f5f5f5;'>"
            f"<th style='padding:8px;text-align:left;'>District</th>"
            f"<th style='padding:8px;text-align:left;'>Old URL</th>"
            f"<th style='padding:8px;text-align:left;'>New URL</th>"
            f"</tr>"
            f"{url_rows}"
            f"</table>"
        )

    # Build aged-out jobs section
    aged_out_html = ""
    if aged_out_jobs:
        # Group by district for readability
        by_district: dict[str, list[dict]] = {}
        for j in aged_out_jobs:
            by_district.setdefault(j["district"], []).append(j)

        aged_rows = ""
        for district in sorted(by_district.keys()):
            for j in by_district[district]:
                aged_rows += (
                    f"<tr>"
                    f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>{j['title']}</td>"
                    f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>{district}</td>"
                    f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>{j['date']}</td>"
                    f"</tr>"
                )
        aged_out_html = (
            f"<h2 style='color:#7f8c8d;margin-top:32px;'>Aged Out &mdash; "
            f"{len(aged_out_jobs)} Job(s) Hidden (>90 Days)</h2>"
            f"<p style='color:#666;'>These jobs are older than 90 days and no longer visible on the site. "
            f"They remain in the database and will reappear if reposted.</p>"
            f"<table style='border-collapse:collapse;width:100%;'>"
            f"<tr style='background:#f5f5f5;'>"
            f"<th style='padding:8px;text-align:left;'>Title</th>"
            f"<th style='padding:8px;text-align:left;'>District</th>"
            f"<th style='padding:8px;text-align:left;'>Posted</th>"
            f"</tr>"
            f"{aged_rows}"
            f"</table>"
        )

    # Build subscriber snapshot section
    subscribers_html = ""
    if subscribers:
        sub_rows = ""
        for s in subscribers:
            email = s.get("email", "")
            freq = s.get("frequency", "daily")
            created = str(s.get("created_at", ""))[:10]
            sub_rows += (
                f"<tr>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>{email}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>{freq}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>{created}</td>"
                f"</tr>"
            )
        subscribers_html = (
            f"<h2 style='color:#2c3e50;margin-top:32px;'>Subscriber Snapshot &mdash; "
            f"{len(subscribers)} Active</h2>"
            f"<table style='border-collapse:collapse;width:100%;'>"
            f"<tr style='background:#f5f5f5;'>"
            f"<th style='padding:8px;text-align:left;'>Email</th>"
            f"<th style='padding:8px;text-align:left;'>Frequency</th>"
            f"<th style='padding:8px;text-align:left;'>Since</th>"
            f"</tr>"
            f"{sub_rows}"
            f"</table>"
        )

    html_body = (
        f"<html><body style='font-family:Arial,sans-serif;color:#333;max-width:800px;margin:0 auto;'>"
        f"{disabled_html}"
        f"{url_updated_html}"
        f"{health_html}"
        f"{stale_html}"
        f"{summary_html}"
        f"{exclusion_html}"
        f"{missing_loc_html}"
        f"{aged_out_html}"
        f"{subscribers_html}"
        f"</body></html>"
    )

    try:
        msg = MIMEMultipart("alternative")
        subject_parts = []
        if auto_disabled_districts:
            subject_parts.append(f"{len(auto_disabled_districts)} auto-disabled")
        if url_updated_districts:
            subject_parts.append(f"{len(url_updated_districts)} URL updated")
        if zero_job_districts:
            subject_parts.append(f"{len(zero_job_districts)} scrapers down")
        if stale_districts:
            subject_parts.append(f"{len(stale_districts)} stale")
        if excluded_jobs:
            subject_parts.append(f"{len(excluded_jobs)} excluded")
        if missing_location_jobs:
            subject_parts.append(f"{len(missing_location_jobs)} missing location")
        if aged_out_jobs:
            subject_parts.append(f"{len(aged_out_jobs)} aged out")
        msg["Subject"] = f"OneBoard - Scrape Audit ({', '.join(subject_parts)})"
        msg["From"] = _email_from(gmail_address)
        msg["To"] = admin_email
        msg.attach(MIMEText(html_body, "html"))

        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(gmail_address, gmail_password)
            server.sendmail(gmail_address, admin_email, msg.as_string())

        logger.info("Sent exclusion audit email to %s (%d jobs excluded).", admin_email, len(excluded_jobs))
    except Exception as exc:
        logger.error("Failed to send exclusion audit email: %s", exc)


def send_subscriber_emails() -> None:
    """Send email notifications to active subscribers with matching jobs."""
    import smtplib
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText

    gmail_address = os.environ.get("GMAIL_ADDRESS")
    gmail_password = os.environ.get("GMAIL_APP_PASSWORD")

    if not gmail_address or not gmail_password:
        logger.warning("Gmail credentials not configured; skipping email notifications.")
        return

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

            msg = MIMEMultipart("alternative")
            msg["Subject"] = f"OneBoard \u2014 {len(matching_jobs)} new job listings"
            msg["From"] = _email_from(gmail_address)
            msg["To"] = email_addr
            msg.attach(MIMEText(html_body, "html"))

            with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
                server.login(gmail_address, gmail_password)
                server.sendmail(gmail_address, email_addr, msg.as_string())

            logger.info("Sent notification email to %s (%d jobs).", email_addr, len(matching_jobs))
        except Exception as exc:
            logger.error("Failed to send email to %s: %s", sub.get("email"), exc)


# ---------------------------------------------------------------------------
# Daily stats email (admin-only)
# ---------------------------------------------------------------------------

def send_daily_stats_email() -> None:
    """Send a daily summary email to the admin with key metrics."""
    import smtplib
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText

    gmail_address = os.environ.get("GMAIL_ADDRESS")
    gmail_password = os.environ.get("GMAIL_APP_PASSWORD")
    admin_email = os.environ.get("ADMIN_EMAIL", gmail_address)

    if not gmail_address or not gmail_password or not admin_email:
        logger.warning("Gmail/admin credentials not configured; skipping daily stats email.")
        return

    try:
        ninety_days_ago = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
        one_week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        one_day_ago = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()

        total_jobs = db.count_jobs_since(ninety_days_ago)
        new_this_week = db.count_new_jobs_since(one_week_ago)
        new_today = db.count_new_jobs_since(one_day_ago)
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

        msg = MIMEMultipart("alternative")
        msg["Subject"] = f"OneBoard Daily Stats - {today_str}"
        msg["From"] = _email_from(gmail_address)
        msg["To"] = admin_email
        msg.attach(MIMEText(html_body, "html"))

        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(gmail_address, gmail_password)
            server.sendmail(gmail_address, admin_email, msg.as_string())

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
