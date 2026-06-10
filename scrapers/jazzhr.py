"""Scraper for JazzHR / Resumator (applytojob.com) career sites.

Used by Colorado non-PERA charter networks (KIPP Colorado, Rocky Mountain
Prep). All listings render server-side on a single ``/apply/jobs/`` page —
plain HTTP + BeautifulSoup is sufficient.

HTML shape (verified live 2026-05-06):

    <a class="job_title_link" href="/apply/jobs/details/abclx868Ix?&">
      Affective Needs Social Worker at KNDLA (26/27 School Year)
    </a>
    <br /><span class="resumator_department">High School</span>

The anchor's ``href`` is relative; the sibling ``<span
class="resumator_department">`` is JazzHR's "department" field, which we
store in :attr:`JobListing.location` (no better field is exposed by the
ATS).
"""

from __future__ import annotations

import logging

from urllib.parse import urljoin, urlparse

from storage.models import JobListing
from .base import BaseScraper, ScraperBlocked

logger = logging.getLogger(__name__)


# Markers that indicate we got a real JazzHR-served page, even when the
# parser finds zero job rows.  Used to distinguish "empty result set" from
# "blocked / WAF / wrong page" per the cross-scraper hardening contract.
_CONTENT_MARKERS = ("resumator", "jazzhr", "applytojob", "JazzHR")


class JazzHRScraper(BaseScraper):
    """Scraper for JazzHR / Resumator job boards (``*.applytojob.com``)."""

    def fetch_listings(self) -> list[JobListing]:
        # Normalize to the listings page; configured URL may or may not
        # already end in /apply/jobs/.
        listings_url = self._build_listings_url()

        try:
            resp = self._get(listings_url)
        except ScraperBlocked:
            # Hardening contract point 1: re-raise blocked before any
            # generic Exception handler.
            raise

        html = resp.text or ""
        resp.close()
        listings = self._parse(html, listings_url)

        if not listings:
            # Hardening contract point 2: content-marker sniff. If the
            # page looks like a real JazzHR page but we extracted 0 jobs,
            # treat it as a parser/site-shape break rather than silently
            # returning [].
            if any(marker in html for marker in _CONTENT_MARKERS):
                logger.warning(
                    "[%s] JazzHR page had content markers but parser found "
                    "0 listings (%d bytes) — page format may have changed",
                    self.district_name, len(html),
                )
                raise ScraperBlocked(
                    f"JazzHR returned valid-looking page with 0 jobs for "
                    f"{self.district_name}",
                    status_code=503,
                )
            # No markers at all — likely WAF/redirect/wrong host.  Surface
            # as blocked so anomaly detection can act on it.
            raise ScraperBlocked(
                f"JazzHR response missing content markers for "
                f"{self.district_name}",
                status_code=503,
            )

        logger.info(
            "[%s] Found %d total listings", self.district_name, len(listings),
        )
        return listings

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _build_listings_url(self) -> str:
        """Return the canonical ``/apply/jobs/`` URL for this district."""
        base = self.base_url.rstrip("/")
        if base.endswith("/apply/jobs"):
            return base + "/"
        if "/apply/jobs/" in base + "/":
            return base + "/" if not base.endswith("/") else base
        # Fall back to deriving from the host
        parsed = urlparse(self.base_url)
        return f"{parsed.scheme}://{parsed.netloc}/apply/jobs/"

    def _parse(self, html: str, page_url: str) -> list[JobListing]:
        """Extract listings from a JazzHR ``/apply/jobs/`` HTML page."""
        soup = self._parse_html(html)
        listings: list[JobListing] = []
        seen_urls: set[str] = set()

        # Fallback location for rows where JazzHR's department field is
        # blank — RMP populates it on only ~10% of rows, leaving the
        # rest with empty `location` and tripping the "missing location"
        # admin anomaly. These networks are single-metro, so the
        # registry's city_state ("Denver, CO") is an honest default.
        default_location = (self.config.get("city_state") or "").strip()

        for anchor in soup.select("a.job_title_link"):
            title = (anchor.get_text(strip=True) or "").strip()
            href = (anchor.get("href") or "").strip()
            if not title or not href:
                continue

            absolute_url = urljoin(page_url, href)
            if absolute_url in seen_urls:
                continue
            seen_urls.add(absolute_url)

            # Department is the next <span class="resumator_department">;
            # walking forward through siblings is safer than assuming a
            # specific tree depth.
            department_span = anchor.find_next(
                "span", class_="resumator_department"
            )
            location = ""
            if department_span is not None:
                location = department_span.get_text(strip=True)
            if not location:
                location = default_location

            listings.append(JobListing(
                district=self.district_name,
                title=title,
                url=absolute_url,
                location=location,
            ))

        return listings
