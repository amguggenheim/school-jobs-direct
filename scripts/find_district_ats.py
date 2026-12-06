#!/usr/bin/env python3
"""Identify a school district's applicant tracking system, and verify its board.

Why this exists
---------------
Finding a district's ATS by guessing URL slugs does not work. Illinois slugs
are wildly inconsistent -- Glenview CCSD 34 is ``d34``, Wilmette SD 39 is
``D39``, Deerfield SD 109 is ``DPS109Jobs``, and Sunset Ridge SD 29 is the
bare number ``1542``. No pattern generates that set, and a wrong guess returns
a *silent zero* rather than an error, which is the worst possible failure here.

Reading the district's own careers page is reliable, but plain HTTP is not
enough: most district sites (Finalsite, Blackboard, Edlio) render their
careers links client-side, so the raw HTML contains no ATS link at all. A
first pass over 21 districts using plain ``requests`` found 4. The misses were
not districts without an ATS -- they were districts whose pages needed
JavaScript.

So this renders each page in a real browser before looking for links, then
confirms the find by scraping the board with the production scraper. A
district is only reported as usable when a real posting count comes back.

Usage
-----
    python -m scripts.find_district_ats --district "Glenview CCSD 34" --domain glenview34.org
    python -m scripts.find_district_ats --input districts.json --out found.json

``--input`` takes ``[{"name": ..., "domain": ..., "notes": ...}, ...]``.
Results are appended to ``--out`` after *each* district, so a crash, a
timeout, or a killed background job never loses completed work.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# Each pattern requires the ATS's real application path, so a stray document
# link such as applitrack.com/pdfs/handbook.pdf cannot be mistaken for a job
# board. An earlier version matched on the bare hostname and reported
# "Wilmette -> applitrack slug=pdfs", which was nonsense.
ATS_LINK_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"applitrack\.com/([A-Za-z0-9_-]+)/onlineapp", re.I), "applitrack"),
    (re.compile(r"jobs\.redroverk12\.com/org/([A-Za-z0-9_-]+)", re.I), "redrover"),
    (re.compile(r"([A-Za-z0-9-]+)\.tedk12\.com/hire", re.I), "talented"),
    (re.compile(r"([a-z0-9-]+)\.schoolspring\.com", re.I), "schoolspring"),
    (re.compile(r"schoolspring\.com/jobs?\?.*?districtid=(\d+)", re.I), "schoolspring"),
    (re.compile(r"([a-z0-9-]+)\.wd\d+\.myworkdayjobs\.com", re.I), "workday"),
    (re.compile(r"([a-z0-9-]+)\.applicantpro\.com", re.I), "applicantpro"),
    (re.compile(r"recruiting\.paylocity\.com/[Rr]ecruiting/[Jj]obs/[Ll]ist/(\d+)", re.I), "paylocity"),
    (re.compile(r"workforcenow\.adp\.com/[^\"']*?cid=([a-f0-9-]+)", re.I), "adp"),
]

# Scrapers we actually have an adapter for. Anything else is a real finding
# worth reporting, not something to force into generic_html and hope.
SUPPORTED_SCRAPERS = {
    "applitrack", "redrover", "schoolspring", "workday",
    "oracle_hcm", "infor_paradox", "edjoin", "jazzhr",
}

# Where districts put their jobs page. Ordered most-specific first so we stop
# before falling back to the homepage.
CAREERS_PATHS = [
    "/employment",
    "/careers",
    "/departments/human-resources/career-opportunities",
    "/departments/human-resources/employment",
    "/departments/human-resources",
    "/district/human-resources",
    "/human-resources",
    "/about/employment",
    "/about-us/employment",
    "/jobs",
    "/hr",
    "/",
]

BOARD_URL_TEMPLATES = {
    "applitrack": "https://www.applitrack.com/{slug}/onlineapp/",
    "redrover": "https://jobs.redroverk12.com/org/{slug}",
}


def _render(page, url: str, settle_seconds: float) -> str:
    """Load a URL and return its rendered HTML, or "" if it would not load."""
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
    except Exception:
        return ""
    # Careers links are often injected after first paint. Settle briefly
    # rather than waiting for networkidle, which many district sites never
    # reach because of analytics beacons and chat widgets.
    try:
        page.wait_for_timeout(int(settle_seconds * 1000))
    except Exception:
        pass
    try:
        return page.content()
    except Exception:
        return ""


def _match_ats(html: str) -> tuple[str, str] | None:
    """Return (ats_name, slug) for the first ATS link in the rendered HTML."""
    for pattern, ats_name in ATS_LINK_PATTERNS:
        found = pattern.search(html)
        if found:
            return ats_name, found.group(1)
    return None


def discover(page, domain: str, settle_seconds: float) -> dict:
    """Find the ATS for one district by reading its rendered careers pages."""
    for path in CAREERS_PATHS:
        for host in (f"https://www.{domain}", f"https://{domain}"):
            html = _render(page, host + path, settle_seconds)
            if not html:
                continue
            matched = _match_ats(html)
            if matched:
                ats_name, slug = matched
                return {
                    "ats": ats_name,
                    "slug": slug,
                    "supported": ats_name in SUPPORTED_SCRAPERS,
                    "evidence_url": host + path,
                }
    return {"ats": "", "slug": "", "supported": False, "evidence_url": ""}


def verify_board(name: str, board_url: str, scraper_type: str) -> dict:
    """Scrape the board with the production scraper. Zero is not success."""
    import logging

    import yaml

    logging.getLogger().setLevel(logging.ERROR)
    from scrapers.registry import get_scraper

    scraper_config = yaml.safe_load(
        open(PROJECT_ROOT / "config" / "scraper_config.yaml")
    )["scraper"]
    settings = {
        "request_delay_seconds": scraper_config["request"]["delay_seconds"],
        "request_timeout_seconds": scraper_config["request"]["timeout_seconds"],
        "max_retries": scraper_config["request"]["max_retries"],
    }
    district = {
        "name": name,
        "region": "Chicago Suburbs",
        "city_state": "",
        "url": board_url,
        "scraper": scraper_type,
    }
    started = time.time()
    try:
        postings = get_scraper(district, settings).fetch_listings()
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:200],
                "job_count": 0, "seconds": round(time.time() - started, 1)}

    from jobsweep.filters import classify_role

    admin_titles = [
        posting.title for posting in postings
        if classify_role(getattr(posting, "title", ""))["keep"]
    ]
    return {
        "ok": True,
        "error": "",
        "job_count": len(postings),
        "seconds": round(time.time() - started, 1),
        "sample_titles": [p.title for p in postings[:3]],
        "admin_titles": admin_titles[:5],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--district", help="a single district's name")
    parser.add_argument("--domain", help="that district's website domain")
    parser.add_argument("--input", help="JSON file of {name, domain} objects")
    parser.add_argument("--out", default="district_ats_found.json",
                        help="where results are appended after each district")
    parser.add_argument("--settle", type=float, default=2.0,
                        help="seconds to let client-side scripts inject links")
    parser.add_argument("--no-verify", action="store_true",
                        help="find the ATS but skip scraping the board")
    args = parser.parse_args(argv)

    if args.input:
        targets = json.loads(Path(args.input).read_text())
    elif args.district and args.domain:
        targets = [{"name": args.district, "domain": args.domain}]
    else:
        parser.error("give --district with --domain, or --input")

    out_path = Path(args.out)
    try:
        results = json.loads(out_path.read_text())
    except Exception:
        results = []
    already_done = {entry.get("name") for entry in results}

    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(
            user_agent=("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/122.0.0.0 Safari/537.36")
        )
        page = context.new_page()
        try:
            for target in targets:
                name, domain = target["name"], target["domain"]
                if name in already_done:
                    print(f"skip {name} (already in {out_path})")
                    continue

                found = discover(page, domain, args.settle)
                record = {"name": name, "domain": domain, **found}

                if found["ats"] and found["supported"] and not args.no_verify:
                    template = BOARD_URL_TEMPLATES.get(found["ats"])
                    if template:
                        board_url = template.format(slug=found["slug"])
                        record["board_url"] = board_url
                        record["verification"] = verify_board(
                            name, board_url, found["ats"]
                        )

                results.append(record)
                # Written after every district: a killed job keeps its work.
                out_path.write_text(json.dumps(results, indent=1))

                verification = record.get("verification") or {}
                if verification.get("ok"):
                    admin = verification.get("admin_titles") or []
                    print(f"OK   {name[:30]:30} {found['ats']:12} slug={found['slug']:16} "
                          f"{verification['job_count']:4d} jobs"
                          + (f"  ADMIN: {admin[0][:30]}" if admin else ""))
                elif found["ats"]:
                    detail = verification.get("error") or ("unsupported ATS"
                                                           if not found["supported"] else "not verified")
                    print(f"ATS  {name[:30]:30} {found['ats']:12} slug={found['slug']:16} ({detail[:40]})")
                else:
                    print(f"miss {name[:30]:30} no ATS link found on its rendered careers pages")
        finally:
            try:
                context.close()
            except Exception:
                pass
            browser.close()

    usable = sum(1 for r in results if (r.get("verification") or {}).get("ok"))
    print(f"\n{usable} of {len(results)} districts have a verified, scrapeable board")
    print(f"results: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
