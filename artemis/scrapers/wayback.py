"""Artemis — Wayback Machine scraper.

Queries the CDX API for every district domain to find archived PDFs
matching salary/CBA keywords. Downloads unique content via the raw
(id_) endpoint to get original files, not the Wayback HTML wrapper.

Key behaviours:
  - target_year narrows the CDX date window to one school year (YYYY-01-01
    through YYYY+1-12-31) to avoid fetching years of irrelevant rows
  - score_url() replaces a simple keyword match — kill-switch words (-1000)
    prevent classified/mental-health/minutes PDFs from reaching the download
    step; certified/teacher/cba/salary keywords raise the score
  - Only the top _MAX_DOWNLOADS_PER_DISTRICT highest-scoring URLs are
    downloaded per district per run
  - collapse=digest on the CDX side deduplicates identical content
  - 429 → 60-second backoff before retry
  - Paginated with resumeKey if CDX returns > WAYBACK_CDX_LIMIT results
"""
from __future__ import annotations

import json
import logging
import os
import random
import re
import threading
import time
from pathlib import Path
from typing import Optional

import requests

from artemis.config import (
    WAYBACK_DELAY_S, WAYBACK_BACKOFF_S, WAYBACK_CDX_LIMIT,
    DATE_FROM, DATE_TO, VAULT_ROOT, MIN_DOWNLOAD_SCORE,
    WAYBACK_MAX_CONCURRENT,
)

# Hard cap on concurrent CDX requests — Wayback rate-limits per IP.
# Jitter staggers entry; this semaphore is the hard ceiling.
_CDX_SEMAPHORE = threading.Semaphore(WAYBACK_MAX_CONCURRENT)

# Batch-level backoff: when Wayback returns persistent 503s, a 403 IP block,
# or repeated 429s, every subsequent district scrape in this batch should
# short-circuit instead of piling on more requests. State is persisted to
# {VAULT_ROOT}/wayback_backoff.json so a process restart still honors the
# cooldown — without this, hitting Ctrl-C and re-running would just re-flag
# the IP. Lock guards both the in-memory timestamp and disk write.
_BATCH_BACKOFF_LOCK = threading.Lock()
_BATCH_BACKOFF_UNTIL: float = 0.0

# Cooldown duration by trigger reason. 403 means the IP is flagged at
# Wayback's edge — they typically clear in 4-6 hours, so a longer cooldown
# is correct; pestering during that window only deepens the block. 503 and
# 429 are softer signals (overload / rate-limit) and 30 min is plenty.
_COOLDOWN_BY_REASON: dict[str, int] = {
    "403 IP block":   4 * 3600,   # 4 hours — IP flagged
    "persistent 503": 1800,       # 30 minutes — server overloaded
    "429 burst":      1800,       # 30 minutes — rate-limit tripped
}
_COOLDOWN_DEFAULT_S = 1800

# Sliding-window 429 tracker: if we see >= _BURST_THRESHOLD 429s within
# _BURST_WINDOW_S, engage the batch cooldown so the rest of the run doesn't
# pile on. Without this each per-request retry just sleeps and tries again,
# which keeps the IP under load.
_BURST_LOCK = threading.Lock()
_BURST_RECENT_429S: list[float] = []
_BURST_WINDOW_S = 300            # 5 minutes
_BURST_THRESHOLD = 3


def _backoff_state_file():
    """Return the path to the persisted-backoff JSON file. Late-bound so
    test monkey-patches of VAULT_ROOT take effect."""
    from artemis.config import VAULT_ROOT as _VR
    return _VR / "wayback_backoff.json"


def _persist_backoff(until_ts: float, reason: str) -> None:
    """Write the cooldown deadline to disk so a process restart honors it."""
    p = _backoff_state_file()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({
            "until":  until_ts,
            "reason": reason,
            "set_at": time.time(),
        }))
    except Exception as exc:
        logger.debug("wayback backoff persist failed: %s", exc)


def _load_persisted_backoff() -> tuple[float, str]:
    """Return (until_ts, reason) from disk, or (0.0, '') if no/invalid file."""
    p = _backoff_state_file()
    try:
        if p.exists():
            data = json.loads(p.read_text())
            return float(data.get("until", 0)), str(data.get("reason", ""))
    except Exception as exc:
        logger.debug("wayback backoff load failed: %s", exc)
    return 0.0, ""


