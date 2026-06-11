"""Artemis — Bulk PDF Acquisition Tool for OneBoard K12.

Harvests salary-schedule and CBA PDFs for every district in the registry
via 15 scout channels:

  boarddocs / diligent / boardbook — board portals (one fires per district,
                                     picked by portal_type)
  wayback / casb_wayback           — Internet Archive CDX (district + statewide)
  ddg / bing / news_search         — site-restricted search engines + CO news
  direct                           — HR page crawl (Finalsite/Edlio/sitemap aware)
  nctq                             — NCTQ teacher contract database
  union_associations               — local teachers'-union sites
  html_render                      — Playwright page.pdf() for PDF-less pages
  google_drive                     — public Drive folder enumeration
  propublica_990                   — teachers'-association Form 990 PDFs
  cde_transparency                 — CDE Financial Transparency portal

Pipeline (per district):
  1. Scout    — every channel's discover() feeds one candidate pool
  2. Score    — garbage pre-filter, then the unified scorer
                (artemis/utils/scorer.py); borderline scores get a
                Gemini LLM sidecar review
  3. Download — highest score first, gated by MIN_DOWNLOAD_SCORE; each
                PDF is content-verified after download (REJECT deletes,
                UNCERTAIN flags for human review, CONFIRMED proceeds)

Flags:
  --gap-aware     (default ON) target missing salary_rules years; use
                  --no-gap-aware to disable; skipped without DATABASE_URL
  --stage         push CONFIRMED PDFs to the wizard as status='staged'
  --state XX      use data/{xx}_districts.csv ('all' merges every state)
  --skip-fresh    skip districts harvested in the last 60 days
  --auto-discover add an unknown --district to the registry first

Usage:
  python3 -m artemis.main                                    # full run
  python3 -m artemis.main --district "Denver Public Schools"
  python3 -m artemis.main --scrapers boarddocs wayback
  python3 -m artemis.main --state KS                         # Kansas registry
  python3 -m artemis.main --no-gap-aware --dry-run           # no DB, no downloads
  python3 -m artemis.main --stage                            # then push to wizard
"""
from __future__ import annotations

import argparse
import csv
import re
import sys
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

# Ensure project root is importable
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from artemis import config as cfg
from artemis.utils.logger import setup as setup_logger
from artemis.utils.manifest import Manifest

import logging
logger = logging.getLogger("artemis")


# ---------------------------------------------------------------------------
# Admin / telemetry helpers — best-effort; never block scraping if DB is down
# ---------------------------------------------------------------------------

_DB = None  # cached PostgresDB singleton — see _get_db()
_DB_LOCK = threading.Lock()


def _get_db():
    """Return a shared PostgresDB instance or None (so we can run without DATABASE_URL).

    Cached: this gets called per district×scraper from MAX_WORKERS threads, and
    every PostgresDB carries its own connection pool — constructing one per call
    leaked hundreds of pools per run. Construction failures are NOT cached, so a
    flaky DB is still retried on the next call (same as before).
    """
    global _DB
    if _DB is not None:
        return _DB
    try:
        import os
        db_url = os.environ.get("DATABASE_URL")
        if not db_url:
            return None
        from storage.postgres_db import PostgresDB
        with _DB_LOCK:
            if _DB is None:
                # create_tables=False: the web app owns the schema and the
                # tables already exist in prod — the CLI must never run the
                # DDL/migration block.
                _DB = PostgresDB(db_url, create_tables=False)
        return _DB
    except Exception:
        return None


def _disabled_scrapers_for(district_name: str) -> set[str]:
    """Look up admin-disabled scrapers for a district. Empty set on any failure."""
    db = _get_db()
    if not db:
        return set()
    try:
        return {s.lower() for s in db.get_disabled_scrapers(district_name)}
    except Exception as exc:
        logger.warning("[%s] disabled_scrapers lookup failed: %s", district_name, exc)
        return set()


def _record_source_run(district_name: str, scraper: str, *,
                       candidates_found: int = 0,
                       candidates_downloaded: int = 0,
                       duration_ms: int = 0,
                       status: str = "ok",
                       error_message: str = "") -> None:
    """Best-effort write to artemis_source_runs. Never raises."""
    db = _get_db()
    if not db:
        return
    try:
        db.record_artemis_source_run(
            district_name, scraper,
            candidates_found, candidates_downloaded,
            duration_ms, status, error_message or "",
        )
    except Exception as exc:
        logger.warning("[%s] artemis_source_runs insert failed (%s): %s",
                       district_name, scraper, exc)


def _check_domain_reachable(district_name: str, website_url: str) -> bool:
    """HEAD the district's website with a short timeout.

    Returns True if reachable, False otherwise. Never raises.
    Logs a warning on failure so operators can spot stale CSV rows.
    """
    if not website_url:
        return False
    try:
        import requests as _req
        url = website_url if website_url.startswith(("http://", "https://")) else f"https://{website_url}"
        resp = _req.head(url, timeout=5, allow_redirects=True)
        if resp.status_code >= 500:
            logger.warning(
                "[%s] website_url unreachable (HTTP %s) — Artemis run will likely "
                "return zero. Check CSV for stale domain.",
                district_name, resp.status_code,
            )
            return False
        return True
    except Exception as exc:
        logger.warning(
            "[%s] website_url unreachable (%s) — Artemis run will likely "
            "return zero. Check CSV for stale domain.",
            district_name, type(exc).__name__,
        )
        return False


def _canonicalize_url(url: str) -> str:
    """Normalize a URL for cross-channel dedup.

    Strips fragments (never sent on the wire) and tracking query params
    (utm_*, fbclid, gclid, _ga). Lower-cases scheme + netloc. Strips
    trailing slash on the path.

    Wayback's /web/<ts>id_/<orig> URLs preserve the timestamp so two
    different snapshots of the same PDF stay distinct (we want both —
    they may serve different document versions). For non-Wayback URLs,
    the goal is to collapse `foo.pdf` and `foo.pdf?utm_source=email`
    to one entry.
    """
    if not url:
        return ""
    try:
        import urllib.parse as _up
        parsed = _up.urlparse(url)
    except Exception:
        return url

    # Wayback URLs — keep as-is so per-snapshot uniqueness is preserved
    if "web.archive.org/web/" in url:
        return url.split("#", 1)[0].rstrip("/")

    # Strip tracking-only query params; keep everything else (e.g.
    # `?path=/hr/teacher.pdf` from files.aspx is meaningful)
    drop_params = {
        "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
        "fbclid", "gclid", "_ga", "mc_cid", "mc_eid",
    }
    if parsed.query:
        try:
            kept = [
                (k, v) for k, v in _up.parse_qsl(parsed.query, keep_blank_values=True)
                if k.lower() not in drop_params
            ]
            new_query = _up.urlencode(kept)
        except Exception:
            new_query = parsed.query
    else:
        new_query = ""

    canon = _up.urlunparse((
        (parsed.scheme or "").lower(),
        (parsed.netloc or "").lower(),
        (parsed.path or "").rstrip("/"),
        parsed.params,
        new_query,
        "",  # drop fragment
    ))
    return canon


def _direct_scout_with_auto_url_retry(
    name: str,
    website_url: str,
    session,
    hr_url: str,
) -> list[dict]:
    """Run direct_crawl, and if zero candidates clear the score gate AND the
    configured hr_salary_url isn't already the homepage, ask discover_district
    to find a better salary URL on the same domain and retry once.

    Auto-fixes the Aurora/Montrose-class failure mode where the CSV
    `hr_salary_url` points at the wrong page on a live domain. The retry
    URL is used for THIS run only — CSV is not auto-written.

    Returns the final candidate list (initial or retry, whichever is better).
    """
    from artemis.scrapers import direct_crawl as _dc_mod
    candidates = _run_scout(
        name, "direct", _dc_mod.discover, name, website_url, session, hr_url,
    )

    # If we crawled the homepage (no specific hr_url override), there's no
    # alternate URL to try — discover_district would just point us back here.
    if not hr_url or hr_url == website_url:
        return candidates

    # Quick quality check: any candidate clear the gate? If yes, no retry needed.
    from artemis.utils.scorer import score as _score
    from artemis.config import MIN_DOWNLOAD_SCORE
    has_passing = any(
        _score(
            url=c.get("url", ""),
            title=c.get("title", ""),
            snippet=c.get("snippet", ""),
            year=c.get("year", ""),
        ) >= MIN_DOWNLOAD_SCORE
        for c in candidates
    )
    if has_passing:
        return candidates

    logger.warning(
        "[%s] Configured hr_salary_url yielded no passing candidates "
        "(%s) — calling discover_district to find a better URL",
        name, hr_url[:80],
    )
    try:
        from scripts.discover_district import (
            find_salary_page as _find_salary,
            _make_session as _dd_session,
            _Cache as _dd_cache_cls,
        )
        better_url = _find_salary(website_url, _dd_session(), _dd_cache_cls())
    except Exception as exc:
        logger.warning("[%s] discover_district.find_salary_page failed: %s",
                       name, type(exc).__name__)
        return candidates

    if not better_url or better_url == hr_url:
        return candidates

    logger.warning(
        "[%s] CSV hr_salary_url %s → auto-discovered %s for THIS run "
        "(CSV not written; review in admin)",
        name, hr_url, better_url,
    )
    retry = _run_scout(
        name, "direct", _dc_mod.discover, name, website_url, session, better_url,
    )
    # Only swap if the retry actually produced passing candidates.
    retry_has_passing = any(
        _score(
            url=c.get("url", ""),
            title=c.get("title", ""),
            snippet=c.get("snippet", ""),
            year=c.get("year", ""),
        ) >= MIN_DOWNLOAD_SCORE
        for c in retry
    )
    return retry if retry_has_passing else candidates


