"""State of Metro report generation — Jobs + Salary reports."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

_MTN = ZoneInfo("America/Denver")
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
    .cover h1 { font-family: 'Playfair Display', Georgia, serif; font-size: 48px; margin-bottom: 20px; color: white; border: none; }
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


_CO_REGIONS = frozenset({
    "Denver Metro", "Northern Colorado", "Pikes Peak",
    "Western Slope", "Southern Colorado", "Central Mountains", "Southwest",
})


def _get_regions(db) -> list[str]:
    """Return sorted list of distinct Colorado regions from districts table."""
    with db._cursor() as cur:
        cur.execute("SELECT DISTINCT region FROM districts WHERE region != '' ORDER BY region")
        return [r[0] for r in cur.fetchall() if r[0] in _CO_REGIONS]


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
        raise HTTPException(status_code=500, detail="Report generation failed.")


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
        raise HTTPException(status_code=500, detail="Report generation failed.")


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
        raise HTTPException(status_code=500, detail="Report generation failed.")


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

    now = datetime.now(_MTN).strftime("%B %d, %Y at %I:%M %p")

    # ---- build rows ----
    district_rows = "".join(
        f"<tr><td>{d}</td><td>{_fmt(c)}</td></tr>" for d, c in active_by_district
    )
    category_rows = "".join(
        f"<tr><td>{cat}</td><td>{_fmt(cnt)}</td><td>{cnt / total_active * 100:.1f}%</td></tr>"
        if total_active > 0 else f"<tr><td>{cat}</td><td>{_fmt(cnt)}</td><td>-</td></tr>"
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
        raise HTTPException(status_code=500, detail="Report generation failed.")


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
        raise HTTPException(status_code=500, detail="Report generation failed.")


def _generate_salary_report(region: str) -> str:
    """Build HTML for the Salary report."""
    db = _get_app().db
    districts = _get_region_districts(db, region)
    if not districts:
        return f"<p>No districts found for region: {region}</p>"

    now = datetime.now(_MTN).strftime("%B %d, %Y at %I:%M %p")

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
            <p style="margin-top: 60px; font-size: 14px; opacity: 0.9;">Generated {datetime.now(_MTN).strftime('%B %d, %Y')}</p>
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
                <p style="font-size: 12px; color: #56493c; margin-top: 10px;"><strong>Methodology:</strong> All salary data is sourced from publicly available official documents. Job availability reflects current postings as of {datetime.now(_MTN).strftime('%B %d, %Y')}.</p>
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
        from weasyprint import HTML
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


# ===================================================================
# REPORT 3: SALARY LONGITUDINAL ANALYSIS
# ===================================================================

@router.get("/api/admin/reports/salary-longitudinal")
async def salary_longitudinal_report(
    _: None = Depends(require_admin),
):
    """Generate Salary Longitudinal Analysis as inline HTML."""
    try:
        html = await run_in_threadpool(_generate_longitudinal_report)
        return HTMLResponse(content=html)
    except Exception as exc:
        logger.error("Failed to generate longitudinal report: %s", exc)
        raise HTTPException(status_code=500, detail="Report generation failed.")


@router.get("/api/admin/reports/salary-longitudinal/pdf")
async def salary_longitudinal_report_pdf(
    _: None = Depends(require_admin),
):
    """Download Salary Longitudinal Analysis as PDF."""
    try:
        html = await run_in_threadpool(_generate_longitudinal_report)
        pdf_bytes = await run_in_threadpool(_html_to_pdf, html)
        return StreamingResponse(
            iter([pdf_bytes]),
            media_type="application/pdf",
            headers={"Content-Disposition": "attachment; filename=salary-longitudinal-analysis.pdf"},
        )
    except Exception as exc:
        logger.error("Failed to generate longitudinal PDF: %s", exc)
        raise HTTPException(status_code=500, detail="Report generation failed.")


def _generate_longitudinal_report() -> str:
    """Build HTML for the Salary Longitudinal Analysis report."""
    db = _get_app().db
    now = datetime.now(_MTN).strftime("%B %d, %Y at %I:%M %p")

    # ---- Gather data ----
    growth_data = _long_salary_growth(db)
    experience_premium = _long_experience_premium(db)
    education_premium = _long_education_premium(db)
    competitiveness = _long_competitiveness(db)
    stipend_data = _long_stipends(db)
    union_comparison = _long_union_comparison(db)
    key_findings = _long_key_findings(
        growth_data, experience_premium, education_premium, stipend_data
    )

    # ---- Section 1: Key Findings ----
    findings_html = ""
    for label, value in key_findings:
        findings_html += f"""
        <div class="stat-box">
            <div class="stat-label">{label}</div>
            <div class="stat-number">{value}</div>
        </div>"""

    # ---- Section 2: Salary Growth Over Time ----
    growth_html = _build_growth_table(growth_data)

    # ---- Section 3: Experience Premium ----
    exp_rows = ""
    for d, entry, max_sal, multiplier in experience_premium:
        exp_rows += f"<tr><td>{d}</td><td>${_fmt(entry)}</td><td>${_fmt(max_sal)}</td><td>{multiplier:.2f}x</td></tr>"

    # ---- Section 4: Education Lane Premium ----
    edu_rows = ""
    for row in education_premium:
        district = row[0]
        ba_entry = row[1]
        ma_entry = row[2]
        ma_dollar = row[3]
        ma_pct = row[4]
        ma60 = row[5]
        ma90 = row[6]
        phd = row[7]
        edu_rows += f"""<tr>
            <td>{district}</td>
            <td>{'$' + _fmt(ba_entry) if ba_entry else 'N/A'}</td>
            <td>{'$' + _fmt(ma_entry) if ma_entry else 'N/A'}</td>
            <td>{'$' + _fmt(ma_dollar) if ma_dollar else 'N/A'}</td>
            <td>{f'{ma_pct:.1f}%' if ma_pct else 'N/A'}</td>
            <td>{'$' + _fmt(ma60) if ma60 else 'N/A'}</td>
            <td>{'$' + _fmt(ma90) if ma90 else 'N/A'}</td>
            <td>{'$' + _fmt(phd) if phd else 'N/A'}</td>
        </tr>"""

    # ---- Section 5: Competitiveness Ranking ----
    comp_html = _build_competitiveness_table(competitiveness)

    # ---- Section 6: Stipend & Benefits ----
    stipend_rows = ""
    for d, stips, is_non_union in stipend_data:
        s = stips if isinstance(stips, dict) else {}

        def _fs(key, pct_key=None, _s=s):
            val = _s.get(key)
            pct_val = _s.get(pct_key) if pct_key else None
            if val:
                return f"${_fmt(val)}"
            if pct_val:
                return f"{pct_val}%"
            return "-"

        nbct = _fs("nbct", "nbct_pct")
        bilingual = _fs("bilingual", "bilingual_pct")
        sped = _fs("sped", "sped_pct")
        htf = _fs("hard_to_fill", "hard_to_fill_pct")
        sign_on = _fs("sign_on_bonus")
        stipend_rows += f"""<tr>
            <td>{d}</td>
            <td>{nbct}</td>
            <td>{bilingual}</td>
            <td>{sped}</td>
            <td>{htf}</td>
            <td>{sign_on}</td>
        </tr>"""

    # ---- Section 7: Union vs Non-Union ----
    union_rows = ""
    for label, avg_entry, avg_max, avg_mult, count in union_comparison:
        union_rows += f"""<tr>
            <td>{label}</td>
            <td>${_fmt(avg_entry)}</td>
            <td>${_fmt(avg_max)}</td>
            <td>{avg_mult:.2f}x</td>
            <td>{count}</td>
        </tr>"""

    html = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><style>{_REPORT_CSS}
    .findings-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 15px; margin: 20px 0; }}
    </style></head><body>
    <div class="page cover">
        <h1>Salary Longitudinal Analysis</h1>
        <h2 style="color:#fff;font-size:22px;">All Districts &mdash; All School Years</h2>
        <p style="margin-top:40px;font-size:16px;">K-12 Compensation Trends &amp; Competitiveness</p>
        <p style="margin-top:60px;font-size:14px;opacity:0.9;">Generated {now}</p>
    </div>

    <div class="page">
        <h1>Key Findings</h1>
        <div class="findings-grid">
            {findings_html}
        </div>
    </div>

    <div class="page">
        <h1>Salary Growth Over Time</h1>
        <p>Entry-level BA salary by school year for each district. YoY shows year-over-year percentage change. CAGR is compound annual growth rate across all available years.</p>
        {growth_html}
    </div>

    <div class="page">
        <h1>Experience Premium Analysis</h1>
        <p>Entry vs maximum salary by district (active schedules). Experience multiplier = max salary / entry salary. Sorted by multiplier, highest first.</p>
        <table>
            <tr><th>District</th><th>Entry Salary</th><th>Max Salary</th><th>Multiplier</th></tr>
            {exp_rows}
        </table>
    </div>

    <div class="page">
        <h1>Education Lane Premium</h1>
        <p>BA vs MA (and higher) at entry level by district (active schedules). Premium shown in dollars and percentage above BA.</p>
        <table>
            <tr><th>District</th><th>BA Entry</th><th>MA Entry</th><th>MA Premium $</th><th>MA Premium %</th><th>MA+60</th><th>MA+90</th><th>PhD</th></tr>
            {edu_rows}
        </table>
    </div>

    <div class="page">
        <h1>Salary Competitiveness Ranking</h1>
        <p>Active districts ranked by multiple salary benchmarks. Percentile indicates where each district falls relative to all others (100th = highest).</p>
        {comp_html}
    </div>

    <div class="page">
        <h1>Stipend &amp; Benefits Comparison</h1>
        <p>Supplemental pay by district from active salary rules. Dollar amounts shown as flat stipends; percentages indicate percentage of base salary.</p>
        <table>
            <tr><th>District</th><th>NBCT</th><th>Bilingual</th><th>SpEd</th><th>Hard-to-Fill</th><th>Sign-On</th></tr>
            {stipend_rows}
        </table>
    </div>

    <div class="page">
        <h1>Union vs Non-Union Comparison</h1>
        <p>Aggregate salary comparison between union and non-union districts (active schedules only).</p>
        <table>
            <tr><th>Status</th><th>Avg Entry</th><th>Avg Max</th><th>Avg Multiplier</th><th>Districts</th></tr>
            {union_rows}
        </table>
    </div>

    <div class="page">
        <div class="freshness">
            <strong>Methodology:</strong> All salary data sourced from publicly available district master agreements and salary schedules.
            Entry-level salaries use the minimum experience step for the BA lane. CAGR calculated as (end/start)^(1/years) - 1
            across the full span of available data for each district. Experience multiplier uses active-year data only.
            Percentiles computed across all active districts in the dataset.<br><br>
            Generated {now}.
        </div>
    </div>
    </body></html>"""
    return html


