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
    # Compensation as the posting stated it. `salary_raw` is verbatim text and
    # is the only field shown when parsing is uncertain ("Commensurate with
    # experience"). min/max are set only on a confident parse, and period is
    # set only when the posting actually said it — an hourly rate is never
    # annualized. Nothing here is ever inferred from a salary schedule or a
    # comparable role: if the posting did not state pay, these stay empty.
    salary_raw: str = ""
    salary_min: float | None = None
    salary_max: float | None = None
    salary_period: str = ""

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
        # Mine compensation out of whatever prose the scraper already captured.
        # Done here, at the boundary, for the same reason posted_date is: every
        # ATS states pay differently and no downstream consumer should have to
        # re-parse it. This costs no extra HTTP requests — it reads only text
        # the scraper already fetched. A scraper that extracts a dedicated
        # salary field sets these itself, and the `or not` guards below mean
        # that explicit value always wins over this inference.
        if not self.salary_raw and self.salary_min is None and self.salary_max is None:
            try:
                from utils.salary import extract_salary_from_text, apply_to_listing
                for source_text in (self.description_snippet, self.location):
                    if not source_text:
                        continue
                    if apply_to_listing(self, extract_salary_from_text(source_text)):
                        break
            except Exception:
                # Compensation is a nice-to-have; never let it break ingestion.
                pass
