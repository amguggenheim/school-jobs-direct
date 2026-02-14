"""Scraper for RedRover K12 career sites (Next.js/MUI SPA)."""

from __future__ import annotations

import logging
import re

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

            # Try DOM-based extraction first (legacy/mid-era layouts),
            # then fall back to RSC script parsing (modern layout)
            listings = self._extract_from_dom(page)
            if not listings:
                listings = self._extract_from_rsc(page)
            return listings
        finally:
            context.close()

    def _extract_from_dom(self, page) -> list[JobListing]:
        """Extract from rendered DOM — works for legacy and mid-era layouts."""
        # Wait briefly for legacy selectors
        for sel in ['[aria-label="job opening"]', 'a[href*="/opening/"]']:
            try:
                page.wait_for_selector(sel, timeout=5000)
                break
            except Exception:
                continue
        else:
            return []  # No legacy selectors found — skip to RSC

        raw_jobs = page.evaluate("""() => {
            const results = [];
            const seen = new Set();
            const dateRe = /\\b\\d{1,2}\\/\\d{1,2}\\/\\d{2,4}\\b|\\b[A-Z][a-z]{2,8}\\s+\\d{1,2},?\\s+\\d{4}\\b|\\b\\d{4}-\\d{2}-\\d{2}\\b/;
            const postedRe = /[Pp]osted[:\\s]+(?:on\\s+)?([\\w\\s,\\/]+\\d{4})/;

            // Legacy MUI cards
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

            // Mid-era: links to /opening/ pages
            if (results.length === 0) {
                const links = document.querySelectorAll('a[href*="/opening/"]');
                for (const link of links) {
                    const url = link.href;
                    if (seen.has(url)) continue;
                    seen.add(url);
                    let container = link.parentElement;
                    for (let i = 0; i < 8 && container; i++) {
                        if (container.parentElement &&
                            container.parentElement.querySelectorAll('a[href*="/opening/"]').length > 1) break;
                        container = container.parentElement;
                    }
                    if (!container) container = link.parentElement;
                    let title = link.innerText.trim();
                    if (!title && container) {
                        const h = container.querySelector('h1,h2,h3,h4,h5,strong');
                        title = h ? h.innerText.trim() : '';
                    }
                    if (!title) continue;
                    let location = '';
                    if (container) {
                        const lines = container.innerText.split('\\n').map(l => l.trim()).filter(Boolean);
                        for (const line of lines) {
                            if (line !== title && /school|building|campus|center|academy|elementary|middle|high/i.test(line)) {
                                location = line.substring(0, 100);
                                break;
                            }
                        }
                    }
                    results.push({title, url, location, postedDate: ''});
                }
            }
            return results;
        }""")

        return self._to_listings(raw_jobs)

    def _extract_from_rsc(self, page) -> list[JobListing]:
        """Extract job titles from Next.js RSC script data.

        Modern RedRover uses React Server Components where job data is
        streamed via self.__next_f.push() calls.  Job titles appear as
        "Title: ..." or "Job Title: ..." inside escaped HTML in the
        script payload.
        """
        logger.info(f"[{self.district_name}] Trying RSC script extraction")

        # Collect all script content containing RSC data
        rsc_text = page.evaluate("""() => {
            const scripts = document.querySelectorAll('script');
            const chunks = [];
            for (const s of scripts) {
                const t = s.textContent || '';
                if (t.includes('__next_f')) chunks.push(t);
            }
            return chunks.join('\\n');
        }""")

        if not rsc_text:
            logger.warning(f"[{self.district_name}] No RSC script data found")
            return []

        # Decode unicode escapes so we can regex the HTML content
        try:
            decoded = rsc_text.encode("utf-8").decode("unicode_escape")
        except Exception:
            decoded = rsc_text

        # Strategy A: "Title: X" or "Job Title: X" inside bold/strong tags
        # These appear as:  <strong ...>Title: Some Job</strong>
        # or:  <strong ...>Job Title:</strong></b>...<span ...> Some Job </span>
        titles = set()

        # Pattern 1: Title embedded in the strong tag text
        for m in re.finditer(
            r'(?:Job\s+)?Title:\s*([^<]+?)(?:</strong|</span)',
            decoded, re.IGNORECASE
        ):
            title = m.group(1).strip()
            if title and 3 < len(title) < 200:
                titles.add(title)

        # Pattern 2: Title after the strong tag, in next span
        for m in re.finditer(
            r'(?:Job\s+)?Title:</strong>.*?<span[^>]*>\s*([^<]+?)\s*</span',
            decoded, re.IGNORECASE | re.DOTALL
        ):
            title = m.group(1).strip()
            if title and 3 < len(title) < 200:
                titles.add(title)

        # Strategy B: Also look for "Position:" pattern
        for m in re.finditer(
            r'Position:\s*([^<]+?)(?:</strong|</span)',
            decoded, re.IGNORECASE
        ):
            title = m.group(1).strip()
            if title and 3 < len(title) < 200:
                titles.add(title)

        if not titles:
            # Strategy C: Fall back to visible page text — look for bold text
            # that appears on the rendered page
            logger.info(f"[{self.district_name}] RSC regex found nothing, trying page text")
            raw_jobs = page.evaluate("""() => {
                const results = [];
                const seen = new Set();
                // Get all bold/strong text visible on page
                const bolds = document.querySelectorAll('strong, b, [class*="Bold"]');
                for (const el of bolds) {
                    if (el.closest('nav, header, footer, script')) continue;
                    const text = el.innerText.trim();
                    if (!text || text.length < 3 || text.length > 200) continue;
                    if (seen.has(text)) continue;
                    // Skip common UI text
                    if (/^(job opening|about|contact|benefit|our |join |apply|view|search|home|menu|sign|log|back|©|http)/i.test(text)) continue;
                    seen.add(text);
                    results.push({title: text, url: '', location: '', postedDate: ''});
                }
                return results;
            }""")
            return self._to_listings(raw_jobs)

        logger.info(f"[{self.district_name}] RSC extraction found {len(titles)} titles")

        raw_jobs = [{"title": t, "url": "", "location": "", "postedDate": ""} for t in titles]
        return self._to_listings(raw_jobs)

    def _to_listings(self, raw_jobs: list[dict]) -> list[JobListing]:
        """Convert raw job dicts to JobListing objects with dedup."""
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
