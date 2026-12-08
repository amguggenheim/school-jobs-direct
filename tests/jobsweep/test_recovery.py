"""Failed-district retry, last-good snapshots, stale carry-forward, skip ledger."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from storage.models import JobListing

import jobsweep.recovery as rec
from jobsweep.scrape import DistrictResult, SweepResult


def _job(title="Assistant Principal", district="Alpha SD", job_id="1"):
    return JobListing(district=district, title=title, url=f"https://x.test/{job_id}", job_id=job_id)


def test_snapshot_roundtrip_carries_forward_marked_stale(tmp_path):
    first = SweepResult(jobs_by_district={"Alpha SD": [_job(), _job("Dean", job_id="2")]})
    assert rec.save_snapshots(first, tmp_path) == 1
    later = SweepResult(districts_failed=[("Alpha SD", "ScraperBlocked: 429")])
    carried = rec.carry_forward(later, tmp_path)
    assert carried == {"Alpha SD": 2}
    assert {j.title for j in later.jobs} == {"Assistant Principal", "Dean"}
    assert all(getattr(j, "stale_since", None) for j in later.jobs)
    assert any("Carried forward" in n for n in later.notes)


def test_old_snapshot_is_not_carried(tmp_path):
    rec.save_snapshots(SweepResult(jobs_by_district={"Alpha SD": [_job()]}), tmp_path)
    later = SweepResult(districts_failed=[("Alpha SD", "x")])
    future = datetime.now(timezone.utc) + timedelta(days=rec.MAX_SNAPSHOT_AGE_DAYS + 2)
    assert rec.carry_forward(later, tmp_path, now=future) == {}
    assert later.jobs == []


def test_snapshot_older_than_60_days_still_carried(tmp_path):
    """Aaron, 2026-12-07: a posting older than 60 days stays included. The
    carry-forward cap is 90 days, so a district whose scrape has failed
    for two months still shows its last-good postings."""
    rec.save_snapshots(SweepResult(jobs_by_district={"Alpha SD": [_job()]}), tmp_path)
    later = SweepResult(districts_failed=[("Alpha SD", "x")])
    future = datetime.now(timezone.utc) + timedelta(days=60)
    assert rec.carry_forward(later, tmp_path, now=future) == {"Alpha SD": 1}
    assert len(later.jobs) == 1


def test_snapshot_older_than_90_days_is_not_carried(tmp_path):
    """The cap stays: a snapshot from over a quarter ago is stale data,
    not a live board."""
    rec.save_snapshots(SweepResult(jobs_by_district={"Alpha SD": [_job()]}), tmp_path)
    later = SweepResult(districts_failed=[("Alpha SD", "x")])
    future = datetime.now(timezone.utc) + timedelta(days=100)
    assert rec.carry_forward(later, tmp_path, now=future) == {}
    assert later.jobs == []


def test_board_that_emptied_does_not_resurrect_old_jobs(tmp_path):
    rec.save_snapshots(SweepResult(jobs_by_district={"Alpha SD": [_job()]}), tmp_path)
    # Next run: scraped cleanly, zero postings -> empty snapshot replaces old one.
    rec.save_snapshots(SweepResult(jobs_by_district={"Alpha SD": []}), tmp_path)
    later = SweepResult(districts_failed=[("Alpha SD", "x")])
    assert rec.carry_forward(later, tmp_path) == {}
    assert any("had no postings" in n for n in later.notes)


def test_no_snapshot_no_carry(tmp_path):
    later = SweepResult(districts_failed=[("Never Seen SD", "x")])
    assert rec.carry_forward(later, tmp_path) == {}


def test_corrupt_snapshot_does_not_crash(tmp_path):
    (tmp_path / "alpha-sd.json").write_text("{not json")
    later = SweepResult(districts_failed=[("Alpha SD", "x")])
    assert rec.carry_forward(later, tmp_path) == {}


def test_retry_recovers_and_clears_failure(monkeypatch):
    monkeypatch.setattr(rec, "scrape_district",
                        lambda d, s, t: DistrictResult(name=d["name"], jobs=[_job()]))
    result = SweepResult(districts_failed=[("Alpha SD", "timeout"), ("Beta SD", "x")],
                         abandoned=["Alpha SD"], districts_ok=5)
    districts = [{"name": "Alpha SD"}, {"name": "Beta SD"}, {"name": "Gamma SD"}]
    recovered = rec.retry_failed(result, districts, {}, 30)
    assert recovered == ["Alpha SD", "Beta SD"]
    assert result.districts_failed == [] and result.abandoned == []
    assert result.districts_ok == 7 and len(result.jobs) == 2
    assert set(result.jobs_by_district) == {"Alpha SD", "Beta SD"}


def test_retry_failure_keeps_district_failed(monkeypatch):
    monkeypatch.setattr(rec, "scrape_district",
                        lambda d, s, t: DistrictResult(name=d["name"], error="blocked again"))
    result = SweepResult(districts_failed=[("Alpha SD", "blocked")])
    assert rec.retry_failed(result, [{"name": "Alpha SD"}], {}, 30) == []
    assert result.districts_failed == [("Alpha SD", "blocked")]


def test_failed_entry_shapes_never_crash():
    for entry in [("A", "x"), ["A", "x"], {"district": "A"}, "A"]:
        assert rec._failed_name(entry) == "A"


def test_stale_jobs_are_recognised():
    from jobsweep.run import _is_stale
    job = _job()
    assert not _is_stale(job)
    job.stale_since = "2026-12-01T00:00:00+00:00"
    assert _is_stale(job)
    assert _is_stale({"stale_since": "x"}) and not _is_stale({"title": "y"})


def test_skip_ledger_counts_and_samples():
    from scrapers.taleo import TaleoScraper
    s = TaleoScraper({"name": "CPS", "url": "https://example.test/careersection/3/jobsearch.ftl"}, {})
    for i in range(8):
        s._note_skip("unparseable row", {"row": i})
    s._note_skip("duplicate job id", "ignored sample")
    assert s.skip_counts == {"unparseable row": 8, "duplicate job id": 1}
    assert len(s.skip_samples) == 5 and all("unparseable" in x for x in s.skip_samples)


def test_record_carries_stale_since():
    from jobsweep.export import make_record
    from jobsweep.render import RunMeta
    job = _job()
    job.stale_since = "2026-12-01T00:00:00+00:00"
    rec_ = make_record(job, {"bucket": "school_admin", "reason": "x"}, "in", True, "ap", RunMeta())
    assert rec_["stale_since"] == "2026-12-01T00:00:00+00:00"
