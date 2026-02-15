#!/usr/bin/env python3
"""
Boston Metro Audit Script

Scrapes all Boston Metro districts and generates an audit report showing:
- Total jobs found per district
- Jobs that will be included (with categories)
- Jobs that will be excluded (with exclusion reasons)
- Summary statistics

This runs without upserting to the database.
"""

import os
import sys
from pathlib import Path
from collections import defaultdict

# Add parent directory to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from scrapers.registry import get_scraper
from scrapers.base import BaseScraper, _random_ua
from utils.config_loader import load_job_titles, load_yaml
from utils.text_match import matches_any_title, get_exclusion_reason
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

def _clean_title(title: str) -> str:
    """Remove JavaScript artifacts from job titles."""
    return (
        title.replace("&nbsp;", " ")
        .replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", '"')
        .replace("&#39;", "'")
        .strip()
    )

def main():
    """Run the audit."""
    print("=" * 80)
    print("BOSTON METRO DISTRICTS - AUDIT REPORT")
    print("=" * 80)
    print()

    # Load configuration
    config_dir = Path(__file__).parent.parent / "config"
    registry_path = config_dir / "district_registry.yaml"

    registry = load_yaml(str(registry_path))
    boston_districts = [
        dist for name, dist in registry.get("districts", {}).items()
        if dist.get("region") == "Boston Metro" and dist.get("active", True)
    ]

    if not boston_districts:
        print("ERROR: No Boston Metro districts found in registry")
        sys.exit(1)

    # Add district names
    for name, dist in registry.get("districts", {}).items():
        if dist.get("region") == "Boston Metro" and dist.get("active", True):
            dist["name"] = name
            boston_districts.append(dist)

    # Remove duplicates
    boston_districts = list({d["name"]: d for d in boston_districts}.values())

    print(f"Found {len(boston_districts)} Boston Metro districts to audit:")
    for dist in boston_districts:
        print(f"  - {dist['name']} ({dist.get('scraper', 'unknown')})")
    print()

    # Load job title patterns
    title_patterns = load_job_titles(str(config_dir / "job_titles.txt"))

    # Default scraping settings
    scraping_settings = {
        "request_delay_seconds": 2,
        "request_timeout_seconds": 30,
        "user_agent": _random_ua(),
        "max_retries": 2,
    }

    # Initialize Playwright for browser-based scrapers
    _pw_context = None
    try:
        from playwright.sync_api import sync_playwright
        _pw_context = sync_playwright().start()
        BaseScraper._shared_browser = _pw_context.chromium.launch(headless=True)
        print("✓ Playwright browser launched for browser-based scrapers")
        print()
    except Exception as exc:
        print(f"ℹ Playwright not available (browser scrapers will self-manage): {exc}")
        print()

    # Collect audit data
    district_results = []
    total_jobs = 0
    total_included = 0
    total_excluded = 0

    for dist in boston_districts:
        name = dist["name"]
        scraper_type = dist.get("scraper", "generic_html")
        url = dist["url"]

        print(f"Scraping {name}...")
        print(f"  URL: {url}")
        print(f"  Scraper: {scraper_type}")

        district_config = {
            "name": name,
            "url": url,
            "scraper": scraper_type,
        }

        try:
            scraper = get_scraper(district_config, scraping_settings)
            raw_listings = scraper.fetch_listings()

            print(f"  ✓ Found {len(raw_listings)} total jobs")

            included_jobs = []
            excluded_jobs = []

            for listing in raw_listings:
                # Clean title
                listing.title = _clean_title(listing.title)

                # Check exclusions
                reason = get_exclusion_reason(listing.title, title_patterns, listing.location or "")
                if reason:
                    excluded_jobs.append({
                        "title": listing.title,
                        "location": listing.location or "",
                        "reason": reason,
                        "url": listing.url
                    })
                else:
                    # Categorize
                    category = matches_any_title(listing.title, title_patterns, listing.location or "")
                    included_jobs.append({
                        "title": listing.title,
                        "location": listing.location or "",
                        "category": category or "other",
                        "url": listing.url
                    })

            print(f"    → {len(included_jobs)} included, {len(excluded_jobs)} excluded")
            print()

            total_jobs += len(raw_listings)
            total_included += len(included_jobs)
            total_excluded += len(excluded_jobs)

            district_results.append({
                "name": name,
                "url": url,
                "scraper": scraper_type,
                "total": len(raw_listings),
                "included": included_jobs,
                "excluded": excluded_jobs,
            })

        except Exception as exc:
            print(f"  ✗ Error scraping {name}: {exc}")
            print()
            district_results.append({
                "name": name,
                "url": url,
                "scraper": scraper_type,
                "error": str(exc),
            })

    # Close Playwright
    if _pw_context:
        try:
            BaseScraper._shared_browser.close()
            _pw_context.stop()
        except Exception:
            pass

    # Generate summary
    print("=" * 80)
    print("SUMMARY")
    print("=" * 80)
    print(f"Total districts scraped: {len(boston_districts)}")
    print(f"Total jobs found: {total_jobs}")
    print(f"Jobs to be included: {total_included} ({100 * total_included / max(total_jobs, 1):.1f}%)")
    print(f"Jobs to be excluded: {total_excluded} ({100 * total_excluded / max(total_jobs, 1):.1f}%)")
    print()

    # Generate email report
    email_html = _generate_email_report(district_results, total_jobs, total_included, total_excluded)

    # Send email
    gmail_address = os.environ.get("GMAIL_ADDRESS")
    gmail_password = os.environ.get("GMAIL_APP_PASSWORD")
    admin_email = os.environ.get("ADMIN_EMAIL", gmail_address)

    if not gmail_address or not gmail_password:
        print("✗ Gmail credentials not configured")
        print("Email HTML saved to boston_audit_report.html")
        with open("boston_audit_report.html", "w") as f:
            f.write(email_html)
        return

    print(f"Sending audit report to {admin_email}...")

    try:
        msg = MIMEMultipart("alternative")
        msg["From"] = gmail_address
        msg["To"] = admin_email
        msg["Subject"] = "Boston Metro Districts - Audit Report"
        msg.attach(MIMEText(email_html, "html"))

        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(gmail_address, gmail_password)
            server.sendmail(gmail_address, admin_email, msg.as_string())

        print("✓ Audit report sent!")
    except Exception as exc:
        print(f"✗ Failed to send email: {exc}")
        print()
        print("Email HTML saved to boston_audit_report.html")
        with open("boston_audit_report.html", "w") as f:
            f.write(email_html)

