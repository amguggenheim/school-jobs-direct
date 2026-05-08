"""Admin panel routes — dashboard pages, stats, scrape test, salary import.

Extracted from web/app.py.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from web.auth import require_admin

logger = logging.getLogger("school_jobs_direct")

router = APIRouter()

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent.parent)


def _load_exclusion_rollups():
    """Load rollup config once at import. Reloads on Python restart only."""
    path = Path(_PROJECT_ROOT) / "config" / "exclusion_rollups.json"
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to load exclusion_rollups.json: %s", e)
        return []


_EXCLUSION_ROLLUPS = _load_exclusion_rollups()


def _get_db():
    """Return the db instance from web.app. Late import avoids circular imports."""
    import web.app as _app
    return _app.db


def _get_templates():
    """Return the shared Jinja2Templates instance from web.app (has filters + globals)."""
    import web.app as _app
    return _app.templates


# ---------------------------------------------------------------------------
# Admin dashboard pages
# ---------------------------------------------------------------------------

@router.get("/admin", response_class=HTMLResponse)
async def admin_dashboard(request: Request):
    """Serve the unified admin dashboard."""
    return _get_templates().TemplateResponse(
        request,
        "admin_dashboard.html",
        {"exclusion_rollups": _EXCLUSION_ROLLUPS},
    )


@router.get("/api/admin/role")
async def admin_role(request: Request):
    """Return the user's role (admin or guest) based on their key."""
    from web.auth import get_role
    role = get_role(request)
    return JSONResponse({"role": role})


@router.get("/admin/salary-guide", response_class=HTMLResponse)
async def admin_salary_guide(request: Request):
    return _get_templates().TemplateResponse(request, "admin_salary_guide.html")


@router.get("/admin/analytics")
async def admin_analytics_page(request: Request):
    return RedirectResponse("/admin", status_code=302)


@router.get("/admin/scrape", response_class=HTMLResponse)
async def admin_scrape_page(request: Request):
    return RedirectResponse("/admin", status_code=302)


# ---------------------------------------------------------------------------
# Admin API endpoints
# ---------------------------------------------------------------------------

@router.get("/api/admin/worker-status")
async def admin_worker_status(
    request: Request,
    _: None = Depends(require_admin),
):
    """Return scheduler-worker liveness from the scheduler_heartbeat table.

    Healthy = last_seen within 3 minutes (worker writes every 60s, so
    this gives 3 missed ticks of slack).
    """
    from datetime import datetime, timezone, timedelta

    db = _get_db()

    def _read():
        last_worker = db.scheduler_heartbeat_get("worker")
        last_both = db.scheduler_heartbeat_get("both")
        # Prefer 'worker' role; fall back to 'both' for legacy/local-dev.
        role = "worker" if last_worker is not None else ("both" if last_both is not None else None)
        last_seen = last_worker or last_both
        return role, last_seen

    try:
        role, last_seen = await run_in_threadpool(_read)
    except Exception as exc:
        logger.warning("worker-status read failed: %s", exc)
        return JSONResponse(
            {"worker": {"role": None, "last_seen": None, "healthy": False, "error": "db_read_failed"}},
            status_code=200,
        )

    if last_seen is None:
        return {"worker": {"role": None, "last_seen": None, "healthy": False}}

    if last_seen.tzinfo is None:
        last_seen = last_seen.replace(tzinfo=timezone.utc)

    age = datetime.now(timezone.utc) - last_seen
    healthy = age <= timedelta(minutes=3)
    return {
        "worker": {
            "role": role,
            "last_seen": last_seen.isoformat(),
            "age_seconds": int(age.total_seconds()),
            "healthy": healthy,
        }
    }


@router.post("/api/admin/send-stats-email")
async def admin_send_stats_email(
    request: Request,
    _: None = Depends(require_admin),
):
    """Admin-only endpoint to trigger daily stats email immediately."""
    from web.services.email_cron import send_daily_stats_email
    try:
        await run_in_threadpool(send_daily_stats_email)
        return {"message": "Stats email sent successfully"}
    except Exception as e:
        logger.error(f"Failed to send stats email: {e}")
        raise HTTPException(status_code=500, detail="Failed to send stats email.")


