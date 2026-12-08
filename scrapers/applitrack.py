"""Scraper for Frontline/AppliTrack career sites."""

from __future__ import annotations

import logging
import re

from urllib.parse import urlparse

from bs4 import BeautifulSoup

from storage.models import JobListing
from utils.salary import (
    EMPTY as NO_SALARY,
    SalaryParse,
    apply_to_listing,
    extract_salary_from_text,
)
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
# The seam between two `document.write('…')` calls. AppliTrack splits its
# output into chunks at arbitrary points, including mid-title, so the raw
# text carries the JavaScript join: Evanston/Skokie 65 reported a role as
# "Lunchroom Supervisor (SY26/27) (Multiple Positions)');\ndocument.write('".
# It is not markup, so `_HTML_TAG` cannot strip it.
# Requires the whole `');document.write('` seam, or a trailing `');` at the
# very end, so a stray `')` inside real text is never touched.
_JS_WRITE_SEAM = re.compile(
    r"'\s*\)\s*;\s*document\s*\.\s*write\s*\(\s*'|'\s*\)\s*;\s*$",
    re.IGNORECASE,
)
_LOC_LABEL = re.compile(r"Location\s*:?", re.IGNORECASE)
_DATE_LABEL = re.compile(
    r"(?:Date\s*Posted|Posted\s*Date|Posting\s*Date)\s*:?", re.IGNORECASE,
)
# One posting per `<ul class='postingsList' id='p{JobID}_'>`. See
# `_batch_extract_details` for why that element is the unit of scoping.
_SECTION_ID = re.compile(r"^p(\d+)(?:[_\-]\d*)?$", re.IGNORECASE)
# Server-side district identity, when the board prints one. Consortium
# boards always do; single-district boards usually do not.
_DISTRICT_HEADER = re.compile(
    r"<div[^>]*class=['\"]?AppliTrackDistrictHeader['\"]?[^>]*>([^<]{1,120})",
    re.IGNORECASE,
)

# A registry URL that is already a posting list rather than a board base.
#
# Regional consortium boards are the norm in Illinois: many districts post
# only through one shared AppliTrack instance, which offers a per-district
# filtered view. Bannockburn SD 106's own employment link, for example, is
#
#   .../lake/OnlineApp/JobPostings/view.asp?embed=1&applitrackclient=1227
#
# Treating that as a base derived `…/view.asp/jobpostings/Output.asp?all=1`,
# which 404'd into the UNFILTERED Lake County board — 603 postings belonging
# to dozens of districts. The truncation guard correctly refused to ingest
# them under one district's name.
_LISTING_URL = re.compile(
    r"/jobpostings/|/(?:view|output)\.aspx?\b|[?&]applitrackclient=",
    re.IGNORECASE,
)


def _is_listing_url(url: str) -> bool:
    """True if `url` already points at a posting list.

    False for a plain board base like `https://www.applitrack.com/d219/
    onlineapp/`, which is how the other 47 AppliTrack districts are
    configured and which must keep its existing derive-the-path behaviour.
    """
    return bool(_LISTING_URL.search(url or ""))


def _job_link_base(listing_url: str) -> str:
    """The `onlineapp/` base that per-posting `default.aspx` links hang off.

    Derived by trimming the listing URL at its `jobpostings/` segment, so
    the consortium's own host and client path are preserved.
    """
    path = (listing_url or "").split("?", 1)[0]
    match = re.search(r"^(.*?/)jobpostings/", path, re.IGNORECASE)
    if match:
        return match.group(1)
    return path.rsplit("/", 1)[0] + "/" if "/" in path else path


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