def _set_batch_backoff(reason: str) -> None:
    """Engage the batch-level Wayback cooldown for the duration mapped to
    `reason` (defaulting to 30 min). Persists to disk so restarts honor it."""
    global _BATCH_BACKOFF_UNTIL
    duration = _COOLDOWN_BY_REASON.get(reason, _COOLDOWN_DEFAULT_S)
    until = time.time() + duration
    with _BATCH_BACKOFF_LOCK:
        _BATCH_BACKOFF_UNTIL = until
    _persist_backoff(until, reason)
    logger.warning(
        "Wayback batch backoff engaged (%s) — suppressing CDX calls for %ds (~%dh)",
        reason, duration, duration // 3600,
    )


def _batch_backoff_active() -> bool:
    """True if the batch-level Wayback cooldown is still in effect.

    Reads from disk on each call (cheap stat + cached fs) so a sibling
    process or earlier run can flag the IP and we'll honor it. The
    in-memory value is the upper bound; if disk says we're under a
    longer cooldown, that wins.
    """
    global _BATCH_BACKOFF_UNTIL
    now = time.time()
    persisted, _reason = _load_persisted_backoff()
    with _BATCH_BACKOFF_LOCK:
        # Take the later of in-memory and persisted — protects against a
        # peer process having engaged a longer cooldown that we haven't seen.
        if persisted > _BATCH_BACKOFF_UNTIL:
            _BATCH_BACKOFF_UNTIL = persisted
        return now < _BATCH_BACKOFF_UNTIL


def _batch_backoff_until() -> float:
    """Return the wall-clock timestamp at which the cooldown lifts."""
    _batch_backoff_active()  # refresh from disk
    with _BATCH_BACKOFF_LOCK:
        return _BATCH_BACKOFF_UNTIL


def _record_429_for_burst_detection() -> bool:
    """Record a 429 observation, return True if we just crossed the burst
    threshold (caller should engage batch backoff in that case)."""
    now = time.time()
    with _BURST_LOCK:
        # Drop entries outside the sliding window
        _BURST_RECENT_429S[:] = [t for t in _BURST_RECENT_429S if now - t <= _BURST_WINDOW_S]
        _BURST_RECENT_429S.append(now)
        return len(_BURST_RECENT_429S) >= _BURST_THRESHOLD


def was_backed_off() -> bool:
    """Public helper for the orchestrator/UI to detect cooldown state."""
    return _batch_backoff_active()


def _reset_batch_backoff_for_tests() -> None:
    """Test-only helper to clear backoff state between tests."""
    global _BATCH_BACKOFF_UNTIL
    with _BATCH_BACKOFF_LOCK:
        _BATCH_BACKOFF_UNTIL = 0.0
    with _BURST_LOCK:
        _BURST_RECENT_429S.clear()
    p = _backoff_state_file()
    try:
        if p.exists():
            p.unlink()
    except Exception:
        pass
from artemis.utils import safe_slug
from artemis.utils.downloader import download_pdf
from artemis.utils.manifest import Manifest
from artemis.utils.logger import log_error

logger = logging.getLogger("artemis")


def _safe_json(resp: requests.Response) -> list | dict:
    """Parse JSON with Content-Type validation."""
    ct = (resp.headers.get("Content-Type") or "").lower()
    if "text/html" in ct:
        raise ValueError(f"Expected JSON but got text/html from {resp.url}")
    return resp.json()


# Effective CDX page size — capped to 100 for Wayback rate-limit politeness.
# Used both in _cdx_fetch() and in the pagination break conditions.
_CDX_PAGE_SIZE = min(WAYBACK_CDX_LIMIT, 100)

CDX_API = "https://web.archive.org/cdx/search/cdx"
_CDX_HEADERS_BASE = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://web.archive.org/",
}


def _cdx_headers() -> dict:
    """Return CDX request headers, adding archive.org S3 auth if available.

    Authenticated CDX requests get ~3-5× higher per-IP throttle thresholds
    than anonymous ones. Set WAYBACK_S3_ACCESS / WAYBACK_S3_SECRET env vars
    (free archive.org account → archive.org/account/s3.php) to enable.
    """
    headers = dict(_CDX_HEADERS_BASE)
    access = os.environ.get("WAYBACK_S3_ACCESS")
    secret = os.environ.get("WAYBACK_S3_SECRET")
    if access and secret:
        headers["Authorization"] = f"LOW {access}:{secret}"
    return headers


