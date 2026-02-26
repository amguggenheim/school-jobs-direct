"""Google/Tavily domain-restricted dorker for salary schedule PDFs.

Restricts web search to the district's own domain using Tavily's
include_domains parameter or Google CSE siteSearch. Finds salary
PDFs buried on the district's HR pages that general web search misses.

This is the "current but hidden" layer of the Archaeology Suite —
finds files that exist on the district site but aren't linked from
any public navigation menu.

Output matches hunt() result shape:
  {url, title, snippet, source="dorker", score, is_pdf}

Usage:
    python3 scripts/google_dorker.py
    python3 scripts/google_dorker.py --district "Denver Public Schools" --year 2024
    python3 scripts/google_dorker.py --dry-run
"""
from __future__ import annotations

import argparse
import csv
import logging
import os
import sys
import time
from pathlib import Path

import requests

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from web.services.cba_hunt import (
    _GENERIC_HEADERS, _TIMEOUT, _is_cba_related, _score, _is_pdf_url,
)

logger = logging.getLogger(__name__)

_DISTRICTS_CSV = _PROJECT_ROOT / "data" / "colorado_districts.csv"
_RATE_LIMIT_S  = 0.4


# ---------------------------------------------------------------------------
# LLM extra query generation
# ---------------------------------------------------------------------------

