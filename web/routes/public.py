"""Public pages and SEO routes — extracted from web/app.py."""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from web.config import settings
from web.routes.jobs import _CO_REGIONS
from web.services.job_ranking import rank_jobs

logger = logging.getLogger("school_jobs_direct")

router = APIRouter()

_WEB_DIR = Path(__file__).resolve().parent.parent


def _get_templates():
    """Return the shared Jinja2Templates instance from web.app (has filters + globals)."""
    import web.app as _app
    return _app.templates

BASE_URL = settings.base_url


def _dt_str(val) -> str:
    """Convert a datetime (or string) to an ISO-format string, or '' if falsy."""
    if not val:
        return ""
    if hasattr(val, "isoformat"):
        return val.isoformat()
    return str(val)


def _get_db():
    """Return the db instance from web.app. Late import avoids circular imports."""
    import web.app as _app
    return _app.db


def _district_to_slug(name: str) -> str:
    """Convert a district name to a URL-safe slug."""
    slug = name.lower().strip()
    slug = re.sub(r"[^a-z0-9]+", "-", slug)
    return slug.strip("-")


def _slug_to_district(slug: str) -> Optional[str]:
    """Reverse a slug back to the canonical district name, or None if not found."""
    db = _get_db()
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


@router.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def index(request: Request):
    """Serve the single-page frontend with server-rendered JobPosting JSON-LD."""
    db = _get_db()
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
                "datePosted": _dt_str(j.get("posted_date") or j.get("first_seen")),
                "validThrough": _dt_str(j.get("closing_date")),
                "addressLocality": (parts[0].strip() if parts else ""),
                "addressRegion": (parts[1].strip() if len(parts) > 1 else "CO"),
            })
    except Exception:
        pass  # Degrade gracefully — page works fine without JSON-LD
    return _get_templates().TemplateResponse(request, "index.html", {"base_url": BASE_URL, "seo_jobs": seo_jobs})


@router.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return FileResponse(str(_WEB_DIR / "static" / "favicon.ico"), media_type="image/x-icon")


def _health_check_db():
    """Check DB connectivity. Runs in threadpool."""
    db = _get_db()
    with db._cursor() as cur:
        cur.execute("SELECT 1")


@router.get("/health")
async def health_check(request: Request):
    """Health check endpoint for Render probes.

    Pool stats are included only when ?verbose=1 is passed — Render probes
    every 30s and the full stats dict just spams logs without value.
    """
    db = _get_db()
    try:
        await run_in_threadpool(_health_check_db)
        if request.query_params.get("verbose") == "1":
            return {"status": "ok", "pool": db.pool_stats()}
        return {"status": "ok"}
    except Exception:
        return JSONResponse({"status": "error"}, status_code=503)


@router.get("/google788cae1bbc37be1c.html", response_class=PlainTextResponse)
async def google_verification():
    """Google Search Console verification file."""
    return "google-site-verification: google788cae1bbc37be1c.html"


@router.get("/robots.txt", response_class=PlainTextResponse)
async def robots_txt():
    """Serve robots.txt for search engine crawlers."""
    return (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /admin\n"
        f"Sitemap: {BASE_URL}/sitemap.xml\n"
    )


@router.get("/sitemap.xml")
async def sitemap_xml():
    """Serve an XML sitemap including per-district salary ghost pages."""
    db = _get_db()
    last_scrape = await run_in_threadpool(db.get_last_scrape_time)
    lastmod = last_scrape.strftime("%Y-%m-%d") if last_scrape else datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def _get_salary_districts():
        try:
            with db._cursor() as cur:
                cur.execute("SELECT DISTINCT district_name FROM salary_schedules")
                return sorted(r[0] for r in cur.fetchall())
        except Exception:
            return []

    salary_districts = await run_in_threadpool(_get_salary_districts)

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


@router.get("/our-data")
async def data_page_redirect(request: Request):
    """Redirect old /our-data URL to the embedded view in index."""
    return RedirectResponse(url="/#data", status_code=301)


def _fetch_coverage_data():
    """Fetch coverage stats from DB. Runs in threadpool."""
    db = _get_db()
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
    return all_districts, district_years, data_points, active_set, years_map


@router.get("/api/data-coverage")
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
        all_districts, district_years, data_points, active_set, years_map = await run_in_threadpool(_fetch_coverage_data)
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


@router.get("/salary-calculator")
async def salary_calculator_page(request: Request):
    """Serve the salary calculator page."""
    return _get_templates().TemplateResponse(request, "salary_calculator.html")


@router.get("/ethics")
@router.get("/privacy")
async def ethics_page_redirect(request: Request):
    """Redirect to embedded privacy view."""
    return RedirectResponse(url="/#privacy", status_code=301)


def _fetch_other_districts(district_name):
    """Fetch other CO salary districts for internal linking. Runs in threadpool."""
    db = _get_db()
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
        return other_districts
    except Exception:
        return []


@router.get("/salary/{district_slug}", response_class=HTMLResponse)
async def salary_district_page(request: Request, district_slug: str):
    """Ghost SEO page for a specific district — minimal CTA to the calculator."""
    district_name = await run_in_threadpool(_slug_to_district, district_slug)
    if not district_name:
        raise HTTPException(status_code=404, detail="District not found")
    other_districts = await run_in_threadpool(_fetch_other_districts, district_name)
    return _get_templates().TemplateResponse(request, "salary_district.html", {
        "district_name": district_name,
        "district_slug": district_slug,
        "base_url": BASE_URL,
        "other_districts": other_districts,
    })
