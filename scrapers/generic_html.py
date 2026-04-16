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

        logger.info(f"[{self.district_name}] Found {len(listings)} candidate links")
        return listings