@router.post("/api/admin/send-personal-slack")
async def admin_send_personal_slack(
    request: Request,
    _: None = Depends(require_admin),
):
    """Admin-only endpoint to fire the personal Slack job alert immediately."""
    from web.services.email_cron import _send_personal_slack_alerts
    try:
        await run_in_threadpool(_send_personal_slack_alerts)
        return {"message": "Personal Slack alert fired (check Slack + server log)."}
    except Exception as e:
        logger.error(f"Failed to send personal slack alert: {e}")
        raise HTTPException(status_code=500, detail="Failed to send personal slack alert.")


@router.post("/api/admin/send-charter-alert")
async def admin_send_charter_alert(
    request: Request,
    _: None = Depends(require_admin),
):
    """Admin-only endpoint to fire Carla's charter ELA/ELD email immediately."""
    from web.services.email_cron import _send_carla_charter_alert
    try:
        await run_in_threadpool(_send_carla_charter_alert)
        return {"message": "Charter alert fired (check inbox + server log)."}
    except Exception as e:
        logger.error(f"Failed to send charter alert: {e}")
        raise HTTPException(status_code=500, detail="Failed to send charter alert.")


@router.post("/api/admin/import-salary-data")
async def admin_import_salary_data(
    request: Request,
    _: None = Depends(require_admin),
):
    """Admin-only endpoint to import salary data from CSV files."""
    import sys
    from pathlib import Path

    db = _get_db()
    try:
        sys.path.insert(0, str(Path(__file__).parent.parent.parent / "scripts"))
        from import_salary_data import import_salary_schedules, import_salary_rules

        data_dir = Path(__file__).parent.parent.parent / "data"

        await run_in_threadpool(import_salary_schedules, str(data_dir / "bvsd_salary_schedule.csv"), db)
        await run_in_threadpool(import_salary_schedules, str(data_dir / "ccsd_salary_schedule.csv"), db)
        await run_in_threadpool(import_salary_schedules, str(data_dir / "dps_salary_schedule.csv"), db)
        await run_in_threadpool(import_salary_schedules, str(data_dir / "niles_salary_schedule.csv"), db)

        await run_in_threadpool(import_salary_rules, str(data_dir / "salary_rules.csv"), db)

        return {"message": "Salary data imported successfully! Calculator is now live."}
    except Exception as e:
        logger.error(f"Failed to import salary data: {e}")
        raise HTTPException(status_code=500, detail="Failed to import salary data.")


@router.get("/api/admin/scrape-test")
async def scrape_test(
    request: Request,
    district: str = Query(..., description="District name to test-scrape"),
    _: None = Depends(require_admin),
):
    """Run a scraper for one district without upserting to DB. Returns raw listings."""
    db = _get_db()
    try:
        from scrapers.registry import get_scraper
        from scrapers.base import _random_ua
        from web.utils.text import _clean_title

        districts = await run_in_threadpool(db.get_districts, active_only=True)
        dist = next((d for d in districts if d["name"] == district), None)
        if not dist:
            raise HTTPException(status_code=404, detail=f"District '{district}' not found.")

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
        logger.error("Scrape test failed for %s: %s", district, exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Scrape test failed.")


@router.get("/api/stats")
async def get_stats():
    """Return aggregate stats for the hero section (cached 5 min)."""
    from web.cache import _cache_get, _cache_set
    from web.routes.jobs import _CO_REGIONS

    cached = _cache_get("stats")
    if cached is not None:
        return JSONResponse(content=cached)

    db = _get_db()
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
        # scrape_runs.run_time is TIMESTAMP (no tz) but stored as UTC. Tag the
        # ISO string explicitly so the browser's `new Date()` parses it as UTC
        # instead of falling back to local-time interpretation.
        if last_scrape:
            from datetime import timezone as _tz
            if last_scrape.tzinfo is None:
                last_scrape = last_scrape.replace(tzinfo=_tz.utc)
            last_updated = last_scrape.isoformat()
        else:
            last_updated = None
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
