"""jobsweep/config.py -- registry integrity and the region filter.

The config layer decides *what gets scraped*. The failure that matters here
is not a crash: it is a silently wrong district list. A blank region filter
that quietly means "all 63 districts", a district whose URL points at a city
website instead of a school district, two districts sharing a name (which
collapses their state keys) -- those all produce a digest that looks fine and
is wrong.
"""

from __future__ import annotations

import pytest

from jobsweep import config as jobsweep_config


# ---------------------------------------------------------------------------
# TARGET_REGIONS
# ---------------------------------------------------------------------------

def test_target_regions_is_a_tuple_of_clean_strings():
    regions = jobsweep_config.TARGET_REGIONS
    assert isinstance(regions, tuple), "TARGET_REGIONS must be an immutable tuple"
    assert regions, "TARGET_REGIONS must not be empty"
    for region in regions:
        assert isinstance(region, str) and region.strip(), f"bad region entry: {region!r}"
        assert region == region.strip(), f"region has stray whitespace: {region!r}"


def test_target_regions_has_no_duplicates():
    regions = jobsweep_config.TARGET_REGIONS
    assert len(set(regions)) == len(regions), f"duplicate regions: {regions}"


def test_target_regions_is_immutable():
    """A module-level mutable default is a cross-run contamination bug."""
    with pytest.raises((TypeError, AttributeError)):
        jobsweep_config.TARGET_REGIONS[0] = "mutated"  # type: ignore[index]


# ---------------------------------------------------------------------------
# load_districts
# ---------------------------------------------------------------------------

def test_load_districts_returns_dicts_with_names():
    districts = jobsweep_config.load_districts()
    assert isinstance(districts, list)
    assert districts, "load_districts() returned nothing -- the pipeline would scrape zero districts"
    for district in districts:
        assert isinstance(district, dict), f"not a dict: {district!r}"
        name = district.get("name")
        assert isinstance(name, str) and name.strip(), f"district missing a usable name: {district!r}"


def test_district_names_are_unique():
    """Duplicate names collide in the state file and in --districts."""
    names = [d["name"] for d in jobsweep_config.load_districts()]
    duplicates = {n for n in names if names.count(n) > 1}
    assert not duplicates, f"duplicate district names: {sorted(duplicates)}"


def test_every_district_region_is_a_target_region():
    bad = [
        (d["name"], d.get("region"))
        for d in jobsweep_config.load_districts()
        if d.get("region") not in jobsweep_config.TARGET_REGIONS
    ]
    assert not bad, f"districts loaded whose region is not in TARGET_REGIONS: {bad}"


def test_every_district_has_an_absolute_http_url():
    bad = []
    for district in jobsweep_config.load_districts():
        url = district.get("url")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            bad.append((district.get("name"), url))
    assert not bad, f"districts with unusable URLs: {bad}"


def test_every_district_scraper_is_known_to_the_registry():
    """An unknown scraper name silently degrades to generic_html, which
    usually scrapes nothing -- a zero-jobs district that looks healthy."""
    from scrapers.registry import _SCRAPER_MAP

    bad = [
        (d["name"], d.get("scraper"))
        for d in jobsweep_config.load_districts()
        if d.get("scraper") not in _SCRAPER_MAP
    ]
    assert not bad, f"districts referencing unknown scrapers: {bad}"


def test_unknown_region_yields_no_districts():
    assert jobsweep_config.load_districts(regions=("Atlantis Unified",)) == []


def test_empty_region_filter_does_not_silently_mean_everything():
    """A typo that empties the region list must not trigger a full harvest."""
    result = jobsweep_config.load_districts(regions=())
    assert result == [], (
        "load_districts(regions=()) returned "
        f"{len(result)} districts -- an empty filter must select nothing, not everything"
    )


def test_single_region_filter_returns_only_that_region():
    region = jobsweep_config.TARGET_REGIONS[0]
    subset = jobsweep_config.load_districts(regions=(region,))
    assert subset, f"no districts found for region {region!r}"
    assert all(d.get("region") == region for d in subset)
    assert len(subset) <= len(jobsweep_config.load_districts())