# Back-compat alias for existing callers; evaluated each call so env vars
# picked up at runtime rather than module import.
CDX_HEADERS = _CDX_HEADERS_BASE  # legacy reference; new code uses _cdx_headers()

# Cap downloads per district to respect the Wayback API and save time.
# 15 covers a district with 6+ school years of archived schedules plus CBA variants.
_MAX_DOWNLOADS_PER_DISTRICT = 15

# CDX cache TTL — avoid re-hitting Wayback for the same domain within one hour.
_CDX_CACHE_TTL_S = 3600


def _cdx_cache_path(domain: str, target_year: Optional[int] = None) -> Path:
    """Cache file path for a (domain, target_year) pair.

    Full-range queries (target_year=None) use `{safe}.json`. Per-year queries
    use `{safe}__{year}.json`. The double underscore guards against collisions
    with domains that legitimately contain a year in their name.
    """
    cache_dir = VAULT_ROOT / "cdx_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^\w.-]", "_", domain)
    if target_year is not None:
        return cache_dir / f"{safe}__{target_year}.json"
    return cache_dir / f"{safe}.json"


def _load_cdx_cache(domain: str, target_year: Optional[int] = None) -> list | None:
    """Return cached CDX rows if the cache file is younger than TTL."""
    p = _cdx_cache_path(domain, target_year)
    if not p.exists():
        return None
    age = time.time() - p.stat().st_mtime
    if age > _CDX_CACHE_TTL_S:
        return None
    try:
        rows = json.loads(p.read_text(encoding="utf-8"))
        logger.debug("Wayback CDX cache hit for %s yr=%s (age=%.0fs)",
                     domain, target_year, age)
        return rows
    except Exception:
        return None


def _save_cdx_cache(domain: str, rows: list, target_year: Optional[int] = None) -> None:
    try:
        _cdx_cache_path(domain, target_year).write_text(
            json.dumps(rows), encoding="utf-8",
        )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# URL Scoring Engine
# ---------------------------------------------------------------------------

def score_url(url: str, target_year: str = "") -> int:
    """Score a URL for salary/CBA relevance.  Positive scores are downloaded.

    Wrapper around the unified scorer. Post-2026-05-01 (URL-tier-to-filter
    refactor), URL alone is no longer the primary signal source — the
    filename derived from the URL flows into rich-tier scoring. We extract
    the basename here so callers that pass only a URL still get the same
    rich-tier signal that production callers (wayback.discover) get when
    they explicitly pass filename + title + snippet.

    Kill-switch words still disqualify URLs containing them. Year tokens
    in the URL/filename trigger the rich-tier year bonus via _year_matches.
    """
    from artemis.utils.scorer import score as _unified_score
    # Extract a filename so rich-tier sees the same tokens that the URL
    # path carries. Strip query string and trailing slashes; default to
    # the basename of the URL path.
    filename = ""
    if url:
        path = url.split("?", 1)[0].rstrip("/")
        filename = path.rsplit("/", 1)[-1] if "/" in path else path
    return _unified_score(url=url, filename=filename, year=target_year)


# ---------------------------------------------------------------------------
# CDX API
# ---------------------------------------------------------------------------

