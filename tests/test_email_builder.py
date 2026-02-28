"""Tests for utils/email_builder.py — HTML email construction."""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from storage.models import JobListing
from utils.email_builder import (
    CATEGORY_LABELS,
    CATEGORY_ORDER,
    build_email_html,
    build_email_subject,
    _build_no_jobs_email,
    _email_footer,
    _email_header,
    _render_category,
    _render_errors,
)


def _job(title="Math Teacher", district="Denver PS", category="secondary",
         location="", url="https://example.com/job/1",
         posted_date="", closing_date="") -> JobListing:
    j = JobListing(district=district, title=title, url=url,
                   location=location, posted_date=posted_date,
                   closing_date=closing_date)
    j.category = category
    return j


# ---------------------------------------------------------------------------
# build_email_subject
# ---------------------------------------------------------------------------

class TestBuildEmailSubject:
    def test_zero_jobs(self):
        s = build_email_subject(0)
        assert "No new admin postings" in s
        assert "[Job Alert]" in s

    def test_one_job_singular(self):
        s = build_email_subject(1)
        assert "1 new admin posting -" in s
        assert "postings" not in s

    def test_many_jobs_plural(self):
        s = build_email_subject(5)
        assert "5 new admin postings" in s

    def test_custom_prefix(self):
        s = build_email_subject(3, prefix="[Weekly]")
        assert "[Weekly]" in s

    def test_contains_date(self):
        from datetime import datetime
        s = build_email_subject(2)
        year = str(datetime.now().year)
        assert year in s


# ---------------------------------------------------------------------------
# build_email_html — empty / no-jobs branch
# ---------------------------------------------------------------------------

class TestBuildEmailHtmlEmpty:
    def test_returns_string(self):
        html = build_email_html([])
        assert isinstance(html, str)

    def test_no_jobs_message_present(self):
        html = build_email_html([])
        assert "No New Job Postings" in html

    def test_no_jobs_is_valid_html_fragment(self):
        html = build_email_html([])
        assert "<html>" in html
        assert "</html>" in html

    def test_errors_ignored_when_no_jobs(self):
        # errors param not used in no-jobs path — should not crash
        html = build_email_html([], errors=["something failed"])
        assert isinstance(html, str)


# ---------------------------------------------------------------------------
# build_email_html — with jobs
# ---------------------------------------------------------------------------

class TestBuildEmailHtmlWithJobs:
    def test_returns_string_with_job_title(self):
        jobs = [_job("Science Teacher")]
        html = build_email_html(jobs)
        assert "Science Teacher" in html

    def test_job_url_present(self):
        jobs = [_job(url="https://example.com/posting/42")]
        html = build_email_html(jobs)
        assert "https://example.com/posting/42" in html

    def test_district_name_present(self):
        jobs = [_job(district="Boulder Valley SD")]
        html = build_email_html(jobs)
        assert "Boulder Valley SD" in html

    def test_location_shown_when_present(self):
        jobs = [_job(location="Aurora, CO")]
        html = build_email_html(jobs)
        assert "Aurora, CO" in html

    def test_location_omitted_when_empty(self):
        jobs = [_job(location="")]
        html = build_email_html(jobs)
        # mdash separator only appears when location is non-empty
        assert "&mdash;" not in html

    def test_posted_date_shown(self):
        jobs = [_job(posted_date="2025-08-01")]
        html = build_email_html(jobs)
        assert "2025-08-01" in html

    def test_closing_date_shown(self):
        jobs = [_job(closing_date="2025-09-15")]
        html = build_email_html(jobs)
        assert "2025-09-15" in html

    def test_count_in_header(self):
        jobs = [_job(), _job(title="Art Teacher")]
        html = build_email_html(jobs)
        assert "2 New Job Postings" in html

    def test_singular_posting_in_header(self):
        html = build_email_html([_job()])
        assert "1 New Job Posting" in html
        assert "Postings" not in html

    def test_category_label_in_html(self):
        jobs = [_job(category="secondary")]
        html = build_email_html(jobs)
        assert CATEGORY_LABELS["secondary"] in html

    def test_unknown_category_titlecased(self):
        jobs = [_job(category="new_category")]
        html = build_email_html(jobs)
        assert "New Category" in html

    def test_category_order_respected(self):
        """executive section should appear before secondary in HTML."""
        exec_job = _job(title="Superintendent", category="executive")
        sec_job = _job(title="English Teacher", category="secondary")
        html = build_email_html([exec_job, sec_job])
        exec_pos = html.index("Executive Leadership")
        sec_pos = html.index("Secondary Teacher")
        assert exec_pos < sec_pos

    def test_footer_present(self):
        html = build_email_html([_job()])
        assert "OneBoard" in html

    def test_multiple_districts_sorted(self):
        jobs = [
            _job(district="Zephyr Hills SD", title="Job A"),
            _job(district="Adams 12", title="Job B"),
        ]
        html = build_email_html(jobs)
        adams_pos = html.index("Adams 12")
        zephyr_pos = html.index("Zephyr Hills SD")
        assert adams_pos < zephyr_pos


