"""AppliTrack salary extraction and consortium-board URL handling.

Pure-parser tests on canned bytes, per the cross-scraper hardening
contract. The canned pages reproduce the real Output.asp shape, which is
not an HTML document at all: it is JavaScript that writes the board with
`document.write('…')`, so every quote arrives backslash-escaped and each
posting is one `<ul class='postingsList' id='p{JobID}_'>` element.

The cases here are the ones that actually went wrong in production, not
invented ones. See each test's docstring.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from jobsweep.render import format_salary
from scrapers.applitrack import (
    AppliTrackScraper,
    _is_listing_url,
    _job_link_base,
)
from scrapers.base import ScraperBlocked

SCRAPING_SETTINGS = {
    "request_delay_seconds": 0,
    "request_timeout_seconds": 5,
    "user_agent": "TestBot/1.0",
    "max_retries": 1,
}

BASE = "https://www.applitrack.com/test/onlineapp/"
CONSORTIUM_URL = (
    "https://www.applitrack.com/lake/OnlineApp/JobPostings/"
    "view.asp?embed=1&choosedistrict=true&applitrackclient=1227"
)


def _scraper(name="Test SD", url=BASE):
    return AppliTrackScraper(
        {"name": name, "url": url, "scraper": "applitrack"}, SCRAPING_SETTINGS
    )


def _normalize(raw: str) -> str:
    """The unescaping `fetch_listings` applies before parsing."""
    return raw.replace("\\'", "'").replace('\\"', '"')


def _posting(job_id: str, title: str, position_type: str, description: str) -> str:
    """One posting in the exact shape Output.asp emits.

    Quotes are backslash-escaped because the real body is a JavaScript
    string literal. Field labels and their values sit in separate spans,
    which is what defeats any extractor that walks forward from a label.
    """
    return (
        f"<p align=center class=noprint id=\\'p{job_id}_h\\'>"
        f"<span class=\\'ListHeader\\'>Openings as of 12/6/2026</span></p>"
        f"<ul class=\\'postingsList\\' id=\\'p{job_id}_\\'>"
        f"<table class=\\'title\\'><tr>"
        f"<td id=\\'wrapword\\'>{title}</td>"
        f"<td><span class=\\'title2\\'> JobID: {job_id} "
        f"<input type=\\'button\\' value=\\' Apply \\' "
        f"onclick=\"applyFor(\\'{job_id}\\',\\'Administration\\',"
        f"\\'{position_type}\\')\" /></span></td></tr></table>"
        f"<div><li><span class=\\'label\\'>Position Type:</span><br/>"
        f"&nbsp;&nbsp;<span class=\\'normal\\'>{position_type}</span></li>"
        f"<li><span class=\\'label\\'>Date Posted:</span><br/>"
        f"&nbsp;&nbsp;<span class=\\'normal\\'>12/1/2026</span></li>"
        f"<li><span class=\\'label\\'>Location:</span><br/>"
        f"&nbsp;&nbsp;<span class=\\'normal\\'>Test Elementary School</span></li>"
        f"<span class=\\'label\\'>Additional Information: &nbsp;</span>"
        f"<span id=\\'DescriptionText{job_id}_\\'><span class=\\'normal\\'>"
        f"{description}</span></span></div></ul>"
    )


def _page(*postings: str) -> str:
    """A full Output.asp body: raw JavaScript, no <script> wrapper."""
    return (
        "\n\nvar VacanciesAreOnThisPage = true\n\n"
        "function applyFor(posJobCode,posFirstChoice,posSpecialty){ return false }\n"
        "document.write(\\'<div id=\\'AppliTrackOutput\\'>"
        "<div id=\\'AppliTrackListContent\\'>" + "".join(postings) + "</div></div>\\');"
    )


def _parse(scraper, raw_page, base=BASE):
    return scraper._parse_output_page(_normalize(raw_page), base)


def _by_title(listings):
    return {job.title: job for job in listings}


# ---------------------------------------------------------------------------
# How Output.asp delimits postings
# ---------------------------------------------------------------------------


class TestPostingDelimitation:
    """`p{JobID}_` is the per-posting unit, and `\\'` must be unescaped."""

    def test_sections_require_unescaping(self):
        """Without the `\\'` → `'` pass every id reads as `\\'p1_\\'`.

        This is why the salary extractor appeared to match zero sections:
        it was being tried against raw curl output rather than against what
        `fetch_listings` actually hands the parser.
        """
        from bs4 import BeautifulSoup

        from scrapers.applitrack import _SECTION_ID

        raw = _page(_posting("1", "Principal", "Principal", "Salary: $100,000"))
        assert BeautifulSoup(raw, "lxml").find_all(id=_SECTION_ID) == []
        assert len(BeautifulSoup(_normalize(raw), "lxml").find_all(id=_SECTION_ID)) == 1

    def test_salary_never_crosses_into_another_posting(self):
        """The exact production bug.

        A forward-walking extractor (`find_next`) read the *next* posting's
        Position Type and a principal posting displayed a salary of
        "(Wrestling Coach)". Every figure must come from its own posting.
        """
        page = _page(
            _posting("100", "Principal - Elementary School", "Principal",
                     "Salary Range:</strong> $122,000 - $135,000 plus benefits."),
            _posting("101", "Wrestling Coach", "Wrestling Coach",
                     "After school wrestling coach."),
            _posting("102", "Head Custodian", "Maintenance",
                     "Compensation and Benefits : $41,806.00 per year"),
        )
        jobs = _by_title(_parse(_scraper(), page))

        assert format_salary(jobs["Principal - Elementary School"]) == \
            "($122,000–$135,000)"
        # No salary at all, rather than the neighbouring posting's value.
        assert format_salary(jobs["Wrestling Coach"]) == ""
        assert jobs["Wrestling Coach"].salary_raw == ""
        assert format_salary(jobs["Head Custodian"]) == "($41,806)"

    def test_position_type_is_never_read_as_pay(self):
        """"Wrestling Coach", "Maintenance", "Certified School Nurse" are
        Position Type values, not compensation, even in the same posting."""
        for position_type in ("Wrestling Coach", "Maintenance",
                              "Certified School Nurse", "Administration"):
            page = _page(_posting("200", "Some Job", position_type,
                                  "Please see the attached job description."))
            job = _parse(_scraper(), page)[0]
            assert format_salary(job) == "", position_type


# ---------------------------------------------------------------------------
# The shapes AppliTrack states pay in
# ---------------------------------------------------------------------------


class TestJavaScriptSeam:
    """AppliTrack chunks its output mid-field, leaving a JS join in the text.

    Two Evanston/Skokie 65 titles reached the report on 2026-12-06 as
    "Lunchroom Supervisor (SY26/27) (Multiple Positions)');document.write('".
    It is JavaScript, not markup, so tag stripping cannot remove it.
    """

    def test_seam_stripped_from_title(self):
        page = _page(
            _posting("500", "Lunchroom Supervisor (Multiple Positions)",
                     "Support", "No pay stated.")
            .replace("(Multiple Positions)</td>",
                     "(Multiple Positions)\\');\ndocument.write(\\'</td>")
        )
        job = _parse(_scraper(), page)[0]
        assert job.title == "Lunchroom Supervisor (Multiple Positions)"

    def test_real_parentheses_and_apostrophes_survive(self):
        """The seam pattern must not touch a stray `')` in real text."""
        assert AppliTrackScraper._clean_text("Teacher (Grade 3') and more") == \
            "Teacher (Grade 3') and more"
        assert AppliTrackScraper._clean_text("Dean of Students (6-8)") == \
            "Dean of Students (6-8)"


class TestSalaryShapes:
    """Salary is prose in the description, not a labelled field."""

    @pytest.mark.parametrize("description,expected", [
        # Label and value in different <strong> spans — the value lands on
        # the next line once tags are stripped, which a "same line only"
        # rule silently missed on every posting of this shape.
        ("<strong>Salary Range:</strong><br/>$122,000 - $135,000 plus a "
         "competitive benefits package.", "($122,000–$135,000)"),
        ("<strong>Annualized Salary Range: $60,886.08- $62,556.48</strong>",
         "($60,886–$62,556)"),
        ("<strong>Annualized Salary Range- </strong><strong>$52,547 - "
         "$70,482</strong>", "($52,547–$70,482)"),
        # Unit preserved, never annualized.
        ("Hourly Rate: $23.37 - $25.10", "($23.37–$25.10/hr)"),
        ("Position Pay Rate: $328.00/day", "($328.00/day)"),
        ("This position pays $20.00 per hour", "($20.00/hr)"),
        ("HOURLY RATE : $25.25/hour", "($25.25/hr)"),
        # Preamble between label and figure.
        ("SALARY RANGE : Target hiring range for this position will be "
         "between $180,000 to $200,000 per year.", "($180,000–$200,000)"),
    ])
    def test_shape_yields_expected_display(self, description, expected):
        page = _page(_posting("300", "Some Job", "Administration", description))
        assert format_salary(_parse(_scraper(), page)[0]) == expected

    def test_numberless_statement_shows_prose(self):
        page = _page(_posting("301", "Principal", "Principal",
                              "Salary: Commensurate with experience."))
        job = _parse(_scraper(), page)[0]
        assert job.salary_min is None and job.salary_max is None
        assert "ommensurate with experience" in format_salary(job)

    def test_no_compensation_stated_shows_nothing(self):
        """Not "(N/A)", not "(—)" — nothing at all."""
        page = _page(_posting("302", "Coordinator", "Administration",
                              "Please see the attached job description. "
                              "Apply online at www.example.org."))
        job = _parse(_scraper(), page)[0]
        assert format_salary(job) == ""
        assert (job.salary_raw, job.salary_min, job.salary_max) == ("", None, None)


# ---------------------------------------------------------------------------
# What we deliberately refuse to turn into a number
# ---------------------------------------------------------------------------


class TestRefusals:
    """A plausible wrong figure is worse than a blank."""

    def test_stipend_is_not_a_salary(self):
        page = _page(_posting("400", "Coaching Position", "Coach",
                              "Stipend: $1,250 per team"))
        job = _parse(_scraper(), page)[0]
        assert job.salary_min is None and job.salary_max is None

    def test_seasonal_contract_pay_keeps_its_qualifier(self):
        """Wheeling 21, live. "($3,392)" beside a job title reads as an
        annual salary; the prose has to carry "for the season"."""
        page = _page(_posting("401", "Wrestling Coach", "Wrestling Coach",
                              "Position contract pay rate for the season: "
                              "$3,392.00"))
        job = _parse(_scraper(), page)[0]
        assert job.salary_min is None and job.salary_max is None
        assert "season" in format_salary(job).lower()

    def test_full_time_range_refused_on_fractional_fte_posting(self):
        """Wheeling 21, live, on a posting titled "- PART TIME".

        Showing $52,457-$67,403 for a .50 FTE job overstates the pay by
        100%, so the numbers are refused and the FTE statement is shown.
        """
        page = _page(_posting(
            "402", "Special Education Resource Teacher - PART TIME", "Teacher",
            "Annualized Salary Range: $52,457 - $67,403 (Full-time). "
            "This is a .50 FTE position.",
        ))
        job = _parse(_scraper(), page)[0]
        assert job.salary_min is None and job.salary_max is None
        assert "FTE" in format_salary(job)

    def test_full_time_fte_keeps_its_numbers(self):
        """"1.0 FTE" is a full-time job — the guard must not fire."""
        page = _page(_posting("403", "Teacher", "Teacher",
                              "Annualized Salary Range: $52,457 - $67,403. "
                              "This is a 1.0 FTE position."))
        job = _parse(_scraper(), page)[0]
        assert (job.salary_min, job.salary_max) == (52457.0, 67403.0)

    def test_differential_is_not_a_pay_rate(self):
        """Niles 219, live. The prose must not end at the bare "$3"."""
        page = _page(_posting("404", "Campus Safety Team Member", "Security",
                              "SALARY RANGE : CS grade with $3/hr "
                              "differential for qualifying experience"))
        job = _parse(_scraper(), page)[0]
        assert job.salary_min is None and job.salary_max is None
        assert "differential" in format_salary(job)

    def test_nothing_is_inferred_for_a_posting_without_pay(self):
        """No carrying a figure over from the posting that stated one."""
        page = _page(
            _posting("405", "Principal", "Principal", "Salary: $150,000"),
            _posting("406", "Assistant Principal", "Principal",
                     "Reports to the Principal."),
        )
        jobs = _by_title(_parse(_scraper(), page))
        assert format_salary(jobs["Principal"]) == "($150,000)"
        assert format_salary(jobs["Assistant Principal"]) == ""


# ---------------------------------------------------------------------------
# Consortium boards
# ---------------------------------------------------------------------------


class TestConsortiumListingUrl:
    """A registry URL that is already a posting list must be fetched as given.

    Deriving `{url}/jobpostings/Output.asp?all=1` from it fetched the
    unfiltered Lake County board — 603 postings across dozens of districts.
    """

    @pytest.mark.parametrize("url", [
        CONSORTIUM_URL,
        "https://www.applitrack.com/lake/onlineapp/jobpostings/Output.asp?all=1",
        "https://www.applitrack.com/x/onlineapp/default.aspx?applitrackclient=99",
        "https://www.applitrack.com/lake/OnlineApp/JobPostings/view.aspx",
    ])
    def test_listing_urls_detected(self, url):
        assert _is_listing_url(url) is True

    @pytest.mark.parametrize("url", [
        # How all the other AppliTrack districts are configured. These must
        # keep deriving the Output.asp path exactly as before.
        "https://www.applitrack.com/d219/onlineapp/",
        "https://www.applitrack.com/d21/onlineapp",
        "https://www.generalasp.com/D207/onlineapp/",
        "",
    ])
    def test_board_bases_not_treated_as_listings(self, url):
        assert _is_listing_url(url) is False

    def test_job_link_base_trims_at_jobpostings(self):
        assert _job_link_base(CONSORTIUM_URL) == \
            "https://www.applitrack.com/lake/OnlineApp/"

    def test_filtered_page_parses_to_its_own_district(self):
        page = _page(_posting("7013", "Substitute Teacher", "Substitute",
                              "Please see the attached job description."))
        scraper = _scraper("Bannockburn SD 106", CONSORTIUM_URL)
        resp = MagicMock(status_code=200, text=page, headers={})
        resp.apparent_encoding = "latin-1"

        with patch.object(scraper, "_get", return_value=resp) as mock_get:
            listings = scraper.fetch_listings()

        # Fetched verbatim — no Output.asp path derived from it.
        assert mock_get.call_args[0][0] == CONSORTIUM_URL
        assert len(listings) == 1
        assert listings[0].title == "Substitute Teacher"
        assert listings[0].url == (
            "https://www.applitrack.com/lake/OnlineApp/"
            "default.aspx?AppliTrackJobId=7013"
        )
        assert listings[0].district == "Bannockburn SD 106"

    def test_failure_never_falls_back_to_the_unfiltered_board(self):
        """Ingesting the whole consortium under one district's name is the
        mis-attribution the truncation guard exists to stop."""
        scraper = _scraper("Bannockburn SD 106", CONSORTIUM_URL)
        with patch.object(scraper, "_get", side_effect=OSError("boom")):
            with pytest.raises(ScraperBlocked):
                scraper.fetch_listings()

    def test_page_without_job_markers_raises(self):
        scraper = _scraper("Bannockburn SD 106", CONSORTIUM_URL)
        resp = MagicMock(status_code=200, text="<html>maintenance</html>",
                         headers={})
        resp.apparent_encoding = "latin-1"
        with patch.object(scraper, "_get", return_value=resp):
            with pytest.raises(ScraperBlocked):
                scraper.fetch_listings()


class TestDistrictHeaderGuard:
    """The board's own name is the cheapest guard against a wrong registry URL.

    A probe once got a 200 from `applitrack.com/d73` and assumed Hawthorn
    CCSD 73; the board was East Prairie SD 73, Skokie.
    """

    HEADER = ("<div class=\\'AppliTrackListHeader\\'>Openings as of 12/6/2026"
              "<div class=\\'AppliTrackDistrictHeader\\'>"
              "Bannockburn School District 106</div></div>")

    def test_matching_name_logs_the_header(self, caplog):
        scraper = _scraper("Bannockburn SD 106")
        with caplog.at_level(logging.INFO, logger="scrapers.applitrack"):
            scraper._log_district_header(_normalize(self.HEADER))
        assert "Bannockburn School District 106" in caplog.text
        assert "may belong to a different district" not in caplog.text

    def test_mismatched_name_warns(self, caplog):
        scraper = _scraper("Hawthorn CCSD 73")
        with caplog.at_level(logging.WARNING, logger="scrapers.applitrack"):
            scraper._log_district_header(_normalize(self.HEADER))
        assert "may belong to a different district" in caplog.text

    def test_absent_header_is_silent(self, caplog):
        """Single-district boards usually print no header; that is normal."""
        scraper = _scraper("Test SD")
        with caplog.at_level(logging.INFO, logger="scrapers.applitrack"):
            scraper._log_district_header("<div>Openings as of 12/6/2026</div>")
        assert caplog.text == ""
