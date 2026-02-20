#!/usr/bin/env python3
"""
OneBoard CBA Hunter — find and download Collective Bargaining Agreements
and salary schedule PDFs from school district websites.

By default, pulls the district list from config/district_registry.yaml.

Usage:
  python scripts/cba_hunter.py                          # hunt all active districts
  python scripts/cba_hunter.py --district "Cherry Creek"  # partial name match
  python scripts/cba_hunter.py --name "Some District" --url https://...  # custom hunt
  python scripts/cba_hunter.py --no-google              # skip Google, crawl only
  python scripts/cba_hunter.py --output data/cbas       # override output dir

Downloaded PDFs land in data/cbas/{district_slug}/ alongside a _manifest.txt.
"""
from __future__ import annotations

import argparse
import hashlib
import logging
import os
import re
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

import requests
from bs4 import BeautifulSoup
import yaml

try:
    from googlesearch import search as _google_search
    HAS_GOOGLE = True
except ImportError:
    HAS_GOOGLE = False

# ── Path setup ───────────────────────────────────────────────────────────────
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

# ── Config ───────────────────────────────────────────────────────────────────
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
        "Chrome/120.0.0.0 Safari/537.36"
    )
}

REQUEST_DELAY = 1.5
GOOGLE_DELAY = 3.0
MAX_DEPTH = 3
MAX_PAGES = 50
MAX_GOOGLE_RESULTS = 10
REQUEST_TIMEOUT = 15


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


def normalize_url(base: str, href: str) -> str | None:
    try:
        resolved = urllib.parse.urljoin(base, href)
        if resolved.startswith(("http://", "https://")):
            return resolved.split("#")[0]
    except Exception:
        pass
    return None


def safe_filename(url: str, slug: str) -> str:
    path = urllib.parse.unquote(urllib.parse.urlparse(url).path)
    name = os.path.basename(path)
    if not name or not name.lower().endswith(".pdf"):
        name = f"{slug}_{hashlib.md5(url.encode()).hexdigest()[:10]}.pdf"
    return re.sub(r"_+", "_", re.sub(r"[^\w\s\-.]", "_", name))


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


# ── Phase 1: Google search ───────────────────────────────────────────────────

def search_google(district_name: str) -> list[str]:
    if not HAS_GOOGLE:
        logger.warning("googlesearch-python not installed — skipping Google phase")
        logger.warning("Install with: pip install googlesearch-python")
        return []

    found: list[str] = []
    for tmpl in SEARCH_QUERIES:
        query = tmpl.format(district=district_name)
        print(f"    Google: {query}")
        try:
            for url in _google_search(query, num_results=MAX_GOOGLE_RESULTS, lang="en"):
                if url not in found:
                    found.append(url)
            time.sleep(GOOGLE_DELAY)
        except Exception as exc:
            logger.warning("Google search failed (%s) — backing off", exc)
            time.sleep(GOOGLE_DELAY * 2)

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

        if "html" not in r.headers.get("Content-Type", "").lower():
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


# ── Phase 3: Download ─────────────────────────────────────────────────────────

