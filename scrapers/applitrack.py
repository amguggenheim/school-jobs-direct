"""Scraper for Frontline/AppliTrack career sites."""

from __future__ import annotations

import logging
import re

from urllib.parse import urlparse

from bs4 import BeautifulSoup

from storage.models import JobListing
from .base import BaseScraper, ScraperBlocked

logger = logging.getLogger(__name__)

# Only districts whose AppliTrack URL differs from district_registry.yaml.
_URL_OVERRIDES = {
    "Maine Township HSD 207": "https://www.generalasp.com/D207/onlineapp/",
}

# Pre-compiled patterns
_APPLY_PATTERN = re.compile(r"applyFor\('(\d+)','([^']*?)','([^']*?)'\)")
_TITLE_PATTERN = re.compile(
    r"<td[^>]*id='wrapword'[^>]*>(.*?)</td>.*?JobID:\s*(\d+)",
    re.DOTALL,
)
_HTML_TAG = re.compile(r"<[^>]+>")
_LOC_LABEL = re.compile(r"Location\s*:?", re.IGNORECASE)
_DATE_LABEL = re.compile(
    r"(?:Date\s*Posted|Posted\s*Date|Posting\s*Date)\s*:?", re.IGNORECASE,
)
_SECTION_ID = re.compile(r"^p(\d+)(?:[_\-]\d*)?$", re.IGNORECASE)
# Compensation labels AppliTrack actually uses, confirmed present in the
# Output.asp page we already fetch — so reading salary costs no extra request.
# Observed counts on 2026-12-06: d219 {Salary 18, Salary Range 6, Hourly Rate 1},
# d21 {Salary 11, Salary Range 8, Compensation 5, Pay Rate 2}, d65 {Salary 54,
# Compensation 44, ...}.
#
# "Stipend" is deliberately NOT here. An extra-duty stipend is not a base
# salary, and showing one as the salary would be exactly the kind of
# plausible-but-wrong figure this project refuses to produce.
_SALARY_LABEL = re.compile(
    r"(?:Salary\s*Range|Annual\s*Salary|Salary|Compensation|"
    r"Rate\s*of\s*Pay|Pay\s*Rate|Pay\s*Range|Hourly\s*Rate|Wage)\s*:?",
    re.IGNORECASE,
)


# A captured compensation value must actually look like compensation. Without
# this gate the extractor happily returned "Wrestling Coach" and "Maintenance"
# as salaries — values belonging to the Position Type field — because
# BeautifulSoup's find_next() searches forward through the whole document
# rather than within the section. A principal posting briefly displayed
# "(Wrestling Coach)" as its salary, which is exactly the plausible-but-false
# figure this project refuses to emit.
_LOOKS_LIKE_PAY = re.compile(
    r"\d"                                  # any figure, or...
    r"|commensurate|negotiab|per\s+(?:the\s+)?(?:salary\s+)?schedule"
    r"|collective\s+bargaining|per\s+contract|based\s+on\s+experience"
    r"|\bDOE\b|\bDOQ\b",
    re.IGNORECASE,
)


def _salary_from_section_text(section_text: str) -> str:
    """Pull a compensation value out of one posting's own text.

    Scoped deliberately: it reads only the text of the section it is handed and
    takes what follows the label on the same line. Anything that does not pass
    `_LOOKS_LIKE_PAY` is discarded rather than guessed at.
    """
    for match in _SALARY_LABEL.finditer(section_text):
        tail = section_text[match.end():]
        # Same line only. A value on a later line belongs to a later field.
        value = tail.split("\n", 1)[0].strip(" :\t\xa0")
        if not value:
            continue
        # Stop at the next label, so "Salary: $60,000 Position Type: Admin"
        # does not swallow the following field.
        value = re.split(
            r"\s{2,}|\s(?:Position\s+Type|Location|Date\s+Posted|Closing|"
            r"Additional\s+Information|Attachment)\b",
            value, maxsplit=1,
        )[0].strip()
        if value and _LOOKS_LIKE_PAY.search(value):
            return value[:120]
    return ""


