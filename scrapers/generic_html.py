"""Fallback scraper for simple HTML career pages."""

from __future__ import annotations

import logging
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from storage.models import JobListing
from .base import BaseScraper, ScraperBlocked

logger = logging.getLogger(__name__)


class GenericHTMLScraper(BaseScraper):
    """Fallback scraper that looks for job-related links on any HTML page.

    This is a best-effort scraper for sites without a known ATS platform.
    It fetches the career page and extracts links that look like job postings.
    """

    # Words that suggest a link is a job posting (not navigation, etc.)
    JOB_LINK_INDICATORS = [
        "apply", "position", "opening", "posting", "job",
        "career", "employment", "vacancy", "opportunity",
    ]

    # Words that suggest a link is NOT a job posting
    NAV_LINK_INDICATORS = [
        "login", "sign in", "register", "contact", "about",
        "home", "faq", "help", "privacy", "terms", "facebook",
        "twitter", "instagram", "linkedin", "youtube",
    ]

    # Phrases that indicate the page intends to list openings. If any of
    # these appear in the rendered text but we extract zero candidate
    # links, the page shape has almost certainly changed — surface as
    # blocked instead of a silent zero.
    _EMPLOYMENT_MARKERS = (
        "current openings",
        "current job openings",
        "open positions",
        "apply now",
        "employment opportunities",
        "job opportunities",
        "we are hiring",
        "join our team",
        "available positions",
    )

    def fetch_listings(self) -> list[JobListing]:
        try:
            resp = self._get(self.base_url)
        except ScraperBlocked:
            # 403/429 — surface as blocked, don't pretend we found 0 jobs.
            raise
        except Exception as e:
            logger.error(f"[{self.district_name}] Failed to fetch career page: {e}")
            return []

        return self._parse_page(resp.text, resp.url)

    def _parse_page(self, html: str, page_url: str) -> list[JobListing]:
        soup = BeautifulSoup(html, "lxml")
        listings = []
        seen_urls = set()

        # Parse body text early for employment-marker check to avoid second pass
        body_text = soup.get_text(" ", strip=True).lower()
        has_employment_markers = any(
            marker in body_text for marker in self._EMPLOYMENT_MARKERS
        )

        for link in soup.find_all("a", href=True):
            href = link.get("href", "").strip()
            text = link.get_text(strip=True)

            if not text or len(text) < 5 or not href:
                continue

            text_lower = text.lower()

            # Skip obvious navigation links
            if any(nav in text_lower for nav in self.NAV_LINK_INDICATORS):
                continue

            full_url = urljoin(page_url, href)

            # Skip non-http schemes (javascript:, data:, mailto:, etc.)
            if urlparse(full_url).scheme not in ("http", "https"):
                continue

            # Skip links back to the same page or anchors
            if full_url == page_url or href.startswith("#"):
                continue

            if full_url in seen_urls:
                continue
            seen_urls.add(full_url)

            # The link text itself might be a job title, or the page might
            # list jobs in a structured way. We collect everything that
            # looks plausible and let the title matcher filter later.
            listings.append(JobListing(
                district=self.district_name,
                title=text,
                url=full_url,
            ))

        if not listings and has_employment_markers:
            raise ScraperBlocked(
                f"GenericHTML saw employment markers but extracted 0 links "
                f"for {self.district_name} — page shape changed or bot wall",
                status_code=503,
            )

        logger.info(f"[{self.district_name}] Found {len(listings)} candidate links")
        return listings
