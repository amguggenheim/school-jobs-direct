"""Regression guards for RedRover RSC posting extraction.

Why this file exists
--------------------
On 2026-12-04 all three North Shore RedRover districts (New Trier HSD 203,
Stevenson HSD 125, Township HSD 113) silently returned zero jobs. RedRover
had inserted a new ``externalId`` field between ``id`` and ``name`` in each
``SimpleJobPosting`` record:

    "__typename":"SimpleJobPosting","id":"219778","externalId":"RR-219778",
    "name":"ACDA National Conference - Chaperone",...

The parser matched ``id`` and ``name`` as *adjacent* fields in one rigid
regex, so a single upstream field insertion dropped every posting, the
scraper fell through to its Playwright fallback, and that found nothing
either. Nothing in the output distinguished "RedRover changed shape" from
"this district has no openings".

These tests pin the behaviour that makes that class of change survivable:
fields are located individually inside a posting block, so an unknown new
field between them is harmless.
"""
from __future__ import annotations

from scrapers.redrover import RedRoverScraper

SCRAPING_SETTINGS = {
    "request_delay_seconds": 0,
    "request_timeout_seconds": 5,
    "user_agent": "TestBot/1.0",
    "max_retries": 1,
    "initial_base_delay": 0,
}


def _scraper() -> RedRoverScraper:
    return RedRoverScraper(
        {
            "name": "New Trier HSD 203",
            "url": "https://jobs.redroverk12.com/org/newtrierjobs",
            "city_state": "Winnetka, IL",
        },
        SCRAPING_SETTINGS,
    )


def _posting(job_id: str, name: str, extra_before_name: str = "", tail: str = "") -> str:
    """Build one RSC-escaped SimpleJobPosting record.

    RSC embeds the payload as a JSON string inside a JS string, so every
    quote arrives as a literal backslash-quote. The fixtures reproduce that
    exactly, because the escaping is what the regexes actually see.
    """
    return (
        r'\"__typename\":\"SimpleJobPosting\",'
        rf'\"id\":\"{job_id}\",'
        f'{extra_before_name}'
        rf'\"name\":\"{name}\"'
        f'{tail}'
    )


def _wrap(*postings: str) -> str:
    """Wrap postings in the self.__next_f.push([...]) envelope RedRover uses."""
    body = ",".join(f"{{{p}}}" for p in postings)
    return f'<html><body><script>self.__next_f.push([1,"[{body}]"])</script></body></html>'


class TestExternalIdRegression:
    """The exact 2026-12-04 break: a new field between `id` and `name`."""

    def test_external_id_between_id_and_name_still_parses(self):
        html = _wrap(
            _posting(
                "219778",
                "ACDA National Conference - Chaperone",
                extra_before_name=r'\"externalId\":\"RR-219778\",',
            )
        )
        listings = _scraper()._parse_rsc(html)
        assert [l.title for l in listings] == ["ACDA National Conference - Chaperone"]
        assert listings[0].url.endswith("/opening/219778")

    def test_several_unknown_fields_between_id_and_name(self):
        """Tolerance is general, not a one-off patch for `externalId`."""
        html = _wrap(
            _posting(
                "100",
                "Assistant Principal",
                extra_before_name=(
                    r'\"externalId\":\"RR-100\",'
                    r'\"somethingNew\":\"whatever\",'
                    r'\"anotherField\":null,'
                ),
            )
        )
        listings = _scraper()._parse_rsc(html)
        assert [l.title for l in listings] == ["Assistant Principal"]

    def test_legacy_adjacent_id_name_shape_still_parses(self):
        """Older payloads (no externalId) must keep working."""
        html = _wrap(_posting("55", "Math Teacher"))
        listings = _scraper()._parse_rsc(html)
        assert [l.title for l in listings] == ["Math Teacher"]


class TestPostingIdentity:
    def test_duplicate_titles_are_not_collapsed(self):
        """Districts really do post several openings with identical titles.

        Dedup keys on posting id; keying on title under-reported every
        district that posts more than one "Paraeducator".
        """
        html = _wrap(
            _posting("1", "Paraeducator"),
            _posting("2", "Paraeducator"),
            _posting("3", "Paraeducator"),
        )
        listings = _scraper()._parse_rsc(html)
        assert len(listings) == 3
        assert {l.url for l in listings} == {
            "https://jobs.redroverk12.com/org/newtrierjobs/opening/1",
            "https://jobs.redroverk12.com/org/newtrierjobs/opening/2",
            "https://jobs.redroverk12.com/org/newtrierjobs/opening/3",
        }

    def test_repeated_same_id_is_deduped(self):
        html = _wrap(_posting("7", "Counselor"), _posting("7", "Counselor"))
        assert len(_scraper()._parse_rsc(html)) == 1

    def test_category_objects_are_not_mistaken_for_postings(self):
        """`SimpleJobPostingCategory` shares a prefix with `SimpleJobPosting`.

        The org's category list contains many of them; counting them as
        postings would invent jobs that don't exist.
        """
        categories = (
            r'{\"__typename\":\"SimpleJobPostingCategory\",'
            r'\"id\":\"5865\",\"name\":\"High School Teaching\"},'
            r'{\"__typename\":\"SimpleJobPostingCategory\",'
            r'\"id\":\"5867\",\"name\":\"Administration\"},'
        )
        html = (
            '<html><body><script>self.__next_f.push([1,"['
            + categories
            + "{"
            + _posting("900", "Director of Curriculum")
            + '}]"])</script></body></html>'
        )
        listings = _scraper()._parse_rsc(html)
        assert [l.title for l in listings] == ["Director of Curriculum"]


class TestPostedDate:
    """A "newly posted" digest is only as good as posted_date."""

    def test_active_public_date_is_used(self):
        html = _wrap(
            _posting(
                "11",
                "Dean of Students",
                tail=r',\"activePublicOnDateUtc\":\"2026-12-04T16:35:12.9020674Z\"',
            )
        )
        listings = _scraper()._parse_rsc(html)
        assert listings[0].posted_date == "2026-12-04"

    def test_internal_date_used_when_public_date_absent(self):
        html = _wrap(
            _posting(
                "12",
                "Dean of Students",
                tail=r',\"activePublicOnDateUtc\":null'
                r',\"activeInternalOnDateUtc\":\"2026-12-01T09:00:00.0000000Z\"',
            )
        )
        listings = _scraper()._parse_rsc(html)
        assert listings[0].posted_date == "2026-12-01"

    def test_missing_date_is_not_fatal(self):
        html = _wrap(_posting("13", "Dean of Students"))
        listings = _scraper()._parse_rsc(html)
        assert len(listings) == 1
        assert not listings[0].posted_date
