#!/usr/bin/env python3
"""
OneBoard Scrape Test — dry-run the scrapers for inactive districts.

Runs each district's scraper, counts jobs, prints sample titles.
Does NOT write anything to the database — purely a connectivity check.

Usage:
  python scripts/scrape_test.py                     # test all inactive districts
  python scripts/scrape_test.py --district "Poudre" # one district (partial match)
  python scripts/scrape_test.py --all               # test ALL districts (active + inactive)

Output is a summary table + an HTML report saved next to the script.
"""
from __future__ import annotations

import argparse
import html
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

import yaml

_H = html.escape

# New inactive CO districts added in Project Centennial batch
NEW_INACTIVE_DISTRICTS = {
    "Jefferson County Public Schools",
    "Poudre School District",
    "Academy District 20",
    "Colorado Springs District 11",
    "Falcon School District 49",
    "Mesa County Valley District 51",
    "Greeley-Evans District 6",
    "Pueblo City Schools D60",
    "Pueblo County District 70",
    "Thompson School District",
    "Harrison District 2",
    "Widefield District 3",
    "Weld County RE-4",
    "Fountain-Fort Carson District 8",
    "Lewis-Palmer District 38",
    "Eagle County Schools",
    "Montrose County RE-1J",
    "Roaring Fork School District",
    "Summit School District",
    "Durango School District 9-R",
    "Canon City Schools",
    "Weld County SD RE-5J",
    "Woodland Park District",
    "Delta County SD 50J",
    "Garfield School District Re-2",
}

SKIP_SCRAPERS = {"generic_html"}  # generic_html needs custom work; browser runs fine via Playwright in production


def load_registry() -> list[dict]:
    path = _PROJECT_ROOT / "config" / "district_registry.yaml"
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    districts = []
    for name, cfg in (data.get("districts") or {}).items():
        districts.append({
            "name": name,
            "url": cfg.get("url", ""),
            "scraper": cfg.get("scraper", "generic_html"),
            "active": cfg.get("active", True),
            "notes": cfg.get("notes", ""),
        })
    return districts


def _classify_titles(titles: list[str]) -> list[dict]:
    """Run each title through the live exclusion rules. Returns list of
    {"title": ..., "excluded": bool, "reason": str|None}."""
    try:
        from utils.config_loader import load_job_titles
        from utils.text_match import get_exclusion_reason
        config_dir = _PROJECT_ROOT / "config"
        title_categories = load_job_titles(str(config_dir / "job_titles.txt"))
        out = []
        for t in titles:
            reason = get_exclusion_reason(t, title_categories, "")
            out.append({"title": t, "excluded": reason is not None, "reason": reason})
        return out
    except Exception:
        # Fallback: can't load patterns, mark all as unknown
        return [{"title": t, "excluded": False, "reason": None} for t in titles]


def test_district(district: dict) -> dict:
    """Run scraper for one district, return result dict. No DB writes."""
    from scrapers.registry import get_scraper
    from scrapers.base import ScraperBlocked

    name = district["name"]
    scraper_type = district["scraper"]

    scraping_settings = {
        "request_delay_seconds": 1,
        "request_timeout_seconds": 30,
        "user_agent": None,  # will use random UA
        "max_retries": 1,
    }

    start = time.time()
    try:
        scraper = get_scraper(district, scraping_settings)
        listings = scraper.fetch_listings()
        elapsed = time.time() - start

        job_titles = [j.title for j in listings] if listings else []
        classified = _classify_titles(job_titles)
        return {
            "name": name,
            "scraper": scraper_type,
            "url": district["url"],
            "status": "ok",
            "job_count": len(listings),
            "sample_titles": job_titles,
            "classified_titles": classified,
            "elapsed": round(elapsed, 1),
            "error": None,
        }

    except ScraperBlocked as exc:
        return {
            "name": name,
            "scraper": scraper_type,
            "url": district["url"],
            "status": "blocked",
            "job_count": 0,
            "sample_titles": [],
            "elapsed": round(time.time() - start, 1),
            "error": str(exc),
        }
    except Exception as exc:
        return {
            "name": name,
            "scraper": scraper_type,
            "url": district["url"],
            "status": "error",
            "job_count": 0,
            "sample_titles": [],
            "elapsed": round(time.time() - start, 1),
            "error": str(exc),
        }


