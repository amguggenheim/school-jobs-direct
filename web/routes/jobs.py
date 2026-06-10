"""Job board and district API routes — extracted from web/app.py."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from web.auth import require_admin
from starlette.concurrency import run_in_threadpool

from web.cache import _response_cache, _cache_get, _cache_set
from web.utils.text import _serialize_rows
from web.services.job_ranking import rank_jobs

logger = logging.getLogger("school_jobs_direct")

router = APIRouter()

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent.parent)

_CO_REGIONS = frozenset({
    "Denver Metro", "Northern Colorado", "Pikes Peak",
    "Western Slope", "Southern Colorado", "Central Mountains", "Southwest",
})

# Non-PERA charter networks are tracked for the targeted charter alert emails
# but must NEVER appear on the public job board. Excluded from every board view.
_CHARTER_NETWORKS = frozenset({
    "DSST Public Schools",
    "KIPP Colorado Public Schools",
    "Rocky Mountain Prep",
    "University Prep",
})

# Front-page default view caps to jobs posted (or first-seen) in the last
# N days. Filtered/searched views are NOT capped — those should see the
# full active corpus. Tunable here without touching the route logic.
# FROZEN DEMO: cap lifted (was 4) so the snapshot's jobs still show even
# though the data is no longer recent. Revert to 4 if ever going live.
_FRONT_PAGE_RECENCY_DAYS = 100000


def _get_db():
    """Return the db instance from web.app. Late import avoids circular imports."""
    import web.app as _app
    return _app.db


@router.get("/api/jobs")
async def get_jobs(
    request: Request,
    q: Optional[str] = Query(None, description="Search query (substring match on title)"),
    district: Optional[str] = Query(None, description="Filter by district name"),
    region: Optional[str] = Query(None, description="Filter by region"),
    category: Optional[str] = Query(None, description="Filter by category (comma-separated for multiple)"),
    sort: Optional[str] = Query(None, description="Sort hint: 'featured' (default, applies round-robin) or 'newest'/'oldest'/'district' (skips ranking)"),
):
    """Return a JSON list of jobs with optional filtering (cached 5 min per query)."""
    db = _get_db()
    cache_key = f"jobs:{request.url.query or ''}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return JSONResponse(content=cached)
    try:
        # Always load districts for region filter and city_state lookup
        all_districts = await run_in_threadpool(db.get_districts, active_only=True)
        # Charter networks are tracked but must not surface on the public board.
        all_districts = [d for d in all_districts if d["name"] not in _CHARTER_NETWORKS]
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

        # Front page (no filters, default sort) caps to recently-posted jobs.
        # Otherwise users see jobs posted weeks ago at the top because the
        # round-robin sort doesn't penalise old active rows.
        is_front_page = not any([q, district, region, category])
        explicit_sort = (sort or "").strip().lower()
        wants_ranking = is_front_page and explicit_sort in ("", "featured")
        recency_days = _FRONT_PAGE_RECENCY_DAYS if wants_ranking else None

        jobs = await run_in_threadpool(
            db.get_all_jobs,
            district=district,
            search=q,
            categories=categories,
            region_districts=region_districts,
            recency_days=recency_days,
        )

        # Enrich jobs with city_state from district lookup
        for job in jobs:
            job["city_state"] = city_state_map.get(job.get("district", ""), "")

        # Apply 70/30 ranking rule for the default "Featured" view (no filters,
        # no explicit sort). Any explicit sort selection on the frontend (newest /
        # oldest / by district) skips ranking so the chronological frontend sort
        # can operate on the full unranked dataset — otherwise rank_jobs's
        # 100-row truncation hides genuinely-recent posts in low-priority districts.
        if wants_ranking and jobs:
            jobs = rank_jobs(jobs, target_count=100)

    except Exception as exc:
        logger.error("Failed to fetch jobs: %s", exc)
        raise HTTPException(status_code=500, detail="Could not retrieve jobs.")

    result = _serialize_rows(jobs)
    _cache_set(cache_key, result)
    return JSONResponse(content=result)


@router.get("/api/admin/jobs-by-region")
async def admin_jobs_by_region(
    request: Request,
    region: str = Query(...),
    _: None = Depends(require_admin),
):
    """Return active jobs for a specific region (bypasses Colorado filter). Admin only."""
    db = _get_db()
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


@router.get("/api/districts")
async def get_districts():
    """Return all active districts (cached 5 min)."""
    db = _get_db()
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


def _fetch_salary_districts():
    """Fetch salary districts from DB. Runs in threadpool."""
    db = _get_db()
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
    return rows, nbct_districts


@router.get("/api/salary-districts")
async def get_salary_districts():
    """Return districts that have salary schedule data, grouped by region. Public endpoint."""
    cached = _cache_get("salary_districts")
    if cached is not None:
        return JSONResponse(content=cached)
    try:
        rows, nbct_districts = await run_in_threadpool(_fetch_salary_districts)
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


@router.post("/api/admin/salary-districts/{district_name}/toggle-calc")
async def toggle_salary_calc_visibility(
    district_name: str,
    request: Request,
    _: None = Depends(require_admin),
):
    """Toggle whether a district appears in the public salary calculator."""
    db = _get_db()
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


@router.get("/api/positions")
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