def _cdx_fetch(
    domain: str,
    resume_key: Optional[str] = None,
    target_year: Optional[int] = None,
) -> list[list[str]]:
    """Single CDX API call. Returns list of result rows (each row is a list of fields).

    If target_year is provided (e.g. 2019), the date window is set to
    {target_year}-01-01 through {target_year+1}-12-31.  Without it, the
    global DATE_FROM / DATE_TO constants (full multi-year range) are used.

    2026 behaviour:
      - CDX limit capped at 100 to reduce payload size and avoid IP flagging
      - 429: exponential backoff (2^n * 10s), honours Retry-After header
      - 503: server-side overload; skip this district immediately (do not retry)
    """
    if target_year is not None:
        # Narrowed academic-year window (post 2026-05-01): 12 months — Jan of
        # the prior year to Dec of the target year. The earlier 24-month
        # July-prior → June-after window pulled 700–900 rows for heavily
        # archived domains (dpsk12, jeffco, bvsd, adams12) and tripped CDX
        # 503 timeouts. A 1-year-before / 1-year-after band still catches
        # the typical mid-summer ratification archive and the late-fall
        # district-website refresh, without the deep historical tail.
        date_from = f"{target_year - 1}0101"
        date_to   = f"{target_year + 1}1231"
    else:
        date_from = DATE_FROM
        date_to   = DATE_TO

    # Respect the 2026 Wayback rate-limit environment: cap each request to 100
    # rows to reduce bandwidth fingerprint.
    effective_limit = _CDX_PAGE_SIZE

    params = {
        "url": f"{domain}/*",
        "output": "json",
        # urlkey regex pre-filters CDX server-side to paths likely to be
        # salary/CBA documents. On heavily archived domains this cuts the
        # result set ~80% (e.g. dpsk12 from ~900 rows → ~150) and prevents
        # the 503 timeouts that flooded the throttled queue overnight.
        # Kept loose intentionally — Wayback's filename-portion of urlkey
        # is the lowercased original path, so substrings work without anchors.
        "filter": [
            "mimetype:application/pdf",
            "statuscode:200",
            "urlkey:.*(salary|agreement|contract|cba|teacher|certified|negotiated).*",
        ],
        "collapse": "digest",
        "from": date_from,
        "to": date_to,
        "limit": str(effective_limit),
        "fl": "timestamp,original,digest",
        "showResumeKey": "true",
    }
    if resume_key:
        params["resumeKey"] = resume_key

    _MAX_CDX_ATTEMPTS = 5
    for attempt in range(_MAX_CDX_ATTEMPTS):
        try:
            with _CDX_SEMAPHORE:
                from artemis.utils.rate_limiter import politely
                politely(CDX_API)
                resp = requests.get(CDX_API, params=params, headers=_cdx_headers(), timeout=30)

            if resp.status_code == 403:
                logger.warning(
                    "Wayback CDX 403 — IP %s appears blocked at %s for url=%s. "
                    "Try again from a different IP or wait 4-6 hours.",
                    "local", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    CDX_API,
                )
                _set_batch_backoff("403 IP block")
                return []

            if resp.status_code == 429:
                # Honour Retry-After if present; otherwise exponential backoff
                # Base 30s: 30, 60, 120, 240 (capped at 240s)
                retry_after = resp.headers.get("Retry-After")
                if retry_after:
                    try:
                        wait = float(retry_after)
                    except ValueError:
                        wait = min(WAYBACK_BACKOFF_S * (2 ** attempt), 240)
                else:
                    wait = min(WAYBACK_BACKOFF_S * (2 ** attempt), 240)
                logger.warning(
                    "Wayback CDX 429 — backing off %.0fs (attempt %d/%d)",
                    wait, attempt + 1, _MAX_CDX_ATTEMPTS,
                )
                # Track for burst detection: 3+ 429s in 5 min → engage batch
                # cooldown so the rest of the run stops piling on.
                if _record_429_for_burst_detection():
                    _set_batch_backoff("429 burst")
                    return []
                time.sleep(wait)
                continue

            if resp.status_code == 503:
                if attempt < _MAX_CDX_ATTEMPTS - 1:
                    wait = min(WAYBACK_BACKOFF_S * (attempt + 1), 120)
                    logger.warning(
                        "Wayback CDX 503 — backing off %.0fs before retry (attempt %d/%d)",
                        wait, attempt + 1, _MAX_CDX_ATTEMPTS,
                    )
                    time.sleep(wait)
                    continue
                logger.warning(
                    "Wayback CDX 503 — server still overloaded after %d retries, skipping district",
                    _MAX_CDX_ATTEMPTS,
                )
                _set_batch_backoff("persistent 503")
                return []

            resp.raise_for_status()
            rows = _safe_json(resp)
            return rows

        except Exception as exc:
            if attempt < _MAX_CDX_ATTEMPTS - 1:
                time.sleep(2 ** attempt * 5)
            else:
                raise exc
    return []


# ---------------------------------------------------------------------------
# Discovery — returns scored candidates without downloading
# ---------------------------------------------------------------------------