def _generate_email_report(district_results, total_jobs, total_included, total_excluded):
    """Generate HTML email report."""

    html = """
    <html>
    <head>
        <style>
            body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif; line-height: 1.6; color: #333; max-width: 1000px; margin: 0 auto; padding: 20px; }
            h1 { color: #1e3a5f; border-bottom: 3px solid #4299e1; padding-bottom: 10px; }
            h2 { color: #2c5282; margin-top: 30px; border-bottom: 2px solid #e2e8f0; padding-bottom: 8px; }
            h3 { color: #2d3748; margin-top: 20px; }
            .summary { background: #f7fafc; border-left: 4px solid #4299e1; padding: 16px; margin: 20px 0; border-radius: 4px; }
            .summary-stat { font-size: 18px; font-weight: 600; margin: 8px 0; }
            .district { background: #fff; border: 1px solid #e2e8f0; border-radius: 8px; padding: 20px; margin: 20px 0; }
            .district-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px; }
            .district-name { font-size: 20px; font-weight: 600; color: #2c5282; }
            .district-stats { text-align: right; }
            .stat { font-size: 14px; color: #666; }
            .jobs-list { margin-top: 16px; }
            .job { padding: 12px; margin: 8px 0; border-radius: 4px; background: #f9fafb; }
            .job-included { border-left: 3px solid #48bb78; }
            .job-excluded { border-left: 3px solid #f56565; }
            .job-title { font-weight: 600; color: #2d3748; }
            .job-meta { font-size: 13px; color: #666; margin-top: 4px; }
            .category-badge { display: inline-block; padding: 2px 8px; border-radius: 12px; font-size: 12px; font-weight: 500; background: #e6fffa; color: #047857; margin-left: 8px; }
            .exclusion-badge { display: inline-block; padding: 2px 8px; border-radius: 12px; font-size: 12px; font-weight: 500; background: #fff5f5; color: #c53030; margin-left: 8px; }
            .error { background: #fff5f5; border-left: 4px solid #f56565; padding: 12px; border-radius: 4px; color: #c53030; }
            .section-toggle { cursor: pointer; user-select: none; }
            .section-toggle:hover { text-decoration: underline; }
        </style>
    </head>
    <body>
    """

    html += "<h1>🔍 Boston Metro Districts - Audit Report</h1>"

    # Summary
    html += "<div class='summary'>"
    html += f"<div class='summary-stat'>Total Districts: {len(district_results)}</div>"
    html += f"<div class='summary-stat'>Total Jobs Found: {total_jobs}</div>"
    html += f"<div class='summary-stat' style='color: #48bb78;'>✓ Included: {total_included} ({100 * total_included / max(total_jobs, 1):.1f}%)</div>"
    html += f"<div class='summary-stat' style='color: #f56565;'>✗ Excluded: {total_excluded} ({100 * total_excluded / max(total_jobs, 1):.1f}%)</div>"
    html += "</div>"

    html += "<p><strong>Review this report to ensure the job categorization and filtering looks correct before pushing Boston Metro live.</strong></p>"

    # District-by-district breakdown
    html += "<h2>District Breakdown</h2>"

    for result in district_results:
        name = result["name"]

        if "error" in result:
            html += f"<div class='district'>"
            html += f"<h3>{name}</h3>"
            html += f"<div class='error'>Error: {result['error']}</div>"
            html += "</div>"
            continue

        included = result.get("included", [])
        excluded = result.get("excluded", [])
        total = result.get("total", 0)

        html += f"<div class='district'>"
        html += f"<div class='district-header'>"
        html += f"<div class='district-name'>{name}</div>"
        html += f"<div class='district-stats'>"
        html += f"<div class='stat'>{total} total jobs</div>"
        html += f"<div class='stat' style='color: #48bb78;'>{len(included)} included</div>"
        html += f"<div class='stat' style='color: #f56565;'>{len(excluded)} excluded</div>"
        html += "</div>"
        html += "</div>"

        # Included jobs
        if included:
            html += f"<h4 style='color: #48bb78; margin-top: 20px;'>✓ Included Jobs ({len(included)})</h4>"
            html += "<div class='jobs-list'>"

            # Group by category
            by_category = defaultdict(list)
            for job in included:
                by_category[job["category"]].append(job)

            for category in sorted(by_category.keys()):
                jobs = by_category[category]
                html += f"<h5 style='margin-top: 16px; color: #4a5568;'>{category.replace('_', ' ').title()} ({len(jobs)} jobs)</h5>"
                for job in jobs[:10]:  # Show first 10 per category
                    html += f"<div class='job job-included'>"
                    html += f"<div class='job-title'>{job['title']}</div>"
                    html += f"<div class='job-meta'>{job['location']}</div>"
                    html += "</div>"
                if len(jobs) > 10:
                    html += f"<div style='font-size: 13px; color: #666; margin: 8px 0;'>...and {len(jobs) - 10} more {category} jobs</div>"

            html += "</div>"

        # Excluded jobs
        if excluded:
            html += f"<h4 style='color: #f56565; margin-top: 20px;'>✗ Excluded Jobs ({len(excluded)})</h4>"
            html += "<div class='jobs-list'>"

            # Group by exclusion reason
            by_reason = defaultdict(list)
            for job in excluded:
                by_reason[job["reason"]].append(job)

            for reason in sorted(by_reason.keys()):
                jobs = by_reason[reason]
                html += f"<h5 style='margin-top: 16px; color: #4a5568;'>Reason: '{reason}' ({len(jobs)} jobs)</h5>"
                for job in jobs[:5]:  # Show first 5 per reason
                    html += f"<div class='job job-excluded'>"
                    html += f"<div class='job-title'>{job['title']}</div>"
                    html += f"<div class='job-meta'>{job['location']}</div>"
                    html += "</div>"
                if len(jobs) > 5:
                    html += f"<div style='font-size: 13px; color: #666; margin: 8px 0;'>...and {len(jobs) - 5} more excluded for '{reason}'</div>"

            html += "</div>"

        html += "</div>"

    html += "<hr style='margin: 40px 0; border: none; border-top: 2px solid #e2e8f0;'>"
    html += "<p style='color: #666; font-size: 14px;'>Generated by OneBoard Boston Metro Audit Script</p>"
    html += "</body></html>"

    return html

if __name__ == "__main__":
    main()
