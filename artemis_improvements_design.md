# Artemis Improvements Design Document

## Overview

This document proposes two major enhancements to the Artemis bulk PDF acquisition system:

1. **Intra-district Scout Parallelism** — parallelize the 15 scrapers within a single district by exploiting per-host rate-limit independence
2. **Adaptive Source Ladder** — dynamically reorder and stop scouts based on historical per-source yield, reducing redundant searches

Both preserve the existing Scout → Score → Download pipeline, integrate with gap-aware targeting, and maintain safety guarantees (rate limiting, budget caps, session limits).

---

## Problem Statement

### Current Bottleneck: Sequential Scout Phase

Today's `run_district()` (artemis/main.py:770–1079) runs scouts sequentially:

```
run_district()
  ├─ Scout: BoardDocs         (2–5s, wait complete)
  ├─ Scout: Wayback           (10–30s, wait complete)
  ├─ Scout: DDG               (5–10s, wait complete)
  ├─ Scout: Bing              (5–10s, wait complete)
  ├─ Scout: Direct            (3–8s, wait complete)
  ├─ Scout: NCTQ              (1–2s, wait complete)
  ├─ Scout: Union Associations (2–3s, wait complete)
  └─ ... 8 more sources ...   (~60–90s total for active sources)
  
  Then Score & Download
```

**Why This Matters:**
- A single district run is 60–120s in the Scout phase alone.
- With `MAX_WORKERS=3` districts, total sequential cost = 3 × 60–120s = 3–6 minutes per run.
- Most sources hit different hosts: `boarddocs.com`, `web.archive.org`, `duckduckgo.com`, `bing.com`, `school.edu` (direct), etc.
- Per-host rate limits (e.g., Wayback's 100 req/min, DDG's 50 req/min) are *independent* — they don't conflict.

**Opportunity:**
- If we fan-out scouts to threads/tasks, we can run independent sources in parallel.
- Wayback + DDG + Bing can execute concurrently without stepping on each other's rate limits.
- Board portals can run in parallel with search engines.
- Expected speedup: 3–5× for typical districts with 10+ active sources.

### Secondary Opportunity: Adaptive Source Ladder

A second bottleneck is *redundancy*. Every district, every run, scouts all 15 sources unconditionally:

- **Historical fact**: Most yield comes from 3–5 top sources. For Denver Public Schools, wayback + boarddocs + direct cover 95% of downloads.
- **Current behavior**: We still run ddg + bing + nctq + propublica even though they historically yield 0 candidates for that district.
- **Cost**: 20–30 seconds of scraping per district that produces zero candidates.