def discover(district: str, domain: str, target_year: Optional[int] = None) -> list[dict]:
    """Return scored CDX candidates for a district domain without downloading.

    Returns list of {url, title, snippet, source, year, score, target_year}
    dicts sorted by score descending.  Used by main.py's unified pipeline.

    target_year (int, optional): when set (e.g. 2020 for school year 2020-21),
    the CDX window is narrowed to {year}-01-01 → {year+1}-12-31 and the score
    function gets the target year as context. Per-year results live in their
    own cache file so multi-year scouts don't clobber the full-range cache.

    CDX results are cached in VAULT_ROOT/cdx_cache/ for _CDX_CACHE_TTL_S seconds
    to avoid hammering Wayback when the same district is queried multiple times.
    """
    if not domain:
        return []

    if _batch_backoff_active():
        logger.warning(
            "[%s] Wayback in cooldown until %s — skipping discover()",
            district,
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(_batch_backoff_until())),
        )
        return []

    # Check local CDX cache first (per-year-keyed when target_year is set)
    cached = _load_cdx_cache(domain, target_year)
    if cached is not None:
        logger.info(
            "[%s] Wayback discover: using CDX cache (%d rows, year=%s)",
            district, len(cached), target_year,
        )
        all_rows = cached
    else:
        all_rows: list[list[str]] = []
        resume_key: Optional[str] = None
        _page = 0
        _MAX_CDX_PAGES = 10  # safety cap — don't chase hundreds of pages

        while _page < _MAX_CDX_PAGES:
            _page += 1
            logger.info(
                "[%s] Wayback discover: CDX page %d (year=%s)…",
                district, _page, target_year,
            )
            try:
                time.sleep(WAYBACK_DELAY_S)
                rows = _cdx_fetch(
                    domain, resume_key=resume_key, target_year=target_year,
                )
            except Exception as exc:
                logger.warning("[%s] Wayback discover: CDX error: %s", district, exc)
                break

            if not rows or len(rows) <= 1:
                break

            data_rows = rows[1:]
            resume_key = None
            if data_rows and len(data_rows[-1]) == 1:
                resume_key = data_rows[-1][0]
                data_rows = data_rows[:-1]

            all_rows.extend(data_rows)

            if resume_key is None or len(data_rows) < _CDX_PAGE_SIZE:
                break
        else:
            # Loop exited because the page cap was hit (not a natural break).
            logger.warning(
                "[%s] Wayback: hit page cap (%d pages, %d rows) — archive may be "
                "larger; consider raising _MAX_CDX_PAGES",
                district, _MAX_CDX_PAGES, len(all_rows),
            )

        _save_cdx_cache(domain, all_rows, target_year)
        logger.info(
            "[%s] Wayback discover: %d CDX rows (cached, year=%s)",
            district, len(all_rows), target_year,
        )

    # When target_year is set, score against that year (so a 2020-21 query
    # doesn't penalize a 2020-snapshot URL just because its CDX timestamp
    # year happened to be 2020).
    score_year_str = str(target_year) if target_year is not None else ""

    candidates: list[dict] = []
    for row in all_rows:
        if len(row) < 3:
            continue
        timestamp, original_url = row[0], row[1]
        snapshot_year = timestamp[:4]
        s = score_url(original_url, score_year_str or snapshot_year)
        filename = original_url.rstrip("/").split("/")[-1] or "document.pdf"
        # Use the Wayback archive URL so BigDig downloads from the archive,
        # not the dead live URL (id_ = original bytes, no Wayback HTML wrapper)
        wayback_url = f"https://web.archive.org/web/{timestamp}id_/{original_url}"
        cand: dict = {
            "url":     wayback_url,
            "title":   filename,
            "snippet": f"Wayback Machine archive from {snapshot_year}",
            "source":  "wayback",
            "year":    snapshot_year,
            "score":   s,
        }
        if target_year is not None:
            cand["target_year"] = target_year
        candidates.append(cand)

    # Sort by score DESC, then by year DESC so ties break in favor of recency.
    # Without the secondary key, stable sort preserves CDX-API order which is
    # chronological — meaning ties resolve to the OLDEST documents and we'd
    # silently keep 2004-2018 schedules over 2020-2024 ones.
    candidates.sort(key=lambda c: (c["score"], c.get("year", "0000")), reverse=True)
    return candidates[:_MAX_DOWNLOADS_PER_DISTRICT]