def test_unknown_region_mixed_with_a_real_one_still_returns_the_real_one():
    region = jobsweep_config.TARGET_REGIONS[0]
    mixed = jobsweep_config.load_districts(regions=(region, "Atlantis Unified"))
    only_real = jobsweep_config.load_districts(regions=(region,))
    assert [d["name"] for d in mixed] == [d["name"] for d in only_real]


def test_load_districts_returns_fresh_copies():
    """Callers mutate district dicts (adding timing, error state). If the
    loader hands out the cached registry objects, run N poisons run N+1."""
    first = jobsweep_config.load_districts()
    first[0]["name"] = "MUTATED BY TEST"
    first[0]["injected"] = True
    second = jobsweep_config.load_districts()
    assert second[0].get("name") != "MUTATED BY TEST"
    assert "injected" not in second[0]


def test_load_districts_order_is_deterministic():
    assert [d["name"] for d in jobsweep_config.load_districts()] == [
        d["name"] for d in jobsweep_config.load_districts()
    ]


def test_load_districts_accepts_a_list_as_well_as_a_tuple():
    """argparse and callers hand over lists; the signature says tuple."""
    region = jobsweep_config.TARGET_REGIONS[0]
    assert [d["name"] for d in jobsweep_config.load_districts(regions=[region])] == [
        d["name"] for d in jobsweep_config.load_districts(regions=(region,))
    ]


@pytest.mark.parametrize("hostile", [None, "", "Denver Metro", 0, object()])
def test_load_districts_never_explodes_on_hostile_region_arguments(hostile):
    """A bad --regions value should raise a clear error or return nothing --
    never a stack trace from deep inside yaml parsing, and never everything.

    Note a bare string is iterable: ``regions="Denver Metro"`` must not be
    treated as 12 one-character regions, and must not fall through to 'all'.
    """
    try:
        result = jobsweep_config.load_districts(regions=hostile)
    except (TypeError, ValueError):
        return
    assert isinstance(result, list)
    if hostile == "Denver Metro":
        assert all(d.get("region") == "Denver Metro" for d in result)
    else:
        assert result == [], f"hostile regions={hostile!r} selected {len(result)} districts"


# ---------------------------------------------------------------------------
# load_scraping_settings
# ---------------------------------------------------------------------------

def test_load_scraping_settings_returns_a_usable_dict():
    settings = jobsweep_config.load_scraping_settings()
    assert isinstance(settings, dict) and settings, "scraping settings must not be empty"
    assert all(isinstance(k, str) for k in settings), "all setting keys must be strings"
    none_valued = [k for k, v in settings.items() if v is None]
    assert not none_valued, f"settings with None values will break scrapers: {none_valued}"


def test_timeout_and_retry_settings_are_sane():
    settings = jobsweep_config.load_scraping_settings()
    for key, value in settings.items():
        low = key.lower()
        if "timeout" in low and isinstance(value, (int, float)) and not isinstance(value, bool):
            assert value > 0, f"{key}={value} -- a non-positive timeout means instant failure"
            assert value <= 600, f"{key}={value} -- a timeout this long can hang the daily run"
        if "retr" in low and isinstance(value, (int, float)) and not isinstance(value, bool):
            assert 0 <= value <= 10, f"{key}={value} -- retry count out of sane range"
        if "delay" in low and isinstance(value, (int, float)) and not isinstance(value, bool):
            assert 0 <= value <= 60, f"{key}={value} -- per-request delay out of sane range"


def test_load_scraping_settings_returns_fresh_copies():
    first = jobsweep_config.load_scraping_settings()
    first["request_timeout_seconds"] = -999
    first["injected"] = True
    second = jobsweep_config.load_scraping_settings()
    assert second.get("request_timeout_seconds") != -999
    assert "injected" not in second
