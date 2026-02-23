#!/usr/bin/env python3
"""
Colorado Districts Audit Script

Scrapes all active Colorado districts, generates an HTML report,
and opens it in the browser.

Usage:
  python scripts/colorado_audit.py
"""

import sys, webbrowser, tempfile
from collections import defaultdict
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from scrapers.registry import get_scraper
from scrapers.base import _random_ua
from utils.config_loader import load_job_titles, load_yaml
from utils.text_match import get_exclusion_reason, matches_any_title


def _clean_title(title: str) -> str:
    return (
        title.replace("&nbsp;", " ").replace("&amp;", "&")
        .replace("&lt;", "<").replace("&gt;", ">")
        .replace("&quot;", '"').replace("&#39;", "'").strip()
    )


def _html_report(results, totals, skipped_browser, generated_at):
    ok = [r for r in results if not r["error"] and r["total"] > 0]
    zero = [r for r in results if not r["error"] and r["total"] == 0]
    errors = [r for r in results if r["error"]]

    by_region = defaultdict(lambda: {"districts": 0, "total": 0, "included": 0})
    for r in results:
        by_region[r["region"]]["districts"] += 1
        by_region[r["region"]]["total"] += r["total"]
        by_region[r["region"]]["included"] += r["included_jobs"].__len__() if isinstance(r.get("included_jobs"), list) else r.get("included", 0)

    inc_pct = 100 * totals["included"] / max(totals["total"], 1)

    html = f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<title>Colorado Districts Audit — {generated_at}</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; line-height:1.5; color:#1a202c; max-width:1100px; margin:0 auto; padding:24px; background:#f7fafc; }}
  h1 {{ color:#2b6cb0; border-bottom:3px solid #4299e1; padding-bottom:10px; margin-bottom:6px; }}
  .meta {{ color:#718096; font-size:13px; margin-bottom:24px; }}
  .summary-grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(160px,1fr)); gap:12px; margin-bottom:28px; }}
  .stat-card {{ background:#fff; border:1px solid #e2e8f0; border-radius:8px; padding:16px; text-align:center; }}
  .stat-card .num {{ font-size:28px; font-weight:700; }}
  .stat-card .label {{ font-size:12px; color:#718096; margin-top:4px; }}
  .num-green {{ color:#38a169; }} .num-red {{ color:#e53e3e; }} .num-blue {{ color:#3182ce; }} .num-gray {{ color:#718096; }}
  .region-table {{ width:100%; border-collapse:collapse; margin-bottom:28px; background:#fff; border:1px solid #e2e8f0; border-radius:8px; overflow:hidden; }}
  .region-table th {{ background:#edf2f7; text-align:left; padding:10px 14px; font-size:13px; color:#4a5568; }}
  .region-table td {{ padding:10px 14px; border-top:1px solid #e2e8f0; font-size:14px; }}
  .district-card {{ background:#fff; border:1px solid #e2e8f0; border-radius:8px; margin-bottom:16px; overflow:hidden; }}
  .district-header {{ display:flex; justify-content:space-between; align-items:center; padding:14px 18px; border-bottom:1px solid #e2e8f0; cursor:pointer; user-select:none; }}
  .district-header:hover {{ background:#f7fafc; }}
  .district-name {{ font-size:16px; font-weight:600; color:#2c5282; }}
  .district-badges {{ display:flex; gap:8px; align-items:center; font-size:13px; }}
  .badge {{ padding:2px 10px; border-radius:12px; font-weight:500; }}
  .badge-scraper {{ background:#ebf8ff; color:#2b6cb0; }}
  .badge-region {{ background:#faf5ff; color:#6b46c1; }}
  .badge-ok {{ background:#f0fff4; color:#276749; }}
  .badge-warn {{ background:#fffaf0; color:#c05621; }}
  .badge-err {{ background:#fff5f5; color:#c53030; }}
  .district-body {{ padding:16px 18px; display:none; }}
  .district-body.open {{ display:block; }}
  .section-title {{ font-size:13px; font-weight:600; margin:14px 0 8px; padding-bottom:4px; border-bottom:1px solid #e2e8f0; }}
  .section-title.green {{ color:#276749; }} .section-title.red {{ color:#c53030; }}
  .jobs-grid {{ display:grid; grid-template-columns:repeat(auto-fill,minmax(260px,1fr)); gap:6px; }}
  .job {{ padding:8px 10px; border-radius:5px; font-size:13px; }}
  .job-inc {{ background:#f0fff4; border-left:3px solid #48bb78; }}
  .job-exc {{ background:#fff5f5; border-left:3px solid #fc8181; }}
  .job-title {{ font-weight:500; color:#2d3748; }}
  .job-meta {{ color:#718096; font-size:12px; margin-top:2px; }}
  .cat-label {{ display:inline-block; font-size:11px; background:#e6fffa; color:#047857; padding:1px 6px; border-radius:8px; margin-left:4px; }}
  .exc-label {{ display:inline-block; font-size:11px; background:#fff5f5; color:#c53030; padding:1px 6px; border-radius:8px; margin-left:4px; }}
  .error-box {{ background:#fff5f5; border-left:4px solid #fc8181; padding:12px; border-radius:4px; color:#c53030; font-size:14px; }}
  .flag-zero {{ color:#dd6b20; font-weight:600; }}
  details summary {{ cursor:pointer; font-size:12px; color:#718096; margin-top:6px; }}
</style>
</head>
<body>
<h1>Colorado Districts — Audit Report</h1>
<div class="meta">Generated {generated_at} &nbsp;·&nbsp; {len(results)} districts scraped &nbsp;·&nbsp; Jefferson County skipped (browser/Playwright)</div>

<div class="summary-grid">
  <div class="stat-card"><div class="num num-blue">{len(results)}</div><div class="label">Districts Scraped</div></div>
  <div class="stat-card"><div class="num num-green">{len(ok)}</div><div class="label">Returning Jobs</div></div>
  <div class="stat-card"><div class="num num-gray">{len(zero)}</div><div class="label">Zero Jobs</div></div>
  <div class="stat-card"><div class="num num-red">{len(errors)}</div><div class="label">Errors</div></div>
  <div class="stat-card"><div class="num num-blue">{totals['total']}</div><div class="label">Total Jobs Found</div></div>
  <div class="stat-card"><div class="num num-green">{totals['included']}</div><div class="label">Included ({inc_pct:.0f}%)</div></div>
  <div class="stat-card"><div class="num num-red">{totals['excluded']}</div><div class="label">Excluded</div></div>
</div>

<h2 style="color:#2d3748;font-size:16px;margin-bottom:10px;">By Region</h2>
<table class="region-table">
<thead><tr><th>Region</th><th>Districts</th><th>Total Jobs</th><th>Included</th><th>Excl %</th></tr></thead>
<tbody>
"""
    for reg in sorted(by_region):
        d = by_region[reg]
        excl = d["total"] - d["included"]
        excl_pct = 100 * excl / max(d["total"], 1)
        html += f'<tr><td>{reg}</td><td>{d["districts"]}</td><td>{d["total"]}</td><td style="color:#276749">{d["included"]}</td><td style="color:#c53030">{excl_pct:.0f}%</td></tr>\n'
    html += "</tbody></table>\n"

    html += '<h2 style="color:#2d3748;font-size:16px;margin:20px 0 10px;">District Breakdown <span style="font-size:12px;color:#718096;font-weight:normal;">(click to expand)</span></h2>\n'

    for r in sorted(results, key=lambda x: x["region"] + x["name"]):
        name = r["name"]
        scraper = r["scraper"]
        region = r["region"]
        total = r["total"]
        included_jobs = r.get("included_jobs", [])
        excluded_jobs = r.get("excluded_jobs", [])
        error = r.get("error")

        if error:
            status_badge = f'<span class="badge badge-err">✗ error</span>'
        elif total == 0:
            status_badge = f'<span class="badge badge-warn">⚠ 0 jobs</span>'
        else:
            status_badge = f'<span class="badge badge-ok">✓ {total} jobs</span>'

        html += f"""<div class="district-card">
<div class="district-header" onclick="this.nextElementSibling.classList.toggle('open')">
  <div class="district-name">{name}</div>
  <div class="district-badges">
    <span class="badge badge-region">{region}</span>
    <span class="badge badge-scraper">{scraper}</span>
    {status_badge}
    <span style="color:#48bb78;font-size:13px">{len(included_jobs)} in</span>
    <span style="color:#e53e3e;font-size:13px">{len(excluded_jobs)} out</span>
    <span style="color:#a0aec0;font-size:18px">›</span>
  </div>
</div>
<div class="district-body">
"""
        if error:
            html += f'<div class="error-box">Error: {error}</div>\n'
        else:
            if not included_jobs and not excluded_jobs:
                html += '<p class="flag-zero">⚠ No jobs returned — verify the scraper URL is correct.</p>\n'

            if included_jobs:
                by_cat = defaultdict(list)
                for job in included_jobs:
                    by_cat[job["category"]].append(job)
                html += f'<div class="section-title green">✓ Included Jobs ({len(included_jobs)})</div>\n'
                for cat in sorted(by_cat):
                    html += f'<details><summary>{cat.replace("_"," ").title()} — {len(by_cat[cat])} jobs</summary><div class="jobs-grid" style="margin-top:6px">\n'
                    for job in by_cat[cat]:
                        html += f'<div class="job job-inc"><div class="job-title">{job["title"]}<span class="cat-label">{cat}</span></div><div class="job-meta">{job["location"]}</div></div>\n'
                    html += '</div></details>\n'

            if excluded_jobs:
                by_reason = defaultdict(list)
                for job in excluded_jobs:
                    by_reason[job["reason"]].append(job)
                html += f'<div class="section-title red" style="margin-top:14px">✗ Excluded Jobs ({len(excluded_jobs)})</div>\n'
                for reason in sorted(by_reason):
                    html += f'<details><summary>{reason} — {len(by_reason[reason])} jobs</summary><div class="jobs-grid" style="margin-top:6px">\n'
                    for job in by_reason[reason]:
                        html += f'<div class="job job-exc"><div class="job-title">{job["title"]}<span class="exc-label">{reason}</span></div><div class="job-meta">{job["location"]}</div></div>\n'
                    html += '</div></details>\n'

        html += '</div></div>\n'

    html += '<hr style="margin:40px 0;border:none;border-top:2px solid #e2e8f0">'
    html += '<p style="color:#a0aec0;font-size:12px">OneBoard Colorado Audit</p>'
    html += '</body></html>'
    return html


def main():
    config_dir = Path(__file__).parent.parent / "config"
    registry = load_yaml(str(config_dir / "district_registry.yaml"))
    title_patterns = load_job_titles(str(config_dir / "job_titles.txt"))

    scraping_settings = {
        "request_delay_seconds": 1,
        "request_timeout_seconds": 30,
        "user_agent": _random_ua(),
        "max_retries": 2,
    }

    colorado, skipped_browser = [], []
    for name, dist in registry.get("districts", {}).items():
        if ", CO" not in dist.get("city_state", ""):
            continue
        if dist.get("active") is False:
            continue
        if dist.get("scraper") == "browser":
            skipped_browser.append(name)
            continue
        d = dict(dist)
        d["name"] = name
        colorado.append(d)

    print(f"Scraping {len(colorado)} active Colorado districts...")
    if skipped_browser:
        print(f"Skipped (browser): {', '.join(skipped_browser)}")
    print()

    results = []
    totals = {"total": 0, "included": 0, "excluded": 0}

    for dist in sorted(colorado, key=lambda d: d["name"]):
        name = dist["name"]
        scraper_type = dist.get("scraper", "unknown")
        url = dist["url"]
        region = dist.get("region", "")

        print(f"  {name}...", end=" ", flush=True)
        try:
            scraper = get_scraper({"name": name, "url": url, "scraper": scraper_type}, scraping_settings)
            raw = scraper.fetch_listings()

            included_jobs, excluded_jobs = [], []
            for job in raw:
                job.title = _clean_title(job.title)
                reason = get_exclusion_reason(job.title, title_patterns, job.location or "")
                if reason:
                    excluded_jobs.append({"title": job.title, "location": job.location or "", "reason": reason})
                else:
                    cat = matches_any_title(job.title, title_patterns, job.location or "") or "other"
                    included_jobs.append({"title": job.title, "location": job.location or "", "category": cat})

            print(f"✓ {len(raw)} total ({len(included_jobs)} in, {len(excluded_jobs)} out)")
            totals["total"] += len(raw)
            totals["included"] += len(included_jobs)
            totals["excluded"] += len(excluded_jobs)

            results.append({
                "name": name, "scraper": scraper_type, "region": region,
                "total": len(raw), "included": len(included_jobs), "excluded": len(excluded_jobs),
                "included_jobs": included_jobs, "excluded_jobs": excluded_jobs, "error": None,
            })

        except Exception as exc:
            print(f"✗ ERROR: {exc}")
            results.append({
                "name": name, "scraper": scraper_type, "region": region,
                "total": 0, "included": 0, "excluded": 0,
                "included_jobs": [], "excluded_jobs": [], "error": str(exc),
            })

    generated_at = datetime.now().strftime("%B %d, %Y at %I:%M %p")
    html = _html_report(results, totals, skipped_browser, generated_at)

    out = Path(__file__).parent.parent / "data" / "colorado_audit_report.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")

    print(f"\nReport saved to {out}")
    webbrowser.open(out.as_uri())
    return 0


if __name__ == "__main__":
    sys.exit(main())
