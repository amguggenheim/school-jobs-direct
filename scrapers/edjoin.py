"""Scraper for EdJoin (edjoin.org) school district job boards."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from storage.models import JobListing
from .base import BaseScraper, ScraperBlocked

logger = logging.getLogger(__name__)

# EdJoin uses .NET JSON date format: /Date(1770595200000)/
def _parse_dotnet_date(date_str: str) -> str:
    """Convert /Date(timestamp)/ to YYYY-MM-DD string."""
    if not date_str:
        return ""
    try:
        # Extract millisecond timestamp from /Date(1234567890000)/
        ts = int(date_str.replace("/Date(", "").replace(")/", ""))
        return datetime.fromtimestamp(ts / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    except (ValueError, AttributeError):
        return ""


_MAX_PAGES = 100  # Safety cap to prevent runaway pagination


class EdJoinScraper(BaseScraper):
    """Scraper for EdJoin career pages.

    EdJoin provides a JSON API at /Home/LoadJobs that returns paginated
    job listings. Requires a session cookie from visiting the page first.

    The base_url should be the full EdJoin district URL, e.g.:
    https://www.edjoin.org/Home/Jobs?districtID=770
    """

    def fetch_listings(self) -> list[JobListing]:
        # Extract districtID from the URL
        district_id = self._extract_district_id()
        if not district_id:
            logger.error(
                f"[{self.district_name}] Could not extract districtID from URL: {self.base_url}"
            )
            return []

        # Visit the page first to establish session cookies
        try:
            self._get(self.base_url)
        except ScraperBlocked:
            # 403/429 on the initial page — surface it, don't pretend we scraped.
            raise
        except Exception as exc:
            logger.error(f"[{self.district_name}] Failed to establish session: {exc}")
            return []

        listings = []
        seen_ids: set[str] = set()
        page = 1
        rows_per_page = 50
        total_records = 0
        clean_exit = False  # True only when we paginated to completion

        while page <= _MAX_PAGES:
            try:
                # Temporarily add XHR headers for this API call
                self.session.headers.update({
                    "X-Requested-With": "XMLHttpRequest",
                    "Accept": "application/json",
                })
                resp = self._get(
                    "https://www.edjoin.org/Home/LoadJobs",
                    params={
                        "rows": rows_per_page,
                        "page": page,
                        "sort": "postingDate",
                        "sortVal": 0,
                        "order": "desc",
                        "districtID": district_id,
                        "searchType": "all",
                        "catID": 0,
                        "days": 0,
                        "recruitmentCenterID": 0,
                        "stateID": 0,
                        "regionID": 0,
                        "searchID": 0,
                    },
                )
                data = self._safe_json(resp)
            except ScraperBlocked:
                # 403/429 mid-pagination — surface as blocked, not a silent partial.
                raise
            except Exception as exc:
                logger.error(f"[{self.district_name}] API request failed (page {page}): {exc}")
                break

            jobs = data.get("data", [])
            if not jobs:
                # Empty page = end of results. Clean exit so the truncation
                # guard fires when total > what we got.
                clean_exit = True
                break

            for job in jobs:
                posting_id = str(job.get("postingID", ""))
                if posting_id and posting_id in seen_ids:
                    continue
                if posting_id:
                    seen_ids.add(posting_id)
                title = job.get("positionTitle", "").strip()
                district = job.get("districtName", self.district_name).strip()
                city = job.get("city", "")
                county = job.get("fullCountyName", "")
                location = f"{city}, {county}" if city and county else city or county
                posted_date = _parse_dotnet_date(job.get("postingDate", ""))
                closing_date = _parse_dotnet_date(job.get("displayUntil", ""))
                category = job.get("categoryName", "")
                job_url = f"https://www.edjoin.org/Home/JobPosting/{posting_id}"

                if not title or not posting_id:
                    continue

                # Build snippet from category + salary range if available
                salary_min = job.get("salaryMin")
                salary_max = job.get("salaryMax")
                snippet_parts = []
                if category:
                    snippet_parts.append(category)
                if salary_min and salary_max:
                    snippet_parts.append(f"${salary_min:,.0f}-${salary_max:,.0f}")
                elif salary_min:
                    snippet_parts.append(f"From ${salary_min:,.0f}")

                listings.append(JobListing(
                    district=district,
                    title=title,
                    url=job_url,
                    location=location,
                    posted_date=posted_date,
                    closing_date=closing_date,
                    description_snippet=" · ".join(snippet_parts),
                ))

            total_pages = data.get("totalPages", 1)
            total_records = data.get("total", 0) or data.get("totalRecords", 0)
            if page >= total_pages:
                clean_exit = True
                break
            page += 1

        # Content-marker sniff: API claims jobs exist, but our parser got
        # nothing. That's a schema change, not a legitimate empty district —
        # surface as blocked so anomaly detection catches it before the
        # 3-run circuit breaker.
        if total_records and not listings:
            raise ScraperBlocked(
                f"EdJoin API reported {total_records} jobs but parser extracted 0 "
                f"for {self.district_name} — likely schema change",
                status_code=503,
            )
        # Silent-truncation guard: only when pagination *completed cleanly*.
        # Mid-pagination errors break out non-cleanly and gracefully degrade.
        # Skip the truncation check on tiny totals — a single dedup drop on
        # small samples would false-positive at 50%. Threshold only fires
        # when there are enough jobs for the percentage to be meaningful.
        if clean_exit and total_records >= 10 and len(listings) < total_records * 0.8:
            raise ScraperBlocked(
                f"EdJoin pagination incomplete: {len(listings)} of {total_records} reported",
                status_code=503,
            )
        if not clean_exit and total_records and len(listings) < total_records * 0.8:
            logger.warning(
                "[%s] EdJoin returned %d of %d reported jobs after mid-pagination error",
                self.district_name, len(listings), total_records,
            )
        logger.info(f"[{self.district_name}] Found {len(listings)} total listings")
        return listings

    def _extract_district_id(self) -> str:
        """Extract districtID from the URL query string."""
        from urllib.parse import urlparse, parse_qs
        parsed = urlparse(self.base_url)
        params = parse_qs(parsed.query)
        ids = params.get("districtID", [])
        return ids[0] if ids else ""