def discover_per_year(
    district: str,
    domain: str,
    target_years: list[int],
) -> list[dict]:
    """Per-year CDX scouting — replicates the manual ``curl?from=…&to=…`` pattern.

    For each target year, runs a separate narrow CDX query (year-1 ⇢ year+1
    snapshots) so historical year-versioned PDFs get their own ranked top-N
    instead of being crowded out by recency bias in a single multi-year query.

    Use case: "find 2020-21 + 2021-22 + 2022-23 contracts for psdschools.org"
    where the same URL was archived multiple times and each snapshot serves
    a different document. The single-query path returns the latest snapshot;
    this returns one candidate per (target_year, digest).

    Args:
        district: district name for logging
        domain: bare domain (no scheme)
        target_years: list of school-year start years, e.g. [2020, 2021, 2022]
                      for school years 2020-21, 2021-22, 2022-23

    Returns:
        Merged candidate list, deduped by (target_year, original_url), sorted
        by score descending. Each candidate carries a ``target_year`` field
        identifying which year's query produced it. Empty list if domain is
        falsy or all queries failed.
    """
    if not domain or not target_years:
        return []

    seen: set[tuple[int, str]] = set()
    merged: list[dict] = []

    for year in target_years:
        try:
            year_int = int(year)
        except (TypeError, ValueError):
            logger.warning("[%s] Wayback per-year: skipping invalid year %r",
                           district, year)
            continue

        cands = discover(district, domain, target_year=year_int)
        for c in cands:
            # Strip the wayback-archive prefix to dedupe on the underlying
            # original URL (snapshots from different timestamps that point to
            # the same document should still appear once per year).
            wayback_url = c.get("url", "")
            m = re.match(
                r"^https?://web\.archive\.org/web/\d+id_/(.+)$",
                wayback_url,
            )
            original_url = m.group(1) if m else wayback_url
            key = (year_int, original_url)
            if key in seen:
                continue
            seen.add(key)
            merged.append(c)

    merged.sort(key=lambda c: (c["score"], c.get("year", "0000")), reverse=True)
    logger.info(
        "[%s] Wayback per-year: %d unique candidates across %d years",
        district, len(merged), len(target_years),
    )
    return merged


# ---------------------------------------------------------------------------
# Main run function
# ---------------------------------------------------------------------------

