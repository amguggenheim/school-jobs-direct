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

import json
from pathlib import Path

from jobsweep.backfill_salaries import backfill
from jobsweep.salary_caches import (
    DEFAULT_VERIFIED_RANGES_PATH,
    load_verified_ranges,
    normalize_posting_url,
    verified_range_for,
)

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


def test_backfill_applies_verified_range_and_leaves_climate_blank(tmp_path):
    # End to end through backfill(): the verified DCSD posting gets its
    # range; the climate-development posting (inferred $56,505 removed)
    # stays blank.
    sweep = {
        "schema_version": 1,
        "run": {"started_at": None, "finished_at": None,
                "total_scraped": 2, "total_kept_in_scope": 2, "total_new": 0,
                "area_unknown_count": 0, "notes": []},
        "districts": [],
        "target_matches": [
            {
                "district": "Douglas County School District",
                "title": "Dean - High School",
                "url": _DCSD_DEAN_URL,
                "location": "Castle View High School",
                "area": "Castle View High School", "area_unknown": False,
                "school": "Castle View High School",
                "posted_date": "2026-12-01",
                "salary": None, "salary_min": None, "salary_max": None,
                "salary_period": None, "pay_grade": None,
                "salary_source": None, "salary_basis": "",
                "salary_resolved": False,
                "bucket": "district_admin", "filter_reason": "",
                "target_match": True, "target_reason": "",
                "family": "assistant_principal", "is_new": False,
                "stale_since": None, "grade_level": "unknown",
                "grade_note": "", "region": "Denver Metro",
            },
        ],
        "other_leadership": [
            {
                "district": "Denver Public Schools",
                "title": "COORDINATOR, SCHOOL CLIMATE DEVELOPMENT",
                "url": _DPS_CLIMATE_URL,
                "location": "Emily Griffith Campus",
                "area": "Emily Griffith Campus", "area_unknown": False,
                "school": None, "posted_date": "2026-07-20",
                "salary": None, "salary_min": None, "salary_max": None,
                "salary_period": None, "pay_grade": None,
                "salary_source": None, "salary_basis": "",
                "salary_resolved": False,
                "bucket": "district_admin",
                "filter_reason": "'coordinator' of 'school climate'",
                "target_match": False,
                "target_reason": "leadership role outside your target list",
                "family": None, "is_new": False, "stale_since": None,
                "grade_level": "unknown", "grade_note": "",
                "region": "Denver Metro",
            },
        ],
        "dropped": [],
        "out_of_area": [],
        "out_of_area_jobs": [],
    }
    sweep_json = tmp_path / "latest.json"
    sweep_json.write_text(json.dumps(sweep), encoding="utf-8")
    stats = backfill(sweep_json)
    assert stats["stated_range"] == 1
    data = json.loads(sweep_json.read_text(encoding="utf-8"))
    dean = data["target_matches"][0]
    assert dean["salary_min"] == 56366.0 and dean["salary_max"] == 119121.0
    climate = data["other_leadership"][0]
    assert climate["salary_min"] is None and climate["salary"] is None


def test_verified_ranges_default_path_is_the_checked_in_file():
    assert DEFAULT_VERIFIED_RANGES_PATH == (
        Path(__file__).resolve().parents[2] / "data" / "verified_posting_ranges.json"
    )
    assert DEFAULT_VERIFIED_RANGES_PATH.exists()
