"""Data models for the school district job scraper."""
from __future__ import annotations

from dataclasses import dataclass
from html import unescape as _html_unescape


@dataclass
class JobListing:
    district: str
    title: str
    url: str
    job_id: str = ""
    category: str = ""
    location: str = ""
    posted_date: str = None
    closing_date: str = None
    description_snippet: str = ""
    first_seen: str = ""
    last_seen: str = ""
    notified: bool = False

    def __post_init__(self):
        if self.title:
            self.title = _html_unescape(self.title)
        if self.location:
            self.location = _html_unescape(self.location)
        # Normalize date fields to ISO YYYY-MM-DD at the scraper boundary.
        # Prevents the mixed-format parsing that had to live in every
        # downstream consumer (Slack alert, SQL, email, admin dashboard).
        from utils.dates import normalize_posted_date
        if self.posted_date is not None:
            self.posted_date = normalize_posted_date(self.posted_date) or None
        if self.closing_date is not None:
            self.closing_date = normalize_posted_date(self.closing_date) or None
