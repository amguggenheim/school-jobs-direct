"""Scraper for RedRover K12 career sites (Next.js RSC).

RedRover serves job data via React Server Components, streamed inline
as self.__next_f.push() calls in the initial HTML.  Each posting is a
``SimpleJobPosting`` GraphQL object with a ``name`` field we extract
via regex — no Playwright required.
"""

from __future__ import annotations

import logging
import re

from storage.models import JobListing
from .base import BaseScraper

logger = logging.getLogger(__name__)


class RedRoverScraper(BaseScraper):
    """Scraper for RedRover K12 job listing pages.

    Extracts structured job data from the RSC stream embedded in the
    initial HTML response.  Falls back to Playwright DOM extraction
    only if the RSC approach finds nothing.
    """

    # HTTP + RSC parsing is the primary path — Playwright only as fallback.
    # Mark as lightweight so it runs in Phase 1 without Chromium.
    requires_browser = False

    def fetch_listings(self) -> list[JobListing]:
        try:
            listings = self._extract_from_rsc_http()
            if listings:
                return listings
            logger.warning(f"[{self.district_name}] RSC extraction returned 0")
        except Exception as e:
            logger.error(f"[{self.district_name}] RSC extraction failed: {e}")

        # Fallback: Playwright for legacy layouts that need JS rendering
        try:
            return self._extract_with_playwright()
        except Exception as e:
            logger.error(f"[{self.district_name}] Playwright fallback failed: {e}")
            return []

    # ------------------------------------------------------------------
    # Primary: HTTP + RSC parsing
    # ------------------------------------------------------------------

    def _extract_from_rsc_http(self) -> list[JobListing]:
        """Fetch page with requests and parse SimpleJobPosting from RSC data."""
        resp = self._get(self.base_url)
        html = resp.text
        logger.info(
            f"[{self.district_name}] Fetched {len(html)} bytes from {self.base_url}"
        )
        return self._parse_rsc(html)

    def _parse_rsc(self, html: str) -> list[JobListing]:
        """Extract job titles and locations from SimpleJobPosting in RSC stream."""
        chunks = re.findall(
            r'self\.__next_f\.push\(\[(.*?)\]\)', html, re.DOTALL
        )
        if not chunks:
            logger.warning(f"[{self.district_name}] No RSC chunks in HTML")
            return []

        joined = "\n".join(chunks)

        # Build reference map for SimpleLocation objects.
        # RSC references look like: XX:{"__typename":"SimpleLocation","id":"...","name":"..."}
        # and are referenced in postings as "location":"$XX"
        loc_refs: dict[str, str] = {}
        for m in re.finditer(
            r'([0-9a-f]+):\{\\\"__typename\\\":\\\"SimpleLocation\\\",\\\"id\\\":\\\"(\d+)\\\",\\\"name\\\":\\\"(.*?)\\\"',
            joined,
        ):
            loc_refs[f"${m.group(1)}"] = m.group(3)

        # Extract each SimpleJobPosting with name + location
        seen = set()
        listings = []

        for m in re.finditer(
            r'\\\"__typename\\\":\\\"SimpleJobPosting\\\"'
            r',\\\"id\\\":\\\"(\d+)\\\"'
            r',\\\"name\\\":\\\"(.*?)\\\"'
            r'(.*?)(?=\\\"__typename\\\":\\\"SimpleJobPosting\\\"|$)',
            joined,
        ):
            job_id = m.group(1)
            title = m.group(2).strip()
            if not title or title in seen:
                continue
            seen.add(title)

            # Build per-job URL from the posting ID
            job_url = self.base_url.rstrip("/") + "/opening/" + job_id

            # Resolve location: inline object, $ref, or null
            location = ""
            posted_date = ""
            rest = m.group(3)
            loc_match = re.search(
                r'\\\"location\\\":(.*?)(?:,\\\"active)', rest
            )
            if loc_match:
                loc_raw = loc_match.group(1)
                if "SimpleLocation" in loc_raw:
                    name_m = re.search(r'\\\"name\\\":\\\"(.*?)\\\"', loc_raw)
                    if name_m:
                        location = name_m.group(1)
                elif loc_raw.startswith('\\"$'):
                    ref = loc_raw.strip('\\"')
                    location = loc_refs.get(ref, "")

            # Extract posted date (ISO format or YYYY-MM-DD)
            date_match = re.search(
                r'\\\"(?:postedDate|createdAt|publishedAt)\\\":\\\"([\d\-T:.Z]+?)\\\"', rest
            )
            if date_match:
                posted_date = date_match.group(1)[:10]  # truncate to YYYY-MM-DD

            # Decode unicode escapes safely (e.g. \u0026 -> &)
            if "\\u" in title:
                import json as _json
                try:
                    title = _json.loads(f'"{title}"')
                except (ValueError, _json.JSONDecodeError):
                    pass

            # Fallback to district city if no location found
            if not location and "city_state" in self.config:
                location = self.config["city_state"]

            listings.append(JobListing(
                district=self.district_name,
                title=title,
                url=job_url,
                location=location,
                posted_date=posted_date,
            ))

        logger.info(
            f"[{self.district_name}] RSC extraction found {len(listings)} postings"
        )
        return listings

    # ------------------------------------------------------------------
    # Fallback: Playwright DOM extraction (legacy/mid-era layouts)
    # ------------------------------------------------------------------

    def _extract_with_playwright(self) -> list[JobListing]:
        """Use Playwright for older RedRover layouts with DOM-based cards."""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            logger.error(
                f"[{self.district_name}] Playwright not installed. "
                f"Run: pip install playwright && playwright install chromium"
            )
            return []

        shared = self._get_browser()
        if shared:
            try:
                return self._scrape_dom(shared)
            except Exception as e:
                logger.error(f"[{self.district_name}] Playwright scraper failed: {e}")
                return []

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                try:
                    return self._scrape_dom(browser)
                finally:
                    browser.close()
        except Exception as e:
            logger.error(f"[{self.district_name}] Playwright scraper failed: {e}")
            return []

    def _scrape_dom(self, browser) -> list[JobListing]:
        """Extract from rendered DOM — legacy MUI and mid-era layouts."""
        context = self._new_context(browser)
        try:
            page = context.new_page()
            page.set_default_navigation_timeout(45000)
            page.set_default_timeout(35000)
            self._setup_page_routing(page)

            page.goto(self.base_url, wait_until="networkidle", timeout=45000)

            for sel in ['[aria-label="job opening"]', 'a[href*="/opening/"]']:
                try:
                    page.wait_for_selector(sel, timeout=5000)
                    break
                except Exception:
                    continue

            raw_jobs = page.evaluate("""() => {
                const results = [];
                const seen = new Set();

                // Legacy MUI cards
                for (const card of document.querySelectorAll('[aria-label="job opening"]')) {
                    const titleEl = card.querySelector('.MuiTypography-h4, h3, h4');
                    const title = titleEl ? titleEl.innerText.trim() : '';
                    if (!title) continue;
                    const linkEl = card.querySelector('a[href*="/opening/"]');
                    const url = linkEl ? linkEl.href : '';
                    if (seen.has(url || title)) continue;
                    seen.add(url || title);
                    results.push({title, url, location: '', postedDate: ''});
                }

                // Mid-era /opening/ links
                if (!results.length) {
                    for (const link of document.querySelectorAll('a[href*="/opening/"]')) {
                        const url = link.href;
                        if (seen.has(url)) continue;
                        seen.add(url);
                        const title = link.innerText.trim();
                        if (title) results.push({title, url, location: '', postedDate: ''});
                    }
                }
                return results;
            }""")

            if not isinstance(raw_jobs, list):
                logger.warning("[%s] page.evaluate() returned %s instead of list",
                               self.district_name, type(raw_jobs).__name__)
                return []

            seen = set()
            listings = []
            for job in raw_jobs:
                if not isinstance(job, dict):
                    continue
                title = str(job.get("title", "") or "").strip()
                url = job.get("url", "") or self.base_url
                key = url if url != self.base_url else title
                if not title or key in seen:
                    continue
                seen.add(key)

                # Fallback to district city if no location found
                location = job.get("location", "")
                if not location and "city_state" in self.config:
                    location = self.config["city_state"]

                listings.append(JobListing(
                    district=self.district_name,
                    title=title,
                    url=url,
                    location=location,
                    posted_date=job.get("postedDate", ""),
                ))
            return listings
        finally:
            self._safe_close_context(context)
