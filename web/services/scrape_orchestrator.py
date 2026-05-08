"""
Scrape orchestration service - manages the full scrape lifecycle.

Refactored from the 286-line run_scrape() God function into a
clean, testable, service-oriented architecture.
"""
import hashlib
import logging
import os
import random
import threading
import time
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from scrapers.base import BaseScraper, ScraperBlocked
from storage.postgres_db import PostgresDB, _now
from utils.config_loader import (
    find_pattern_section,
    hash_categories_by_section,
    load_job_titles,
)
from web.services.scrape_anomaly import check_anomalies, check_silent_exclusion, check_missing_locations
from utils.slack import notify as slack_notify
from utils.scraper_config_loader import (
    DISTRICT_TIMEOUT,
    MAX_RETRIES,
    INTER_DISTRICT_JITTER_MIN,
    INTER_DISTRICT_JITTER_MAX,
    RETRY_DELAY_MIN,
    RETRY_DELAY_MAX,
    AUTO_DISABLE_THRESHOLD,
    STALENESS_THRESHOLD_PERCENT,
)

logger = logging.getLogger(__name__)


class ScrapeResult:
    """Container for scrape run results and metrics.

    Thread-safe: all mutations go through the lock since lightweight
    scrapers run in parallel via ThreadPoolExecutor.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.total_new_jobs = 0
        self.excluded_jobs: List[Tuple[str, str, str]] = []  # (title, district, reason)
        self.missing_location_jobs: List[Tuple[str, str]] = []  # (title, district)
        self.zero_job_districts: List[str] = []
        self.district_job_counts: Dict[str, int] = {}
        self.district_scrapers: Dict[str, str] = {}
        self.stale_districts: List[Tuple[str, int, int]] = []  # (name, prev, curr)
        self.auto_disabled_districts: List[str] = []
        self.url_updated_districts: List[Tuple[str, str, str]] = []  # (name, old, new)
        self.prev_counts: Dict[str, int] = {}
        self.district_errors: Dict[str, str] = {}  # name -> error message
        self.skipped_districts: List[str] = []  # circuit-breaker skipped districts
        self.silent_exclusion_districts: List[Tuple[str, int, int]] = []  # (name, uncategorized, total)
        self.missing_location_districts: List[Tuple[str, int, int]] = []  # (name, missing, total)


class PlaywrightContext:
    """Manages shared Playwright browser lifecycle."""

    def __init__(self):
        self._pw_context = None
        self._browser = None

    def __enter__(self):
        """Launch shared browser for all scrapers in this run."""
        try:
            from playwright.sync_api import sync_playwright
            self._pw_context = sync_playwright().start()
            self._browser = self._pw_context.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-blink-features=AutomationControlled",
                    "--single-process",
                    "--disable-gpu",
                    "--js-flags=--max-old-space-size=256",
                ],
            )
            BaseScraper._shared_browser = self._browser
            logger.info("Shared Playwright browser launched for scrape run.")
        except Exception as exc:
            logger.info("Playwright not available — browser scrapers will self-manage: %s", exc)
            self._pw_context = None
            self._browser = None
        return self._browser

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Clean up browser and Playwright context."""
        # Always clear shared browser ref, even if close() throws
        BaseScraper._shared_browser = None
        try:
            if self._browser:
                self._browser.close()
            if self._pw_context:
                self._pw_context.stop()
        except Exception as exc:
            logger.warning("Error closing Playwright: %s", exc)


# Heavyweight classification is derived from scraper metadata at runtime.
# See BaseScraper.requires_browser — scrapers that need Playwright set it to True.
# This replaces the old hardcoded HEAVYWEIGHT_SCRAPERS frozenset so adding
# a new Playwright scraper can't silently run in the parallel pool.

def _scraper_requires_browser(scraper_type: str) -> bool:
    """Check if a scraper type requires Playwright by inspecting the class attribute."""
    from scrapers.registry import _SCRAPER_MAP
    dotted = _SCRAPER_MAP.get(scraper_type)
    if not dotted:
        return False
    module_path, class_name = dotted.split(":")
    import importlib
    try:
        module = importlib.import_module(module_path)
        cls = getattr(module, class_name)
        return getattr(cls, "requires_browser", False)
    except (ImportError, AttributeError):
        return False

def _is_silent_zero(
    *,
    district: str,
    current_jobs: int,
    current_dur: float,
    current_errors: str,
    prev_jobs: int,
) -> bool:
    """Return True if this scrape run looks like an ATS burst-throttle
    (200 OK + 0 results, sub-5s) rather than a legitimate empty result.

    Conditions (all must be true):
      - current run returned 0 jobs
      - duration < 5s (real scrapes that find 0 take longer; burst-throttle
        replies arrive immediately)
      - no error logged (ScraperBlocked / timeout would have set one)
      - previous successful run had > 5 jobs (rules out districts that
        legitimately post nothing for stretches — Pueblo class)

    Kept as a free function so it's trivially unit-testable without
    spinning up an orchestrator + db.
    """
    if current_jobs != 0:
        return False
    if current_dur >= 5.0:
        return False
    if (current_errors or "").strip():
        return False
    if prev_jobs <= 5:
        return False
    return True


def _check_fingerprint_regression(
    district: str, prev: dict, current: dict,
) -> None:
    """Log warnings if structural fingerprint regressed significantly."""
    # Location coverage dropped >30%
    prev_loc = prev.get("location_coverage_pct", 1.0)
    curr_loc = current.get("location_coverage_pct", 1.0)
    if prev_loc > 0.5 and curr_loc < prev_loc * 0.7:
        logger.warning(
            "[%s] FINGERPRINT: location coverage dropped %.0f%% → %.0f%%",
            district, prev_loc * 100, curr_loc * 100,
        )

    # Title diversity dropped >30%
    prev_div = prev.get("title_diversity_ratio", 1.0)
    curr_div = current.get("title_diversity_ratio", 1.0)
    if prev_div > 0.5 and curr_div < prev_div * 0.7:
        logger.warning(
            "[%s] FINGERPRINT: title diversity dropped %.0f%% → %.0f%%",
            district, prev_div * 100, curr_div * 100,
        )

    # Avg title length changed dramatically (>50%)
    prev_len = prev.get("avg_title_len", 0)
    curr_len = current.get("avg_title_len", 0)
    if prev_len > 10 and abs(curr_len - prev_len) / prev_len > 0.5:
        logger.warning(
            "[%s] FINGERPRINT: avg title length changed %.1f → %.1f",
            district, prev_len, curr_len,
        )


