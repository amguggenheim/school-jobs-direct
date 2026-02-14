"""Scraper for RedRover K12 career sites (Next.js/MUI SPA)."""

from __future__ import annotations

import logging

from storage.models import JobListing
from .base import BaseScraper

logger = logging.getLogger(__name__)


class RedRoverScraper(BaseScraper):
    """Scraper for RedRover K12 job listing pages.

    RedRover sites are Next.js SPAs.  Job cards live inside a responsive
    grid.  We use Playwright to render the SPA and extract from the DOM.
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
            # Block media to save RAM
            page.route(
                "**/*.{png,jpg,jpeg,gif,svg,css,woff,woff2,ttf,eot}",
                lambda route: route.abort(),
            )

            logger.info(f"[{self.district_name}] Loading {self.base_url}")
            page.goto(self.base_url, wait_until="networkidle", timeout=60000)

            # Wait for job content to render — try multiple selectors
            # to handle legacy, mid-era, and modern RSC RedRover layouts
            selectors = [
                '[aria-label="job opening"]',        # Legacy MUI layout
                'a[href*="/opening/"]',              # Mid-era links to individual postings
                'strong',                            # Modern RSC layout uses <strong> for titles
            ]
            found = False
            for sel in selectors:
                try:
                    page.wait_for_selector(sel, timeout=10000)
                    found = True
                    break
                except Exception:
                    continue

            if not found:
                logger.warning(
                    f"[{self.district_name}] No job cards found after waiting — "
                    f"page may be empty or layout changed"
                )

            return self._extract_listings(page)
        finally:
            context.close()

    def _extract_listings(self, page) -> list[JobListing]:
        """Extract job listings from rendered job cards.

        Handles both legacy MUI layout (aria-label cards) and the newer
        grid layout where each job is a grid item containing a link to
        /org/{slug}/opening/{id}.
        """
        raw_jobs = page.evaluate("""() => {
            const results = [];
            const seen = new Set();

            // Date patterns
            const dateRe = /\\b\\d{1,2}\\/\\d{1,2}\\/\\d{2,4}\\b|\\b[A-Z][a-z]{2,8}\\s+\\d{1,2},?\\s+\\d{4}\\b|\\b\\d{4}-\\d{2}-\\d{2}\\b/;
            const postedRe = /[Pp]osted[:\\s]+(?:on\\s+)?([\\w\\s,\\/]+\\d{4})/;

            // Strategy 1: Legacy MUI cards with aria-label="job opening"
            const legacyCards = document.querySelectorAll('[aria-label="job opening"]');
            for (const card of legacyCards) {
                const titleEl = card.querySelector('.MuiTypography-h4, h3, h4');
                const title = titleEl ? titleEl.innerText.trim() : '';
                if (!title) continue;

                const linkEl = card.querySelector('a[href*="/opening/"]');
                const url = linkEl ? linkEl.href : '';
                if (seen.has(url)) continue;
                seen.add(url);

                const tinyEls = card.querySelectorAll('.MuiTypography-tiny');
                const meta = Array.from(tinyEls).map(e => e.innerText.trim()).filter(t => t.length > 0);
                const location = meta.length >= 2 ? meta[1] : '';

                let postedDate = '';
                const cardText = card.innerText;
                const postedMatch = cardText.match(postedRe);
                if (postedMatch) postedDate = postedMatch[1].trim();
                else { const dm = cardText.match(dateRe); if (dm) postedDate = dm[0]; }

                results.push({title, url, location, postedDate});
            }

            // Strategy 2: Mid-era grid layout — find links to /opening/ pages
            if (results.length === 0) {
                const links = document.querySelectorAll('a[href*="/opening/"]');
                for (const link of links) {
                    const url = link.href;
                    if (seen.has(url)) continue;
                    seen.add(url);

                    let container = link.parentElement;
                    for (let i = 0; i < 8 && container; i++) {
                        if (container.parentElement &&
                            container.parentElement.querySelectorAll('a[href*="/opening/"]').length > 1) {
                            break;
                        }
                        container = container.parentElement;
                    }
                    if (!container) container = link.parentElement;

                    let title = link.innerText.trim();
                    if (!title && container) {
                        const headingEl = container.querySelector('h1, h2, h3, h4, h5, strong');
                        title = headingEl ? headingEl.innerText.trim() : '';
                    }
                    if (!title) continue;

                    let location = '';
                    if (container) {
                        const lines = container.innerText.split('\\n').map(l => l.trim()).filter(l => l.length > 0);
                        for (const line of lines) {
                            if (line !== title && (
                                /school|building|campus|center|academy/i.test(line) ||
                                /\\b(elementary|middle|high|jr|sr|primary)\\b/i.test(line)
                            )) {
                                location = line.substring(0, 100);
                                break;
                            }
                        }
                    }

                    let postedDate = '';
                    if (container) {
                        const cardText = container.innerText;
                        const postedMatch = cardText.match(postedRe);
                        if (postedMatch) postedDate = postedMatch[1].trim();
                        else { const dm = cardText.match(dateRe); if (dm) postedDate = dm[0]; }
                    }

                    results.push({title, url, location, postedDate});
                }
            }

            // Strategy 3: Modern RSC layout — no /opening/ links, jobs rendered
            // inline with titles in <strong> tags within a grid
            if (results.length === 0) {
                const skipPatterns = /^(job openings?|about us|contact|benefits|our |join |application|learn more|apply now|view all|search|home|menu|close|sign in|log in|back to|copyright|©)/i;
                const mainEl = document.querySelector('main') || document.body;
                const strongs = mainEl.querySelectorAll('strong');

                for (const el of strongs) {
                    // Skip nav/header/footer elements
                    if (el.closest('nav, header, footer')) continue;

                    const title = el.innerText.trim();
                    if (!title || title.length < 3 || title.length > 200) continue;
                    if (skipPatterns.test(title)) continue;
                    if (seen.has(title)) continue;

                    // Walk up to find the card container: stop when parent has
                    // multiple children (likely the grid wrapper)
                    let card = el.parentElement;
                    for (let i = 0; i < 10 && card && card.parentElement; i++) {
                        if (card.parentElement.children.length > 2) break;
                        card = card.parentElement;
                    }

                    // Require that the card has substantial text (not just a heading)
                    const cardText = card ? card.innerText : '';
                    if (cardText.length < 20) continue;

                    // If several strong elements share the same container,
                    // it's likely a description block, not a card grid — skip
                    if (card) {
                        const strongsInCard = card.querySelectorAll('strong');
                        if (strongsInCard.length > 3) continue;
                    }

                    seen.add(title);

                    // Extract location from card text
                    let location = '';
                    if (card) {
                        const lines = cardText.split('\\n').map(l => l.trim()).filter(l => l.length > 0);
                        for (const line of lines) {
                            if (line !== title && (
                                /school|building|campus|center|academy/i.test(line) ||
                                /\\b(elementary|middle|high|jr|sr|primary)\\b/i.test(line)
                            )) {
                                location = line.substring(0, 100);
                                break;
                            }
                        }
                    }

                    // Posted date
                    let postedDate = '';
                    if (card) {
                        const postedMatch = cardText.match(postedRe);
                        if (postedMatch) postedDate = postedMatch[1].trim();
                        else { const dm = cardText.match(dateRe); if (dm) postedDate = dm[0]; }
                    }

                    // No individual job URLs in RSC layout — use empty string
                    // (Python code will fall back to base_url)
                    results.push({title, url: '', location, postedDate});
                }
            }

            return results;
        }""")

        seen = set()
        listings = []

        for job in raw_jobs:
            title = job.get("title", "").strip()
            url = job.get("url", "") or self.base_url
            if not title:
                continue
            # Dedup by URL when available, otherwise by title
            key = url if url != self.base_url else title
            if key in seen:
                continue
            seen.add(key)

            listings.append(JobListing(
                district=self.district_name,
                title=title,
                url=url,
                location=job.get("location", ""),
                posted_date=job.get("postedDate", ""),
            ))

        return listings