def build_html_report(results: list[dict], generated_at: str) -> str:
    rows = ""
    for r in results:
        status = r["status"]
        count = r["job_count"]

        if status == "skipped":
            status_html = '<span style="background:#f3f4f6;color:#6b7280;padding:2px 8px;border-radius:10px;font-size:11px;font-weight:600;">SKIP</span>'
            count_html = "—"
            detail_html = f'<span style="color:#9ca3af;font-size:12px;">{_H(r["error"] or "")}</span>'
        elif status == "ok":
            classified = r.get("classified_titles") or []
            n_included = sum(1 for c in classified if not c["excluded"])
            n_excluded = sum(1 for c in classified if c["excluded"])
            color = "#d1fae5" if count > 0 else "#fff7ed"
            text_color = "#065f46" if count > 0 else "#92400e"
            status_html = f'<span style="background:{color};color:{text_color};padding:2px 8px;border-radius:10px;font-size:11px;font-weight:600;">{"✓ OK" if count > 0 else "⚠ 0 JOBS"}</span>'
            if classified:
                count_html = (
                    f'<strong>{count}</strong>'
                    f'<div style="font-size:10px;color:#6b7280;margin-top:2px;">'
                    f'<span style="color:#065f46;">✓ {n_included}</span>'
                    f' / <span style="color:#991b1b;">✗ {n_excluded}</span>'
                    f'</div>'
                )
            else:
                count_html = f'<strong>{count}</strong>'
            if classified:
                items = ""
                for c in classified:
                    if c["excluded"]:
                        reason_tag = f' <span style="font-size:10px;background:#fee2e2;color:#991b1b;padding:1px 5px;border-radius:8px;margin-left:3px;">{_H(c["reason"] or "excluded")}</span>'
                        items += f'<div style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:#991b1b;text-decoration:line-through;">✗ {_H(c["title"])}{reason_tag}</div>'
                    else:
                        items += f'<div style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:#065f46;">✓ {_H(c["title"])}</div>'
                detail_html = f'<div style="max-height:180px;overflow-y:auto;padding-right:4px;line-height:1.6;">{items}</div>'
            else:
                detail_html = ""
        elif status == "blocked":
            status_html = '<span style="background:#fee2e2;color:#991b1b;padding:2px 8px;border-radius:10px;font-size:11px;font-weight:600;">BLOCKED</span>'
            count_html = "—"
            detail_html = f'<span style="color:#dc2626;font-size:12px;">{_H(r["error"] or "")}</span>'
        else:
            status_html = '<span style="background:#fef3c7;color:#92400e;padding:2px 8px;border-radius:10px;font-size:11px;font-weight:600;">ERROR</span>'
            count_html = "—"
            err = (r["error"] or "")[:120]
            detail_html = f'<span style="color:#b45309;font-size:12px;">{_H(err)}</span>'

        rows += f"""
        <tr>
          <td style="font-weight:600;color:#1f2937;">{_H(r["name"])}</td>
          <td><code style="font-size:11px;background:#f3f4f6;padding:1px 5px;border-radius:3px;">{_H(r["scraper"])}</code></td>
          <td style="text-align:center;">{status_html}</td>
          <td style="text-align:center;">{count_html}</td>
          <td style="font-size:12px;color:#4b5563;line-height:1.5;">{detail_html}</td>
          <td style="text-align:right;color:#9ca3af;font-size:12px;">{r["elapsed"]}s</td>
        </tr>"""

    ok = sum(1 for r in results if r["status"] == "ok" and r["job_count"] > 0)
    zero = sum(1 for r in results if r["status"] == "ok" and r["job_count"] == 0)
    errors = sum(1 for r in results if r["status"] in ("error", "blocked"))
    skipped = sum(1 for r in results if r["status"] == "skipped")
    total_jobs = sum(r["job_count"] for r in results)
    total_included = sum(
        sum(1 for c in (r.get("classified_titles") or []) if not c["excluded"])
        for r in results
    )
    total_excluded = sum(
        sum(1 for c in (r.get("classified_titles") or []) if c["excluded"])
        for r in results
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <title>Scrape Test — Inactive Districts</title>
  <style>
    *, *::before, *::after {{ box-sizing: border-box; }}
    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; background:#f9fafb; color:#1f2937; margin:0; padding:24px; }}
    .header {{ background:#1e3a5f; color:#fff; border-radius:10px; padding:22px 28px; margin-bottom:20px; }}
    .header h1 {{ margin:0 0 4px; font-size:20px; }}
    .header p {{ margin:0; font-size:13px; color:rgba(255,255,255,.7); }}
    .summary {{ display:flex; gap:14px; flex-wrap:wrap; background:#fff; border:1px solid #e5e7eb; border-radius:8px; padding:16px 20px; margin-bottom:20px; }}
    .stat {{ text-align:center; min-width:70px; }}
    .stat .n {{ font-size:26px; font-weight:700; }}
    .stat .l {{ font-size:11px; color:#6b7280; text-transform:uppercase; letter-spacing:.4px; }}
    table {{ width:100%; border-collapse:collapse; background:#fff; border:1px solid #e5e7eb; border-radius:8px; overflow:hidden; }}
    th {{ background:#f3f4f6; font-size:12px; font-weight:600; color:#374151; text-transform:uppercase; letter-spacing:.4px; padding:10px 14px; text-align:left; }}
    td {{ padding:10px 14px; border-top:1px solid #f3f4f6; vertical-align:top; }}
    tr:hover td {{ background:#fafafa; }}
    .note {{ margin-top:20px; font-size:12px; color:#9ca3af; text-align:center; }}
  </style>
</head>
<body>
  <div class="header">
    <h1>Scrape Test — Inactive Districts</h1>
    <p>Dry-run only — no data written to database &nbsp;·&nbsp; Generated: {_H(generated_at)}</p>
  </div>
  <div class="summary">
    <div class="stat"><div class="n" style="color:#065f46;">{ok}</div><div class="l">Working</div></div>
    <div class="stat"><div class="n" style="color:#92400e;">{zero}</div><div class="l">0 Jobs</div></div>
    <div class="stat"><div class="n" style="color:#991b1b;">{errors}</div><div class="l">Errors</div></div>
    <div class="stat"><div class="n" style="color:#6b7280;">{skipped}</div><div class="l">Skipped</div></div>
    <div class="stat"><div class="n" style="color:#1d4ed8;">{total_jobs}</div><div class="l">Total Found</div></div>
    <div class="stat" style="border-left:1px solid #e5e7eb;padding-left:14px;"><div class="n" style="color:#065f46;">{total_included}</div><div class="l">✓ Would Show</div></div>
    <div class="stat"><div class="n" style="color:#991b1b;">{total_excluded}</div><div class="l">✗ Excluded</div></div>
  </div>
  <table>
    <thead>
      <tr>
        <th>District</th>
        <th>Scraper</th>
        <th style="text-align:center;">Status</th>
        <th style="text-align:center;">Jobs</th>
        <th>Sample / Error</th>
        <th style="text-align:right;">Time</th>
      </tr>
    </thead>
    <tbody>{rows}</tbody>
  </table>
  <div class="note">
    <span style="color:#065f46;font-weight:600;">✓ green</span> = would appear on the site &nbsp;·&nbsp;
    <span style="color:#991b1b;font-weight:600;">✗ red strikethrough</span> = excluded by current job_titles.txt rules &nbsp;·&nbsp;
    SKIP = needs custom scraper &nbsp;·&nbsp; Re-run anytime — nothing is saved to DB
  </div>
</body>
</html>"""


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Dry-run scraper test for inactive districts — no DB writes",
    )
    parser.add_argument("--district", metavar="NAME",
        help="Partial district name (case-insensitive)")
    parser.add_argument("--all", dest="all_districts", action="store_true",
        help="Test ALL districts including currently active ones")
    parser.add_argument("--new-only", dest="new_only", action="store_true", default=True,
        help="Only test the new Project Centennial districts (default)")
    args = parser.parse_args()

    all_districts = load_registry()

    if args.all_districts:
        targets = all_districts
    else:
        # Default: only the new inactive CO districts
        targets = [d for d in all_districts if d["name"] in NEW_INACTIVE_DISTRICTS]

    if args.district:
        needle = args.district.lower()
        targets = [d for d in targets if needle in d["name"].lower()]
        if not targets:
            print(f"No district matching '{args.district}'")
            sys.exit(1)

    if not targets:
        print("No districts to test.")
        sys.exit(1)

    # Sort: testable scrapers first, skipped last
    targets.sort(key=lambda d: (d["scraper"] in SKIP_SCRAPERS, d["name"]))

    print(f"\nOneBoard Scrape Test — {len(targets)} district(s) — DRY RUN (no DB writes)")
    print(f"{'─'*60}")

    results = []
    for d in targets:
        scraper = d["scraper"]
        name = d["name"]

        if scraper in SKIP_SCRAPERS:
            reason = "Needs custom scraper (Internal/TalentEd)" if scraper == "generic_html" else "Browser scraper — run separately"
            print(f"  SKIP  {name}  [{scraper}]")
            results.append({
                "name": name, "scraper": scraper, "url": d["url"],
                "status": "skipped", "job_count": 0, "sample_titles": [],
                "elapsed": 0, "error": reason,
            })
            continue

        print(f"  Testing {name}  [{scraper}]...", end="", flush=True)
        result = test_district(d)
        results.append(result)

        if result["status"] == "ok":
            n = result["job_count"]
            print(f"  {n} jobs  ({result['elapsed']}s)")
        else:
            print(f"  {result['status'].upper()}  ({result['elapsed']}s)")
            if result["error"]:
                print(f"    → {result['error'][:100]}")

        time.sleep(0.5)  # brief pause between districts

    # Summary
    ok = sum(1 for r in results if r["status"] == "ok" and r["job_count"] > 0)
    zero = sum(1 for r in results if r["status"] == "ok" and r["job_count"] == 0)
    errors = sum(1 for r in results if r["status"] in ("error", "blocked"))
    skipped = sum(1 for r in results if r["status"] == "skipped")
    total_jobs = sum(r["job_count"] for r in results)
    total_included = sum(
        sum(1 for c in (r.get("classified_titles") or []) if not c["excluded"])
        for r in results
    )
    total_excluded = sum(
        sum(1 for c in (r.get("classified_titles") or []) if c["excluded"])
        for r in results
    )

    print(f"\n{'─'*60}")
    print(f"  ✓ Working: {ok}   ⚠ 0 jobs: {zero}   ✗ Errors: {errors}   — Skipped: {skipped}")
    print(f"  Total jobs found: {total_jobs}  (✓ {total_included} would show  /  ✗ {total_excluded} excluded)")
    print(f"{'─'*60}")

    # HTML report
    report_path = _PROJECT_ROOT / "data" / "scrape_test_report.html"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M")
    report_path.write_text(build_html_report(results, generated_at), encoding="utf-8")
    print(f"\n  Report → {report_path}")
    print(f"  Open:   file://{report_path}\n")


if __name__ == "__main__":
    main()
