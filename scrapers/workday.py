"""Scraper for Workday career sites using JSON API."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone

from storage.models import JobListing
from .base import BaseScraper, ScraperBlocked

logger = logging.getLogger(__name__)


_MAX_PAGES = 100  # Safety cap to prevent runaway pagination


class WorkdayScraper(BaseScraper):
    """Scraper for Workday-powered career sites.

    Workday exposes a JSON API for job searches. The endpoint is typically:
    https://{tenant}.wd5.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs
    """

    def fetch_listings(self) -> list[JobListing]:
        # Parse the Workday tenant and site from the URL
        # URL format: https://dcsd.wd5.myworkdayjobs.com/DCSD
        parts = self.base_url.rstrip("/").split("/")
        site = parts[-1]
        host = parts[2]  # e.g. dcsd.wd5.myworkdayjobs.com
        tenant = host.split(".")[0]

        api_url = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
        listings = self._fetch_from_api(api_url, host, site)

        # Fallback: try alternate site paths if primary returned 0 jobs
        if not listings:
            fallback_sites = [f"{tenant}_Careers", f"{tenant}_External", "External"]
            # Remove the original site from fallbacks
            fallback_sites = [s for s in fallback_sites if s != site]

            for alt_site in fallback_sites:
                alt_api = f"https://{host}/wday/cxs/{tenant}/{alt_site}/jobs"
                try:
                    probe = self._post(alt_api, json={
                        "appliedFacets": {}, "limit": 1, "offset": 0, "searchText": "",
                    })
                    probe_data = self._safe_json(probe)
                    if probe_data.get("jobPostings"):
                        logger.info(
                            "[%s] Fallback site '%s' has jobs — using it",
                            self.district_name, alt_site,
                        )
                        listings = self._fetch_from_api(alt_api, host, alt_site)
                        if listings:
                            # Store the working URL so run_scrape can persist it
                            self._redirected_url = f"https://{host}/{alt_site}"
                            break
                except ScraperBlocked:
                    # 403/429 on a probe — stop probing; let the caller surface it.
                    raise
                except Exception:
                    continue

        logger.info(f"[{self.district_name}] Found {len(listings)} total listings")
        return listings

    def _fetch_from_api(
        self, api_url: str, host: str, site: str,
    ) -> list[JobListing]:
        """Fetch all pages from a Workday jobs API endpoint."""
        listings = []
        seen_ids: set[str] = set()
        offset = 0
        limit = 20
        pages_fetched = 0
        total = 0
        clean_exit = False  # True only when we paginated to completion

        while pages_fetched < _MAX_PAGES:
            try:
                payload = {
                    "appliedFacets": {},
                    "limit": limit,
                    "offset": offset,
                    "searchText": "",
                }
                resp = self._post(api_url, json=payload)
                # Parse JSON directly without buffering entire response
                # requests library still buffers on .json() call, but we don't
                # hold it — process and discard per page.
                data = self._safe_json(resp)
                # Explicitly release response body after parsing
                resp.close()

                job_postings = data.get("jobPostings", []) if isinstance(data, dict) else []
                if not job_postings:
                    # Empty page = end of results. Treat as a clean exit so
                    # the silent-truncation guard fires when total > what we got.
                    # (Workday Academy 20 was returning empty after page 2 even
                    # though total=240, dropping 200 jobs silently before this.)
                    clean_exit = True
                    break

                for posting in job_postings:
                    # Dedup by externalPath, falling back to bulletinId/id
                    ext_path = posting.get("externalPath", "")
                    dedup_key = ext_path or posting.get("bulletinId", "") or posting.get("id", "")
                    if dedup_key and dedup_key in seen_ids:
                        self._note_skip("duplicate job id")
                        continue
                    if dedup_key:
                        seen_ids.add(dedup_key)

                    title = posting.get("title", "")
                    external_path = ext_path
                    posted_on = posting.get("postedOn", "")
                    location = posting.get("locationsText", "")

                    # Fallback: parse "Posted X Days Ago" from bulletFields
                    if not posted_on:
                        for field in posting.get("bulletFields", []):
                            m = re.match(r"[Pp]osted\s+(\d+)\+?\s+[Dd]ays?\s+[Aa]go", field)
                            if m:
                                days_ago = int(m.group(1))
                                dt = datetime.now(timezone.utc) - timedelta(days=days_ago)
                                posted_on = dt.strftime("%Y-%m-%d")
                                break
                            if re.match(r"[Pp]osted\s+[Tt]oday", field):
                                posted_on = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                                break
                            if re.match(r"[Pp]osted\s+[Yy]esterday", field):
                                posted_on = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
                                break

                    # Build description snippet from bulletFields (non-date fields)
                    snippet_parts = [
                        f for f in posting.get("bulletFields", [])
                        if not re.match(r"[Pp]osted\s+", f)
                    ]
                    description_snippet = " · ".join(snippet_parts[:3])

                    if external_path:
                        job_url = f"https://{host}/en-US/{site}{external_path}"
                    else:
                        job_url = self.base_url

                    listings.append(JobListing(
                        district=self.district_name,
                        title=title,
                        url=job_url,
                        location=location,
                        posted_date=posted_on,
                        description_snippet=description_snippet,
                    ))

                # Workday returns `total: 240` on the first page but
                # `total: 0` on subsequent pages — overwriting would zero out
                # the truncation-guard threshold. Take the max-ever instead.
                page_total = data.get("total", 0) if isinstance(data, dict) else 0
                if isinstance(page_total, int) and page_total > total:
                    total = page_total
                    self.reported_total = total
                offset += limit
                pages_fetched += 1
                if offset >= total:
                    clean_exit = True
                    break

            except ScraperBlocked:
                # 403/429 — surface as blocked, don't silently return partial results.
                raise
            except Exception as e:
                logger.error(f"[{self.district_name}] Workday API error at offset {offset}: {e}")
                break

        # Silent-truncation guard: only raise when pagination *completed
        # cleanly* and we're still missing >20% of reported total. Mid-page
        # API errors or 403/429 already break out non-cleanly and return
        # partial results gracefully — those don't trip this.
        # Skip the truncation check on tiny totals — a single dedup drop on
        # `total=2` would false-positive at 50%. Threshold only fires when
        # there are enough jobs for the percentage to be meaningful.
        if clean_exit and total >= 10 and len(listings) < total * 0.8:
            raise ScraperBlocked(
                f"Workday pagination incomplete: {len(listings)} of {total} reported",
                status_code=503,
            )
        if not clean_exit and listings:
            # Nothing at all falls through to the caller's fallbacks (and
            # shows as a zero). Paging stopped early: fail rather than pass off a partial list
            # (see SchoolSpring for why).
            raise ScraperBlocked(
                f"Workday pagination ended early: {len(listings)} of {total or 'unknown'} reported",
                status_code=503,
            )
        return listings
