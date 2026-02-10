"""Scraper for Oracle HCM Cloud career sites (DPS, Cherry Creek, Aurora)."""

from __future__ import annotations

import json
import logging
from urllib.parse import urlparse

from storage.models import JobListing
from .base import BaseScraper

logger = logging.getLogger(__name__)

# Oracle HCM sites use a REST API under the hood. We use Playwright to load
# the page (which sets required session cookies), then intercept the API
# response that contains the full job listing data as JSON.

# Map district names to their Oracle HCM "all jobs" page URL.
# These URLs trigger the recruitingCEJobRequisitions API call.
ORACLE_HCM_CONFIGS = {
    "Denver Public Schools": {
        "jobs_url": "https://careers.dpsk12.org/en/sites/CX_1/jobs",
    },
    "Denver Public Schools Job Board": {
        "jobs_url": "https://dpsjobboard.dpsk12.org/en/sites/CX_1001/jobs",
    },
    "Cherry Creek School District": {
        "jobs_url": "https://enmv.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_2001/jobs",
    },
    "Aurora Public Schools": {
        "jobs_url": "https://fa-epop-saasfaprod1.fa.ocs.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/jobs",
    },
}


class OracleHCMScraper(BaseScraper):
    """Scraper for Oracle HCM Cloud / Oracle Recruiting Cloud career sites.

    These sites are SPAs backed by Oracle's recruitingCEJobRequisitions API.
    We use Playwright to load the page and intercept the API response, which
    contains structured job data (title, ID, location, posted date, etc.).

    If we can't intercept the API, we fall back to extracting links from
    the rendered page.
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

        config = ORACLE_HCM_CONFIGS.get(self.district_name, {})
        jobs_url = config.get("jobs_url", self.base_url)

        listings = []
        api_data = []

        def capture_api_response(response):
            """Intercept Oracle HCM API responses containing job data."""
            if "recruitingCEJobRequisitions" in response.url:
                try:
                    api_data.append(response.json())
                except Exception:
                    pass

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                context = browser.new_context(
                    user_agent=self.user_agent,
                    viewport={"width": 1280, "height": 720},
                )
                page = context.new_page()
                page.on("response", capture_api_response)

                logger.info(f"[{self.district_name}] Loading {jobs_url}")
                page.goto(jobs_url, wait_until="networkidle", timeout=60000)
                page.wait_for_timeout(8000)

                # If we captured API data, parse it
                if api_data:
                    listings = self._parse_api_data(api_data, jobs_url)

                    # If there are more pages, fetch them by scrolling/clicking
                    if listings:
                        total = self._get_total_count(api_data)
                        if total and total > len(listings):
                            listings.extend(
                                self._paginate(page, api_data, jobs_url, total, len(listings))
                            )
                else:
                    # Fallback: extract links from rendered page
                    logger.warning(
                        f"[{self.district_name}] No API data captured, "
                        f"falling back to link extraction"
                    )
                    listings = self._extract_links(page)

                browser.close()

        except Exception as e:
            logger.error(f"[{self.district_name}] Oracle HCM scraper failed: {e}")

        logger.info(f"[{self.district_name}] Found {len(listings)} total listings")
        return listings

    def _parse_api_data(self, api_data: list[dict], jobs_url: str) -> list[JobListing]:
        """Parse Oracle HCM API response to extract job listings."""
        listings = []
        seen_ids = set()

        # Determine the base URL for job detail links
        parsed = urlparse(jobs_url)
        base_url = f"{parsed.scheme}://{parsed.netloc}"

        # Find the site path (e.g., /en/sites/CX_1001)
        site_path = ""
        path_parts = parsed.path.split("/")
        for i, part in enumerate(path_parts):
            if part == "sites" and i + 1 < len(path_parts):
                site_path = "/".join(path_parts[: i + 2])
                break

        for data in api_data:
            items = data.get("items", [])
            for item in items:
                req_list = item.get("requisitionList", [])
                for req in req_list:
                    job_id = str(req.get("Id", ""))
                    title = req.get("Title", "")

                    if not title or job_id in seen_ids:
                        continue
                    seen_ids.add(job_id)

                    # Build job detail URL
                    if site_path:
                        job_url = f"{base_url}{site_path}/job/{job_id}"
                    else:
                        job_url = f"{base_url}/job/{job_id}"

                    # Extract location from Department or PrimaryLocation
                    location = req.get("Department", "") or req.get("PrimaryLocation", "")
                    posted_date = req.get("PostedDate", "")

                    listings.append(JobListing(
                        district=self.district_name,
                        title=title,
                        url=job_url,
                        location=location,
                        posted_date=posted_date,
                        description_snippet=req.get("ShortDescriptionStr", "")[:200],
                    ))

        return listings

    def _get_total_count(self, api_data: list[dict]) -> int:
        """Get total job count from API response."""
        for data in api_data:
            items = data.get("items", [])
            for item in items:
                total = item.get("TotalJobsCount")
                if total:
                    return int(total)
        return 0

    def _paginate(self, page, api_data, jobs_url, total, already_fetched):
        """Scroll/click to load more jobs and capture subsequent API calls."""
        more_listings = []
        max_pages = 30  # Safety limit

        for page_num in range(max_pages):
            if already_fetched + len(more_listings) >= total:
                break

            # Clear captured data for next page
            api_data.clear()

            # Try scrolling to bottom to trigger lazy loading
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            page.wait_for_timeout(3000)

            # Try clicking "Show More" / "Load More" / "Next" buttons
            for selector in [
                'button:has-text("Show More")',
                'button:has-text("Load More")',
                'button:has-text("More Jobs")',
                'a:has-text("Next")',
                '[class*="show-more"]',
                '[class*="load-more"]',
            ]:
                try:
                    btn = page.query_selector(selector)
                    if btn and btn.is_visible():
                        btn.click()
                        page.wait_for_timeout(3000)
                        break
                except Exception:
                    continue

            if api_data:
                new_jobs = self._parse_api_data(api_data, jobs_url)
                if not new_jobs:
                    break
                more_listings.extend(new_jobs)
            else:
                break

        return more_listings

    def _extract_links(self, page) -> list[JobListing]:
        """Fallback: extract job links from rendered page."""
        links = page.evaluate("""() => {
            const results = [];
            document.querySelectorAll('a[href]').forEach(a => {
                const text = a.innerText.trim();
                const href = a.href;
                if (text && text.length > 5 && href &&
                    !text.toLowerCase().match(
                        /^(home|about|contact|login|sign|faq|help|menu|close|search|privacy)/
                    )) {
                    results.push({title: text.split("\\n")[0], url: href});
                }
            });
            return results;
        }""")

        seen = set()
        listings = []
        for link in links:
            if link["url"] not in seen:
                seen.add(link["url"])
                listings.append(JobListing(
                    district=self.district_name,
                    title=link["title"],
                    url=link["url"],
                ))
        return listings
