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
from .base import BaseScraper, ScraperBlocked

logger = logging.getLogger(__name__)

# Markers that prove the RedRover RSC page rendered successfully.
# If we see any of these but parse 0 listings, the page shape has changed
# (or the site is A/B-testing a new layout) — raise ScraperBlocked so
# anomaly detection surfaces it instead of a silent zero.
_RSC_CONTENT_MARKERS = (
    "SimpleJobPosting",
    "self.__next_f.push",
)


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
        rsc_rendered_empty = False
        try:
            listings, rsc_rendered_empty = self._extract_from_rsc_http_probe()
            if listings:
                return listings
            logger.warning(f"[{self.district_name}] RSC extraction returned 0")
        except ScraperBlocked:
            # Propagate so the orchestrator distinguishes "site blocked us"
            # from "silent zero" (the 3-run circuit breaker logic).
            raise
        except Exception as e:
            logger.error(f"[{self.district_name}] RSC extraction failed: {e}")

        # Fallback: Playwright for legacy layouts that need JS rendering
        try:
            dom_listings = self._extract_with_playwright()
        except ScraperBlocked:
            raise
        except Exception as e:
            logger.error(f"[{self.district_name}] Playwright fallback failed: {e}")
            dom_listings = []

        # Silent-zero guard: the RSC page clearly rendered (markers present)
        # but both paths parsed zero. That means the site shape changed —
        # raise so the anomaly pipeline catches it, don't return a quiet [].
        if not dom_listings and rsc_rendered_empty:
            raise ScraperBlocked(
                f"RedRover RSC rendered but parsed 0 listings for {self.district_name}",
                status_code=503,
            )
        return dom_listings

    # ------------------------------------------------------------------
    # Primary: HTTP + RSC parsing
    # ------------------------------------------------------------------

    def _extract_from_rsc_http(self) -> list[JobListing]:
        """Fetch page with requests and parse SimpleJobPosting from RSC data."""
        listings, _ = self._extract_from_rsc_http_probe()
        return listings

    def _extract_from_rsc_http_probe(self) -> tuple[list[JobListing], bool]:
        """Same as _extract_from_rsc_http but also reports whether the page
        contained RSC content markers. Used by fetch_listings to distinguish
        "site didn't respond" from "site rendered but parser extracted 0"."""
        resp = self._get(self.base_url)
        html = resp.text
        logger.info(
            f"[{self.district_name}] Fetched {len(html)} bytes from {self.base_url}"
        )
        listings = self._parse_rsc(html)
        rendered_empty = (
            not listings
            and any(marker in html for marker in _RSC_CONTENT_MARKERS)
        )
        return listings, rendered_empty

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
        # RSC refs are emitted as: "<key>:{\"__typename\":\"SimpleLocation\"...}"
        # In the raw bytes, refs follow a JSON-escaped newline ``\n`` or an
        # opening quote: ``"16:{\"...`` or ``}\n21:{\"...``. Key is base36
        # (digits + a-z). We must NOT include the ``n`` of the ``\n`` escape
        # in the captured key (otherwise `$21` becomes `$n21` and lookups fail).
        loc_refs: dict[str, str] = {}
        for m in re.finditer(
            r'(?:^|\\n|[^0-9a-zA-Z\\])([0-9a-z]+):\{\\\"__typename\\\":\\\"SimpleLocation\\\",'
            r'\\\"id\\\":\\\"(\d+)\\\",\\\"name\\\":\\\"(.*?)\\\"',
            joined,
        ):
            loc_refs[f"${m.group(1)}"] = m.group(3)

        # Extract each SimpleJobPosting with name + location
        seen = set()
        listings = []

        # Slice the stream into one block per posting, THEN pull fields out of
        # each block individually. Matching `id` and `name` as adjacent fields
        # in one rigid pattern broke on 2026-12-04 when RedRover inserted
        # `externalId` between them ("id":"219778","externalId":"RR-219778",
        # "name":"..."), silently dropping every posting. Per-field search
        # survives that class of change.
        #
        # The typename must be anchored with its leading `{` so the nested
        # `SimpleJobPostingCategory` objects in the org's category list don't
        # masquerade as postings.
        for m in re.finditer(
            r'\\\"__typename\\\":\\\"SimpleJobPosting\\\",'
            r'(.*?)(?=\\\"__typename\\\":\\\"SimpleJobPosting\\\",|$)',
            joined,
            re.DOTALL,
        ):
            block = m.group(1)

            # First `id` / `name` in the block belong to the posting itself;
            # the nested category object's own id/name come later.
            id_match = re.search(r'\\\"id\\\":\\\"(\d+)\\\"', block)
            name_match = re.search(r'\\\"name\\\":\\\"((?:[^\\]|\\.)*?)\\\"', block)
            if not (id_match and name_match):
                self._note_skip("posting block without id or name", block[:160])
                continue
            job_id = id_match.group(1)
            title = name_match.group(1).strip()

            # Dedupe on posting id, not title: a district legitimately posts
            # several openings with identical titles ("Paraeducator") and
            # title-keyed dedup silently collapsed them into one.
            dedup_key = job_id or title
            if title and dedup_key in seen:
                self._note_skip("duplicate job id")
                continue
            if not title:
                self._note_skip("empty title", f"id {job_id}")
                continue
            seen.add(dedup_key)

            # Build per-job URL from the posting ID
            job_url = self.base_url.rstrip("/") + "/opening/" + job_id

            # Resolve location: try each format explicitly, most-specific first.
            # This is more robust than a single regex with a brittle terminator.
            rest = block
            location = self._extract_location(rest, loc_refs)
            pay_low, pay_high, pay_period = self._extract_pay(rest)
            posted_date = ""

            # Extract posted date. RedRover's live field names (verified
            # 2026-12-04) are activePublicOnDateUtc / activeInternalOnDateUtc —
            # the older postedDate/createdAt/publishedAt names are kept for
            # back-compat with mid-era payloads. Public date wins: that is
            # when an external applicant could actually first see the posting.
            for date_field in (
                "activePublicOnDateUtc",
                "activeInternalOnDateUtc",
                "postedDate",
                "createdAt",
                "publishedAt",
            ):
                date_match = re.search(
                    r'\\\"' + date_field + r'\\\":\\\"([\d\-T:.Z]+?)\\\"', rest
                )
                if date_match:
                    posted_date = date_match.group(1)[:10]  # YYYY-MM-DD
                    break

            # Decode unicode escapes safely (e.g. \u0026 -> &)
            if "\\u" in title:
                import json as _json
                try:
                    title = _json.loads(f'"{title}"')
                except (ValueError, _json.JSONDecodeError):
                    pass

            # A "@@IDX:n" placeholder is resolved after the loop, once every
            # posting's own location is known, so do not fall back yet.
            if not location and "city_state" in self.config:
                location = self.config["city_state"]

            listings.append(JobListing(
                district=self.district_name,
                title=title,
                url=job_url,
                location=location,
                salary_min=pay_low,
                salary_max=pay_high,
                salary_period=pay_period,
                posted_date=posted_date,
            ))

        # Resolve path-style location refs. RedRover points a repeated
        # location at an earlier posting's rather than repeating the object,
        # so this can only be done once every posting has been seen.
        resolved = 0
        for listing in listings:
            if not str(listing.location).startswith("@@IDX:"):
                continue
            try:
                index = int(str(listing.location).split(":", 1)[1])
                target = listings[index].location
            except (ValueError, IndexError):
                target = ""
            if target and not str(target).startswith("@@IDX:"):
                listing.location = target
                resolved += 1
            else:
                listing.location = self.config.get("city_state", "")
        if resolved:
            logger.info(
                "[%s] resolved %d location reference(s) to their school name",
                self.district_name, resolved,
            )

        logger.info(
            f"[{self.district_name}] RSC extraction found {len(listings)} postings"
        )
        # Ground-truth check: RSC payloads often include the "53 jobs" header
        # text inline. Compare to parsed count.
        try:
            self._verify_against_displayed_total(len(listings), html)
        except ScraperBlocked:
            raise
        except Exception:
            pass
        return listings

    # RedRover states the unit separately from the figures, so a number is
    # meaningless without it. Decoded against 82 live postings across five
    # districts on 2026-12-06:
    #
    #   SALARIED  20   annual        $51,175 - $87,461   School Nurse
    #   HOURLY    20   per hour      $15 - $15           Student Worker
    #   DAILY      8   per day       $150 - $221.77      Long-term Substitute
    #   STIPEND   18   extra duty    $9,000 - $11,875    Assistant Girls Soccer Coach
    #   UNKNOWN   16   always null
    #
    # STIPEND is refused: "$9,000" beside a job title reads as a salary, and an
    # extra-duty stipend is not one. UNKNOWN is refused because it carries no
    # figures anyway. The rest map cleanly onto JobListing's period field.
    _PAY_PERIODS = {"SALARIED": "year", "HOURLY": "hour", "DAILY": "day"}

    @staticmethod
    def _extract_pay(rest: str):
        """Return (min, max, period) for a posting block, or (None, None, "").

        Refuses anything whose unit is not a recognised wage period, so a
        stipend never reaches the report as a salary.
        """
        type_m = re.search(r'\\"payTypeId\\":\\"([A-Z_]+)\\"', rest)
        if not type_m:
            return None, None, ""
        period = RedRoverScraper._PAY_PERIODS.get(type_m.group(1))
        if not period:
            return None, None, ""

        def _num(field):
            m = re.search(rf'\\"{field}\\":([0-9]+(?:\.[0-9]+)?)', rest)
            if not m:
                return None
            try:
                value = float(m.group(1))
            except ValueError:
                return None
            return value if value > 0 else None

        low, high = _num("minPay"), _num("maxPay")
        if low is None and high is None:
            return None, None, ""
        return low, high, period

    @staticmethod
    def _extract_location(rest: str, loc_refs: dict[str, str]) -> str:
        """Extract the ``location`` value from a job block, in any of three forms.

        RSC serializes a posting's location as one of:
          1. ``"location":"$XX"``     — reference to a SimpleLocation defined elsewhere
          2. ``"location":null``     — no assigned location
          3. ``"location":{...SimpleLocation...}`` — inline object

        The first match wins. Returns ``""`` when nothing extractable is found.
        """
        # 1a. Path-style ref: "location":"$8:props:jobPostings:3:location".
        # RedRover deduplicates repeated locations by pointing at an earlier
        # posting's location rather than repeating the object. The old pattern
        # below only matched a bare "$8" key, so every path ref failed its
        # lookup and the posting fell back to the district's city — losing the
        # school name on 31 of Glenbrook's 39 postings.
        path_m = re.search(
            r'\\\"location\\\":\\\"\$[0-9a-z]+:props:jobPostings:(\d+):location\\\"', rest
        )
        if path_m:
            return f"@@IDX:{path_m.group(1)}"

        # 1b. Simple $ref form
        ref_m = re.search(r'\\\"location\\\":\\\"(\$[0-9a-z]+)\\\"', rest)
        if ref_m:
            return loc_refs.get(ref_m.group(1), "")
        # 2. null
        if re.search(r'\\\"location\\\":null', rest):
            return ""
        # 3. Inline SimpleLocation — capture the name inside the object.
        inline_m = re.search(
            r'\\\"location\\\":\{[^}]{0,400}?\\\"__typename\\\":\\\"SimpleLocation\\\"'
            r'[^}]{0,400}?\\\"name\\\":\\\"((?:[^\\]|\\.)*?)\\\"',
            rest,
        )
        if inline_m:
            return inline_m.group(1)
        return ""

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
        page = None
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
                    self._note_skip("non-object row", job)
                    continue
                title = str(job.get("title", "") or "").strip()
                url = job.get("url", "") or self.base_url
                key = url if url != self.base_url else title
                if title and key in seen:
                    self._note_skip("duplicate job id")
                    continue
                if not title:
                    self._note_skip("empty title", url)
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
            # Ground-truth check: RedRover headers typically read "53 jobs"
            # or similar. Cross-check against rendered page text.
            try:
                page_text = page.inner_text("body")
                self._verify_against_displayed_total(len(listings), page_text)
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
