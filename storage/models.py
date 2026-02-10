"""Data models for the school district job scraper."""
from __future__ import annotations

from dataclasses import dataclass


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