# ---- Longitudinal report queries ----

def _long_salary_growth(db) -> dict:
    """Entry-level BA salary by district and school year, all years."""
    with db._cursor() as cur:
        cur.execute(r"""
            SELECT
                s.district_name,
                s.school_year,
                MIN(s.salary_amount) as entry_salary
            FROM salary_schedules s
            WHERE s.education_lane LIKE '%%BA%%'
              AND s.education_lane NOT LIKE '%%+%%'
              AND s.salary_amount > 0
              AND s.experience_years = (
                  SELECT MIN(s2.experience_years)
                  FROM salary_schedules s2
                  WHERE s2.district_name = s.district_name
                    AND s2.school_year = s.school_year
                    AND s2.education_lane = s.education_lane
              )
            GROUP BY s.district_name, s.school_year
            ORDER BY s.district_name, s.school_year
        """)
        rows = cur.fetchall() or []

    # Organize into {district: [(year, salary), ...]}
    by_district = {}
    for district, year, salary in rows:
        by_district.setdefault(district, []).append((year, salary))
    return by_district


def _build_growth_table(growth_data: dict) -> str:
    """Build HTML table showing salary growth over time with YoY and CAGR."""
    if not growth_data:
        return "<p>No salary growth data available.</p>"

    # Collect all years
    all_years = sorted(set(
        yr for entries in growth_data.values() for yr, _ in entries
    ))

    if not all_years:
        return "<p>No salary growth data available.</p>"

    # Build header
    header = "<tr><th>District</th>"
    for yr in all_years:
        header += f"<th>{yr}</th>"
    header += "<th>CAGR</th></tr>"

    # Build rows sorted by district name
    rows = ""
    for district in sorted(growth_data.keys()):
        entries = dict(growth_data[district])
        rows += f"<tr><td>{district}</td>"
        prev_salary = None
        first_salary = None
        last_salary = None
        first_year_idx = None
        last_year_idx = None

        for i, yr in enumerate(all_years):
            salary = entries.get(yr)
            if salary:
                if first_salary is None:
                    first_salary = salary
                    first_year_idx = i
                last_salary = salary
                last_year_idx = i

                if prev_salary:
                    yoy = (salary - prev_salary) / prev_salary * 100
                    rows += f"<td>${_fmt(salary)}<br><span style='font-size:10px;color:#6b5c4d;'>{yoy:+.1f}%</span></td>"
                else:
                    rows += f"<td>${_fmt(salary)}</td>"
                prev_salary = salary
            else:
                rows += "<td style='color:#999;'>-</td>"

        # CAGR
        if first_salary and last_salary and first_year_idx is not None and last_year_idx is not None:
            n_years = last_year_idx - first_year_idx
            if n_years > 0 and first_salary > 0:
                cagr = (pow(last_salary / first_salary, 1 / n_years) - 1) * 100
                rows += f"<td><strong>{cagr:.1f}%</strong></td>"
            else:
                rows += "<td>-</td>"
        else:
            rows += "<td>-</td>"

        rows += "</tr>"

    return f"<table>{header}{rows}</table>"


def _long_experience_premium(db) -> list[tuple]:
    """Entry vs max salary by district (active), sorted by multiplier."""
    with db._cursor() as cur:
        cur.execute(r"""
            WITH active AS (
                SELECT s.district_name,
                    MIN(s.salary_amount) as entry_salary,
                    MAX(s.salary_amount) as max_salary
                FROM salary_schedules s
                JOIN salary_rules r ON r.district_name = s.district_name AND r.school_year = s.school_year
                WHERE r.status = 'active'
                  AND s.salary_amount > 0
                GROUP BY s.district_name
            )
            SELECT district_name, entry_salary, max_salary,
                   CASE WHEN entry_salary > 0 THEN max_salary::float / entry_salary ELSE 0 END as multiplier
            FROM active
            ORDER BY multiplier DESC
        """)
        return cur.fetchall() or []