class AppliTrackScraper(BaseScraper):
    """Scraper for Frontline/AppliTrack job listing pages.

    AppliTrack embeds an iframe pointing to jobpostings/Output.asp which
    returns all current job postings as HTML. Each job appears as a table
    row with the title, JobID, and an Apply button with an onclick handler
    containing the job code.

    We fetch Output.asp?all=1 directly to get all jobs at once.
    """

    def __init__(self, district_config: dict, scraping_settings: dict):
        super().__init__(district_config, scraping_settings)
        self.applitrack_url = _URL_OVERRIDES.get(
            self.district_name, self.base_url
        )
        # AppliTrack bot detection requires browser-like headers
        self.session.headers.update({
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate, br",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            "Sec-Fetch-Dest": "iframe",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "same-origin",
            "Upgrade-Insecure-Requests": "1",
        })

    def fetch_listings(self) -> list[JobListing]:
        base = self.applitrack_url.rstrip("/") + "/"
        blocked = False
        # Set when the Output.asp fetch raises a transport/server error, so a
        # server outage can never be reported as an empty job board.
        fetch_error: str | None = None

        # ── Probe 1: Try SPA JSON API first (fast, clean data) ────────
        # Newer AppliTrack sites serve a React SPA backed by a REST API.
        # Checking this first avoids heavy HTML parsing when available.
        try:
            listings = self._try_spa_api_fallback(base)
            if listings:
                logger.info("[%s] Found %d listings via SPA API",
                            self.district_name, len(listings))
                return listings
        except ScraperBlocked:
            blocked = True
        except Exception as exc:
            logger.debug("[%s] SPA API probe failed: %s", self.district_name, exc)

        # ── Probe 2: Classic Output.asp HTML ──────────────────────────
        output_url = base + "jobpostings/Output.asp?all=1"
        html = ""

        if not blocked:
            try:
                resp = self._fetch_output_page(output_url)
                resp.encoding = resp.apparent_encoding or "utf-8"
                html = resp.text.replace("\\'", "'").replace('\\"', '"')
                # Release response object after text extraction
                resp.close()
            except ScraperBlocked:
                blocked = True
            except Exception as e:
                logger.error(f"[{self.district_name}] Failed to load Output.asp: {e}")
                # Remember that the *transport* failed, not just that the page
                # had no postings. Without this the two are indistinguishable
                # downstream and a 500 is reported as "scraped fine, found
                # nothing" — which is what happened to Sheridan School
                # District on 2026-12-05 (four 500s, reported as a quiet
                # board, run marked clean). AppliTrack serves 34 of the 50
                # districts we sweep, so this is the highest-value place in
                # the project to refuse to guess.
                fetch_error = str(e)[:200]

        has_markers = "VacanciesAreOnThisPage" in html or "applyFor" in html

        # ── Probe 3: default.aspx fallback ────────────────────────────
        if not has_markers and not blocked:
            listings = self._try_default_aspx_fallback(base)
            if listings:
                logger.info("[%s] Found %d listings via default.aspx fallback",
                            self.district_name, len(listings))
                return listings

        # ── Probe 4: Playwright fallback (bypasses bot detection) ─────
        if blocked or not has_markers:
            listings = self._try_playwright_fallback(base)
            if listings:
                logger.info("[%s] Found %d listings via Playwright fallback",
                            self.district_name, len(listings))
                return listings
            # Playwright also failed — if we were blocked, re-raise
            if blocked:
                raise ScraperBlocked(
                    f"All probes failed for {self.district_name} (blocked + Playwright failed)",
                    status_code=401,
                )
            if html:
                logger.error(
                    "[%s] Output.asp response missing expected markers (%d bytes) "
                    "and all fallbacks failed — page may have changed format",
                    self.district_name, len(html),
                )
            # A transport or server failure is NOT an empty board. Raising here
            # is what makes the digest say "this district failed" instead of
            # "this district has no openings" — the distinction the whole tool
            # depends on. Per the cross-scraper hardening contract in
            # CLAUDE.md: content-marker sniff on empty parse, raise rather
            # than return [].
            if fetch_error:
                raise ScraperBlocked(
                    f"{self.district_name}: AppliTrack fetch failed and every "
                    f"fallback failed ({fetch_error}) — refusing to report this "
                    f"as an empty board",
                    status_code=503,
                )
            if not html:
                raise ScraperBlocked(
                    f"{self.district_name}: AppliTrack returned no usable page "
                    f"body and every fallback failed — refusing to report this "
                    f"as an empty board",
                    status_code=503,
                )
            return []

        listings = self._parse_output_page(html, base)

        if not listings and ("applyFor" in html or "wrapword" in html):
            logger.warning(
                "[%s] Output.asp has job markers but parser returned 0 listings "
                "(%d bytes) — trying OLA2 category crawl",
                self.district_name, len(html),
            )
            # Fall through to OLA2 category crawl via default.aspx
            ola2_listings = self._try_default_aspx_fallback(base)
            if ola2_listings:
                return ola2_listings

        # Ground-truth check: AppliTrack pages typically display a count
        # ("X positions available", "Showing 1-50 of 100"). If the rendered
        # text says more jobs exist than we parsed, raise so anomaly catches it.
        try:
            page_text = self._parse_html(html).get_text(" ", strip=True)
            self._verify_against_displayed_total(len(listings), page_text)
        except ScraperBlocked:
            raise
        except Exception:
            pass  # text extraction failure shouldn't break the scrape

        logger.info(f"[{self.district_name}] Found {len(listings)} total listings")
        return listings

    def _try_default_aspx_fallback(self, base: str) -> list[JobListing]:
        """Try the default.aspx?all=all URL used by newer AppliTrack landing pages.

        Some AppliTrack sites show a category/location landing page at onlineapp/
        and require navigating to default.aspx?all=all to get the actual Output.asp
        content rendered.
        """
        # Strip query params from base (e.g. default.aspx?all=1 → onlineapp/)
        clean_base = base.split("?")[0]
        if clean_base.endswith(".aspx") or clean_base.endswith(".asp"):
            clean_base = clean_base.rsplit("/", 1)[0] + "/"
        base = clean_base
        fallback_url = base + "default.aspx?all=all"
        try:
            resp = self._get(fallback_url, timeout=self.timeout)
            resp.encoding = "latin-1"
            html = resp.text.replace("\\'", "'").replace('\\"', '"')
            resp.close()
        except Exception as exc:
            logger.debug("[%s] default.aspx fallback failed: %s", self.district_name, exc)
            return []

        # Check if this page has the Output.asp content embedded or linked
        if "VacanciesAreOnThisPage" in html or "applyFor" in html:
            parsed = self._parse_output_page(html, base)
            if parsed:
                return parsed
            # Parser returned 0 — may be OLA2 landing page with applyFor in JS
            # Fall through to category crawl below

        # Some versions embed an iframe to Output.asp — extract the iframe src
        iframe_match = re.search(
            r'<iframe[^>]+src=["\']([^"\']*Output\.asp[^"\']*)["\']',
            html, re.IGNORECASE,
        )
        if iframe_match:
            iframe_url = iframe_match.group(1)
            if not iframe_url.startswith("http"):
                iframe_url = base + iframe_url.lstrip("/")
            try:
                resp2 = self._get(iframe_url, timeout=self.timeout)
                resp2.encoding = "latin-1"
                html2 = resp2.text.replace("\\'", "'").replace('\\"', '"')
                resp2.close()
                if "VacanciesAreOnThisPage" in html2 or "applyFor" in html2:
                    return self._parse_output_page(html2, base)
            except Exception as exc:
                logger.debug("[%s] iframe Output.asp fallback failed: %s",
                             self.district_name, exc)

        # OLA2 category landing page — extract category params and fetch Output.asp per category
        cat_links = re.findall(
            r'href="default\.aspx\?(Category=[^"]+)"[^>]*>([^<]+)</a>',
            html,
        )
        if cat_links:
            logger.info("[%s] OLA2 landing page detected — crawling %d categories via Output.asp",
                        self.district_name, len(cat_links))
            all_listings = []
            seen_urls = set()
            for cat_param, cat_label in cat_links:
                output_url = base + "jobpostings/Output.asp?" + cat_param
                try:
                    # Use clean headers — session's iframe headers cause redirects
                    out_resp = self.session.get(output_url, timeout=self.timeout,
                        headers={**self.session.headers, "Sec-Fetch-Dest": "document", "Sec-Fetch-Site": "none"})
                    out_resp.encoding = "latin-1"
                    out_html = out_resp.text.replace("\\'", "'").replace('\\"', '"')
                    out_resp.close()
                    if "applyFor" in out_html or "wrapword" in out_html:
                        parsed = self._parse_output_page(out_html, base)
                        for job in parsed:
                            # Dedup by URL (contains AppliTrackJobId)
                            if job.url not in seen_urls:
                                seen_urls.add(job.url)
                                all_listings.append(job)
                except Exception as exc:
                    logger.debug("[%s] OLA2 category '%s' failed: %s",
                                 self.district_name, cat_label.strip(), exc)
            if all_listings:
                logger.info("[%s] OLA2 crawl found %d listings across %d categories",
                            self.district_name, len(all_listings), len(cat_links))
                return all_listings

        return []

    def _try_spa_api_fallback(self, base: str) -> list[JobListing]:
        """Try the JSON API used by AppliTrack SPA versions.

        Newer AppliTrack sites return <div id="root"></div> and load jobs via
        a REST API. Common endpoint patterns:
          /api/jobs  or  /onlineapp/api/jobs
        """
        # Try known API endpoint patterns
        api_paths = [
            base + "api/jobs",
            base.rstrip("/").rsplit("/onlineapp", 1)[0] + "/api/jobs",
        ]
        for api_url in api_paths:
            try:
                resp = self._get(api_url, timeout=self.timeout)
                data = self._safe_json(resp)
            except Exception:
                continue

            # Parse JSON job list — AppliTrack SPA returns array of job objects
            jobs = data if isinstance(data, list) else data.get("jobs", data.get("data", []))
            if not isinstance(jobs, list) or not jobs:
                continue

            listings = []
            seen_ids: set[str] = set()
            for job in jobs:
                if not isinstance(job, dict):
                    continue
                job_id = str(job.get("jobId", job.get("id", job.get("JobID", ""))))
                title = str(job.get("title", job.get("Title", job.get("jobTitle", ""))))
                if not title or not job_id or job_id in seen_ids:
                    continue
                seen_ids.add(job_id)
                location = str(job.get("location", job.get("Location", "")))
                posted = str(job.get("postedDate", job.get("datePosted", "")))
                listings.append(JobListing(
                    district=self.district_name,
                    title=title,
                    url=f"{base}default.aspx?AppliTrackJobId={job_id}",
                    location=location,
                    posted_date=posted,
                ))

            if listings:
                return listings

        return []

    def _fetch_output_page(self, output_url: str):
        """Fetch Output.asp with redirect protection and extended-timeout retry."""
        # Adaptive retry timeout: 2x the configured timeout (capped at 90s).
        # Large districts (170+ jobs, ~1.5 MB) need more than the default 30s.
        retry_timeout = min(self.timeout * 2, 90)

        # Disable redirect following — AppliTrack base pages redirect
        # through default.aspx which corrupts the Output.asp URL path.
        try:
            resp = self._get(output_url, allow_redirects=False, timeout=self.timeout)
        except Exception as first_err:
            # Retry with extended timeout for large pages (e.g. Suburban Cook 1.5MB)
            logger.warning(
                "[%s] First fetch failed (%s) — retrying with %ds timeout",
                self.district_name, first_err, retry_timeout,
            )
            try:
                resp = self._get(output_url, allow_redirects=False, timeout=retry_timeout)
            except Exception:
                raise first_err

        if resp.status_code in (301, 302, 303, 307, 308):
            redirect_url = resp.headers.get("Location", "")
            # Validate redirect stays on same host (SSRF prevention)
            orig_host = urlparse(output_url).hostname or ""
            redir_host = urlparse(redirect_url).hostname or ""
            same_host = (
                not redir_host  # relative URL
                or redir_host == orig_host
                or redir_host.endswith("." + orig_host)
                or orig_host.endswith("." + redir_host)
                or "applitrack" in redir_host
                or "generalasp" in redir_host
            )
            if not same_host:
                logger.warning(
                    "[%s] Output.asp redirected to foreign host %s — ignoring redirect",
                    self.district_name, redir_host,
                )
                resp = self._get(output_url)
            elif "Output.asp" in redirect_url or "output.asp" in redirect_url.lower():
                resp = self._get(redirect_url)
            else:
                logger.warning(
                    "[%s] Output.asp redirected to %s — fetching original URL with redirects",
                    self.district_name, redirect_url,
                )
                resp = self._get(output_url)
        return resp

    def _parse_output_page(self, html: str, base_url: str) -> list[JobListing]:
        """Parse the Output.asp HTML to extract job listings."""
        listings = []
        seen_ids = set()

        # Batch-extract locations and dates in a single pass instead of
        # per-job DOM traversals (which caused timeouts on 170+ job pages).
        locations, dates, salaries = self._batch_extract_details(html)

        # Try the title pattern first (more reliable for job titles)
        for match in _TITLE_PATTERN.finditer(html):
            raw_title = match.group(1)
            job_id = match.group(2)

            if job_id in seen_ids:
                continue
            seen_ids.add(job_id)

            title = _HTML_TAG.sub("", raw_title).strip()
            if not title:
                continue

            listings.append(JobListing(
                district=self.district_name,
                title=title,
                url=f"{base_url}default.aspx?AppliTrackJobId={job_id}",
                location=locations.get(job_id, ""),
                posted_date=dates.get(job_id, ""),
            ))

        # If title pattern didn't find anything, fall back to applyFor
        if not listings:
            for match in _APPLY_PATTERN.finditer(html):
                job_code = match.group(1)
                title = match.group(3)

                if job_code in seen_ids:
                    continue
                seen_ids.add(job_code)

                if not title:
                    continue

                listings.append(JobListing(
                    district=self.district_name,
                    title=title,
                    url=f"{base_url}default.aspx?AppliTrackJobId={job_code}",
                    location=locations.get(job_code, ""),
                    posted_date=dates.get(job_code, ""),
                ))

        return listings

    def _batch_extract_details(self, html: str) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
        """Extract all locations, dates and salaries in a single DOM pass.

        Returns (locations, dates, salaries) keyed by job ID string. Salary is
        returned as the posting's verbatim text; parsing it into numbers is
        utils.salary's job, and it deliberately refuses to guess.
        """
        locations: dict[str, str] = {}
        dates: dict[str, str] = {}
        salaries: dict[str, str] = {}

        soup = BeautifulSoup(html, "lxml")

        # Build job_id → section lookup in one pass by finding all detail
        # sections whose ID matches p{digits}_ or p{digits}
        sections: dict[str, object] = {}
        for el in soup.find_all(id=_SECTION_ID):
            match = _SECTION_ID.match(el.get("id", ""))
            if match:
                sections[match.group(1)] = el

        # Extract location and date from each section
        for job_id, section in sections.items():
            loc = self._extract_field_from_section(section, _LOC_LABEL)
            if loc:
                locations[job_id] = loc

            date = self._extract_field_from_section(section, _DATE_LABEL)
            if date:
                dates[job_id] = date

            salary = _salary_from_section_text(
                section.get_text(separator="\n", strip=True)
            )
            if salary:
                salaries[job_id] = salary

        # Regex fallback for jobs not found via DOM — single pass each
        all_job_ids = set(m.group(2) for m in _TITLE_PATTERN.finditer(html))
        if not all_job_ids:
            all_job_ids = set(m.group(1) for m in _APPLY_PATTERN.finditer(html))

        missing_loc = all_job_ids - set(locations)
        missing_date = all_job_ids - set(dates)

        if missing_loc or missing_date:
            self._regex_fallback_batch(html, missing_loc, missing_date, locations, dates)

        return locations, dates, salaries

    def _extract_field_from_section(self, section, label_pattern: re.Pattern) -> str:
        """Extract a labeled field (Location, Date or Salary) from a section."""
        label = section.find(string=label_pattern)
        if not label:
            return ""

        parent = label.parent

        # Try 1: sibling <span class="normal">
        normal_span = parent.find_next("span", class_="normal")
        if normal_span and normal_span.get_text(strip=True):
            return self._clean_text(normal_span.get_text(strip=True))

        # Try 2: next sibling text
        for sibling in parent.next_siblings:
            text = sibling.get_text(strip=True) if hasattr(sibling, "get_text") else str(sibling).strip()
            text = text.replace("\xa0", " ").strip()
            if text and text.lower() not in ("", ":", "location", "location:",
                                              "date posted", "date posted:"):
                return self._clean_text(text)

        # Try 3: parent text minus label
        full_text = parent.get_text(separator=" ", strip=True)
        cleaned = label_pattern.sub("", full_text).strip()
        if cleaned:
            return self._clean_text(cleaned)

        return ""

    def _regex_fallback_batch(
        self, html: str,
        missing_loc: set[str], missing_date: set[str],
        locations: dict[str, str], dates: dict[str, str],
    ) -> None:
        """Batch regex fallback for jobs whose sections weren't found by ID."""
        if missing_loc:
            loc_pattern = re.compile(
                r"(?:p(\d+)|JobID[:\s]*(\d+))"
                r".*?Location\s*:?\s*</?\w[^>]*>\s*(?:&nbsp;)?\s*"
                r"([^<]+)",
                re.IGNORECASE | re.DOTALL,
            )
            for m in loc_pattern.finditer(html):
                job_id = m.group(1) or m.group(2)
                if job_id not in missing_loc:
                    continue
                candidate = m.group(3).strip().replace("&amp;", "&").replace("&nbsp;", " ").strip()
                if candidate and len(candidate) > 2 and candidate.lower() not in ("location", "location:"):
                    locations[job_id] = self._clean_text(candidate)
                    missing_loc.discard(job_id)

        if missing_date:
            date_pattern = re.compile(
                r"(?:p(\d+)|JobID[:\s]*(\d+))"
                r".*?(?:Date\s*Posted|Posted\s*Date|Posting\s*Date)\s*:?\s*</?\w[^>]*>\s*(?:&nbsp;)?\s*"
                r"([^<]+)",
                re.IGNORECASE | re.DOTALL,
            )
            for m in date_pattern.finditer(html):
                job_id = m.group(1) or m.group(2)
                if job_id not in missing_date:
                    continue
                candidate = m.group(3).strip().replace("&nbsp;", " ").strip()
                if candidate and len(candidate) >= 6:
                    dates[job_id] = candidate
                    missing_date.discard(job_id)

    @staticmethod
    def _clean_text(raw: str) -> str:
        """Normalize text extracted from HTML."""
        return raw.strip().replace("&amp;", "&").replace("&nbsp;", " ").strip()

    _clean_location = _clean_text

    def _try_playwright_fallback(self, base: str) -> list[JobListing]:
        """Probe 4: Use Playwright to render Output.asp when HTTP probes are blocked.

        Some AppliTrack sites (e.g. Brighton 27J) return 401 to plain HTTP
        requests but serve content to a real browser.  This launches a headless
        Chromium page, waits for the job listing markers, and feeds the
        rendered HTML to the existing parser.
        """
        output_url = base + "jobpostings/Output.asp?all=1"
        context = None
        page = None
        try:
            context, page = self._get_new_page()
            logger.info("[%s] Playwright fallback: navigating to %s",
                        self.district_name, output_url)

            page.goto(output_url, wait_until="domcontentloaded", timeout=45000)

            # Wait for AppliTrack job markers to appear (up to 15s)
            try:
                page.wait_for_function(
                    """() => {
                        const html = document.body ? document.body.innerHTML : '';
                        return html.includes('VacanciesAreOnThisPage')
                            || html.includes('applyFor')
                            || html.includes('wrapword');
                    }""",
                    timeout=15000,
                )
            except Exception:
                # Markers didn't appear — page may still have useful content
                logger.debug("[%s] Playwright: markers not found after 15s, "
                             "proceeding with current content", self.district_name)

            html = page.content()
            # Normalize the same way as the HTTP path
            html = html.replace("\\'", "'").replace('\\"', '"')

            if "VacanciesAreOnThisPage" not in html and "applyFor" not in html:
                logger.warning("[%s] Playwright fallback: no job markers in rendered page (%d bytes)",
                               self.district_name, len(html))
                return []

            listings = self._parse_output_page(html, base)
            logger.info("[%s] Playwright fallback parsed %d listings",
                        self.district_name, len(listings))
            return listings

        except Exception as exc:
            logger.warning("[%s] Playwright fallback failed: %s",
                           self.district_name, exc)
            return []
        finally:
            # Always close page before context for proper resource cleanup
            if page:
                try:
                    page.close()
                except Exception:
                    pass
            if context:
                self._safe_close_context(context)
