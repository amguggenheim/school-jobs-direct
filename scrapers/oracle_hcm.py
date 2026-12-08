"""Scraper for Oracle HCM Cloud career sites.

Uses the Oracle recruitingCEJobRequisitions REST API directly — no Playwright needed.
Each district maps to an Oracle cloud host + site number.
"""

from __future__ import annotations

import logging
from urllib.parse import urlparse

from storage.models import JobListing
from .base import BaseScraper, ScraperBlocked

logger = logging.getLogger(__name__)

_MAX_PAGES = 100  # Safety cap to prevent runaway pagination

# Map district career page URLs to their Oracle cloud API host and site number.
# The career page URL often proxies to an Oracle cloud host.
# We hit the Oracle host directly.
ORACLE_API_MAP = {
    "careers.dpsk12.org": {
        "api_host": "esgj.fa.us2.oraclecloud.com",
        "site_number": "CX_1",
    },
    "dpsjobboard.dpsk12.org": {
        "api_host": "esgj.fa.us2.oraclecloud.com",
        "site_number": "CX_1001",
    },
    "enmv.fa.us2.oraclecloud.com": {
        "api_host": "enmv.fa.us2.oraclecloud.com",
        "site_number": "CX_2001",
    },
    "fa-epop-saasfaprod1.fa.ocs.oraclecloud.com": {
        "api_host": "fa-epop-saasfaprod1.fa.ocs.oraclecloud.com",
        "site_number": "CX_1",
    },
}


