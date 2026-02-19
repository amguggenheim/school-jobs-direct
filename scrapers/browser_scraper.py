"""Playwright-based browser scraper for PeopleSoft career sites."""

from __future__ import annotations

import logging
import re
from urllib.parse import urljoin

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
            page.set_default_navigation_timeout(45000)
            page.set_default_timeout(35000)
            self._setup_page_routing(page)

            logger.info(f"[{self.district_name}] Loading {jobs_url}")
            page.goto(jobs_url, wait_until="networkidle", timeout=45000)
            page.wait_for_timeout(3000)

            # PeopleSoft sometimes shows "cookies required" on first visit.
            # If so, click the return link and reload — cookies are set now.
            body_text = page.inner_text("body")
            if "cookies enabled" in body_text.lower():
                logger.info(f"[{self.district_name}] Cookie gate detected, retrying")
                try:
                    page.click("text=Return to Sign In", timeout=5000)
                    page.wait_for_timeout(3000)
                except Exception:
                    pass
                page.goto(jobs_url, wait_until="networkidle", timeout=45000)
                page.wait_for_timeout(3000)

            try:
                page.click("text=View All Jobs", timeout=10000)
                page.wait_for_timeout(5000)
            except Exception:
                pass

            try:
                page.click("text=Search Jobs", timeout=5000)
                page.wait_for_timeout(5000)
            except Exception:
                pass

            all_listings: list[JobListing] = []
            for page_num in range(1, _MAX_PAGES + 1):
                page_text = self._get_full_text(page)
                batch = self._parse_peoplesoft_jobs(page_text, page.url)
                logger.info("[%s] Page %d: parsed %d jobs (%d chars of text)", self.district_name, page_num, len(batch), len(page_text))
                all_listings.extend(batch)

                if page_num >= _MAX_PAGES:
                    break

                # Try to click "Next" or ">" for the next page
                next_clicked = False
                for selector in [
                    'a:has-text("Next")',
                    'a:has-text(">")',
                    'a[title="Next"]',
                    'button:has-text("Next")',
                ]:
                    try:
                        btn = page.locator(selector).first
                        if btn.is_visible(timeout=2000):
                            btn.click()
                            page.wait_for_timeout(4000)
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
        finally:
            context.close()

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
                except Exception:
                    pass
        except Exception:
            pass

        combined = "\n".join(parts)
        logger.debug(
            "[%s] Page text length: %d chars, %d frames",
            self.district_name, len(combined), len(page.frames)
        )
        return combined

    def _parse_peoplesoft_jobs(self, text: str, page_url: str) -> list[JobListing]:
        """Parse job listings from PeopleSoft rendered text.

        PeopleSoft renders jobs in a pattern like:
            Job Title
            Job ID12345       (or Req ID, Job Opening ID, Opening ID, Posting ID)
            LocationSome Location
            DepartmentSome Dept
            Job FamilySome Family
            Posted Date01/15/2026
            Close Date02/15/2026
        """
        listings = []

        # Split into sections by "Job ID" markers
        # Each job starts with a title line followed by Job ID
        lines = [l.strip() for l in text.split("\n") if l.strip()]

        # Regex that matches multiple PeopleSoft ID field variations
        _JOB_ID_RE = re.compile(
            r"(?:Job\s*ID|Req(?:uisition)?\s*(?:ID|Number)|Job\s*Opening\s*ID"
            r"|Opening\s*ID|Posting\s*(?:ID|Number)|Position\s*ID)\s*[:#]?\s*(\d+)",
            re.IGNORECASE,
        )

        i = 0
        while i < len(lines):
            line = lines[i]

            # Look for any PeopleSoft job ID pattern
            job_id_match = _JOB_ID_RE.match(line)
            if job_id_match:
                job_id = job_id_match.group(1)

                # Title is the line before Job ID
                title = lines[i - 1] if i > 0 else ""

                # Skip if title looks like a nav element
                if not title or len(title) < 5 or title.lower() in (
                    "search jobs", "clear search", "save search",
                ):
                    i += 1
                    continue

                # Parse subsequent metadata lines
                location = ""
                department = ""
                posted_date = ""
                close_date = ""
                job_family = ""

                for j in range(i + 1, min(i + 10, len(lines))):
                    meta = lines[j]
                    if meta.startswith("Location"):
                        location = meta[len("Location"):].strip()
                    elif meta.startswith("Department"):
                        department = meta[len("Department"):].strip()
                    elif meta.startswith("Posted Date"):
                        posted_date = meta[len("Posted Date"):].strip()
                    elif meta.startswith("Close Date"):
                        close_date = meta[len("Close Date"):].strip()
                    elif meta.startswith("Job Family"):
                        job_family = meta[len("Job Family"):].strip()
                    elif _JOB_ID_RE.match(meta):
                        # Hit next job
                        break

                # Build job URL
                base = page_url.split("/psc/")[0] if "/psc/" in page_url else page_url
                job_url = (
                    f"{base}/psc/careers/EMPLOYEE/APPLICANT/c/"
                    f"HRS_HRAM_FL.HRS_CG_SEARCH_FL.GBL?Page=HRS_APP_JBPST_FL"
                    f"&Action=U&FOCUS=Applicant&SiteId=3&JobOpeningId={job_id}"
                    f"&PostingSeq=1"
                )

                loc = location or department
                snippet = f"Job Family: {job_family}" if job_family else ""

                listings.append(JobListing(
                    district=self.district_name,
                    title=title,
                    url=job_url,
                    location=loc,
                    posted_date=posted_date,
                    closing_date=close_date,
                    description_snippet=snippet,
                ))

            i += 1

        return listings