def _llm_extra_queries(district: str, year: str, doc_type: str) -> list[str]:
    """Generate 4 extra district-specific search queries using Gemini."""
    api_key = os.environ.get("GOOGLE_API_KEY", "")
    if not api_key:
        return []
    try:
        from google import genai
        from google.genai import types
        client = genai.Client(api_key=api_key)
        prompt = (
            f"Generate 4 search queries for {district}'s teacher salary schedule or CBA for {year}. "
            "Document may be called: salary schedule, salary grid, negotiated agreement, "
            "master agreement, professional agreement, compensation schedule, pay plan. "
            "Return ONLY 4 queries, one per line."
        )
        resp = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
            config=types.GenerateContentConfig(
                thinking_config=types.ThinkingConfig(thinking_budget=0)
            ),
        )
        lines = [l.strip() for l in (resp.text or "").splitlines() if l.strip()]
        return lines[:4]
    except Exception as exc:
        logger.debug("LLM extra queries error: %s", exc)
        return []


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _load_districts(csv_path: Path, only: str | None = None) -> list[dict]:
    with open(csv_path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if only:
        rows = [r for r in rows if r["district"].lower() == only.lower()]
    return rows


# ---------------------------------------------------------------------------
# Domain-restricted search
# ---------------------------------------------------------------------------

def _tavily_dork(district: str, domain: str, year: str,
                 api_key: str, extra_queries: list = ()) -> list[dict]:
    """Use Tavily include_domains to restrict search to the district's site."""
    year_start = year.split("-")[0] if "-" in year else year
    queries = [
        f"{district} salary schedule {year_start}",
        f"{district} salary grid teacher {year_start}",
        f"{district} teacher collective bargaining agreement {year_start}",
        f"{district} negotiated agreement certified staff {year_start}",
        f"{district} master agreement licensed staff {year_start}",
        f"{district} compensation schedule certified {year_start}",
    ]
    queries.extend(extra_queries)
    results: list[dict] = []
    seen: set[str] = set()
    for query in queries:
        try:
            resp = requests.post(
                "https://api.tavily.com/search",
                json={
                    "api_key": api_key,
                    "query": query,
                    "search_depth": "basic",
                    "max_results": 10,
                    "include_domains": [domain],
                },
                timeout=_TIMEOUT,
            )
            if resp.status_code != 200:
                logger.warning("Tavily dork %s: %s", resp.status_code, resp.text[:120])
                continue
            for item in (resp.json().get("results") or []):
                url = item.get("url", "").strip()
                if url and url not in seen:
                    seen.add(url)
                    results.append({
                        "url": url,
                        "title": item.get("title", ""),
                        "snippet": item.get("content", ""),
                        "source": "dorker",
                    })
        except Exception as exc:
            logger.warning("Tavily dork error: %s", exc)
        time.sleep(_RATE_LIMIT_S)
    return results


def _google_dork(district: str, domain: str, year: str,
                 api_key: str, cse_id: str, extra_queries: list = ()) -> list[dict]:
    """Use Google CSE siteSearch to restrict search to the district's domain."""
    year_start = year.split("-")[0] if "-" in year else year
    queries = [
        f"salary schedule {year_start} filetype:pdf",
        f'"salary grid" OR "salary matrix" teacher {year_start} filetype:pdf',
        f'"collective bargaining agreement" certified {year_start} filetype:pdf',
        f'"negotiated agreement" OR "master agreement" {year_start} filetype:pdf',
        f'"compensation schedule" OR "pay schedule" teacher {year_start} filetype:pdf',
    ]
    queries.extend(extra_queries)
    results: list[dict] = []
    seen: set[str] = set()
    session = requests.Session()
    session.headers.update(_GENERIC_HEADERS)
    for query in queries:
        try:
            resp = session.get(
                "https://www.googleapis.com/customsearch/v1",
                params={
                    "key": api_key,
                    "cx": cse_id,
                    "q": query,
                    "siteSearch": domain,
                    "siteSearchFilter": "i",
                    "num": 10,
                },
                timeout=_TIMEOUT,
            )
            if resp.status_code != 200:
                logger.warning("Google dork %s for %s: %s",
                               resp.status_code, domain, resp.text[:120])
                continue
            for item in (resp.json().get("items") or []):
                url = item.get("link", "").strip()
                if url and url not in seen:
                    seen.add(url)
                    results.append({
                        "url": url,
                        "title": item.get("title", ""),
                        "snippet": item.get("snippet", ""),
                        "source": "dorker",
                    })
        except Exception as exc:
            logger.warning("Google dork error: %s", exc)
        time.sleep(_RATE_LIMIT_S)
    return results


# ---------------------------------------------------------------------------
# Main function
# ---------------------------------------------------------------------------

def dork_district(
    district: str,
    domain: str,
    year: str,
    doc_type: str = "any",
) -> list[dict]:
    """
    Domain-restricted search for salary PDFs on a district's own website.

    Args:
        district:  Full district name, e.g. "Denver Public Schools"
        domain:    District's web domain, e.g. "dpsk12.org"
        year:      School year string, e.g. "2024" or "2024-2025"
        doc_type:  "cba" | "salary" | "any"

    Returns:
        List of result dicts: {url, title, snippet, source="dorker", score, is_pdf}
        Sorted by score descending. Returns [] if no API key is configured.
    """
    tavily_key = os.environ.get("TAVILY_API_KEY", "")
    google_key = (os.environ.get("GOOGLE_CSE_KEY", "")
                  or os.environ.get("GOOGLE_API_KEY", ""))
    google_cse = os.environ.get("GOOGLE_CSE_ID", "5395e20e0cee3445d")

    if not tavily_key and not google_key:
        logger.info("[%s] Dorker: no API key configured — skipping", district)
        return []

    logger.info("[%s] Dorking %s for %s…", district, domain, year)

    extra = _llm_extra_queries(district, year, doc_type)

    if tavily_key:
        raw = _tavily_dork(district, domain, year, tavily_key, extra_queries=extra)
    else:
        raw = _google_dork(district, domain, year, google_key, google_cse, extra_queries=extra)

    # Score and mark PDFs
    for r in raw:
        r["score"]  = _score(r["url"], r.get("title", ""),
                             r.get("snippet", ""), district, year, doc_type)
        r["is_pdf"] = _is_pdf_url(r["url"])

    raw.sort(key=lambda r: r["score"], reverse=True)
    logger.info("[%s] Dorker found %d candidates on %s", district, len(raw), domain)
    return raw


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    parser = argparse.ArgumentParser(description="Domain-restricted salary PDF dorker")
    parser.add_argument("--district", help="Only process this district (exact name)")
    parser.add_argument("--year", default="2024", help="Target year (default: 2024)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print candidates without downloading")
    args = parser.parse_args()

    districts = _load_districts(_DISTRICTS_CSV, only=args.district)
    if not districts:
        logger.error("No districts found. Check %s", _DISTRICTS_CSV)
        sys.exit(1)

    total = 0
    for row in districts:
        results = dork_district(row["district"], row["domain"], args.year)
        total += len(results)
        for r in results:
            status = "DRY RUN" if args.dry_run else f"score={r['score']}"
            print(f"  [{r['source']}] {r['title'][:60]}  {status}")
            print(f"    {r['url']}")

    print(f"\nDorker complete — {total} candidates across {len(districts)} districts")


if __name__ == "__main__":
    main()