class OracleHCMScraper(BaseScraper):
    """Scraper for Oracle HCM Cloud / Oracle Recruiting Cloud career sites.

    Hits the recruitingCEJobRequisitions REST API directly with pagination.
    No browser or Playwright required.
    """

    def fetch_listings(self) -> list[JobListing]:
        parsed = urlparse(self.base_url)
        hostname = parsed.hostname or ""

        # Look up API config by hostname
        api_config = ORACLE_API_MAP.get(hostname)

        if not api_config:
            # Try to extract from URL directly (for oraclecloud.com URLs)
            api_host = hostname
            # Extract site number from URL path like /en/sites/CX_2001/jobs
            site_number = self._extract_site_number(parsed.path)
            if not site_number:
                logger.error(
                    f"[{self.district_name}] Could not determine Oracle API config "
                    f"for {hostname}. Add it to ORACLE_API_MAP."
                )
                return []
        else:
            api_host = api_config["api_host"]
            site_number = api_config["site_number"]

        api_base = f"https://{api_host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"

        # Always use the Oracle cloud host for job detail URLs.
        # Proxy domains (e.g. dpsjobboard.dpsk12.org) don't support deep links.
        frontend_base = f"https://{api_host}"
        site_path = f"/hcmUI/CandidateExperience/en/sites/{site_number}"

        listings = self._fetch_from_api(api_base, site_number, frontend_base, site_path)

        # Fallback: try alternate site numbers if primary returned 0 jobs
        if not listings:
            fallback_sites = ["CX_1", "CX_1001", "CX_2001"]
            fallback_sites = [s for s in fallback_sites if s != site_number]

            for alt_site in fallback_sites:
                try:
                    probe_params = {
                        "onlyData": "true",
                        "expand": "requisitionList.workLocation",
                        "finder": f"findReqs;siteNumber={alt_site},limit=1,offset=0,sortBy=POSTING_DATES_DESC",
                    }
                    probe_resp = self._get(api_base, params=probe_params)
                    probe_data = self._safe_json(probe_resp)
                    items = probe_data.get("items", [])
                    if items and items[0].get("requisitionList"):
                        logger.info(
                            "[%s] Fallback site number '%s' has jobs — using it",
                            self.district_name, alt_site,
                        )
                        # Rebuild site_path for the new site number
                        alt_site_path = site_path.replace(site_number, alt_site) if site_path else ""
                        listings = self._fetch_from_api(
                            api_base, alt_site, frontend_base, alt_site_path,
                        )
                        if listings:
                            # Update URL so run_scrape can persist the working site
                            new_url = self.base_url.replace(site_number, alt_site)
                            if new_url != self.base_url:
                                self._redirected_url = new_url
                            break
                except ScraperBlocked:
                    # 403/429 on a probe — stop probing; let the caller surface it.
                    raise
                except Exception:
                    continue

        logger.info(f"[{self.district_name}] Found {len(listings)} total listings")
        return listings

    def _fetch_from_api(
        self,
        api_base: str,
        site_number: str,
        frontend_base: str,
        site_path: str,
    ) -> list[JobListing]:
        """Fetch all pages from an Oracle HCM API endpoint."""
        listings = []
        offset = 0
        limit = 25
        seen_ids: set[str] = set()
        pages_fetched = 0
        total = 0
        clean_exit = False  # True only when we paginated to completion

        while pages_fetched < _MAX_PAGES:
            params = {
                "onlyData": "true",
                "expand": "requisitionList.workLocation",
                "finder": f"findReqs;siteNumber={site_number},limit={limit},offset={offset},sortBy=POSTING_DATES_DESC",
            }

            try:
                resp = self._get(api_base, params=params)
                data = self._safe_json(resp)
                # Explicitly release response body after parsing
                resp.close()
            except ScraperBlocked:
                # 403/429 — surface as blocked, don't silently return partial results.
                raise
            except Exception as exc:
                logger.error(f"[{self.district_name}] API request failed at offset {offset}: {exc}")
                break

            items = data.get("items", []) if isinstance(data, dict) else []
            if not items:
                # Empty page = end of results. Clean exit so the truncation
                # guard fires when total > what we got.
                clean_exit = True
                break

            item = items[0]
            total = item.get("TotalJobsCount", 0)
            if isinstance(total, int):
                self.reported_total = total
            req_list = item.get("requisitionList", [])

            if not req_list:
                clean_exit = True
                break

            for req in req_list:
                job_id = str(req.get("Id", ""))
                title = req.get("Title", "")

                if title and job_id in seen_ids:
                    self._note_skip("duplicate job id")
                    continue
                if not title:
                    self._note_skip("empty title", f"id {job_id}")
                    continue
                seen_ids.add(job_id)

                # Build job detail URL
                if site_path:
                    job_url = f"{frontend_base}{site_path}/job/{job_id}"
                else:
                    job_url = f"{frontend_base}/job/{job_id}"

                work_locs = req.get("workLocation", [])
                loc_name = work_locs[0].get("LocationName", "") if work_locs else ""
                location = (
                    loc_name
                    or req.get("PrimaryLocation", "")
                    or req.get("PrimaryWorkLocation", "")
                    or req.get("OrganizationName", "")
                    or req.get("Department", "")
                    or req.get("BusinessUnit", "")
                )
                if not location:
                    logger.debug(
                        "[%s] No location for '%s' — available keys: %s",
                        self.district_name, title, list(req.keys()),
                    )
                posted_date = req.get("PostedDate", "")
                closing_date = req.get("ClosingDate", "") or req.get("ExternalClosingDate", "") or ""
                description = req.get("ShortDescriptionStr", "") or ""

                listings.append(JobListing(
                    district=self.district_name,
                    title=title,
                    url=job_url,
                    location=location,
                    posted_date=posted_date,
                    closing_date=closing_date,
                    description_snippet=description[:200],
                ))

            offset += limit
            pages_fetched += 1
            if offset >= total:
                clean_exit = True
                break

        # Silent-truncation guard: only raise when pagination *completed
        # cleanly* and we're still missing >20% of reported total. Mid-page
        # API errors break out non-cleanly and gracefully return partials.
        # Skip the truncation check on tiny totals — a single dedup/empty-title
        # drop on `total=2` would false-positive at 50%. Threshold only fires
        # when there are enough jobs for the percentage to be meaningful.
        if clean_exit and total >= 10 and len(listings) < total * 0.8:
            raise ScraperBlocked(
                f"Oracle pagination incomplete: {len(listings)} of {total} reported",
                status_code=503,
            )
        if not clean_exit and listings:
            # Nothing at all falls through to the caller's fallbacks (and
            # shows as a zero). Paging stopped early: fail rather than pass off a partial list
            # (see SchoolSpring for why).
            raise ScraperBlocked(
                f"Oracle pagination ended early: {len(listings)} of {total or 'unknown'} reported",
                status_code=503,
            )
        return listings

    @staticmethod
    def _extract_site_number(path: str) -> str:
        """Extract site number (e.g. CX_2001) from a URL path."""
        parts = path.split("/")
        for i, part in enumerate(parts):
            if part == "sites" and i + 1 < len(parts):
                return parts[i + 1]
        return ""

    @staticmethod
    def _extract_site_path(path: str) -> str:
        """Extract the site path prefix (e.g. /en/sites/CX_2001) for building job URLs."""
        parts = path.split("/")
        for i, part in enumerate(parts):
            if part == "sites" and i + 1 < len(parts):
                return "/".join(parts[: i + 2])
        return ""
