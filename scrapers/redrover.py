"""Scraper for RedRover K12 career sites (Next.js/MUI SPA)."""

from __future__ import annotations

import logging

from storage.models import JobListing
from .base import BaseScraper

logger = logging.getLogger(__name__)


class RedRoverScraper(BaseScraper):
    """Scraper for RedRover K12 job listing pages.

    RedRover sites are Next.js SPAs using Material UI components.
    Job cards are MuiPaper elements with aria-label="job opening".
    Each card contains:
    - Title in an h3 with MuiTypography-h4 class
    - Link (<a>) pointing to /org/{slug}/opening/{id}
    - Category and location in MuiTypography-tiny spans

    We use Playwright to render the SPA and extract from the DOM.
    All postings are displayed on a single page (no pagination).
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

        listings = []
        shared = self._get_browser()

        if shared:
            try:
                listings = self._scrape_with_browser(shared)
            except Exception as e:
                logger.error(f"[{self.district_name}] RedRover scraper failed: {e}")
        else:
            try:
                with sync_playwright() as p:
                    browser = p.chromium.launch(headless=True)
                    try:
                        listings = self._scrape_with_browser(browser)
                    finally:
                        browser.close()
            except Exception as e:
                logger.error(f"[{self.district_name}] RedRover scraper failed: {e}")

        logger.info(f"[{self.district_name}] Found {len(listings)} total listings")
        return listings

    def _scrape_with_browser(self, browser) -> list[JobListing]:
        """Run the RedRover scraping logic using an existing browser instance."""
        context = browser.new_context(
            user_agent=self.user_agent,
            viewport={"width": 1280, "height": 720},
        )
        try:
            page = context.new_page()

            logger.info(f"[{self.district_name}] Loading {self.base_url}")
            page.goto(self.base_url, wait_until="networkidle", timeout=60000)
            try:
                page.wait_for_selector(
                    '[aria-label="job opening"]', timeout=10000
                )
            except Exception:
                logger.warning(
                    f"[{self.district_name}] No job cards found after waiting — "
                    f"page may be empty or layout changed"
                )

            return self._extract_listings(page)
        finally:
            context.close()

    def _extract_listings(self, page) -> list[JobListing]:
        """Extract job listings from rendered MUI job cards."""
        raw_jobs = page.evaluate("""() => {
            const results = [];
            const cards = document.querySelectorAll('[aria-label="job opening"]');

            // Date patterns: M/D/YYYY, Mon DD YYYY, YYYY-MM-DD
            const dateRe = /\\b\\d{1,2}\\/\\d{1,2}\\/\\d{2,4}\\b|\\b[A-Z][a-z]{2,8}\\s+\\d{1,2},?\\s+\\d{4}\\b|\\b\\d{4}-\\d{2}-\\d{2}\\b/;
            // Pattern specifically for "Posted: date" or "Posted on date"
            const postedRe = /[Pp]osted[:\\s]+(?:on\\s+)?([\\w\\s,\\/]+\\d{4})/;

            for (const card of cards) {
                // Title lives in an h3 with MuiTypography-h4
                const titleEl = card.querySelector('.MuiTypography-h4');
                const title = titleEl ? titleEl.innerText.trim() : '';
                if (!title) continue;

                // Link to individual posting
                const linkEl = card.querySelector('a[href]');
                const url = linkEl ? linkEl.href : '';

                // Category and location are in MuiTypography-tiny spans
                const tinyEls = card.querySelectorAll('.MuiTypography-tiny');
                const meta = Array.from(tinyEls)
                    .map(e => e.innerText.trim())
                    .filter(t => t.length > 0);
                // Typically: [category, location, ...]
                const location = meta.length >= 2 ? meta[1] : '';

                // Look for a posted date in the card metadata
                let postedDate = '';
                const cardText = card.innerText;
                // First try "Posted: <date>" pattern
                const postedMatch = cardText.match(postedRe);
                if (postedMatch) {
                    postedDate = postedMatch[1].trim();
                } else {
                    // Fallback: look for any date that isn't a start/end date
                    const dateMatch = cardText.match(dateRe);
                    if (dateMatch) postedDate = dateMatch[0];
                }

                results.push({title, url, location, postedDate});
            }
            return results;
        }""")

        seen_urls = set()
        listings = []

        for job in raw_jobs:
            title = job.get("title", "").strip()
            url = job.get("url", "") or self.base_url
            if not title or url in seen_urls:
                continue
            seen_urls.add(url)

            listings.append(JobListing(
                district=self.district_name,
                title=title,
                url=url,
                location=job.get("location", ""),
                posted_date=job.get("postedDate", ""),
            ))

        return listings
