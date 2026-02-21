#!/usr/bin/env python3
"""
OneBoard CBA Hunter — find and download Collective Bargaining Agreements
and salary schedule PDFs from school district websites.

Three search phases (all optional, all independent):
  1. DuckDuckGo search  (searches by district NAME, not ATS URL)
  2. Website crawl      (crawls actual district website, not ATS job board)
  3. Wayback Machine    (Internet Archive CDX API — finds historical PDFs)

Note: The registry stores ATS job board URLs (Oracle, Workday, Applitrack, etc.).
The hunter detects these and finds the real district website via DDG before crawling.

Usage:
  python scripts/cba_hunter.py --include-inactive --output ~/Desktop/CBAs
  python scripts/cba_hunter.py --district "Cherry Creek" --output ~/Desktop/CBAs
  python scripts/cba_hunter.py --name "Poudre" --url https://www.psdschools.org --output ~/Desktop/CBAs
  python scripts/cba_hunter.py --no-search --output ~/Desktop/CBAs   # skip DDG (crawl + Wayback only)
  python scripts/cba_hunter.py --years-back 5 --output ~/Desktop/CBAs  # Wayback back 5 years

PDFs land in {output}/{district_slug}/ alongside a _manifest.txt.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sys
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any

import requests
from bs4 import BeautifulSoup
import yaml

# ── Path setup ────────────────────────────────────────────────────────────────
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("cba_hunter")

DATA_DIR = _PROJECT_ROOT / "data"
OUTPUT_DIR = DATA_DIR / "cbas"
REGISTRY_PATH = _PROJECT_ROOT / "config" / "district_registry.yaml"

# ── Config ────────────────────────────────────────────────────────────────────
CBA_KEYWORDS = [
    "collective bargaining",
    "negotiated agreement",
    "master agreement",
    "master contract",
    "salary schedule",
    "pay schedule",
    "compensation schedule",
    "teacher salary",
    "certified salary",
    "licensed salary",
    "classified salary",
    "wage schedule",
    "cba",
    "mou",
    "tentative agreement",
    "ratified agreement",
    "contract agreement",
    "employee agreement",
    "teacher contract",
    "certificated",
]

SEARCH_QUERIES = [
    '"{district}" collective bargaining agreement filetype:pdf',
    '"{district}" salary schedule filetype:pdf',
    '"{district}" teacher salary schedule filetype:pdf',
    '"{district}" negotiated agreement filetype:pdf',
    '"{district}" master agreement filetype:pdf',
    '"{district}" CBA filetype:pdf',
    '"{district}" certified salary schedule',
    '"{district}" compensation schedule filetype:pdf',
]

HR_PAGE_KEYWORDS = [
    "human resources", "hr", "salary", "compensation",
    "employment", "careers", "staff", "agreement",
    "bargaining", "contract", "negotiat", "employee",
    "benefits", "cba", "documents", "board", "policies",
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
}

REQUEST_DELAY = 1.5
DDG_DELAY = 3.0
WAYBACK_DELAY = 1.0

# ATS job board domains — registry URLs on these need real-website lookup before crawling
ATS_DOMAINS = {
    "oraclecloud.com",
    "myworkdayjobs.com",
    "applitrack.com",
    "generalasp.com",
    "schoolspring.com",
    "redroverk12.com",
    "tedk12.com",
    "erecruit.com",
    "phl.applitrack.com",
}

DDG_SEARCH_URL = "https://html.duckduckgo.com/html/"
DDG_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml",
    "Content-Type": "application/x-www-form-urlencoded",
}
MAX_DEPTH = 3
MAX_PAGES = 60
MAX_GOOGLE_RESULTS = 10
REQUEST_TIMEOUT = 20
WAYBACK_CDX_URL = "https://web.archive.org/cdx/search/cdx"


# ── Helpers ───────────────────────────────────────────────────────────────────

def slugify(name: str) -> str:
    slug = re.sub(r"[^\w\s-]", "", name.lower())
    return re.sub(r"[\s_]+", "_", slug).strip("_")


def is_cba_related(text: str) -> bool:
    t = text.lower()
    return any(kw in t for kw in CBA_KEYWORDS)


def is_pdf_url(url: str) -> bool:
    p = urllib.parse.urlparse(url.lower())
    return p.path.endswith(".pdf") or "pdf" in p.query.lower()


def is_ats_url(url: str) -> bool:
    """Return True if the URL is an ATS job board (not the district's own site)."""
    if not url:
        return True
    domain = urllib.parse.urlparse(url).netloc.lower()
    return any(ats in domain for ats in ATS_DOMAINS)


def normalize_url(base: str, href: str) -> str | None:
    try:
        resolved = urllib.parse.urljoin(base, href)
        if resolved.startswith(("http://", "https://")):
            return resolved.split("#")[0]
    except Exception:
        pass
    return None


def safe_filename(url: str, slug: str, prefix: str = "") -> str:
    path = urllib.parse.unquote(urllib.parse.urlparse(url).path)
    name = os.path.basename(path)
    if not name or not name.lower().endswith(".pdf"):
        name = f"{slug}_{hashlib.md5(url.encode()).hexdigest()[:10]}.pdf"
    name = re.sub(r"_+", "_", re.sub(r"[^\w\s\-.]", "_", name))
    if prefix:
        name = f"{prefix}_{name}"
    return name


def file_hash(path: Path) -> str:
    with open(path, "rb") as f:
        return hashlib.md5(f.read()).hexdigest()


def download_pdf(url: str, dest: Path, session: requests.Session) -> bool:
    try:
        r = session.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT, stream=True)
        r.raise_for_status()
        ct = r.headers.get("Content-Type", "").lower()
        if "pdf" not in ct and not url.lower().endswith(".pdf"):
            return False
        with open(dest, "wb") as f:
            for chunk in r.iter_content(8192):
                f.write(chunk)
        with open(dest, "rb") as f:
            if f.read(5) != b"%PDF-":
                dest.unlink(missing_ok=True)
                return False
        return True
    except Exception:
        dest.unlink(missing_ok=True)
        return False


