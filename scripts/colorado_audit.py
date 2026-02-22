#!/usr/bin/env python3
"""
Colorado Districts Audit Script

Scrapes all active Colorado districts and prints an audit report:
- Total / included / excluded job counts per district
- Error summary for any failed districts
- Skips browser-based scrapers (Playwright not required)

Usage:
  python scripts/colorado_audit.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from scrapers.registry import get_scraper
from scrapers.base import _random_ua
from utils.config_loader import load_job_titles, load_yaml
from utils.text_match import get_exclusion_reason, matches_any_title


def _clean_title(title: str) -> str:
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
    config_dir = Path(__file__).parent.parent / "config"
    registry = load_yaml(str(config_dir / "district_registry.yaml"))
    title_patterns = load_job_titles(str(config_dir / "job_titles.txt"))

    scraping_settings = {
        "request_delay_seconds": 1,
        "request_timeout_seconds": 30,
        "user_agent": _random_ua(),
        "max_retries": 2,
    }

    # Collect all active Colorado districts (skip browser-based — needs Playwright)
    colorado = []
    skipped_browser = []
    for name, dist in registry.get("districts", {}).items():
        if ", CO" not in dist.get("city_state", ""):
            continue
        if dist.get("active") is False:
            continue
        if dist.get("scraper") == "browser":
            skipped_browser.append(name)
            continue
        dist = dict(dist)
        dist["name"] = name
        colorado.append(dist)

    print("=" * 72)
    print("COLORADO DISTRICTS — AUDIT REPORT")
    print("=" * 72)
    print(f"Active districts to scrape: {len(colorado)}")
    if skipped_browser:
        print(f"Skipped (browser/Playwright): {', '.join(skipped_browser)}")
    print()

    results = []
    totals = {"total": 0, "included": 0, "excluded": 0, "errors": 0}

    for dist in sorted(colorado, key=lambda d: d["name"]):
        name = dist["name"]
        scraper_type = dist.get("scraper", "unknown")
        url = dist["url"]
        region = dist.get("region", "")

        print(f"  {name}  [{scraper_type}]  {region}")

        district_config = {"name": name, "url": url, "scraper": scraper_type}

        try:
            scraper = get_scraper(district_config, scraping_settings)
            raw = scraper.fetch_listings()

            included, excluded = [], []
            for job in raw:
                job.title = _clean_title(job.title)
                reason = get_exclusion_reason(job.title, title_patterns, job.location or "")
                if reason:
                    excluded.append(reason)
                else:
                    category = matches_any_title(job.title, title_patterns, job.location or "")
                    included.append(category or "other")

            tag = "✓" if raw else "⚠"
            print(f"    {tag} {len(raw)} total  →  {len(included)} included, {len(excluded)} excluded")

            totals["total"] += len(raw)
            totals["included"] += len(included)
            totals["excluded"] += len(excluded)

            results.append({
                "name": name,
                "scraper": scraper_type,
                "region": region,
                "total": len(raw),
                "included": len(included),
                "excluded": len(excluded),
                "error": None,
            })

        except Exception as exc:
            print(f"    ✗ ERROR: {exc}")
            totals["errors"] += 1
            results.append({
                "name": name,
                "scraper": scraper_type,
                "region": region,
                "total": 0,
                "included": 0,
                "excluded": 0,
                "error": str(exc),
            })

        print()

    # Summary
    ok = [r for r in results if not r["error"] and r["total"] > 0]
    zero = [r for r in results if not r["error"] and r["total"] == 0]
    errors = [r for r in results if r["error"]]

    print("=" * 72)
    print("SUMMARY")
    print("=" * 72)
    print(f"Districts scraped:  {len(results)}")
    print(f"  ✓ Returning jobs: {len(ok)}")
    if zero:
        print(f"  ⚠ Zero jobs (check): {len(zero)}")
        for r in zero:
            print(f"      - {r['name']}  [{r['scraper']}]")
    if errors:
        print(f"  ✗ Errors:         {len(errors)}")
        for r in errors:
            print(f"      - {r['name']}  [{r['scraper']}]: {r['error']}")
    print()
    print(f"Total jobs found:   {totals['total']}")
    inc_pct = 100 * totals["included"] / max(totals["total"], 1)
    print(f"  Included:         {totals['included']}  ({inc_pct:.1f}%)")
    print(f"  Excluded:         {totals['excluded']}")
    print()

    # Per-region breakdown
    from collections import defaultdict
    by_region: dict = defaultdict(lambda: {"districts": 0, "total": 0, "included": 0})
    for r in results:
        reg = r["region"]
        by_region[reg]["districts"] += 1
        by_region[reg]["total"] += r["total"]
        by_region[reg]["included"] += r["included"]
    print("By region:")
    for reg in sorted(by_region):
        d = by_region[reg]
        print(f"  {reg:<25}  {d['districts']} districts  {d['total']} jobs  ({d['included']} included)")

    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