def download_all(
    pdf_urls: list[str],
    district_dir: Path,
    slug: str,
    session: requests.Session,
) -> list[str]:
    downloaded: list[str] = []
    seen_hashes: set[str] = set()

    # Pre-load hashes of already-downloaded files to skip exact duplicates
    for existing in district_dir.glob("*.pdf"):
        seen_hashes.add(file_hash(existing))

    print(f"    Downloading {len(pdf_urls)} candidate PDF(s)...")

    for url in pdf_urls:
        filename = safe_filename(url, slug)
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
    use_google: bool = True,
) -> list[str]:
    slug = slugify(district_name)
    district_dir = output_dir / slug
    district_dir.mkdir(parents=True, exist_ok=True)

    print(f"\n{'─'*60}")
    print(f"  {district_name}")
    if district_url:
        print(f"  {district_url}")
    print(f"{'─'*60}")

    all_pdf_urls: list[str] = []

    # Phase 1: Google
    if use_google:
        print("  Phase 1: Google")
        google_urls = search_google(district_name)
        page_urls = []
        for u in google_urls:
            if is_pdf_url(u):
                if u not in all_pdf_urls:
                    all_pdf_urls.append(u)
            else:
                page_urls.append(u)
        print(f"    {len([u for u in all_pdf_urls])} PDF link(s) from Google")
    else:
        page_urls = []
        print("  Phase 1: Google skipped (--no-google)")

    # Phase 2: Crawl
    print("  Phase 2: Crawl")
    crawl_seeds = []
    if district_url:
        crawl_seeds.append(district_url)
    crawl_seeds.extend(page_urls[:5])

    for seed in crawl_seeds:
        for pdf_info in crawl_site(seed, session):
            if pdf_info["url"] not in all_pdf_urls:
                all_pdf_urls.append(pdf_info["url"])

    if not crawl_seeds:
        print("    No URLs to crawl — provide --url for better results")

    # Phase 3: Download
    print("  Phase 3: Download")
    downloaded = download_all(all_pdf_urls, district_dir, slug, session)

    # Manifest
    manifest = district_dir / "_manifest.txt"
    with open(manifest, "w", encoding="utf-8") as f:
        f.write(f"District:   {district_name}\n")
        f.write(f"URL:        {district_url or 'N/A'}\n")
        f.write(f"Hunt date:  {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        f.write(f"Found:      {len(all_pdf_urls)} PDF URL(s)\n")
        f.write(f"Downloaded: {len(downloaded)} file(s)\n\n")
        f.write("URLs:\n")
        for u in all_pdf_urls:
            mark = "OK" if any(u in d for d in downloaded) else "--"
            f.write(f"  [{mark}] {u}\n")

    print(f"  → {len(downloaded)} file(s) in {district_dir}")
    return downloaded


# ── Registry loader ───────────────────────────────────────────────────────────

def load_registry(include_inactive: bool = False) -> list[dict[str, Any]]:
    """Return list of {name, url} dicts from district_registry.yaml.

    By default skips active:false districts. Pass include_inactive=True to
    include them (useful for CBA-only hunts on districts not yet on the job board).
    """
    if not REGISTRY_PATH.exists():
        logger.error("Registry not found: %s", REGISTRY_PATH)
        return []

    with open(REGISTRY_PATH, encoding="utf-8") as f:
        data = yaml.safe_load(f)

    districts = []
    for name, cfg in (data.get("districts") or {}).items():
        if cfg.get("active") is False and not include_inactive:
            continue
        districts.append({"name": name, "url": cfg.get("url", ""), "active": cfg.get("active", True)})
    return districts


# ── CLI ───────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="OneBoard CBA Hunter — download CBA and salary schedule PDFs",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python scripts/cba_hunter.py                              # hunt all active registry districts
  python scripts/cba_hunter.py --include-inactive           # include Internal/TalentEd districts too
  python scripts/cba_hunter.py --district "Cherry Creek"    # partial name match
  python scripts/cba_hunter.py --district "Denver"          # matches Denver Public Schools
  python scripts/cba_hunter.py --name "My District" --url https://...
  python scripts/cba_hunter.py --no-google                  # crawl only, no Google
  python scripts/cba_hunter.py --output ~/Desktop/CBAs      # save to Desktop

PDFs are saved to {output_dir}/{district_slug}/
""",
    )
    parser.add_argument(
        "--district",
        metavar="NAME",
        help="Partial district name to filter registry (case-insensitive)",
    )
    parser.add_argument(
        "--name",
        metavar="NAME",
        help="Explicit district name for a one-off hunt (use with --url)",
    )
    parser.add_argument(
        "--url",
        metavar="URL",
        help="District website URL (use with --name for a one-off hunt)",
    )
    parser.add_argument(
        "--output",
        metavar="DIR",
        default=str(OUTPUT_DIR),
        help=f"Output directory (default: {OUTPUT_DIR})",
    )
    parser.add_argument(
        "--no-google",
        dest="no_google",
        action="store_true",
        help="Skip Google search phase (crawl district site only)",
    )
    parser.add_argument(
        "--include-inactive",
        dest="include_inactive",
        action="store_true",
        help="Also hunt districts marked active:false in the registry (e.g. Internal/TalentEd)",
    )

    args = parser.parse_args()
    output_dir = Path(args.output)
    output_dir.mkdir(parents=True, exist_ok=True)

    session = requests.Session()
    session.headers.update(HEADERS)
    use_google = not args.no_google

    # One-off mode: explicit --name + optional --url
    if args.name:
        hunt_district(args.name, args.url or None, output_dir, session, use_google)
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
        files = hunt_district(d["name"], d["url"] or None, output_dir, session, use_google)
        total += len(files)

    print(f"\n{'═'*60}")
    print(f"  Done — {total} PDF(s) across {len(districts)} district(s)")
    print(f"  Saved to: {output_dir}")
    print(f"{'═'*60}\n")


if __name__ == "__main__":
    main()
