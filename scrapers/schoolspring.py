"""Scraper for SchoolSpring (PowerSchool) career sites."""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime
from urllib.parse import urlparse

from storage.models import JobListing
from .base import BaseScraper, ScraperBlocked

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
    Falls back to Playwright DOM extraction when the API returns 0 results
    (some districts have migrated to an SPA that serves empty HTML to
    non-JS clients).
    """

    # Playwright only needed as fallback — HTTP API is primary path.
    # Mark as lightweight so it runs in Phase 1 without Chromium.
    # If API fails, Playwright fallback self-launches a browser.
    requires_browser = False

    def fetch_listings(self) -> list[JobListing]:
        # employer.schoolspring.com is the legacy employer-portal style
        # (e.g. Quincy Public Schools post-AppliTrack migration). The
        # `?employer=N` URL serves a server-side rendered HTML table —
        # the api.schoolspring.com REST endpoint returns empty for these
        # IDs. Detect by host and route to the dedicated parser.
        if self._is_employer_portal():
            return self._fetch_via_employer_portal()

        # Try the REST API first — it's fast and lightweight.
        # _fetch_via_api raises ScraperBlocked on 403/429; propagate.
        listings = self._fetch_via_api()
        if listings:
            return listings

        # API returned 0 results — try Playwright fallback for SPA-only districts
        logger.warning(
            "[%s] SchoolSpring API returned 0 results, trying Playwright fallback",
            self.district_name,
        )
        try:
            return self._fetch_via_playwright()
        except ScraperBlocked:
            raise
        except Exception as e:
            logger.error(
                "[%s] SchoolSpring Playwright fallback failed: %s",
                self.district_name, e,
            )
            return []

    def _is_employer_portal(self) -> bool:
        """True if base_url points at the employer-portal style host."""
        host = (urlparse(self.base_url).hostname or "").lower()
        return host == "employer.schoolspring.com"

    @staticmethod
    def _inject_year(raw: str) -> str:
        """Turn ``"May 1"`` (the portal's compact format, no year) into
        ``"May 1, 2026"`` so JobListing's normalize_posted_date can parse.

        Year-rollover heuristic: if attaching the current year places the
        date more than 30 days in the future, the post is almost certainly
        from last year — subtract 1.
        """
        s = (raw or "").replace("\xa0", " ").strip()
        if not s:
            return ""
        # If the string already has a 4-digit year, leave it alone.
        if re.search(r"\b\d{4}\b", s):
            return s
        # Try to parse as "Mon DD" using current year. Append the year
        # to the input string so strptime is unambiguous (Python 3.15
        # removes the no-year fallback, see CPython gh-70647).
        s_clean = s.rstrip(", ").strip()
        now = datetime.utcnow()
        candidate = f"{s_clean} {now.year}"
        for fmt in ("%b %d %Y", "%B %d %Y"):
            try:
                dt = datetime.strptime(candidate, fmt)
            except ValueError:
                continue
            if (dt - now).days > 30:
                dt = dt.replace(year=now.year - 1)
            return dt.strftime("%b %d, %Y")
        # Couldn't parse — return raw and let downstream do its best.
        return s

    # ------------------------------------------------------------------
    # Primary: REST API
    # ------------------------------------------------------------------

    def _fetch_via_api(self) -> list[JobListing]:
        """Fetch listings from the SchoolSpring REST API."""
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
        clean_exit = False  # True only when we paginated to completion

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
                # Explicitly release response body after parsing
                resp.close()
            except ScraperBlocked:
                # 403/429 must propagate — don't swallow as a silent zero.
                raise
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
                # Empty page = end of results. Clean exit so the truncation
                # guard fires when total > what we got.
                clean_exit = True
                break

            for job in jobs_list:
                # `or ""` rather than a .get() default: SchoolSpring returns
                # explicit JSON nulls for absent fields, and .get() hands back
                # that None instead of the default, so .strip() blew up and
                # str(None) produced a truthy "None" job_id.
                job_id = str(job.get("jobId") or "").strip()
                title = (job.get("title") or "").strip()
                if job_id and job_id in seen_ids:
                    self._note_skip("duplicate job id")
                    continue
                if not title or not job_id:
                    self._note_skip("row missing title or id", job)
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
            if isinstance(total_records, int):
                self.reported_total = total_records
            fetched_so_far = (page_num - 1) * page_size + len(jobs_list)
            if total_records is not None and fetched_so_far >= total_records:
                clean_exit = True
                break
            if len(jobs_list) < page_size:
                # Reached a short page = end of results.
                clean_exit = True
                break
            page_num += 1

        # Silent-truncation guard: only when pagination *completed cleanly*.
        # Mid-pagination errors break out non-cleanly and gracefully degrade.
        # Skip the truncation check on tiny totals — a single dedup drop on
        # small samples would false-positive at 50%. Threshold only fires
        # when there are enough jobs for the percentage to be meaningful.
        if clean_exit and total_records is not None and total_records >= 10 and len(listings) < total_records * 0.8:
            raise ScraperBlocked(
                f"SchoolSpring pagination incomplete: {len(listings)} of {total_records} reported",
                status_code=503,
            )
        if not clean_exit and listings:
            # Nothing at all falls through to the caller's fallbacks (and
            # shows as a zero). Paging stopped early (request error, bad payload, page cap). A
            # partial list returned as success would read as "these are all
            # the openings" and overwrite the last good snapshot. Fail instead
            # so the sweep retries and carries forward.
            raise ScraperBlocked(
                f"SchoolSpring pagination ended early: {len(listings)} of "
                f"{total_records if total_records is not None else 'unknown'} reported",
                status_code=503,
            )
        logger.info(f"[{self.district_name}] API found {len(listings)} listings")
        return listings

    # ------------------------------------------------------------------
    # Employer-portal HTML (legacy employer.schoolspring.com style)
    # ------------------------------------------------------------------

    def _fetch_via_employer_portal(self) -> list[JobListing]:
        """Parse the legacy employer-portal HTML table.

        URL shape: ``https://employer.schoolspring.com/jobs/?employer=N``.
        The page is server-side rendered; each job is one ``<tr>`` with
        four ``<td class="cellData">`` cells in order:
          0: posted date (e.g. "May 1")
          1: title (with link to ``schoolspring.com/jobdetail?jobId=N``)
          2: employer name
          3: location

        The api.schoolspring.com REST endpoint returns empty for these
        legacy employer IDs, so the HTML parse is the only path.
        """
        try:
            resp = self._get(self.base_url)
        except ScraperBlocked:
            raise

        html = resp.text or ""
        # Content-marker sniff per the cross-scraper hardening contract:
        # if the response doesn't look like a SchoolSpring page at all,
        # treat as blocked rather than silently returning [].
        markers = ("schoolspring", "cellData", "jobdetail")
        if not any(m.lower() in html.lower() for m in markers):
            raise ScraperBlocked(
                f"SchoolSpring employer portal: response missing content "
                f"markers for {self.district_name}",
                status_code=503,
            )

        soup = self._parse_html(html)
        listings: list[JobListing] = []
        seen_ids: set[str] = set()
        jobid_re = re.compile(r"jobId=(\d+)", re.IGNORECASE)

        for tr in soup.find_all("tr"):
            cells = tr.find_all("td", class_="cellData")
            if len(cells) < 2:
                continue
            anchor = cells[1].find("a")
            if anchor is None:
                continue
            href = (anchor.get("href") or "").strip()
            m = jobid_re.search(href)
            if not m:
                continue
            job_id = m.group(1)
            if job_id in seen_ids:
                continue
            seen_ids.add(job_id)

            title = anchor.get_text(strip=True)
            if not title:
                continue

            posted_raw = cells[0].get_text(strip=True) if len(cells) >= 1 else ""
            posted = self._inject_year(posted_raw)
            employer = cells[2].get_text(strip=True) if len(cells) >= 3 else ""
            location = cells[3].get_text(strip=True) if len(cells) >= 4 else ""
            loc_str = f"{employer} - {location}" if employer and location else (location or employer)

            listings.append(JobListing(
                district=self.district_name,
                title=title,
                url=JOB_URL_TEMPLATE.format(job_id=job_id),
                location=loc_str,
                posted_date=posted,
            ))

        # Empty-but-valid sentinel: page had markers but parser found
        # nothing — fail loud rather than silent zero.
        if not listings:
            raise ScraperBlocked(
                f"SchoolSpring employer portal: 0 listings parsed from "
                f"valid-looking page for {self.district_name}",
                status_code=503,
            )

        logger.info(
            "[%s] Employer portal parsed %d listings",
            self.district_name, len(listings),
        )
        return listings

    # ------------------------------------------------------------------
    # Fallback: Playwright DOM extraction (SPA districts)
    # ------------------------------------------------------------------

    def _fetch_via_playwright(self) -> list[JobListing]:
        """Load the SchoolSpring page in Playwright and extract rendered listings."""
        context, page = self._get_new_page()
        try:
            page.goto(self.base_url, wait_until="networkidle", timeout=45000)

            # Wait for job cards or links to appear in the rendered DOM.
            # Cap total selector wait at 15s (not 8s per selector × 5 = 40s).
            _selector_deadline = time.monotonic() + 15
            for selector in [
                'a[href*="/jobs?jobid="]',
                'a[href*="/jobs/"]',
                '.job-listing',
                '[class*="job"]',
                'table tr a',
            ]:
                remaining = max(1000, int((_selector_deadline - time.monotonic()) * 1000))
                if remaining <= 1000:
                    break
                try:
                    page.wait_for_selector(selector, timeout=remaining)
                    break
                except Exception:
                    continue

            raw_jobs = page.evaluate("""() => {
                const results = [];
                const seen = new Set();

                // SchoolSpring job links contain jobid in the URL
                for (const link of document.querySelectorAll('a[href*="jobid="], a[href*="/jobs/"]')) {
                    const url = link.href || '';
                    if (seen.has(url)) continue;
                    seen.add(url);

                    // Extract title from link text or nearest heading
                    let title = link.innerText.trim();
                    if (!title) {
                        const heading = link.querySelector('h1, h2, h3, h4, h5, h6');
                        if (heading) title = heading.innerText.trim();
                    }
                    if (!title || title.length < 3) continue;

                    // Try to find location from sibling/parent elements
                    let location = '';
                    const parent = link.closest('tr, li, div, article');
                    if (parent) {
                        const locEl = parent.querySelector('[class*="location"], [data-field="location"]');
                        if (locEl) location = locEl.innerText.trim();
                    }

                    results.push({title, url, location});
                }

                // Fallback: look for table rows with job-like content
                if (!results.length) {
                    for (const row of document.querySelectorAll('table tr')) {
                        const cells = row.querySelectorAll('td');
                        if (cells.length < 2) continue;
                        const link = row.querySelector('a');
                        if (!link) continue;
                        const title = cells[0].innerText.trim() || link.innerText.trim();
                        const url = link.href || '';
                        if (!title || title.length < 3 || seen.has(url || title)) continue;
                        seen.add(url || title);
                        const location = cells.length > 2 ? cells[2].innerText.trim() : '';
                        results.push({title, url, location});
                    }
                }

                return results;
            }""")

            if not isinstance(raw_jobs, list):
                logger.warning(
                    "[%s] Playwright evaluate returned %s",
                    self.district_name, type(raw_jobs).__name__,
                )
                return []

            seen = set()
            listings = []
            for job in raw_jobs:
                if not isinstance(job, dict):
                    continue
                title = str(job.get("title", "") or "").strip()
                url = str(job.get("url", "") or "").strip() or self.base_url
                key = url if url != self.base_url else title
                if not title or key in seen:
                    continue
                seen.add(key)

                location = str(job.get("location", "") or "").strip()

                listings.append(JobListing(
                    district=self.district_name,
                    title=title,
                    url=url,
                    location=location,
                ))

            logger.info(
                "[%s] Playwright fallback found %d listings",
                self.district_name, len(listings),
            )
            return listings
        finally:
            self._safe_close_context(context)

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