# ---------------------------------------------------------------------------
# build_email_html — errors section
# ---------------------------------------------------------------------------

class TestBuildEmailHtmlErrors:
    def test_errors_section_present(self):
        jobs = [_job()]
        html = build_email_html(jobs, errors=["Scraper X timed out"])
        assert "Scrape Errors" in html
        assert "Scraper X timed out" in html

    def test_multiple_errors(self):
        jobs = [_job()]
        html = build_email_html(jobs, errors=["err1", "err2", "err3"])
        assert "err1" in html
        assert "err2" in html
        assert "err3" in html

    def test_no_errors_section_when_none(self):
        html = build_email_html([_job()])
        assert "Scrape Errors" not in html

    def test_empty_errors_list_no_section(self):
        html = build_email_html([_job()], errors=[])
        assert "Scrape Errors" not in html


# ---------------------------------------------------------------------------
# build_email_html — uncategorized / off-list categories
# ---------------------------------------------------------------------------

class TestBuildEmailHtmlCategories:
    def test_none_category_becomes_uncategorized(self):
        j = JobListing(district="D", title="T", url="https://x.com")
        j.category = None
        html = build_email_html([j])
        assert CATEGORY_LABELS["uncategorized"] in html

    def test_off_list_category_still_rendered(self):
        """Categories not in CATEGORY_ORDER should still appear."""
        jobs = [_job(category="district_admin")]
        html = build_email_html(jobs)
        assert "District Administration" in html

    def test_all_priority_categories_renderable(self):
        """Every category in CATEGORY_ORDER should appear when jobs exist for it."""
        jobs = [_job(category=c) for c in CATEGORY_ORDER]
        html = build_email_html(jobs)
        for c in CATEGORY_ORDER:
            label = CATEGORY_LABELS.get(c, c.replace("_", " ").title())
            assert label in html, f"Category label not found: {label}"


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------

class TestPrivateHelpers:
    def test_build_no_jobs_email_is_html(self):
        html = _build_no_jobs_email()
        assert "<html>" in html
        assert "No New Job Postings" in html

    def test_email_header_count_singular(self):
        html = _email_header(1)
        assert "1 New Job Posting" in html
        assert "Postings" not in html

    def test_email_header_count_plural(self):
        html = _email_header(3)
        assert "3 New Job Postings" in html

    def test_email_footer_contains_oneboard(self):
        html = _email_footer()
        assert "OneBoard" in html

    def test_render_errors_lists_each(self):
        html = _render_errors(["alpha", "beta"])
        assert "alpha" in html
        assert "beta" in html
        assert "Scrape Errors" in html

    def test_render_category_contains_label(self):
        districts = {"Denver PS": [_job()]}
        html = _render_category("My Category", districts)
        assert "My Category" in html
        assert "Math Teacher" in html