def _try_auto_correct_domain(district: dict) -> bool:
    """When a district's CSV website_url is dead, run discover_district() to
    find the real domain. If found, swap it into the district dict in place
    (for THIS run only — admin reviews and decides whether to write to CSV).

    Returns True if the swap happened, False otherwise. Never raises —
    discovery failure leaves the original (dead) domain alone.
    """
    name = district.get("name") or district.get("district") or ""
    old_website = district.get("website_url", "")
    old_domain = district.get("domain", "")
    logger.info(
        "[%s] Attempting auto-domain discovery (CSV domain unreachable)…",
        name,
    )
    try:
        # Late import — discover_district is a heavy dependency we only want
        # to load when a domain has actually died.
        from scripts.discover_district import discover_district as _dd
        result = _dd(name)
    except Exception as exc:
        logger.warning(
            "[%s] auto-domain discovery failed (%s) — using stale CSV domain",
            name, type(exc).__name__,
        )
        return False

    new_website = (result or {}).get("website_url", "")
    new_domain = (result or {}).get("domain", "")
    if not new_website:
        # discover_district returned an empty row. Almost always means the
        # search backend (DDG) is blocked. Worth saying out loud so an
        # operator looking at logs knows why no swap happened.
        logger.warning(
            "[%s] auto-domain discovery returned no replacement domain "
            "(search backend may be blocked) — using stale CSV domain",
            name,
        )
        return False
    if new_website == old_website:
        logger.info(
            "[%s] auto-domain discovery returned the same URL we already have "
            "(%s) — using stale CSV domain", name, old_website,
        )
        return False

    # Verify the new domain is actually reachable before swapping. Otherwise
    # we'd just be trading one dead URL for another.
    if not _check_domain_reachable(f"{name}/auto-discover", new_website):
        logger.warning(
            "[%s] auto-domain discovered %s but it's also unreachable — keeping CSV",
            name, new_website,
        )
        return False

    logger.warning(
        "[%s] CSV domain %s dead → auto-discovered %s for THIS run "
        "(CSV not written; review in admin)",
        name, old_domain or old_website, new_domain or new_website,
    )
    district["website_url"] = new_website
    if new_domain:
        district["domain"] = new_domain
    return True


def _run_scout(district_name: str, scraper: str, fn, *args, **kwargs):
    """Invoke a scraper's discover() with timing + telemetry. Returns the
    candidate list (possibly empty). Never raises — errors are logged and
    written to artemis_source_runs."""
    start = time.time()
    try:
        cands = fn(*args, **kwargs) or []
        duration_ms = int((time.time() - start) * 1000)
        _record_source_run(
            district_name, scraper,
            candidates_found=len(cands),
            duration_ms=duration_ms,
            status="ok",
        )
        return cands
    except Exception as exc:
        duration_ms = int((time.time() - start) * 1000)
        logger.error("[%s] %s scout error: %s", district_name, scraper, exc)
        _record_source_run(
            district_name, scraper,
            candidates_found=0,
            duration_ms=duration_ms,
            status="error",
            error_message=str(exc)[:500],
        )
        return []


# ---------------------------------------------------------------------------
# District loader
# ---------------------------------------------------------------------------

_BLANK_RE = re.compile(
    r"^[\s\-\.\?#]*$|"
    r"^#?(?:n/?a|tbd|tba|none|null|pending|unknown|coming\s*soon|see\s+\w+|http://?|https://?)$",
    re.I,
)


def _is_blank(v: str) -> bool:
    if not v:
        return True
    # `.strip()` handles unicode whitespace including non-breaking space (U+00A0)
    # that often slips in from Word/Excel copy-paste in CSV editors.
    return bool(_BLANK_RE.match(v.strip()))


def _dna_check(d: dict) -> dict:
    """DNA Check — validate portal URLs and infer portal_type.

    The CSV may have URLs in the wrong column (e.g. a Diligent URL stored
    under boarddocs_url).  This function detects cross-contamination via
    URL fingerprinting and returns a corrected copy of the district dict
    with a portal_type key set to one of: 'boarddocs' | 'diligent' |
    'boardbook' | None.

    Fingerprints:
      go.boarddocs.com             → BoardDocs
      community.highbond.com       → Diligent
      community.diligentoneplatform.com → Diligent
      meetings.boardbook.org       → BoardBook
    """
    d = dict(d)  # don't mutate caller's dict

    bdu = (d.get("boarddocs_url") or "").lower()
    dlu = (d.get("diligent_url") or "").lower()
    bbu = (d.get("boardbook_url") or "").lower()

    _BOARDDOCS_FINGERPRINT = "go.boarddocs.com"
    _DILIGENT_FINGERPRINTS = ("community.highbond.com", "community.diligentoneplatform.com")
    _BOARDBOOK_FINGERPRINT  = "meetings.boardbook.org"

    # Cross-contamination fix: Diligent URL sitting in boarddocs_url column
    if any(fp in bdu for fp in _DILIGENT_FINGERPRINTS):
        logger.warning(
            "[%s] DNA check: Diligent URL found in boarddocs_url column — routing to diligent",
            d.get("name", "?"),
        )
        if _is_blank(d["diligent_url"]):
            d["diligent_url"] = "" if _is_blank(d["boarddocs_url"]) else d["boarddocs_url"]
        d["boarddocs_url"] = ""

    # Cross-contamination fix: BoardDocs URL sitting in diligent_url column
    if _BOARDDOCS_FINGERPRINT in dlu:
        logger.warning(
            "[%s] DNA check: BoardDocs URL found in diligent_url column — routing to boarddocs",
            d.get("name", "?"),
        )
        if _is_blank(d["boarddocs_url"]):
            d["boarddocs_url"] = "" if _is_blank(d["diligent_url"]) else d["diligent_url"]
        d["diligent_url"] = ""

    # Infer portal_type from validated URLs
    if _BOARDDOCS_FINGERPRINT in (d.get("boarddocs_url") or "").lower():
        d["portal_type"] = "boarddocs"
    elif any(fp in (d.get("diligent_url") or "").lower() for fp in _DILIGENT_FINGERPRINTS):
        d["portal_type"] = "diligent"
    elif _BOARDBOOK_FINGERPRINT in (d.get("boardbook_url") or "").lower():
        d["portal_type"] = "boardbook"
    else:
        d["portal_type"] = None  # unknown / no portal — use wayback + ddg + direct only

    return d


def _fuzzy_match_district(query: str, names: list[str]) -> tuple[str | None, str]:
    """Match a --district query against CSV district names.

    Returns (matched_name, match_tier) where match_tier is one of:
      "exact", "substring", "word-prefix", or "" (no match).
    """
    q = query.lower().strip()

    # Tier 1: exact (case-insensitive)
    for name in names:
        if name.lower() == q:
            return name, "exact"

    # Tier 2: substring — query is contained within a CSV name
    substr_matches = [n for n in names if q in n.lower()]
    if substr_matches:
        # Prefer prefix matches, then shortest name
        prefix = [n for n in substr_matches if n.lower().startswith(q)]
        if prefix:
            best = min(prefix, key=len)
        else:
            best = min(substr_matches, key=len)
        return best, "substring"

    # Tier 3: word-prefix — each query word is a prefix of some CSV name word
    q_words = q.split()
    if q_words:
        for name in names:
            name_words = name.lower().split()
            if all(
                any(nw.startswith(qw) for nw in name_words)
                for qw in q_words
            ):
                return name, "word-prefix"

    return None, ""


