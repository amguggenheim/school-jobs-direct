"""A paginated scrape that stops early must fail, never pass off a partial list.

A partial list returned as success reads as "these are all the openings" and,
since the recovery layer, would overwrite the district's last good snapshot.
"""

from __future__ import annotations

import pytest

from scrapers.base import ScraperBlocked


class _Resp:
    def __init__(self, data):
        self.data = data

    def close(self):
        pass


def _scraper(cls, **cfg):
    return cls({"name": "Test SD", "url": cfg.pop("url", "https://example.test/"), **cfg}, {})


def _wire(monkeypatch, scraper, method, pages):
    """Each call returns the next page; an Exception instance is raised."""
    it = iter(pages)

    def fake(*a, **k):
        item = next(it)
        if isinstance(item, Exception):
            raise item
        return _Resp(item)

    monkeypatch.setattr(scraper, method, fake)
    monkeypatch.setattr(scraper, "_safe_json", lambda resp: resp.data)


# ---- SchoolSpring --------------------------------------------------------

def _ss_page(start, n, total):
    return {"success": True, "value": {"totalRecords": total, "jobsList": [
        {"jobId": str(i), "title": f"Job {i}"} for i in range(start, start + n)]}}


def test_schoolspring_mid_pagination_error_fails(monkeypatch):
    from scrapers.schoolspring import SchoolSpringScraper
    s = _scraper(SchoolSpringScraper)
    _wire(monkeypatch, s, "_get", [_ss_page(0, 100, 250), RuntimeError("connection reset")])
    with pytest.raises(ScraperBlocked, match="ended early: 100 of 250"):
        s._fetch_via_api()
    assert s.reported_total == 250


def test_schoolspring_complete_pagination_passes(monkeypatch):
    from scrapers.schoolspring import SchoolSpringScraper
    s = _scraper(SchoolSpringScraper)
    _wire(monkeypatch, s, "_get", [_ss_page(0, 100, 130), _ss_page(100, 30, 130)])
    assert len(s._fetch_via_api()) == 130
    assert s.reported_total == 130


def test_schoolspring_counts_skipped_rows(monkeypatch):
    from scrapers.schoolspring import SchoolSpringScraper
    s = _scraper(SchoolSpringScraper)
    page = _ss_page(0, 3, 4)
    page["value"]["jobsList"].append({"jobId": "", "title": "No id"})
    _wire(monkeypatch, s, "_get", [page])
    assert len(s._fetch_via_api()) == 3
    assert s.skip_counts == {"row missing title or id": 1}


# ---- Workday ------------------------------------------------------------

def _wd_page(start, n, total):
    return {"total": total, "jobPostings": [
        {"title": f"Job {i}", "externalPath": f"/job/{i}"} for i in range(start, start + n)]}


def test_workday_mid_pagination_error_fails(monkeypatch):
    from scrapers.workday import WorkdayScraper
    s = _scraper(WorkdayScraper, url="https://x.wd5.myworkdayjobs.com/en-US/careers")
    _wire(monkeypatch, s, "_post", [_wd_page(0, 20, 60), RuntimeError("500")])
    with pytest.raises(ScraperBlocked, match="ended early: 20 of 60"):
        s._fetch_from_api("https://x.test/api", "https://x.test", "/careers")


def test_workday_complete_pagination_passes(monkeypatch):
    from scrapers.workday import WorkdayScraper
    s = _scraper(WorkdayScraper, url="https://x.wd5.myworkdayjobs.com/en-US/careers")
    _wire(monkeypatch, s, "_post", [_wd_page(0, 20, 30), _wd_page(20, 10, 0)])
    assert len(s._fetch_from_api("https://x.test/api", "https://x.test", "/careers")) == 30
    assert s.reported_total == 30


# ---- Oracle HCM ---------------------------------------------------------

def _or_page(start, n, total):
    return {"items": [{"TotalJobsCount": total, "requisitionList": [
        {"Id": str(i), "Title": f"Job {i}"} for i in range(start, start + n)]}]}


def test_oracle_mid_pagination_error_fails(monkeypatch):
    from scrapers.oracle_hcm import OracleHCMScraper
    s = _scraper(OracleHCMScraper, url="https://x.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1")
    _wire(monkeypatch, s, "_get", [_or_page(0, 25, 80), RuntimeError("timeout")])
    with pytest.raises(ScraperBlocked, match="ended early: 25 of 80"):
        s._fetch_from_api("https://x.test/api", "CX_1", "https://x.test", "/sites/CX_1")


def test_oracle_complete_pagination_passes(monkeypatch):
    from scrapers.oracle_hcm import OracleHCMScraper
    s = _scraper(OracleHCMScraper, url="https://x.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1")
    _wire(monkeypatch, s, "_get", [_or_page(0, 25, 30), _or_page(25, 5, 30)])
    assert len(s._fetch_from_api("https://x.test/api", "CX_1", "https://x.test", "/sites/CX_1")) == 30


# ---- Taleo --------------------------------------------------------------
#
# Live-measured CPS shape (Dec 2026): the board reports totalCount 925 but
# serves 840 rows — pages 1-27 full at 25, then short tail pages
# (23/25/25/20/20/7/22/17/6), final page empty. Ascending and descending
# walks return the identical 840 ids, so the shortfall is the board's own
# serving, not the walk: short pages must NOT stop pagination, only an empty
# page (or the reported-total page estimate) does.

def _taleo_page(start, n, total):
    return {"pagingData": {"totalCount": total, "pageSize": 25},
            "requisitionList": [
                {"contestNo": str(i), "column": [f"Job {i}"],
                 "linkedColumn": 0, "locationsColumns": []}
                for i in range(start, start + n)]}


def _taleo_scraper(monkeypatch):
    from scrapers.taleo import TaleoScraper
    return _scraper(TaleoScraper,
                    url="https://x.taleo.net/careersection/3/jobsearch.ftl?portal=1234567890")


def test_taleo_short_tail_pages_walked_to_empty(monkeypatch):
    s = _taleo_scraper(monkeypatch)
    sizes = [25] * 27 + [23, 25, 25, 20, 20, 7, 22, 17, 6]
    pages = []
    start = 0
    for n in sizes:
        pages.append(_taleo_page(start, n, 925))
        start += n
    pages.append(_taleo_page(start, 0, 925))  # empty final page ends the walk
    _wire(monkeypatch, s, "_post", pages)
    listings = s.fetch_listings()
    assert len(listings) == 840
    assert s.reported_total == 925


def test_taleo_mid_pagination_error_fails(monkeypatch):
    s = _taleo_scraper(monkeypatch)
    _wire(monkeypatch, s, "_post",
          [_taleo_page(0, 25, 925), RuntimeError("connection reset")])
    with pytest.raises(ScraperBlocked, match="page 2 failed"):
        s.fetch_listings()


def test_taleo_below_truncation_ratio_fails(monkeypatch):
    s = _taleo_scraper(monkeypatch)
    _wire(monkeypatch, s, "_post",
          [_taleo_page(0, 25, 925), _taleo_page(25, 25, 925),
           _taleo_page(50, 0, 925)])
    with pytest.raises(ScraperBlocked, match="pagination incomplete: 50 of 925"):
        s.fetch_listings()
