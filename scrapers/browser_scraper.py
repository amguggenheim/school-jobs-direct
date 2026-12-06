"""Playwright-based browser scraper for PeopleSoft career sites."""

from __future__ import annotations

import logging
import re
import time

from storage.models import JobListing
from .base import BaseScraper, ScraperBlocked

logger = logging.getLogger(__name__)

_MAX_PAGES = 100  # Safety cap to prevent runaway pagination
_MAX_FRAMES = 5   # Cap iframe iteration to prevent resource exhaustion
_NAV_TIMEOUT = 60000
_IDLE_WAIT_MS = 4000  # replaced several hardcoded 5000/6000 waits

# PeopleSoft Fluid (HRS_HRAM_FL.*) renders results 50/page. The classic
# "Next" / ">" anchors don't exist — pagination is via a "Load More" button
# at the bottom of the results list, OR an infinite-scroll trigger. If we
# come back with exactly this number of jobs and no pagination control was
# clicked, jobs 51+ are silently dropped (Jeffco regression caught 2026-04-27).
_FLUID_PAGE_SIZE = 50

# Markers that indicate a PeopleSoft career site rendered successfully —
# used by the silent-zero guard so "scrape ran, parsed nothing" becomes
# ScraperBlocked (caught by anomaly) instead of a quiet zero (3-run circuit).
_CONTENT_MARKERS = ("HRS_APP_SCHJOB", "psc_label_search", "Search Jobs", "View All Jobs")

# PeopleSoft career site URLs
#
# IMPORTANT: PeopleSoft Fluid components are multi-page. The bare component
# URL drops you on the default page (HRS_CE_HM_LANDING_FL — a tile menu).
# Append `Page=HRS_APP_SCHJOB_FL&Action=U` to deep-link directly to the
# Search Jobs results page. This is delivered Oracle code (not a custom
# parameter) and works on any PeopleSoft Fluid 9.2+ careers site.
# Without this, the scraper stalls on the landing page reading 0 jobs and
# raises the misleading "pagination unreachable at 50 jobs" error — the
# 50-jobs threshold is the parser's stuck-state guard, not the real cause.
PEOPLESOFT_CONFIGS = {
    "Jefferson County Public Schools": {
        "jobs_url": "https://careers.jeffco.k12.co.us/psc/careers/EMPLOYEE/APPLICANT/c/HRS_HRAM_FL.HRS_CG_SEARCH_FL.GBL?Page=HRS_APP_SCHJOB_FL&Action=U&FOCUS=Applicant&SiteId=3",
    },
}

# Known PeopleSoft maintenance / error page markers (lowercase)
_ERROR_MARKERS = frozenset({
    "system is currently unavailable",
    "scheduled maintenance",
    "service unavailable",
    "the page cannot be displayed",
    "internal server error",
    "this site can",  # "this site can't be reached"
    # Planned-outage / ATS-migration notices. Districts replace the whole
    # career site with a short static notice during a cutover, served with
    # a 403 and no PeopleSoft markup at all. Verified live against Jeffco
    # 2026-12-04: "Jeffco's Job Board will not be available from December
    # 1-15, 2026 ... switching from PeopleSoft to Workday effective
    # December 16, 2026". Without these markers the scraper burned ~450s
    # (3 attempts x navigation retries x a 60s AJAX poll) before giving up.
    "will not be available",
    "job board is not available",
    "in the process of switching",
    "is migrating to",
    "no longer accepting applications through",
})

# A planned-outage notice is a short static page. If a response is larger
# than this it is almost certainly a real career site that merely happens
# to contain one of the phrases above, so the marker check is skipped.
_OUTAGE_NOTICE_MAX_BYTES = 16 * 1024


class PeopleSoftUnavailable(Exception):
    """The career site answered, but with an outage / migration notice.

    Distinct from a parse failure: retrying will not help, and neither will
    a browser, so the scraper stops immediately instead of spending minutes
    polling a page that will never contain jobs.
    """