# Max parallel lightweight scrapers
LIGHTWEIGHT_MAX_WORKERS = 2


class DistrictScraper:
    """Handles scraping a single district with retry logic."""

    def __init__(
        self,
        district_config: Dict[str, Any],
        scraping_settings: Dict[str, Any],
        db: PostgresDB,
        title_patterns: List[Dict],
    ):
        self.district_config = district_config
        self.scraping_settings = scraping_settings
        self.db = db
        self.title_patterns = title_patterns
        self.name = district_config["name"]
        self.scraper_type = district_config["scraper"]
        self.url = district_config["url"]

    @property
    def is_heavyweight(self) -> bool:
        return _scraper_requires_browser(self.scraper_type)

    def scrape_with_retry(self) -> Tuple[Optional[Any], List[Any], float]:
        """
        Execute scraping with timeout and retry logic.

        Returns:
            (scraper, listings, duration_seconds)
        """
        from scrapers.registry import get_scraper

        start_time = time.time()
        uses_browser = _scraper_requires_browser(self.scraper_type)

        scraper = None
        raw_listings = []

        for attempt in range(1, MAX_RETRIES() + 1):
            try:
                if uses_browser:
                    # Browser scrapers must run in same thread as shared browser
                    scraper, raw_listings = self._scrape_district()
                else:
                    # Non-browser scrapers use ThreadPoolExecutor for timeout safety
                    # Adaptive timeout: 3x historical avg or default, whichever is larger
                    timeout = DISTRICT_TIMEOUT()
                    avg = getattr(self, '_avg_duration', None)
                    if avg and avg > 10:
                        timeout = max(timeout, int(avg * 3))
                    try:
                        with ThreadPoolExecutor(max_workers=1) as executor:
                            future = executor.submit(self._scrape_district)
                            scraper, raw_listings = future.result(timeout=timeout)
                    except RuntimeError as e:
                        if "cannot schedule new futures after" in str(e):
                            # Graceful shutdown - interpreter is closing
                            logger.info("Scrape interrupted by shutdown for %s", self.name)
                            return (None, [], 0.0)
                        raise
                break  # Success
            except FuturesTimeoutError:
                if attempt < MAX_RETRIES():
                    delay = random.uniform(RETRY_DELAY_MIN(), RETRY_DELAY_MAX())
                    logger.warning(
                        "Scrape attempt %d/%d timed out for %s — retrying in %.1fs",
                        attempt, MAX_RETRIES(), self.name, delay,
                    )
                    time.sleep(delay)
                else:
                    raise  # Final attempt failed

        duration = time.time() - start_time
        return scraper, raw_listings, duration

    def _scrape_district(self) -> Tuple[Any, List[Any]]:
        """Internal scraping logic."""
        from scrapers.registry import get_scraper
        s = get_scraper(self.district_config, self.scraping_settings)
        return s, s.fetch_listings()


