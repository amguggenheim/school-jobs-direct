"""State of Metro report generation — Jobs + Salary reports."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from web.auth import require_admin

logger = logging.getLogger("school_jobs_direct")
router = APIRouter()


def _get_app():
    """Late import to avoid circular dependency."""
    import web.app as _app
    return _app


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

_REPORT_CSS = """
    * { margin: 0; padding: 0; box-sizing: border-box; }
    body { font-family: 'Newsreader', Georgia, serif; color: #44403c; line-height: 1.6; }
    .page { max-width: 8.5in; margin: 0 auto; padding: 0.5in; page-break-after: always; }
    .cover { display: flex; flex-direction: column; justify-content: center; align-items: center; text-align: center; height: 10in; background: linear-gradient(135deg, #3a5a78 0%, #2d4760 100%); color: white; }
    .cover h1 { font-family: 'Playfair Display', Georgia, serif; font-size: 48px; margin-bottom: 20px; }
    .cover p { font-size: 18px; margin-bottom: 10px; }
    h1 { font-family: 'Playfair Display', Georgia, serif; font-size: 28px; color: #3a5a78; margin-top: 30px; margin-bottom: 15px; border-bottom: 2px solid #d6cbbf; padding-bottom: 10px; }
    h2 { font-family: 'Playfair Display', Georgia, serif; font-size: 18px; color: #44403c; margin-top: 20px; margin-bottom: 12px; }
    .stat-box { background: #faf8f5; border: 1px solid #ede5db; border-radius: 8px; padding: 15px; margin: 10px 0; }
    .stat-number { font-family: 'Playfair Display', Georgia, serif; font-size: 28px; font-weight: 700; color: #3a5a78; }
    .stat-label { font-size: 12px; color: #6b5c4d; text-transform: uppercase; letter-spacing: 0.5px; }
    table { width: 100%; border-collapse: collapse; margin: 15px 0; font-size: 12px; }
    th { background: #f5f0eb; border: 1px solid #d6cbbf; padding: 8px; text-align: left; font-weight: 600; color: #56493c; }
    td { border: 1px solid #ede5db; padding: 8px; }
    tr:nth-child(even) { background: #faf8f5; }
    .footer { font-size: 10px; color: #999; text-align: center; margin-top: 20px; }
    .summary { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 15px; margin: 20px 0; }
    .freshness { font-size: 11px; color: #999; margin-top: 20px; padding: 10px; background: #faf8f5; border-radius: 4px; }
"""


def _get_regions(db) -> list[str]:
    """Return sorted list of distinct regions from districts table."""
    with db._cursor() as cur:
        cur.execute("SELECT DISTINCT region FROM districts WHERE region != '' ORDER BY region")
        return [row[0] for row in cur.fetchall()]


def _get_region_districts(db, region: str) -> list[str]:
    """Return district names belonging to a region."""
    with db._cursor() as cur:
        cur.execute("SELECT name FROM districts WHERE region = %s ORDER BY name", (region,))
        return [row[0] for row in cur.fetchall()]


def _fmt(n) -> str:
    """Format a number with commas."""
    if n is None:
        return "N/A"
    if isinstance(n, float):
        return f"{n:,.0f}"
    return f"{n:,}"


# ---------------------------------------------------------------------------
# Regions endpoint (for dropdowns)
# ---------------------------------------------------------------------------

@router.get("/api/admin/reports/regions")
async def get_regions(_: None = Depends(require_admin)):
    """Return available regions for report dropdowns."""
    db = _get_app().db
    regions = await run_in_threadpool(_get_regions, db)
    return {"regions": regions}


# ---------------------------------------------------------------------------
# Original State of Metro PDF (kept for backward compat)
# ---------------------------------------------------------------------------

@router.get("/api/admin/reports/state-of-metro")
async def state_of_metro_report(request: Request, _: None = Depends(require_admin)):
    """Generate State of Metro 2025-2026 report as PDF."""
    try:
        html_content = await run_in_threadpool(_generate_metro_report)
        pdf_bytes = await run_in_threadpool(_html_to_pdf, html_content)
        return StreamingResponse(
            iter([pdf_bytes]),
            media_type="application/pdf",
            headers={"Content-Disposition": "attachment; filename=state-of-metro-2025-2026.pdf"}
        )
    except Exception as exc:
        logger.error("Failed to generate report: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


# ===================================================================
# REPORT 1: STATE OF METRO JOBS REPORT
# ===================================================================

@router.get("/api/admin/reports/metro-jobs")
async def metro_jobs_report(
    region: str = Query("Denver Metro"),
    _: None = Depends(require_admin),
):
    """Generate State of Metro Jobs Report as inline HTML."""
    try:
        html = await run_in_threadpool(_generate_jobs_report, region)
        return HTMLResponse(content=html)
    except Exception as exc:
        logger.error("Failed to generate jobs report: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@router.get("/api/admin/reports/metro-jobs/pdf")
async def metro_jobs_report_pdf(
    region: str = Query("Denver Metro"),
    _: None = Depends(require_admin),
):
    """Download State of Metro Jobs Report as PDF."""
    try:
        html = await run_in_threadpool(_generate_jobs_report, region)
        pdf_bytes = await run_in_threadpool(_html_to_pdf, html)
        safe_region = region.replace(" ", "-").lower()
        return StreamingResponse(
            iter([pdf_bytes]),
            media_type="application/pdf",
            headers={"Content-Disposition": f"attachment; filename=metro-jobs-{safe_region}.pdf"},
        )
    except Exception as exc:
        logger.error("Failed to generate jobs PDF: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


def _generate_jobs_report(region: str) -> str:
    """Build HTML for the Jobs report."""
    db = _get_app().db
    districts = _get_region_districts(db, region)
    if not districts:
        return f"<p>No districts found for region: {region}</p>"

    # ---- queries ----
    active_by_district = _jobs_active_by_district(db, districts)
    total_active = sum(c for _, c in active_by_district)
    top_categories = _jobs_top_categories(db, districts)
    velocity = _jobs_velocity(db, districts)
    fill_rate = _jobs_fill_rate(db, districts)

    now = datetime.now().strftime("%B %d, %Y at %I:%M %p")

    # ---- build rows ----
    district_rows = "".join(
        f"<tr><td>{d}</td><td>{_fmt(c)}</td></tr>" for d, c in active_by_district
    )
    category_rows = "".join(
        f"<tr><td>{cat}</td><td>{_fmt(cnt)}</td><td>{cnt / total_active * 100:.1f}%</td></tr>"
        if total_active else f"<tr><td>{cat}</td><td>{_fmt(cnt)}</td><td>-</td></tr>"
        for cat, cnt in top_categories
    )
    removed_30 = fill_rate.get("removed_30", 0)
    still_open = fill_rate.get("still_open", 0)
    fill_pct = (removed_30 / (removed_30 + still_open) * 100) if (removed_30 + still_open) else 0

    html = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><style>{_REPORT_CSS}</style></head><body>
    <div class="page cover">
        <h1>State of the Metro</h1>
        <h2 style="color:#fff;font-size:22px;">Jobs Report &mdash; {region}</h2>
        <p style="margin-top:40px;font-size:16px;">K-12 District Job Market Analysis</p>
        <p style="margin-top:60px;font-size:14px;opacity:0.9;">Generated {now}</p>
    </div>

    <div class="page">
        <h1>Executive Summary</h1>
        <div class="summary">
            <div class="stat-box">
                <div class="stat-number">{_fmt(total_active)}</div>
                <div class="stat-label">Active Postings</div>
            </div>
            <div class="stat-box">
                <div class="stat-number">{len(districts)}</div>
                <div class="stat-label">Districts in Region</div>
            </div>
            <div class="stat-box">
                <div class="stat-number">{_fmt(velocity.get('week', 0))}</div>
                <div class="stat-label">New This Week</div>
            </div>
            <div class="stat-box">
                <div class="stat-number">{_fmt(velocity.get('month', 0))}</div>
                <div class="stat-label">New This Month</div>
            </div>
        </div>

        <h2>Posting Velocity</h2>
        <p>In the last <strong>7 days</strong>, {_fmt(velocity.get('week', 0))} new postings appeared across {region}.
           Over the last <strong>30 days</strong>, {_fmt(velocity.get('month', 0))} postings were added.</p>

        <h2>Fill Rate Proxy (30-Day Window)</h2>
        <p>{_fmt(removed_30)} postings were removed (filled or closed) in the last 30 days,
           while {_fmt(still_open)} remain open. Estimated fill rate: <strong>{fill_pct:.1f}%</strong>.</p>

        <h2>Top 10 Role Categories</h2>
        <table>
            <tr><th>Category</th><th>Postings</th><th>% of Total</th></tr>
            {category_rows}
        </table>
    </div>

    <div class="page">
        <h1>District-by-District Breakdown</h1>
        <table>
            <tr><th>District</th><th>Active Postings</th></tr>
            {district_rows}
        </table>
        <div class="freshness">Data as of {now}. Postings are refreshed twice daily from district job boards.</div>
    </div>
    </body></html>"""
    return html


# ---- Jobs report queries ----

def _jobs_active_by_district(db, districts: list[str]) -> list[tuple[str, int]]:
    with db._cursor() as cur:
        cur.execute(
            "SELECT district, COUNT(*) as c FROM jobs WHERE is_active = TRUE AND district = ANY(%s) GROUP BY district ORDER BY c DESC",
            (districts,),
        )
        return cur.fetchall() or []


def _jobs_top_categories(db, districts: list[str]) -> list[tuple[str, int]]:
    with db._cursor() as cur:
        cur.execute(
            "SELECT category, COUNT(*) as c FROM jobs WHERE is_active = TRUE AND district = ANY(%s) AND category IS NOT NULL AND category != '' GROUP BY category ORDER BY c DESC LIMIT 10",
            (districts,),
        )
        return cur.fetchall() or []


def _jobs_velocity(db, districts: list[str]) -> dict:
    with db._cursor() as cur:
        cur.execute(
            r"""SELECT
                COUNT(*) FILTER (WHERE first_seen > NOW() - INTERVAL '7 days') as week,
                COUNT(*) FILTER (WHERE first_seen > NOW() - INTERVAL '30 days') as month
            FROM jobs WHERE district = ANY(%s)""",
            (districts,),
        )
        row = cur.fetchone()
        return {"week": row[0] or 0, "month": row[1] or 0} if row else {"week": 0, "month": 0}


def _jobs_fill_rate(db, districts: list[str]) -> dict:
    with db._cursor() as cur:
        # Removed in last 30 days: is_active=false AND last_seen recent
        cur.execute(
            r"""SELECT
                COUNT(*) FILTER (WHERE is_active = FALSE AND last_seen > NOW() - INTERVAL '30 days') as removed_30,
                COUNT(*) FILTER (WHERE is_active = TRUE) as still_open
            FROM jobs WHERE district = ANY(%s)""",
            (districts,),
        )
        row = cur.fetchone()
        return {"removed_30": row[0] or 0, "still_open": row[1] or 0} if row else {"removed_30": 0, "still_open": 0}


# ===================================================================
# REPORT 2: STATE OF METRO SALARY REPORT
# ===================================================================

@router.get("/api/admin/reports/metro-salary")
async def metro_salary_report(
    region: str = Query("Denver Metro"),
    _: None = Depends(require_admin),
):
    """Generate State of Metro Salary Report as inline HTML."""
    try:
        html = await run_in_threadpool(_generate_salary_report, region)
        return HTMLResponse(content=html)
    except Exception as exc:
        logger.error("Failed to generate salary report: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@router.get("/api/admin/reports/metro-salary/pdf")
async def metro_salary_report_pdf(
    region: str = Query("Denver Metro"),
    _: None = Depends(require_admin),
):
    """Download State of Metro Salary Report as PDF."""
    try:
        html = await run_in_threadpool(_generate_salary_report, region)
        pdf_bytes = await run_in_threadpool(_html_to_pdf, html)
        safe_region = region.replace(" ", "-").lower()
        return StreamingResponse(
            iter([pdf_bytes]),
            media_type="application/pdf",
            headers={"Content-Disposition": f"attachment; filename=metro-salary-{safe_region}.pdf"},
        )
    except Exception as exc:
        logger.error("Failed to generate salary PDF: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


def _generate_salary_report(region: str) -> str:
    """Build HTML for the Salary report."""
    db = _get_app().db
    districts = _get_region_districts(db, region)
    if not districts:
        return f"<p>No districts found for region: {region}</p>"

    now = datetime.now().strftime("%B %d, %Y at %I:%M %p")

    entry_ba = _salary_entry_ba(db, districts)
    experience_grid = _salary_experience_grid(db, districts)
    salary_ranges = _salary_ranges(db, districts)
    stipend_table = _salary_stipends(db, districts)
    union_flags = _salary_union_flags(db, districts)
    top_by_exp = _salary_top_by_experience(db, districts)

    # ---- Entry-level BA table ----
    entry_rows = "".join(
        f"<tr><td>{d}</td><td>${_fmt(s)}</td></tr>" for d, s in entry_ba
    )

    # ---- Experience grid: BA and MA at 5, 10, 15 years ----
    exp_rows = ""
    for dist, lane, y5, y10, y15 in experience_grid:
        exp_rows += f"<tr><td>{dist}</td><td>{lane}</td><td>{'$' + _fmt(y5) if y5 else 'N/A'}</td><td>{'$' + _fmt(y10) if y10 else 'N/A'}</td><td>{'$' + _fmt(y15) if y15 else 'N/A'}</td></tr>"

    # ---- Salary ranges ----
    range_rows = "".join(
        f"<tr><td>{d}</td><td>${_fmt(mn)}</td><td>${_fmt(mx)}</td><td>${_fmt(mx - mn)}</td></tr>"
        for d, mn, mx in salary_ranges
    )

    # ---- Stipend comparison ----
    stipend_rows = ""
    for d, stipends_json, is_non_union in stipend_table:
        stips = stipends_json if isinstance(stipends_json, dict) else {}
        nbct = stips.get("nbct") or stips.get("nbct_pct") or "-"
        bilingual = stips.get("bilingual") or stips.get("bilingual_pct") or "-"
        sped = stips.get("sped") or stips.get("sped_pct") or "-"
        htf = stips.get("hard_to_fill") or stips.get("hard_to_fill_pct") or "-"
        union_str = "Non-Union" if is_non_union else "Union"

        def _fmt_stipend(v):
            if v == "-":
                return "-"
            if isinstance(v, (int, float)):
                if v < 100:
                    return f"{v}%"
                return f"${_fmt(v)}"
            return str(v)

        stipend_rows += f"<tr><td>{d}</td><td>{union_str}</td><td>{_fmt_stipend(nbct)}</td><td>{_fmt_stipend(bilingual)}</td><td>{_fmt_stipend(sped)}</td><td>{_fmt_stipend(htf)}</td></tr>"

    # ---- Top 5 at each experience level ----
    top_sections = ""
    for label, rows in top_by_exp:
        top_rows = "".join(f"<tr><td>{d}</td><td>${_fmt(s)}</td></tr>" for d, s in rows[:5])
        top_sections += f"""
        <h2>Top 5 Highest-Paying &mdash; {label}</h2>
        <table><tr><th>District</th><th>Salary</th></tr>{top_rows}</table>
        """

    html = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><style>{_REPORT_CSS}</style></head><body>
    <div class="page cover">
        <h1>State of the Metro</h1>
        <h2 style="color:#fff;font-size:22px;">Salary Report &mdash; {region}</h2>
        <p style="margin-top:40px;font-size:16px;">K-12 District Compensation Analysis</p>
        <p style="margin-top:60px;font-size:14px;opacity:0.9;">Generated {now}</p>
    </div>

    <div class="page">
        <h1>Entry-Level BA Salary Comparison</h1>
        <p>Starting salary for teachers with a Bachelor's degree (step 0 or minimum step), active districts only. Sorted highest to lowest.</p>
        <table>
            <tr><th>District</th><th>Entry BA Salary</th></tr>
            {entry_rows}
        </table>
    </div>

    <div class="page">
        <h1>Salary by Experience &amp; Education</h1>
        <p>Salary at 5, 10, and 15 years of experience for BA and MA lanes across active districts.</p>
        <table>
            <tr><th>District</th><th>Lane</th><th>5 Years</th><th>10 Years</th><th>15 Years</th></tr>
            {exp_rows}
        </table>
    </div>

    <div class="page">
        <h1>Salary Range by District</h1>
        <p>Minimum to maximum salary across all lanes and steps, active districts only.</p>
        <table>
            <tr><th>District</th><th>Min Salary</th><th>Max Salary</th><th>Spread</th></tr>
            {range_rows}
        </table>

        <h1 style="margin-top:30px;">Stipend Comparison</h1>
        <table>
            <tr><th>District</th><th>Union Status</th><th>NBCT</th><th>Bilingual</th><th>SpEd</th><th>Hard-to-Fill</th></tr>
            {stipend_rows}
        </table>
    </div>

    <div class="page">
        <h1>Top Paying Districts by Experience</h1>
        {top_sections}
        <div class="freshness">Data reflects active salary schedules as of {now}. All figures from publicly available master agreements.</div>
    </div>
    </body></html>"""
    return html


# ---- Salary report queries ----

def _salary_entry_ba(db, districts: list[str]) -> list[tuple[str, int]]:
    """Entry-level BA salary for each active district, highest first."""
    with db._cursor() as cur:
        cur.execute(r"""
            SELECT s.district_name, s.salary_amount
            FROM salary_schedules s
            JOIN salary_rules r ON r.district_name = s.district_name AND r.school_year = s.school_year
            WHERE r.status = 'active'
              AND s.district_name = ANY(%s)
              AND s.education_lane LIKE '%%BA%%'
              AND s.experience_years = (
                  SELECT MIN(s2.experience_years)
                  FROM salary_schedules s2
                  WHERE s2.district_name = s.district_name
                    AND s2.school_year = s.school_year
                    AND s2.education_lane = s.education_lane
              )
            ORDER BY s.salary_amount DESC
        """, (districts,))
        return cur.fetchall() or []


def _salary_experience_grid(db, districts: list[str]) -> list[tuple]:
    """Salary at 5, 10, 15 years for BA and MA lanes, active districts."""
    with db._cursor() as cur:
        cur.execute(r"""
            WITH active_districts AS (
                SELECT DISTINCT s.district_name, s.school_year, s.education_lane
                FROM salary_schedules s
                JOIN salary_rules r ON r.district_name = s.district_name AND r.school_year = s.school_year
                WHERE r.status = 'active'
                  AND s.district_name = ANY(%s)
                  AND (s.education_lane LIKE '%%BA%%' OR s.education_lane LIKE '%%MA%%')
                  AND s.education_lane NOT LIKE '%%MA+%%'
            )
            SELECT
                ad.district_name,
                ad.education_lane,
                MAX(CASE WHEN s.experience_years = 5 THEN s.salary_amount END) as y5,
                MAX(CASE WHEN s.experience_years = 10 THEN s.salary_amount END) as y10,
                MAX(CASE WHEN s.experience_years = 15 THEN s.salary_amount END) as y15
            FROM active_districts ad
            JOIN salary_schedules s ON s.district_name = ad.district_name
                AND s.school_year = ad.school_year
                AND s.education_lane = ad.education_lane
                AND s.experience_years IN (5, 10, 15)
            GROUP BY ad.district_name, ad.education_lane
            ORDER BY ad.district_name, ad.education_lane
        """, (districts,))
        return cur.fetchall() or []


def _salary_ranges(db, districts: list[str]) -> list[tuple[str, int, int]]:
    """Min and max salary by district, active only."""
    with db._cursor() as cur:
        cur.execute(r"""
            SELECT s.district_name, MIN(s.salary_amount), MAX(s.salary_amount)
            FROM salary_schedules s
            JOIN salary_rules r ON r.district_name = s.district_name AND r.school_year = s.school_year
            WHERE r.status = 'active'
              AND s.district_name = ANY(%s)
              AND s.salary_amount > 0
            GROUP BY s.district_name
            ORDER BY MAX(s.salary_amount) DESC
        """, (districts,))
        return cur.fetchall() or []


def _salary_stipends(db, districts: list[str]) -> list[tuple]:
    """Stipends + union flag for active districts."""
    with db._cursor() as cur:
        cur.execute(r"""
            SELECT r.district_name, r.stipends, r.is_non_union
            FROM salary_rules r
            WHERE r.status = 'active'
              AND r.district_name = ANY(%s)
            ORDER BY r.district_name
        """, (districts,))
        return cur.fetchall() or []


def _salary_union_flags(db, districts: list[str]) -> list[tuple[str, bool]]:
    """Union status per district."""
    with db._cursor() as cur:
        cur.execute(r"""
            SELECT district_name, is_non_union
            FROM salary_rules
            WHERE status = 'active' AND district_name = ANY(%s)
            ORDER BY district_name
        """, (districts,))
        return cur.fetchall() or []


def _salary_top_by_experience(db, districts: list[str]) -> list[tuple[str, list]]:
    """Top 5 highest-paying districts at BA/0, BA/10, MA/0, MA/10 experience levels."""
    results = []
    db_obj = db
    levels = [
        ("BA - Entry Level", "BA", 0),
        ("BA - 10 Years", "BA", 10),
        ("MA - Entry Level", "MA", 0),
        ("MA - 10 Years", "MA", 10),
    ]
    for label, lane_pattern, years in levels:
        with db_obj._cursor() as cur:
            cur.execute(r"""
                SELECT s.district_name, s.salary_amount
                FROM salary_schedules s
                JOIN salary_rules r ON r.district_name = s.district_name AND r.school_year = s.school_year
                WHERE r.status = 'active'
                  AND s.district_name = ANY(%s)
                  AND s.education_lane LIKE %s
                  AND s.education_lane NOT LIKE '%%+%%'
                  AND s.experience_years = %s
                  AND s.salary_amount > 0
                ORDER BY s.salary_amount DESC
                LIMIT 5
            """, (districts, f"%{lane_pattern}%", years))
            rows = cur.fetchall() or []
        results.append((label, rows))
    return results


# ===================================================================
# ORIGINAL (legacy) State of Metro PDF
# ===================================================================

def _generate_metro_report() -> str:
    """Generate HTML content for the State of Metro report."""
    db = _get_app().db

    # Query aggregates
    total_jobs = _get_total_jobs(db)
    jobs_by_category = _get_jobs_by_category(db)
    jobs_by_district = _get_jobs_by_district(db)[:10]  # Top 10
    salary_by_lane = _get_salary_by_lane(db)
    union_vs_nonunion = _get_union_vs_nonunion(db)
    top_paying_districts = _get_top_paying_districts(db)

    html = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">
        <style>
            * {{ margin: 0; padding: 0; box-sizing: border-box; }}
            body {{ font-family: 'Newsreader', Georgia, serif; color: #44403c; line-height: 1.6; }}
            .page {{ max-width: 8.5in; height: 11in; margin: 0 auto; padding: 0.5in; page-break-after: always; }}
            .cover {{ display: flex; flex-direction: column; justify-content: center; align-items: center; text-align: center; height: 100%; background: linear-gradient(135deg, #3a5a78 0%, #2d4760 100%); color: white; }}
            .cover h1 {{ font-family: 'Playfair Display', Georgia, serif; font-size: 48px; margin-bottom: 20px; }}
            .cover p {{ font-size: 18px; margin-bottom: 10px; }}
            h1 {{ font-family: 'Playfair Display', Georgia, serif; font-size: 32px; color: #3a5a78; margin-top: 30px; margin-bottom: 15px; border-bottom: 2px solid #d6cbbf; padding-bottom: 10px; }}
            h2 {{ font-family: 'Playfair Display', Georgia, serif; font-size: 20px; color: #44403c; margin-top: 20px; margin-bottom: 12px; }}
            .stat-box {{ background: #faf8f5; border: 1px solid #ede5db; border-radius: 8px; padding: 15px; margin: 10px 0; }}
            .stat-number {{ font-family: 'Playfair Display', Georgia, serif; font-size: 28px; font-weight: 700; color: #3a5a78; }}
            .stat-label {{ font-size: 12px; color: #6b5c4d; text-transform: uppercase; letter-spacing: 0.5px; }}
            table {{ width: 100%; border-collapse: collapse; margin: 15px 0; font-size: 12px; }}
            th {{ background: #f5f0eb; border: 1px solid #d6cbbf; padding: 8px; text-align: left; font-weight: 600; color: #56493c; }}
            td {{ border: 1px solid #ede5db; padding: 8px; }}
            .footer {{ font-size: 10px; color: #999; text-align: center; margin-top: 20px; }}
            .summary {{ display: grid; grid-template-columns: 1fr 1fr; gap: 15px; margin: 20px 0; }}
        </style>
    </head>
    <body>
        <div class="page cover">
            <h1>State of the Metro</h1>
            <h2 style="color: #ffffff; font-size: 24px;">2025-2026 Teacher Job Market Report</h2>
            <p style="margin-top: 40px; font-size: 16px;">Colorado Front Range K-12 Districts</p>
            <p style="margin-top: 60px; font-size: 14px; opacity: 0.9;">Generated {datetime.now().strftime('%B %d, %Y')}</p>
        </div>

        <div class="page">
            <h1>Executive Summary</h1>
            <div class="summary">
                <div class="stat-box">
                    <div class="stat-number">{total_jobs}</div>
                    <div class="stat-label">Active Job Listings</div>
                </div>
                <div class="stat-box">
                    <div class="stat-number">{len(jobs_by_district)}</div>
                    <div class="stat-label">Districts Tracked</div>
                </div>
            </div>

            <h2>Job Market Overview</h2>
            <p>The Colorado Front Range K-12 job market remains dynamic with {total_jobs} active teaching and administrative positions across {len(jobs_by_district)} districts. This report provides a comprehensive analysis of compensation trends, job availability, and market conditions for the 2025-2026 school year.</p>

            <h2>Jobs by Category</h2>
            <table>
                <tr>
                    <th>Category</th>
                    <th>Positions</th>
                    <th>% of Total</th>
                </tr>
                {''.join(f'<tr><td>{cat}</td><td>{count}</td><td>{count/total_jobs*100:.1f}%</td></tr>'
                  for cat, count in jobs_by_category)}
            </table>

            <h2>Top Districts by Openings</h2>
            <table>
                <tr>
                    <th>District</th>
                    <th>Open Positions</th>
                </tr>
                {''.join(f'<tr><td>{dist}</td><td>{count}</td></tr>'
                  for dist, count in jobs_by_district)}
            </table>

            <div class="footer">Page 1</div>
        </div>

        <div class="page">
            <h1>Salary Analysis</h1>

            <h2>Average Salary by Education Lane</h2>
            <table>
                <tr>
                    <th>Education Lane</th>
                    <th>Average Salary</th>
                    <th>Range</th>
                </tr>
                {''.join(f'<tr><td>{lane}</td><td>${avg:,.0f}</td><td>${min_s:,.0f} - ${max_s:,.0f}</td></tr>'
                  for lane, avg, min_s, max_s in salary_by_lane)}
            </table>

            <h2>Union vs Non-Union Compensation</h2>
            <table>
                <tr>
                    <th>Status</th>
                    <th>Average Salary</th>
                    <th>Districts</th>
                </tr>
                {''.join(f'<tr><td>{"Union" if is_union else "Non-Union"}</td><td>${avg:,.0f}</td><td>{count}</td></tr>'
                  for is_union, avg, count in union_vs_nonunion)}
            </table>

            <h2>Top Paying Districts (MA Lane, 10 Years Experience)</h2>
            <table>
                <tr>
                    <th>District</th>
                    <th>Salary</th>
                </tr>
                {''.join(f'<tr><td>{dist}</td><td>${sal:,.0f}</td></tr>'
                  for dist, sal in top_paying_districts)}
            </table>

            <div class="footer">Page 2</div>
        </div>

        <div class="page">
            <h1>Market Insights</h1>
            <h2>Key Findings</h2>
            <ul style="margin-left: 20px;">
                <li>Elementary and secondary teaching positions comprise the largest share of openings</li>
                <li>Special education and hard-to-fill roles command premium compensation packages</li>
                <li>District salary ranges vary significantly based on location and union status</li>
                <li>Experience and education credentials drive meaningful salary progression</li>
                <li>Signing bonuses and stipends supplement base compensation in competitive markets</li>
            </ul>

            <h2>Recommendations for Educators</h2>
            <ul style="margin-left: 20px;">
                <li>Use the OneBoard salary calculator to compare total compensation across districts</li>
                <li>Consider geographic factors (cost of living, commute) alongside salary</li>
                <li>Review district master agreements for non-salary benefits and growth opportunities</li>
                <li>Explore hard-to-fill incentives and specialty certifications for salary increases</li>
            </ul>

            <div style="margin-top: 40px; padding: 15px; background: #f5f0eb; border: 1px solid #d6cbbf; border-radius: 8px;">
                <p style="font-size: 12px; color: #56493c;"><strong>Data Source:</strong> OneBoard aggregates salary schedules from public district master agreements and daily job postings from 98+ Colorado school districts.</p>
                <p style="font-size: 12px; color: #56493c; margin-top: 10px;"><strong>Methodology:</strong> All salary data is sourced from publicly available official documents. Job availability reflects current postings as of {datetime.now().strftime('%B %d, %Y')}.</p>
            </div>

            <div class="footer">Page 3 | State of the Metro 2025-2026</div>
        </div>
    </body>
    </html>
    """
    return html


def _html_to_pdf(html_content: str) -> bytes:
    """Convert HTML to PDF using weasyprint."""
    try:
        from weasyprint import HTML, CSS
        from io import BytesIO

        pdf_bytes = BytesIO()
        HTML(string=html_content).write_pdf(pdf_bytes)
        return pdf_bytes.getvalue()
    except ImportError:
        logger.error("weasyprint not installed. Install with: pip install weasyprint")
        raise ValueError("PDF generation requires weasyprint library")


def _get_total_jobs(db) -> int:
    """Get total active job listings."""
    with db._cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM jobs WHERE is_active = TRUE")
        return cur.fetchone()[0] or 0


def _get_jobs_by_category(db) -> list[tuple[str, int]]:
    """Get job count by category."""
    with db._cursor() as cur:
        cur.execute("""
            SELECT category, COUNT(*) as count
            FROM jobs
            WHERE is_active = TRUE AND category IS NOT NULL
            GROUP BY category
            ORDER BY count DESC
        """)
        return cur.fetchall() or []


def _get_jobs_by_district(db) -> list[tuple[str, int]]:
    """Get top districts by job count."""
    with db._cursor() as cur:
        cur.execute("""
            SELECT district, COUNT(*) as count
            FROM jobs
            WHERE is_active = TRUE
            GROUP BY district
            ORDER BY count DESC
            LIMIT 10
        """)
        return cur.fetchall() or []


def _get_salary_by_lane(db) -> list[tuple[str, float, float, float]]:
    """Get salary statistics by education lane."""
    with db._cursor() as cur:
        cur.execute("""
            SELECT
                education_lane,
                AVG(salary_amount)::numeric as avg_salary,
                MIN(salary_amount)::numeric as min_salary,
                MAX(salary_amount)::numeric as max_salary
            FROM salary_schedules
            WHERE education_lane IS NOT NULL
            GROUP BY education_lane
            ORDER BY avg_salary DESC
        """)
        return cur.fetchall() or []


def _get_union_vs_nonunion(db) -> list[tuple[bool, float, int]]:
    """Compare union vs non-union district salaries."""
    with db._cursor() as cur:
        cur.execute("""
            SELECT
                r.is_non_union,
                AVG(s.salary_amount)::numeric as avg_salary,
                COUNT(DISTINCT r.district_name) as district_count
            FROM salary_schedules s
            JOIN salary_rules r ON s.district_name = r.district_name
                AND s.school_year = r.school_year
            GROUP BY r.is_non_union
            ORDER BY r.is_non_union
        """)
        return cur.fetchall() or []


def _get_top_paying_districts(db) -> list[tuple[str, float]]:
    """Get top 10 paying districts for MA lane at 10 years experience."""
    with db._cursor() as cur:
        cur.execute("""
            SELECT DISTINCT s.district_name, s.salary_amount
            FROM salary_schedules s
            WHERE s.education_lane LIKE '%MA%'
                AND s.experience_years = 10
                AND s.salary_amount > 0
            ORDER BY s.salary_amount DESC
            LIMIT 10
        """)
        return cur.fetchall() or []
