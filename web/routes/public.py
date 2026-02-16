"""
Public-facing routes for OneBoard K12.

Handles:
- Homepage and static content
- Job search API
- Districts and positions API
- SEO (robots.txt, sitemap.xml)
- Health check
"""
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from web.dependencies import get_db, get_project_root
from storage.postgres_db import PostgresDB

logger = logging.getLogger("school_jobs_direct")

# ---------------------------------------------------------------------------
# Router Setup
# ---------------------------------------------------------------------------

router = APIRouter()

# Templates setup
_WEB_DIR = Path(__file__).parent.parent
templates = Jinja2Templates(directory=str(_WEB_DIR / "templates"))

# Base URL for sitemap and redirects
import os
BASE_URL = os.environ.get("BASE_URL", "https://oneboardk12.com")

# ---------------------------------------------------------------------------
# Cache Helpers (TODO: Move to separate cache module)
# ---------------------------------------------------------------------------

from collections import OrderedDict
import time

_response_cache: OrderedDict[str, tuple[float, dict | list]] = OrderedDict()
_CACHE_TTL = 300  # 5 minutes


def _cache_get(key: str) -> dict | list | None:
    """Get cached response if not expired."""
    if key in _response_cache:
        timestamp, data = _response_cache[key]
        if time.time() - timestamp < _CACHE_TTL:
            return data
        else:
            del _response_cache[key]
    return None


def _cache_set(key: str, data: dict | list) -> None:
    """Cache response with timestamp."""
    _response_cache[key] = (time.time(), data)
    # Evict oldest if cache too large
    if len(_response_cache) > 100:
        _response_cache.popitem(last=False)


def _serialize_rows(rows):
    """Convert psycopg2 rows to JSON-serializable dicts."""
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Static Content Routes
# ---------------------------------------------------------------------------

@router.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def index(request: Request):
    """Serve the single-page frontend."""
    return templates.TemplateResponse("index.html", {"request": request, "base_url": BASE_URL})


@router.get("/favicon.ico", include_in_schema=False)
async def favicon():
    """Serve favicon."""
    return FileResponse(str(_WEB_DIR / "static" / "favicon.ico"), media_type="image/x-icon")


@router.get("/health")
async def health_check(db: PostgresDB = Depends(get_db)):
    """Health check endpoint for Render probes."""
    try:
        with db._cursor() as cur:
            cur.execute("SELECT 1")
        return {"status": "ok"}
    except Exception:
        return JSONResponse({"status": "error"}, status_code=503)


# ---------------------------------------------------------------------------
# SEO Routes
# ---------------------------------------------------------------------------

@router.get("/robots.txt", response_class=PlainTextResponse)
async def robots_txt():
    """Serve robots.txt for search engine crawlers."""
    return (
        "User-agent: *\n"
        "Allow: /\n"
        f"Sitemap: {BASE_URL}/sitemap.xml\n"
    )


@router.get("/sitemap.xml")
async def sitemap_xml(db: PostgresDB = Depends(get_db)):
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


# ---------------------------------------------------------------------------
# Job Search API
# ---------------------------------------------------------------------------

@router.get("/api/jobs")
async def get_jobs(
    request: Request,
    q: Optional[str] = Query(None, description="Search query (substring match on title)"),
    district: Optional[str] = Query(None, description="Filter by district name"),
    region: Optional[str] = Query(None, description="Filter by region"),
    category: Optional[str] = Query(None, description="Filter by category (comma-separated for multiple)"),
    db: PostgresDB = Depends(get_db),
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


@router.get("/api/districts")
async def get_districts(db: PostgresDB = Depends(get_db)):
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


@router.get("/api/positions")
async def get_positions(db: PostgresDB = Depends(get_db)):
    """Return all unique job categories."""
    cached = _cache_get("positions")
    if cached is not None:
        return JSONResponse(content=cached)

    try:
        positions = await run_in_threadpool(db.get_all_categories)
    except Exception as exc:
        logger.error("Failed to fetch positions: %s", exc)
        raise HTTPException(status_code=500, detail="Could not retrieve positions.")

    result = [{"name": p} for p in positions]
    _cache_set("positions", result)
    return JSONResponse(content=result)


@router.get("/api/stats")
async def get_stats(db: PostgresDB = Depends(get_db)):
    """Return aggregate statistics."""
    cached = _cache_get("stats")
    if cached is not None:
        return JSONResponse(content=cached)

    try:
        stats = await run_in_threadpool(db.get_stats)
    except Exception as exc:
        logger.error("Failed to fetch stats: %s", exc)
        raise HTTPException(status_code=500, detail="Could not retrieve stats.")

    _cache_set("stats", stats)
    return JSONResponse(content=stats)


# ---------------------------------------------------------------------------
# Static Pages
# ---------------------------------------------------------------------------

@router.get("/ethics")
async def ethics_page():
    """Redirect to ethics page."""
    return Response(status_code=404, content="Ethics page not yet implemented")


@router.get("/privacy")
async def privacy_page():
    """Redirect to privacy page."""
    return Response(status_code=404, content="Privacy page not yet implemented")
