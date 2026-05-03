"""Tests for the PeopleSoft (Jeffco) browser scraper parser.

These exercise the pure parsing paths (`_parse_peoplesoft_jobs`,
`_text_has_job_data`, `_check_error_page`) without spinning up Playwright.

Regression coverage for the hardening added after the Jeffco silent-zero:
  - error/maintenance pages short-circuit to 0 results
  - job-data sniff requires both a label AND a numeric ID
  - the parser tolerates label variations ("Posting Title", "Req ID") and
    back-to-back labels (a missing value doesn't swallow the next job)
"""
from __future__ import annotations

from scrapers.browser_scraper import BrowserScraper


def _make_scraper() -> BrowserScraper:
    return BrowserScraper(
        {"name": "Jefferson County Public Schools",
         "url": "https://careers.jeffco.k12.co.us/"},
        {},
    )


_PAGE_URL = (
    "https://careers.jeffco.k12.co.us/psc/careers/EMPLOYEE/APPLICANT/c/"
    "HRS_HRAM_FL.HRS_CG_SEARCH_FL.GBL"
)


class TestTextHasJobData:
    def test_requires_label_and_numeric_id(self):
        assert BrowserScraper._text_has_job_data("Job Title\nFoo\nJob ID\n34827")

    def test_label_without_id_rejected(self):
        assert not BrowserScraper._text_has_job_data("Job Title\nFoo")

    def test_id_without_label_rejected(self):
        assert not BrowserScraper._text_has_job_data("random 34827 text")


class TestCheckErrorPage:
    def test_maintenance_page_detected(self):
        s = _make_scraper()
        assert s._check_error_page("System is currently unavailable for scheduled maintenance")

    def test_normal_page_not_flagged(self):
        s = _make_scraper()
        assert not s._check_error_page("Job Title\nTeacher\nJob ID\n12345")


class TestParsePeoplesoftJobs:
    def test_parses_single_standard_listing(self):
        text = (
            "Job Title\nAP Proctor - Golden High School\n"
            "Job ID\n34827\n"
            "Location\nGolden Senior\n"
            "Department\nGolden Senior\n"
            "Job Family\nParaprofessionals\n"
            "Posted Date\n02/18/2026\n"
            "Close Date\nOpen Until Filled\n"
        )
        listings = _make_scraper()._parse_peoplesoft_jobs(text, _PAGE_URL)
        assert len(listings) == 1
        job = listings[0]
        assert job.title == "AP Proctor - Golden High School"
        assert job.location == "Golden Senior"
        # posted_date is normalized to ISO at the JobListing boundary
        assert job.posted_date == "2026-02-18"
        # Non-date strings like "Open Until Filled" are dropped — the DB
        # and JSON-LD validThrough both require a real date or null.
        assert job.closing_date is None
        assert "JobOpeningId=34827" in job.url
        assert "Job Family: Paraprofessionals" in job.description_snippet

    def test_parses_multiple_jobs_separated_by_job_title(self):
        text = (
            "Job Title\nTeacher A\nJob ID\n11111\nLocation\nSchool A\n"
            "Job Title\nTeacher B\nJob ID\n22222\nLocation\nSchool B\n"
        )
        listings = _make_scraper()._parse_peoplesoft_jobs(text, _PAGE_URL)
        assert [j.title for j in listings] == ["Teacher A", "Teacher B"]
        assert [j.location for j in listings] == ["School A", "School B"]

    def test_variant_labels_posting_title_and_req_id(self):
        """PeopleSoft sometimes renders 'Posting Title' + 'Req ID' instead."""
        text = (
            "Posting Title\nMath Teacher\n"
            "Req ID\n99887\n"
            "Location\nGolden HS\n"
        )
        listings = _make_scraper()._parse_peoplesoft_jobs(text, _PAGE_URL)
        assert len(listings) == 1
        assert listings[0].title == "Math Teacher"
        assert "JobOpeningId=99887" in listings[0].url

    def test_back_to_back_labels_yield_empty_value_not_swallowed(self):
        """Regression: if 'Location' has no value row, the next label must
        still be parsed — the missing value must not eat 'Job ID'."""
        text = (
            "Job Title\nTeacher X\n"
            "Location\n"            # no value — next line is another label
            "Job ID\n55555\n"
        )
        listings = _make_scraper()._parse_peoplesoft_jobs(text, _PAGE_URL)
        assert len(listings) == 1
        assert listings[0].title == "Teacher X"
        assert listings[0].location == ""
        assert "JobOpeningId=55555" in listings[0].url

    def test_falls_back_to_department_when_location_missing(self):
        text = (
            "Job Title\nLibrarian\n"
            "Job ID\n44444\n"
            "Department\nDistrict Office\n"
        )
        listings = _make_scraper()._parse_peoplesoft_jobs(text, _PAGE_URL)
        assert listings[0].location == "District Office"

    def test_skips_header_row_job_title_literal(self):
        """The rendered table can include a header row where the value
        under 'Job Title' is literally 'Job Title' again."""
        text = (
            "Job Title\nJob Title\nJob ID\n12345\n"
            "Job Title\nReal Teacher\nJob ID\n67890\n"
        )
        listings = _make_scraper()._parse_peoplesoft_jobs(text, _PAGE_URL)
        titles = [j.title for j in listings]
        assert "Job Title" not in titles
        assert "Real Teacher" in titles

    def test_rejects_non_numeric_job_id(self):
        text = "Job Title\nTeacher\nJob ID\nABC-XYZ\n"
        assert _make_scraper()._parse_peoplesoft_jobs(text, _PAGE_URL) == []

    def test_rejects_too_short_title(self):
        text = "Job Title\nAP\nJob ID\n12345\n"
        assert _make_scraper()._parse_peoplesoft_jobs(text, _PAGE_URL) == []

    def test_empty_text_returns_empty_list(self):
        assert _make_scraper()._parse_peoplesoft_jobs("", _PAGE_URL) == []