def _salary_from_section(section_html: str) -> SalaryParse:
    """Parse one posting's own compensation statement.

    `section_html` must be the markup of a single posting block and nothing
    else. That scoping is the entire safety argument: AppliTrack states pay
    as prose inside the job description, not as a labelled field, so any
    extractor that walks *forward* from a label escapes the posting. An
    earlier attempt used `find_next("span", class_="normal")`, which
    searches the whole document, and a principal posting was shown a salary
    of "(Wrestling Coach)" — the Position Type of a later job.

    The parsing itself is `utils.salary`'s job, not this scraper's. That
    module already reads the shapes AppliTrack produces (label and value in
    different `<strong>` spans, "Annualized Salary Range- …$52,547 -
    $70,482", stipend and part-time disqualifiers, bounds checks), and it is
    the single parser for every ATS. Re-implementing a narrower version here
    is what produced the "same line only" rule that silently missed every
    posting whose figure sat on the line after its label.
    """
    parsed = extract_salary_from_text(section_html)
    if not parsed:
        return NO_SALARY
    # Belt-and-braces: a parse with numbers is already currency-anchored and
    # bounds-checked upstream, but a prose-only parse is free text and this
    # is the last gate before the user reads it. `_LOOKS_LIKE_PAY` is what
    # rejects "Wrestling Coach", "Maintenance" and "Certified School Nurse".
    if not parsed.has_number and not _LOOKS_LIKE_PAY.search(parsed.raw):
        logger.debug("Discarded non-pay salary prose: %r", parsed.raw[:80])
        return NO_SALARY
    return parsed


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
        # A consortium board's per-district view is handed to us as a full
        # listing URL, not a base, and must be fetched verbatim.
        if _is_listing_url(self.applitrack_url):
            return self._fetch_prefiltered_listing(self.applitrack_url)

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

    def _fetch_prefiltered_listing(self, listing_url: str) -> list[JobListing]:
        """Fetch a registry URL that is already a per-district posting list.

        Deliberately has NO fallback to `Output.asp?all=1`. On a consortium
        board that URL returns the whole consortium — 603 postings across
        dozens of districts for Lake County — and ingesting it under one
        district's name is exactly the mis-attribution that once credited a
        private school's posting to a district that does not exist. If the
        filtered view fails we raise, so the digest says "this district
        failed" rather than inventing a board.
        """
        try:
            resp = self._get(listing_url, timeout=self.timeout)
            resp.encoding = resp.apparent_encoding or "utf-8"
            # Same unescaping as the Output.asp path: the body is JavaScript
            # that writes the board through document.write('…'), so without
            # this every id attribute parses as \'p7013_\' and nothing matches.
            html = resp.text.replace("\\'", "'").replace('\\"', '"')
            resp.close()
        except ScraperBlocked:
            raise
        except Exception as exc:
            raise ScraperBlocked(
                f"{self.district_name}: pre-filtered AppliTrack listing "
                f"{listing_url} failed ({str(exc)[:160]}) — refusing to fall "
                f"back to the unfiltered consortium board",
                status_code=503,
            ) from exc

        self._log_district_header(html)

        if "VacanciesAreOnThisPage" not in html and "applyFor" not in html:
            raise ScraperBlocked(
                f"{self.district_name}: pre-filtered AppliTrack listing "
                f"returned no job markers ({len(html)} bytes) — refusing to "
                f"report this as an empty board",
                status_code=503,
            )

        listings = self._parse_output_page(html, _job_link_base(listing_url))

        try:
            page_text = self._parse_html(html).get_text(" ", strip=True)
            self._verify_against_displayed_total(len(listings), page_text)
        except ScraperBlocked:
            raise
        except Exception:
            pass

        logger.info("[%s] Found %d listings via pre-filtered consortium view",
                    self.district_name, len(listings))
        return listings

    def _log_district_header(self, html: str) -> None:
        """Log the board's own district name, and warn when it disagrees.

        A probe once got a 200 from `applitrack.com/d73` and assumed it was
        Hawthorn CCSD 73; the board was actually East Prairie SD 73 in
        Skokie, and the district sat in the registry under the wrong name
        for a day. The server-side header is the cheapest available guard
        against that whole class of error, so it is always logged.
        """
        match = _DISTRICT_HEADER.search(html or "")
        if not match:
            return
        header = self._clean_text(match.group(1))
        if not header:
            return
        # Compare on distinctive words only: "SD"/"School District"/"CCSD"
        # and the district number are shared by half of Illinois.
        def _words(text: str) -> set[str]:
            stop = {"school", "district", "community", "consolidated",
                    "township", "public", "schools", "sd", "ccsd", "chsd",
                    "thsd", "esd", "usd", "unit", "the", "of", "high"}
            return {
                w for w in re.findall(r"[a-z0-9]+", text.lower())
                if w not in stop and not w.isdigit()
            }

        ours, theirs = _words(self.district_name), _words(header)
        if ours and theirs and not (ours & theirs):
            logger.warning(
                "[%s] AppliTrack board identifies itself as %r — registry "
                "name and board name share no distinctive word, so this URL "
                "may belong to a different district",
                self.district_name, header,
            )
        else:
            logger.info("[%s] AppliTrack board header: %r",
                        self.district_name, header)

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
                    self._note_skip("non-object row", job)
                    continue
                job_id = str(job.get("jobId", job.get("id", job.get("JobID", ""))))
                title = str(job.get("title", job.get("Title", job.get("jobTitle", ""))))
                if job_id and job_id in seen_ids:
                    self._note_skip("duplicate job id")
                    continue
                if not title or not job_id:
                    self._note_skip("row missing title or id", job)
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
                self._note_skip("duplicate job id")
                continue
            seen_ids.add(job_id)

            title = self._clean_text(_HTML_TAG.sub("", raw_title))
            if not title:
                self._note_skip("empty title", f"JobID {job_id}: {raw_title}")
                continue

            listing = JobListing(
                district=self.district_name,
                title=title,
                url=f"{base_url}default.aspx?AppliTrackJobId={job_id}",
                location=locations.get(job_id, ""),
                posted_date=dates.get(job_id, ""),
            )
            # Keyed on the same JobID the title pattern just captured, so a
            # salary can only ever reach the posting it was read from.
            apply_to_listing(listing, salaries.get(job_id))
            listings.append(listing)

        # If title pattern didn't find anything, fall back to applyFor
        if not listings:
            for match in _APPLY_PATTERN.finditer(html):
                job_code = match.group(1)
                title = match.group(3)

                if job_code in seen_ids:
                    self._note_skip("duplicate job id")
                    continue
                seen_ids.add(job_code)

                if not title:
                    self._note_skip("empty title", f"job code {job_code}")
                    continue

                listing = JobListing(
                    district=self.district_name,
                    title=title,
                    url=f"{base_url}default.aspx?AppliTrackJobId={job_code}",
                    location=locations.get(job_code, ""),
                    posted_date=dates.get(job_code, ""),
                )
                apply_to_listing(listing, salaries.get(job_code))
                listings.append(listing)

        return listings

    def _batch_extract_details(
        self, html: str,
    ) -> tuple[dict[str, str], dict[str, str], dict[str, SalaryParse]]:
        """Extract all locations, dates and salaries in a single DOM pass.

        Returns (locations, dates, salaries) keyed by job ID string.

        How Output.asp delimits one posting from the next
        ------------------------------------------------
        The response is not an HTML document. It is raw JavaScript, meant to
        be loaded as `<script src="Output.asp">`, which emits the board
        through a series of `document.write('…')` calls. Inside those string
        literals every quote is backslash-escaped, so the `\\'` → `'`
        normalization the caller applies is not cosmetic: without it every
        `id` attribute parses as `\\'p2863_\\'` and NOTHING here matches.
        That is the whole reason this extractor once looked broken.

        Once normalized, each posting is one self-contained element:

            <p  class='noprint' id='p{JobID}_h'>   header ("Openings as of …")
            <ul class='postingsList' id='p{JobID}_'>
                <table class='title'>… JobID: {JobID} …</table>
                <li>Position Type:</li> <li>Date Posted:</li> <li>Location:</li>
                <span id='DescriptionText{JobID}_'>  full job description
            </ul>

        So `p{JobID}_` is the per-posting container and the JobID in its id
        is the same JobID `_TITLE_PATTERN` and `_APPLY_PATTERN` capture —
        that is the join key. Verified on the live boards for Wheeling 21
        (20 postings), Niles 219 (33) and Evanston/Skokie 65 (64): every
        section's text begins with its own title and ends with its own
        "Email To A Friend / Print Version", with no bleed into the next.

        `DescriptionText{JobID}_` is a tempting narrower anchor, but Niles
        219 emits it for only 9 of 33 postings, so the `<ul>` is the
        reliable unit — and it is a strict superset of the description.
        """
        locations: dict[str, str] = {}
        dates: dict[str, str] = {}
        salaries: dict[str, SalaryParse] = {}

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

            # Salary is read from this section's own markup only. Passing
            # markup rather than text is deliberate: utils.salary strips the
            # tags itself and the tag boundaries are what keep a label and
            # its value adjacent when AppliTrack splits them across spans.
            salary = _salary_from_section(section.decode())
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
        """Normalize text extracted from HTML.

        Also removes the `');document.write('` seam, which is JavaScript
        rather than markup and so survives tag stripping. AppliTrack chunks
        its output at arbitrary points and the split lands mid-field often
        enough to reach the report: two Evanston/Skokie 65 titles carried it
        on 2026-12-06.
        """
        text = _JS_WRITE_SEAM.sub(" ", raw)
        text = text.replace("&amp;", "&").replace("&nbsp;", " ")
        return " ".join(text.split())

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
