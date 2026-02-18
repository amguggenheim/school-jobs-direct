"""
Scrape orchestration service - manages the full scrape lifecycle.

Refactored from the 286-line run_scrape() God function into a
clean, testable, service-oriented architecture.
"""
import logging
import random
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from scrapers.base import BaseScraper, ScraperBlocked
from storage.postgres_db import PostgresDB
from utils.config_loader import load_job_titles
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
    """Container for scrape run results and metrics."""

    def __init__(self):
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
        try:
            if self._browser:
                self._browser.close()
                BaseScraper._shared_browser = None
            if self._pw_context:
                self._pw_context.stop()
        except Exception as exc:
            logger.warning("Error closing Playwright: %s", exc)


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

    def scrape_with_retry(self) -> Tuple[Optional[Any], List[Any], float]:
        """
        Execute scraping with timeout and retry logic.

        Returns:
            (scraper, listings, duration_seconds)
        """
        from scrapers.registry import get_scraper

        start_time = time.time()
        uses_browser = self.scraper_type in ("browser", "redrover")

        scraper = None
        raw_listings = []

        for attempt in range(1, MAX_RETRIES() + 1):
            try:
                if uses_browser:
                    # Browser scrapers must run in same thread as shared browser
                    scraper, raw_listings = self._scrape_district()
                else:
                    # Non-browser scrapers use ThreadPoolExecutor for timeout safety
                    try:
                        with ThreadPoolExecutor(max_workers=1) as executor:
                            future = executor.submit(self._scrape_district)
                            scraper, raw_listings = future.result(timeout=DISTRICT_TIMEOUT())
                    except RuntimeError as e:
                        if "cannot schedule new futures after" in str(e):
                            # Graceful shutdown - interpreter is closing
                            logger.info("Scrape interrupted by shutdown for %s", self.name)
                            return []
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

    def run_scrape(self) -> ScrapeResult:
        """
        Execute a full scrape cycle across all active districts.

        Returns:
            ScrapeResult with metrics and detected issues

        Note: Lock management is handled by the caller (run_scrape() in app.py)
        """
        result = ScrapeResult()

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

            # Launch shared browser and scrape all districts
            with PlaywrightContext():
                districts = self.db.get_districts(active_only=True)

                for idx, dist in enumerate(districts):
                    # Inter-district jitter to avoid platform-wide bot detection
                    if idx > 0:
                        jitter = random.uniform(
                            INTER_DISTRICT_JITTER_MIN(),
                            INTER_DISTRICT_JITTER_MAX()
                        )
                        logger.info("Waiting %.1fs before next district...", jitter)
                        time.sleep(jitter)

                    district_config = {
                        "name": dist["name"],
                        "url": dist["url"],
                        "scraper": dist["scraper"],
                    }

                    scraper_instance = DistrictScraper(
                        district_config, scraping_settings, self.db, title_patterns
                    )

                    self._scrape_district(scraper_instance, result)

            # Log summary
            ok_count = len(districts) - len(result.zero_job_districts)
            logger.info(
                "Scrape complete. %d new jobs upserted. "
                "Scrape health: %d districts OK, %d returned 0 jobs%s",
                result.total_new_jobs,
                ok_count,
                len(result.zero_job_districts),
                f": {result.zero_job_districts}" if result.zero_job_districts else "",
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

        try:
            scraper_obj, raw_listings, duration = scraper.scrape_with_retry()

            result.district_job_counts[name] = len(raw_listings)
            result.district_scrapers[name] = scraper.scraper_type
            logger.info("✓ %s — %d listings (%.1fs)", name, len(raw_listings), duration)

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

            # Process and categorize jobs
            matched = self._process_jobs(name, raw_listings, scraper.title_patterns, result)

            # Log to database
            self.db.log_scrape_run(
                district=name,
                jobs_found=len(raw_listings),
                jobs_matched=matched,
                new_jobs=result.total_new_jobs,
                duration_seconds=duration,
            )

        except FuturesTimeoutError:
            duration = time.time() - time.time()
            error_msg = f"Timed out after {DISTRICT_TIMEOUT()}s"
            logger.error("✗ %s — timed out after %ds", name, DISTRICT_TIMEOUT())
            result.district_errors[name] = error_msg
            self.db.log_scrape_run(
                district=name,
                errors=error_msg,
                duration_seconds=duration,
            )

        except ScraperBlocked as exc:
            duration = time.time() - time.time()
            error_msg = f"Blocked: {exc}"
            logger.warning("✗ %s — blocked: %s", name, exc)
            result.district_errors[name] = error_msg
            self.db.log_scrape_run(
                district=name,
                errors=error_msg,
                duration_seconds=duration,
            )

        except Exception as exc:
            duration = time.time() - time.time()
            error_msg = str(exc)
            logger.error("✗ %s — error: %s", name, exc)
            result.district_errors[name] = error_msg
            self.db.log_scrape_run(
                district=name,
                errors=error_msg,
                duration_seconds=duration,
            )

    def _check_auto_disable(self, district_name: str, result: ScrapeResult) -> None:
        """Auto-disable district after consecutive zero-job runs."""
        try:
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

    def _process_jobs(
        self,
        district_name: str,
        listings: List[Any],
        title_patterns: List[Dict],
        result: ScrapeResult
    ) -> int:
        """
        Filter, categorize, and insert jobs into database.

        Returns:
            Number of jobs matched and inserted
        """
        from utils.text_match import matches_any_title, get_exclusion_reason

        matched = 0

        for listing in listings:
            # Clean up JavaScript artifacts in titles
            listing.title = self._clean_title(listing.title)

            # Check exclusions first
            reason = get_exclusion_reason(
                listing.title,
                title_patterns,
                listing.location or ""
            )
            if reason:
                result.excluded_jobs.append((listing.title, district_name, reason))
                continue

            # Categorize if possible, otherwise "other"
            cat = matches_any_title(
                listing.title,
                title_patterns,
                listing.location or ""
            )
            listing.category = cat if cat else "other"
            matched += 1

            inserted = self.db.upsert_job(listing)
            if inserted:
                result.total_new_jobs += 1

        return matched

    def scrape_single(self, district_name: str) -> "ScrapeResult":
        """Scrape one district. Used for surgical re-scrape from admin dashboard."""
        from scrapers.base import _random_ua

        districts = self.db.get_districts(active_only=False)
        dist = next((d for d in districts if d["name"] == district_name), None)
        if not dist:
            raise ValueError(f"District '{district_name}' not found")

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

        scraper_instance = DistrictScraper(
            district_config, scraping_settings, self.db, title_patterns
        )
        with PlaywrightContext():
            self._scrape_district(scraper_instance, result)

        return result

    def _clean_title(self, title: str) -> str:
        """Clean job title - delegates to shared utility function."""
        # Import here to avoid circular dependency
        from web.app import _clean_title as clean_title_impl
        return clean_title_impl(title)