**Opportunity:**
- Query `artemis_source_runs` to get per-(district, scraper) historical yield (`candidates_downloaded` over last 30 days).
- Reorder scouts by historical yield descending.
- After each scout, check if gap-aware target years are "covered" (i.e., we've found at least one candidate per target year).
- Skip remaining scouts if all target years are represented.

**Effect**:
- For high-coverage districts (Denver, Jeffco), skip 8–10 low-yield sources → 30–50s saved per run.
- For gap-aware runs, stop as soon as the gap years are filled (no need to exhaust all sources).
- Fallback: if no years are yet covered after the top 5 sources, run the full ladder (assume data drought — exhaustively search).

---

## Design: Part 1 — Intra-District Scout Parallelism

### Architecture

#### Per-Host Rate Limit Mapping

Each scout is tied to one or more host(s). Rate limits are **per-host**, not global.

| Scout | Primary Host(s) | Rate Limit | Per-District Delay |
|-------|------------------|------------|-------------------|
| boarddocs | go.boarddocs.com | ~200 req/hour | 2s (delay between meetings) |
| diligent | community.highbond.com | ~100 req/hour | 2s (implicit via pagination) |
| boardbook | meetings.boardbook.org | ~100 req/hour | 2s (implicit) |
| wayback | web.archive.org | 100 req/min (IP-throttled) | 1s + global semaphore |
| ddg | duckduckgo.com | 50 req/min (site-restricted) | 2s (per query) |
| bing | bing.com | 100 req/min | 2s (per query) |
| direct | target district domain | per-domain (varies) | 1s (per page fetch) |
| nctq | teacherquality.nctq.org | 50 req/min | implicit (no loop) |
| union_associations | various union sites | per-site | 1s (per domain fetch) |
| google_drive | docs.google.com | 100 req/min | implicit (enumeration) |
| news_search | various news sites (via DDG) | 50 req/min | 2s (per query) |
| casb_wayback | web.archive.org | 100 req/min (shared with wayback) | 1s + **shared** semaphore |
| propublica_990 | propublica.org | 100 req/min | implicit (API) |
| cde_transparency | cde.colorado.gov | 50 req/min | implicit (per-page) |

#### Key Constraints

1. **Wayback & CASB Wayback share per-IP rate limits** — must serialize on the global `_CDX_SEMAPHORE` (already in place).
2. **Global session budget** — `MAX_SESSION_MB = 5000` caps total bytes per district. Scout itself doesn't download; budget is consumed during Phase 3 (Download). Parallelism in Scout doesn't affect this.
3. **No shared session state conflicts** — Scouts call `discover()` which returns candidates; they don't mutate shared state beyond logging.
4. **Error handling must be independent** — each scout catches its own exceptions; one scout's 503 doesn't kill others.

#### Implementation Strategy: ThreadPoolExecutor

Use `concurrent.futures.ThreadPoolExecutor` (as already used in `main()` for per-district parallelism) to fan out scouts within a single district.

**Pseudocode:**

```python
def run_district(d: dict, manifest: Manifest, scrapers: list[str], ...):
    name = d["name"]
    
    # Phase 1: Scout — collect candidates from all sources in parallel
    all_candidates = []
    
    # Define scout tasks (source name, callable, args)
    scout_tasks = []
    
    if "boarddocs" in scrapers and ...:
        scout_tasks.append(("boarddocs", _bd_mod.discover, (name, d["boarddocs_url"], session)))
    
    if "wayback" in scrapers and ...:
        # Note: wayback already has its own semaphore (_CDX_SEMAPHORE)
        scout_tasks.append(("wayback", _wb_mod.discover, (name, d["domain"])))
    
    # ... populate scout_tasks for all 15 scrapers ...
    
    # Fan-out scouts to a thread pool (e.g., 8 threads, much smaller than MAX_WORKERS)
    # because we're only parallelizing within one district
    with ThreadPoolExecutor(max_workers=SCOUT_MAX_WORKERS) as pool:
        futures = {
            pool.submit(_run_scout, name, scraper_name, fn, *args): scraper_name
            for scraper_name, fn, args in scout_tasks
        }
        
        for future in as_completed(futures):
            scraper_name = futures[future]
            try:
                candidates = future.result(timeout=60)  # 60s per scout max
                all_candidates.extend(candidates)
            except TimeoutError:
                logger.warning("[%s] %s scout timed out", name, scraper_name)
            except Exception as exc:
                logger.error("[%s] %s scout error: %s", name, scraper_name, exc)
    
    # Continue with Phase 2 & 3 (Score & Download) as before
    ...
```

#### Configuration

Add to `artemis/config.py`:

```python
# Intra-district scout parallelism
SCOUT_MAX_WORKERS = 8  # threads within one district (pool of 3 districts × 8 = 24 thread capacity)
SCOUT_TIMEOUT_S = 60   # max wall-clock time per scout (prevents hanging on slow hosts)
```

#### Thread Safety Concerns & Mitigations

1. **`requests.Session` sharing across threads:**
   - **Risk**: Session objects are thread-safe for HTTP calls (connection pooling is internal).
   - **Mitigation**: Create one session per district (as we do now) and pass it to all scout threads. No changes needed; `Session` is designed for this.

2. **Wayback's `_CDX_SEMAPHORE`:**
   - **Risk**: Already thread-safe (standard `threading.Semaphore`).
   - **Action**: No changes. Wayback and CASB Wayback already serialize via this.

3. **Database telemetry writes (`_record_source_run`):**
   - **Risk**: Multiple threads calling `record_artemis_source_run()` concurrently.
   - **Mitigation**: `PostgresDB` uses a `ThreadedConnectionPool` (min=2, max=20). Pool is thread-safe by design. Each thread gets its own connection. No changes needed.

4. **Manifest dedup (`seen_urls`):**
   - **Dedup happens post-scout** (Phase 2). Candidates from all scouts are collected, then dedup'd in a single-threaded loop. No concurrency during dedup.
   - **Action**: No changes.

5. **Logging:**
   - **Python's `logging` module is thread-safe.** All debug/info/warning calls are atomic.
   - **Action**: No changes.

6. **Blacklist reads:**
   - **Risk**: Blacklist object shared across scout threads.
   - **Mitigation**: Blacklist is read-only during Scout phase. Writes happen during Download (single-threaded Phase 3). No RWLock needed.
   - **Action**: No changes.

#### Performance Expectations

Assuming a district with 10 active sources, 5 running in parallel:

| Scenario | Sequential | Parallel | Speedup |
|----------|-----------|----------|---------|
| Fast scout (1–2s each) | 10–20s | 2–4s | **5–10×** |
| Slow scout (10s each, some overlap) | 100s | 30–40s | **2–3×** |
| Mixed (1–30s per scout, Wayback slowest) | 80–100s | 25–35s | **2.5–3×** |
| **Realistic average (10 active, mixed speed)** | **60–80s** | **20–25s** | **3–4×** |

**Overall run time** (3 districts in parallel via `MAX_WORKERS=3`):
- Before: 200–240s (3 × 60–80s)
- After: 60–75s (parallelism is both inter-district and intra-district)

### Refactoring Roadmap

1. **Create `artemis/scout_pool.py`** — helper module with `run_scouts_parallel()` function.
2. **Refactor Phase 1 in `run_district()`** — replace 15 sequential if-blocks with a loop that builds `scout_tasks`, then submits to `ThreadPoolExecutor`.
3. **Add SCOUT_MAX_WORKERS + SCOUT_TIMEOUT_S to config.py**.
4. **Update tests** — mock `ThreadPoolExecutor` to verify task submission (no actual threading in tests).
5. **No changes needed to**: scorer, downloader, manifest, blacklist, database layer.

### Risks & Mitigations

| Risk | Likelihood | Impact | Mitigation |
|------|-----------|--------|-----------|
| Race condition in database | Low | Data corruption | DB uses ThreadedConnectionPool; telemetry is idempotent. Test with 10+ parallel scouts. |
| Wayback overload (ignoring semaphore) | Medium | 403 block | Semaphore is already in place. Keep it. Test that semaphore works with threaded entry. |
| Session object corruption | Low | Invalid HTTP | `requests.Session` is explicitly designed for thread-safe use. |
| Scout timeout too aggressive | Medium | Incomplete data | Set SCOUT_TIMEOUT_S=60 (generous). Monitor logs. Adjust per feedback. |
| One slow scout blocks district | Low | Wasted time | `as_completed()` returns futures in completion order. Slowest scout doesn't block others. |

---

## Design: Part 2 — Adaptive Source Ladder

### Architecture

#### Historical Yield Lookup

Query `artemis_source_runs` to compute per-(district, scraper) statistics:

```sql
SELECT district_name, scraper,
       COUNT(*) AS attempts,
       SUM(candidates_downloaded) AS total_downloaded,
       MAX(run_started_at) AS last_run_at,
       SUM(candidates_found) / NULLIF(COUNT(*), 0)::FLOAT AS avg_candidates
FROM artemis_source_runs
WHERE run_started_at >= NOW() - INTERVAL '30 days'
GROUP BY district_name, scraper
ORDER BY district_name, total_downloaded DESC;
```

**Interpretation:**
- `total_downloaded = 0` → scraper has historically yielded 0 downloads for this district.
- `total_downloaded > 0` → scraper is productive; prioritize it.
- `last_run_at` → stale runs (>7 days old) are less trusted but still useful.

#### Adaptive Scout Ordering

**Three-tier source ordering:**

1. **Tier 1 (High Yield):** Scrapers with `total_downloaded > 0` in last 30 days, ordered by `total_downloaded DESC`.
   - Example: [wayback: 15, boarddocs: 8, direct: 5]

2. **Tier 2 (Medium Yield):** Scrapers with `total_downloaded = 0` but `attempts > 0` (tried before, no results).
   - Example: [ddg, bing, nctq, union_associations]

3. **Tier 3 (Unexplored):** Scrapers with no history (new district or new scraper).
   - Example: [propublica_990, cde_transparency]

**Full ladder:** Tier 1 + Tier 2 + Tier 3 (fallback if Tiers 1–2 yield nothing).

#### Gap-Aware Coverage Check

After each scout completes, query candidates for year representation:

```python
def _years_covered(candidates: list[dict]) -> set[int]:
    """Extract school-year start integers from candidate metadata."""
    years = set()
    for cand in candidates:
        year_str = cand.get("year", "")
        start_year = _parse_school_year_start(year_str)
        if start_year:
            years.add(start_year)
    return years
```

**Decision logic:**

```python
if gap_aware and gap_target_years:
    all_years_covered = _years_covered(all_candidates)
    gap_years_covered = all_years_covered.intersection(gap_target_years)
    
    if gap_years_covered == set(gap_target_years):
        logger.info("[%s] All gap years (%s) covered after %d scouts — skipping remaining",
                    name, gap_target_years, scouts_run_so_far)
        break  # Skip remaining scouts in the ladder
    elif len(gap_years_covered) > 0:
        logger.info("[%s] %d/%d gap years covered (%s) — continuing ladder",
                    name, len(gap_years_covered), len(gap_target_years), gap_years_covered)
```

#### Full Ladder Run Conditions

Run the *entire* Tier 1 + Tier 2 ladder (skip Tier 3) if:

1. **No gap-aware target:** `gap_target_years` is empty.
2. **Non-gap-aware run:** `--no-gap-aware` flag.
3. **No high-yield sources:** Tier 1 is empty (district has no historical downloads).

Run Tier 3 (exhaustive) if:

1. **Tier 1 + Tier 2 complete, still no gap coverage.** This signals a data drought or new gap years. Exhaustively search via remaining sources (propublica, cde_transparency, html_render).

#### Implementation

Add to `artemis/utils/` a new module `source_ladder.py`:

```python
"""Adaptive source ladder — order scouts by historical yield."""

import logging
from typing import List, Tuple, Optional
from datetime import datetime, timedelta, timezone

logger = logging.getLogger("artemis")

class SourceYield:
    """Historical yield stats for a (district, scraper) pair."""
    def __init__(self, scraper: str, attempts: int, total_downloaded: int, last_run_at: Optional[datetime] = None):
        self.scraper = scraper
        self.attempts = attempts
        self.total_downloaded = total_downloaded
        self.last_run_at = last_run_at or datetime.now(timezone.utc)
    
    def is_productive(self) -> bool:
        """True if this scraper has historically downloaded candidates."""
        return self.total_downloaded > 0
    
    def is_stale(self, days: int = 7) -> bool:
        """True if last run is older than N days."""
        if not self.last_run_at:
            return True
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        return self.last_run_at < cutoff

def fetch_source_yields(db, district_name: str, days: int = 30) -> dict[str, SourceYield]:
    """Query artemis_source_runs for this district's per-scraper history."""
    if not db:
        return {}  # No DB → return empty; caller uses full ladder as fallback
    
    stats = db.get_artemis_source_stats(district_name, days=days)
    yields = {}
    for row in stats:
        scraper = row["scraper"]
        yield_obj = SourceYield(
            scraper=scraper,
            attempts=row["attempts"],
            total_downloaded=row["total_downloaded"] or 0,
            last_run_at=row["last_run_at"],
        )
        yields[scraper] = yield_obj
    return yields

def build_adaptive_ladder(
    scrapers: List[str],
    db,
    district_name: str,
    gap_aware: bool = True,
) -> Tuple[List[str], dict[str, SourceYield]]:
    """Reorder scrapers by historical yield, grouping into tiers.
    
    Returns (ordered_scrapers, yields_dict).
    """
    yields = fetch_source_yields(db, district_name, days=30)
    
    # Tier 1: productive (downloaded > 0)
    tier1 = [s for s in scrapers if yields.get(s, SourceYield(s, 0, 0)).is_productive()]
    tier1.sort(key=lambda s: yields[s].total_downloaded, reverse=True)
    
    # Tier 2: tried but unproductive (attempts > 0, downloaded = 0)
    tier2 = [s for s in scrapers if s not in tier1 and yields.get(s, SourceYield(s, 0, 0)).attempts > 0]
    
    # Tier 3: unexplored (no history)
    tier3 = [s for s in scrapers if s not in tier1 and s not in tier2]
    
    # For now, return Tier 1 + Tier 2; Tier 3 added on demand if needed
    ordered = tier1 + tier2  # + tier3 only if gap coverage fails
    
    logger.info(
        "[%s] adaptive ladder: Tier 1 (%d productive): %s | Tier 2 (%d zero): %s | Tier 3 (%d new): %s",
        district_name, len(tier1), tier1[:3], len(tier2), tier2[:3], len(tier3), tier3[:3],
    )
    
    return ordered, yields

def _parse_school_year_start(school_year: str) -> Optional[int]:
    """Reuse from gap_hunter.py (or import from there)."""
    import re
    if not school_year:
        return None
    m = re.match(r"\s*(20\d\d)", school_year)
    return int(m.group(1)) if m else None

def years_covered_in_candidates(candidates: List[dict]) -> set[int]:
    """Extract school-year start integers from candidate metadata."""
    years = set()
    for cand in candidates:
        year_str = cand.get("year", "")
        start = _parse_school_year_start(year_str)
        if start:
            years.add(start)
    return years
```

#### Integration with `run_district()`

**Pseudocode for modified Phase 1:**

```python
def run_district(d: dict, manifest: Manifest, scrapers: list[str], ...):
    name = d["name"]
    all_candidates = []
    gap_target_years = d.get("_gap_target_years") or []
    
    # ─ Adaptive reorder ─
    from artemis.utils.source_ladder import build_adaptive_ladder, years_covered_in_candidates
    ordered_scrapers, yields = build_adaptive_ladder(scrapers, _get_db(), name, gap_aware=bool(gap_target_years))
    
    # ─ Phase 1: Scout with adaptive stopping ─
    # (Parallel fan-out for each source, but respecting ladder order for *deciding when to stop*)
    
    scouts_run = 0
    for scraper_name in ordered_scrapers:
        logger.info("[%s] ── Scout: %s (priority %d/%d) ────", name, scraper_name, scouts_run + 1, len(ordered_scrapers))
        
        # Run the scout (either via parallel pool or sequentially)
        candidates = _run_scout(name, scraper_name, ...)  # or submit to thread pool
        all_candidates.extend(candidates)
        scouts_run += 1
        
        # ─ Adaptive stop: check gap coverage ─
        if gap_target_years:
            years_found = years_covered_in_candidates(all_candidates)
            gap_years_found = years_found.intersection(gap_target_years)
            
            if gap_years_found == set(gap_target_years):
                logger.info(
                    "[%s] All gap years %s covered after %d scouts — early exit",
                    name, gap_target_years, scouts_run,
                )
                break
            elif scouts_run >= len(ordered_scrapers) // 2 and len(gap_years_found) == 0:
                # Halfway through ladder, no gap coverage yet — add Tier 3
                logger.info(
                    "[%s] %d scouts complete, 0 gap years found — adding exploratory sources",
                    name, scouts_run,
                )
                # Append Tier 3 (propublica, cde_transparency, html_render, etc.)
                # and continue loop (but only once per district)
    
    logger.info("[%s] Scout phase complete: %d scouts, %d total candidates", name, scouts_run, len(all_candidates))
    
    # Continue with Phase 2 & 3 (Score & Download) as before
    ...
```

#### Configuration

Add to `artemis/config.py`:

```python
# Adaptive source ladder
ADAPTIVE_LADDER_ENABLED = True  # False to use fixed scraper order
ADAPTIVE_LADDER_LOOKBACK_DAYS = 30
ADAPTIVE_LADDER_STALE_THRESHOLD_DAYS = 7  # consider yield data stale if >N days old
```

### Refactoring Roadmap

1. **Create `artemis/utils/source_ladder.py`** — yield fetching, tier building, coverage checking.
2. **Add DB method `get_artemis_source_stats(district_name, days=30)`** — aggregate query on `artemis_source_runs`.
3. **Modify Phase 1 in `run_district()`** — call `build_adaptive_ladder()`, iterate in tier order, check gap coverage after each scout.
4. **Add config flags** — ADAPTIVE_LADDER_ENABLED, lookback days.
5. **Update logging** — log source priority tier, why scouts were skipped.
6. **Tests** — mock DB stats, verify ladder ordering, verify early-exit logic.
7. **No changes to**: Score, Download, Blacklist, Manifest.

### Risks & Mitigations

| Risk | Likelihood | Impact | Mitigation |
|------|-----------|--------|-----------|
| Wrong year extraction | Low | False early exit | Test `_parse_school_year_start()` with all formats: "2024-25", "2024", "2024-2025", etc. Unit test. |
| DB stats lag (stale data) | Medium | Wrong tier order | Use 30-day lookback; stale >7 days → add to Tier 2 not Tier 1. Monitor log alignment with actual yields. |
| Rare gap year covered by Tier 3 only | Low | Missed download | Fallback: if gap_coverage == 0 after Tier 2, add Tier 3 automatically. Log loudly. |
| Overhead of DB query | Low | +100ms per district | Query is indexed (idx_artemis_source_runs_district_time). Cache per batch if needed. |
| Empty DB (no history) | Low | No adaptation | Falls back to `ordered_scrapers = scrapers` (original list). Behavior unchanged. |

---

## Design: Part 3 — Integrated Schema

### Per-Source Yield Thresholds

**Recommended thresholds for "productive" classification:**

| Source Category | Definition | Rationale |
|-----------------|-----------|-----------|
| **High Yield** | `total_downloaded ≥ 1` | Any successful download in last 30d. Prioritize. |
| **Medium Yield** | `attempts ≥ 3, total_downloaded = 0` | Regularly tried but never yielded. Run in Tier 2 (fallback). |
| **No History** | `attempts = 0` | Tier 3 (exhaustive fallback). |
| **Stale** | `last_run_at < 7 days ago` | Less trusted; consider moving to Tier 2 even if previously productive. |

**Rationale:**
- Threshold = 1 is permissive. Even a single historically successful scout is worth re-running.
- 3-attempt threshold prevents random noise from creating Tier 2 clutter.
- 7-day staleness window balances "recent = reliable" with "don't reorder too aggressively."

### Integration with Gap-Aware Targeting

**Behavior matrix:**

| Condition | Ladder Ordering | Stop Logic |
|-----------|-----------------|-----------|
| No gap-aware, no DB | Fixed order (all 15 scrapers) | Run all |
| Gap-aware, DB available | Tier 1 + Tier 2 (adaptive) | Stop when all gap_years covered |
| Gap-aware, no DB | Fixed order (all 15 scrapers) | Stop when all gap_years covered |
| No gap-aware, DB available | Tier 1 + Tier 2 (adaptive) | Run all Tier 1 + 2 |

**Outcome:**
- Adaptive ladder **multiplies** efficiency when gap-aware is on.
- Works gracefully without DB (skips adaptive, uses fixed order but still gap-checks).
- Non-gap-aware runs still benefit from adaptive reordering (fewer zero-yield scouts).

### Retry & Failure Logic

**Per-scout failures:**
- Scout raises exception → logged, telemetry recorded with `status='error'`, move to next scout.
- 503 on gateway, 429 on rate-limit → handled inside each scout (backoff, retry). Not special-cased by ladder.

**No special logic needed:**
- Ladder doesn't care *why* a scout failed (404, 503, timeout, etc.).
- Each scout's error is best-effort; if it fails, we move on to the next.
- Telemetry records the failure so next run's ladder will deprioritize a consistently broken source.

### Interaction with Existing Features

#### With `--skip-fresh`
- Adaptive ladder speeds up *all* districts, including skipped ones.
- Skipped districts don't run; ladder isn't consulted. No interaction.

#### With `--stage`
- Scout parallelism + adaptive ladder → faster Scout phase.
- Same candidates enter Stage phase (no change to Stage logic).
- Stage benefits from faster Scout → faster overall `--stage` workflow.

#### With `--dry-run`
- When dry-run, Scout phase is skipped entirely.
- No interaction.

#### With LLM Sidecar (`review_borderline`)
- Parallelism doesn't affect Score/Download phases.
- LLM sidecar uses the same candidates whether scouts ran in parallel or sequential.
- No interaction.

#### With Wayback Semaphore
- Wayback's `_CDX_SEMAPHORE` is *per-district* global.
- Parallel scouts within one district will contend on this semaphore (by design).
- Wayback + CASB Wayback will serialize on entry (good).
- Multi-district parallelism (via `MAX_WORKERS=3`) also contends, but across districts (intentional, polite).
- No change to semaphore logic.

#### With Session Budget (`MAX_SESSION_MB`)
- Scout phase doesn't consume budget (no downloads).
- Budget is checked during Download phase (Phase 3).
- Parallelism in Scout doesn't affect budget checks.
- No interaction.

---

## Design: Part 4 — Rollout & Validation

### Phased Approach

**Phase 1: Parallelism Only (Week 1–2)**
- Implement intra-district scout parallelism (`ThreadPoolExecutor`, 8 threads).
- Run on staging for 5 days.
- Verify: no 503s from Wayback, no database errors, no race conditions.
- Measure: 3–4× speedup on 10-source districts.
- Commit if clean.

**Phase 2: Adaptive Ladder (Week 3–4)**
- Add `source_ladder.py` and adaptive reordering.
- Start with `ADAPTIVE_LADDER_ENABLED = False` (feature flag).
- Run non-blocking on prod, log ladder decisions.
- Verify: ladder ordering makes sense, gap-coverage logic is correct.
- Enable flag after 1 week of log analysis.
- Measure: 30–50% fewer scouts per district (estimated from logs).

**Phase 3: Integration & Hardening (Week 5+)**
- Combine parallelism + adaptive ladder.
- Add circuit breaker: if parallelism causes 3+ failures per run, fall back to sequential.
- Monitor: Wayback backoff state, per-district timing, candidate counts.
- Adjust `SCOUT_MAX_WORKERS`, `SCOUT_TIMEOUT_S` based on observed behavior.

### Monitoring & Observability

**Metrics to track (in logs and dashboards):**

1. **Scout phase duration per district** (histogram)
   - Target: <30s median for 10-source districts (was 60–80s).
   - Alert: >120s (regression).

2. **Parallelism contention** (log % of scouts running in parallel)
   - Target: >60% of scout time spent with 3+ concurrent scouts.

3. **Ladder reordering effectiveness** (% scouts skipped via early-exit)
   - Target: >30% of districts skip 3+ scouts via gap coverage.
   - Log: "[district] Skipped 8 scouts via early exit".

4. **Wayback semaphore contention** (log wait times on acquire)
   - Target: <100ms median wait per scout.
   - Alert: >5s (indicates semaphore misconfiguration).

5. **Candidates per scout** (histogram by scraper)
   - Validate: top 5 sources produce 85%+ of candidates.
   - Watch: if Tier 3 suddenly becomes productive, revisit thresholds.

6. **Early-exit false positives** (gap_years marked covered, but candidate filtered later)
   - Target: 0 (early exit is based on raw candidates, pre-filter).
   - Alert: >5% (indicates year extraction bug).

### Fallback & Rollback

**If parallelism breaks:**
1. Set `SCOUT_MAX_WORKERS = 1` in config.
2. Redeploy.
3. Scout phase reverts to sequential (same as today).
4. No code changes required; configuration only.

**If adaptive ladder breaks:**
1. Set `ADAPTIVE_LADDER_ENABLED = False` in config.
2. Redeploy.
3. Scout phase reverts to fixed scraper order (same as today).
4. No code changes required; configuration only.

**Worst case:** Revert to a prior commit (both features are opt-in).

---

## Design: Part 5 — Estimated Complexity & Risk

### Refactoring Size Estimates

| Component | Lines Changed | Complexity | Effort (days) |
|-----------|--------------|-----------|--------------|
| `scout_pool.py` (new) | ~150 | Medium | 1 |
| `source_ladder.py` (new) | ~250 | Medium | 1–2 |
| `artemis/main.py` refactor (Phase 1) | ~100 | Low | 1 |
| `artemis/main.py` refactor (Phase 2) | ~80 | Low | 1 |
| `postgres_db.py` (new method) | ~20 | Low | 0.5 |
| `artemis/config.py` (new constants) | ~10 | None | 0.25 |
| Tests (parallelism + ladder) | ~400 | High | 2–3 |
| **Total** | **~1,000** | **Medium** | **6–9 days** |

### Risk Analysis

**High Risk:**
- Thread safety in Scout phase (mitigated: extensive testing, DB uses ThreadedConnectionPool).
- Wayback semaphore misconfiguration (mitigated: semaphore already proven, minimal changes).

**Medium Risk:**
- Year extraction bugs in gap-coverage check (mitigated: unit tests, alerting on false positives).
- DB query performance (mitigated: query is indexed, add caching if needed).
- Ladder reordering causing stale data prioritization (mitigated: 7-day stale threshold, Tier 2 fallback).

**Low Risk:**
- Configuration-only rollback (easy).
- Existing code paths unchanged if feature flags disabled.

### Testing Strategy

**Unit Tests:**
- `test_scout_pool.py` — mock `ThreadPoolExecutor`, verify task submission, timeout handling.
- `test_source_ladder.py` — tier building, year extraction, coverage logic.
- Existing tests remain unchanged (backward compatible).

**Integration Tests:**
- Run parallelism on 5 test districts, verify candidate counts match sequential runs.
- Run ladder on 10 districts with mock DB stats, verify reordering and early-exit.
- Run full suite (parallelism + ladder) on 5 districts.

**Smoke Tests (Staging):**
- Full Artemis run on Colorado registry.
- Compare vs. serial baseline: candidate counts (must match), timing (must improve), errors (must not increase).

---

## Conclusion

These two improvements address a clear performance bottleneck in the Scout phase of Artemis:

1. **Intra-district parallelism** realizes 3–4× speedup by exploiting host-independence of rate limits.
2. **Adaptive source ladder** saves 30–50% of scout time by prioritizing high-yield sources and stopping early when gaps are covered.

Combined:
- **Overall Scout speedup:** 5–10×.
- **Risk:** Low to medium, with easy fallback via configuration.
- **Complexity:** ~1,000 lines, ~6–9 days to implement + test.
- **Integration:** Orthogonal to existing gap-aware, LLM sidecar, and download phases.
- **Benefit:** 15–30s saved per district × 50+ districts = 12.5–25 minutes saved per full run (if all districts have 10+ active sources).

Recommend:
- Implement Part 1 (parallelism) first for immediate wins.
- Add Part 2 (adaptive ladder) after parallelism is proven stable.
- Use feature flags for both to enable rapid rollback if issues arise.
