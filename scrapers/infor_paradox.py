"""Scraper for Infor/Paradox career sites."""

from __future__ import annotations

import json
import logging
import re
from urllib.parse import parse_qs, quote, urlparse

from storage.models import JobListing
from .base import BaseScraper, ScraperBlocked

logger = logging.getLogger(__name__)


_MAX_PAGES = 100  # Safety cap to prevent runaway pagination

# ── Infor CloudSuite HCM "Candidate Experience" ──────────────────────────
#
# Some districts (Boulder Valley, confirmed live 2026-12-04) have moved off
# the Paradox-style standalone board and onto Infor CloudSuite HCM, served
# from css-<tenant>-prd.inforcloudsuite.com. Its job list is the same plain
# JSON endpoint the page itself calls:
#
#   GET /hcm/Jobs/list/JobPosting.SearchForJobsResults
#       ?pageop=load&pagesize=200&pagepanel=JobsHomePage.Jobs.Jobs
#       &csk.JobBoard=EXTERNAL&csk.HROrganization=<ORG>&csk.showusingxi=true
#
# It needs no session cookie and no browser, and paginates by following
# ``dataViewSet.pagingUrls.nextPageUrl`` while ``pagingInfo.hasNext`` is set.
_INFOR_CLOUDSUITE_HOST_MARKER = "inforcloudsuite.com"
_INFOR_LIST_PATH = "/hcm/Jobs/list/JobPosting.SearchForJobsResults"
_INFOR_LIST_PANEL = "JobsHomePage.Jobs.Jobs"
_INFOR_PAGE_SIZE = 200


