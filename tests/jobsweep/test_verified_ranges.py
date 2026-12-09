"""Verified posting ranges: URL+title keying, never title alone.

Dec 9, 2026: the hand-entered (district, title) ranges lived in Python
and would have attached a December figure to any future repost of the
same title. They now live in data/verified_posting_ranges.json, keyed by
the posting's normalized URL plus its title. The COORDINATOR, SCHOOL
CLIMATE DEVELOPMENT figure ($56,505, inferred from a misprinted
"$56-505") was removed, and the BVSD Testing Coordinator entry was
dropped — no URL is recoverable for it.
"""

from __future__ import annotations

from pathlib import Path

from jobsweep.salary_caches import (
    DEFAULT_VERIFIED_RANGES_PATH,
    load_verified_ranges,
    normalize_posting_url,
    verified_range_for,
)
from jobsweep.salary_lookup import enrich_listing, resolve_chain
from storage.models import JobListing

_DCSD_DEAN_URL = (
    "https://dcsd.wd5.myworkdayjobs.com/en-US/DCSD/job/"
    "Castle-View-High-School/Dean---High-School_Req-00083532"
)
_DPS_CLIMATE_URL = (
    "https://esgj.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/"
    "sites/CX_1001/job/82460"
)

_RANGES = [
    {
        "url": _DCSD_DEAN_URL,
        "district": "Douglas County School District",
        "title": "Dean - High School",
        "min": 56366.0, "max": 119121.0, "period": "year",
        "captured": "2026-12-07", "source": "detail page",
    },
]


def test_normalize_posting_url_lowercases_host_and_strips_tracking():
    url = (
        "https://DCSd.WD5.MyWorkdayJobs.com/en-US/DCSD/job/X_Req-1"
        "?utm_source=google&gclid=abc&JobID=42"
    )
    assert normalize_posting_url(url) == (
        "https://dcsd.wd5.myworkdayjobs.com/en-US/DCSD/job/X_Req-1?JobID=42"
    )


def test_normalize_posting_url_keeps_id_params_and_path_case():
    # The Oracle job id is the posting's identity: stripping it would
    # merge every DPS posting into one.
    assert normalize_posting_url(
        "https://esgj.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/"
        "sites/CX_1001/job/82217"
    ) == (
        "https://esgj.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/"
        "sites/CX_1001/job/82217"
    )
    assert normalize_posting_url("") == ""
    assert normalize_posting_url(None) == ""


def test_verified_range_matches_url_and_title():
    entry = verified_range_for(
        _DCSD_DEAN_URL, "Dean - High School", _RANGES)
    assert entry is not None
    assert entry["min"] == 56366.0 and entry["max"] == 119121.0
    # A tracking parameter on the fetched URL still matches: it is the
    # same posting.
    assert verified_range_for(
        _DCSD_DEAN_URL + "?utm_source=google", "Dean - High School",
        _RANGES) is not None


def test_verified_range_never_matches_title_alone():
    # DPS reposts "DIRECTOR, SPECIAL EDUCATION" next year with a new
    # range: same title, different URL — the December figure must not
    # attach to it.
    assert verified_range_for(
        "https://dcsd.wd5.myworkdayjobs.com/en-US/DCSD/job/Other/Dean---High-School_Req-99999999",
        "Dean - High School", _RANGES) is None
    # Same URL, different title: also no match — the title is the second
    # check, not decoration.
    assert verified_range_for(
        _DCSD_DEAN_URL, "Director - Planning", _RANGES) is None
    assert verified_range_for(None, "Dean - High School", _RANGES) is None
    assert verified_range_for(_DCSD_DEAN_URL, "", _RANGES) is None


def test_verified_ranges_file_has_twelve_entries_and_no_inference():
    ranges = load_verified_ranges()
    assert len(ranges) == 12
    for entry in ranges:
        assert entry["url"] and entry["district"] and entry["title"]
        assert entry["min"] is not None and entry["max"] is not None
        assert entry["period"] and entry["captured"] and entry["source"]
    titles = [entry["title"] for entry in ranges]
    urls = [entry["url"] for entry in ranges]
    # The inferred $56,505 figure is gone: no climate-development entry.
    assert "COORDINATOR, SCHOOL CLIMATE DEVELOPMENT" not in titles
    assert not any("/job/82460" in url for url in urls)
    # The BVSD Testing Coordinator entry is gone: no URL was recoverable.
    assert "Testing Coordinator" not in titles
    # Every entry's URL is distinct: one range per posting.
    assert len(set(map(normalize_posting_url, urls))) == 12


def test_chain_applies_verified_range_and_leaves_climate_blank():
    # Through the single chain (the backfill is deleted; enrichment runs
    # this step): the verified DCSD posting gets its range as a
    # posting-stated figure; the climate-development posting (inferred
    # $56,505 removed) resolves to nothing.
    ranges = load_verified_ranges()
    resolution, grade_used, via = resolve_chain(
        district="Douglas County School District",
        title="Dean - High School", url=_DCSD_DEAN_URL,
        verified_ranges=ranges, cache=None)
    assert via == "verified"
    assert grade_used is None
    assert resolution is not None
    assert resolution.min == 56366.0 and resolution.max == 119121.0
    assert resolution.basis == ""
    assert "Req-00083532" in resolution.source
    assert resolve_chain(
        district="Denver Public Schools",
        title="COORDINATOR, SCHOOL CLIMATE DEVELOPMENT",
        url=_DPS_CLIMATE_URL, verified_ranges=ranges,
        cache=None) == (None, None, None)


def test_enrich_listing_applies_verified_range():
    # End to end through enrichment: a blank DCSD Dean posting resolves
    # from the verified range, with no grade attached (the figure is the
    # posting's own words, not a schedule lookup).
    job = JobListing(
        district="Douglas County School District",
        title="Dean - High School", url=_DCSD_DEAN_URL)
    stats = enrich_listing(job, None, None, None, load_verified_ranges())
    assert stats == {"graded": False, "resolved": True, "basis": ""}
    assert job.salary_min == 56366.0 and job.salary_max == 119121.0
    assert job.pay_grade in (None, "")
    assert job.salary_basis == ""


def test_verified_ranges_default_path_is_the_checked_in_file():
    assert DEFAULT_VERIFIED_RANGES_PATH == (
        Path(__file__).resolve().parents[2] / "data" / "verified_posting_ranges.json"
    )
    assert DEFAULT_VERIFIED_RANGES_PATH.exists()