def _load_districts_from_db(only: str | None = None) -> list[dict] | None:
    """Try loading districts from the unified DB table. Returns None on failure."""
    try:
        import os
        db_url = os.environ.get("DATABASE_URL")
        if not db_url:
            return None
        from storage.postgres_db import PostgresDB
        # create_tables=False — CLI never runs schema migrations (see _get_db)
        db = PostgresDB(db_url, create_tables=False)
        rows = db.get_districts_for_artemis(name=only if only else None)
        if not rows:
            return None if only else []
        districts = [_dna_check(r) for r in rows]
        logger.info("Loaded %d districts from DB", len(districts))
        return districts
    except Exception as exc:
        logger.warning("DB district load failed, falling back to CSV: %s", exc)
        return None


def _csv_district_names() -> list[str]:
    """Return all district names currently in the registry CSV."""
    names: list[str] = []
    try:
        with open(cfg.DISTRICTS_CSV, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                name = (row.get("district") or row.get("district_name") or "").strip()
                if name:
                    names.append(name)
    except FileNotFoundError:
        return []
    return names


def _csv_has_district(query: str) -> bool:
    """Case-insensitive check: does the CSV already list this district?

    Uses the same fuzzy matcher (`exact` / `substring` / `word-prefix`) as
    the regular load path so auto-discover doesn't append duplicates with
    a slightly different spelling.
    """
    if not query:
        return False
    matched, _tier = _fuzzy_match_district(query, _csv_district_names())
    return matched is not None


def _append_district_to_csv(discovered: dict) -> dict:
    """Append a discovered row to data/colorado_districts.csv.

    Returns the row dict written. Maps the discover_district output schema
    (which includes extra `cba_url` + `confidence` columns) to the CSV's
    10-column layout.
    """
    csv_path = cfg.DISTRICTS_CSV
    csv_row = {
        "district":      discovered.get("district", ""),
        "domain":        discovered.get("domain", ""),
        "boarddocs_url": discovered.get("boarddocs_url", ""),
        "diligent_url":  discovered.get("diligent_url", ""),
        "boardbook_url": discovered.get("boardbook_url", ""),
        "website_url":   discovered.get("website_url", ""),
        "portal_type":   discovered.get("portal_type", ""),
        "county":        discovered.get("county", ""),
        "coli_index":    discovered.get("coli_index", "100"),
        "hr_salary_url": discovered.get("hr_salary_url", ""),
    }

    # Read header from existing file so we never desync if columns get added
    with open(csv_path, "r", newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        header = next(reader, None)
    if not header:
        header = list(csv_row.keys())

    with open(csv_path, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=header, quoting=csv.QUOTE_MINIMAL)
        # Only write keys present in the actual header — extras get dropped silently
        writer.writerow({k: csv_row.get(k, "") for k in header})

    return csv_row


def _auto_discover_district(name: str) -> dict | None:
    """Run scripts/discover_district for `name` and, if confidence is high
    or medium, append to colorado_districts.csv. Returns the appended row
    on success; returns None (and prints to stderr) on low/none confidence
    or any failure.

    Intended for `--auto-discover`. Side effects: a single CSV row append
    on success. Logs the action to the artemis logger.
    """
    try:
        from scripts.discover_district import discover_district as _dd
        result = _dd(name) or {}
    except Exception as exc:  # noqa: BLE001
        # Network failure / import error: treat as confidence=none.
        print(
            f"[auto-discover] {name}: discovery failed ({type(exc).__name__}: {exc}) "
            f"— aborting. Run `python -m scripts.discover_district \"{name}\"` to debug.",
            file=sys.stderr,
        )
        return None

    confidence = (result.get("confidence") or "none").lower()
    if confidence not in ("high", "medium"):
        domain = result.get("domain") or "(none)"
        salary = result.get("hr_salary_url") or "(none)"
        cba = result.get("cba_url") or "(none)"
        print(
            f"[auto-discover] {name}: confidence={confidence!r} — refusing to "
            f"add to registry. Partial findings: domain={domain}  "
            f"salary={salary}  cba={cba}. Run `python -m scripts.discover_district "
            f"\"{name}\"` and add the row manually if the result is usable.",
            file=sys.stderr,
        )
        return None

    # Confidence is "high" or "medium" — write the row.
    result["district"] = name  # belt + suspenders; discover_district already sets this
    row = _append_district_to_csv(result)
    logger.info(
        "[auto-discover] %s: confidence=%s — appended to %s "
        "(domain=%s, salary=%s, cba=%s)",
        name, confidence, cfg.DISTRICTS_CSV,
        row.get("domain") or "(none)",
        row.get("hr_salary_url") or "(none)",
        result.get("cba_url") or "(none)",
    )
    return row


def _csv_paths_for_state(state: str | None) -> list[Path]:
    """Return the per-state CSV path(s) to read.

    `state=None` (default) returns the canonical CO CSV only — preserves
    backward compatibility with every existing caller.

    `state="DE"` returns just data/de_districts.csv (must exist).

    `state="all"` returns every data/*_districts.csv found, with CO first
    so its rows take precedence on name collisions.

    Multi-state was added 2026-05-01 once NCES import landed; without
    this, NCES per-state CSVs sat unused outside the wayback queue.
    """
    # Existing tests monkey-patch cfg.DISTRICTS_CSV with a string. Coerce
    # to Path so callers work with either form.
    csv_path = Path(cfg.DISTRICTS_CSV) if not isinstance(cfg.DISTRICTS_CSV, Path) else cfg.DISTRICTS_CSV
    data_dir = csv_path.parent
    if not state:
        return [csv_path]
    if state.lower() == "all":
        # Glob then sort with colorado first
        all_csvs = sorted(data_dir.glob("*_districts.csv"))
        co = [p for p in all_csvs if p.name.startswith("colorado_")]
        rest = [p for p in all_csvs if not p.name.startswith("colorado_")]
        return (co + rest) or [csv_path]
    # Normalize: lowercase and replace spaces with underscores
    state_slug = state.lower().replace(" ", "_")
    candidate = data_dir / f"{state_slug}_districts.csv"
    if not candidate.exists():
        logger.warning("--state %s: %s not found, falling back to CO", state, candidate)
        return [csv_path]
    return [candidate]


def _load_districts_from_csv(
    only: str | None = None,
    *,
    state: str | None = None,
) -> list[dict]:
    """Load districts from CSV file(s) (fallback when DB unavailable).

    `state` selects which per-state CSV(s) to read. None (default) means
    Colorado only; "all" means every data/*_districts.csv merged; a
    specific 2-letter code reads that state's CSV.
    """
    all_rows: list[tuple[str, dict, str]] = []  # (name, row, source_state)
    seen_names: set[str] = set()
    for csv_path in _csv_paths_for_state(state):
        # Derive state code from filename (colorado_districts.csv → CO,
        # de_districts.csv → DE, etc.). 2-letter codes get uppercased.
        state_code = csv_path.stem.replace("_districts", "")
        if len(state_code) == 2:
            state_code = state_code.upper()
        elif state_code == "colorado":
            state_code = "CO"
        try:
            with open(csv_path, newline="", encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    name = (row.get("district") or row.get("district_name") or "").strip()
                    if not name or name in seen_names:
                        continue
                    seen_names.add(name)
                    all_rows.append((name, row, state_code))
        except FileNotFoundError:
            logger.warning("CSV not found: %s", csv_path)
            continue

    if only:
        all_names = [name for name, _r, _s in all_rows]
        matched_name, tier = _fuzzy_match_district(only, all_names)
        if matched_name:
            if tier != "exact":
                logger.info("--district fuzzy match (%s): '%s' → '%s'", tier, only, matched_name)
            all_rows = [(n, r, s) for n, r, s in all_rows if n == matched_name]
        else:
            logger.warning("--district: no match for '%s' in %d districts", only, len(all_names))
            return []

    districts = []
    for name, row, state_code in all_rows:
        d = {
            "name": name,
            "domain": row.get("domain", "").strip(),
            "boarddocs_url": row.get("boarddocs_url", "").strip(),
            "diligent_url": row.get("diligent_url", "").strip(),
            "boardbook_url": row.get("boardbook_url", "").strip(),
            "website_url": row.get("website_url", "").strip(),
            "hr_salary_url": row.get("hr_salary_url", "").strip(),
            "state": state_code,
        }
        districts.append(_dna_check(d))
    return districts


def load_districts(
    only: str | None = None,
    *,
    state: str | None = None,
) -> list[dict]:
    """Load districts from DB (preferred) with CSV fallback.

    `state` (added 2026-05-01) selects per-state CSV when DB lookup
    misses — None reads the canonical Colorado CSV (backward compat),
    "all" merges every data/*_districts.csv, "DE"/"RI"/etc. reads that
    state's CSV. Has no effect on the DB path (DB is single-state for
    now); when multi-state DB support lands we'll thread state through
    `get_districts_for_artemis()`.
    """
    # Try DB first — unified source of truth
    districts = _load_districts_from_db(only)
    if districts is not None:
        # DB returned results (or empty list for no-match) — apply fuzzy match
        if only and not districts:
            # DB had no exact match; try fuzzy on CSV
            return _load_districts_from_csv(only, state=state)
        # If state was explicitly set and DB came back empty for that
        # filter (DB is CO-only currently), fall back to per-state CSV.
        if state and not districts:
            return _load_districts_from_csv(only, state=state)
        return districts
    # DB unavailable — fall back to CSV
    return _load_districts_from_csv(only, state=state)


# ---------------------------------------------------------------------------
# Per-district runner
# ---------------------------------------------------------------------------

def run_district(d: dict, manifest: Manifest, scrapers: list[str],
                 dry_run: bool, vault_root: Path = None) -> dict:
    """Run all scrapers for one district via a unified Scout → Score → Download pipeline.

    Phase 1 (Scout): every scraper calls discover() and returns candidate URLs.
    Phase 2 (Score): unified scorer evaluates every candidate from every source.
    Phase 3 (Download): only candidates scoring ≥ MIN_DOWNLOAD_SCORE enter the Vault.

    Candidates below MIN_DOWNLOAD_SCORE are logged as [DISCARDED_NOISE] so you can
    see exactly what was found but filtered out.
    """
    import requests as _req
    from artemis.utils import scorer, safe_slug
    from artemis.utils.downloader import download_pdf, SessionBudgetExceeded, is_budget_exceeded
    from artemis.utils.logger import log_error as _log_error

    name = d["name"]
    _vault_root = vault_root or cfg.VAULT_ROOT

    if dry_run:
        logger.info("DRY RUN [%s] — would run scrapers: %s", name, ", ".join(scrapers))
        return {s: {"downloaded": 0, "errors": 0, "best_score": 0} for s in scrapers}

    # Domain reachability sniff. If the CSV website_url is dead, try to
    # auto-correct via discover_district before scouting (so the run uses
    # a working domain instead of returning zero). Swap is in-memory only —
    # CSV is not auto-written.
    if not _check_domain_reachable(name, d.get("website_url", "")):
        _try_auto_correct_domain(d)

    # Filter out admin-disabled scrapers up front so the per-scraper blocks
    # don't have to repeat the check.
    _disabled = _disabled_scrapers_for(name)
    if _disabled:
        kept = [s for s in scrapers if s.lower() not in _disabled]
        skipped = [s for s in scrapers if s.lower() in _disabled]
        for s in skipped:
            logger.info("Skipping %s for %s (admin-disabled)", s, name)
            _record_source_run(name, s, status="skipped",
                               error_message="admin-disabled")
        scrapers = kept

    session = _req.Session()

    # ─────────────────────────────────────────────────────────────────────────
    # Phase 1: Scout — collect ALL candidates from ALL scrapers into one pool
    # Intra-district parallelism: scouts execute concurrently via ThreadPoolExecutor
    # (exploiting per-host rate-limit independence)
    # ─────────────────────────────────────────────────────────────────────────
    all_candidates: list[dict] = []
    portal_type = d.get("portal_type")  # set by _dna_check() in load_districts()

    # ─ Adaptive source ladder: reorder scrapers by historical yield ─
    from artemis.utils.source_ladder import build_adaptive_ladder, check_gap_covered
    gap_target_years = d.get("_gap_target_years") or []
    ordered_scrapers, _yields = build_adaptive_ladder(scrapers, _get_db(), name)

    # Build list of scout tasks (source_name, discover_fn, args) for parallel execution
    # Tasks are built in adaptive ladder order so high-yield sources run first
    scout_tasks: list[tuple[str, callable, tuple]] = []

    # ── Board portal scrapers — run ONLY the portal that matches portal_type ──
    # This prevents firing BoardDocs for Diligent districts (and vice versa),
    # which caused 404s when the wrong scraper hit the wrong URL.

    if "boarddocs" in ordered_scrapers and portal_type == "boarddocs" and d.get("boarddocs_url"):
        from artemis.scrapers import boarddocs as _bd_mod
        scout_tasks.append(("boarddocs", _run_scout, (name, "boarddocs", _bd_mod.discover, name, d["boarddocs_url"], session)))

    if "diligent" in ordered_scrapers and portal_type == "diligent" and d.get("diligent_url"):
        from artemis.scrapers import diligent as _dl_mod
        scout_tasks.append(("diligent", _run_scout, (name, "diligent", _dl_mod.discover, name, d["diligent_url"], session)))

    if "boardbook" in ordered_scrapers and portal_type == "boardbook" and d.get("boardbook_url"):
        from artemis.scrapers import boardbook as _bb_mod
        scout_tasks.append(("boardbook", _run_scout, (name, "boardbook", _bb_mod.discover, name, d["boardbook_url"], session)))

    if portal_type is None and any(
        d.get(k) for k in ("boarddocs_url", "diligent_url", "boardbook_url")
    ):
        logger.warning(
            "[%s] portal_type=None — no board portal URL matched a known fingerprint; "
            "skipping all board portal scrapers",
            name,
        )

    if "wayback" in ordered_scrapers and d.get("domain"):
        from artemis.scrapers import wayback as _wb_mod
        # Gap-aware mode (Tier 2): if the orchestrator stamped target
        # years on the district dict (via --gap-aware in main()), route
        # through discover_per_year so we get year-specific deep scouts
        # instead of the single multi-year query.
        gap_years = d.get("_gap_target_years") or []
        if gap_years:
            logger.info("[%s] gap-aware wayback targeting years: %s",
                        name, gap_years)
            scout_tasks.append(
                ("wayback", _run_scout,
                 (name, "wayback", _wb_mod.discover_per_year, name, d["domain"], list(gap_years)))
            )
        else:
            scout_tasks.append(
                ("wayback", _run_scout, (name, "wayback", _wb_mod.discover, name, d["domain"]))
            )

    if "ddg" in ordered_scrapers and d.get("domain"):
        from artemis.scrapers import ddg_search as _ddg_mod
        scout_tasks.append(("ddg", _run_scout, (name, "ddg", _ddg_mod.discover, name, d["domain"])))

    if "bing" in ordered_scrapers and d.get("domain"):
        from artemis.scrapers import bing_search as _bing_mod
        scout_tasks.append(("bing", _run_scout, (name, "bing", _bing_mod.discover, name, d["domain"])))

    if "direct" in ordered_scrapers and d.get("website_url"):
        hr_url = d.get("hr_salary_url") or d["website_url"]
        scout_tasks.append(
            ("direct", _direct_scout_with_auto_url_retry, (name, d["website_url"], session, hr_url))
        )

    if "nctq" in ordered_scrapers:
        from artemis.scrapers import nctq as _nctq_mod
        scout_tasks.append(("nctq", _run_scout, (name, "nctq", _nctq_mod.discover, name, session)))

    if "union_associations" in ordered_scrapers:
        from artemis.scrapers import union_associations as _ua_mod
        scout_tasks.append(("union_associations", _run_scout, (name, "union_associations", _ua_mod.discover, name, session)))

    if "google_drive" in ordered_scrapers and (d.get("drive_url") or d.get("drive_folder_url")):
        # Optional channel — only fires when the registry has a Drive URL
        # for this district. Most don't; Weld RE-4 is the canonical case.
        drive_url = d.get("drive_url") or d.get("drive_folder_url")
        from artemis.scrapers import google_drive_public as _gd_mod
        scout_tasks.append(
            ("google_drive", _run_scout, (name, "google_drive", _gd_mod.discover, name, drive_url, session))
        )

    if "news_search" in ordered_scrapers:
        from artemis.scrapers import news_search as _ns_mod
        scout_tasks.append(("news_search", _run_scout, (name, "news_search", _ns_mod.discover, name, session)))

    if "casb_wayback" in ordered_scrapers:
        from artemis.scrapers import casb_wayback as _cw_mod
        scout_tasks.append(("casb_wayback", _run_scout, (name, "casb_wayback", _cw_mod.discover, name, session)))

    if "propublica_990" in ordered_scrapers:
        from artemis.scrapers import propublica_990 as _pp_mod
        scout_tasks.append(("propublica_990", _run_scout, (name, "propublica_990", _pp_mod.discover, name, session)))

    if "cde_transparency" in ordered_scrapers:
        from artemis.scrapers import cde_transparency as _cde_mod
        scout_tasks.append(("cde_transparency", _run_scout, (name, "cde_transparency", _cde_mod.discover, name, session)))

    # ── Execute scouts in parallel via ThreadPoolExecutor (intra-district parallelism) ──
    # scouts are ordered by adaptive ladder (high-yield first)
    if scout_tasks:
        from artemis.scrapers.scout_pool import ScoutPool
        pool = ScoutPool(max_workers=cfg.SCOUT_MAX_WORKERS, timeout_s=cfg.SCOUT_TIMEOUT_S)
        all_candidates, timing_info = pool.scout_all(name, scout_tasks)

        # ─ Adaptive stop: check if all gap target years are covered ─
        if gap_target_years and check_gap_covered(all_candidates, gap_target_years):
            logger.info(
                "[%s] Scout: all gap years %s covered — early exit possible "
                "(completed %d/%d scouts in %.1fs wall-time)",
                name, gap_target_years, len(scout_tasks), len(ordered_scrapers),
                timing_info["wall_time_s"]
            )

        logger.info(
            "[%s] Scout phase complete: %d sources (ordered by yield), %d total candidates, %.1fs wall-time",
            name, len(scout_tasks), len(all_candidates), timing_info["wall_time_s"]
        )
    else:
        logger.info("[%s] Scout phase complete: 0 scouts enabled", name)

    # ─────────────────────────────────────────────────────────────────────────
    # Phase 2: Score — every lead passes through the scorer
    # Phase 3: Download — sorted by score descending so highest-value PDFs
    #          download first before the session budget is consumed
    # ─────────────────────────────────────────────────────────────────────────
    counts: dict[str, dict] = {}
    seen_urls: set[str] = set()
    best_overall = 0

    # Score all candidates first, then sort by score descending
    scored: list[tuple[int, dict]] = []
    borderline: list[tuple[int, dict]] = []  # gray zone for LLM review

    from artemis.utils.llm_scorer import LLM_FLOOR
    from artemis.utils.garbage_filter import is_garbage

    garbage_dropped = 0

    for cand in all_candidates:
        url = cand.get("url", "")
        if not url:
            continue
        # Cross-channel dedup (Tier 2): canonicalize before adding to
        # seen_urls so the same PDF returned by direct_crawl + wayback
        # + DDG with different query-string variants isn't downloaded
        # three times. Drop fragments + tracking query params.
        canonical = _canonicalize_url(url)
        if canonical in seen_urls:
            continue
        seen_urls.add(canonical)

        source = cand.get("source", "unknown")
        if source not in counts:
            counts[source] = {"downloaded": 0, "errors": 0, "best_score": 0}

        # Cheap pre-filter (Tier 1.5) — drop obvious noise before invoking
        # the full scorer + content-verify pipeline. Saves the per-PDF
        # download + pdftotext + maybe-OCR cost on candidates whose only
        # signal is a generic agenda/minutes/policy/handbook keyword.
        gv = is_garbage(
            url=url,
            filename=cand.get("filename", ""),
            title=cand.get("title", ""),
            snippet=cand.get("snippet", ""),
        )
        if not gv.keep:
            garbage_dropped += 1
            logger.debug(
                "[%s] [GARBAGE_DROP] %s — %s",
                name, (cand.get("title") or url)[:80], gv.reason,
            )
            continue

        s = scorer.score(
            url,
            filename=cand.get("filename", ""),
            title=cand.get("title", ""),
            snippet=cand.get("snippet", ""),
            district=name,
            year=cand.get("year", ""),
        )

        if s >= cfg.MIN_DOWNLOAD_SCORE:
            scored.append((s, cand))
        elif s >= LLM_FLOOR:
            borderline.append((s, cand))
        else:
            logger.info("[%s] [DISCARDED_NOISE] %s score=%d: %s",
                        name, source.upper(), s, (cand.get("title") or url)[:80])

    # ── Phase 2.5: LLM Sidecar — review borderline candidates ────────────
    # Candidates scoring in [LLM_FLOOR, MIN_DOWNLOAD_SCORE) get a Gemini Flash
    # review. Promoted candidates are added to the scored list.
    if borderline:
        logger.info("[%s] %d borderline candidates (score %d-%d) → LLM review",
                    name, len(borderline), LLM_FLOOR, cfg.MIN_DOWNLOAD_SCORE - 1)
        try:
            from artemis.utils.llm_scorer import review_borderline
            promoted = review_borderline(borderline, name, cfg.MIN_DOWNLOAD_SCORE)
            scored.extend(promoted)
            counts.setdefault("llm_sidecar", {
                "reviewed": len(borderline),
                "promoted": len(promoted),
            })
        except Exception as exc:
            logger.warning("[%s] LLM sidecar error (non-fatal): %s", name, exc)

    # Sort by score descending — highest-value PDFs download first
    scored.sort(key=lambda x: x[0], reverse=True)
    logger.info("[%s] %d candidates passed scoring (sorted by priority)", name, len(scored))

    for s, cand in scored:
        if is_budget_exceeded():
            logger.warning("[%s] Session budget exceeded — skipping remaining candidates", name)
            break

        url    = cand.get("url", "")
        source = cand.get("source", "unknown")

        best_overall = max(best_overall, s)
        counts[source]["best_score"] = max(counts[source]["best_score"], s)
        logger.info("[%s] [%s_FOUND] score=%d  %s",
                    name, source.upper(), s, (cand.get("title") or url)[:80])

        # SchoolWires/Centricity viewer — blocks all direct downloads
        if any(p in url for p in ("PageType=3", "/Centricity/", "schoolwires.net")):
            logger.warning("[%s] [SKIPPED_SCHOOLWIRES] manual download required: %s",
                           name, url[:120])
            counts[source]["schoolwires_skipped"] = counts[source].get("schoolwires_skipped", 0) + 1
            counts[source].setdefault("schoolwires_titles", []).append(
                (cand.get("title") or url)[:80]
            )
            continue

        dest_dir = _vault_root / safe_slug(name) / source
        try:
            # Extract metadata from LLM sidecar output, if available
            llm_metadata = cand.get("_llm_metadata", {})
            ok = download_pdf(
                url=url,
                district=name,
                source=source,
                dest_dir=dest_dir,
                manifest=manifest,
                date_str=cand.get("year", "unknown"),
                session=session,
                title=cand.get("title", ""),
                effective_date=llm_metadata.get("effective_date", ""),
                amendment_date=llm_metadata.get("amendment_date", ""),
                union_name=llm_metadata.get("union_name", ""),
                negotiation_date=llm_metadata.get("negotiation_date", ""),
                school_year_meta=llm_metadata.get("school_year", ""),
                document_type=llm_metadata.get("document_type", ""),
                has_stipends=bool(llm_metadata.get("has_stipends", False)),
                has_lanes=bool(llm_metadata.get("has_lanes", False)),
                is_draft=bool(llm_metadata.get("is_draft", False)),
            )
            if ok:
                counts[source]["downloaded"] += 1
        except SessionBudgetExceeded:
            logger.warning("[%s] Session budget exceeded — stopping downloads for this district", name)
            break
        except Exception as exc:
            _log_error(logger, name, source, url, str(exc))
            counts[source]["errors"] += 1

        # Log high-confidence hits but keep scoring — user wants multiple
        # PDFs per district, not just the first good one.  The download budget
        # (MAX_SESSION_MB) and manifest dedup provide natural caps.
        if best_overall >= cfg.INSTANT_WIN_SCORE and counts[source]["downloaded"] == 1:
            logger.info("[%s] HIGH CONFIDENCE (score=%d) — continuing to find more options", name, best_overall)

    # Freshness stamp — if we downloaded any PDFs, mark the district as
    # successfully harvested so --skip-fresh can skip it on the next run.
    total_downloaded = sum(c.get("downloaded", 0) for c in counts.values())
    if total_downloaded > 0:
        _db = _get_db()
        if _db is not None:
            try:
                _db.mark_artemis_success(name)
            except Exception as exc:
                logger.warning("[%s] mark_artemis_success failed: %s", name, exc)

    return counts


# ---------------------------------------------------------------------------
# Web UI runner — discovery + scoring only (no downloads)
# ---------------------------------------------------------------------------

def run_district_for_web(
    d: dict,
    scrapers: list[str],
    target_years: list[int] | None = None,
    progress_cb=None,
    result_cb=None,
) -> dict:
    """Run all scrapers for one district — discovery + scoring only (no downloads).

    Designed for the admin UI.  Same Scout → Score pipeline as run_district()
    but instead of downloading PDFs it calls result_cb() for each candidate
    that passes MIN_DOWNLOAD_SCORE so the web frontend can render cards.

    Args:
        d: district dict from load_districts() (with portal_type set by _dna_check)
        scrapers: list of scraper names to run
        target_years: override config.TARGET_YEARS for this run (optional)
        progress_cb: called with (msg: str) at each scraper phase
        result_cb: called with (candidate_dict) for each scored result
    Returns:
        {"total_candidates": int, "scored_candidates": int, "best_score": int}
    """
    import requests as _req
    from artemis.utils import scorer

    name = d["name"]

    # Domain reachability sniff with NCES+discover_district fallback.
    # NCES Common Core of Data seeds the registry but website data has a
    # 12-18 month lag — district mergers, domain migrations, etc. drift
    # the static record from reality. The CLI path does this at line 645;
    # mirror here so the web UI gets the same correction.
    if not _check_domain_reachable(name, d.get("website_url", "")):
        _try_auto_correct_domain(d)

    # Filter out admin-disabled scrapers.
    _disabled = _disabled_scrapers_for(name)
    if _disabled:
        kept = [s for s in scrapers if s.lower() not in _disabled]
        for s in scrapers:
            if s.lower() in _disabled:
                logger.info("Skipping %s for %s (admin-disabled)", s, name)
                _record_source_run(name, s, status="skipped",
                                   error_message="admin-disabled")
        scrapers = kept

    session = _req.Session()
    _progress = progress_cb or (lambda msg: None)
    _result = result_cb or (lambda c: None)

    # Web UI uses a lower threshold than CLI — the user is actively reviewing
    # results, so we surface more candidates rather than applying bulk-download
    # precision. CLI gate = 250; web gate = 100. Both defined in artemis/config.py.
    _WEB_MIN_SCORE = cfg.WEB_DISCOVER_MIN_SCORE

    # ── Phase 1: Scout — collect ALL candidates ──
    all_candidates: list[dict] = []
    portal_type = d.get("portal_type")

    # NCTQ runs FIRST — fast, no rate limiting
    if "nctq" in scrapers:
        _progress(f"[{name}] Scout: NCTQ")
        logger.info("[%s] ── Scout: NCTQ (priority) ─────────────────", name)
        from artemis.scrapers import nctq as _nctq_mod
        all_candidates.extend(_run_scout(name, "nctq", _nctq_mod.discover, name, session))

    # Board portal scrapers
    if "boarddocs" in scrapers and portal_type == "boarddocs" and d.get("boarddocs_url"):
        _progress(f"[{name}] Scout: BoardDocs")
        logger.info("[%s] ── Scout: BoardDocs ─────────────────────", name)
        from artemis.scrapers import boarddocs as _bd_mod
        all_candidates.extend(_run_scout(name, "boarddocs", _bd_mod.discover, name, d["boarddocs_url"], session))

    if "diligent" in scrapers and portal_type == "diligent" and d.get("diligent_url"):
        _progress(f"[{name}] Scout: Diligent")
        logger.info("[%s] ── Scout: Diligent ──────────────────────", name)
        from artemis.scrapers import diligent as _dl_mod
        all_candidates.extend(_run_scout(name, "diligent", _dl_mod.discover, name, d["diligent_url"], session))

    if "boardbook" in scrapers and portal_type == "boardbook" and d.get("boardbook_url"):
        _progress(f"[{name}] Scout: BoardBook")
        logger.info("[%s] ── Scout: BoardBook ─────────────────────", name)
        from artemis.scrapers import boardbook as _bb_mod
        all_candidates.extend(_run_scout(name, "boardbook", _bb_mod.discover, name, d["boardbook_url"], session))

    if "wayback" in scrapers and d.get("domain"):
        _progress(f"[{name}] Scout: Wayback Machine")
        logger.info("[%s] ── Scout: Wayback ───────────────────────", name)
        from artemis.scrapers import wayback as _wb_mod
        if target_years:
            # Per-year CDX iteration — fans out one narrow query per target
            # year so historical snapshots aren't crowded out by recency-biased
            # scoring in a single multi-year query. Codified from the manual
            # `curl?from=…&to=…` pattern (Artemis v2 #2).
            all_candidates.extend(
                _run_scout(
                    name, "wayback",
                    _wb_mod.discover_per_year,
                    name, d["domain"], list(target_years),
                )
            )
        else:
            all_candidates.extend(_run_scout(name, "wayback", _wb_mod.discover, name, d["domain"]))

    if "ddg" in scrapers and d.get("domain"):
        _progress(f"[{name}] Scout: DuckDuckGo")
        logger.info("[%s] ── Scout: DDG ────────────────────────────", name)
        from artemis.scrapers import ddg_search as _ddg_mod
        all_candidates.extend(_run_scout(name, "ddg", _ddg_mod.discover, name, d["domain"]))

    if "bing" in scrapers and d.get("domain"):
        _progress(f"[{name}] Scout: Bing")
        logger.info("[%s] ── Scout: Bing ───────────────────────────", name)
        from artemis.scrapers import bing_search as _bing_mod
        all_candidates.extend(_run_scout(name, "bing", _bing_mod.discover, name, d["domain"]))

    if "direct" in scrapers and d.get("website_url"):
        _progress(f"[{name}] Scout: Direct Crawl")
        logger.info("[%s] ── Scout: Direct ────────────────────────", name)
        from artemis.scrapers import direct_crawl as _dc_mod
        hr_url = d.get("hr_salary_url") or d["website_url"]
        all_candidates.extend(_run_scout(name, "direct", _dc_mod.discover, name, d["website_url"], session, hr_url))

    if "union_associations" in scrapers:
        _progress(f"[{name}] Scout: Union Associations")
        logger.info("[%s] ── Scout: Union Associations ──────────", name)
        from artemis.scrapers import union_associations as _ua_mod
        all_candidates.extend(_run_scout(name, "union_associations", _ua_mod.discover, name, session))

    if "google_drive" in scrapers and (d.get("drive_url") or d.get("drive_folder_url")):
        drive_url = d.get("drive_url") or d.get("drive_folder_url")
        _progress(f"[{name}] Scout: Google Drive")
        logger.info("[%s] ── Scout: Google Drive ────────────────", name)
        from artemis.scrapers import google_drive_public as _gd_mod
        all_candidates.extend(
            _run_scout(name, "google_drive", _gd_mod.discover, name, drive_url, session),
        )

    if "news_search" in scrapers:
        _progress(f"[{name}] Scout: News Search")
        from artemis.scrapers import news_search as _ns_mod
        all_candidates.extend(_run_scout(name, "news_search", _ns_mod.discover, name, session))

    if "casb_wayback" in scrapers:
        _progress(f"[{name}] Scout: CASB Wayback")
        from artemis.scrapers import casb_wayback as _cw_mod
        all_candidates.extend(_run_scout(name, "casb_wayback", _cw_mod.discover, name, session))

    if "propublica_990" in scrapers:
        _progress(f"[{name}] Scout: ProPublica 990")
        from artemis.scrapers import propublica_990 as _pp_mod
        all_candidates.extend(_run_scout(name, "propublica_990", _pp_mod.discover, name, session))

    if "cde_transparency" in scrapers:
        _progress(f"[{name}] Scout: CDE Transparency")
        from artemis.scrapers import cde_transparency as _cde_mod
        all_candidates.extend(_run_scout(name, "cde_transparency", _cde_mod.discover, name, session))

    logger.info("[%s] Scout complete: %d total candidates", name, len(all_candidates))

    # ── Phase 2: Score — no downloads, just score and emit results ──
    _progress(f"[{name}] Scoring {len(all_candidates)} candidates...")
    seen_urls: set[str] = set()
    best_overall = 0
    scored_count = 0

    from artemis.utils.llm_scorer import LLM_FLOOR
    from artemis.utils.garbage_filter import is_garbage
    scored_list: list[tuple[int, dict]] = []
    borderline: list[tuple[int, dict]] = []

    for cand in all_candidates:
        url = cand.get("url", "")
        source = cand.get("source", "unknown")

        if not url:
            continue
        canonical = _canonicalize_url(url)
        if canonical in seen_urls:
            continue
        seen_urls.add(canonical)

        # Cheap pre-filter (Tier 1.5) — drop obvious noise before scoring.
        gv = is_garbage(
            url=url,
            filename=cand.get("filename", ""),
            title=cand.get("title", ""),
            snippet=cand.get("snippet", ""),
        )
        if not gv.keep:
            logger.debug("[%s] [GARBAGE_DROP] %s — %s",
                         name, (cand.get("title") or url)[:80], gv.reason)
            continue

        s = scorer.score(
            url,
            filename=cand.get("filename", ""),
            title=cand.get("title", ""),
            snippet=cand.get("snippet", ""),
            district=name,
            year=cand.get("year", ""),
        )

        # NCTQ is a curated salary/CBA-only database — never discard it.
        if source == "nctq" or s >= _WEB_MIN_SCORE:
            scored_list.append((s, cand))
        elif s >= LLM_FLOOR:
            borderline.append((s, cand))
        else:
            logger.info("[%s] [DISCARDED_NOISE] %s score=%d: %s",
                        name, source.upper(), s, (cand.get("title") or url)[:80])

    # ── Phase 2.5: LLM Sidecar for web UI ────────────────────────────────
    if borderline:
        _progress(f"[{name}] LLM reviewing {len(borderline)} borderline candidates...")
        try:
            from artemis.utils.llm_scorer import review_borderline
            promoted = review_borderline(borderline, name, _WEB_MIN_SCORE)
            scored_list.extend(promoted)
        except Exception as exc:
            logger.warning("[%s] LLM sidecar error (non-fatal): %s", name, exc)

    for s, cand in scored_list:
        url = cand.get("url", "")
        source = cand.get("source", "unknown")
        best_overall = max(best_overall, s)
        scored_count += 1
        logger.info("[%s] [%s_FOUND] score=%d  %s",
                    name, source.upper(), s, (cand.get("title") or url)[:80])

        url_lower = url.lower()
        is_pdf = (
            url_lower.rstrip("/").endswith(".pdf")
            or "pdf" in url_lower
            or "/dmsview/" in url_lower  # NCTQ serves PDFs via dmsView
        )
        _result({
            "url": url,
            "title": cand.get("title", ""),
            "score": s,
            "source": source,
            "year": cand.get("year", ""),
            "filename": cand.get("filename", ""),
            "is_pdf": is_pdf,
        })

    _progress(f"[{name}] Done — {scored_count} PDFs scored above threshold")

    return {
        "total_candidates": len(all_candidates),
        "scored_candidates": scored_count,
        "best_score": best_overall,
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Artemis — bulk K-12 salary/CBA PDF acquisition"
    )
    parser.add_argument(
        "--district", metavar="NAME",
        help="Run only this district (fuzzy match: exact, substring, or word-prefix)",
    )
    parser.add_argument(
        "--scrapers", nargs="+",
        choices=["boarddocs", "diligent", "boardbook", "wayback", "ddg", "bing",
                 "direct", "nctq", "union_associations", "html_render", "google_drive",
                 "news_search", "casb_wayback", "propublica_990", "cde_transparency"],
        default=["boarddocs", "diligent", "boardbook", "wayback", "ddg", "bing",
                 "direct", "nctq", "union_associations", "html_render", "google_drive",
                 "news_search", "casb_wayback", "propublica_990", "cde_transparency"],
        help="Which scrapers to run (default: all; bing gracefully skips if no API key)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Print what would be scraped without downloading",
    )
    parser.add_argument(
        "--skip-fresh", action="store_true",
        help="Skip districts whose last_artemis_success_at is within 60 days. "
             "Districts rarely update salary schedules mid-year; this avoids "
             "redundant crawls. Default: run everything.",
    )
    parser.add_argument(
        "--stage", action="store_true",
        help="After download phase, push CONFIRMED PDFs to the OneBoard wizard "
             "import endpoints so they land as status='staged' for human review. "
             "Requires BASE_URL + ADMIN_API_KEY env vars. Refuses to overwrite "
             "any (district, year) where status is already active or archived.",
    )
    parser.add_argument(
        "--auto-discover", action="store_true",
        help="If --district names a district NOT in colorado_districts.csv, "
             "run scripts/discover_district to find its URLs and append a "
             "registry row before scouting. Aborts with exit 1 if discovery "
             "returns confidence in (low, none). Requires --district.",
    )
    parser.add_argument(
        "--gap-aware", action=argparse.BooleanOptionalAction, default=True,
        help="Detect missing-year gaps in salary_rules for the targeted "
             "district(s) and pass them to wayback.discover_per_year as "
             "target_years — if a district has 2019/2021/2022 but missing "
             "2020, this triggers a year-targeted deep search for that gap. "
             "Default: on (without it Artemis re-harvests covered years); "
             "use --no-gap-aware to disable. Quietly skipped when "
             "DATABASE_URL is unset.",
    )
    parser.add_argument(
        "--state", default="colorado",
        help="Per-state district CSV selector. Default 'colorado' reads "
             "data/colorado_districts.csv. 'DE' / 'RI' / etc. reads "
             "data/{state}_districts.csv. 'all' merges every "
             "data/*_districts.csv (CO first, dedup by name). Required "
             "for non-CO state runs after the NCES import landed.",
    )
    args = parser.parse_args(argv)

    if args.auto_discover and not args.district:
        parser.error("--auto-discover requires --district NAME")

    # Setup output directories and logger
    cfg.VAULT_ROOT.mkdir(parents=True, exist_ok=True)
    log = setup_logger(cfg.ERROR_LOG_PATH)
    manifest = Manifest(cfg.MANIFEST_PATH)

    # ─── --auto-discover: unknown-district acquisition ────────────────────
    # Must happen BEFORE load_districts() so the new row exists when we read.
    if args.auto_discover:
        if _csv_has_district(args.district):
            # Already in the registry — silent no-op so this flag is safe to
            # always pass in scripts. Normal load path takes over below.
            pass
        else:
            row = _auto_discover_district(args.district)
            if row is None:
                # _auto_discover_district already wrote a clear message to
                # stderr — no need to log twice.
                sys.exit(1)
            # Use the canonical name we just wrote so the loader matches
            # exact-tier instead of fuzzy. Discovery normalizes spelling.
            args.district = row.get("district") or args.district

    # Initialize persistent URL blacklist — skips URLs that have permanently
    # failed (404/403) on previous runs instead of retrying them every time
    from artemis.utils.blacklist import Blacklist
    from artemis.utils.downloader import set_blacklist
    blacklist = Blacklist(cfg.VAULT_ROOT)
    set_blacklist(blacklist)
    log.info("Blacklist: %d permanently failed URLs", len(blacklist))

    log.info("=" * 60)
    log.info("Artemis — OneBoard K12 Bulk PDF Acquisition")
    log.info("Vault:    %s", cfg.VAULT_ROOT)
    log.info("Manifest: %s", cfg.MANIFEST_PATH)
    log.info("State:    %s", args.state)
    log.info("Scrapers: %s", ", ".join(args.scrapers))
    log.info("Gate:     MIN_DOWNLOAD_SCORE=%d", cfg.MIN_DOWNLOAD_SCORE)
    log.info("=" * 60)

    # Convert "colorado" default to None for backward compatibility with existing CSV logic
    # load_districts(state=None) reads colorado_districts.csv exclusively
    # load_districts(state="colorado") also reads colorado_districts.csv (same behavior)
    # But we normalize to None to maintain the original contract
    state = None if args.state == "colorado" else args.state

    # Auto-download missing per-state CSV if needed
    if state and state.lower() != "all":
        from artemis.utils.nces_downloader import fetch_nces_districts
        # Normalize state name to filesystem-safe format (spaces → underscores)
        state_slug = state.lower().replace(" ", "_")
        csv_path = Path("data") / f"{state_slug}_districts.csv"
        if not csv_path.exists():
            log.info("Districts CSV not found for %s, auto-generating...", state)
            if fetch_nces_districts(state, csv_path):
                log.info("Successfully created %s", csv_path)
            else:
                log.error("Failed to auto-generate districts for state %s", state)
                sys.exit(1)

    districts = load_districts(only=args.district, state=state)
    if not districts:
        log.error("No districts found. Check %s", cfg.DISTRICTS_CSV)
        sys.exit(1)

    # ── Gap-aware target years (Tier 2 active gap-hunter) ────────────────
    # Gap-aware is on by default: query DB per district for missing-year
    # gaps in salary_rules and stamp them onto the district dict. The
    # wayback scout reads d["_gap_target_years"] and routes through
    # per-year discovery for those gaps.
    if args.gap_aware:
        _db = _get_db()
        if _db is None:
            # Default-on without a DB (local one-off harvests) is normal —
            # skip quietly rather than warn.
            log.info("gap-aware: no database available — skipping gap analysis")
        else:
            from artemis.utils.gap_hunter import gap_aware_target_years
            for d in districts:
                try:
                    years = gap_aware_target_years(_db, d["name"])
                except Exception as exc:
                    log.warning("[%s] gap detection failed: %s", d["name"], exc)
                    years = []
                if years:
                    d["_gap_target_years"] = years
                    log.info("[%s] gap years queued: %s", d["name"], years)

    # Optional freshness filter — skip districts harvested in the last 60 days.
    if args.skip_fresh:
        from datetime import datetime, timedelta, timezone
        cutoff = datetime.now(timezone.utc) - timedelta(days=60)
        _db = _get_db()
        if _db is not None:
            kept: list[dict] = []
            for d in districts:
                try:
                    last = _db.get_last_artemis_success(d["name"])
                except Exception:
                    last = None
                if last is not None:
                    # Coerce naive datetime to UTC-aware for comparison
                    last_aware = last if last.tzinfo else last.replace(tzinfo=timezone.utc)
                    if last_aware >= cutoff:
                        log.info("[%s] Skipping (last success %s — within 60d)",
                                 d["name"], last_aware.isoformat())
                        continue
                kept.append(d)
            districts = kept

    log.info("Districts: %d", len(districts))

    # ── Gap-aware prioritization (Tier 3 – intelligence) ──────────────────
    # Rank districts by data freshness and coverage gaps so high-urgency
    # districts run first. This transforms round-robin into gap-hunter mode.
    _db = _get_db()
    if _db is not None and len(districts) > 1:
        try:
            from artemis.utils.gap_prioritizer import prioritize_districts
            priorities = prioritize_districts(_db)
            # Build a map of district → priority for sorting
            priority_map = {name: (score, reason) for name, score, reason in priorities}
            # Sort districts by priority (descending)
            districts_sorted = sorted(
                districts,
                key=lambda d: priority_map.get(d["name"], (0, "unknown"))[0],
                reverse=True,
            )
            log.info("Gap-aware prioritization enabled")
            for name, score, reason in priorities[:5]:  # log top 5
                log.info("  [PRIORITY] %-40s score=%.1f  %s", name[:40], score, reason)
            districts = districts_sorted
        except Exception as exc:
            log.warning("gap-aware prioritization failed (non-fatal): %s", exc)
    else:
        log.info("gap-aware prioritization skipped (no DB or single district)")

    grand_totals: dict[str, int] = defaultdict(int)
    per_district: dict[str, dict] = {}

    run_start = time.time()

    with ThreadPoolExecutor(max_workers=cfg.MAX_WORKERS) as pool:
        futures = {
            pool.submit(run_district, d, manifest, args.scrapers, args.dry_run): d
            for d in districts
        }
        for fut in as_completed(futures):
            d = futures[fut]
            try:
                result = fut.result(timeout=cfg.DISTRICT_TIMEOUT_S)
            except TimeoutError:
                log.warning("[DISTRICT_TIMEOUT] %s exceeded %ds — moving on",
                            d["name"], cfg.DISTRICT_TIMEOUT_S)
                result = {}
            except Exception as exc:
                log.error("[%s] Unhandled error: %s", d["name"], exc)
                result = {}
            per_district[d["name"]] = result

            for scraper, counts in result.items():
                grand_totals["downloaded"] += counts.get("downloaded", 0)
                grand_totals["errors"]     += counts.get("errors", 0)

    elapsed = time.time() - run_start
    m, s = divmod(int(elapsed), 60)

    # ---- Summary ----------------------------------------------------------
    log.info("")
    log.info("=" * 60)
    log.info("ARTEMIS COMPLETE — %02d:%02d elapsed", m, s)
    log.info("=" * 60)
    log.info("Total PDFs downloaded : %d", grand_totals["downloaded"])
    log.info("Total errors          : %d", grand_totals["errors"])
    log.info("")
    log.info("Per-district breakdown:")
    for dname, result in per_district.items():
        total_dl = sum(c.get("downloaded", 0) for c in result.values())
        total_er = sum(c.get("errors", 0) for c in result.values())
        if total_dl or total_er:
            log.info("  %-40s  %3d PDFs  %2d errors", dname[:40], total_dl, total_er)

    # ---- Manual download suggestions --------------------------------------
    manual: dict[str, list[str]] = {}
    for dname, result in per_district.items():
        titles = []
        for counts in result.values():
            titles.extend(counts.get("schoolwires_titles", []))
        if titles:
            manual[dname] = titles

    if manual:
        log.info("")
        log.info("─" * 60)
        log.info("MANUAL DOWNLOADS NEEDED (SchoolWires — blocked by CMS):")
        log.info("─" * 60)
        for dname, titles in manual.items():
            log.info("  %s", dname)
            for t in titles:
                log.info("    • %s", t)
        log.info("")

    # ── Channel canary check ─────────────────────────────────────────────
    # Compare each channel's most recent canary-district yields. A channel
    # whose canary districts all returned 0 candidates is broken regardless
    # of run-wide totals — log loudly so operators don't miss it.
    _db = _get_db()
    if _db is not None:
        try:
            from artemis.utils import canary as _canary
            verdicts = _canary.check_all_channels(_db)
            broken = [v for v in verdicts if v.status == "broken"]
            degraded = [v for v in verdicts if v.status == "degraded"]
            if broken or degraded:
                log.info("")
                log.info("─" * 60)
                log.info("CHANNEL CANARY CHECK — silent-failure detection")
                log.info("─" * 60)
                for v in broken:
                    log.warning(
                        "  [BROKEN]   %-22s — %s", v.channel, v.reason,
                    )
                for v in degraded:
                    log.warning(
                        "  [DEGRADED] %-22s — %s", v.channel, v.reason,
                    )
                # Best-effort Slack alert on broken channels (suppressed
                # in staging via STAGING=true).
                try:
                    from utils.slack import notify
                    if broken:
                        names = ", ".join(v.channel for v in broken)
                        notify(
                            f":rotating_light: Artemis canary: {len(broken)} "
                            f"channel(s) broken — {names}. Each channel's "
                            f"canary districts all returned 0 candidates."
                        )
                except Exception as exc:
                    log.debug("canary Slack alert skipped: %s", exc)
        except Exception as exc:
            log.warning("canary check skipped: %s", exc)

    log.info("")
    log.info("Vault location: %s", cfg.VAULT_ROOT)
    log.info("Manifest:       %s", cfg.MANIFEST_PATH)
    log.info("Error log:      %s", cfg.ERROR_LOG_PATH)

    # Count total PDFs in vault
    vault_pdfs = list(cfg.VAULT_ROOT.rglob("*.pdf"))
    log.info("Total PDFs in vault: %d", len(vault_pdfs))
    if grand_totals["downloaded"] > 0:
        log.info("")
        log.info("Download vault from Render:")
        log.info("  tar -czf /tmp/vault.tar.gz -C %s . && echo 'Download: /tmp/vault.tar.gz'",
                 cfg.VAULT_ROOT)

    # ─── Optional --stage phase ──────────────────────────────────────────
    # Push today's confirmed downloads to the wizard so they land as
    # status='staged' for human review. Refuses to overwrite live data.
    if args.stage:
        try:
            import os
            from artemis.stager import stage_downloads
            base_url = os.environ.get("BASE_URL", "").rstrip("/") or "https://oneboardk12.com"
            admin_key = os.environ.get("ADMIN_API_KEY", "")
            db_url = os.environ.get("DATABASE_URL", "")
            if not admin_key:
                log.warning("--stage skipped: ADMIN_API_KEY not set")
            else:
                log.info("")
                log.info("=" * 60)
                log.info("STAGE PHASE — pushing downloads to %s", base_url)
                log.info("=" * 60)
                district_filter = args.district or None
                verdicts = stage_downloads(
                    cfg.MANIFEST_PATH, cfg.VAULT_ROOT,
                    base_url=base_url, admin_key=admin_key, db_url=db_url,
                    district_filter=district_filter,
                )
                # Summary
                staged = sum(1 for v in verdicts if v["status"] == "staged")
                skipped = sum(1 for v in verdicts if v["status"] == "skipped")
                failed = sum(1 for v in verdicts if v["status"] == "failed")
                log.info("Stage phase complete: %d staged, %d skipped, %d failed",
                         staged, skipped, failed)
                for v in verdicts:
                    log.info("  %s %s  %s — %s",
                             v["district"][:40].ljust(40), v["school_year"],
                             v["status"], v["reason"])
        except Exception as exc:
            log.error("Stage phase error: %s", exc, exc_info=True)

    # Tear down the shared Playwright Chromium singleton. Without this the
    # browser process lingers + leaks memory between runs (Render OOM).
    try:
        from artemis.scrapers.direct_crawl import close_pw_browser
        close_pw_browser()
    except Exception:
        pass


if __name__ == "__main__":
    main()
