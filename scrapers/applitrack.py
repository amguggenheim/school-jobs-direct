"""Scraper for Frontline/AppliTrack career sites."""

from __future__ import annotations

import logging
import re

from bs4 import BeautifulSoup

from storage.models import JobListing
from .base import BaseScraper, ScraperBlocked

logger = logging.getLogger(__name__)

# Only districts whose AppliTrack URL differs from district_registry.yaml.
_URL_OVERRIDES = {
    "Maine Township HSD 207": "https://www.generalasp.com/D207/onlineapp/",
}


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
        output_url = base + "jobpostings/Output.asp?all=1"

        try:
            # Disable redirect following — AppliTrack base pages redirect
            # through default.aspx which corrupts the Output.asp URL path.
            resp = self._get(output_url, allow_redirects=False)
            if resp.status_code in (301, 302, 303, 307, 308):
                # Follow redirect manually only if the target still points
                # to Output.asp (not default.aspx or some other page).
                redirect_url = resp.headers.get("Location", "")
                if "Output.asp" in redirect_url or "output.asp" in redirect_url.lower():
                    resp = self._get(redirect_url)
                else:
                    logger.warning(
                        "[%s] Output.asp redirected to %s — fetching original URL with redirects",
                        self.district_name, redirect_url,
                    )
                    resp = self._get(output_url)
            # Handle non-UTF-8 encoding (AppliTrack uses Latin-1)
            resp.encoding = "latin-1"
            # Output.asp wraps HTML in JS with escaped quotes - unescape them
            html = resp.text.replace("\\'", "'").replace('\\"', '"')
        except ScraperBlocked:
            raise  # Let 403/429 propagate as errors, not silent 0-job returns
        except Exception as e:
            logger.error(f"[{self.district_name}] Failed to load Output.asp: {e}")
            return []

        # Sanity check: if we got a response but it looks empty or like an
        # error page, log it clearly instead of silently returning 0.
        if "VacanciesAreOnThisPage" not in html and "applyFor" not in html:
            logger.error(
                "[%s] Output.asp response missing expected markers (%d bytes) — "
                "page may have changed format or returned an error",
                self.district_name, len(html),
            )
            return []

        listings = self._parse_output_page(html, base)

        # Warn if page had content but parsing found nothing
        if not listings and ("applyFor" in html or "wrapword" in html):
            logger.warning(
                "[%s] Output.asp has job markers but parser returned 0 listings "
                "(%d bytes) — HTML format may have changed",
                self.district_name, len(html),
            )

        logger.info(f"[{self.district_name}] Found {len(listings)} total listings")
        return listings

    def _parse_output_page(self, html: str, base_url: str) -> list[JobListing]:
        """Parse the Output.asp HTML to extract job listings.

        Each job has a table row like:
        <table class='title'>
          <tr>
            <td>Job Title Here</td>
            <td>JobID: 12345 <input onclick="applyFor('12345','Category','Title')"/></td>
          </tr>
        </table>

        Followed by detail divs with location, dates, etc.
        """
        listings = []
        seen_ids = set()

        # Extract jobs using the applyFor pattern
        # applyFor('jobcode', 'category', 'specialty')
        apply_pattern = re.compile(
            r"applyFor\('(\d+)','([^']*?)','([^']*?)'\)"
        )

        # Also extract job titles from the table cells before the JobID
        # Pattern: <td ...>Job Title</td><td ...>JobID: 12345
        title_pattern = re.compile(
            r"<td[^>]*id='wrapword'[^>]*>(.*?)</td>.*?"
            r"JobID:\s*(\d+)",
            re.DOTALL,
        )

        # Try the title pattern first (more reliable for job titles)
        for match in title_pattern.finditer(html):
            raw_title = match.group(1)
            job_id = match.group(2)

            if job_id in seen_ids:
                continue
            seen_ids.add(job_id)

            # Clean HTML tags from title
            title = re.sub(r"<[^>]+>", "", raw_title).strip()
            if not title:
                continue

            job_url = f"{base_url}default.aspx?AppliTrackJobId={job_id}"

            # Try to extract location and date from the detail section
            location = self._extract_location(html, job_id)
            posted_date = self._extract_date(html, job_id)

            listings.append(JobListing(
                district=self.district_name,
                title=title,
                url=job_url,
                location=location,
                posted_date=posted_date,
            ))

        # If title pattern didn't find anything, fall back to applyFor
        if not listings:
            for match in apply_pattern.finditer(html):
                job_code = match.group(1)
                title = match.group(3)

                if job_code in seen_ids:
                    continue
                seen_ids.add(job_code)

                if not title:
                    continue

                job_url = f"{base_url}default.aspx?AppliTrackJobId={job_code}"
                location = self._extract_location(html, job_code)
                posted_date = self._extract_date(html, job_code)

                listings.append(JobListing(
                    district=self.district_name,
                    title=title,
                    url=job_url,
                    location=location,
                    posted_date=posted_date,
                ))

        return listings

    def _extract_location(self, html: str, job_id: str) -> str:
        """Extract location info for a specific job using BeautifulSoup.

        Tries multiple strategies in order:
        1. Structured: find detail section by ID, then Location label
        2. Broader: search any element near the job for Location text
        3. Regex fallback: scan raw HTML around the job ID for location patterns
        """
        # Lazily parse the HTML once and cache on the instance
        if not hasattr(self, "_soup"):
            self._soup = BeautifulSoup(html, "lxml")

        soup = self._soup

        # Strategy 1: Find the detail section for this job — try multiple ID patterns
        section = (
            soup.find(id=f"p{job_id}_")
            or soup.find(id=f"p{job_id}")
            or soup.find(id=re.compile(rf"^p{job_id}[_\-]", re.IGNORECASE))
        )

        if section:
            loc = self._extract_location_from_section(section, job_id)
            if loc:
                return loc

        # Strategy 2: Search all postingsList/detail sections for one containing this job ID
        for candidate in soup.find_all(class_=re.compile(r"postingsList|postingDetail|posting", re.IGNORECASE)):
            text = candidate.get_text()
            if job_id in text:
                loc = self._extract_location_from_section(candidate, job_id)
                if loc:
                    return loc

        # Strategy 3: Regex fallback — scan raw HTML near the job ID
        loc = self._extract_location_regex(html, job_id)
        if loc:
            return loc

        logger.warning("[%s] No location found for job %s", self.district_name, job_id)
        return ""

    def _extract_location_from_section(self, section, job_id: str) -> str:
        """Try to extract location from a BeautifulSoup section element."""
        # Find element containing "Location" text (span.label, b, td, etc.)
        loc_label = section.find(
            string=re.compile(r"Location\s*:?", re.IGNORECASE)
        )
        if not loc_label:
            return ""

        parent = loc_label.parent

        # Try 1: sibling <span class="normal"> holds the value
        normal_span = parent.find_next("span", class_="normal")
        if normal_span and normal_span.get_text(strip=True):
            return self._clean_location(normal_span.get_text(strip=True))

        # Try 2: next sibling text or element after the label's parent
        for sibling in parent.next_siblings:
            text = sibling.get_text(strip=True) if hasattr(sibling, "get_text") else str(sibling).strip()
            text = text.replace("\xa0", " ").strip()
            if text and text.lower() not in ("", ":", "location", "location:"):
                return self._clean_location(text)

        # Try 3: the parent element's full text minus the label
        full_text = parent.get_text(separator=" ", strip=True)
        cleaned = re.sub(r"Location\s*:?\s*", "", full_text, flags=re.IGNORECASE).strip()
        if cleaned:
            return self._clean_location(cleaned)

        return ""

    def _extract_location_regex(self, html: str, job_id: str) -> str:
        """Last-resort regex scan of raw HTML near a job ID for location text."""
        # Find the chunk of HTML around this job's detail section
        pattern = re.compile(
            rf"(?:p{job_id}|JobID[:\s]*{job_id})"
            r".*?Location\s*:?\s*</?\w[^>]*>\s*(?:&nbsp;)?\s*"
            r"([^<]+)",
            re.IGNORECASE | re.DOTALL,
        )
        match = pattern.search(html)
        if match:
            candidate = match.group(1).strip()
            candidate = candidate.replace("&amp;", "&").replace("&nbsp;", " ").strip()
            if candidate and len(candidate) > 2 and candidate.lower() not in ("location", "location:"):
                return self._clean_location(candidate)
        return ""

    def _extract_date(self, html: str, job_id: str) -> str:
        """Extract posted date for a specific job from the detail section.

        Looks for labels like 'Date Posted', 'Posted Date', 'Date' near the job.
        """
        if not hasattr(self, "_soup"):
            self._soup = BeautifulSoup(html, "lxml")

        soup = self._soup

        # Find the detail section for this job
        section = (
            soup.find(id=f"p{job_id}_")
            or soup.find(id=f"p{job_id}")
            or soup.find(id=re.compile(rf"^p{job_id}[_\-]", re.IGNORECASE))
        )

        if section:
            date = self._extract_date_from_section(section)
            if date:
                return date

        # Search posting sections containing this job ID
        for candidate in soup.find_all(class_=re.compile(r"postingsList|postingDetail|posting", re.IGNORECASE)):
            text = candidate.get_text()
            if job_id in text:
                date = self._extract_date_from_section(candidate)
                if date:
                    return date

        # Regex fallback
        pattern = re.compile(
            rf"(?:p{job_id}|JobID[:\s]*{job_id})"
            r".*?(?:Date\s*Posted|Posted\s*Date|Posting\s*Date)\s*:?\s*</?\w[^>]*>\s*(?:&nbsp;)?\s*"
            r"([^<]+)",
            re.IGNORECASE | re.DOTALL,
        )
        match = pattern.search(html)
        if match:
            candidate = match.group(1).strip().replace("&nbsp;", " ").strip()
            if candidate and len(candidate) >= 6:
                return candidate

        return ""

    def _extract_date_from_section(self, section) -> str:
        """Try to extract a date from a BeautifulSoup section element."""
        date_label = section.find(
            string=re.compile(r"(?:Date\s*Posted|Posted\s*Date|Posting\s*Date)\s*:?", re.IGNORECASE)
        )
        if not date_label:
            return ""

        parent = date_label.parent

        # Try sibling <span class="normal">
        normal_span = parent.find_next("span", class_="normal")
        if normal_span and normal_span.get_text(strip=True):
            return normal_span.get_text(strip=True)

        # Try next sibling text
        for sibling in parent.next_siblings:
            text = sibling.get_text(strip=True) if hasattr(sibling, "get_text") else str(sibling).strip()
            text = text.replace("\xa0", " ").strip()
            if text and len(text) >= 6 and text.lower() not in ("", ":", "date posted", "date posted:"):
                return text

        # Parent text minus label
        full_text = parent.get_text(separator=" ", strip=True)
        cleaned = re.sub(r"(?:Date\s*Posted|Posted\s*Date|Posting\s*Date)\s*:?\s*", "", full_text, flags=re.IGNORECASE).strip()
        if cleaned and len(cleaned) >= 6:
            return cleaned

        return ""

    @staticmethod
    def _clean_location(raw: str) -> str:
        """Normalize a raw location string extracted from HTML."""
        loc = raw.strip()
        loc = loc.replace("&amp;", "&").replace("&nbsp;", " ").strip()
        return loc