def run(
    district: str,
    domain: str,
    manifest: Manifest,
    target_year: Optional[int] = None,
) -> dict:
    """Run Wayback scraper for one district. Returns {downloaded, errors}.

    target_year: if provided (e.g. 2019), the CDX window is limited to that
    school year and only the top _MAX_DOWNLOADS_PER_DISTRICT highest-scoring
    URLs are downloaded.  Without it the global date range and keyword filter
    are used (backwards-compatible with artemis.main).

    Jitter at entry staggers simultaneous CDX hits from MAX_WORKERS threads
    so no two workers collide on the first request.
    """
    counts = {"downloaded": 0, "errors": 0, "best_score": 0}

    if _batch_backoff_active():
        logger.warning(
            "[%s] Wayback in cooldown until %s — skipping run()",
            district,
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(_batch_backoff_until())),
        )
        return counts

    # Stagger concurrent workers: uniform 3-10s jitter prevents CDX 429 bursts
    jitter = random.uniform(3, 10)
    logger.debug("[%s] Wayback: jitter %.1fs before CDX", district, jitter)
    time.sleep(jitter)

    best_score = 0
    dest_dir = VAULT_ROOT / safe_slug(district) / "wayback"

    session = requests.Session()
    all_rows: list[list[str]] = []
    resume_key: Optional[str] = None
    _page = 0
    _MAX_CDX_PAGES = 10  # safety cap

    # Paginate through CDX results
    while _page < _MAX_CDX_PAGES:
        _page += 1
        logger.info("[%s] Wayback: CDX page %d…", district, _page)
        try:
            time.sleep(WAYBACK_DELAY_S)
            rows = _cdx_fetch(domain, resume_key=resume_key, target_year=target_year)
        except Exception as exc:
            log_error(logger, district, "wayback", CDX_API, str(exc))
            counts["errors"] += 1
            break

        if not rows or len(rows) <= 1:
            break

        # Strip header row (first row = ["timestamp","original","digest"])
        data_rows = rows[1:]

        # Check for resumeKey at the end
        resume_key = None
        if data_rows and len(data_rows[-1]) == 1:
            resume_key = data_rows[-1][0]
            data_rows = data_rows[:-1]

        all_rows.extend(data_rows)

        if resume_key is None or len(data_rows) < _CDX_PAGE_SIZE:
            break  # no more pages
    else:
        logger.warning(
            "[%s] Wayback: hit page cap (%d pages, %d rows) — archive may be "
            "larger; consider raising _MAX_CDX_PAGES",
            district, _MAX_CDX_PAGES, len(all_rows),
        )

    logger.info("[%s] Wayback: %d CDX results", district, len(all_rows))

    # Score every row and discard anything below MIN_DOWNLOAD_SCORE.
    yr_str = str(target_year) if target_year is not None else ""
    scored: list[tuple[int, list[str]]] = []
    for row in all_rows:
        if len(row) < 3:
            continue
        original_url = row[1]
        s = score_url(original_url, yr_str)
        if s >= MIN_DOWNLOAD_SCORE:
            scored.append((s, row))
        else:
            logger.info(
                "[%s] [DISCARDED_NOISE] Wayback score=%d (<%d): %s",
                district, s, MIN_DOWNLOAD_SCORE, original_url[:80],
            )

    # Sort by score DESC, then by CDX timestamp DESC so ties break recent-first.
    # row[0] is the CDX timestamp ("YYYYMMDDHHMMSS"); lexically sortable as date.
    scored.sort(key=lambda t: (t[0], t[1][0]), reverse=True)
    candidates = scored[:_MAX_DOWNLOADS_PER_DISTRICT]

    logger.info(
        "[%s] Wayback: %d/%d URLs scored > 0 (top %d selected)",
        district, len(scored), len(all_rows), len(candidates),
    )

    for _score_val, row in candidates:
        timestamp, original_url, _digest = row[0], row[1], row[2]
        best_score = max(best_score, _score_val)
        logger.info("[%s] [WAYBACK_FOUND] score=%d  %s", district, _score_val, original_url[:80])

        # Build the raw download URL (id_ = original file, no HTML wrapper)
        wayback_url = f"https://web.archive.org/web/{timestamp}id_/{original_url}"
        date_str = timestamp[:8]  # YYYYMMDD → YYYY-MM-DD
        if len(date_str) == 8:
            date_str = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}"

        try:
            time.sleep(0.3)  # light rate-limit on actual downloads
            ok = download_pdf(
                url=wayback_url,
                district=district,
                source="wayback",
                dest_dir=dest_dir,
                manifest=manifest,
                date_str=date_str,
                session=session,
            )
            if ok:
                counts["downloaded"] += 1
        except Exception as exc:
            log_error(logger, district, "wayback", wayback_url, str(exc))
            counts["errors"] += 1

    counts["best_score"] = best_score
    return counts


def _safe_name(name: str) -> str:
    return re.sub(r"[^\w \-]", "_", name).strip()


# ---------------------------------------------------------------------------
# Web app / start_dig.py shim — thin adapter over the unified discover() path.
#
# Until 2026-04-27 this function had its own parallel CDX/scoring/download
# pipeline that drifted from discover()/run() — different pagination, no year
# filter, dead ScraperBrain branch, separate batch-backoff coverage. Auditors
# flagged it as the largest structural risk in Artemis. Now harvest_district()
# delegates to discover() and only owns the per-district manifest.json write
# + the legacy return shape that scripts/start_dig.py expects.
# ---------------------------------------------------------------------------