def _long_education_premium(db) -> list[tuple]:
    """BA vs MA (and higher) at entry level by district, active schedules."""
    with db._cursor() as cur:
        cur.execute(r"""
            WITH entry_by_lane AS (
                SELECT
                    s.district_name,
                    s.education_lane,
                    MIN(s.salary_amount) as entry_salary
                FROM salary_schedules s
                JOIN salary_rules r ON r.district_name = s.district_name AND r.school_year = s.school_year
                WHERE r.status = 'active'
                  AND s.salary_amount > 0
                  AND s.experience_years = (
                      SELECT MIN(s2.experience_years)
                      FROM salary_schedules s2
                      WHERE s2.district_name = s.district_name
                        AND s2.school_year = s.school_year
                        AND s2.education_lane = s.education_lane
                  )
                GROUP BY s.district_name, s.education_lane
            ),
            ba AS (
                SELECT district_name, entry_salary
                FROM entry_by_lane
                WHERE education_lane LIKE '%%BA%%' AND education_lane NOT LIKE '%%+%%'
            ),
            ma AS (
                SELECT district_name, entry_salary
                FROM entry_by_lane
                WHERE (education_lane LIKE '%%MA%%' OR education_lane LIKE '%%Master%%')
                  AND education_lane NOT LIKE '%%+%%'
                  AND education_lane NOT LIKE '%%MA+%%'
            ),
            ma60 AS (
                SELECT district_name, entry_salary
                FROM entry_by_lane
                WHERE education_lane LIKE '%%MA+60%%' OR education_lane LIKE '%%MA + 60%%'
            ),
            ma90 AS (
                SELECT district_name, entry_salary
                FROM entry_by_lane
                WHERE education_lane LIKE '%%MA+90%%' OR education_lane LIKE '%%MA + 90%%'
            ),
            phd AS (
                SELECT district_name, entry_salary
                FROM entry_by_lane
                WHERE education_lane LIKE '%%PhD%%' OR education_lane LIKE '%%Doctorate%%'
                   OR education_lane LIKE '%%Ed.D%%' OR education_lane LIKE '%%EdD%%'
            )
            SELECT
                ba.district_name,
                ba.entry_salary as ba_entry,
                ma.entry_salary as ma_entry,
                COALESCE(ma.entry_salary, 0) - COALESCE(ba.entry_salary, 0) as ma_premium_dollar,
                CASE WHEN COALESCE(ba.entry_salary, 0) > 0
                     THEN (COALESCE(ma.entry_salary, 0) - ba.entry_salary)::float / ba.entry_salary * 100
                     ELSE NULL END as ma_premium_pct,
                ma60.entry_salary as ma60_entry,
                ma90.entry_salary as ma90_entry,
                phd.entry_salary as phd_entry
            FROM ba
            LEFT JOIN ma ON ba.district_name = ma.district_name
            LEFT JOIN ma60 ON ba.district_name = ma60.district_name
            LEFT JOIN ma90 ON ba.district_name = ma90.district_name
            LEFT JOIN phd ON ba.district_name = phd.district_name
            ORDER BY ma_premium_pct DESC NULLS LAST
        """)
        return cur.fetchall() or []


def _long_competitiveness(db) -> dict:
    """Rank active districts by multiple salary benchmarks."""
    results = {}
    benchmarks = [
        ("entry_ba", r"""
            SELECT s.district_name, MIN(s.salary_amount) as sal
            FROM salary_schedules s
            JOIN salary_rules r ON r.district_name = s.district_name AND r.school_year = s.school_year
            WHERE r.status = 'active'
              AND s.education_lane LIKE '%%BA%%' AND s.education_lane NOT LIKE '%%+%%'
              AND s.salary_amount > 0
              AND s.experience_years = (
                  SELECT MIN(s2.experience_years)
                  FROM salary_schedules s2
                  WHERE s2.district_name = s.district_name AND s2.school_year = s.school_year
                    AND s2.education_lane = s.education_lane
              )
            GROUP BY s.district_name ORDER BY sal DESC
        """),
        ("entry_ma", r"""
            SELECT s.district_name, MIN(s.salary_amount) as sal
            FROM salary_schedules s
            JOIN salary_rules r ON r.district_name = s.district_name AND r.school_year = s.school_year
            WHERE r.status = 'active'
              AND (s.education_lane LIKE '%%MA%%' OR s.education_lane LIKE '%%Master%%')
              AND s.education_lane NOT LIKE '%%+%%' AND s.education_lane NOT LIKE '%%MA+%%'
              AND s.salary_amount > 0
              AND s.experience_years = (
                  SELECT MIN(s2.experience_years)
                  FROM salary_schedules s2
                  WHERE s2.district_name = s.district_name AND s2.school_year = s.school_year
                    AND s2.education_lane = s.education_lane
              )
            GROUP BY s.district_name ORDER BY sal DESC
        """),
        ("10yr_ba", r"""
            SELECT s.district_name, MAX(s.salary_amount) as sal
            FROM salary_schedules s
            JOIN salary_rules r ON r.district_name = s.district_name AND r.school_year = s.school_year
            WHERE r.status = 'active'
              AND s.education_lane LIKE '%%BA%%' AND s.education_lane NOT LIKE '%%+%%'
              AND s.experience_years = 10
              AND s.salary_amount > 0
            GROUP BY s.district_name ORDER BY sal DESC
        """),
        ("10yr_ma", r"""
            SELECT s.district_name, MAX(s.salary_amount) as sal
            FROM salary_schedules s
            JOIN salary_rules r ON r.district_name = s.district_name AND r.school_year = s.school_year
            WHERE r.status = 'active'
              AND (s.education_lane LIKE '%%MA%%' OR s.education_lane LIKE '%%Master%%')
              AND s.education_lane NOT LIKE '%%+%%' AND s.education_lane NOT LIKE '%%MA+%%'
              AND s.experience_years = 10
              AND s.salary_amount > 0
            GROUP BY s.district_name ORDER BY sal DESC
        """),
        ("max_salary", r"""
            SELECT s.district_name, MAX(s.salary_amount) as sal
            FROM salary_schedules s
            JOIN salary_rules r ON r.district_name = s.district_name AND r.school_year = s.school_year
            WHERE r.status = 'active'
              AND s.salary_amount > 0
            GROUP BY s.district_name ORDER BY sal DESC
        """),
    ]
    with db._cursor() as cur:
        for key, sql in benchmarks:
            cur.execute(sql)
            rows = cur.fetchall() or []
            results[key] = rows
    return results


def _build_competitiveness_table(comp_data: dict) -> str:
    """Build HTML tables for competitiveness rankings."""
    labels = {
        "entry_ba": "Entry BA",
        "entry_ma": "Entry MA",
        "10yr_ba": "10-Year BA",
        "10yr_ma": "10-Year MA",
        "max_salary": "Max Salary",
    }
    html = ""
    for key in ["entry_ba", "entry_ma", "10yr_ba", "10yr_ma", "max_salary"]:
        rows = comp_data.get(key, [])
        if not rows:
            continue
        total = len(rows)
        html += f"<h2>{labels[key]}</h2><table><tr><th>Rank</th><th>District</th><th>Salary</th><th>Percentile</th></tr>"
        for i, (district, salary) in enumerate(rows):
            rank = i + 1
            percentile = round((total - rank) / total * 100) if total > 0 else 0
            html += f"<tr><td>{rank}</td><td>{district}</td><td>${_fmt(salary)}</td><td>{percentile}th</td></tr>"
        html += "</table>"
    return html


