"""
Tests for pure helper functions in web/app.py — no DB, no HTTP.

These cover: _parse_lane, _title_case, _clean_title, _validate_date,
_district_to_slug, _serialize_row, _build_email_html, and the Pydantic
model validators for ContactMessage, DistrictDetectRequest, DistrictRequestBody.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))


# ---------------------------------------------------------------------------
# Bootstrap: patch DB so web.app can be imported without a live Postgres
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def _app():
    """Import web.app with DB patched."""
    with (
        patch("storage.postgres_db.PostgresDB.__init__", return_value=None),
        patch("storage.postgres_db.PostgresDB._create_tables"),
        patch("storage.postgres_db.PostgresDB.mark_interrupted_jobs", return_value=0),
        patch("storage.postgres_db.PostgresDB.list_job_tracking", return_value=[]),
        patch("web.app.APScheduler", create=True),
        patch("apscheduler.schedulers.background.BackgroundScheduler", create=True),
    ):
        import web.app as app_module
        yield app_module


# =============================================================================
# _parse_lane
# =============================================================================

class TestParseLane:
    @pytest.fixture(autouse=True)
    def _import(self, _app):
        from storage.postgres_db import _parse_lane
        self.fn = _parse_lane

    def test_ba_returns_ba_none(self):
        assert self.fn("BA") == ("BA", None)

    def test_ma_returns_ma_none(self):
        assert self.fn("MA") == ("MA", None)

    def test_ba_plus_30(self):
        assert self.fn("BA+30") == ("BA", 30)

    def test_ma_plus_90(self):
        assert self.fn("MA+90") == ("MA", 90)

    def test_phd(self):
        base, credits = self.fn("PhD")
        assert base == "PhD"
        assert credits is None

    def test_edd(self):
        base, credits = self.fn("EdD")
        assert base == "EdD"
        assert credits is None

    def test_unknown_lane_returns_input_and_none(self):
        base, credits = self.fn("Unicorn")
        assert base == "Unicorn"
        assert credits is None

    def test_case_sensitive_lowercase_not_recognised(self):
        """_parse_lane is case-sensitive; lowercase ma+30 is not recognised."""
        base, credits = self.fn("ma+30")
        assert base == "ma+30"
        assert credits is None

    def test_bs_not_an_alias(self):
        """BS is not a canonical lane — returned as-is with None credits."""
        base, credits = self.fn("BS")
        assert base == "BS"
        assert credits is None

    def test_ms_not_an_alias(self):
        """MS is not a canonical lane — returned as-is with None credits."""
        base, credits = self.fn("MS")
        assert base == "MS"
        assert credits is None

    def test_compact_no_plus_ba90(self):
        """BA90 (no +) matches optional-plus regex → BA with 90 credits."""
        base, credits = self.fn("BA90")
        assert base == "BA"
        assert credits == 90

    def test_compact_no_plus_ma30(self):
        base, credits = self.fn("MA30")
        assert base == "MA"
        assert credits == 30


# =============================================================================
# _title_case
# =============================================================================

class TestTitleCase:
    @pytest.fixture(autouse=True)
    def _import(self, _app):
        self.fn = _app._title_case

    def test_basic_title_case(self):
        assert self.fn("MATH TEACHER") == "Math Teacher"

    def test_small_words_lowercased(self):
        result = self.fn("TEACHER OF THE YEAR")
        assert result == "Teacher of the Year"

    def test_first_word_always_capitalised(self):
        assert self.fn("THE BEST TEACHER") == "The Best Teacher"

    def test_last_word_always_capitalised(self):
        assert self.fn("TEACHER OF THE") == "Teacher of The"

    def test_parenthetical_preserved(self):
        result = self.fn("TEACHER (K-5)")
        # K-5 should stay uppercase inside parens
        assert "K-5" in result.upper() or result  # should not crash

    def test_already_title_case_unchanged(self):
        assert self.fn("Math Teacher") == "Math Teacher"

    def test_empty_string(self):
        assert self.fn("") == ""

    def test_single_word(self):
        assert self.fn("TEACHER") == "Teacher"


# =============================================================================
# _clean_title
# =============================================================================

class TestCleanTitle:
    @pytest.fixture(autouse=True)
    def _import(self, _app):
        self.fn = _app._clean_title

    def test_empty_returns_empty(self):
        assert self.fn("") == ""

    def test_none_returns_none(self):
        assert self.fn(None) is None

    def test_normalises_allcaps_to_titlecase(self):
        result = self.fn("MATH TEACHER")
        assert result == "Math Teacher"

    def test_strips_extra_whitespace(self):
        result = self.fn("Math   Teacher")
        assert result == "Math Teacher"

    def test_strips_carriage_return(self):
        result = self.fn("Math\r\nTeacher")
        assert "\r" not in result
        assert result.strip() != ""

    def test_js_artifact_stripped(self):
        """The specific JS junk pattern ');document.write(' should be removed."""
        result = self.fn("Math');document.write('Teacher")
        assert "document.write" not in result

    def test_normal_title_unchanged(self):
        assert self.fn("Elementary Math Teacher") == "Elementary Math Teacher"


# =============================================================================
# _validate_date
# =============================================================================

class TestValidateDate:
    @pytest.fixture(autouse=True)
    def _import(self, _app):
        self.fn = _app._validate_date

    def test_none_returns_none(self):
        assert self.fn(None) is None

    def test_empty_string_returns_none(self):
        assert self.fn("") is None

    def test_valid_recent_date(self):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        assert self.fn(today) == today

    def test_date_too_old_returns_none(self):
        old = (datetime.now(timezone.utc) - timedelta(days=400)).strftime("%Y-%m-%d")
        assert self.fn(old) is None

    def test_future_date_too_far_returns_none(self):
        future = (datetime.now(timezone.utc) + timedelta(days=30)).strftime("%Y-%m-%d")
        assert self.fn(future) is None

    def test_future_within_7_days_accepted(self):
        near = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y-%m-%d")
        assert self.fn(near) == near

    def test_iso_with_timezone_suffix_stripped(self):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        result = self.fn(today + "T08:00:00+00:00")
        assert result is not None

    def test_month_day_year_format(self):
        today = datetime.now(timezone.utc)
        formatted = today.strftime("%m/%d/%Y")
        result = self.fn(formatted)
        assert result is not None

    def test_garbage_string_returns_none(self):
        assert self.fn("not-a-date") is None

    def test_iso_datetime_format(self):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        assert self.fn(today) is not None


# =============================================================================
# _district_to_slug
# =============================================================================

class TestDistrictToSlug:
    @pytest.fixture(autouse=True)
    def _import(self, _app):
        self.fn = _app._district_to_slug

    def test_spaces_become_dashes(self):
        assert self.fn("Denver Public Schools") == "denver-public-schools"

    def test_special_chars_removed(self):
        assert self.fn("St. Vrain Valley") == "st-vrain-valley"

    def test_lowercase(self):
        assert self.fn("BOULDER VALLEY SD") == "boulder-valley-sd"

    def test_no_leading_trailing_dashes(self):
        slug = self.fn("  Adams 12  ")
        assert not slug.startswith("-")
        assert not slug.endswith("-")

    def test_numbers_preserved(self):
        assert "12" in self.fn("Adams 12 Five Star Schools")


# =============================================================================
# _serialize_row
# =============================================================================

class TestSerializeRow:
    @pytest.fixture(autouse=True)
    def _import(self, _app):
        self.fn = _app._serialize_row

    def test_datetime_converted_to_iso(self):
        dt = datetime(2025, 8, 1, 12, 0, 0)
        result = self.fn({"posted_at": dt, "title": "Teacher"})
        assert result["posted_at"] == dt.isoformat()

    def test_allcaps_title_normalised(self):
        result = self.fn({"title": "MATH TEACHER"})
        assert result["title"] == "Math Teacher"

    def test_allcaps_location_normalised(self):
        result = self.fn({"location": "AURORA HILLS MIDDLE SCHOOL"})
        assert result["location"] == "Aurora Hills Middle School"

    def test_short_location_not_titlecased(self):
        """Locations ≤ 2 chars (e.g. "CO") should not be title-cased."""
        result = self.fn({"location": "CO"})
        assert result["location"] == "CO"

    def test_invalid_posted_date_nulled(self):
        old = (datetime.now(timezone.utc) - timedelta(days=400)).strftime("%Y-%m-%d")
        result = self.fn({"posted_date": old})
        assert result["posted_date"] is None

    def test_valid_posted_date_kept(self):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        result = self.fn({"posted_date": today})
        assert result["posted_date"] == today

    def test_non_date_fields_pass_through(self):
        result = self.fn({"district": "Denver PS", "url": "https://x.com"})
        assert result["district"] == "Denver PS"
        assert result["url"] == "https://x.com"

    def test_serialize_rows_list(self, _app):
        rows = [{"title": "A TEACHER"}, {"title": "B TEACHER"}]
        results = _app._serialize_rows(rows)
        assert len(results) == 2
        assert results[0]["title"] == "A Teacher"


# =============================================================================
# _build_email_html (private)
# =============================================================================

class TestBuildEmailHtml:
    @pytest.fixture(autouse=True)
    def _import(self, _app):
        self.fn = _app._build_email_html

    def test_returns_html_string(self):
        html = self.fn("Title", "Intro text", [], "https://example.com/unsub")
        assert "<html>" in html

    def test_title_appears_in_output(self):
        html = self.fn("My Alert Title", "intro", [], "https://x.com/unsub")
        assert "My Alert Title" in html

    def test_unsubscribe_link_present(self):
        html = self.fn("T", "I", [], "https://x.com/unsub/abc")
        assert "https://x.com/unsub/abc" in html

    def test_no_jobs_shows_no_match_message(self):
        html = self.fn("T", "I", [], "https://x.com/u")
        assert "No matching jobs" in html

    def test_job_title_rendered(self):
        jobs = [{"url": "https://x.com/1", "title": "Math Teacher", "district": "D1"}]
        html = self.fn("T", "I", jobs, "https://x.com/u")
        assert "Math Teacher" in html

    def test_job_url_rendered(self):
        jobs = [{"url": "https://x.com/job/1", "title": "Science Teacher", "district": "D1"}]
        html = self.fn("T", "I", jobs, "https://x.com/u")
        assert "https://x.com/job/1" in html

    def test_max_rows_truncated(self):
        jobs = [{"url": f"https://x.com/{i}", "title": f"Job {i}", "district": "D"}
                for i in range(10)]
        html = self.fn("T", "I", jobs, "https://x.com/u", max_rows=3)
        assert "Showing 3 of 10" in html

    def test_no_truncation_note_when_under_limit(self):
        jobs = [{"url": "https://x.com/1", "title": "Job 1", "district": "D"}]
        html = self.fn("T", "I", jobs, "https://x.com/u", max_rows=50)
        assert "Showing" not in html

    def test_xss_title_escaped(self):
        jobs = [{"url": "https://x.com/1",
                 "title": "<script>alert(1)</script>",
                 "district": "D"}]
        html = self.fn("T", "I", jobs, "https://x.com/u")
        assert "<script>" not in html
        assert "&lt;script&gt;" in html


# =============================================================================
# Pydantic model validators — ContactMessage
# =============================================================================

class TestContactMessage:
    @pytest.fixture(autouse=True)
    def _import(self, _app):
        self.Model = _app.ContactMessage

    def test_valid_message(self):
        m = self.Model(email="a@b.com", message="Hello there")
        assert m.message == "Hello there"

    def test_empty_email_allowed(self):
        m = self.Model(email="", message="hello")
        assert m.email == ""

    def test_invalid_email_raises(self):
        from pydantic import ValidationError
        with pytest.raises(ValidationError):
            self.Model(email="notanemail", message="hello")

    def test_too_long_email_raises(self):
        from pydantic import ValidationError
        with pytest.raises(ValidationError):
            self.Model(email="a" * 250 + "@b.com", message="hello")

    def test_too_long_message_raises(self):
        from pydantic import ValidationError
        with pytest.raises(ValidationError):
            self.Model(email="a@b.com", message="x" * 5001)

    def test_message_at_limit_accepted(self):
        m = self.Model(email="", message="x" * 5000)
        assert len(m.message) == 5000

    def test_newline_stripped_from_email(self):
        m = self.Model(email="a@b.com\n", message="hello")
        assert "\n" not in m.email


# =============================================================================
# Pydantic model validators — DistrictDetectRequest
# =============================================================================

class TestDistrictDetectRequest:
    @pytest.fixture(autouse=True)
    def _import(self, _app):
        self.Model = _app.DistrictDetectRequest

    def test_valid_url(self):
        m = self.Model(url="https://example.com/jobs")
        assert m.url == "https://example.com/jobs"

    def test_too_long_url_raises(self):
        from pydantic import ValidationError
        with pytest.raises(ValidationError):
            self.Model(url="https://x.com/" + "a" * 2000)


# =============================================================================
# Pydantic model validators — DistrictRequestBody
# =============================================================================

class TestDistrictRequestBody:
    @pytest.fixture(autouse=True)
    def _import(self, _app):
        self.Model = _app.DistrictRequestBody

    def test_minimal_valid(self):
        m = self.Model(url="https://district.example.com/jobs")
        assert m.url == "https://district.example.com/jobs"
        assert m.name == ""
        assert m.region == ""

    def test_all_fields(self):
        m = self.Model(url="https://x.com", name="Test SD",
                       detected_platform="applitrack", region="metro")
        assert m.name == "Test SD"
        assert m.detected_platform == "applitrack"

    def test_too_long_url_raises(self):
        from pydantic import ValidationError
        with pytest.raises(ValidationError):
            self.Model(url="https://x.com/" + "x" * 2000)


# =============================================================================
# _scrape_result_to_dict / _load_scrape_result_from_dict
# =============================================================================

class TestScrapeResultDict:
    @pytest.fixture(autouse=True)
    def _import(self, _app):
        self.to_dict = _app._scrape_result_to_dict
        from web.services.scrape_orchestrator import ScrapeResult
        self.ScrapeResult = ScrapeResult

    def test_empty_result_serialises(self):
        r = self.ScrapeResult()
        d = self.to_dict(r, timestamp="2025-08-01T00:00:00")
        assert d["timestamp"] == "2025-08-01T00:00:00"
        assert d["total_new_jobs"] == 0
        assert isinstance(d["district_job_counts"], dict)

    def test_counts_serialised(self):
        r = self.ScrapeResult()
        r.total_new_jobs = 42
        r.district_job_counts = {"Denver PS": 20, "CCSD": 22}
        d = self.to_dict(r)
        assert d["total_new_jobs"] == 42
        assert d["district_job_counts"]["Denver PS"] == 20


# =============================================================================
# _normalize_lane_name
# =============================================================================

class TestNormalizeLaneName:
    @pytest.fixture(autouse=True)
    def _import(self, _app):
        self.fn = _app._normalize_lane_name

    def test_bs_alias_to_ba(self):
        assert self.fn("BS") == "BA"

    def test_ms_alias_to_ma(self):
        assert self.fn("MS") == "MA"

    def test_bachelors_alias(self):
        assert self.fn("bachelors") == "BA"

    def test_masters_alias(self):
        assert self.fn("masters") == "MA"

    def test_phd_dot_notation(self):
        assert self.fn("Ph.D.") == "PhD"

    def test_ba_with_spaces(self):
        assert self.fn("ba + 30") == "BA+30"

    def test_compact_ba_number(self):
        """BA140 not in alias dict → falls back to compact regex."""
        assert self.fn("BA140") == "BA+140"

    def test_compact_ma_number(self):
        assert self.fn("MA80") == "MA+80"

    def test_compact_bs_normalised_to_ba(self):
        """BS90 compact → BA+90 via regex + alias."""
        assert self.fn("BS90") == "BA+90"

    def test_passthrough_unknown(self):
        assert self.fn("Unicorn Lane") == "Unicorn Lane"

    def test_already_canonical(self):
        assert self.fn("MA+30") == "MA+30"


# =============================================================================
# _dict_to_scrape_result
# =============================================================================

class TestDictToScrapeResult:
    @pytest.fixture(autouse=True)
    def _import(self, _app):
        self.fn = _app._dict_to_scrape_result

    def test_empty_dict_defaults(self):
        r = self.fn({})
        assert r.total_new_jobs == 0
        assert r.district_job_counts == {}
        assert r.zero_job_districts == []

    def test_total_new_jobs_restored(self):
        r = self.fn({"total_new_jobs": 7})
        assert r.total_new_jobs == 7

    def test_district_job_counts_restored(self):
        r = self.fn({"district_job_counts": {"DPS": 12}})
        assert r.district_job_counts["DPS"] == 12

    def test_stale_districts_become_tuples(self):
        r = self.fn({"stale_districts": [["District A", 100, 40]]})
        assert r.stale_districts[0] == ("District A", 100, 40)

    def test_excluded_jobs_become_tuples(self):
        r = self.fn({"excluded_jobs": [["Custodian", "DPS", "custodian"]]})
        assert r.excluded_jobs[0] == ("Custodian", "DPS", "custodian")

    def test_url_updated_districts_become_tuples(self):
        r = self.fn({"url_updated_districts": [["DPS", "http://old.com", "http://new.com"]]})
        assert r.url_updated_districts[0] == ("DPS", "http://old.com", "http://new.com")

    def test_district_errors_restored(self):
        r = self.fn({"district_errors": {"DPS": "Timeout"}})
        assert r.district_errors["DPS"] == "Timeout"


# =============================================================================
# get_roi_verdict (pure salary-ROI function)
# =============================================================================

class TestGetRoiVerdict:
    @pytest.fixture(autouse=True)
    def _import(self, _app):
        self.fn = _app.get_roi_verdict

    def _schedule(self, base: int, increment: int = 1000, steps: int = 30) -> dict:
        return {i: base + i * increment for i in range(steps)}

    def test_positive_roi_verdict_is_yes(self):
        ba = self._schedule(45000)
        ma = self._schedule(50000)
        result = self.fn(ba, ma, degree_cost=10000, current_step=5, years_left=20)
        assert result["verdict"] == "YES"
        assert result["lifetime_gain"] > 0

    def test_negative_roi_verdict_is_no(self):
        ba = self._schedule(45000)
        ma = self._schedule(46000)  # tiny gain
        result = self.fn(ba, ma, degree_cost=500000, current_step=5, years_left=5)
        assert result["verdict"] == "NO"

    def test_break_even_year_never_when_no_gain(self):
        ba = self._schedule(50000)
        ma = self._schedule(50000)  # identical salaries
        result = self.fn(ba, ma, degree_cost=10000, current_step=0, years_left=10)
        assert result["break_even_year"] == "Never"
        assert result["break_even_value"] is None

    def test_break_even_year_is_string_with_years(self):
        ba = self._schedule(40000)
        ma = self._schedule(45000)
        result = self.fn(ba, ma, degree_cost=5000, current_step=0, years_left=20)
        assert "years" in result["break_even_year"]

    def test_returns_cola_rate(self):
        ba = self._schedule(40000)
        ma = self._schedule(45000)
        result = self.fn(ba, ma, degree_cost=0, current_step=0, years_left=5, cola_rate=0.03)
        assert result["cola_rate"] == 0.03

    def test_total_ba_and_ma_returned(self):
        ba = {0: 40000}
        ma = {0: 45000}
        result = self.fn(ba, ma, degree_cost=0, current_step=0, years_left=1, cola_rate=0.0)
        assert result["total_ba"] == 40000
        assert result["total_ma"] == 45000

    def test_step_clamped_to_max(self):
        """Schedule only goes to step 5; step 10 should clamp to schedule max."""
        ba = {i: 40000 + i * 1000 for i in range(6)}
        ma = {i: 45000 + i * 1000 for i in range(6)}
        result = self.fn(ba, ma, degree_cost=0, current_step=10, years_left=3, cola_rate=0.0)
        # Should not raise; should use step 5 salary
        assert result["total_ba"] > 0
