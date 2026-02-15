"""Build HTML email content from job listings."""

from __future__ import annotations

import os
from collections import defaultdict
from datetime import datetime

from storage.models import JobListing

BASE_URL = os.environ.get("BASE_URL", "https://oneboardk12.com")

# Display names for categories
CATEGORY_LABELS = {
    "executive": "Executive Leadership",
    "senior_admin": "Senior Administration",
    "school_admin": "School Administration",
    "district_admin": "District Administration",
    "instructional_coach": "Instructional Coach",
    "early_childhood": "Early Childhood",
    "sped/interventionist": "SPED/Interventionist",
    "elementary": "Elementary Teacher",
    "secondary": "Secondary Teacher",
    "student_support": "Student Support",
    "summer_school": "Summer School",
    "uncategorized": "Other Administrative Roles",
}

CATEGORY_ORDER = ["executive", "senior_admin", "instructional_coach", "early_childhood", "summer_school", "sped/interventionist", "elementary", "secondary", "school_admin", "district_admin", "student_support"]


def build_email_html(jobs: list[JobListing], errors: list[str] | None = None) -> str:
    """Build an HTML email body from a list of new job listings.

    Jobs are grouped by category, then by district within each category.
    """
    if not jobs:
        return _build_no_jobs_email()

    # Group by category -> district -> list of jobs
    grouped: dict[str, dict[str, list[JobListing]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for job in jobs:
        cat = job.category or "uncategorized"
        grouped[cat][job.district].append(job)

    html_parts = [_email_header(len(jobs))]

    # Render in category priority order
    for category in CATEGORY_ORDER:
        if category not in grouped:
            continue
        districts = grouped[category]
        label = CATEGORY_LABELS.get(category, category.replace("_", " ").title())
        html_parts.append(_render_category(label, districts))

    # Render any remaining categories not in the priority list
    for category, districts in grouped.items():
        if category not in CATEGORY_ORDER:
            label = CATEGORY_LABELS.get(category, category.replace("_", " ").title())
            html_parts.append(_render_category(label, districts))

    if errors:
        html_parts.append(_render_errors(errors))

    html_parts.append(_email_footer())

    return "\n".join(html_parts)


def build_email_subject(job_count: int, prefix: str = "[Job Alert]") -> str:
    """Build the email subject line."""
    date_str = datetime.now().strftime("%b %d, %Y")
    if job_count == 0:
        return f"{prefix} No new admin postings - {date_str}"
    s = "s" if job_count != 1 else ""
    return f"{prefix} {job_count} new admin posting{s} - {date_str}"


def _build_no_jobs_email() -> str:
    return f"""
    <html><body style="font-family: Arial, sans-serif; color: #333; max-width: 700px; margin: 0 auto;">
    <div style="text-align: center; padding: 20px 0 10px;">
        <img src="{BASE_URL}/static/logo.png" alt="OneBoard - K-12 Job Board" width="220" height="59" border="0" style="display: block; margin: 0 auto; max-width: 220px; height: auto;">
    </div>
    <h3 style="color: #2c5282; text-align: center; font-weight: 600; margin: 16px 0 8px;">No New Job Postings</h3>
    <p style="text-align: center; color: #666;">No new job postings were found in today's scan.</p>
    <p style="color: #999; font-size: 12px; text-align: center; margin-top: 20px;">
        {datetime.now().strftime("%B %d, %Y")}
    </p>
    </body></html>
    """


def _email_header(count: int) -> str:
    s = "s" if count != 1 else ""
    return f"""
    <html><body style="font-family: Arial, sans-serif; color: #333; max-width: 700px; margin: 0 auto;">
    <div style="text-align: center; padding: 20px 0 10px;">
        <img src="{BASE_URL}/static/logo.png" alt="OneBoard - K-12 Job Board" width="220" height="59" border="0" style="display: block; margin: 0 auto; max-width: 220px; height: auto;">
    </div>
    <h3 style="color: #2c5282; text-align: center; font-weight: 600; margin: 16px 0 8px;">{count} New Job Posting{s}</h3>
    <p style="color: #666; text-align: center; font-size: 14px; margin: 0 0 20px;">
        {datetime.now().strftime("%B %d, %Y")}
    </p>
    <hr style="border: 1px solid #e2e8f0;">
    """


def _render_category(label: str, districts: dict[str, list[JobListing]]) -> str:
    parts = [f'<h3 style="color: #2b6cb0; margin-top: 24px;">{label}</h3>']

    for district, jobs in sorted(districts.items()):
        parts.append(
            f'<h4 style="color: #4a5568; margin: 16px 0 8px 0;">{district}</h4>'
        )
        parts.append('<ul style="list-style: none; padding: 0; margin: 0;">')
        for job in sorted(jobs, key=lambda j: j.title):
            location_text = f" &mdash; {job.location}" if job.location else ""
            date_text = ""
            if job.posted_date:
                date_text = f' <span style="color: #999; font-size: 12px;">(Posted: {job.posted_date})</span>'
            if job.closing_date:
                date_text += f' <span style="color: #c53030; font-size: 12px;">(Closes: {job.closing_date})</span>'

            parts.append(f"""
            <li style="margin: 6px 0; padding: 8px 12px; background: #f7fafc; border-left: 3px solid #4299e1; border-radius: 2px;">
                <a href="{job.url}" style="color: #2b6cb0; text-decoration: none; font-weight: 500;">{job.title}</a>
                <span style="color: #718096; font-size: 13px;">{location_text}</span>
                {date_text}
            </li>
            """)
        parts.append("</ul>")

    return "\n".join(parts)


def _render_errors(errors: list[str]) -> str:
    parts = [
        '<hr style="border: 1px solid #e2e8f0; margin-top: 24px;">',
        '<h3 style="color: #c53030;">Scrape Errors</h3>',
        '<ul style="font-size: 13px; color: #718096;">',
    ]
    for error in errors:
        parts.append(f"<li>{error}</li>")
    parts.append("</ul>")
    return "\n".join(parts)


def _email_footer() -> str:
    return """
    <hr style="border: 1px solid #e2e8f0; margin-top: 24px;">
    <p style="color: #a0aec0; font-size: 11px; text-align: center;">
        OneBoard &bull;
        Edit config/job_titles.txt to change search terms &bull;
        Edit config/districts.txt to change districts
    </p>
    </body></html>
    """