def _long_stipends(db) -> list[tuple]:
    """Stipend data for all active districts."""
    with db._cursor() as cur:
        cur.execute(r"""
            SELECT r.district_name, r.stipends, r.is_non_union
            FROM salary_rules r
            WHERE r.status = 'active'
            ORDER BY r.district_name
        """)
        return cur.fetchall() or []


def _long_union_comparison(db) -> list[tuple]:
    """Union vs non-union aggregate comparison."""
    with db._cursor() as cur:
        cur.execute(r"""
            WITH district_stats AS (
                SELECT
                    s.district_name,
                    r.is_non_union,
                    MIN(s.salary_amount) as entry_salary,
                    MAX(s.salary_amount) as max_salary,
                    CASE WHEN MIN(s.salary_amount) > 0
                         THEN MAX(s.salary_amount)::float / NULLIF(MIN(s.salary_amount), 0)
                         ELSE NULL END as multiplier
                FROM salary_schedules s
                JOIN salary_rules r ON r.district_name = s.district_name AND r.school_year = s.school_year
                WHERE r.status = 'active'
                  AND s.salary_amount > 0
                GROUP BY s.district_name, r.is_non_union
            )
            SELECT
                CASE WHEN is_non_union THEN 'Non-Union' ELSE 'Union' END as status,
                ROUND(AVG(entry_salary))::integer as avg_entry,
                ROUND(AVG(max_salary))::integer as avg_max,
                COALESCE(AVG(multiplier), 0) as avg_multiplier,
                COUNT(*) as district_count
            FROM district_stats
            GROUP BY is_non_union
            ORDER BY is_non_union
        """)
        return cur.fetchall() or []


def _long_key_findings(growth_data, experience_premium, education_premium, stipend_data) -> list[tuple]:
    """Derive key findings from the gathered data."""
    findings = []

    # Highest-paying district at entry (from growth data, latest year)
    latest_entries = {}
    for district, entries in growth_data.items():
        if entries:
            latest = max(entries, key=lambda x: x[0])
            latest_entries[district] = latest[1]
    if latest_entries:
        top_district = max(latest_entries, key=latest_entries.get)
        findings.append(("Highest Entry BA (Latest Year)", f"{top_district}: ${_fmt(latest_entries[top_district])}"))

    # Fastest salary growth (CAGR) — need all_years ordering
    best_cagr = None
    best_cagr_district = None
    all_years = sorted(set(yr for entries in growth_data.values() for yr, _ in entries))
    for district, entries in growth_data.items():
        entry_dict = dict(entries)
        years_present = [yr for yr in all_years if yr in entry_dict]
        if len(years_present) >= 2:
            first_yr = years_present[0]
            last_yr = years_present[-1]
            first_idx = all_years.index(first_yr)
            last_idx = all_years.index(last_yr)
            n = last_idx - first_idx
            if n > 0 and entry_dict[first_yr] > 0:
                cagr = (pow(entry_dict[last_yr] / entry_dict[first_yr], 1 / n) - 1) * 100
                if best_cagr is None or cagr > best_cagr:
                    best_cagr = cagr
                    best_cagr_district = district
    if best_cagr_district:
        findings.append(("Fastest Salary Growth (CAGR)", f"{best_cagr_district}: {best_cagr:.1f}%"))

    # Biggest MA premium
    if education_premium:
        best_ma = None
        for row in education_premium:
            if row[4] is not None:  # ma_premium_pct
                if best_ma is None or row[4] > best_ma[4]:
                    best_ma = row
        if best_ma:
            findings.append(("Biggest MA Premium", f"{best_ma[0]}: +{best_ma[4]:.1f}% (${_fmt(best_ma[3])})"))

    # Best NBCT stipend
    best_nbct = None
    best_nbct_district = None
    for d, stips, _ in stipend_data:
        s = stips if isinstance(stips, dict) else {}
        nbct_val = s.get("nbct")
        if isinstance(nbct_val, (int, float)) and (best_nbct is None or nbct_val > best_nbct):
            best_nbct = nbct_val
            best_nbct_district = d
    if best_nbct_district:
        findings.append(("Best NBCT Stipend", f"{best_nbct_district}: ${_fmt(best_nbct)}"))

    return findings


# ===================================================================
# CUSTOM SALARY COMPARISON REPORT
# ===================================================================

@router.get("/api/admin/reports/salary-years")
async def get_salary_years(_: None = Depends(require_admin)):
    """Return distinct school years available in salary_schedules."""
    db = _get_app().db
    with db._cursor() as cur:
        cur.execute(
            "SELECT DISTINCT school_year FROM salary_schedules ORDER BY school_year"
        )
        years = [r[0] for r in cur.fetchall()]
    return {"years": years}