class ScrapeOrchestrator:
    """
    Orchestrates the full scraping lifecycle for all active districts.

    Responsibilities:
    - Manage scrape lock to prevent concurrent runs
    - Initialize Playwright browser for browser-based scrapers
    - Scrape each active district with retry logic
    - Track metrics: new jobs, exclusions, failures, staleness
    - Auto-disable districts after consecutive failures
    - Send email notifications
    """

    def __init__(self, db: PostgresDB, project_root: Path):
        self.db = db
        self.project_root = project_root

    MAX_TOTAL_RUN_TIME = int(os.environ.get("MAX_SCRAPE_RUN_TIME", 90 * 60))  # default 90 min

    def run_scrape(self, heavyweight_only: bool = False, lightweight_only: bool = False) -> ScrapeResult:
        """
        Execute a scrape cycle across active districts.

        Args:
            heavyweight_only: Only run Playwright-based scrapers (RedRover, Oracle, etc.)
            lightweight_only: Only run HTTP-based scrapers (AppliTrack, Workday, etc.)

        Returns:
            ScrapeResult with metrics and detected issues

        Note: Lock management is handled by the caller (run_scrape() in lifecycle.py)
        """
        result = ScrapeResult()
        run_start = time.time()

        try:
            logger.info("Starting scheduled scrape run.")

            # Load job title patterns for categorization/exclusion
            config_dir = self.project_root / "config"
            title_patterns = load_job_titles(str(config_dir / "job_titles.txt"))

            # Get previous run counts for staleness detection
            try:
                result.prev_counts = self.db.get_previous_scrape_counts()
            except Exception as exc:
                logger.warning("Failed to get previous counts: %s", exc)
                result.prev_counts = {}

            # Scraping settings for all districts
            from scrapers.base import _random_ua
            scraping_settings = {
                "request_delay_seconds": 2,
                "request_timeout_seconds": 30,
                "user_agent": _random_ua(),
                "max_retries": 2,
            }

            districts = self.db.get_districts(active_only=True)

            # Load historical response times for adaptive timeout
            try:
                self._avg_durations = self.db.get_avg_scrape_durations()
            except Exception:
                self._avg_durations = {}

            # Load persistent rate-limit delays
            try:
                self._district_delays = self.db.get_all_district_base_delays()
            except Exception:
                self._district_delays = {}

            # Circuit breaker: skip districts marked as needing repair,
            # but auto-retry up to 2 per cycle if cooldown (24h) has elapsed.
            try:
                repair_set = set(self.db.get_districts_needing_repair())
                retry_set: set[str] = set()
                if repair_set:
                    try:
                        eligible = self.db.get_repair_districts_eligible_for_retry(cooldown_hours=24)
                        retry_set = set(eligible[:5])  # max 5 retries per cycle
                        if retry_set:
                            logger.info(
                                "Self-heal: auto-retrying %d circuit-broken district(s): %s",
                                len(retry_set), ", ".join(sorted(retry_set)),
                            )
                    except Exception as exc:
                        logger.warning("Self-heal retry check failed: %s", exc)

                    still_skipped = repair_set - retry_set
                    if still_skipped:
                        logger.info("Circuit breaker: skipping %d districts needing repair: %s",
                                    len(still_skipped), ", ".join(sorted(still_skipped)))
                    result.skipped_districts = sorted(still_skipped)
                    districts = [d for d in districts if d["name"] not in still_skipped]
            except Exception as exc:
                logger.warning("Circuit breaker check failed (proceeding with all): %s", exc)
                retry_set = set()

            self._retry_set = retry_set  # stash for auto-heal in _scrape_district

            # Split into lightweight (API) and heavyweight (browser) groups
            lightweight = []
            heavyweight = []
            for dist in districts:
                district_config = {
                    "name": dist["name"],
                    "url": dist["url"],
                    "scraper": dist["scraper"],
                }
                # Per-district rate-limit delay from previous cycle
                dist_settings = dict(scraping_settings)
                saved_delay = self._district_delays.get(dist["name"])
                if saved_delay and saved_delay > 1.0:
                    dist_settings["initial_base_delay"] = saved_delay
                    logger.debug("[%s] Starting with saved base_delay=%.1f", dist["name"], saved_delay)
                ds = DistrictScraper(district_config, dist_settings, self.db, title_patterns)
                ds._avg_duration = self._avg_durations.get(dist["name"])
                if ds.is_heavyweight:
                    heavyweight.append(ds)
                else:
                    lightweight.append(ds)

            # Filter phases based on mode
            if lightweight_only:
                heavyweight = []
            if heavyweight_only:
                lightweight = []

            logger.info(
                "Scrape plan: %d lightweight (parallel, max %d) + %d heavyweight (sequential)%s",
                len(lightweight), LIGHTWEIGHT_MAX_WORKERS, len(heavyweight),
                " [lightweight-only]" if lightweight_only else (" [heavyweight-only]" if heavyweight_only else ""),
            )

            # Phase 1: Run lightweight scrapers in parallel
            if lightweight:
                logger.info("── Phase 1: %d lightweight scrapers ──", len(lightweight))
                with ThreadPoolExecutor(max_workers=LIGHTWEIGHT_MAX_WORKERS) as pool:
                    futures = {}
                    for ds in lightweight:
                        elapsed = time.time() - run_start
                        if elapsed > self.MAX_TOTAL_RUN_TIME:
                            result.district_errors["__watchdog__"] = (
                                f"Global timeout after {elapsed / 60:.0f}m"
                            )
                            break
                        futures[pool.submit(self._scrape_district, ds, result)] = ds.name

                    for future in futures:
                        try:
                            future.result(timeout=DISTRICT_TIMEOUT() * 2)
                        except Exception as exc:
                            name = futures[future]
                            logger.error("Lightweight scrape failed for %s: %s", name, exc)
                            with result._lock:
                                result.district_errors[name] = str(exc)

            # Phase 2: Run heavyweight scrapers sequentially — one browser per district
            # to keep memory usage bounded on constrained instances (Render 1GB).
            if heavyweight:
                logger.info("── Phase 2: %d heavyweight scrapers (sequential, per-district browser) ──", len(heavyweight))
                for idx, ds in enumerate(heavyweight):
                    elapsed = time.time() - run_start
                    if elapsed > self.MAX_TOTAL_RUN_TIME:
                        msg = (
                            f"Global timeout after {elapsed / 60:.0f}m "
                            f"({idx}/{len(heavyweight)} heavyweight completed)"
                        )
                        logger.warning("⏱ %s — breaking heavyweight loop.", msg)
                        result.district_errors["__watchdog__"] = msg
                        break

                    if idx > 0:
                        jitter = random.uniform(
                            INTER_DISTRICT_JITTER_MIN(),
                            INTER_DISTRICT_JITTER_MAX()
                        )
                        logger.info("Waiting %.1fs before next heavyweight district...", jitter)
                        time.sleep(jitter)

                    with PlaywrightContext():
                        self._scrape_district(ds, result)

                    # Force garbage collection after browser closes to reclaim memory
                    import gc
                    gc.collect()

            # Post-game summary report
            total_time = time.time() - run_start
            h, rem = divmod(int(total_time), 3600)
            m, s = divmod(rem, 60)
            real_errors = {k: v for k, v in result.district_errors.items() if not k.startswith("__")}
            successful = len(result.district_job_counts) - len(real_errors)
            logger.info(
                "═══ Scrape Summary ═══  Districts: %d | Successful: %d | "
                "Failed/Blocked: %d | New Jobs: %d | Time: %02d:%02d:%02d",
                len(result.district_job_counts),
                successful,
                len(real_errors),
                result.total_new_jobs,
                h, m, s,
            )

        except Exception as exc:
            logger.error("Fatal error during scrape run: %s", exc)

        return result

    def _scrape_district(
        self,
        scraper: DistrictScraper,
        result: ScrapeResult
    ) -> None:
        """
        Scrape a single district and update the result object.

        Handles:
        - Timeout and error cases
        - Job filtering and categorization
        - Staleness detection
        - Auto-disable logic
        - URL redirect updates
        """
        from utils.text_match import matches_any_title, get_exclusion_reason

        name = scraper.name
        logger.info("── Starting %s [%s]", name, scraper.scraper_type)

        # Record when this district's scrape began — used as the deactivation
        # cutoff reference so only jobs unseen since before this run are marked inactive.
        district_start_time = _now()

        try:
            scraper_obj, raw_listings, duration = scraper.scrape_with_retry()

            logger.info("✓ %s — %d listings (%.1fs)", name, len(raw_listings), duration)

            # Fill in missing locations via Gemini (strict: only applies high-
            # confidence inferences; low-confidence jobs remain blank and
            # continue through missing-location tracking below). Runs before
            # _categorize_jobs so the inferred location feeds location-aware
            # category matching.
            self._infer_missing_locations(name, raw_listings)

            # Categorize jobs in memory (no DB writes, no shared-state mutation)
            matched_listings = self._categorize_jobs(name, raw_listings, scraper.title_patterns, result)

            # All result mutations below are protected by the lock for thread safety
            # during parallel lightweight scraping (Phase 1).
            with result._lock:
                result.district_job_counts[name] = len(raw_listings)
                result.district_scrapers[name] = scraper.scraper_type

                # Check for URL redirect and persist if meaningful
                if getattr(scraper_obj, "_redirected_url", None):
                    new_url = scraper_obj._redirected_url
                    if new_url != scraper.url:
                        logger.info("%s: URL updated %s → %s", name, scraper.url, new_url)
                        self.db.update_district_url(name, new_url)
                        result.url_updated_districts.append((name, scraper.url, new_url))

                # Handle zero-job case
                if not raw_listings:
                    result.zero_job_districts.append(name)
                    self._check_auto_disable(name, result)

                # Staleness detection
                self._check_staleness(name, len(raw_listings), result)

                # Track missing locations
                self._check_missing_locations(name, raw_listings, result)

            # Run anomaly detection before committing
            run_status = check_anomalies(
                self.db,
                district=name,
                jobs_found=len(raw_listings),
                raw_listings=raw_listings,
            )

            # Silent-exclusion check: catches districts whose scraper works but
            # whose title format drifted past our patterns (e.g. BVSD's
            # "Teacher-Language Arts" format). Counts only "no category match"
            # exclusions, not legitimate exclusion terms like "substitute".
            uncat_count = sum(
                1 for t, d, r in result.excluded_jobs
                if d == name and r == "no category match"
            )
            if check_silent_exclusion(name, len(raw_listings), uncat_count):
                with result._lock:
                    result.silent_exclusion_districts.append(
                        (name, uncat_count, len(raw_listings))
                    )

            # Missing-location anomaly: catches scraper drift where location
            # extraction silently breaks. Uses the raw missing-location count
            # already tracked per-district by _check_missing_locations above.
            empty_loc = sum(1 for l in raw_listings if not (l.location and l.location.strip()))
            if check_missing_locations(name, len(raw_listings), empty_loc):
                with result._lock:
                    result.missing_location_districts.append(
                        (name, empty_loc, len(raw_listings))
                    )

            # Compute content hash for stale HTML detection
            content_hash = ""
            if raw_listings:
                sig = "|".join(sorted(f"{l.title}:{l.location}" for l in raw_listings))
                content_hash = hashlib.md5(sig.encode()).hexdigest()[:12]

            # Compute structural fingerprint for format-change detection
            fingerprint = {}
            if raw_listings:
                titles = [l.title for l in raw_listings]
                locs_filled = sum(1 for l in raw_listings if l.location and l.location.strip())
                fingerprint = {
                    "unique_titles": len(set(titles)),
                    "total_listings": len(raw_listings),
                    "avg_title_len": round(sum(len(t) for t in titles) / len(titles), 1),
                    "location_coverage_pct": round(locs_filled / len(raw_listings), 2),
                    "title_diversity_ratio": round(len(set(titles)) / len(titles), 2),
                }

            # Atomically commit all jobs + scrape log for this district.
            # If any DB write fails the whole district is rolled back — no
            # half-committed district data.
            new_this_district = 0
            with self.db.transaction() as cur:
                for listing in matched_listings:
                    if self.db.upsert_job_cur(listing, cur):
                        new_this_district += 1
                self.db.log_scrape_run_cur(
                    cur,
                    district=name,
                    jobs_found=len(raw_listings),
                    jobs_matched=len(matched_listings),
                    new_jobs=new_this_district,
                    duration_seconds=duration,
                    status=run_status,
                    content_hash=content_hash,
                    scraper_type=scraper.scraper_type,
                    fingerprint=fingerprint,
                )

            # Silent-zero detection: ATS burst-throttle (esp. AppliTrack /
            # Frontline) returns 200 OK + 0 results in <1s when too many
            # of our parallel scrapes hit them at once. Looks identical to
            # a real "no jobs posted" run on the surface; the tells are
            # (a) prior run had real jobs, (b) duration ~0s, (c) no error.
            # Flag for a separate sequential rescue pass — DON'T retry inline,
            # that just recreates the burst. See web/services/silent_zero_rescue.py.
            prev_jobs_for_district = result.prev_counts.get(name, 0) or 0
            if _is_silent_zero(
                district=name,
                current_jobs=len(raw_listings),
                current_dur=duration,
                current_errors="",
                prev_jobs=prev_jobs_for_district,
            ):
                try:
                    self.db.flag_silent_zero(name)
                    logger.warning(
                        "[%s] SILENT ZERO suspected (prev=%d, dur=%.1fs) — "
                        "queued for rescue pass",
                        name, prev_jobs_for_district, duration,
                    )
                except Exception as exc:
                    logger.warning(
                        "[%s] flag_silent_zero failed: %s", name, exc,
                    )

            # Stale content detection: warn if page content unchanged for 30+ days
            if content_hash:
                try:
                    hash_age = self.db.get_content_hash_age(name)
                    if hash_age is not None and hash_age >= 30:
                        logger.warning(
                            "[%s] STALE CONTENT: page unchanged for %d days — "
                            "district may have stopped updating their ATS",
                            name, hash_age,
                        )
                except Exception as exc:
                    logger.debug("Content hash age check failed for %s: %s", name, exc)

            # Fingerprint regression: warn if structural properties changed significantly
            if fingerprint:
                try:
                    prev_fp = self.db.get_previous_fingerprint(name)
                    if prev_fp:
                        _check_fingerprint_regression(name, prev_fp, fingerprint)
                except Exception as exc:
                    logger.debug("Fingerprint regression check failed for %s: %s", name, exc)

            with result._lock:
                result.total_new_jobs += new_this_district

            # Persist rate-limit delay for next cycle
            try:
                final_delay = getattr(scraper_obj, "_base_delay", 1.0)
                if final_delay > 1.0:
                    self.db.set_district_base_delay(name, final_delay)
                elif name in getattr(self, "_district_delays", {}):
                    # Was elevated, now recovered — reset
                    self.db.set_district_base_delay(name, 1.0)
            except Exception as exc:
                logger.debug("Failed to persist base_delay for %s: %s", name, exc)

            # Self-heal: if this was a circuit-broken district that found
            # jobs on retry, auto-clear the repair flag.
            if raw_listings and name in getattr(self, "_retry_set", set()):
                try:
                    self.db.set_district_needs_repair(name, False)
                    logger.info(
                        "Self-heal: %s recovered (%d jobs) — circuit breaker auto-cleared",
                        name, len(raw_listings),
                    )
                except Exception as exc:
                    logger.warning("Self-heal: failed to clear repair for %s: %s", name, exc)

            # Deactivate jobs that weren't seen in this run.
            # Only runs after a successful scrape — if we error out we don't
            # know whether the scrape was complete, so we don't deactivate.
            # 72-hour grace window absorbs ATS maintenance windows.
            if raw_listings:
                try:
                    self.db.deactivate_missing_jobs(name, district_start_time, grace_hours=72)
                except Exception as exc:
                    logger.warning("[%s] Deactivation sweep failed: %s", name, exc)

            # Layer 3 (soft): peak-baseline drift alert. Wraps in try/except
            # so a tracker bug never blocks a successful scrape commit.
            # Pass both raw and matched counts so the alert can disambiguate
            # scraper-layer drops (pagination broke) from categorization-
            # layer drops (seasonal mix shift, e.g. Academy 20 in May where
            # raw stays flat but matched drops as exclusion-heavy summer
            # postings come online).
            if raw_listings:
                try:
                    self._check_peak_drift(name, len(raw_listings), len(matched_listings))
                except Exception as exc:
                    logger.debug("Peak drift check failed for %s: %s", name, exc)

        except FuturesTimeoutError:
            duration = (_now() - district_start_time).total_seconds()
            error_msg = f"Timed out after {DISTRICT_TIMEOUT()}s"
            logger.error("✗ %s — timed out after %ds", name, DISTRICT_TIMEOUT())
            with result._lock:
                result.district_errors[name] = error_msg
            self.db.log_scrape_run(
                district=name,
                errors=error_msg,
                duration_seconds=duration,
                scraper_type=scraper.scraper_type,
            )
            # Keep existing jobs active — don't wipe on transient failure
            self._preserve_jobs_on_failure(name)

        except ScraperBlocked as exc:
            duration = (_now() - district_start_time).total_seconds()
            error_msg = f"Blocked: {exc}"
            logger.warning("✗ %s — blocked: %s", name, exc)
            with result._lock:
                result.district_errors[name] = error_msg
            self.db.log_scrape_run(
                district=name,
                errors=error_msg,
                duration_seconds=duration,
                scraper_type=scraper.scraper_type,
            )
            self._preserve_jobs_on_failure(name)
            self._maybe_diagnose_on_failure_streak(name, scraper.scraper_type)

        except Exception as exc:
            duration = (_now() - district_start_time).total_seconds()
            error_msg = str(exc)
            logger.error("✗ %s — error: %s", name, exc)
            with result._lock:
                result.district_errors[name] = error_msg
            self.db.log_scrape_run(
                district=name,
                errors=error_msg,
                duration_seconds=duration,
                scraper_type=scraper.scraper_type,
            )
            self._preserve_jobs_on_failure(name)
            self._maybe_diagnose_on_failure_streak(name, scraper.scraper_type)

    def _check_peak_drift(
        self,
        district_name: str,
        raw_count: int,
        matched_count: int,
    ) -> None:
        """Layer 3 — soft drift alert.

        Tracks the 90-day peak on RAW scrape count (jobs_found) — that's
        the genuine scraper-capacity signal. The matched count is included
        in the alert message so the reader can tell scraper-layer drift
        ("pagination broke, raw collapsed") apart from category-layer
        drift ("raw is flat, but more listings now hit !exclude rules").
        Does NOT raise / circuit-break — hard guards already cover
        truth-source comparisons.
        """
        try:
            self.db.update_peak_if_higher(district_name, raw_count)
        except Exception as exc:
            logger.debug("update_peak_if_higher failed for %s: %s", district_name, exc)

        drift = self.db.check_peak_drift(district_name, raw_count)
        if not drift:
            return

        # Seasonal suppression: May–July is the natural end-of-school-year
        # ramp-down. Districts shed transient summer-school + interim
        # postings; a 25-30% drop from peak is normal, not scraper drift.
        # Only fire mid-summer alerts when the drop is severe (>50%).
        from datetime import datetime as _dt, timezone as _tz
        month = _dt.now(_tz.utc).month
        if month in (5, 6, 7):
            peak = drift.get("peak", 0)
            cur = drift.get("current", 0)
            if peak and cur / peak > 0.50:
                logger.info(
                    "[%s] Peak drift suppressed (May-July seasonal): %d / %d = %.0f%%",
                    district_name, cur, peak, (cur / peak) * 100,
                )
                return

        if not self.db.should_alert_peak_drift(district_name, cooldown_hours=24):
            return

        # Relative time string for Slack message (best-effort).
        rel = "recently"
        try:
            peak_at_iso = drift.get("peak_at")
            if peak_at_iso:
                peak_at = _dt.fromisoformat(peak_at_iso)
                if peak_at.tzinfo is None:
                    peak_at = peak_at.replace(tzinfo=_tz.utc)
                age_days = (_dt.now(_tz.utc) - peak_at).days
                rel = f"{age_days}d ago" if age_days else "today"
        except Exception:
            pass

        peak = drift["peak"]
        raw = drift["current"]
        raw_pct = (raw / peak * 100) if peak else 100
        # Match rate: how much of the raw stream survived categorization.
        # If match rate is much lower than usual (~30-50% is typical), the
        # drop in board volume is category-layer, not scraper-layer.
        match_rate = (matched_count / raw * 100) if raw else 0

        # Heuristic: if raw is within 10% of peak BUT match rate is
        # unusually low, label as category shift instead of scraper drift.
        # (10% of peak is the noise floor for scraper-stable runs.)
        raw_near_peak = raw >= peak * 0.90
        diagnosis = (
            "likely *category shift* (scraper looks healthy, fewer listings "
            "surviving exclusion rules — check seasonal mix)"
            if raw_near_peak
            else "possible *scraper degradation* (raw scrape volume below "
                 "baseline — investigate pagination / partial response)"
        )

        msg = (
            f":chart_with_downwards_trend: *Peak drift*: {district_name} — "
            f"raw {raw} vs 90d peak {peak} ({raw_pct:.0f}%, set {rel}); "
            f"matched {matched_count} ({match_rate:.0f}% of raw). "
            f"{diagnosis}."
        )
        try:
            slack_notify(msg)
        except Exception as exc:
            logger.warning("Slack peak-drift notify failed for %s: %s", district_name, exc)

        try:
            self.db.stamp_peak_drift_alerted(district_name)
        except Exception as exc:
            logger.warning("stamp_peak_drift_alerted failed for %s: %s", district_name, exc)

    def _maybe_diagnose_on_failure_streak(self, district_name: str, scraper_type: str) -> None:
        """Trigger circuit-breaker + AI diagnosis after 3 consecutive failed runs.

        Mirrors the zero-streak path in scrape_anomaly.py for the case where
        the scraper raises (ScraperBlocked, timeout, generic exception) on
        every run — those count as failures, not zero results, so the
        consecutive-zero check never fires. Without this, scrapers like
        Jeffco PeopleSoft can sit broken for days with no AI diagnosis.

        +1 because the current failed run hasn't been counted yet at this point.
        """
        try:
            raw = self.db.get_consecutive_failed_runs(district_name)
            streak = int(raw) + 1
        except Exception as exc:
            logger.warning("[%s] Failure streak check failed: %s", district_name, exc)
            return

        if streak < 3:
            return

        try:
            self.db.set_district_needs_repair(district_name, True)
            logger.warning(
                "[%s] Marked NEEDS_REPAIR after %d consecutive failed runs", district_name, streak
            )
        except Exception as exc:
            logger.warning("[%s] set_district_needs_repair failed: %s", district_name, exc)

        try:
            districts = self.db.get_districts(active_only=False)
            info = next((d for d in districts if d["name"] == district_name), None)
            if not info:
                return
            from web.services.scraper_diagnostics import diagnose_district
            import threading
            threading.Thread(
                target=diagnose_district,
                args=(self.db, district_name, info["url"], scraper_type or info.get("scraper", "")),
                daemon=True,
            ).start()
        except Exception as exc:
            logger.warning("[%s] Failed to launch diagnosis: %s", district_name, exc)

        try:
            slack_notify(
                f":warning: *Scraper failure streak*: {district_name} — "
                f"{streak} consecutive failed runs. Marked NEEDS_REPAIR; AI diagnosis launched."
            )
        except Exception as exc:
            logger.debug("[%s] Slack failure-streak notify failed: %s", district_name, exc)

    def _preserve_jobs_on_failure(self, district_name: str) -> None:
        """Touch last_seen on active jobs so they don't get deactivated after a failed scrape."""
        try:
            with self.db._cursor() as cur:
                cur.execute(
                    "UPDATE jobs SET last_seen = %s WHERE district = %s AND is_active = TRUE",
                    (_now(), district_name),
                )
                if cur.rowcount:
                    logger.info("[%s] Preserved %d active jobs after scrape failure", district_name, cur.rowcount)
        except Exception as exc:
            logger.warning("[%s] Failed to preserve jobs: %s", district_name, exc)

    def _check_auto_disable(self, district_name: str, result: ScrapeResult) -> None:
        """Auto-disable district after consecutive zero-job runs.

        End-of-school-year guard (May–July): a district legitimately
        running out of postings in May is *not* a broken scraper, and
        auto-disabling forces the admin to manually re-enable everything
        in August. Mirrors the peak-drift alert's seasonality. We still
        log + flag (anomaly detection picks these up via the ``zero_job_districts``
        list elsewhere); we just don't flip the kill switch.

        Real scraper outages still get caught: ``_record_failed_run`` →
        ``get_consecutive_failed_runs`` triggers AI diagnosis on three
        consecutive ``status=fail`` runs regardless of season, so a
        ScraperBlocked / 503 / parse-break still surfaces.
        """
        try:
            month = datetime.utcnow().month
            if month in (5, 6, 7):
                logger.debug(
                    "%s: skipping auto-disable check (month=%d, EOY guard)",
                    district_name, month,
                )
                return

            consecutive_zeros = self.db.get_consecutive_zero_runs(district_name)
            # +1 because current run hasn't been logged yet
            if consecutive_zeros + 1 >= AUTO_DISABLE_THRESHOLD():
                self.db.set_district_active(district_name, False)
                result.auto_disabled_districts.append(district_name)
                logger.warning(
                    "%s: auto-disabled after %d consecutive 0-job runs",
                    district_name, consecutive_zeros + 1,
                )
        except Exception as exc:
            logger.error("Failed to check consecutive zeros for %s: %s", district_name, exc)

    def _check_staleness(
        self,
        district_name: str,
        current_count: int,
        result: ScrapeResult
    ) -> None:
        """Flag districts with >50% job count drop from previous run."""
        prev = result.prev_counts.get(district_name)
        threshold = STALENESS_THRESHOLD_PERCENT() / 100.0

        if prev and prev >= 10 and current_count < prev * (1 - threshold):
            result.stale_districts.append((district_name, prev, current_count))
            logger.warning(
                "%s: job count dropped %d → %d (>%d%% decrease)",
                district_name, prev, current_count, STALENESS_THRESHOLD_PERCENT(),
            )

    # Confidence floor for Gemini location inference — below this, we leave
    # the location blank rather than risk a wrong value.
    _LOCATION_CONFIDENCE_FLOOR = 0.70

    def _infer_missing_locations(
        self,
        district_name: str,
        listings: List[Any],
    ) -> None:
        """Fill empty listing.location via cache + Gemini fallback (strict mode).

        Strict: inferences below _LOCATION_CONFIDENCE_FLOOR are discarded so the
        listing stays blank and flows through normal missing-location tracking.
        Cache writes happen for ALL Gemini results (including low-confidence)
        so we don't re-ask about genuinely ambiguous titles.
        """
        missing = [l for l in listings if l.title and not (l.location and l.location.strip())]
        if not missing:
            return

        # Dedupe by (district, title_lower) — many scrapers return the same
        # title multiple times with different URLs.
        pairs = list({(district_name, l.title.lower()) for l in missing})

        cache: Dict[Tuple[str, str], Dict[str, Any]] = {}
        try:
            getter = getattr(self.db, "get_cached_location_inferences", None)
            if callable(getter):
                raw = getter(pairs)
                if isinstance(raw, dict):
                    cache = raw
        except Exception as exc:
            logger.warning("Location inference cache lookup failed: %s", exc)
            cache = {}

        # Apply cache hits and collect cache misses for Gemini.
        pending: List[Any] = []
        for listing in missing:
            key = (district_name, listing.title.lower())
            cached = cache.get(key)
            if cached is None:
                pending.append(listing)
                continue
            loc = cached.get("location", "")
            conf = float(cached.get("confidence", 0.0))
            if loc and conf >= self._LOCATION_CONFIDENCE_FLOOR:
                listing.location = loc

        if not pending:
            return

        try:
            from web.services import gemini_location_inferrer
        except ImportError:
            logger.error("gemini_location_inferrer import failed")
            return

        if not gemini_location_inferrer.is_available():
            return

        # Dedupe the Gemini call by title_lower so repeated titles in `pending`
        # only cost one inference.
        unique: Dict[str, Any] = {}
        for l in pending:
            unique.setdefault(l.title.lower(), l)

        payload = [
            {
                "district": district_name,
                "title": l.title,
                "url": getattr(l, "url", "") or "",
                "snippet": getattr(l, "description_snippet", "") or "",
            }
            for l in unique.values()
        ]

        try:
            results = gemini_location_inferrer.infer_batch(payload)
        except Exception as exc:
            logger.error("Gemini location inference failed for %s: %s", district_name, exc)
            return

        # Build title_lower -> (location, confidence) map and write-through cache.
        title_to_result: Dict[str, Dict[str, Any]] = {}
        upsert = getattr(self.db, "upsert_location_inference", None)
        for (title_lower, _listing), r in zip(unique.items(), results):
            loc = r.get("location", "") or ""
            conf = float(r.get("confidence", 0.0))
            title_to_result[title_lower] = {"location": loc, "confidence": conf}
            if callable(upsert):
                try:
                    upsert(district_name, title_lower, loc, conf, "gemini")
                except Exception as exc:
                    logger.warning("Location inference cache write failed: %s", exc)

        # Apply to every pending listing (even duplicates that weren't in `unique`).
        filled = 0
        for listing in pending:
            r = title_to_result.get(listing.title.lower())
            if not r:
                continue
            if r["location"] and r["confidence"] >= self._LOCATION_CONFIDENCE_FLOOR:
                listing.location = r["location"]
                filled += 1

        if filled:
            logger.info(
                "%s: Gemini filled %d/%d missing locations",
                district_name, filled, len(pending),
            )

    def _check_missing_locations(
        self,
        district_name: str,
        listings: List[Any],
        result: ScrapeResult
    ) -> None:
        """Track jobs with empty locations."""
        empty_loc = sum(1 for l in listings if not (l.location and l.location.strip()))
        if empty_loc:
            logger.warning(
                "%s: %d of %d jobs have no location",
                district_name, empty_loc, len(listings)
            )
            for listing in listings:
                if not (listing.location and listing.location.strip()):
                    result.missing_location_jobs.append((
                        self._clean_title(listing.title),
                        district_name
                    ))

    # Confidence floor for Gemini to be used vs. leaving job uncategorized
    _GEMINI_CONFIDENCE_FLOOR = 0.70

    def _categorize_jobs(
        self,
        district_name: str,
        listings: List[Any],
        title_patterns: List[Dict],
        result: ScrapeResult,
    ) -> List[Any]:
        """Filter and categorize listings in memory — no DB writes.

        Pipeline:
          1. Exclusion check (regex) — hard stop if matched.
          2. Category cache lookup — use if present.
          3. Regex category match — fast path.
          4. Gemini fallback for regex misses (batched).

        Returns the list of categorized JobListing objects ready for
        atomic insertion by the caller. Exclusions are collected locally
        and merged into result under the lock for thread safety.
        """
        from utils.text_match import (
            matches_any_title,
            matches_any_title_with_attribution,
            get_exclusion_reason,
            is_future_school_year,
        )
        from utils.dates import parse_posted_date
        from datetime import datetime, timezone

        matched: List[Any] = []
        local_excluded: List[Tuple[str, str, str]] = []
        pending_llm: List[Any] = []  # listings that need Gemini lookup

        # Per-section hashes — used to populate cache rows so per-section
        # invalidation can fire when a section changes.
        section_hashes = hash_categories_by_section(title_patterns)

        # Pre-fetch cache in one query for all titles
        unique_titles_lower = list({l.title.lower() for l in listings if l.title})
        cache: Dict[str, Dict[str, Any]] = {}
        try:
            getter = getattr(self.db, "get_cached_categorizations", None)
            if callable(getter):
                raw = getter(unique_titles_lower)
                if isinstance(raw, dict):
                    cache = raw
        except Exception as exc:
            logger.warning("Categorization cache lookup failed: %s", exc)
            cache = {}

        # Stale future-SY filter: only fires when we can *prove* the listing
        # is stale (verifiable old posted_date AND references a future SY).
        # Originally 60d with `age_days=9999 if posted is None`, which
        # over-fired against legitimate spring-for-fall hiring (e.g. DougCo
        # SPED postings explicitly tagged "(2026-2027 School Year)" with no
        # posted_date populated were instant-excluded). Now: missing
        # posted_date → don't filter (we can't prove staleness), and the
        # threshold bumped to 180d so only true zombies (a 2026-2027 listing
        # still on the board half a year after posting) get caught.
        _NOW = datetime.now(timezone.utc)
        _STALE_FUTURE_SY_DAYS = 180

        for listing in listings:
            listing.title = self._clean_title(listing.title)
            title_lower = listing.title.lower()

            # Future-SY staleness check (runs BEFORE exclusion regex so
            # admin debug records the right reason).
            if is_future_school_year(listing.title):
                posted = parse_posted_date(listing.posted_date or "")
                # Only filter when we can verify the listing is genuinely old.
                if posted is not None:
                    age_days = (_NOW - posted).days
                    if age_days >= _STALE_FUTURE_SY_DAYS:
                        local_excluded.append(
                            (listing.title, district_name, "stale future school year")
                        )
                        continue

            reason = get_exclusion_reason(
                listing.title, title_patterns, listing.location or "",
            )
            if reason:
                local_excluded.append((listing.title, district_name, reason))
                # Record the exclusion in the cache so admin debug + per-section
                # invalidation works for excluded titles too. Stored as the
                # special category '__EXCLUDED__' with the matched pattern.
                try:
                    self.db.upsert_categorization(
                        title_lower=title_lower,
                        category="__EXCLUDED__",
                        confidence=1.0,
                        source="regex",
                        matched_pattern=f"!{reason}",
                        decided_by_section="_exclusions",
                        config_section_hash=section_hashes.get("_exclusions"),
                        last_district=district_name,
                    )
                except Exception:
                    pass
                continue

            # Cache lookup
            cached = cache.get(title_lower)
            cached_source = (cached or {}).get("source", "")
            if cached:
                cat = cached["category"]
                if cat == "__EXCLUDED__":
                    # Manual exclusions stick forever — admin verdict.
                    if cached_source == "manual":
                        local_excluded.append((listing.title, district_name, "manual excluded"))
                        continue
                    # Gemini __EXCLUDED__ falls through to regex: patterns added
                    # or tightened since the cache entry was written may now
                    # match a real category. Same pattern as the __UNKNOWN__
                    # retry below — Gemini's old verdict shouldn't shadow the
                    # current rule set forever.
                    # If regex doesn't match, the cached_source check at the
                    # bottom keeps the title excluded without a re-Gemini call.
                if cat != "__UNKNOWN__" and cat != "__EXCLUDED__":
                    # Cached confidence gate — low confidence gets passed to regex
                    # as a fallback, but we trust the cache once set (manual review
                    # loop will correct false positives)
                    listing.category = cat
                    matched.append(listing)
                    continue
                # __UNKNOWN__ falls through to regex: patterns added since the
                # cache entry was written may now classify this title.

            # Regex match (with attribution so we can record the deciding
            # pattern + section in the cache)
            cat, matched_pat, section = matches_any_title_with_attribution(
                listing.title, title_patterns, listing.location or "",
            )
            if cat:
                listing.category = cat
                matched.append(listing)
                try:
                    self.db.upsert_categorization(
                        title_lower=title_lower,
                        category=cat,
                        confidence=1.0,
                        source="regex",
                        matched_pattern=matched_pat,
                        decided_by_section=section,
                        config_section_hash=(
                            section_hashes.get(section) if section else None
                        ),
                        last_district=district_name,
                    )
                except Exception:
                    pass
                continue

            if cached:
                # Cache had a placeholder verdict (__UNKNOWN__ or gemini-decided
                # __EXCLUDED__) and regex still misses. Honor the cached verdict
                # and don't re-ask Gemini; it already ruled on this title and a
                # weekly LLM monitor revalidates samples on its own schedule.
                if cached.get("category") == "__EXCLUDED__":
                    local_excluded.append((listing.title, district_name, "llm excluded"))
                else:
                    local_excluded.append((listing.title, district_name, "no category match"))
                continue

            # Neither cache nor regex — queue for Gemini batch
            pending_llm.append(listing)

        # Gemini fallback (batched per district call)
        if pending_llm:
            llm_excluded, llm_matched = self._resolve_via_gemini(
                district_name, pending_llm
            )
            matched.extend(llm_matched)
            local_excluded.extend(llm_excluded)

        # Merge exclusions under the lock (safe for parallel Phase 1)
        if local_excluded:
            with result._lock:
                result.excluded_jobs.extend(local_excluded)

        return matched

    def _resolve_via_gemini(
        self,
        district_name: str,
        pending: List[Any],
    ) -> Tuple[List[Tuple[str, str, str]], List[Any]]:
        """Send regex-miss titles to Gemini. Cache results. Return (excluded, matched).

        Degrades silently if Gemini unavailable — everything goes into excluded
        as 'no category match' just like before, preserving the old behavior.
        """
        try:
            from web.services.gemini_categorizer import categorize_batch, is_available
        except Exception:
            is_available = lambda: False  # type: ignore
            categorize_batch = None       # type: ignore

        excluded: List[Tuple[str, str, str]] = []
        matched: List[Any] = []

        if not is_available():
            # Fallback: treat as uncategorized like before
            for listing in pending:
                excluded.append((listing.title, district_name, "no category match"))
            return excluded, matched

        # Batch unique titles to minimize token cost
        unique = {}
        for listing in pending:
            unique.setdefault(listing.title.lower(), listing.title)
        unique_titles = list(unique.values())

        try:
            results = categorize_batch(unique_titles)
        except Exception as exc:
            logger.error("Gemini batch call failed: %s", exc)
            for listing in pending:
                excluded.append((listing.title, district_name, "no category match"))
            return excluded, matched

        # Build a title_lower → classification map
        classification = {}
        for r in results:
            tl = (r.get("title") or "").lower()
            classification[tl] = r

        # Persist cache + build final lists
        for listing in pending:
            tl = listing.title.lower()
            r = classification.get(tl)
            if not r:
                excluded.append((listing.title, district_name, "no category match"))
                continue
            cat = r["category"]
            conf = r.get("confidence", 0.5)

            # Cache regardless of confidence — review queue picks up low-confidence
            try:
                self.db.upsert_categorization(
                    title_lower=tl,
                    category=cat,
                    confidence=conf,
                    source="gemini",
                    matched_pattern=f"gemini:{cat}@{conf:.2f}",
                    decided_by_section="_gemini",
                    config_section_hash=None,  # Gemini decisions invalidate via re-validation, not section hash
                    last_district=district_name,
                )
            except Exception:
                pass

            if cat == "__EXCLUDED__":
                excluded.append((listing.title, district_name, "llm excluded"))
                continue
            if cat == "__UNKNOWN__" or conf < self._GEMINI_CONFIDENCE_FLOOR:
                excluded.append((listing.title, district_name, "no category match"))
                continue

            listing.category = cat
            matched.append(listing)

        logger.info(
            "[%s] Gemini resolved %d/%d uncategorized titles (matched %d, excluded %d)",
            district_name, len(classification), len(pending),
            len(matched), len(excluded),
        )
        return excluded, matched

    def scrape_single(self, district_name: str, progress_cb=None) -> "ScrapeResult":
        """Scrape one district. Used for surgical re-scrape from admin dashboard."""
        from scrapers.base import _random_ua

        if progress_cb:
            progress_cb("Looking up district\u2026")

        districts = self.db.get_districts(active_only=False)
        dist = next((d for d in districts if d["name"] == district_name), None)
        if not dist:
            raise ValueError(f"District '{district_name}' not found")

        if progress_cb:
            progress_cb("Loading scraper config\u2026")

        config_dir = self.project_root / "config"
        title_patterns = load_job_titles(str(config_dir / "job_titles.txt"))

        scraping_settings = {
            "request_delay_seconds": 1,
            "request_timeout_seconds": 30,
            "user_agent": _random_ua(),
            "max_retries": 2,
        }
        district_config = {
            "name": dist["name"],
            "url": dist["url"],
            "scraper": dist["scraper"],
        }

        result = ScrapeResult()
        try:
            result.prev_counts = self.db.get_previous_scrape_counts()
        except Exception:
            result.prev_counts = {}

        if progress_cb:
            progress_cb(f"Scraping {district_name}\u2026")

        scraper_instance = DistrictScraper(
            district_config, scraping_settings, self.db, title_patterns
        )
        if _scraper_requires_browser(district_config["scraper"]):
            with PlaywrightContext():
                self._scrape_district(scraper_instance, result)
        else:
            self._scrape_district(scraper_instance, result)

        if progress_cb:
            progress_cb("Processing results\u2026")

        return result

    def _clean_title(self, title: str) -> str:
        """Clean job title - delegates to shared utility function."""
        # Import here to avoid circular dependency
        from web.app import _clean_title as clean_title_impl
        return clean_title_impl(title)
