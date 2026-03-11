"""Scraper for SchoolSpring (PowerSchool) career sites."""

from __future__ import annotations

import logging
from urllib.parse import urlparse

from storage.models import JobListing
from .base import BaseScraper

logger = logging.getLogger(__name__)

# SchoolSpring sites use a REST API at api.schoolspring.com.
# The district subdomain (e.g., d128.schoolspring.com) maps to a domainName
# parameter that can be left empty when hitting the subdomain directly.
# Job listings are returned as paginated JSON.

# API endpoint for fetching paged job listings
JOBS_API = "https://api.schoolspring.com/api/Jobs/GetPagedJobsWithSearch"

# Direct link format for individual job postings
JOB_URL_TEMPLATE = "https://www.schoolspring.com/jobs?jobid={job_id}"


_MAX_PAGES = 100  # Safety cap to prevent runaway pagination


class SchoolSpringScraper(BaseScraper):
    """Scraper for SchoolSpring job boards.

    SchoolSpring exposes a public REST API that returns job listings as JSON.
    No browser rendering needed — plain HTTP requests.
    """

    def fetch_listings(self) -> list[JobListing]:
        # The API identifies the district via Referer/Origin headers
        self.session.headers.update({
            "Referer": self.base_url,
            "Origin": self.base_url.rstrip("/"),
        })

        listings = []
        seen_ids: set[str] = set()
        page_num = 1
        page_size = 100  # request a large page to minimize round-trips
        total_records = None

        while page_num <= _MAX_PAGES:
            params = {
                "domainName": "",
                "keyword": "",
                "location": "",
                "category": "",
                "gradelevel": "",
                "jobtype": "",
                "organization": "",
                "swLat": "",
                "swLon": "",
                "neLat": "",
                "neLon": "",
                "page": page_num,
                "size": page_size,
            }

            try:
                resp = self._get(JOBS_API, params=params)
                data = self._safe_json(resp)
            except Exception as e:
                logger.error(
                    f"[{self.district_name}] SchoolSpring API request failed: {e}"
                )
                break

            if not isinstance(data, dict) or not data.get("success"):
                logger.error(
                    f"[{self.district_name}] SchoolSpring API error: "
                    f"{data.get('message', 'unknown') if isinstance(data, dict) else 'unexpected response type'}"
                )
                break

            value = data.get("value", {}) or {}
            if not isinstance(value, dict):
                break
            jobs_list = value.get("jobsList", [])

            if not jobs_list:
                break

            for job in jobs_list:
                job_id = str(job.get("jobId", ""))
                title = job.get("title", "").strip()
                if not title or not job_id:
                    continue
                if job_id in seen_ids:
                    continue
                seen_ids.add(job_id)

                employer = job.get("employer", "")
                location = job.get("location", "")
                # Combine employer and location for richer context
                loc_str = f"{employer} - {location}" if employer else location

                # Build snippet from description and/or job type
                desc = (job.get("description") or "").strip()
                job_type = (job.get("jobType") or job.get("category") or "").strip()
                snippet = f"{job_type}: {desc[:150]}" if job_type and desc else desc[:150] or job_type

                listings.append(JobListing(
                    district=self.district_name,
                    title=title,
                    url=JOB_URL_TEMPLATE.format(job_id=job_id),
                    location=loc_str,
                    posted_date=job.get("displayDate", ""),
                    description_snippet=snippet,
                ))

            # Check if there are more pages
            total_records = value.get("totalRecords", None)
            fetched_so_far = (page_num - 1) * page_size + len(jobs_list)
            if total_records is not None and fetched_so_far >= total_records:
                break
            if len(jobs_list) < page_size:
                break
            page_num += 1

        if total_records is not None and len(listings) < total_records * 0.8:
            logger.warning(
                "[%s] SchoolSpring pagination incomplete: got %d of %d reported jobs",
                self.district_name, len(listings), total_records,
            )
        logger.info(f"[{self.district_name}] Found {len(listings)} total listings")
        return listings

    def _get_domain_name(self) -> str:
        """Extract the subdomain prefix for the API domainName parameter.

        For 'https://d128.schoolspring.com/', the domainName is 'd128'.
        The API also works with an empty domainName when the Referer header
        is set, but using the subdomain is more explicit.
        """
        parsed = urlparse(self.base_url)
        host = parsed.hostname or ""
        # Extract subdomain: "d128.schoolspring.com" -> "d128"
        parts = host.split(".")
        if len(parts) >= 3 and "schoolspring" in parts:
            return parts[0]
        return ""