class BrowserScraper(BaseScraper):
    """Scraper for PeopleSoft career sites using Playwright.

    PeopleSoft sites require clicking "View All Jobs" to load the job list,
    then parsing structured job data from the rendered page.
    """

    requires_browser = True

    def fetch_listings(self) -> list[JobListing]:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            logger.error(
                f"[{self.district_name}] Playwright not installed. "
                f"Run: pip install playwright && playwright install chromium"
            )
            return []

        config = PEOPLESOFT_CONFIGS.get(self.district_name, {})
        jobs_url = config.get("jobs_url", self.base_url)

        # Cheap pre-flight: one plain HTTP GET, ~1s, before paying for
        # Chromium. Catches planned outages and ATS cutovers, where the site
        # serves a short static notice that no amount of browser automation
        # will turn into job rows.
        notice = self._preflight_outage_notice(jobs_url)
        if notice:
            raise ScraperBlocked(
                f"{self.district_name} career site is serving an outage/migration "
                f"notice, not a job board: {notice}",
                status_code=503,
            )

        listings = []
        shared = self._get_browser()

        # Let ScraperBlocked propagate — the orchestrator distinguishes it
        # from generic errors (needs_repair vs silent zero). Only swallow
        # unexpected exceptions (matches the AppliTrack hardening pattern).
        if shared:
            try:
                listings = self._scrape_with_browser(shared, jobs_url)
            except ScraperBlocked:
                raise
            except Exception as e:
                logger.error(f"[{self.district_name}] Browser scraper failed: {e}")
        else:
            try:
                with sync_playwright() as p:
                    browser = p.chromium.launch(headless=True)
                    try:
                        listings = self._scrape_with_browser(browser, jobs_url)
                    finally:
                        browser.close()
            except ScraperBlocked:
                raise
            except Exception as e:
                logger.error(f"[{self.district_name}] Browser scraper failed: {e}")

        logger.info(f"[{self.district_name}] Found {len(listings)} listings")
        return listings

    def _preflight_outage_notice(self, jobs_url: str) -> str | None:
        """Return the outage-notice text if the site is serving one, else None.

        Deliberately uses ``self.session`` directly rather than ``_get``:
        these notices ship with a 4xx status, and ``_get`` would raise on the
        status before the body could be inspected, losing the explanation.

        Conservative by design — a network error, a large page, or anything
        without a known notice phrase returns None so the normal browser
        path still runs. This can only ever make the scraper fail *faster*,
        never fail where it would otherwise have succeeded.
        """
        try:
            resp = self.session.get(jobs_url, timeout=min(self.timeout, 20), allow_redirects=True)
        except Exception as exc:
            logger.debug("[%s] Outage pre-flight could not connect: %s", self.district_name, exc)
            return None

        body = resp.text or ""
        if len(body) > _OUTAGE_NOTICE_MAX_BYTES:
            return None
        # A page that contains real PeopleSoft markup is a job board having a
        # bad day, not a decommissioned site — let the browser path judge it.
        if any(marker in body for marker in _CONTENT_MARKERS):
            return None

        lowered = body.lower()
        for marker in _ERROR_MARKERS:
            if marker in lowered:
                import re as _re
                text = _re.sub(r"<[^>]+>", " ", body)
                text = " ".join(text.split())
                logger.error(
                    "[%s] Outage pre-flight matched %r (HTTP %s) — skipping browser scrape",
                    self.district_name, marker, resp.status_code,
                )
                return text[:400]
        return None

    def _scrape_with_browser(self, browser, jobs_url: str) -> list[JobListing]:
        """Run the PeopleSoft scraping logic using an existing browser instance.

        PeopleSoft is flaky — retries up to 3 times with fresh contexts.
        Each attempt gets a clean session (new cookies, no stale state).
        A ``PeopleSoftUnavailable`` short-circuits the retries: an outage
        page is not flakiness, and two more attempts just burn ~5 minutes.
        """
        saw_content_markers = False
        for attempt in range(3):
            context = self._new_context(browser)
            page = None
            try:
                page = context.new_page()
                page.set_default_navigation_timeout(_NAV_TIMEOUT)
                page.set_default_timeout(45000)
                self._setup_page_routing(page)

                listings = self._attempt_peoplesoft_scrape(page, jobs_url)
                if listings:
                    return listings

                # Page-content sniff: if any of the PeopleSoft career-site
                # markers rendered, the scrape HIT the right site but the
                # parser extracted nothing — treat as blocked rather than
                # a silent zero (matches AppliTrack's hardening).
                try:
                    page_text = page.content() or ""
                    if any(marker in page_text for marker in _CONTENT_MARKERS):
                        saw_content_markers = True
                except Exception:
                    pass

                logger.info("[%s] Attempt %d/3 got 0 jobs", self.district_name, attempt + 1)
            except PeopleSoftUnavailable as exc:
                # An outage / migration page is not flakiness: two more
                # attempts would just burn another ~5 minutes for the same
                # answer. Surface it immediately with the notice text.
                raise ScraperBlocked(
                    f"{self.district_name} career site unavailable: {exc}",
                    status_code=503,
                ) from exc
            finally:
                # Always close page before context for proper resource cleanup
                if page:
                    try:
                        page.close()
                    except Exception:
                        pass
                self._safe_close_context(context)

            # Wait before retry — give PeopleSoft time to recover
            if attempt < 2:
                time.sleep(5)

        if saw_content_markers:
            raise ScraperBlocked(
                f"PeopleSoft rendered but 0 listings parsed across 3 attempts",
                status_code=503,
            )
        return []

    def _get_content_frame(self, page):
        """Return the PeopleSoft content iframe, or the page itself as fallback.

        PeopleSoft Fluid loads all content inside #ptifrmtgtframe. Buttons and
        job data live in this iframe, not the main frame.
        """
        try:
            iframe = page.frame_locator("#ptifrmtgtframe")
            # Verify the iframe exists by checking for any content
            iframe.locator("body").wait_for(timeout=10000)
            return iframe
        except Exception:
            pass

        # Some PeopleSoft versions use ptifrmtgt or a named frame
        for selector in ["#ptifrmtgt", "iframe[name='TargetContent']"]:
            try:
                iframe = page.frame_locator(selector)
                iframe.locator("body").wait_for(timeout=5000)
                return iframe
            except Exception:
                continue

        # No iframe found — content is in the main page
        logger.debug("[%s] No PeopleSoft iframe found, using main page", self.district_name)
        return page

    def _get_content_frame_obj(self, page):
        """Return the actual Playwright Frame object holding the job grid, or None.

        FrameLocator (returned by _get_content_frame) does NOT have .evaluate(),
        so any JS that needs to query the iframe's document must run on a Frame
        object obtained via page.frames. PeopleSoft iframes have stable patterns:
            - name="TargetContent"
            - URL contains "ptifrmtgt" or "HRS_HRAM_FL"
            - first nested iframe whose body has "Job Title"
        """
        # Strategy 1: name match (most reliable when present)
        for f in page.frames:
            try:
                if (f.name or "") == "TargetContent":
                    return f
            except Exception:
                continue
        # Strategy 2: URL substring match (Fluid component path)
        for f in page.frames:
            try:
                url = f.url or ""
                if "ptifrmtgt" in url or "HRS_HRAM_FL" in url or "HRS_APP_SCHJOB" in url:
                    return f
            except Exception:
                continue
        # Strategy 3: content-text match (catches renamed iframes)
        for f in page.frames:
            if f == page.main_frame:
                continue
            try:
                txt = f.evaluate("() => (document.body && document.body.innerText) || ''")
                if "Job Title" in (txt or "")[:5000]:
                    return f
            except Exception:
                continue
        return None

    def _safe_goto(self, page, url: str) -> bool:
        """Navigate with one retry on failure. Returns True on success."""
        for attempt in range(2):
            try:
                page.goto(url, wait_until="networkidle", timeout=_NAV_TIMEOUT)
                return True
            except Exception as exc:
                if attempt == 0:
                    logger.warning("[%s] Navigation failed (attempt 1), retrying: %s", self.district_name, exc)
                    page.wait_for_timeout(2000)
                else:
                    logger.error("[%s] Navigation failed after retry: %s", self.district_name, exc)
        return False

    def _check_error_page(self, body_text: str) -> bool:
        """Return True if the page is a PeopleSoft error/maintenance page."""
        lower = body_text.lower()[:2000]
        for marker in _ERROR_MARKERS:
            if marker in lower:
                logger.error("[%s] PeopleSoft error page detected: '%s'", self.district_name, marker)
                return True
        return False

    def _attempt_peoplesoft_scrape(self, page, jobs_url: str) -> list[JobListing]:
        """Single attempt at loading and parsing PeopleSoft jobs."""
        logger.info(f"[{self.district_name}] Loading {jobs_url}")

        if not self._safe_goto(page, jobs_url):
            return []
        page.wait_for_timeout(_IDLE_WAIT_MS)

        body_text = page.inner_text("body")

        # Detect error/maintenance pages before proceeding. An outage notice
        # is terminal — signal it so the caller stops retrying.
        if self._check_error_page(body_text):
            raise PeopleSoftUnavailable(" ".join(body_text.split())[:400])

        # PeopleSoft sometimes shows "cookies required" on first visit
        # or redirects to a ?cmd=login&errorPg=ckreq URL.
        # In both cases: cookies are now set, so just reload the target URL.
        current_url = page.url
        on_login_page = (
            "cookies enabled" in body_text.lower()
            or "cmd=login" in current_url
            or "errorpg=ckreq" in current_url.lower()
            or "sign in" in body_text.lower()[:500]
        )
        if on_login_page:
            logger.info(f"[{self.district_name}] Login/cookie gate detected at {current_url}, clicking sign-in link to establish session")
            # Click the "Sign in to PeopleSoft" link so the site can set session cookies,
            # then navigate to the jobs URL. Directly re-fetching the URL leaves the
            # cookie gate in place because no session was established.
            try:
                page.locator("a").filter(has_text="Sign in").first.click(timeout=8000)
                page.wait_for_load_state("networkidle", timeout=30000)
            except Exception:
                pass
            page.wait_for_timeout(3000)
            if not self._safe_goto(page, jobs_url):
                return []
            page.wait_for_timeout(_IDLE_WAIT_MS)
            # Bail out if still gated — check both URL and body text
            retry_body = page.inner_text("body")
            still_gated = (
                "cmd=login" in page.url
                or "errorpg=ckreq" in page.url.lower()
                or "cookies enabled" in retry_body.lower()
                or ("sign in" in retry_body.lower()[:500] and "job title" not in retry_body.lower())
            )
            if still_gated:
                logger.error(f"[{self.district_name}] Still on login/cookie gate after retry — skipping scrape")
                return []

        # Get the content frame (PeopleSoft loads content in an iframe)
        frame = self._get_content_frame(page)

        # Staggered button interaction — mimic how a human navigates PeopleSoft.
        # Step 1: Try "Search" first (navigates to search form)
        # Step 2: Wait for form to render
        # Step 3: Click "Search" again or "View All Jobs" (executes the search)
        _button_sequence = [
            # (selectors_to_try, wait_after_ms, description)
            (["text=Search", 'a[title="Search"]', 'button[title="Search"]'], 5000, "search form"),
            (["text=View All Jobs", "text=Search Jobs", "text=Search",
              '#HRS_AGNT_RSLT_I\\$hviewall\\$0'], 3000, "execute search"),
        ]

        for selectors, wait_ms, desc in _button_sequence:
            for sel in selectors:
                try:
                    btn = frame.locator(sel).first
                    btn.click(timeout=8000)
                    logger.info("[%s] Clicked '%s' (%s)", self.district_name, sel, desc)
                    page.wait_for_timeout(wait_ms)
                    break
                except Exception:
                    continue

        # Poll for AJAX-loaded job results — up to 60 seconds.
        # PeopleSoft loads content after JS executes; fixed waits aren't reliable.
        job_data_appeared = False
        for wait_round in range(12):  # up to 60 seconds total
            page.wait_for_timeout(5000)
            check_text = self._get_full_text(page)
            if self._text_has_job_data(check_text):
                job_data_appeared = True
                logger.info("[%s] Job data appeared after %ds", self.district_name, (wait_round + 1) * 5)
                break
            # Early bail: after ~10s, a page with no PeopleSoft markup at all
            # (no iframe, none of the career-site markers) is not a job board
            # that is still loading — it is the wrong page. Continuing to poll
            # costs another 50s per attempt for a guaranteed zero.
            if wait_round == 1:
                try:
                    markup = page.content() or ""
                except Exception:
                    markup = ""
                if not any(marker in markup for marker in _CONTENT_MARKERS) and len(page.frames) <= 1:
                    logger.warning(
                        "[%s] No PeopleSoft markers and no content iframe after 10s — "
                        "abandoning this attempt instead of polling for 60s",
                        self.district_name,
                    )
                    break
            logger.debug("[%s] Waiting for job data (round %d/12)...", self.district_name, wait_round + 1)

        if not job_data_appeared:
            # Last resort: try clicking Search one more time
            try:
                frame.locator("text=Search").first.click(timeout=5000)
                page.wait_for_timeout(10000)
            except Exception:
                pass

        all_listings: list[JobListing] = []
        for page_num in range(1, _MAX_PAGES + 1):
            page_text = self._get_full_text(page)

            # Validate we actually have job content, not an empty/error page
            if page_num == 1 and not self._text_has_job_data(page_text):
                logger.warning("[%s] Page text has no job data markers (%d chars)", self.district_name, len(page_text))
                return []

            batch = self._parse_peoplesoft_jobs(page_text, page.url)
            logger.info("[%s] Page %d: parsed %d jobs (%d chars of text)", self.district_name, page_num, len(batch), len(page_text))
            all_listings.extend(batch)

            if page_num >= _MAX_PAGES:
                break

            # PeopleSoft Fluid Recruiting (HRS_HRAM_FL.*) virtualizes the
            # results grid: only ~50 rows render to text at a time, more load
            # as the GRID CONTAINER scrolls (not the window). Verified live
            # against Jeffco 2026-04-27: 50 → 100 → 113 jobs across 3 scrolls.
            #
            # We try Classic PeopleSoft Next/> anchors first for back-compat
            # with older sites. If none match, we fall through to grid-scroll.
            prev_count = len(batch)
            next_clicked = False
            for target in [frame, page]:
                if next_clicked:
                    break
                for selector in [
                    'a:has-text("Next")',
                    'a:has-text(">")',
                    'a[title="Next"]',
                    'button:has-text("Next")',
                    'button:has-text("Load More")',
                    'a:has-text("Load More")',
                ]:
                    try:
                        btn = target.locator(selector).first
                        if btn.is_visible(timeout=2000):
                            btn.scroll_into_view_if_needed(timeout=2000)
                            btn.click()
                            page.wait_for_timeout(_IDLE_WAIT_MS)
                            next_clicked = True
                            break
                    except Exception:
                        continue

            # Fluid grid-scroll: scroll the results container to its end and
            # see if more rows materialize. PeopleSoft Fluid 9.2+ uses
            # CLASS-based selectors and an internally-virtualized grid —
            # scrolling the document or hardcoded element IDs doesn't trigger
            # lazy-load. _grow_fluid_grid finds the actual scrollable
            # container by class + heuristic, then scrolls it until the row
            # count stabilizes.
            if not next_clicked and prev_count >= _FLUID_PAGE_SIZE:
                try:
                    final_rows = self._grow_fluid_grid(page, frame)
                    grown_text = self._get_full_text(page)
                    grown_batch = self._parse_peoplesoft_jobs(grown_text, page.url)
                    if len(grown_batch) > prev_count:
                        logger.info(
                            "[%s] Fluid grid-scroll: %d → %d jobs (rows=%d)",
                            self.district_name, prev_count, len(grown_batch), final_rows,
                        )
                        # Replace last batch with the grown one — orchestrator
                        # dedupes by URL so re-processing earlier rows is safe.
                        all_listings = all_listings[: -len(batch)] + grown_batch
                        next_clicked = True
                except Exception as exc:
                    logger.debug("[%s] Fluid grid-scroll failed: %s", self.district_name, exc)

            if not next_clicked:
                # Silent-truncation guard: stable at exactly _FLUID_PAGE_SIZE
                # with no pagination/scroll progress means the next chunk is
                # unreachable — surface as ScraperBlocked so anomaly catches it.
                if page_num == 1 and prev_count == _FLUID_PAGE_SIZE:
                    logger.warning(
                        "[%s] PeopleSoft stuck at exactly %d jobs with no pagination progress — "
                        "marking as blocked so anomaly detection picks it up.",
                        self.district_name, prev_count,
                    )
                    raise ScraperBlocked(
                        f"PeopleSoft pagination unreachable at {prev_count} jobs",
                        status_code=503,
                    )
                break

        # Cross-check against the displayed total ("113 jobs found.") before
        # dedup. This is the universal ground-truth check — catches the case
        # where pagination "succeeds" but the parser missed rows even from
        # what's actually rendered.
        try:
            self._verify_against_displayed_total(len(all_listings), self._get_full_text(page))
        except ScraperBlocked:
            raise

        # Deduplicate by URL
        seen: set[str] = set()
        unique: list[JobListing] = []
        for listing in all_listings:
            if listing.url not in seen:
                seen.add(listing.url)
                unique.append(listing)

        return unique

    # Row selectors covering modern Fluid <li> grids (Jeffco 2026: 201 li
    # elements per visible result set), legacy table-based grids, and ARIA
    # role markers. Counted client-side; not used as a parser entry point.
    _GROW_GRID_ROW_SELECTOR = (
        'li.ps_grid-row, '
        'div.ps_grid-row, '
        'div[role="row"], '
        'tr[id*="DESCR$"], '
        'tr[id^="PST"]'
    )

    # Strategy 1: click PeopleSoft Fluid "More" anchors (PTS_MORE$N) inside
    # the iframe. This is the canonical Fluid 9.2+ pagination mechanism —
    # verified live against Jeffco 2026-05-02. Each click submits an
    # ICAction postback that appends ~50 more rows. Loops until the row
    # count matches the displayed total or the click stops growing rows.
    # Falls back to text-label matching for non-PTS Fluid implementations.
    # Returns {strategy, attempts, rows_after, jobs_found_total}.
    _GROW_GRID_BUTTON_JS = r"""
    async ({rowSelector, waitMs, maxClicks}) => {
        const wait = (ms) => new Promise(r => setTimeout(r, ms));
        const countRows = () => document.querySelectorAll(rowSelector).length;
        // Wait up to N ms for row count to exceed a baseline.
        const waitForGrowth = async (baseline, timeoutMs) => {
            const start = Date.now();
            while (Date.now() - start < timeoutMs) {
                await wait(250);
                if (countRows() > baseline) return countRows();
            }
            return countRows();
        };

        // Parse "115 jobs found" if present so we know the cap.
        let displayedTotal = null;
        const m = (document.body.innerText || '').match(/(\d+)\s*jobs?\s*found/i);
        if (m) displayedTotal = parseInt(m[1], 10);

        const isJobRowAfterClick = () => true; // hook (kept for future expansion)
        // Track which job-row count we previously found so PTS_MORE doesn't
        // get retried after it expanded a facet (which doesn't grow job rows).
        const findMoreAnchor = (skipIds) => {
            // Strategy A: ps_box-more div sibling of the grid.
            // Verified live against Jeffco PeopleSoft Fluid 2026-05-02:
            // a <div class="ps_box-more">more</div> appears as sibling of
            // the grid container and triggers row 51-N load on click.
            const psBoxMore = [...document.querySelectorAll(
                '.ps_box-more, div[class*="ps_box-more"]'
            )];
            for (const el of psBoxMore) {
                const txt = (el.innerText || '').trim();
                if (/more/i.test(txt) && !skipIds.has(el.id || el.outerHTML.slice(0, 40))) {
                    return {el, label: 'ps_box-more', source: 'ps_box-more'};
                }
            }
            // Strategy B: text-label fallback for non-Fluid implementations.
            // Excludes PTS_MORE$N (facet expanders, not job pagination).
            const labelRes = [
                /^show\s*more/i, /^load\s*more/i, /^view\s*more/i,
                /^view\s*all/i, /^more\s*results/i, /^next\s*page/i,
            ];
            const candidates = [...document.querySelectorAll(
                'a, button, [role="button"], input[type="button"]'
            )];
            for (const el of candidates) {
                if ((el.id || '').startsWith('PTS_MORE')) continue; // facet expander
                if (skipIds.has(el.id || '')) continue;
                const txt = ((el.innerText || el.value || el.textContent || el.getAttribute('title') || '') + '').trim();
                if (!txt) continue;
                if (labelRes.some(re => re.test(txt))) {
                    return {el, label: txt, source: 'text-label'};
                }
            }
            return null;
        };

        let attempts = 0;
        let firstSource = null;
        const skipIds = new Set();  // Triggers that didn't grow rows — don't retry.
        for (let i = 0; i < maxClicks; i++) {
            const before = countRows();
            const found = findMoreAnchor(skipIds);
            if (!found) break;
            if (firstSource === null) firstSource = found.source;
            attempts++;

            // Try element.click() first. If element has no id, fingerprint it.
            const fingerprint = found.el.id || found.el.outerHTML.slice(0, 40);
            try { found.el.scrollIntoView({block: 'center'}); } catch (e) {}
            try { found.el.click(); } catch (e) {}
            let after = await waitForGrowth(before, waitMs);

            // Fall back to ICAction postback if the anchor has an id and click didn't work
            if (after === before && found.el.id && typeof window.submitAction_win0 === 'function') {
                try {
                    window.submitAction_win0(document.win0, found.el.id);
                    after = await waitForGrowth(before, waitMs);
                } catch (e) {}
            }

            if (after === before) {
                skipIds.add(fingerprint);  // don't try this trigger again
                continue;  // try a different trigger
            }
            if (displayedTotal && after >= displayedTotal) break;
        }
        return {
            strategy: firstSource,
            attempts,
            rows_after: countRows(),
            jobs_found_total: displayedTotal,
        };
    }
    """

    # Strategy 2: scroll the real grid container until row count stabilizes.
    # Selectors prioritized: class-fragment → ARIA role → legacy ID prefix →
    # DOM heuristic (any scrollable element whose subtree contains "Job Title").
    _GROW_GRID_SCROLL_JS = r"""
    async ({rowSelector, scrollAttempts, stabilityChecks, scrollDelayMs}) => {
        const findScrollable = () => {
            const selectors = [
                // Verified live against Jeffco PeopleSoft Fluid 2026:
                // win0divHRS_AGNT_RSLT_I$grid$0 with class "ps_box-grid ps_scrollable sbar sbar_v ps_scrollable_v"
                '[id*="HRS_AGNT_RSLT"][class*="ps_scrollable"]',
                '[class*="ps_scrollable_v"]',
                '[class*="ps_box-grid"][class*="ps_scrollable"]',
                '[class*="ps_grid-body"]',
                '[class*="ps_grid_body"]',
                '[class*="ps_grid-flex-rows"]',
                '[role="grid"]',
                '[role="rowgroup"]',
                '[id^="ACE_HRS_AGNT_RSLT_I"]',
                '[id^="win0divHRS_AGNT_RSLT"]',
            ];
            for (const sel of selectors) {
                const el = document.querySelector(sel);
                if (el && el.scrollHeight > el.clientHeight + 50) {
                    return {element: el, selector: sel};
                }
            }
            for (const el of Array.from(document.querySelectorAll('*'))) {
                try {
                    const style = window.getComputedStyle(el);
                    if ((style.overflowY === 'auto' || style.overflowY === 'scroll') &&
                        el.scrollHeight > el.clientHeight + 200) {
                        const txt = (el.innerText || '').slice(0, 5000);
                        if (/job title/i.test(txt) || /\b\d{4,6}\b/.test(txt)) {
                            return {element: el, selector: 'heuristic:overflowY'};
                        }
                    }
                } catch (e) {}
            }
            // Last resort: scroll the body / window
            return {element: document.scrollingElement || document.documentElement, selector: 'documentElement'};
        };

        const found = findScrollable();
        const initial = document.querySelectorAll(rowSelector).length;

        let prev = -1;
        let stable = 0;
        let lastRows = initial;
        for (let i = 0; i < scrollAttempts; i++) {
            const cur = document.querySelectorAll(rowSelector).length;
            lastRows = cur;
            if (cur === prev) {
                stable++;
                if (stable >= stabilityChecks) break;
            } else {
                stable = 0;
            }
            prev = cur;
            found.element.scrollTop = found.element.scrollHeight;
            // Also dispatch a scroll event in case lazy-load listens for it
            found.element.dispatchEvent(new Event('scroll', {bubbles: true}));
            await new Promise(r => setTimeout(r, scrollDelayMs));
        }

        return {
            scrolled_to: found.element.scrollTop,
            row_count: lastRows,
            initial_row_count: initial,
            container_selector: found.selector,
            status: 'scrolled',
        };
    }
    """

    def _evaluate_in_iframe(self, page, js: str, params: dict):
        """Run JS inside the PeopleSoft content iframe.

        Walks page.frames to find the actual Frame (not FrameLocator) holding
        the job grid, then calls .evaluate on it. Returns None if no matching
        frame found or evaluation raises.
        """
        target_frame = self._get_content_frame_obj(page)
        if target_frame is None:
            logger.warning("[%s] No PeopleSoft iframe Frame found via page.frames", self.district_name)
            return None
        try:
            return target_frame.evaluate(js, params)
        except Exception as exc:
            logger.warning("[%s] iframe evaluate failed: %s", self.district_name, exc)
            return None

    def _grow_fluid_grid(self, page, frame_locator) -> int:
        """Expand a virtualized Fluid 9.2+ grid via multi-strategy growth.

        Returns final row count (0 if all strategies fail). Strategies are
        tried in order; the first that produces growth wins:
          1. Click "Show More" / "Load More" / "View More Jobs" button in iframe
          2. Scroll the real grid container (multi-tier selector + heuristic)
          3. PageDown keypress fallback on focused grid container

        Every attempt logs at INFO. The frame_locator argument is kept for
        keypress fallback compatibility — JS evaluation uses Frame objects
        resolved via _get_content_frame_obj.
        """
        params_button = {
            "rowSelector": self._GROW_GRID_ROW_SELECTOR,
            "waitMs": 5000,
            "maxClicks": 8,  # 8 × 50 = 400 jobs ceiling (Jeffco peaks ~115)
        }
        params_scroll = {
            "rowSelector": self._GROW_GRID_ROW_SELECTOR,
            "scrollAttempts": 10,
            "stabilityChecks": 2,
            "scrollDelayMs": 1500,
        }

        # ---- Strategy 1: PTS_MORE / Load More button click loop ----
        button_rows = 0
        try:
            result = self._evaluate_in_iframe(page, self._GROW_GRID_BUTTON_JS, params_button)
            if result:
                attempts = int(result.get("attempts", 0) or 0)
                button_rows = int(result.get("rows_after", 0) or 0)
                strategy = result.get("strategy")
                total = result.get("jobs_found_total")
                logger.info(
                    "[%s] Fluid grid: %s clicked %d times — rows now=%d, displayed total=%s",
                    self.district_name, strategy or "no-button", attempts,
                    button_rows, total,
                )
                if attempts > 0:
                    page.wait_for_timeout(1500)
                    return button_rows
            else:
                logger.info("[%s] Fluid grid: button strategy returned no result", self.district_name)
        except Exception as exc:
            logger.warning("[%s] Fluid grid button strategy raised: %s", self.district_name, exc)

        # ---- Strategy 2: JS grid scroll inside iframe ----
        final_rows = 0
        try:
            result = self._evaluate_in_iframe(page, self._GROW_GRID_SCROLL_JS, params_scroll)
            if result:
                container = result.get("container_selector")
                final_rows = int(result.get("row_count", 0) or 0)
                initial = int(result.get("initial_row_count", 0) or 0)
                logger.info(
                    "[%s] Fluid grid scroll: container=%s, rows %d → %d",
                    self.district_name, container, initial, final_rows,
                )
                if final_rows > initial:
                    return final_rows
        except Exception as exc:
            logger.warning("[%s] Fluid grid scroll strategy raised: %s", self.district_name, exc)

        # ---- Strategy 3: PageDown keypress fallback ----
        try:
            target = frame_locator if frame_locator is not None else page
            grid_loc = target.locator(
                '[role="grid"], [class*="ps_grid-body"], [id^="ACE_HRS_AGNT_RSLT_I"], body'
            ).first
            grid_loc.focus(timeout=3000)
            for _ in range(8):
                grid_loc.press("PageDown")
                page.wait_for_timeout(900)
            page.wait_for_timeout(_IDLE_WAIT_MS)
            # Re-count via the iframe
            recount = self._evaluate_in_iframe(
                page,
                "({rowSelector}) => document.querySelectorAll(rowSelector).length",
                {"rowSelector": self._GROW_GRID_ROW_SELECTOR},
            )
            if isinstance(recount, int) and recount > final_rows:
                logger.info(
                    "[%s] Fluid grid PageDown fallback: rows now=%d", self.district_name, recount
                )
                return recount
            logger.info(
                "[%s] Fluid grid PageDown fallback did not grow (still=%d)",
                self.district_name, recount if isinstance(recount, int) else final_rows,
            )
        except Exception as exc:
            logger.warning("[%s] Fluid grid PageDown strategy raised: %s", self.district_name, exc)

        return final_rows

    @staticmethod
    def _text_has_job_data(text: str) -> bool:
        """Quick check that page text contains PeopleSoft job markers."""
        lower = text.lower()
        # Must have at least "job title" label and a numeric job ID
        return "job title" in lower and bool(re.search(r"\b\d{4,6}\b", text))

    def _get_full_text(self, page) -> str:
        """Get full visible text including iframe content (PeopleSoft uses iframes heavily)."""
        parts = []

        # Main body text
        try:
            parts.append(page.inner_text("body"))
        except Exception:
            pass

        # Also collect text from same-origin iframes (capped to prevent resource exhaustion)
        try:
            for frame in page.frames[1:_MAX_FRAMES + 1]:
                try:
                    parts.append(frame.inner_text("body"))
                except Exception as exc:
                    # Cross-origin or detached frames are expected — log at debug only
                    logger.debug("[%s] Could not extract text from iframe: %s", self.district_name, exc)
        except Exception as exc:
            # page.frames access itself failed — log so we know iframe collection is broken
            logger.warning("[%s] Failed to iterate page frames: %s", self.district_name, exc)

        combined = "\n".join(parts)
        logger.debug(
            "[%s] Page text length: %d chars, %d frames",
            self.district_name, len(combined), len(page.frames)
        )
        return combined

    def _parse_peoplesoft_jobs(self, text: str, page_url: str) -> list[JobListing]:
        """Parse job listings from PeopleSoft rendered text.

        JeffCo's PeopleSoft renders each field as a label on one line
        followed by the value on the next line, e.g.:

            Job Title
            AP Proctor - Golden High School
            Job ID
            34827
            Location
            Golden Senior
            Department
            Golden Senior
            Job Family
            Paraprofessionals
            Posted Date
            02/18/2026
            Close Date
            Open Until Filled
        """
        # Known label lines (lowercase for comparison) — case-insensitive
        LABELS = {
            "job title", "job id", "location", "department",
            "job family", "job function", "posted date", "close date",
            # Common PeopleSoft variations
            "posting title", "position title", "req id", "requisition id",
        }
        # Map variant labels to canonical names
        LABEL_ALIASES = {
            "posting title": "job title",
            "position title": "job title",
            "req id": "job id",
            "requisition id": "job id",
        }

        lines = [l.strip() for l in text.split("\n") if l.strip()]

        # Walk lines building (label -> value) pairs.
        # If two labels appear back-to-back the first has an empty value.
        label_values: list[tuple[str, str]] = []
        i = 0
        while i < len(lines):
            if lines[i].lower() in LABELS:
                label = lines[i].lower()
                label = LABEL_ALIASES.get(label, label)
                # Next line is the value if it's not itself a label
                if i + 1 < len(lines) and lines[i + 1].lower() not in LABELS:
                    label_values.append((label, lines[i + 1]))
                    i += 2
                else:
                    label_values.append((label, ""))
                    i += 1
            else:
                i += 1

        # Group label-value pairs into per-job dicts.
        # A new job starts whenever we see "job title" and a previous job
        # already has a "job id" (guards against the table header row).
        jobs_data: list[dict] = []
        current: dict = {}
        for label, value in label_values:
            if label == "job title":
                if current.get("job id"):
                    jobs_data.append(current)
                current = {"job title": value}
            else:
                current[label] = value
        if current.get("job id"):
            jobs_data.append(current)

        # Convert to JobListing objects
        base = page_url.split("/psc/")[0] if "/psc/" in page_url else page_url
        listings = []
        for job in jobs_data:
            title = job.get("job title", "").strip()
            job_id = job.get("job id", "").strip()

            if not title or not job_id or len(title) < 5:
                continue

            # Validate job_id looks numeric (PeopleSoft uses 4-6 digit IDs)
            if not re.match(r"^\d{3,7}$", job_id):
                logger.debug("[%s] Skipping non-numeric job ID: %s", self.district_name, job_id[:20])
                continue

            # Skip nav/header artefacts
            if title.lower() in ("search jobs", "clear search", "save search", "job title"):
                continue

            # PeopleSoft Fluid direct job link — opens the specific posting.
            # The browser establishes a session on redirect, then shows the job.
            job_url = (
                f"{base}/psc/careers/EMPLOYEE/APPLICANT/c/"
                f"HRS_HRAM_FL.HRS_CG_SEARCH_FL.GBL"
                f"?Page=HRS_APP_JBPST_FL&Action=U&FOCUS=Applicant"
                f"&SiteId=3&JobOpeningId={job_id}&PostingSeq=1"
            )

            location = job.get("location", "") or job.get("department", "")
            job_family = job.get("job family", "")
            snippet = f"Job Family: {job_family}" if job_family else ""

            listings.append(JobListing(
                district=self.district_name,
                title=title,
                url=job_url,
                location=location,
                posted_date=job.get("posted date", ""),
                closing_date=job.get("close date", ""),
                description_snippet=snippet,
            ))

        return listings