def _custom_salary_data(body: dict) -> dict:
    """Build the custom salary comparison report data."""
    db = _get_app().db

    districts = body.get("districts", [])
    start_year = body.get("start_year", "")
    end_year = body.get("end_year", "")
    lanes = body.get("lanes", ["BA"])
    benchmarks = body.get("benchmarks", [0, 5, 10])
    include_stipends = body.get("include_stipends", [])
    include_union_status = body.get("include_union_status", False)

    if not districts or len(districts) < 2 or len(districts) > 10:
        raise ValueError("Select 2-10 districts")

    if "all" in [l.lower() for l in lanes]:
        lanes = ["BA", "MA", "MA+30", "MA+45", "PhD"]

    # Resolve all years in the range
    with db._cursor() as cur:
        cur.execute(
            "SELECT DISTINCT school_year FROM salary_schedules ORDER BY school_year"
        )
        all_years = [r[0] for r in cur.fetchall()]

    if start_year and end_year:
        years_in_range = [y for y in all_years if start_year <= y <= end_year]
    elif start_year:
        years_in_range = [y for y in all_years if y >= start_year]
    elif end_year:
        years_in_range = [y for y in all_years if y <= end_year]
    else:
        years_in_range = all_years

    if not years_in_range:
        years_in_range = all_years[-3:] if len(all_years) >= 3 else all_years

    # Lane fallbacks
    lane_fallbacks = {
        "BA": ["BA", "BS", "B.A.", "Bachelor", "bachelor"],
        "MA": ["MA", "MS", "M.A.", "Master", "master", "MA+0"],
        "MA+30": ["MA+30", "MA+45", "MA+60"],
        "MA+45": ["MA+45", "MA+60", "MA+30"],
        "PhD": ["PhD", "EdD", "Doctorate", "PhD/EdD"],
    }

    # PhD cascade: if PhD not found, try these in order
    _PHD_CASCADE = [
        ("MA+45", ["MA+45", "MA+60"]),
        ("MA+30", ["MA+30"]),
        ("MA", ["MA", "MS", "M.A.", "Master", "master", "MA+0"]),
    ]

    dist_placeholders = ",".join(["%s"] * len(districts))

    def _entry_query(cur, lane_names, dists, yrs):
        """Run entry-salary query for a set of lane names. Returns {dist: {year: sal}}."""
        lph = ",".join(["%s"] * len(lane_names))
        lp = tuple(l.lower() for l in lane_names)
        sql = f"""
            SELECT district_name, school_year, salary_amount, experience_years
            FROM salary_schedules
            WHERE district_name IN ({dist_placeholders})
              AND LOWER(education_lane) IN ({lph})
              AND school_year = ANY(%s)
              AND experience_years = (
                  SELECT MIN(s2.experience_years)
                  FROM salary_schedules s2
                  WHERE s2.district_name = salary_schedules.district_name
                    AND s2.school_year = salary_schedules.school_year
                    AND LOWER(s2.education_lane) IN ({lph})
              )
            ORDER BY district_name, school_year
        """
        params = tuple(dists) + lp + (yrs,) + lp
        cur.execute(sql, params)
        result: dict[str, dict[str, int]] = {}
        for d, yr, sal, _ in cur.fetchall():
            result.setdefault(d, {})[yr] = sal
        return result

    # ── Entry comparison: MIN(experience_years) salary per district/year/lane
    entry_comparison = []
    with db._cursor() as cur:
        for lane in lanes:
            ltry = lane_fallbacks.get(lane, [lane])
            dist_years = _entry_query(cur, ltry, districts, years_in_range)

            # PhD fallback: for districts missing PhD data, cascade down
            fallback_notes: dict[str, str] = {}  # district -> fallback lane label
            if lane == "PhD":
                missing = [d for d in districts if d not in dist_years]
                for fb_label, fb_names in _PHD_CASCADE:
                    if not missing:
                        break
                    fb_data = _entry_query(cur, fb_names, missing, years_in_range)
                    for d in list(missing):
                        if d in fb_data:
                            dist_years[d] = fb_data[d]
                            fallback_notes[d] = fb_label
                            missing.remove(d)

            for d in districts:
                ydata = dist_years.get(d, {})
                if not ydata:
                    continue
                year_dict = {y: ydata.get(y) for y in years_in_range}
                # Calculate CAGR
                available = [(y, v) for y, v in sorted(year_dict.items()) if v]
                cagr = None
                if len(available) >= 2:
                    first_val = available[0][1]
                    last_val = available[-1][1]
                    n = len(years_in_range) - 1
                    if first_val and last_val and n > 0 and first_val > 0:
                        cagr = round(
                            ((last_val / first_val) ** (1 / n) - 1) * 100, 2
                        )
                row = {
                    "district": d,
                    "lane": lane,
                    "years": year_dict,
                    "cagr": cagr,
                }
                if d in fallback_notes:
                    row["fallback_lane"] = fallback_notes[d]
                entry_comparison.append(row)

    # ── Benchmarks: salary at specific experience years (latest year)
    latest_year = years_in_range[-1] if years_in_range else ""
    benchmark_data = []
    if latest_year:
        with db._cursor() as cur:
            for lane in lanes:
                ltry = lane_fallbacks.get(lane, [lane])
                lane_ph = ",".join(["%s"] * len(ltry))
                lane_params = tuple(l.lower() for l in ltry)

                sql = f"""
                    SELECT district_name, experience_years, salary_amount
                    FROM salary_schedules
                    WHERE district_name IN ({dist_placeholders})
                      AND LOWER(education_lane) IN ({lane_ph})
                      AND school_year = %s
                    ORDER BY district_name, experience_years
                """
                params = tuple(districts) + lane_params + (latest_year,)
                cur.execute(sql, params)
                rows = cur.fetchall()

                dist_exp: dict[str, dict[int, int]] = {}
                for d, exp, sal in rows:
                    dist_exp.setdefault(d, {})[exp] = sal

                # PhD fallback for benchmarks too
                bm_fallback_notes: dict[str, str] = {}
                if lane == "PhD":
                    missing = [d for d in districts if d not in dist_exp]
                    for fb_label, fb_names in _PHD_CASCADE:
                        if not missing:
                            break
                        fb_ph = ",".join(["%s"] * len(fb_names))
                        fb_params = tuple(l.lower() for l in fb_names)
                        fb_sql = f"""
                            SELECT district_name, experience_years, salary_amount
                            FROM salary_schedules
                            WHERE district_name IN ({dist_placeholders})
                              AND LOWER(education_lane) IN ({fb_ph})
                              AND school_year = %s
                            ORDER BY district_name, experience_years
                        """
                        cur.execute(fb_sql, tuple(missing) + fb_params + (latest_year,))
                        for d, exp, sal in cur.fetchall():
                            dist_exp.setdefault(d, {})[exp] = sal
                            bm_fallback_notes[d] = fb_label
                        missing = [d for d in missing if d not in dist_exp]

                for d in districts:
                    edata = dist_exp.get(d, {})
                    if not edata:
                        continue
                    row = {"district": d, "lane": lane, "year": latest_year}
                    if d in bm_fallback_notes:
                        row["fallback_lane"] = bm_fallback_notes[d]
                    for b in benchmarks:
                        row[f"exp_{b}"] = edata.get(b)
                    # Max salary
                    row["max"] = max(edata.values()) if edata else None
                    benchmark_data.append(row)

    # ── Stipends
    stipend_data = []
    if include_stipends:
        with db._cursor() as cur:
            sql = f"""
                SELECT district_name, stipends, is_non_union
                FROM salary_rules
                WHERE district_name IN ({dist_placeholders})
                  AND school_year = %s
            """
            cur.execute(sql, tuple(districts) + (latest_year,))
            rows = cur.fetchall()

            for d, stips_raw, is_nu in rows:
                stips = stips_raw if isinstance(stips_raw, dict) else {}
                row: dict = {"district": d}
                for s in include_stipends:
                    val = stips.get(s)
                    if val is None:
                        # Try percentage variant
                        pct_val = stips.get(f"{s}_pct")
                        row[s] = f"{pct_val}%" if pct_val else None
                    else:
                        row[s] = val
                if include_union_status:
                    row["is_non_union"] = bool(is_nu)
                stipend_data.append(row)

        # Fill in districts with no rules row
        found = {r["district"] for r in stipend_data}
        for d in districts:
            if d not in found:
                row = {"district": d}
                for s in include_stipends:
                    row[s] = None
                if include_union_status:
                    row["is_non_union"] = None
                stipend_data.append(row)

    # ── Auto-generated insights
    insights = _generate_custom_insights(
        entry_comparison, benchmark_data, stipend_data,
        include_stipends, years_in_range, latest_year,
    )

    return {
        "entry_comparison": entry_comparison,
        "benchmarks": benchmark_data,
        "stipends": stipend_data,
        "insights": insights,
        "years": years_in_range,
        "latest_year": latest_year,
    }


def _generate_custom_insights(
    entry_comp, benchmarks, stipends, stipend_types, years, latest_year
) -> list[str]:
    """Auto-generate textual insights from the comparison data."""
    insights = []

    # Highest entry salary per lane
    for lane in {r["lane"] for r in entry_comp}:
        lane_rows = [r for r in entry_comp if r["lane"] == lane and r["years"].get(latest_year)]
        if lane_rows:
            best = max(lane_rows, key=lambda r: r["years"][latest_year])
            insights.append(
                f"{best['district']} has the highest {lane} entry salary at "
                f"${best['years'][latest_year]:,} ({latest_year})."
            )

    # Fastest growth (CAGR)
    cagr_rows = [r for r in entry_comp if r.get("cagr") is not None]
    if cagr_rows:
        best_cagr = max(cagr_rows, key=lambda r: r["cagr"])
        if best_cagr["cagr"] > 0:
            insights.append(
                f"{best_cagr['district']} has the fastest {best_cagr['lane']} entry growth "
                f"at {best_cagr['cagr']:.1f}% CAGR across the selected period."
            )

    # Best benchmark max salary
    if benchmarks:
        max_rows = [r for r in benchmarks if r.get("max")]
        if max_rows:
            best_max = max(max_rows, key=lambda r: r["max"])
            insights.append(
                f"{best_max['district']} offers the highest {best_max['lane']} max salary "
                f"at ${best_max['max']:,}."
            )

    # Best stipends
    for stype in stipend_types:
        typed_rows = [r for r in stipends if r.get(stype) and isinstance(r[stype], (int, float))]
        if typed_rows:
            best = max(typed_rows, key=lambda r: r[stype])
            label = stype.upper().replace("_", " ")
            insights.append(
                f"{best['district']} offers the highest {label} stipend at ${best[stype]:,}."
            )

    # PhD fallback notes
    fb_rows = [r for r in entry_comp if r.get("fallback_lane")]
    if fb_rows:
        grouped: dict[str, list[str]] = {}
        for r in fb_rows:
            grouped.setdefault(r["fallback_lane"], []).append(r["district"])
        for fb_lane, dists in grouped.items():
            names = ", ".join(dists)
            insights.append(
                f"PhD lane not available for {names} — showing {fb_lane} "
                f"(next highest lane with data)."
            )

    return insights


