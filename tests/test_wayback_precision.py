"""Tests for Artemis Wayback scraper precision: URL scoring + CDX date filtering.

Uses requests_mock to simulate CDX API responses without hitting the live
Internet Archive.  download_pdf is patched so no files are written.

Key invariants under test:
  1. score_url() correctly awards / penalises keywords
  2. _cdx_fetch() sends the right from/to params when target_year is given
  3. run() discards kill-switch URLs (mental/classified/bus/…) and only
     downloads the top-scoring certified/salary links
  4. run() caps downloads to _MAX_DOWNLOADS_PER_DISTRICT (default 5)

Run with: pytest tests/test_wayback_precision.py -v
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
import requests_mock as req_mock

from artemis.scrapers.wayback import (
    _MAX_DOWNLOADS_PER_DISTRICT,
    _cdx_fetch,
    run,
    score_url,
)

# ---------------------------------------------------------------------------
# Shared CDX fixtures
# ---------------------------------------------------------------------------

CDX_API = "https://web.archive.org/cdx/search/cdx"

_HEADER = ["timestamp", "original", "digest"]
_MENTAL_ROW = [
    "20190915000000",
    "http://school.k12.co.us/hr/mental_health_18_19.pdf",
    "AAAA0001",
]
_CERTIFIED_ROW = [
    "20190920000000",
    "http://school.k12.co.us/hr/certified_salary_19_20.pdf",
    "BBBB0002",
]


# ---------------------------------------------------------------------------
# TestScoreUrl — pure function, no network
# ---------------------------------------------------------------------------

class TestScoreUrl:
    """Verify every scoring branch in score_url() in isolation.

    Failure = scoring weights were changed or a keyword was removed, allowing
    wrong-category URLs to pass the > 0 filter or burying good ones.
    """

    def test_certified_salary_positive(self):
        """URL with certified + salary scores > 0 and is downloaded."""
        s = score_url("http://district.k12.co.us/hr/certified_salary_19_20.pdf", "2019")
        assert s > 0, f"expected positive, got {s}"

    def test_mental_health_killed(self):
        """URL with 'mental' in the path must not be downloaded.

        v3 behaviour: no salary/CBA relevance keyword in the URL → relevance
        gate returns 0 (not -1000).  Either way the score is below
        MIN_DOWNLOAD_SCORE so the file is skipped.
        """
        from artemis.config import MIN_DOWNLOAD_SCORE
        s = score_url("http://district.k12.co.us/hr/mental_health_18_19.pdf", "2019")
        assert s < MIN_DOWNLOAD_SCORE, f"mental-health URL must not reach download gate, got {s}"

    def test_kill_switch_softened_by_compound_positive(self):
        """A URL with kill word + positive signals: compound-kill rescue softens
        the kill so the URL still loses, but to MIN_DOWNLOAD_SCORE not -1000.

        Compound rescue exists so legitimate URLs like
        bus_driver_salary_schedule.pdf score positive. The cost is that ambiguous
        URLs like certified_mental_salary.pdf no longer hard-kill — they just
        score below MIN_DOWNLOAD_SCORE and never get downloaded.
        """
        from artemis.config import MIN_DOWNLOAD_SCORE
        s = score_url("http://district.k12.co.us/certified_mental_salary.pdf", "")
        assert s < MIN_DOWNLOAD_SCORE, f"compound kill must stay below download gate, got {s}"

    def test_year_match_adds_bonus(self):
        """Full-year match in URL/filename adds a year bonus.

        Post-2026-05-01 URL-tier-to-filter refactor: year bonus is now
        rich-tier (+200) rather than URL-tier (+300). The test asserts
        the relative ordering is preserved, not the exact magnitude.
        """
        s_year    = score_url("http://district.k12.co.us/teacher_salary_2019.pdf", "2019")
        s_no_year = score_url("http://district.k12.co.us/teacher_salary_2018.pdf", "2019")
        assert s_year > s_no_year, (
            f"year match should boost score: year={s_year} no_year={s_no_year}"
        )
        # Year bonus is now +200 (rich-tier); was +300 (URL-tier) pre-refactor
        assert s_year - s_no_year == 200

    def test_short_year_format_also_matches(self):
        """URLs with '19-20' or '19_20' get the year bonus for target_year=2019.

        Compared against another filename WITHOUT a doc-type phrase so the
        doc-type bonus doesn't mask the year-match comparison. Pre-refactor
        this was easier because URL-tier added +300 for year regardless of
        rich-tier doc-type firing; post-refactor we have to be careful that
        the baseline doesn't accidentally pick up a +300 doc-type bonus.
        """
        # All three have only "salary" — no doc-type phrase, no holy-grail
        # holy-grail keyword. The dash/underscore cases add the year bonus on
        # top; the baseline does not.
        s_dash  = score_url("http://school.edu/salary_19-20.pdf", "2019")
        s_under = score_url("http://school.edu/salary_19_20.pdf", "2019")
        s_none  = score_url("http://school.edu/salary.pdf",       "2019")
        assert s_dash  > s_none, f"dash short-year should get bonus: {s_dash} vs {s_none}"
        assert s_under > s_none, f"underscore short-year should get bonus: {s_under} vs {s_none}"

    def test_no_keywords_scores_zero(self):
        """A plain PDF URL with no recognisable keywords scores exactly 0."""
        s = score_url("http://school.edu/board_policy.pdf", "")
        assert s == 0, f"expected 0 for no-keyword URL, got {s}"

    def test_classified_is_not_kill_switch(self):
        """'classified' is NOT a kill word — Classified Salary Schedules are valid docs."""
        s = score_url("http://school.edu/classified_salary_2019.pdf", "2019")
        assert s > 0, f"classified salary should score positive, got {s}"

    def test_minutes_no_longer_kill_switch(self):
        """'minutes' is no longer a kill-switch.

        Board meeting PDFs sometimes contain salary schedule attachments.
        A URL with both 'minutes' and 'salary' should score positive so the
        file is downloaded for downstream review rather than silently dropped.
        """
        s = score_url("http://school.edu/board_minutes_salary_discussion.pdf", "")
        assert s > 0, (
            f"minutes no longer kills — 'salary' in URL should score positive, got {s}"
        )


# ---------------------------------------------------------------------------
# TestCdxDateBoundaries — verify CDX params via requests_mock
# ---------------------------------------------------------------------------

class TestCdxDateBoundaries:
    """Verify _cdx_fetch() sends the right date range to the CDX API.

    Failure = the dynamic date calculation was broken, causing multi-year
    CDX scans that waste Wayback quota and return irrelevant rows.
    """

    def test_target_year_2019_sets_correct_from_to(self):
        """target_year=2019 → from=20180101, to=20201231 (12-month overlap
        per 2026-05-02 patch — narrowed from 24-month for politer CDX
        queries on heavy domains)."""
        with req_mock.Mocker() as m:
            m.get(CDX_API, json=[_HEADER])  # empty results — we only care about params
            _cdx_fetch("school.k12.co.us", target_year=2019)
            qs = m.last_request.qs
        assert qs.get("from") == ["20180101"], f"unexpected 'from': {qs.get('from')}"
        assert qs.get("to")   == ["20201231"], f"unexpected 'to': {qs.get('to')}"

    def test_target_year_2022_sets_correct_from_to(self):
        """Boundary check: target_year=2022 → from=20210101, to=20231231."""
        with req_mock.Mocker() as m:
            m.get(CDX_API, json=[_HEADER])
            _cdx_fetch("school.k12.co.us", target_year=2022)
            qs = m.last_request.qs
        assert qs.get("from") == ["20210101"]
        assert qs.get("to")   == ["20231231"]

    def test_no_target_year_uses_global_constants(self):
        """Without target_year, the global DATE_FROM / DATE_TO constants are used."""
        from artemis.config import DATE_FROM, DATE_TO
        with req_mock.Mocker() as m:
            m.get(CDX_API, json=[_HEADER])
            _cdx_fetch("school.k12.co.us")  # no target_year
            qs = m.last_request.qs
        assert qs.get("from") == [DATE_FROM], f"expected global DATE_FROM {DATE_FROM}"
        assert qs.get("to")   == [DATE_TO],   f"expected global DATE_TO {DATE_TO}"

    def test_cdx_url_targets_correct_domain(self):
        """The CDX 'url' param is set to domain/* to scan the whole site."""
        with req_mock.Mocker() as m:
            m.get(CDX_API, json=[_HEADER])
            _cdx_fetch("dpsk12.org", target_year=2019)
            qs = m.last_request.qs
        assert qs.get("url") == ["dpsk12.org/*"]


# ---------------------------------------------------------------------------
# TestRunPrecisionFilter — integration: CDX mock + patched download_pdf
# ---------------------------------------------------------------------------

class TestRunPrecisionFilter:
    """End-to-end run() tests using a mocked CDX and mocked download_pdf.

    Failure = the filtering or sorting logic in run() was removed or
    broken, allowing wrong-category documents back into the download set.
    """

    def _make_manifest(self):
        """Return a minimal mock Manifest that always reports no prior downloads."""
        m = MagicMock()
        m.already_have_url.return_value = False
        m.already_have_hash.return_value = False
        return m

    def test_mental_health_filtered_certified_downloaded(self):
        """Mental health URL is discarded; certified URL proceeds to download.

        This is the core regression test for the CCSD false-positive scenario.
        """
        cdx_json = [_HEADER, _MENTAL_ROW, _CERTIFIED_ROW]

        with req_mock.Mocker() as m:
            m.get(CDX_API, json=cdx_json)
            with patch("artemis.scrapers.wayback.download_pdf") as mock_dl, \
                 patch("artemis.scrapers.wayback.time.sleep"):
                mock_dl.return_value = True
                run(
                    "Test District",
                    "school.k12.co.us",
                    self._make_manifest(),
                    target_year=2019,
                )

        # Exactly one download: the certified URL
        assert mock_dl.call_count == 1, (
            f"expected 1 download, got {mock_dl.call_count}"
        )
        downloaded_wayback_url = mock_dl.call_args[1]["url"]
        assert "certified_salary_19_20" in downloaded_wayback_url, (
            f"wrong URL downloaded: {downloaded_wayback_url}"
        )
        assert "mental_health" not in downloaded_wayback_url

    def test_cdx_uses_target_year_date_window(self):
        """run() passes target_year to _cdx_fetch(), producing dynamic from/to."""
        cdx_json = [_HEADER]  # No data rows — we only care about the CDX request params

        with req_mock.Mocker() as m:
            m.get(CDX_API, json=cdx_json)
            with patch("artemis.scrapers.wayback.download_pdf"), \
                 patch("artemis.scrapers.wayback.time.sleep"):
                run("Test District", "school.k12.co.us", self._make_manifest(),
                    target_year=2019)
            qs = m.last_request.qs

        assert qs.get("from") == ["20180101"]
        assert qs.get("to")   == ["20201231"]

    def test_download_cap_respected(self):
        """At most _MAX_DOWNLOADS_PER_DISTRICT PDFs are downloaded per run().

        Failure = the [:_MAX_DOWNLOADS_PER_DISTRICT] slice was removed, causing
        the scraper to hammer the Wayback API with unlimited downloads.
        Provides 20 rows so the cap is actually exercised.
        """
        # Build 20 high-scoring certified salary rows — more than the cap of 15
        rows = [_HEADER] + [
            [f"201909{i:02d}000000",
             f"http://school.k12.co.us/certified_salary_2019_{i}.pdf",
             f"HASH{i:04d}"]
            for i in range(1, 21)
        ]

        with req_mock.Mocker() as m:
            m.get(CDX_API, json=rows)
            with patch("artemis.scrapers.wayback.download_pdf") as mock_dl, \
                 patch("artemis.scrapers.wayback.time.sleep"):
                mock_dl.return_value = True
                run("Test District", "school.k12.co.us", self._make_manifest(),
                    target_year=2019)

        assert mock_dl.call_count == _MAX_DOWNLOADS_PER_DISTRICT, (
            f"expected {_MAX_DOWNLOADS_PER_DISTRICT} downloads, "
            f"got {mock_dl.call_count}"
        )

    def test_all_kill_switch_rows_produce_zero_downloads(self):
        """If every CDX row is a kill-switch URL, no downloads happen.

        Verifies the > 0 score gate prevents the download loop from running.
        """
        rows = [_HEADER] + [
            ["20190101000000",
             f"http://school.edu/classified_schedule_{i}.pdf",
             f"HASH{i}"]
            for i in range(5)
        ]

        with req_mock.Mocker() as m:
            m.get(CDX_API, json=rows)
            with patch("artemis.scrapers.wayback.download_pdf") as mock_dl, \
                 patch("artemis.scrapers.wayback.time.sleep"):
                run("Test District", "school.k12.co.us", self._make_manifest(),
                    target_year=2019)

        assert mock_dl.call_count == 0, (
            "kill-switch URLs should never reach download_pdf"
        )

    def test_higher_scored_url_downloaded_before_lower(self):
        """Rows are sorted by score desc; the highest-scoring URL is downloaded first."""
        # Row A: "salary" + "schedule" + year=2019 → +100+100+300 = +500 (passes gate ≥ 400)
        row_a = ["20190901000000", "http://school.edu/salary_schedule_2019.pdf", "HASHA"]
        # Row B: "certified" + "salary" + year=2019 → +200+100+300 = +600 (higher, ranks first)
        row_b = ["20190902000000", "http://school.edu/certified_salary_2019.pdf", "HASHB"]

        with req_mock.Mocker() as m:
            m.get(CDX_API, json=[_HEADER, row_a, row_b])
            with patch("artemis.scrapers.wayback.download_pdf") as mock_dl, \
                 patch("artemis.scrapers.wayback.time.sleep"):
                mock_dl.return_value = True
                run("Test District", "school.k12.co.us", self._make_manifest(),
                    target_year=2019)

        assert mock_dl.call_count == 2
        first_url  = mock_dl.call_args_list[0][1]["url"]
        second_url = mock_dl.call_args_list[1][1]["url"]
        assert "certified_salary_2019" in first_url, (
            f"highest-scoring URL should be first, got: {first_url}"
        )
        assert "salary_schedule" in second_url
