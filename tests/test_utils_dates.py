"""Tests for utils.dates — the single source of truth for posted_date
parsing. Scrapers feed this a zoo of formats; downstream consumers need
one shape."""

from datetime import date, datetime, timezone

from utils.dates import normalize_posted_date, parse_posted_date


class TestNormalizePostedDate:
    def test_iso_date_roundtrip(self):
        assert normalize_posted_date("2026-04-15") == "2026-04-15"

    def test_iso_datetime_strips_time(self):
        assert normalize_posted_date("2026-04-15T12:34:56") == "2026-04-15"

    def test_iso_datetime_with_z_suffix(self):
        assert normalize_posted_date("2026-04-15T12:34:56Z") == "2026-04-15"

    def test_us_slash_format(self):
        assert normalize_posted_date("4/15/2026") == "2026-04-15"

    def test_us_slash_zero_padded(self):
        assert normalize_posted_date("04/15/2026") == "2026-04-15"

    def test_us_dash_format(self):
        assert normalize_posted_date("04-15-2026") == "2026-04-15"

    def test_long_month_name(self):
        assert normalize_posted_date("April 15, 2026") == "2026-04-15"

    def test_short_month_name(self):
        assert normalize_posted_date("Apr 15, 2026") == "2026-04-15"

    def test_dotnet_date_format(self):
        # /Date(1776211200000)/ = 2026-04-15 UTC
        assert normalize_posted_date("/Date(1776211200000)/") == "2026-04-15"

    def test_datetime_object(self):
        dt = datetime(2026, 4, 15, 10, 30, tzinfo=timezone.utc)
        assert normalize_posted_date(dt) == "2026-04-15"

    def test_date_object(self):
        assert normalize_posted_date(date(2026, 4, 15)) == "2026-04-15"

    def test_none_returns_empty(self):
        assert normalize_posted_date(None) == ""

    def test_empty_string(self):
        assert normalize_posted_date("") == ""

    def test_whitespace_only(self):
        assert normalize_posted_date("   ") == ""

    def test_unparseable_garbage(self):
        assert normalize_posted_date("Open Until Filled") == ""
        assert normalize_posted_date("xyz") == ""


class TestParsePostedDate:
    def test_returns_utc_datetime(self):
        result = parse_posted_date("2026-04-15")
        assert result == datetime(2026, 4, 15, tzinfo=timezone.utc)

    def test_mixed_formats_sort_chronologically(self):
        dates = ["4/15/2026", "2026-04-10", "April 20, 2026"]
        parsed = sorted(dates, key=parse_posted_date)
        normalized = [normalize_posted_date(d) for d in parsed]
        assert normalized == ["2026-04-10", "2026-04-15", "2026-04-20"]

    def test_none_for_unparseable(self):
        assert parse_posted_date("Open Until Filled") is None

    def test_none_for_empty(self):
        assert parse_posted_date("") is None
        assert parse_posted_date(None) is None


class TestJobListingNormalizes:
    """Confirms normalization is wired into JobListing.__post_init__."""

    def test_us_format_becomes_iso(self):
        from storage.models import JobListing
        j = JobListing(
            district="Test", title="T", url="https://x", posted_date="4/15/2026"
        )
        assert j.posted_date == "2026-04-15"

    def test_unparseable_becomes_none(self):
        from storage.models import JobListing
        j = JobListing(
            district="Test",
            title="T",
            url="https://x",
            posted_date="Open Until Filled",
        )
        assert j.posted_date is None

    def test_none_stays_none(self):
        from storage.models import JobListing
        j = JobListing(district="Test", title="T", url="https://x", posted_date=None)
        assert j.posted_date is None


class TestRelativePostedDates:
    """`normalize_posted_date` handles "Posted N Days Ago" relative formats
    that Academy District 20 (and any other ATS using this pattern) emits.

    Without this branch, these strings fell through to "", posted_date
    became NULL in the DB, the SQL coalesce fell back to first_seen, and
    the zombie sweep over-deactivated jobs based on when WE first saw them
    rather than when they were actually posted.
    """

    def _today(self):
        from datetime import datetime, timezone
        return datetime.now(tz=timezone.utc).date()

    def test_posted_today(self):
        from utils.dates import normalize_posted_date
        assert normalize_posted_date("Posted Today") == self._today().isoformat()

    def test_posted_yesterday(self):
        from datetime import timedelta
        from utils.dates import normalize_posted_date
        expected = (self._today() - timedelta(days=1)).isoformat()
        assert normalize_posted_date("Posted Yesterday") == expected

    def test_posted_n_days_ago(self):
        from datetime import timedelta
        from utils.dates import normalize_posted_date
        for n in (1, 2, 7, 14, 23):
            expected = (self._today() - timedelta(days=n)).isoformat()
            assert normalize_posted_date(f"Posted {n} Days Ago") == expected

    def test_posted_one_day_ago_singular(self):
        """The regex tolerates 'Day' vs 'Days' (singular for n=1 sometimes)."""
        from datetime import timedelta
        from utils.dates import normalize_posted_date
        expected = (self._today() - timedelta(days=1)).isoformat()
        assert normalize_posted_date("Posted 1 Day Ago") == expected

    def test_posted_30_plus_days_ago(self):
        """'Posted 30+ Days Ago' treated as exactly 30 — sufficient for sweep."""
        from datetime import timedelta
        from utils.dates import normalize_posted_date
        expected = (self._today() - timedelta(days=30)).isoformat()
        assert normalize_posted_date("Posted 30+ Days Ago") == expected

    def test_case_insensitive(self):
        from datetime import timedelta
        from utils.dates import normalize_posted_date
        expected = (self._today() - timedelta(days=1)).isoformat()
        assert normalize_posted_date("posted yesterday") == expected
        assert normalize_posted_date("POSTED YESTERDAY") == expected

    def test_whitespace_tolerant(self):
        from datetime import timedelta
        from utils.dates import normalize_posted_date
        expected = (self._today() - timedelta(days=5)).isoformat()
        assert normalize_posted_date("  Posted 5 Days Ago  ") == expected

    def test_existing_formats_still_work(self):
        """Sanity: the relative-format branch doesn't accidentally swallow
        ISO/slash/long-month strings."""
        from utils.dates import normalize_posted_date
        assert normalize_posted_date("2026-04-28") == "2026-04-28"
        assert normalize_posted_date("4/28/2026") == "2026-04-28"
        assert normalize_posted_date("April 28, 2026") == "2026-04-28"

    def test_garbage_still_returns_empty(self):
        from utils.dates import normalize_posted_date
        assert normalize_posted_date("garbage string") == ""
        assert normalize_posted_date("Posted whenever") == ""
        assert normalize_posted_date("Posted 7 hours ago") == ""  # hours, not days