@router.post("/api/admin/reports/custom-salary")
async def custom_salary_report(request: Request, _: None = Depends(require_admin)):
    """Generate custom salary comparison as JSON."""
    body = await request.json()
    try:
        result = await run_in_threadpool(_custom_salary_data, body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.error("Custom salary report failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Report generation failed.")
    return result


def _custom_salary_report_html(data: dict, body: dict) -> str:
    """Render the custom salary JSON data as an HTML document for PDF."""
    now = datetime.now(_MTN).strftime("%B %d, %Y at %I:%M %p")
    districts = body.get("districts", [])
    years = data.get("years", [])
    latest = data.get("latest_year", "")

    # Cover page
    html = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><style>{_REPORT_CSS}</style></head><body>
    <div class="page cover">
        <h1>Custom Salary Comparison</h1>
        <p style="margin-top:20px;font-size:16px;">{len(districts)} Districts | {years[0] if years else '?'} to {years[-1] if years else '?'}</p>
        <p style="margin-top:60px;font-size:14px;opacity:0.9;">Generated {now}</p>
    </div>"""

    # Insights page
    insights = data.get("insights", [])
    if insights:
        html += """<div class="page"><h1>Key Insights</h1><ul>"""
        for ins in insights:
            html += f"<li style='margin-bottom:8px;'>{ins}</li>"
        html += "</ul></div>"

    # Entry comparison table
    entry = data.get("entry_comparison", [])
    if entry:
        html += """<div class="page"><h1>Entry Salary Comparison</h1>"""
        # Group by lane
        lane_set = []
        seen = set()
        for r in entry:
            if r["lane"] not in seen:
                lane_set.append(r["lane"])
                seen.add(r["lane"])
        for lane in lane_set:
            lane_rows = [r for r in entry if r["lane"] == lane]
            html += f"<h2>{lane} Lane</h2>"
            html += "<table><thead><tr><th>District</th>"
            for y in years:
                html += f"<th>{y}</th>"
            html += "<th>CAGR</th></tr></thead><tbody>"
            for r in lane_rows:
                fb = r.get("fallback_lane")
                name = r["district"]
                if fb:
                    name += f" <span style='color:#b8956a;font-size:11px;'>({fb}*)</span>"
                html += f"<tr><td>{name}</td>"
                for y in years:
                    v = r["years"].get(y)
                    html += f"<td>${_fmt(v)}</td>" if v else "<td>-</td>"
                cagr = r.get("cagr")
                html += f"<td>{cagr:.1f}%</td>" if cagr is not None else "<td>-</td>"
                html += "</tr>"
            # Fallback footnote
            fb_dists = [r for r in lane_rows if r.get("fallback_lane")]
            if fb_dists:
                html += "</tbody></table>"
                html += "<p style='font-size:11px;color:#8c7a64;margin-top:4px;'>* PhD lane not available — showing next highest lane with data.</p>"
            else:
                html += "</tbody></table>"
        html += "</div>"

    # Benchmarks table
    bm = data.get("benchmarks", [])
    if bm:
        html += """<div class="page"><h1>Experience Benchmarks</h1>"""
        html += f"<p style='color:#6b5c4d;font-size:13px;'>School year: {latest}</p>"
        # Get benchmark columns
        bm_cols = sorted({k for r in bm for k in r if k.startswith("exp_")}, key=lambda x: int(x.split("_")[1]))
        html += "<table><thead><tr><th>District</th><th>Lane</th>"
        for c in bm_cols:
            yrs = c.split("_")[1]
            html += f"<th>{yrs} yrs</th>"
        html += "<th>Max</th></tr></thead><tbody>"
        for r in bm:
            html += f"<tr><td>{r['district']}</td><td>{r['lane']}</td>"
            for c in bm_cols:
                v = r.get(c)
                html += f"<td>${_fmt(v)}</td>" if v else "<td>-</td>"
            mx = r.get("max")
            html += f"<td>${_fmt(mx)}</td>" if mx else "<td>-</td>"
            html += "</tr>"
        html += "</tbody></table></div>"

    # Stipends table
    stips = data.get("stipends", [])
    if stips:
        html += """<div class="page"><h1>Stipends</h1>"""
        stip_types = body.get("include_stipends", [])
        html += "<table><thead><tr><th>District</th>"
        for s in stip_types:
            html += f"<th>{s.upper().replace('_', ' ')}</th>"
        if body.get("include_union_status"):
            html += "<th>Non-Union</th>"
        html += "</tr></thead><tbody>"
        for r in stips:
            html += f"<tr><td>{r['district']}</td>"
            for s in stip_types:
                v = r.get(s)
                if v is None:
                    html += "<td>-</td>"
                elif isinstance(v, str):
                    html += f"<td>{v}</td>"
                else:
                    html += f"<td>${_fmt(v)}</td>"
            if body.get("include_union_status"):
                nu = r.get("is_non_union")
                html += f"<td>{'Yes' if nu else 'No' if nu is not None else '-'}</td>"
            html += "</tr>"
        html += "</tbody></table></div>"

    html += f"""<div class="page"><div class="footer">OneBoard K12 Custom Salary Comparison | Generated {now}</div></div>
    </body></html>"""
    return html


@router.post("/api/admin/reports/custom-salary/pdf")
async def custom_salary_report_pdf(request: Request, _: None = Depends(require_admin)):
    """Generate custom salary comparison as PDF."""
    body = await request.json()
    try:
        data = await run_in_threadpool(_custom_salary_data, body)
        html = _custom_salary_report_html(data, body)
        pdf_bytes = await run_in_threadpool(_html_to_pdf, html)
        return StreamingResponse(
            iter([pdf_bytes]),
            media_type="application/pdf",
            headers={"Content-Disposition": "attachment; filename=custom-salary-comparison.pdf"},
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.error("Custom salary PDF failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Report generation failed.")


# ===================================================================
# V2 CUSTOM JOBS REPORT — Category-filtered hiring pattern analysis
# ===================================================================

@router.post("/api/admin/reports/custom-jobs")
async def custom_jobs_report(request: Request, _: None = Depends(require_admin)):
    """Generate custom jobs hiring-pattern report as JSON."""
    body = await request.json()
    try:
        result = await run_in_threadpool(_custom_jobs_data, body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.error("Custom jobs report failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Report generation failed.")
    return result


@router.post("/api/admin/reports/custom-jobs/pdf")
async def custom_jobs_report_pdf(request: Request, _: None = Depends(require_admin)):
    """Generate custom jobs hiring-pattern report as PDF."""
    body = await request.json()
    try:
        data = await run_in_threadpool(_custom_jobs_data, body)
        html = _custom_jobs_report_html(data, body)
        pdf_bytes = await run_in_threadpool(_html_to_pdf, html)
        return StreamingResponse(
            iter([pdf_bytes]),
            media_type="application/pdf",
            headers={"Content-Disposition": "attachment; filename=custom-jobs-report.pdf"},
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.error("Custom jobs PDF failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Report generation failed.")


def _custom_jobs_data(body: dict) -> dict:
    """Build the custom jobs hiring-pattern report data."""
    db = _get_app().db

    categories = body.get("categories", [])  # e.g. ["sped/interventionist", "elementary"]
    districts = body.get("districts", [])  # optional filter; empty = all
    region = body.get("region", "")  # optional region filter
    days = body.get("days", 90)  # lookback window

    if not categories:
        raise ValueError("Select at least one role category")

    # Resolve districts from region if no explicit list
    if not districts and region:
        districts = _get_region_districts(db, region)
    # If still no districts, use Colorado districts only
    if not districts:
        co_regions = ("Denver Metro", "Northern Colorado", "Pikes Peak",
                      "Western Slope", "Southern Colorado", "Central Mountains", "Southwest")
        with db._cursor() as cur:
            cur.execute(
                "SELECT DISTINCT j.district FROM jobs j "
                "JOIN districts d ON d.name = j.district "
                "WHERE d.region = ANY(%s) ORDER BY j.district",
                (list(co_regions),),
            )
            districts = [r[0] for r in cur.fetchall()]

    cat_ph = ",".join(["%s"] * len(categories))
    cat_params = tuple(c.lower() for c in categories)
    dist_ph = ",".join(["%s"] * len(districts))
    dist_params = tuple(districts)

    with db._cursor() as cur:
        # 1. Active postings by district + category
        cur.execute(
            f"""SELECT district, LOWER(category), COUNT(*)
                FROM jobs
                WHERE is_active = TRUE
                  AND district IN ({dist_ph})
                  AND LOWER(category) IN ({cat_ph})
                GROUP BY district, LOWER(category)
                ORDER BY district, LOWER(category)""",
            dist_params + cat_params,
        )
        active_rows = cur.fetchall()

        # 2. Removed (deactivated) postings in the lookback window
        cur.execute(
            f"""SELECT district, LOWER(category), COUNT(*)
                FROM jobs
                WHERE is_active = FALSE
                  AND last_seen > NOW() - INTERVAL '1 day' * %s
                  AND district IN ({dist_ph})
                  AND LOWER(category) IN ({cat_ph})
                GROUP BY district, LOWER(category)
                ORDER BY district, LOWER(category)""",
            (days,) + dist_params + cat_params,
        )
        removed_rows = cur.fetchall()

        # 3. New postings in the lookback window
        cur.execute(
            f"""SELECT district, LOWER(category), COUNT(*)
                FROM jobs
                WHERE first_seen > NOW() - INTERVAL '1 day' * %s
                  AND district IN ({dist_ph})
                  AND LOWER(category) IN ({cat_ph})
                GROUP BY district, LOWER(category)
                ORDER BY district, LOWER(category)""",
            (days,) + dist_params + cat_params,
        )
        new_rows = cur.fetchall()

        # 4. Average posting duration (days active) for removed jobs
        cur.execute(
            f"""SELECT district, LOWER(category),
                       ROUND(AVG(EXTRACT(EPOCH FROM (last_seen - first_seen)) / 86400)::numeric, 1) as avg_days,
                       ROUND(PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM (last_seen - first_seen)) / 86400)::numeric, 1) as median_days
                FROM jobs
                WHERE is_active = FALSE
                  AND last_seen > NOW() - INTERVAL '1 day' * %s
                  AND district IN ({dist_ph})
                  AND LOWER(category) IN ({cat_ph})
                GROUP BY district, LOWER(category)
                ORDER BY district, LOWER(category)""",
            (days,) + dist_params + cat_params,
        )
        duration_rows = cur.fetchall()

        # 5. Weekly posting velocity (last N days, by week)
        cur.execute(
            f"""SELECT district,
                       DATE_TRUNC('week', first_seen)::date as week_start,
                       COUNT(*)
                FROM jobs
                WHERE first_seen > NOW() - INTERVAL '1 day' * %s
                  AND district IN ({dist_ph})
                  AND LOWER(category) IN ({cat_ph})
                GROUP BY district, DATE_TRUNC('week', first_seen)::date
                ORDER BY week_start""",
            (days,) + dist_params + cat_params,
        )
        velocity_rows = cur.fetchall()

        # 6. Removal velocity (when jobs disappear, by week)
        cur.execute(
            f"""SELECT district,
                       DATE_TRUNC('week', last_seen)::date as week_end,
                       COUNT(*)
                FROM jobs
                WHERE is_active = FALSE
                  AND last_seen > NOW() - INTERVAL '1 day' * %s
                  AND district IN ({dist_ph})
                  AND LOWER(category) IN ({cat_ph})
                GROUP BY district, DATE_TRUNC('week', last_seen)::date
                ORDER BY week_end""",
            (days,) + dist_params + cat_params,
        )
        removal_velocity_rows = cur.fetchall()

    # ── Assemble district-level data
    district_data = []
    for d in sorted(districts):
        active_by_cat = {cat: cnt for dd, cat, cnt in active_rows if dd == d}
        removed_by_cat = {cat: cnt for dd, cat, cnt in removed_rows if dd == d}
        new_by_cat = {cat: cnt for dd, cat, cnt in new_rows if dd == d}
        dur_by_cat = {cat: {"avg": avg, "median": med} for dd, cat, avg, med in duration_rows if dd == d}

        total_active = sum(active_by_cat.values())
        total_removed = sum(removed_by_cat.values())
        total_new = sum(new_by_cat.values())

        if total_active == 0 and total_removed == 0 and total_new == 0:
            continue

        row = {
            "district": d,
            "active": total_active,
            "removed": total_removed,
            "new_posted": total_new,
            "by_category": {},
        }
        for c in categories:
            cl = c.lower()
            row["by_category"][cl] = {
                "active": active_by_cat.get(cl, 0),
                "removed": removed_by_cat.get(cl, 0),
                "new_posted": new_by_cat.get(cl, 0),
                "avg_days": float(dur_by_cat.get(cl, {}).get("avg", 0) or 0),
                "median_days": float(dur_by_cat.get(cl, {}).get("median", 0) or 0),
            }
        district_data.append(row)

    # ── Velocity timeline (posting + removal)
    posting_timeline: dict[str, dict[str, int]] = {}
    for d, wk, cnt in velocity_rows:
        wk_str = str(wk)
        posting_timeline.setdefault(wk_str, {}).setdefault(d, 0)
        posting_timeline[wk_str][d] += cnt

    removal_timeline: dict[str, dict[str, int]] = {}
    for d, wk, cnt in removal_velocity_rows:
        wk_str = str(wk)
        removal_timeline.setdefault(wk_str, {}).setdefault(d, 0)
        removal_timeline[wk_str][d] += cnt

    # ── Category totals
    cat_totals = []
    for c in categories:
        cl = c.lower()
        total_a = sum(r["by_category"].get(cl, {}).get("active", 0) for r in district_data)
        total_r = sum(r["by_category"].get(cl, {}).get("removed", 0) for r in district_data)
        total_n = sum(r["by_category"].get(cl, {}).get("new_posted", 0) for r in district_data)
        cat_totals.append({
            "category": cl,
            "active": total_a,
            "removed": total_r,
            "new_posted": total_n,
        })

    # ── Insights
    insights = _generate_jobs_insights(district_data, categories, days)

    return {
        "districts": district_data,
        "category_totals": cat_totals,
        "posting_timeline": posting_timeline,
        "removal_timeline": removal_timeline,
        "insights": insights,
        "days": days,
        "categories": categories,
    }


def _generate_jobs_insights(district_data, categories, days) -> list[str]:
    """Auto-generate textual insights from the jobs data."""
    insights = []

    if not district_data:
        return insights

    # Most active district for selected categories
    top_active = max(district_data, key=lambda r: r["active"])
    if top_active["active"] > 0:
        insights.append(
            f"{top_active['district']} has the most active postings "
            f"({top_active['active']}) in the selected categories."
        )

    # Highest removal rate (proxy for fill rate or posting churn)
    districts_with_activity = [r for r in district_data if r["active"] + r["removed"] > 0]
    if districts_with_activity:
        for r in districts_with_activity:
            total = r["active"] + r["removed"]
            r["_removal_pct"] = r["removed"] / total * 100 if total else 0
        top_removal = max(districts_with_activity, key=lambda r: r["_removal_pct"])
        if top_removal["removed"] > 2:
            insights.append(
                f"{top_removal['district']} has the highest posting removal rate — "
                f"{top_removal['removed']} postings removed ({top_removal['_removal_pct']:.0f}% "
                f"of total activity) in the last {days} days."
            )
        # Clean up temp key
        for r in districts_with_activity:
            r.pop("_removal_pct", None)

    # Lowest removal rate (jobs staying up longest)
    sticky_districts = [r for r in district_data if r["active"] > 3 and r["removed"] == 0]
    if sticky_districts:
        names = ", ".join(r["district"] for r in sticky_districts[:3])
        insights.append(
            f"{names} {'has' if len(sticky_districts) == 1 else 'have'} "
            f"not removed any postings in the last {days} days — "
            f"positions may be harder to fill or postings are left open longer."
        )

    # Most new postings (hiring ramp)
    top_new = max(district_data, key=lambda r: r["new_posted"])
    if top_new["new_posted"] > 0:
        insights.append(
            f"{top_new['district']} posted the most new roles "
            f"({top_new['new_posted']}) in the last {days} days."
        )

    # Per-category insights
    for c in categories:
        cl = c.lower()
        cat_active = [(r["district"], r["by_category"].get(cl, {}).get("active", 0)) for r in district_data]
        cat_active = [(d, n) for d, n in cat_active if n > 0]
        if cat_active:
            top = max(cat_active, key=lambda x: x[1])
            label = cl.replace("/", " / ").replace("_", " ").title()
            insights.append(
                f"{top[0]} leads in active {label} postings ({top[1]})."
            )

    return insights


def _custom_jobs_report_html(data: dict, body: dict) -> str:
    """Render the custom jobs JSON data as an HTML document for PDF."""
    now = datetime.now(_MTN).strftime("%B %d, %Y at %I:%M %p")
    categories = body.get("categories", [])
    days = data.get("days", 90)
    district_data = data.get("districts", [])

    cat_labels = {
        "elementary": "Elementary",
        "secondary": "Secondary",
        "sped/interventionist": "SPED / Interventionist",
        "school_admin": "School Admin",
        "senior_admin": "Senior Admin",
        "executive": "Executive",
        "instructional_coach": "Instructional Coach",
        "early_childhood": "Early Childhood",
        "student_support": "Student Support",
        "summer_school": "Summer School",
    }

    cats_display = ", ".join(cat_labels.get(c.lower(), c) for c in categories)

    # Cover
    html = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><style>{_REPORT_CSS}
    .removal-high {{ color: #c53030; font-weight: 600; }}
    .removal-low {{ color: #2d8a4e; }}
    </style></head><body>
    <div class="page cover">
        <h1>Hiring Pattern Analysis</h1>
        <p style="margin-top:20px;font-size:16px;">{cats_display}</p>
        <p style="margin-top:10px;font-size:14px;">{len(district_data)} Districts | {days}-Day Window</p>
        <p style="margin-top:60px;font-size:14px;opacity:0.9;">Generated {now}</p>
    </div>"""

    # Insights page
    insights = data.get("insights", [])
    if insights:
        html += """<div class="page"><h1>Key Findings</h1><ul>"""
        for ins in insights:
            html += f"<li style='margin-bottom:8px;'>{ins}</li>"
        html += "</ul></div>"

    # Category totals
    cat_totals = data.get("category_totals", [])
    if cat_totals:
        html += """<div class="page"><h1>Category Overview</h1>
        <table><thead><tr><th>Category</th><th>Active</th><th>New Posted</th><th>Removed</th><th>Net</th></tr></thead><tbody>"""
        for ct in cat_totals:
            label = cat_labels.get(ct["category"], ct["category"])
            net = ct["new_posted"] - ct["removed"]
            net_str = f"+{net}" if net > 0 else str(net)
            html += f"<tr><td>{label}</td><td>{_fmt(ct['active'])}</td><td>{_fmt(ct['new_posted'])}</td><td>{_fmt(ct['removed'])}</td><td>{net_str}</td></tr>"
        html += "</tbody></table></div>"

    # District breakdown
    if district_data:
        html += f"""<div class="page"><h1>District Breakdown ({days} Days)</h1>
        <table><thead><tr><th>District</th><th>Active</th><th>New</th><th>Removed</th><th>Avg Days Open</th></tr></thead><tbody>"""
        for r in sorted(district_data, key=lambda x: x["removed"], reverse=True):
            # Compute weighted avg duration across selected categories
            durations = [r["by_category"].get(c.lower(), {}).get("avg_days", 0) for c in categories]
            durations = [d for d in durations if d > 0]
            avg_dur = sum(durations) / len(durations) if durations else 0
            html += f"<tr><td>{r['district']}</td><td>{_fmt(r['active'])}</td><td>{_fmt(r['new_posted'])}</td><td>{_fmt(r['removed'])}</td><td>{avg_dur:.0f}</td></tr>"
        html += "</tbody></table></div>"

        # Per-category detail tables
        for c in categories:
            cl = c.lower()
            label = cat_labels.get(cl, cl)
            rows_with_data = [(r["district"], r["by_category"].get(cl, {})) for r in district_data]
            rows_with_data = [(d, cd) for d, cd in rows_with_data if cd.get("active", 0) + cd.get("removed", 0) + cd.get("new_posted", 0) > 0]
            if rows_with_data:
                html += f"""<div class="page"><h1>{label} — By District</h1>
                <table><thead><tr><th>District</th><th>Active</th><th>New</th><th>Removed</th><th>Avg Days</th><th>Median Days</th></tr></thead><tbody>"""
                for d, cd in sorted(rows_with_data, key=lambda x: x[1].get("removed", 0), reverse=True):
                    html += f"<tr><td>{d}</td><td>{cd.get('active', 0)}</td><td>{cd.get('new_posted', 0)}</td><td>{cd.get('removed', 0)}</td><td>{cd.get('avg_days', 0):.0f}</td><td>{cd.get('median_days', 0):.0f}</td></tr>"
                html += "</tbody></table></div>"

    html += f"""<div class="page"><div class="footer">OneBoard K12 Hiring Pattern Analysis | Generated {now}</div></div>
    </body></html>"""
    return html