class TestFluidGridStrategyShape:
    """Static-shape tests for the Fluid 9.2+ multi-strategy growth helpers.

    Live behaviour is exercised against Jeffco; these guard against silent
    JS-string regressions and ensure the helpers expose the contract the
    orchestrator depends on.
    """

    def test_grow_grid_button_js_targets_ps_box_more(self):
        """The button strategy must look for the .ps_box-more sibling
        used by Jeffco PeopleSoft Fluid (verified live 2026-05-02). If
        this assertion ever fails, Jeffco silently returns to 50 jobs.
        """
        js = BrowserScraper._GROW_GRID_BUTTON_JS
        assert "ps_box-more" in js
        # Loop must skip retried-but-stale triggers via skipIds set
        assert "skipIds" in js
        # Must not chase facet expanders (PTS_MORE$N)
        assert "PTS_MORE" in js  # mentioned only in the skip-list logic

    def test_grow_grid_scroll_js_targets_ps_scrollable(self):
        """The scroll strategy must include the verified Jeffco container
        signature (`ps_scrollable_v` / `ps_box-grid + ps_scrollable`)."""
        js = BrowserScraper._GROW_GRID_SCROLL_JS
        assert "ps_scrollable_v" in js
        assert "ps_box-grid" in js
        # And the legacy ID-prefix fallback so older Fluid versions still work
        assert "ACE_HRS_AGNT_RSLT_I" in js

    def test_row_selector_includes_li_grid_row(self):
        """Row selector must include `li.ps_grid-row` — Jeffco renders
        each result as <li> not <div>."""
        sel = BrowserScraper._GROW_GRID_ROW_SELECTOR
        assert "li.ps_grid-row" in sel

    def test_grow_fluid_grid_returns_int_on_no_iframe(self):
        """If iframe resolution fails we must return 0 (no growth) rather
        than raise — the orchestrator falls through to ScraperBlocked."""
        s = _make_scraper()

        class FakePage:
            frames = []
            def wait_for_timeout(self, ms): pass

        class FakeFrameLocator:
            def locator(self, sel):
                class L:
                    @property
                    def first(self): return self
                    def focus(self, **kw): raise RuntimeError("no DOM")
                    def press(self, k): pass
                return L()

        result = s._grow_fluid_grid(FakePage(), FakeFrameLocator())
        assert isinstance(result, int)
        assert result == 0


class TestPeoplesoftConfig:
    def test_jeffco_url_includes_deep_link(self):
        """Jeffco bare URL lands on a tile menu (HRS_CE_HM_LANDING_FL).
        We must deep-link to HRS_APP_SCHJOB_FL via Page= override —
        without this, the scraper sees 0 jobs (regression caught
        2026-05-02)."""
        from scrapers.browser_scraper import PEOPLESOFT_CONFIGS
        cfg = PEOPLESOFT_CONFIGS["Jefferson County Public Schools"]
        assert "Page=HRS_APP_SCHJOB_FL" in cfg["jobs_url"]
        assert "Action=U" in cfg["jobs_url"]