class InforParadoxScraper(BaseScraper):
    """Scraper for Infor/Paradox-powered career sites.

    Three shapes are handled, in this order of preference:

    1. **Infor CloudSuite HCM** (``*.inforcloudsuite.com``) — a documented
       JSON list endpoint. Chosen by hostname; nothing else is attempted,
       because the Paradox probes below are meaningless on that host.
    2. **Paradox** ``/api/get-jobs`` — POST, paginated 10 at a time.
    3. Embedded ``window.__PRELOAD_STATE__`` JSON, then a Playwright fallback.
    """

    def fetch_listings(self) -> list[JobListing]:
        listings = []

        # Infor CloudSuite is a completely different API surface from Paradox.
        # Dispatch on hostname and return directly — ScraperBlocked propagates
        # so a schema change surfaces instead of degrading to a silent zero.
        if _INFOR_CLOUDSUITE_HOST_MARKER in (urlparse(self.base_url).netloc or "").lower():
            return self._try_infor_cloudsuite()

        # First try: Paradox /api/get-jobs endpoint (returns all jobs)
        try:
            listings = self._try_paradox_api()
            if listings:
                return listings
        except ScraperBlocked:
            # 403/429 must propagate — don't downgrade to a silent fallback.
            raise
        except Exception as e:
            logger.warning(f"[{self.district_name}] Paradox API failed: {e}")

        # Second try: fetch page source and look for embedded JSON
        try:
            resp = self._get(self.base_url)
            listings = self._extract_from_preload(resp.text)
            if listings:
                logger.info(
                    f"[{self.district_name}] Extracted {len(listings)} listings "
                    f"from preload state"
                )
                return listings
        except ScraperBlocked:
            raise
        except Exception as e:
            logger.warning(f"[{self.district_name}] Preload extraction failed: {e}")

        # Third try: look for an API endpoint in the page source
        try:
            resp = self._get(self.base_url)
            api_listings = self._try_api_endpoints(resp.text)
            if api_listings:
                return api_listings
        except ScraperBlocked:
            raise
        except Exception as e:
            logger.warning(f"[{self.district_name}] API endpoint search failed: {e}")

        # Third try: use Playwright
        try:
            listings = self._browser_fallback()
        except ScraperBlocked:
            raise
        except Exception as e:
            logger.error(f"[{self.district_name}] Browser fallback failed: {e}")

        return listings

    # ------------------------------------------------------------------
    # Infor CloudSuite HCM (Candidate Experience)
    # ------------------------------------------------------------------

    def _try_infor_cloudsuite(self) -> list[JobListing]:
        """Fetch every posting from an Infor CloudSuite HCM job board.

        Walks the cursor-paginated JSON list endpoint. Raises
        ``ScraperBlocked`` when the response arrives but has lost the
        ``dataViewSet`` envelope — that means Infor changed the payload
        shape, which must not look like "this district has no jobs".
        """
        parsed = urlparse(self.base_url)
        root = f"{parsed.scheme}://{parsed.netloc}"
        params = parse_qs(parsed.query)

        # csk.* are Infor's "context switch keys" — they select which
        # organization's board and which audience (EXTERNAL vs INTERNAL)
        # the endpoint answers for. Without the org key the endpoint
        # returns an empty board, so a missing key is a config error.
        org = (params.get("csk.HROrganization") or [""])[0]
        if not org:
            raise ScraperBlocked(
                f"Infor CloudSuite URL for {self.district_name} is missing "
                f"csk.HROrganization — cannot identify the job board",
                status_code=503,
            )
        job_board = (params.get("csk.JobBoard") or ["EXTERNAL"])[0]

        csk = (
            f"csk.showusingxi=true&csk.JobBoard={quote(job_board)}"
            f"&csk.HROrganization={quote(org)}"
        )
        next_url = (
            f"{root}{_INFOR_LIST_PATH}?pageop=load&pagesize={_INFOR_PAGE_SIZE}"
            f"&pagepanel={_INFOR_LIST_PANEL}&{csk}"
        )

        listings: list[JobListing] = []
        seen: set[str] = set()

        for page_num in range(1, _MAX_PAGES + 1):
            resp = self._get(next_url, headers={"Accept": "application/json"})
            data = self._safe_json(resp)

            view = data.get("dataViewSet") if isinstance(data, dict) else None
            if not isinstance(view, dict):
                raise ScraperBlocked(
                    f"Infor CloudSuite response for {self.district_name} has no "
                    f"dataViewSet envelope — likely schema change",
                    status_code=503,
                )

            rows = view.get("data") or []
            for row in rows:
                listing = self._infor_row_to_listing(row, root, csk)
                if listing is None:
                    continue
                key = listing.url or listing.title
                if key in seen:
                    continue
                seen.add(key)
                listings.append(listing)

            paging = view.get("pagingInfo") or {}
            paging_urls = view.get("pagingUrls") or {}
            follow = paging_urls.get("nextPageUrl")
            if not (paging.get("hasNext") and follow):
                break
            next_url = follow
            if page_num == _MAX_PAGES:
                logger.warning(
                    "[%s] Infor CloudSuite pagination hit the %d-page cap",
                    self.district_name, _MAX_PAGES,
                )

        logger.info(
            "[%s] Infor CloudSuite returned %d listings (org=%s, board=%s)",
            self.district_name, len(listings), org, job_board,
        )
        return listings

    @staticmethod
    def _infor_field(row: dict, name: str) -> str:
        """Read one Infor field's display value as a string.

        Infor wraps every field as ``{"value": ..., "stateValues": [...]}``.
        ``stateValues`` carries the human-readable label for coded fields
        (e.g. value ``PARA ED INTERPRETERS`` → label ``Paraeducators/...``),
        so prefer the label when one is present.
        """
        field = (row.get("fields") or {}).get(name)
        if not isinstance(field, dict):
            return ""
        states = field.get("stateValues")
        if isinstance(states, list) and states and isinstance(states[0], dict):
            label = states[0].get("label")
            if label:
                return str(label).strip()
        value = field.get("value")
        if value is None or isinstance(value, bool):
            return ""
        return str(value).strip()

    def _infor_row_to_listing(self, row: dict, root: str, csk: str) -> JobListing | None:
        """Convert one Infor ``JobPosting`` row into a JobListing."""
        if not isinstance(row, dict):
            return None

        title = self._infor_field(row, "Description")
        if not title:
            return None

        # Location arrives as "US:CO:BROOMFIELD" plus pre-split components.
        city = self._infor_field(row, "LocationOfJob_prd_Location_ohb_3_chb_")
        state = self._infor_field(row, "LocationOfJob_prd_Location_ohb_2_chb_")
        if city:
            location = f"{city.title()}, {state}" if state else city.title()
        else:
            location = self._infor_field(row, "LocationOfJob")

        # PostingDateRange_prd_Begin is a bare YYYYMMDD integer.
        raw_date = self._infor_field(row, "PostingDateRange_prd_Begin") \
            or self._infor_field(row, "PostingDateRange")
        posted_date = ""
        if re.fullmatch(r"\d{8}", raw_date):
            posted_date = f"{raw_date[0:4]}-{raw_date[4:6]}-{raw_date[6:8]}"

        job_id = self._infor_field(row, "JobId") or self._infor_field(row, "JobRequisition")

        # Detail-page URL. `resourceId` is Infor's addressable key, e.g.
        # JobPosting[JobPostingSet](BVSD,17891,1) — brackets and parens must
        # be percent-encoded but the commas inside are left as-is, which is
        # exactly how the site's own links are built.
        url = self.base_url
        resource_id = row.get("resourceId")
        if isinstance(resource_id, str) and resource_id:
            encoded = quote(resource_id, safe=",")
            navs = row.get("navigations")
            nav = navs[0] if isinstance(navs, list) and navs else "JobPostingDisplayNav"
            url = (
                f"{root}/hcm/Jobs/form/{encoded}.JobPostingDisplay"
                f"?fromlist=JobPosting.SearchForJobsResults"
                f"&navigation={encoded}.{nav}&{csk}"
            )

        return JobListing(
            district=self.district_name,
            title=title,
            url=url,
            job_id=str(job_id),
            category=self._infor_field(row, "Category"),
            location=location,
            posted_date=posted_date,
            description_snippet=self._infor_field(row, "WorkType"),
        )

    def _try_paradox_api(self) -> list[JobListing]:
        """Try the Paradox /api/get-jobs endpoint.

        Paradox career sites expose a POST endpoint that returns all jobs
        as JSON (10 per page). We first GET the main page to establish a
        session cookie, then paginate through /api/get-jobs?page_number=N.
        """
        # GET the main page to pick up the session cookie (ct)
        self._get(self.base_url)

        base_api_url = self.base_url.rstrip("/") + "/api/get-jobs"
        post_body = {"disable_switch_search_mode": False, "site_available_languages": ["en"]}
        extra_headers = {
            "Content-Type": "application/json",
            "Origin": self.base_url.rstrip("/"),
            "Referer": self.base_url.rstrip("/") + "/",
        }

        listings = []
        page = 1
        total_jobs = None
        cookie_retried = False
        clean_exit = False  # True only when we paginated to completion

        while page <= _MAX_PAGES:
            api_url = f"{base_api_url}?page_number={page}"
            try:
                resp = self._post(api_url, json=post_body, headers=extra_headers)
                data = self._safe_json(resp)
            except ScraperBlocked:
                # 403/429 — don't burn a cookie refresh on a block, just surface it.
                raise
            except Exception as e:
                # If the first request fails, the session cookie may be stale.
                # Re-GET the main page for a fresh cookie and retry once.
                if not cookie_retried:
                    cookie_retried = True
                    logger.warning(
                        f"[{self.district_name}] Paradox API failed, refreshing cookie: {e}"
                    )
                    self._get(self.base_url)
                    resp = self._post(api_url, json=post_body, headers=extra_headers)
                    data = self._safe_json(resp)
                else:
                    raise

            if total_jobs is None:
                total_jobs = data.get("totalJob", 0)

            jobs = data.get("jobs", [])
            if not jobs:
                # Empty page = end of results. Clean exit so the truncation
                # guard fires when total > what we got.
                clean_exit = True
                break

            for job in jobs:
                listing = self._extract_job_from_dict(job)
                if listing:
                    listings.append(listing)

            if len(listings) >= total_jobs:
                clean_exit = True
                break
            page += 1
        else:
            # Loop exited via _MAX_PAGES — treat as a clean (if defensive) exit
            # for the truncation check. Paginating past 100 pages is itself
            # an unusual state we'd want flagged.
            clean_exit = True

        # Content-marker sniff: API reported jobs exist but nothing parsed.
        # Paradox has shifted its response shape before — surface as blocked
        # rather than returning a silent zero.
        if total_jobs and not listings:
            raise ScraperBlocked(
                f"Paradox API reported {total_jobs} jobs but parser extracted 0 "
                f"for {self.district_name} — likely schema change",
                status_code=503,
            )

        # Silent-truncation guard: same pattern as the other API scrapers.
        # Only fires after a clean-exit pagination with total >= 10.
        if clean_exit and total_jobs and total_jobs >= 10 and len(listings) < total_jobs * 0.8:
            raise ScraperBlocked(
                f"Paradox pagination incomplete: {len(listings)} of {total_jobs} reported",
                status_code=503,
            )
        if not clean_exit and total_jobs and total_jobs >= 10 and len(listings) < total_jobs * 0.8:
            logger.warning(
                "[%s] Paradox returned %d of %d reported jobs after mid-pagination error",
                self.district_name, len(listings), total_jobs,
            )

        logger.info(
            f"[{self.district_name}] Paradox API returned {len(listings)} listings "
            f"(total: {total_jobs})"
        )

        # Enrich with posted dates from detail pages. The Paradox /api/get-jobs
        # endpoint omits dates, but each detail page embeds JSON-LD with datePosted.
        # Fetch in parallel to minimize added runtime.
        try:
            self._enrich_posted_dates(listings)
        except Exception as exc:
            logger.warning(
                f"[{self.district_name}] Date enrichment failed: {exc}"
            )

        return listings

    _DATE_POSTED_RE = re.compile(r'"datePosted":"([^"]+)"')

    def _enrich_posted_dates(self, listings: list[JobListing]) -> None:
        """Fetch detail pages for listings missing posted_date and extract datePosted.

        Paradox's JSON API doesn't return the posting date, but each detail page
        embeds Schema.org JobPosting JSON-LD that does. Parallelized to keep
        runtime reasonable (~2-3s for 100 jobs).
        """
        # Only enrich listings whose URL looks like a detail page we can fetch
        to_fetch = [
            l for l in listings
            if not l.posted_date and l.url and l.url.startswith(self.base_url.rstrip("/"))
        ]
        if not to_fetch:
            return

        from concurrent.futures import ThreadPoolExecutor, as_completed

        def fetch_one(listing: JobListing) -> tuple[JobListing, str]:
            try:
                resp = self._get(listing.url)
                m = self._DATE_POSTED_RE.search(resp.text)
                return listing, (m.group(1)[:10] if m else "")
            except Exception:
                return listing, ""

        with ThreadPoolExecutor(max_workers=10) as pool:
            futures = [pool.submit(fetch_one, l) for l in to_fetch]
            enriched = 0
            for f in as_completed(futures):
                listing, date = f.result()
                if date:
                    listing.posted_date = date
                    enriched += 1
        logger.info(
            f"[{self.district_name}] Enriched posted_date for "
            f"{enriched}/{len(to_fetch)} listings via detail pages"
        )

    def _extract_from_preload(self, html: str) -> list[JobListing]:
        """Try to extract job data from embedded JavaScript state.

        Returns listings only if ALL jobs are present in the preload.
        If totalJob > extracted count (paginated site), returns [] so
        the caller falls through to browser-based pagination.
        """
        patterns = [
            r"window\.__PRELOAD_STATE__\s*=\s*({.*?});",
            r"window\.__INITIAL_STATE__\s*=\s*({.*?});",
            r"window\.__DATA__\s*=\s*({.*?});",
            r"window\.jobData\s*=\s*(\[.*?\]);",
        ]

        for pattern in patterns:
            match = re.search(pattern, html, re.DOTALL)
            if match:
                try:
                    data = json.loads(match.group(1))
                    total_jobs = self._find_total_jobs(data)
                    listings = self._parse_json_state(data)
                    if listings and total_jobs and len(listings) < total_jobs:
                        logger.info(
                            f"[{self.district_name}] Preload has {len(listings)} of "
                            f"{total_jobs} jobs — will use browser pagination"
                        )
                        return []
                    return listings
                except json.JSONDecodeError:
                    continue

        return []

    _MAX_RECURSE_DEPTH = 10  # prevent stack overflow on adversarial JSON

    def _find_total_jobs(self, data: dict | list, _depth: int = 0) -> int | None:
        """Walk a preload state dict looking for a totalJob/total count."""
        if _depth > self._MAX_RECURSE_DEPTH:
            return None
        if isinstance(data, dict):
            for key in ("totalJob", "total", "totalJobs", "totalCount"):
                if key in data and isinstance(data[key], int):
                    return data[key]
            for value in data.values():
                if isinstance(value, dict):
                    result = self._find_total_jobs(value, _depth + 1)
                    if result:
                        return result
        return None

    def _parse_json_state(self, data: dict | list, _depth: int = 0) -> list[JobListing]:
        """Parse a preload state object to extract job listings."""
        if _depth > self._MAX_RECURSE_DEPTH:
            return []
        listings = []

        if isinstance(data, list):
            for item in data:
                listing = self._extract_job_from_dict(item)
                if listing:
                    listings.append(listing)
        elif isinstance(data, dict):
            # Walk the dict looking for arrays of job-like objects
            for key, value in data.items():
                if isinstance(value, list):
                    for item in value:
                        if isinstance(item, dict):
                            listing = self._extract_job_from_dict(item)
                            if listing:
                                listings.append(listing)
                elif isinstance(value, dict):
                    listings.extend(self._parse_json_state(value, _depth + 1))

        return listings

    def _extract_job_from_dict(self, d: dict) -> JobListing | None:
        """Try to extract a job listing from a dictionary."""
        # Look for common field names
        title_keys = ["title", "jobTitle", "job_title", "name", "positionTitle", "position_title"]
        url_keys = ["url", "originalURL", "applyUrl", "apply_url", "link", "detailUrl", "detail_url", "jobUrl"]
        location_keys = ["locations", "location", "locationText", "location_name", "locationName", "city", "site", "building", "school", "facility"]
        date_keys = ["originalPostingDate", "postedDate", "posted_date", "datePosted", "date_posted", "postingDate", "posting_date", "createdDate", "created_date", "publishDate", "publish_date", "created_at", "createdAt", "updatedDate"]

        title = None
        url = None
        location = ""
        posted_date = ""

        for key in title_keys:
            if key in d and d[key]:
                title = str(d[key]).strip()
                break

        for key in url_keys:
            if key in d and d[key]:
                raw_url = str(d[key]).strip()
                # originalURL is often a relative slug — make it absolute
                if raw_url and not raw_url.startswith(("http://", "https://")):
                    raw_url = self.base_url.rstrip("/") + "/" + raw_url.lstrip("/")
                url = raw_url
                break

        for key in location_keys:
            if key in d and d[key]:
                val = d[key]
                # Handle locations as array of objects (Paradox format)
                if isinstance(val, list) and val and isinstance(val[0], dict):
                    location = val[0].get("locationName", "") or val[0].get("name", "") or val[0].get("city", "")
                else:
                    location = str(val).strip()
                break

        for key in date_keys:
            if key in d and d[key]:
                posted_date = str(d[key]).strip()
                break

        if title and len(title) > 3:
            return JobListing(
                district=self.district_name,
                title=title,
                url=url or self.base_url,
                location=location,
                posted_date=posted_date,
            )
        return None

    def _try_api_endpoints(self, html: str) -> list[JobListing]:
        """Look for API endpoint URLs in page source and try fetching them."""
        # Look for API URLs in the JavaScript
        api_patterns = [
            r'"(https?://[^"]*api[^"]*jobs[^"]*)"',
            r'"(https?://[^"]*careers[^"]*api[^"]*)"',
            r'"(/api/[^"]*jobs[^"]*)"',
        ]

        for pattern in api_patterns:
            matches = re.findall(pattern, html, re.IGNORECASE)
            for url in matches:
                try:
                    resp = self._get(url)
                    data = self._safe_json(resp)
                    listings = self._parse_json_state(data)
                    if listings:
                        logger.info(
                            f"[{self.district_name}] Found {len(listings)} jobs via API: {url}"
                        )
                        return listings
                except Exception:
                    continue

        return []

    def _browser_fallback(self) -> list[JobListing]:
        """Use Playwright as a last resort."""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            logger.error(
                f"[{self.district_name}] Playwright not installed for browser fallback"
            )
            return []

        shared = self._get_browser()

        if shared:
            return self._scrape_links_with_browser(shared)

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                return self._scrape_links_with_browser(browser)
            finally:
                browser.close()

    def _scrape_links_with_browser(self, browser) -> list[JobListing]:
        """Extract job links from a rendered page using an existing browser.

        Paginates through all pages by clicking "Next" until no more pages.
        """
        context = browser.new_context(user_agent=self.user_agent)
        page = None
        try:
            page = context.new_page()
            page.set_default_timeout(45000)
            page.goto(self.base_url, wait_until="networkidle", timeout=45000)
            page.wait_for_timeout(5000)

            listings = []
            seen = set()
            pages_scraped = 0

            while pages_scraped < _MAX_PAGES:
                links = page.evaluate("""
                    () => {
                        const results = [];
                        document.querySelectorAll('a[href]').forEach(a => {
                            const text = a.innerText.trim();
                            const href = a.href;
                            if (text && text.length > 5 && href &&
                                href.includes('/job/')) {
                                results.push({title: text, url: href});
                            }
                        });
                        return results;
                    }
                """)

                if not isinstance(links, list):
                    logger.warning("[%s] page.evaluate() returned %s instead of list",
                                   self.district_name, type(links).__name__)
                    break

                for link in links:
                    if not isinstance(link, dict) or "url" not in link or "title" not in link:
                        continue
                    if link["url"] not in seen:
                        seen.add(link["url"])
                        listings.append(JobListing(
                            district=self.district_name,
                            title=str(link["title"]),
                            url=str(link["url"]),
                        ))

                pages_scraped += 1

                # Try clicking "Next" button for pagination
                next_btn = page.query_selector(
                    'button[aria-label*="Next"], '
                    'a[aria-label*="Next"], '
                    'button[aria-label*="next"], '
                    'a[aria-label*="next"], '
                    '[class*="next"]:not([disabled]), '
                    '[class*="Next"]:not([disabled])'
                )
                if next_btn and next_btn.is_enabled():
                    next_btn.click()
                    page.wait_for_timeout(3000)
                else:
                    break

            logger.info(
                f"[{self.district_name}] Browser fallback found {len(listings)} "
                f"links across {pages_scraped} page(s)"
            )
            # Ground-truth check: Paradox pages display a count too.
            try:
                self._verify_against_displayed_total(len(listings), page.inner_text("body"))
            except ScraperBlocked:
                raise
            except Exception:
                pass
            return listings
        finally:
            # Always close page before context for proper resource cleanup
            if page:
                try:
                    page.close()
                except Exception:
                    pass
            self._safe_close_context(context)