def harvest_district(
    district: str,
    domain: str,
    dry_run: bool = False,
    vault_root=None,
) -> list[dict]:
    """Harvest Wayback Machine PDFs for one district.

    Returns the list of NEW manifest entry dicts produced this run (existing
    entries on disk are preserved when re-writing manifest.json).

    Each entry has the legacy schema callers depend on:
        district, source, url, original_url, timestamp, year_hint,
        digest, filename, score, downloaded
    """
    root = (Path(vault_root) if vault_root else
            Path.home() / "Desktop" / "OneBoard_Vault")
    out_dir = root / _safe_name(district) / "wayback"
    out_dir.mkdir(parents=True, exist_ok=True)

    manifest_path = out_dir / "manifest.json"
    existing_manifest: list[dict] = []
    if manifest_path.exists():
        try:
            existing_manifest = json.loads(manifest_path.read_text())
        except Exception:
            pass

    # Skip files we've successfully downloaded before; transient failures
    # (downloaded=False) are intentionally retried on next run.
    existing_digests = {
        e["digest"] for e in existing_manifest
        if "digest" in e and e.get("downloaded") in (True, "verify_rejected")
    }
    existing_urls = {e.get("original_url") or e.get("url") for e in existing_manifest}

    # Unified scout — same CDX pagination, year-aware scoring, batch backoff,
    # CDX cache, and MIN_DOWNLOAD_SCORE gate as the CLI Artemis pipeline.
    candidates = discover(district, domain)
    if not candidates:
        return []

    session = requests.Session()
    new_entries: list[dict] = []

    for cand in candidates:
        score = cand.get("score", 0)
        if score < MIN_DOWNLOAD_SCORE:
            continue

        wayback_url = cand["url"]  # https://web.archive.org/web/{ts}id_/{orig}
        # Recover (timestamp, original_url) from the wayback id_ URL discover() built.
        m = re.match(r"https?://web\.archive\.org/web/(\d{14})id_/(.*)$", wayback_url)
        if not m:
            continue
        timestamp, original_url = m.group(1), m.group(2)
        # CDX digest isn't carried through discover(); synthesize a stable key
        # from timestamp+url so dedup across runs still works.
        digest = f"{timestamp}:{original_url}"
        year_hint = timestamp[:4]

        if digest in existing_digests or original_url in existing_urls:
            logger.debug("[%s] Already have %s — skipping", district, original_url[:80])
            continue

        url_path = original_url.split("?")[0].rstrip("/")
        raw_filename = url_path.split("/")[-1] or "document.pdf"
        safe_filename = "".join(
            c if c.isalnum() or c in "._-" else "_" for c in raw_filename
        )
        if not safe_filename.lower().endswith(".pdf"):
            safe_filename += ".pdf"
        dest_filename = f"{timestamp}_{safe_filename}"
        dest = out_dir / dest_filename

        entry: dict = {
            "district": district,
            "source": "wayback",
            "url": original_url,
            "original_url": original_url,
            "timestamp": timestamp,
            "year_hint": year_hint,
            "digest": digest,
            "filename": dest_filename,
            "score": score,
            "downloaded": False,
        }

        if dry_run:
            logger.info("[%s] DRY RUN — would download: %s (score=%d)",
                        district, original_url, score)
            entry["downloaded"] = "dry_run"
            new_entries.append(entry)
            continue

        # Cached-file size + magic-byte integrity check.
        if dest.exists():
            size = dest.stat().st_size
            is_pdf = False
            if size >= 2000:
                try:
                    with dest.open("rb") as fh:
                        is_pdf = fh.read(4) == b"%PDF"
                except OSError:
                    pass
            if is_pdf:
                entry["downloaded"] = True
                new_entries.append(entry)
                existing_digests.add(digest)
                continue
            logger.warning(
                "[wayback] Rejecting cached file (size=%d, is_pdf=%s): %s",
                size, is_pdf, dest.name,
            )

        logger.info("[%s] Downloading %s (score=%d)", district, original_url, score)
        try:
            resp = session.get(wayback_url, timeout=60, stream=True)
            resp.raise_for_status()
            data = resp.content
            if len(data) < 10_000 or not data.startswith(b"%PDF"):
                logger.debug("[%s] Skipping: not a valid PDF (%d bytes)", district, len(data))
                new_entries.append(entry)
                time.sleep(1.0)
                continue
            dest.write_bytes(data)
            entry["downloaded"] = True
        except Exception as exc:
            logger.warning("[%s] Wayback download failed %s: %s", district, original_url, exc)
            new_entries.append(entry)
            time.sleep(1.0)
            continue

        new_entries.append(entry)
        existing_digests.add(digest)
        time.sleep(1.0)

    if not dry_run:
        manifest_path.write_text(
            json.dumps(existing_manifest + new_entries, indent=2)
        )

    downloaded = sum(1 for e in new_entries if e.get("downloaded") is True)
    logger.info("[%s] Wayback: %d new PDFs downloaded", district, downloaded)
    return new_entries
