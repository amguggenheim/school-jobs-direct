"""State of Metro report generation."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from web.auth import require_admin

logger = logging.getLogger("school_jobs_direct")
router = APIRouter()


def _get_app():
    """Late import to avoid circular dependency."""
    import web.app as _app
    return _app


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
