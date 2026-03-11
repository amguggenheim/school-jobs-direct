"""Playwright-based browser scraper for PeopleSoft career sites."""

from __future__ import annotations

import logging

from storage.models import JobListing
from .base import BaseScraper

logger = logging.getLogger(__name__)

_MAX_PAGES = 100  # Safety cap to prevent runaway pagination

# PeopleSoft career site URLs
PEOPLESOFT_CONFIGS = {
    "Jefferson County Public Schools": {
        "jobs_url": "https://careers.jeffco.k12.co.us/psc/careers/EMPLOYEE/APPLICANT/c/HRS_HRAM_FL.HRS_CG_SEARCH_FL.GBL?FOCUS=Applicant&SiteId=3",
    },
}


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

        listings = []
        shared = self._get_browser()

        if shared:
            try:
                listings = self._scrape_with_browser(shared, jobs_url)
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
            except Exception as e:
                logger.error(f"[{self.district_name}] Browser scraper failed: {e}")

        logger.info(f"[{self.district_name}] Found {len(listings)} listings")
        return listings

    def _scrape_with_browser(self, browser, jobs_url: str) -> list[JobListing]:
        """Run the PeopleSoft scraping logic using an existing browser instance."""
        context = self._new_context(browser)
        try:
            page = context.new_page()
            page.set_default_navigation_timeout(60000)
            page.set_default_timeout(45000)
            self._setup_page_routing(page)

            listings = self._attempt_peoplesoft_scrape(page, jobs_url)

            # PeopleSoft is flaky — retry once if we got 0 jobs
            if not listings:
                logger.info("[%s] Got 0 jobs on first attempt, retrying", self.district_name)
                page.wait_for_timeout(3000)
                listings = self._attempt_peoplesoft_scrape(page, jobs_url)

            return listings
        finally:
            self._safe_close_context(context)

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

    def _attempt_peoplesoft_scrape(self, page, jobs_url: str) -> list[JobListing]:
        """Single attempt at loading and parsing PeopleSoft jobs."""
        logger.info(f"[{self.district_name}] Loading {jobs_url}")
        page.goto(jobs_url, wait_until="networkidle", timeout=60000)
        page.wait_for_timeout(5000)

        # PeopleSoft sometimes shows "cookies required" on first visit
        # or redirects to a ?cmd=login&errorPg=ckreq URL.
        # In both cases: cookies are now set, so just reload the target URL.
        body_text = page.inner_text("body")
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
            page.goto(jobs_url, wait_until="networkidle", timeout=60000)
            page.wait_for_timeout(5000)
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

        # Try to click search/view-all buttons inside the content frame
        for btn_text in ["View All Jobs", "Search Jobs", "Search"]:
            try:
                btn = frame.locator(f"text={btn_text}").first
                btn.click(timeout=8000)
                page.wait_for_timeout(6000)
                logger.info("[%s] Clicked '%s'", self.district_name, btn_text)
                break
            except Exception:
                continue

        # Wait for job results to appear — look for "Job Title" label or job ID pattern
        try:
            frame.locator("text=Job Title").first.wait_for(timeout=15000)
        except Exception:
            logger.debug("[%s] 'Job Title' label not found after button clicks", self.district_name)

        all_listings: list[JobListing] = []
        for page_num in range(1, _MAX_PAGES + 1):
            page_text = self._get_full_text(page)
            batch = self._parse_peoplesoft_jobs(page_text, page.url)
            logger.info("[%s] Page %d: parsed %d jobs (%d chars of text)", self.district_name, page_num, len(batch), len(page_text))
            all_listings.extend(batch)

            if page_num >= _MAX_PAGES:
                break

            # Try to click "Next" or ">" for the next page (in both frame and page)
            next_clicked = False
            for target in [frame, page]:
                if next_clicked:
                    break
                for selector in [
                    'a:has-text("Next")',
                    'a:has-text(">")',
                    'a[title="Next"]',
                    'button:has-text("Next")',
                ]:
                    try:
                        btn = target.locator(selector).first
                        if btn.is_visible(timeout=2000):
                            btn.click()
                            page.wait_for_timeout(5000)
                            next_clicked = True
                            break
                    except Exception:
                        continue

            if not next_clicked:
                break

        # Deduplicate by URL
        seen: set[str] = set()
        unique: list[JobListing] = []
        for listing in all_listings:
            if listing.url not in seen:
                seen.add(listing.url)
                unique.append(listing)

        return unique

    def _get_full_text(self, page) -> str:
        """Get full visible text including iframe content (PeopleSoft uses iframes heavily)."""
        parts = []

        # Main body text
        try:
            parts.append(page.inner_text("body"))
        except Exception:
            pass

        # Also collect text from all same-origin iframes
        try:
            for frame in page.frames[1:]:  # skip main frame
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
        # Known label lines (lowercase for comparison)
        LABELS = {
            "job title", "job id", "location", "department",
            "job family", "job function", "posted date", "close date",
        }

        lines = [l.strip() for l in text.split("\n") if l.strip()]

        # Walk lines building (label -> value) pairs.
        # If two labels appear back-to-back the first has an empty value.
        label_values: list[tuple[str, str]] = []
        i = 0
        while i < len(lines):
            if lines[i].lower() in LABELS:
                label = lines[i].lower()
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