# ── Phase 1: DuckDuckGo search ────────────────────────────────────────────────

def search_duckduckgo(
    query: str,
    session: requests.Session,
    max_results: int = 10,
    verbose: bool = False,
) -> list[str]:
    """Search DuckDuckGo HTML endpoint. Returns list of result URLs.

    Uses the non-JS html.duckduckgo.com endpoint — works without a browser.
    """
    try:
        resp = session.post(
            DDG_SEARCH_URL,
            data={"q": query},
            headers=DDG_HEADERS,
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        urls: list[str] = []
        for a in soup.select("a.result__a"):
            href = a.get("href", "")
            if href and href.startswith("http") and href not in urls:
                if verbose:
                    print(f"      DDG result: {href[:100]}")
                urls.append(href)
                if len(urls) >= max_results:
                    break
        return urls
    except Exception as exc:
        logger.warning("DDG search error for '%s': %s", query, exc)
        return []


def find_district_website(district_name: str, session: requests.Session) -> str | None:
    """Use DDG to find the main district website (not an ATS job board).

    Searches for the district by name, filters out known ATS domains, and
    returns the root URL (scheme + domain) of the first real match.
    """
    skip_domains = {"wikipedia.org", "linkedin.com", "indeed.com", "glassdoor.com",
                    "niche.com", "greatschools.org", "facebook.com", "twitter.com"}

    queries = [
        f'"{district_name}" official website',
        f'{district_name} school district',
    ]
    for q in queries:
        print(f"    DDG site lookup: {q[:70]}")
        urls = search_duckduckgo(q, session, max_results=5)
        time.sleep(DDG_DELAY)
        for url in urls:
            if is_ats_url(url):
                continue
            parsed = urllib.parse.urlparse(url)
            domain = parsed.netloc.lower()
            if any(skip in domain for skip in skip_domains):
                continue
            root = f"{parsed.scheme}://{parsed.netloc}"
            return root
    return None


def search_district_pdfs(
    district_name: str,
    session: requests.Session,
    verbose: bool = False,
) -> list[str]:
    """Run DDG PDF queries for a district. Returns all result URLs (PDF and page)."""
    found: list[str] = []
    for tmpl in SEARCH_QUERIES:
        query = tmpl.format(district=district_name)
        print(f"    DDG: {query[:70]}")
        urls = search_duckduckgo(query, session, max_results=MAX_GOOGLE_RESULTS, verbose=verbose)
        for url in urls:
            if url not in found:
                found.append(url)
        time.sleep(DDG_DELAY)
    return found


# ── Phase 2: Website crawl ────────────────────────────────────────────────────

def crawl_site(start_url: str, session: requests.Session) -> list[dict[str, str]]:
    domain = urllib.parse.urlparse(start_url).netloc
    visited: set[str] = set()
    to_visit = [(start_url, 0)]
    found_pdfs: list[dict[str, str]] = []

    print(f"    Crawling {domain} (max {MAX_PAGES} pages, depth {MAX_DEPTH})...")

    while to_visit and len(visited) < MAX_PAGES:
        current, depth = to_visit.pop(0)
        if current in visited:
            continue
        visited.add(current)

        try:
            r = session.get(current, headers=HEADERS, timeout=REQUEST_TIMEOUT)
            r.raise_for_status()
            time.sleep(REQUEST_DELAY)
        except Exception:
            continue

        ct = r.headers.get("Content-Type", "").lower()
        if "html" not in ct:
            continue

        soup = BeautifulSoup(r.text, "html.parser")
        for link in soup.find_all("a", href=True):
            href = link["href"]
            resolved = normalize_url(current, href)
            if not resolved:
                continue

            link_text = link.get_text(strip=True)
            title = link.get("title", "")
            ctx = f"{link_text} {title} {href}"

            if is_pdf_url(resolved) and is_cba_related(ctx):
                if resolved not in [p["url"] for p in found_pdfs]:
                    found_pdfs.append({
                        "url": resolved,
                        "context": link_text or title or os.path.basename(href),
                        "source": "crawl",
                    })
                    print(f"      Found: {(link_text or href)[:80]}")

            elif depth < MAX_DEPTH:
                link_domain = urllib.parse.urlparse(resolved).netloc
                if link_domain == domain and resolved not in visited:
                    ctx_lower = ctx.lower()
                    if any(kw in ctx_lower for kw in HR_PAGE_KEYWORDS):
                        to_visit.insert(0, (resolved, depth + 1))
                    elif depth < MAX_DEPTH - 1:
                        to_visit.append((resolved, depth + 1))

    return found_pdfs


# ── Phase 3: Wayback Machine ──────────────────────────────────────────────────

def search_wayback(
    district_url: str,
    district_name: str,
    years_back: int,
    session: requests.Session,
) -> list[dict[str, str]]:
    """Query the Wayback CDX API for CBA-related PDFs from the past N years.

    Returns list of {url, context, source, year} dicts.
    """
    if not district_url:
        return []

    domain = urllib.parse.urlparse(district_url).netloc
    if not domain:
        return []

    current_year = datetime.now().year
    start_year = current_year - years_back

    print(f"    Wayback Machine: searching {domain} ({start_year}–{current_year})...")

    found: list[dict[str, str]] = []
    seen_originals: set[str] = set()

    # Query CDX for all PDFs from this domain in the date range
    params = {
        "url": f"{domain}/*",
        "output": "json",
        "fl": "original,timestamp,statuscode",
        "filter": "mimetype:application/pdf",
        "from": f"{start_year}0101",
        "to": f"{current_year}1231",
        "collapse": "original",  # one snapshot per unique URL
        "limit": "200",
    }

    try:
        r = session.get(WAYBACK_CDX_URL, params=params, timeout=30, headers=HEADERS)
        r.raise_for_status()
        rows = r.json()
        time.sleep(WAYBACK_DELAY)
    except Exception as exc:
        logger.warning("Wayback CDX query failed for %s: %s", domain, exc)
        return []

    if not rows or len(rows) <= 1:
        print(f"    Wayback: no PDFs found in archive for {domain}")
        return []

    # First row is the header ["original", "timestamp", "statuscode"]
    for row in rows[1:]:
        if len(row) < 3:
            continue
        original_url, timestamp, status = row[0], row[1], row[2]
        if status not in ("200", "-"):
            continue
        if original_url in seen_originals:
            continue
        seen_originals.add(original_url)

        filename = os.path.basename(urllib.parse.urlparse(original_url).path.lower())
        if not is_cba_related(filename) and not is_cba_related(original_url):
            continue

        # Build the Wayback replay URL
        wayback_url = f"https://web.archive.org/web/{timestamp}/{original_url}"
        year = timestamp[:4]

        found.append({
            "url": wayback_url,
            "original_url": original_url,
            "context": f"{filename} (archived {year})",
            "source": f"wayback_{year}",
            "year": year,
        })
        print(f"      Wayback {year}: {filename[:70]}")

    if not found:
        print(f"    Wayback: no CBA-related PDFs found (checked {len(rows)-1} archived PDFs)")

    return found


# ── Phase 4: Download ─────────────────────────────────────────────────────────

def download_all(
    pdf_entries: list[dict[str, str]],
    district_dir: Path,
    slug: str,
    session: requests.Session,
) -> list[str]:
    downloaded: list[str] = []
    seen_hashes: set[str] = set()

    # Pre-load hashes of already-downloaded files to skip exact duplicates
    for existing in district_dir.glob("*.pdf"):
        seen_hashes.add(file_hash(existing))

    print(f"    Downloading {len(pdf_entries)} candidate PDF(s)...")

    for entry in pdf_entries:
        url = entry["url"]
        source = entry.get("source", "")
        year = entry.get("year", "")
        prefix = year if year else ""
        filename = safe_filename(url, slug, prefix=prefix)
        dest = district_dir / filename

        if dest.exists():
            print(f"      Skip (exists): {filename}")
            downloaded.append(str(dest))
            continue

        print(f"      {filename[:60]}... ", end="", flush=True)
        if download_pdf(url, dest, session):
            h = file_hash(dest)
            if h in seen_hashes:
                dest.unlink()
                print("(duplicate)")
            else:
                seen_hashes.add(h)
                kb = dest.stat().st_size / 1024
                print(f"OK ({kb:.0f} KB)")
                downloaded.append(str(dest))
        else:
            print("FAIL")

        time.sleep(REQUEST_DELAY)

    return downloaded


# ── Main hunt ─────────────────────────────────────────────────────────────────

def hunt_district(
    district_name: str,
    district_url: str | None,
    output_dir: Path,
    session: requests.Session,
    use_search: bool = True,
    years_back: int = 0,
) -> list[str]:
    slug = slugify(district_name)
    district_dir = output_dir / slug
    district_dir.mkdir(parents=True, exist_ok=True)

    print(f"\n{'─'*60}")
    print(f"  {district_name}")
    if district_url:
        ats_flag = " [ATS job board — will find real site]" if is_ats_url(district_url) else ""
        print(f"  {district_url}{ats_flag}")
    print(f"{'─'*60}")

    all_pdf_entries: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    def _add(entries: list[dict]) -> None:
        for e in entries:
            if e["url"] not in seen_urls:
                seen_urls.add(e["url"])
                all_pdf_entries.append(e)

    # Resolve the real district website (not the ATS job board URL)
    # Used for crawl phase and Wayback domain lookup
    if district_url and not is_ats_url(district_url):
        real_website = district_url  # registry URL is already the district's own domain
    elif use_search:
        # Registry URL is an ATS — find the real site via DDG
        print("  Finding district website (registry URL is ATS job board)...")
        real_website = find_district_website(district_name, session)
        if real_website:
            print(f"  Website: {real_website}")
        else:
            print("  Could not find district website — crawl phase will be skipped")
    else:
        real_website = None

    # Phase 1: DuckDuckGo search (by district NAME — never crawls ATS URLs)
    if use_search:
        print("  Phase 1: DuckDuckGo search")
        ddg_urls = search_district_pdfs(district_name, session)
        page_urls = []
        for u in ddg_urls:
            if is_pdf_url(u):
                _add([{"url": u, "context": u, "source": "ddg"}])
            else:
                page_urls.append(u)
        n_pdf = sum(1 for e in all_pdf_entries if e.get("source") == "ddg")
        print(f"    {n_pdf} direct PDF link(s) from DuckDuckGo, {len(page_urls)} page(s) to crawl")
    else:
        page_urls = []
        print("  Phase 1: DuckDuckGo search skipped (--no-search)")

    # Phase 2: Website crawl (real district website + DDG page results)
    print("  Phase 2: Site crawl")
    crawl_seeds: list[str] = []
    if real_website:
        crawl_seeds.append(real_website)
    if use_search:
        # Also crawl non-ATS page results from DDG (district HR pages, union sites, etc.)
        for u in page_urls[:5]:
            if u not in crawl_seeds:
                crawl_seeds.append(u)

    for seed in crawl_seeds:
        _add(crawl_site(seed, session))

    if not crawl_seeds:
        print("    No URLs to crawl")

    # Phase 3: Wayback Machine (use real district website domain)
    wayback_url = real_website or district_url
    if years_back > 0 and wayback_url:
        print(f"  Phase 3: Wayback Machine ({years_back} years back)")
        _add(search_wayback(wayback_url, district_name, years_back, session))
    elif years_back > 0:
        print("  Phase 3: Wayback skipped (no district URL)")
    else:
        print("  Phase 3: Wayback skipped (use --years-back N to enable)")

    # Phase 4: Download
    print("  Phase 4: Download")
    downloaded = download_all(all_pdf_entries, district_dir, slug, session)

    # Manifest
    manifest = district_dir / "_manifest.txt"
    with open(manifest, "w", encoding="utf-8") as f:
        f.write(f"District:   {district_name}\n")
        f.write(f"URL:        {district_url or 'N/A'}\n")
        f.write(f"Hunt date:  {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        f.write(f"Years back: {years_back}\n")
        f.write(f"Found:      {len(all_pdf_entries)} PDF URL(s)\n")
        f.write(f"Downloaded: {len(downloaded)} file(s)\n\n")
        by_source: dict[str, list] = {}
        for e in all_pdf_entries:
            src = e.get("source", "unknown")
            by_source.setdefault(src, []).append(e)
        for src, entries in sorted(by_source.items()):
            f.write(f"\n[{src}]\n")
            for e in entries:
                mark = "OK" if any(e["url"] in d for d in downloaded) else "--"
                f.write(f"  [{mark}] {e['url']}\n")

    print(f"  → {len(downloaded)} file(s) in {district_dir}")
    return downloaded


# ── Registry loader ───────────────────────────────────────────────────────────

def load_registry(include_inactive: bool = False) -> list[dict[str, Any]]:
    """Return list of {name, url} dicts from district_registry.yaml."""
    if not REGISTRY_PATH.exists():
        logger.error("Registry not found: %s", REGISTRY_PATH)
        return []

    with open(REGISTRY_PATH, encoding="utf-8") as f:
        data = yaml.safe_load(f)

    districts = []
    for name, cfg in (data.get("districts") or {}).items():
        if cfg.get("active") is False and not include_inactive:
            continue
        districts.append({
            "name": name,
            "url": cfg.get("url", ""),
            "active": cfg.get("active", True),
        })
    return districts


# ── CLI ───────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="OneBoard CBA Hunter — download CBA and salary schedule PDFs",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Full run — all inactive CO districts, 5 years of Wayback history, save to Desktop
  python scripts/cba_hunter.py --include-inactive --years-back 5 --output ~/Desktop/CBAs

  # Single district by name (registry URL auto-detected as ATS, real site found via DDG)
  python scripts/cba_hunter.py --district "Cherry Creek" --years-back 5 --output ~/Desktop/CBAs

  # One-off with explicit district website URL
  python scripts/cba_hunter.py --name "Poudre School District" --url https://www.psdschools.org --years-back 5 --output ~/Desktop/CBAs

  # Crawl + Wayback only (skip DuckDuckGo search)
  python scripts/cba_hunter.py --include-inactive --no-search --years-back 5 --output ~/Desktop/CBAs

PDFs land in {output}/{district_slug}/ alongside a _manifest.txt.
""",
    )
    parser.add_argument("--district", metavar="NAME",
        help="Partial district name to filter registry (case-insensitive)")
    parser.add_argument("--name", metavar="NAME",
        help="Explicit district name for a one-off hunt (use with --url)")
    parser.add_argument("--url", metavar="URL",
        help="District website URL for a one-off hunt (use with --name)")
    parser.add_argument("--output", metavar="DIR", default=str(OUTPUT_DIR),
        help=f"Output directory (default: {OUTPUT_DIR})")
    parser.add_argument("--no-search", dest="no_search", action="store_true",
        help="Skip DuckDuckGo search phase (crawl + Wayback only)")
    parser.add_argument("--include-inactive", dest="include_inactive", action="store_true",
        help="Also hunt districts marked active:false (Internal/TalentEd districts)")
    parser.add_argument("--years-back", dest="years_back", type=int, default=0, metavar="N",
        help="Also search Wayback Machine for PDFs from the past N years (e.g. --years-back 5)")

    args = parser.parse_args()
    output_dir = Path(args.output).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    session = requests.Session()
    session.headers.update(HEADERS)
    use_search = not args.no_search

    if args.years_back > 0:
        print(f"Wayback Machine enabled — searching {args.years_back} years back")

    # One-off mode
    if args.name:
        hunt_district(
            args.name, args.url or None, output_dir, session,
            use_search=use_search, years_back=args.years_back,
        )
        return

    # Registry mode
    districts = load_registry(include_inactive=args.include_inactive)
    if not districts:
        print("No districts found in registry.")
        sys.exit(1)

    if args.district:
        needle = args.district.lower()
        districts = [d for d in districts if needle in d["name"].lower()]
        if not districts:
            print(f"No district matching '{args.district}' in registry.")
            sys.exit(1)

    print(f"\nHunting {len(districts)} district(s) → {output_dir}\n")

    total = 0
    for d in districts:
        files = hunt_district(
            d["name"], d["url"] or None, output_dir, session,
            use_search=use_search, years_back=args.years_back,
        )
        total += len(files)

    print(f"\n{'═'*60}")
    print(f"  Done — {total} PDF(s) across {len(districts)} district(s)")
    print(f"  Saved to: {output_dir}")
    print(f"{'═'*60}\n")


if __name__ == "__main__":
    main()
