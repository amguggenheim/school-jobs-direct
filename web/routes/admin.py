"""
Admin routes for OneBoard K12.

Handles:
- Analytics dashboard
- Manual scrape triggers
- Salary data imports
- Test scraping individual districts

All routes require admin authentication via X-Admin-Key header.
"""
import logging
import sys
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Header
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from web.dependencies import get_db, get_orchestrator, verify_admin_key
from storage.postgres_db import PostgresDB
from services.scrape_orchestrator import ScrapeOrchestrator

logger = logging.getLogger("school_jobs_direct")

# ---------------------------------------------------------------------------
# Router Setup
# ---------------------------------------------------------------------------

router = APIRouter(prefix="/admin", tags=["admin"])

_WEB_DIR = Path(__file__).parent.parent
templates = Jinja2Templates(directory=str(_WEB_DIR / "templates"))

# Global flag to track if scrape is running (shared with app.py)
# TODO: Move to Redis/database for multi-instance deployments
import os
import sys
_app_module = sys.modules.get('web.app')
_scrape_running = False

def _get_scrape_running_flag():
    """Get scrape running flag from app.py module."""
    if _app_module and hasattr(_app_module, '_scrape_running'):
        return _app_module._scrape_running
    return _scrape_running


# ---------------------------------------------------------------------------
# Analytics Dashboard
# ---------------------------------------------------------------------------

@router.get("/analytics", response_class=HTMLResponse)
async def admin_analytics_page(request: Request):
    """Serve the admin analytics dashboard page."""
    return templates.TemplateResponse("admin_analytics.html", {"request": request})


@router.get("/api/analytics")
async def admin_analytics(
    days: int = Query(30, description="Number of days to analyze"),
    x_admin_key: str = Header(None),
    db: PostgresDB = Depends(get_db),
):
    """
    Admin-only endpoint to view site analytics.

    Requires: X-Admin-Key header

    Query params:
        - days: Number of days to analyze (default: 30)

    Returns:
        - pageview stats by date
        - subscriber growth
        - job posting trends
    """
    # Verify admin key
    verify_admin_key(x_admin_key)

    try:
        stats = await run_in_threadpool(db.get_pageview_stats, days)
        return JSONResponse(stats)
    except Exception as e:
        logger.error(f"Failed to get analytics: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ---------------------------------------------------------------------------
# Email Stats Trigger
# ---------------------------------------------------------------------------

@router.post("/api/send-stats-email")
async def admin_send_stats_email(
    x_admin_key: str = Header(None),
):
    """
    Admin-only endpoint to trigger daily stats email immediately.

    Requires: X-Admin-Key header
    """
    verify_admin_key(x_admin_key)

    try:
        # Import send_daily_stats_email from app.py
        # TODO: Move to services module
        from web.app import send_daily_stats_email
        await run_in_threadpool(send_daily_stats_email)
        return {"message": "Stats email sent successfully"}
    except Exception as e:
        logger.error(f"Failed to send stats email: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ---------------------------------------------------------------------------
# Salary Data Import
# ---------------------------------------------------------------------------

@router.post("/api/import-salary-data")
async def admin_import_salary_data(
    x_admin_key: str = Header(None),
    db: PostgresDB = Depends(get_db),
):
    """
    Admin-only endpoint to import salary data from CSV files.

    Requires: X-Admin-Key header

    Imports:
        - Salary schedules from data/*.csv
        - Salary rules from data/salary_rules.csv

    This makes the salary calculator functional with latest data.
    """
    verify_admin_key(x_admin_key)

    try:
        # Import the script functions
        sys.path.insert(0, str(Path(__file__).parent.parent.parent / "scripts"))
        from import_salary_data import import_salary_schedules, import_salary_rules

        data_dir = Path(__file__).parent.parent.parent / "data"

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


# ---------------------------------------------------------------------------
# Scraping Triggers
# ---------------------------------------------------------------------------

@router.post("/api/trigger-scrape")
async def trigger_scrape(
    background_tasks: BackgroundTasks,
    x_admin_key: str = Header(None),
):
    """
    Admin-only endpoint to manually trigger a full scrape run.

    Requires: X-Admin-Key header

    Returns immediately and runs scrape in background.
    Scrape typically takes 5-10 minutes to complete all districts.

    Note: Only one scrape can run at a time. If already running,
    returns a message indicating scrape in progress.
    """
    verify_admin_key(x_admin_key)

    # Check if scrape is already running
    # Access global flag from app.py
    from web.app import _scrape_running, run_scrape
    if _scrape_running:
        return {"message": "Scrape already in progress. Please wait for it to complete."}

    # Trigger scrape in background
    background_tasks.add_task(run_scrape)
    return {"message": "Scrape triggered successfully. This will take several minutes to complete."}


@router.get("/api/scrape-test")
async def scrape_test(
    district: str = Query(..., description="District name to test-scrape"),
    x_admin_key: str = Header(None),
    db: PostgresDB = Depends(get_db),
):
    """
    Admin-only endpoint to test-scrape a single district.

    Requires: X-Admin-Key header

    Query params:
        - district: Exact district name from database

    Returns:
        - Raw job listings from scraper (not inserted to DB)
        - Useful for debugging scraper issues

    Example:
        GET /api/admin/scrape-test?district=Denver%20Public%20Schools
    """
    verify_admin_key(x_admin_key)

    try:
        from scrapers.registry import get_scraper
        from scrapers.base import _random_ua

        # Find the district in DB
        districts = await run_in_threadpool(db.get_districts, active_only=True)
        dist = next((d for d in districts if d["name"] == district), None)
        if not dist:
            raise HTTPException(status_code=404, detail=f"District '{district}' not found.")

        # Build config for scraper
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

        # Run scraper (synchronously for test)
        scraper = get_scraper(district_config, scraping_settings)
        listings = await run_in_threadpool(scraper.fetch_listings)

        # Serialize listings to JSON
        result = [
            {
                "title": l.title,
                "district": l.district,
                "location": l.location,
                "category": l.category,
                "posted_date": l.posted_date,
                "url": l.url,
            }
            for l in listings
        ]

        return {
            "district": district,
            "scraper_type": dist["scraper"],
            "jobs_found": len(listings),
            "listings": result,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to test-scrape {district}: {e}")
        raise HTTPException(status_code=500, detail=str(e))
