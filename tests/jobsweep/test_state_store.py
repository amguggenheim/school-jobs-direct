"""jobsweep/state.py -- the only memory this pipeline has.

There is no database. This JSON file is the sole record of what the user has
already been shown. Two failure directions:

* Marking something seen that he never saw -> the posting is swallowed
  forever. Unrecoverable without hand-editing the file.
* Losing the file -> one noisy day. Annoying, not dangerous.

So every ambiguous case here must resolve toward "report it again".
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from jobsweep.state import SUSPECT_DROP_RATIO, STATE_VERSION, SeenStore
from tests.jobsweep.helpers import age_state_file, make_job, make_jobs, read_state_text


# ---------------------------------------------------------------------------
# filter_new must be read-only
# ---------------------------------------------------------------------------

def test_fresh_store_treats_everything_as_new(state_path):
    jobs = make_jobs(3)
    assert SeenStore(state_path).filter_new(jobs) == jobs


def test_filter_new_preserves_order_and_identity(state_path):
    jobs = make_jobs(5)
    result = SeenStore(state_path).filter_new(jobs)
    assert [id(j) for j in result] == [id(j) for j in jobs], "filter_new must return the same objects, in order"


def test_filter_new_does_not_write_state(state_path):
    """If filter_new persists anything, a crash between filtering and sending
    swallows the postings it just filtered."""
    store = SeenStore(state_path)
    store.commit(make_jobs(2))
    before = read_state_text(state_path)

    store.filter_new(make_jobs(5))

    assert read_state_text(state_path) == before, "filter_new mutated the state file"


def test_filter_new_is_repeatable(state_path):
    store = SeenStore(state_path)
    jobs = make_jobs(4)
    first = store.filter_new(jobs)
    second = store.filter_new(jobs)
    assert first == second, "filter_new is not idempotent -- it mutated in-memory state"


def test_filter_new_collapses_duplicates_inside_one_batch(state_path):
    """The same posting can appear twice in one scrape (paginated listing that
    repeats a row). The digest must show it once."""
    job = make_job(url="https://example.com/jobs/7")
    twin = make_job(url="https://example.com/jobs/7")
    result = SeenStore(state_path).filter_new([job, twin])
    assert len(result) == 1, f"duplicate posting reported {len(result)} times"


def test_filter_new_handles_empty_input(state_path):
    assert SeenStore(state_path).filter_new([]) == []


def test_filter_new_survives_jobs_missing_attributes(state_path):
    """A scraper bug can yield plain objects or dicts. Dropping them is fine;
    raising kills every district in the run."""
    class Partial:
        title = "Principal"

    store = SeenStore(state_path)
    good = make_job(url="https://example.com/jobs/ok")
    result = store.filter_new([good, Partial(), {"title": "Principal"}, None])
    assert good in result


# ---------------------------------------------------------------------------
# commit
# ---------------------------------------------------------------------------

def test_commit_then_filter_new_returns_nothing(state_path):
    store = SeenStore(state_path)
    jobs = make_jobs(3)
    store.commit(jobs)
    assert store.filter_new(jobs) == []


def test_commit_is_partial_safe(state_path):
    store = SeenStore(state_path)
    jobs = make_jobs(3)
    store.commit([jobs[0]])
    assert store.filter_new(jobs) == [jobs[1], jobs[2]]


def test_commit_persists_across_instances(state_path):
    jobs = make_jobs(3)
    SeenStore(state_path).commit(jobs)
    assert SeenStore(state_path).filter_new(jobs) == [], "state did not survive a new SeenStore"


def test_committing_twice_does_not_grow_the_store(state_path):
    store = SeenStore(state_path)
    jobs = make_jobs(10)
    store.commit(jobs)
    first_size = len(read_state_text(state_path))
    store.commit(jobs)
    second_size = len(read_state_text(state_path))
    assert second_size <= first_size * 1.1, (
        f"re-committing the same jobs grew the state file {first_size} -> {second_size}; "
        "the store is appending duplicates and will grow without bound"
    )
    assert store.filter_new(jobs) == []


def test_commit_of_empty_list_is_harmless(state_path):
    store = SeenStore(state_path)
    jobs = make_jobs(2)
    store.commit(jobs)
    store.commit([])
    assert store.filter_new(jobs) == [], "commit([]) wiped previously seen jobs"


def test_commit_leaves_no_temp_files_behind(state_path):
    """Atomic write = tmp + os.replace. A leftover tmp means the replace did
    not happen, or the tmp name collides between concurrent runs."""
    SeenStore(state_path).commit(make_jobs(3))
    leftovers = [
        p.name
        for p in Path(state_path).parent.iterdir()
        if p.name != Path(state_path).name and ("tmp" in p.name.lower() or p.name.endswith("~"))
    ]
    assert not leftovers, f"temp files left in the state directory: {leftovers}"


def test_committed_state_is_valid_json(state_path):
    SeenStore(state_path).commit(make_jobs(3))
    json.loads(read_state_text(state_path))  # raises if the write was not atomic/complete


def test_failed_replace_leaves_the_old_state_intact(state_path, monkeypatch):
    """The disk-full / permission-denied case. Losing the new jobs is
    acceptable; corrupting the record of 10,000 old ones is not."""
    store = SeenStore(state_path)
    original_jobs = make_jobs(5)
    store.commit(original_jobs)
    good_state = read_state_text(state_path)

    def _boom(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", _boom)
    monkeypatch.setattr(os, "rename", _boom, raising=False)

    try:
        store.commit(make_jobs(3, title="Dean"))
    except Exception:
        pass  # raising is fine; corrupting is not

    monkeypatch.undo()
    assert read_state_text(state_path) == good_state, "a failed write destroyed existing state"
    assert SeenStore(state_path).filter_new(original_jobs) == [], "old seen-state was lost"


def test_commit_to_an_unwritable_directory_does_not_silently_claim_success(tmp_path):
    """If the state cannot be written, the next run must still consider those
    jobs new. A swallowed write error means permanent loss."""
    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")

    locked_dir = tmp_path / "locked"
    locked_dir.mkdir()
    path = locked_dir / "seen.json"
    jobs = make_jobs(3)
    locked_dir.chmod(0o500)
    try:
        try:
            SeenStore(path).commit(jobs)
        except Exception:
            pass
        locked_dir.chmod(0o700)
        assert SeenStore(path).filter_new(jobs) == jobs, (
            "jobs were treated as seen even though the state file could not be written"
        )
    finally:
        locked_dir.chmod(0o700)


def test_state_path_in_a_missing_directory_either_creates_it_or_raises(tmp_path):
    path = tmp_path / "nope" / "deeper" / "seen.json"
    jobs = make_jobs(2)
    try:
        SeenStore(path).commit(jobs)
    except Exception:
        return  # a loud failure is acceptable
    assert SeenStore(path).filter_new(jobs) == [], (
        "commit() reported no error but nothing was persisted -- the next run will re-report, "
        "or worse, the implementation thinks it saved"
    )


@pytest.mark.parametrize("as_str", [True, False])
def test_accepts_both_str_and_path(tmp_path, as_str):
    path = tmp_path / "seen.json"
    jobs = make_jobs(2)
    store = SeenStore(str(path) if as_str else path)
    store.commit(jobs)
    assert store.filter_new(jobs) == []


def test_two_commits_in_the_same_second_both_stick(state_path):
    """A second run launched immediately must not overwrite the first's
    record just because their timestamps match."""
    store = SeenStore(state_path)
    first = make_jobs(2, title="Principal")
    second = make_jobs(2, title="Dean")
    for job in second:
        job.url = job.url + "?b"
    store.commit(first)
    store.commit(second)
    assert store.filter_new(first + second) == []


def test_future_timestamps_do_not_wipe_or_crash_the_store(state_path):
    """Clock skew (a container with a bad RTC, or an NTP step backwards)
    leaves timestamps in the future. That must not be treated as corruption
    and must not drop the seen-set."""
    store = SeenStore(state_path)
    jobs = make_jobs(3)
    store.commit(jobs)
    changed = age_state_file(state_path, days=-400)  # timestamps in the future
    if changed == 0:
        pytest.skip("state file carries no timestamps to skew")

    reopened = SeenStore(state_path)
    assert reopened.filter_new(jobs) == [], "future timestamps made the store forget everything"
    # A genuinely different posting -- its own URL, not a re-titled /jobs/0.
    fresh = [make_job(title="Dean", url="https://example.com/jobs/dean")]
    assert reopened.filter_new(fresh) == fresh


# ---------------------------------------------------------------------------
# job_key
# ---------------------------------------------------------------------------

def test_job_key_is_a_static_method():
    assert isinstance(SeenStore.__dict__.get("job_key"), staticmethod), (
        "job_key must be callable without an instance (the contract declares @staticmethod)"
    )


def test_job_key_is_a_nonempty_string():
    key = SeenStore.job_key(make_job())
    assert isinstance(key, str) and key.strip()


def test_job_key_is_stable_and_equal_for_equal_jobs():
    a = make_job(url="https://example.com/jobs/42")
    b = make_job(url="https://example.com/jobs/42")
    assert SeenStore.job_key(a) == SeenStore.job_key(a)
    assert SeenStore.job_key(a) == SeenStore.job_key(b)


def test_job_key_changes_with_the_url():
    a = make_job(url="https://example.com/jobs/1")
    b = make_job(url="https://example.com/jobs/2")
    assert SeenStore.job_key(a) != SeenStore.job_key(b)


def test_job_key_distinguishes_districts():
    """The same role posted by two districts is two jobs he cares about."""
    a = make_job(district="Cherry Creek School District", url="https://example.com/jobs/1")
    b = make_job(district="Denver Public Schools", url="https://example.com/jobs/1")
    assert SeenStore.job_key(a) != SeenStore.job_key(b)


def test_job_key_ignores_volatile_fields():
    """This is the subtle killer: if the key mixes in a field that changes
    after reporting (notified, last_seen, a re-scraped posted_date), every
    run re-reports every job -- or worse, the commit writes a key that the
    next run's filter_new can never match."""
    job = make_job(url="https://example.com/jobs/99", posted_date="2026-06-01")
    before = SeenStore.job_key(job)

    job.notified = True
    job.last_seen = "2026-06-14"
    job.first_seen = "2026-06-10"
    job.description_snippet = "Now with more detail scraped from the detail page"
    job.closing_date = "2026-07-01"
    job.posted_date = "2026-06-02"
    job.location = "Building 12"
    job.category = "Administration"

    assert SeenStore.job_key(job) == before, "job_key depends on a field that changes between runs"


def test_job_key_ignores_a_url_fragment():
    """A fragment never identifies a different posting. (artemis already
    canonicalizes this way -- see artemis.main._canonicalize_url.)"""
    plain = make_job(url="https://example.com/jobs/5")
    fragment = make_job(url="https://example.com/jobs/5#details")
    assert SeenStore.job_key(plain) == SeenStore.job_key(fragment)


def test_job_key_ignores_tracking_parameters():
    """ATS platforms append utm_* on some page paths. Without canonicalizing,
    the same posting re-reports every single day."""
    plain = make_job(url="https://example.com/jobs/5")
    tracked = make_job(url="https://example.com/jobs/5?utm_source=digest&utm_medium=email")
    assert SeenStore.job_key(plain) == SeenStore.job_key(tracked)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"url": None},
        {"url": ""},
        {"title": None},
        {"title": ""},
        {"district": ""},
        {"url": None, "title": None, "district": ""},
        {"url": "x" * 2000},
        {"title": "A" * 2000},
    ],
    ids=lambda k: ",".join(sorted(k)),
)
def test_job_key_survives_missing_fields(kwargs):
    key = SeenStore.job_key(make_job(**kwargs))
    assert isinstance(key, str), f"job_key returned {type(key)} for {kwargs}"


def test_job_key_does_not_raise_on_non_joblisting_objects():
    class Bare:
        pass

    for candidate in (Bare(), {"title": "Principal"}, None, "a string"):
        try:
            key = SeenStore.job_key(candidate)
        except Exception as exc:
            pytest.fail(f"job_key raised {type(exc).__name__} on {candidate!r}: {exc}")
        assert isinstance(key, str) or key is None


def test_job_keys_do_not_collide_across_a_thousand_jobs():
    jobs = make_jobs(1000)
    keys = {SeenStore.job_key(j) for j in jobs}
    assert len(keys) == 1000, f"{1000 - len(keys)} key collisions -- those postings would be swallowed"


def test_one_url_is_one_posting_even_if_the_title_was_edited():
    """The title is a *value*, not part of the identity.

    This replaces an earlier test that asserted the opposite, on the premise
    that AppliTrack re-uses one URL across several postings. That premise is
    false: ``scrapers/applitrack.py`` builds a unique
    ``default.aspx?AppliTrackJobId=<id>`` URL per posting and dedupes on that
    id before anything reaches this module, and no other scraper in the
    registry emits a shared URL either. The premise cost real false NEWs --
    34 of 50 districts are keyed on URL+title because AppliTrack never
    populates ``JobListing.job_id``, so any ATS appending a requisition
    number or a date to a title re-badged a posting the user had already
    read.
    """
    a = make_job(title="Principal", url="https://example.com/apply?AppliTrackJobId=7")
    b = make_job(title="Principal (Req 2291)", url="https://example.com/apply?AppliTrackJobId=7")
    assert SeenStore.job_key(a) == SeenStore.job_key(b), (
        "an edited title minted a second key -- the posting will re-badge NEW"
    )


# ---------------------------------------------------------------------------
# prune
# ---------------------------------------------------------------------------

def test_prune_keeps_fresh_entries_and_returns_zero(state_path):
    store = SeenStore(state_path)
    jobs = make_jobs(5)
    store.commit(jobs)
    removed = store.prune()
    assert isinstance(removed, int), f"prune must return an int, got {type(removed)}"
    assert removed == 0, f"prune() removed {removed} entries that were just committed"
    assert SeenStore(state_path).filter_new(jobs) == [], "prune dropped fresh entries"


def test_prune_removes_aged_entries(state_path):
    store = SeenStore(state_path)
    jobs = make_jobs(5)
    store.commit(jobs)
    changed = age_state_file(state_path, days=400)
    assert changed > 0, (
        "no timestamp-shaped values in the state file -- prune(older_than_days) "
        "cannot possibly work, and the file will grow forever"
    )

    store = SeenStore(state_path)
    removed = store.prune(older_than_days=120)
    assert removed > 0, "prune() did not remove 400-day-old entries"


def test_prune_with_a_huge_window_removes_nothing(state_path):
    store = SeenStore(state_path)
    jobs = make_jobs(3)
    store.commit(jobs)
    age_state_file(state_path, days=400)
    store = SeenStore(state_path)
    assert store.prune(older_than_days=100000) == 0


@pytest.mark.parametrize("window", [0, -1, 10**9, 0.5])
def test_prune_tolerates_odd_windows(state_path, window):
    store = SeenStore(state_path)
    store.commit(make_jobs(3))
    try:
        result = store.prune(older_than_days=window)
    except (ValueError, TypeError):
        return  # a loud rejection is fine
    assert isinstance(result, int)
    json.loads(read_state_text(state_path))  # still valid


def test_prune_on_a_missing_file_returns_zero(tmp_path):
    assert SeenStore(tmp_path / "never-written.json").prune() == 0


def test_prune_does_not_corrupt_the_file(state_path):
    store = SeenStore(state_path)
    keepers = make_jobs(3)
    store.commit(keepers)
    store.prune()
    json.loads(read_state_text(state_path))
    assert SeenStore(state_path).filter_new(keepers) == []


# ---------------------------------------------------------------------------
# Scale
# ---------------------------------------------------------------------------

def test_two_thousand_jobs_is_fast(state_path):
    jobs = make_jobs(2000)
    store = SeenStore(state_path)
    started = time.monotonic()
    new = store.filter_new(jobs)
    store.commit(new)
    store.filter_new(jobs)
    elapsed = time.monotonic() - started
    assert elapsed < 10.0, f"2000 jobs took {elapsed:.2f}s through the state store"


def test_filter_new_is_not_quadratic(state_path):
    """An O(n^2) membership scan is invisible at 50 jobs and fatal at 2000."""
    def _time_for(count):
        path = Path(state_path).with_name(f"seen-{count}.json")
        store = SeenStore(path)
        jobs = make_jobs(count)
        store.commit(jobs)
        store = SeenStore(path)
        started = time.monotonic()
        store.filter_new(jobs)
        return time.monotonic() - started + 1e-4

    small = _time_for(250)
    large = _time_for(2000)
    ratio = large / small
    assert ratio < 25, f"8x the jobs took {ratio:.1f}x the time -- filter_new looks quadratic"


# ---------------------------------------------------------------------------
# Local helpers: an independent version-1 key implementation
# ---------------------------------------------------------------------------
#
# Deliberately NOT imported from jobsweep.state. The migration tests below are
# only worth anything if the old key shape they write is reconstructed from the
# version-1 algorithm itself rather than from the shim that reads it -- a bug
# in the shim must show up as a failure here, not cancel itself out.

import hashlib  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402
from urllib.parse import urlsplit, urlunsplit  # noqa: E402


def _v1_key(job) -> str:
    """The key jobsweep/state.py version 1 would have written for ``job``."""
    def norm(value):
        return " ".join(str(value or "").split()).casefold()

    def canon(raw):
        text = str(raw or "").strip()
        if not text:
            return ""
        parts = urlsplit(text)
        path = parts.path.rstrip("/") or parts.path
        return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, parts.query, ""))

    district = norm(getattr(job, "district", ""))
    job_id = norm(getattr(job, "job_id", ""))
    url = canon(getattr(job, "url", ""))
    locator = f"id:{job_id}" if job_id else (f"url:{url}" if url else "noloc")
    identity = f"{locator}|title:{norm(getattr(job, 'title', ''))}"
    digest = hashlib.sha256(f"{district}|{identity}".encode("utf-8")).hexdigest()[:16]
    slug = "".join(ch if ch.isalnum() else "-" for ch in district)[:24].strip("-")
    return f"{slug or 'unknown'}|{digest}"


def _iso_days_ago(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_v1_state(path, jobs, first_seen_days_ago: int = 60) -> dict:
    """Write a state file in the exact shape version 1 wrote. Returns it."""
    stamp = _iso_days_ago(first_seen_days_ago)
    payload = {
        "version": 1,
        "updated_at": stamp,
        "seen": {
            _v1_key(job): {
                "first_seen": stamp,
                "district": job.district,
                "title": job.title,
            }
            for job in jobs
        },
    }
    Path(path).write_text(json.dumps(payload, indent=2, sort_keys=True))
    return payload


def _state_json(path) -> dict:
    return json.loads(read_state_text(path))


# ---------------------------------------------------------------------------
# last_seen: the prune clock
# ---------------------------------------------------------------------------

def test_commit_stamps_both_first_seen_and_last_seen(state_path):
    job = make_job(url="https://example.com/jobs/1")
    SeenStore(state_path).commit([job])
    entries = list(_state_json(state_path)["seen"].values())
    assert len(entries) == 1
    assert entries[0].get("first_seen"), "no first_seen written"
    assert entries[0].get("last_seen"), (
        "no last_seen written -- prune can only age by discovery date, which re-badges "
        "any posting that outlives the prune window"
    )


def test_first_seen_is_never_moved_forward(state_path):
    """first_seen answers 'when did I first see this role'. Bumping it would
    destroy the only piece of history the file carries."""
    job = make_job(url="https://example.com/jobs/1")
    store = SeenStore(state_path)
    store.commit([job])
    original = list(_state_json(state_path)["seen"].values())[0]["first_seen"]

    age_state_file(state_path, days=30)
    store = SeenStore(state_path)
    aged = list(_state_json(state_path)["seen"].values())[0]["first_seen"]
    store.commit([], seen_jobs=[job])

    entry = list(_state_json(state_path)["seen"].values())[0]
    assert entry["first_seen"] == aged, "first_seen was rewritten by a re-stamp"
    assert entry["last_seen"] != aged, "last_seen was not bumped"
    assert original  # sanity


def test_a_posting_still_open_past_the_prune_window_is_not_forgotten(state_path):
    """The Denver pool-posting bug, in one test.

    DPS keeps administrator pool postings open for the better part of a year.
    Ageing entries by first_seen forgot them at 120 days and they came back
    badged NEW -- which trains the user to stop trusting the badge.
    """
    job = make_job(district="Denver Public Schools", url="https://dps.example/jobs/pool-ap")
    SeenStore(state_path).commit([job])

    # Six months pass. Every run in between still saw the posting.
    age_state_file(state_path, days=200)
    store = SeenStore(state_path)
    store.commit([], seen_jobs=[job])

    assert store.prune(older_than_days=120) == 0, "a posting seen today was pruned"
    assert SeenStore(state_path).filter_new([job]) == [], (
        "a continuously-open posting came back as NEW"
    )


def test_prune_ages_by_last_seen_not_first_seen(state_path):
    job = make_job(url="https://example.com/jobs/1")
    Path(state_path).write_text(json.dumps({
        "version": 2,
        "seen": {
            SeenStore.job_key(job): {
                "first_seen": _iso_days_ago(400),
                "last_seen": _iso_days_ago(1),
                "district": job.district,
                "title": job.title,
            }
        },
    }))
    store = SeenStore(state_path)
    assert store.prune(older_than_days=120) == 0, "pruned on first_seen, not last_seen"
    assert store.filter_new([job]) == []


def test_prune_removes_an_entry_that_stopped_being_seen(state_path):
    """The other direction: once a posting is off the boards, the entry must
    actually age out or the file grows forever."""
    job = make_job(url="https://example.com/jobs/1")
    Path(state_path).write_text(json.dumps({
        "version": 2,
        "seen": {
            SeenStore.job_key(job): {
                "first_seen": _iso_days_ago(400),
                "last_seen": _iso_days_ago(300),
                "district": job.district,
                "title": job.title,
            }
        },
    }))
    store = SeenStore(state_path)
    assert store.prune(older_than_days=120) == 1
    assert store.count() == 0


def test_an_entry_with_no_last_seen_is_repaired_not_dropped(state_path):
    """A version-1 entry has no last_seen. Dropping it would re-report the
    posting; stamping it costs one more prune window of disk."""
    job = make_job(url="https://example.com/jobs/1")
    Path(state_path).write_text(json.dumps({
        "version": 1,
        "seen": {_v1_key(job): {"first_seen": _iso_days_ago(400)}},
    }))
    store = SeenStore(state_path)
    assert store.prune(older_than_days=120) == 0, "an undated entry was aged out"
    assert store.count() == 1
    repaired = list(_state_json(state_path)["seen"].values())[0]
    assert repaired.get("last_seen"), "repair did not stamp last_seen"
    assert SeenStore(state_path).filter_new([job]) == []


# ---------------------------------------------------------------------------
# seen_jobs must never create an entry
# ---------------------------------------------------------------------------

def test_seen_jobs_does_not_mark_an_unknown_posting_as_seen(state_path):
    """``seen_jobs`` is the full standing list, which the renderer truncates.
    A posting below the display cut was never actually shown, so it must stay
    new -- only the explicitly-reported ``jobs`` argument may create entries."""
    reported = make_job(url="https://example.com/jobs/shown")
    truncated = make_job(url="https://example.com/jobs/never-printed")
    store = SeenStore(state_path)
    store.commit([reported], seen_jobs=[reported, truncated])

    assert store.filter_new([truncated]) == [truncated], (
        "a posting that only appeared in seen_jobs was marked seen -- it is now "
        "swallowed forever and the user never saw it"
    )
    assert store.filter_new([reported]) == []


def test_commit_with_only_seen_jobs_still_persists_the_stamp(state_path):
    job = make_job(url="https://example.com/jobs/1")
    store = SeenStore(state_path)
    store.commit([job])
    age_state_file(state_path, days=90)

    store = SeenStore(state_path)
    store.commit([], seen_jobs=[job])  # no new jobs at all -- a quiet day
    entry = list(_state_json(state_path)["seen"].values())[0]
    assert _iso_days_ago(1) < entry["last_seen"], "a quiet-day commit did not stamp last_seen"


def test_commit_with_nothing_at_all_writes_nothing(state_path):
    store = SeenStore(state_path)
    store.commit([])
    assert read_state_text(state_path) == "", "commit() with no work created a file"


# ---------------------------------------------------------------------------
# Retitled postings
# ---------------------------------------------------------------------------

def test_a_retitled_posting_is_not_new(state_path):
    before = make_job(title="Principal", url="https://example.com/jobs/1")
    after = make_job(title="Principal - Req 2291", url="https://example.com/jobs/1")
    store = SeenStore(state_path)
    store.commit([before])
    assert store.filter_new([after]) == [], "an edited title re-badged the posting as NEW"


def test_retitles_names_the_old_and_the_new_title(state_path):
    before = make_job(title="Principal", url="https://example.com/jobs/1")
    after = make_job(title="Principal - Req 2291", url="https://example.com/jobs/1")
    store = SeenStore(state_path)
    store.commit([before])

    found = store.retitles([after])
    key = SeenStore.job_key(after)
    assert key in found, "a retitled posting was not reported at all -- it is now invisible"
    entry = found[key]
    assert entry.previous_title == "Principal"
    assert entry.current_title == "Principal - Req 2291"
    assert entry.district == after.district


def test_retitles_does_not_write_state(state_path):
    store = SeenStore(state_path)
    store.commit([make_job(title="Principal", url="https://example.com/jobs/1")])
    before = read_state_text(state_path)
    store.retitles([make_job(title="Dean", url="https://example.com/jobs/1")])
    assert read_state_text(state_path) == before, "retitles() mutated the state file"


def test_a_retitle_is_reported_once_and_then_settles(state_path):
    first = make_job(title="Principal", url="https://example.com/jobs/1")
    renamed = make_job(title="Principal (2027-28)", url="https://example.com/jobs/1")
    store = SeenStore(state_path)
    store.commit([first])
    assert store.retitles([renamed])

    store.commit([], seen_jobs=[renamed])
    assert store.retitles([renamed]) == {}, (
        "the same retitle reports every run -- commit did not record the new title"
    )


def test_a_new_posting_is_not_a_retitle(state_path):
    store = SeenStore(state_path)
    store.commit([make_job(url="https://example.com/jobs/1")])
    unseen = make_job(title="Dean", url="https://example.com/jobs/2")
    assert store.retitles([unseen]) == {}
    assert store.filter_new([unseen]) == [unseen]


@pytest.mark.parametrize(
    "variant",
    ["Principal", "principal", "  Principal  ", "Principal\n", "PRINCIPAL"],
)
def test_cosmetic_title_changes_are_not_retitles(state_path, variant):
    store = SeenStore(state_path)
    store.commit([make_job(title="Principal", url="https://example.com/jobs/1")])
    assert store.retitles([make_job(title=variant, url="https://example.com/jobs/1")]) == {}


def test_retitles_survives_junk_jobs(state_path):
    class Bare:
        pass

    store = SeenStore(state_path)
    store.commit([make_job(title="Principal", url="https://example.com/jobs/1")])
    renamed = make_job(title="Dean", url="https://example.com/jobs/1")
    found = store.retitles([None, Bare(), {"title": "x"}, "a string", renamed])
    assert SeenStore.job_key(renamed) in found


# ---------------------------------------------------------------------------
# Locator precedence
# ---------------------------------------------------------------------------

def test_a_job_id_outranks_the_url(state_path):
    """URLs churn (CMS migration, redirect, extra query param). An ATS that
    gives us its own id must key on that -- the same reasoning as the main
    app's jobs.job_id, which deliberately excludes the URL."""
    before = make_job(job_id="REQ-77", url="https://old.example.com/jobs/1")
    after = make_job(job_id="REQ-77", url="https://new.example.com/careers/1")
    assert SeenStore.job_key(before) == SeenStore.job_key(after)


def test_a_posting_with_no_url_and_no_id_falls_back_to_the_title(state_path):
    """Last resort: with neither id nor URL the title is the only handle, so
    two differently-titled postings must still be two postings."""
    a = make_job(title="Principal", url="")
    b = make_job(title="Dean", url="")
    assert SeenStore.job_key(a) != SeenStore.job_key(b)
    store = SeenStore(state_path)
    store.commit([a])
    assert store.filter_new([a, b]) == [b]


# ---------------------------------------------------------------------------
# Schema migration from the version-1 file already on disk
# ---------------------------------------------------------------------------

def test_a_version_1_file_does_not_flood_as_new(state_path):
    """The one that matters. Changing the key shape without reading the old
    shape would badge every remembered posting NEW on the first run -- the
    exact failure this work exists to remove."""
    jobs = [
        make_job(district=district, title=f"Principal #{i}", url=f"https://{slug}.example/jobs/{i}")
        for district, slug in (
            ("Denver Public Schools", "dps"),
            ("Cherry Creek School District", "ccsd"),
            ("Jeffco Public Schools", "jeffco"),
        )
        for i in range(15)
    ]
    _write_v1_state(state_path, jobs)

    store = SeenStore(state_path)
    assert store.load_error is None, f"a version-1 file was treated as corrupt: {store.load_error}"
    assert store.count() == len(jobs)
    assert store.filter_new(jobs) == [], (
        f"{len(store.filter_new(jobs))} of {len(jobs)} already-reported postings came back "
        "as NEW after the schema change"
    )


def test_a_version_1_file_is_upgraded_in_place_without_duplicating_entries(state_path):
    jobs = make_jobs(5)
    _write_v1_state(state_path, jobs)

    store = SeenStore(state_path)
    store.commit([], seen_jobs=jobs)

    data = _state_json(state_path)
    assert data["version"] == 2
    assert len(data["seen"]) == len(jobs), (
        f"{len(data['seen'])} entries for {len(jobs)} postings -- the legacy keys were "
        "kept alongside the new ones and the file will grow on every schema change"
    )
    assert set(data["seen"]) == {SeenStore.job_key(j) for j in jobs}
    for job in jobs:
        assert _v1_key(job) not in data["seen"]
    assert SeenStore(state_path).filter_new(jobs) == []


def test_migrating_preserves_the_original_first_seen(state_path):
    jobs = make_jobs(3)
    written = _write_v1_state(state_path, jobs, first_seen_days_ago=90)
    original = list(written["seen"].values())[0]["first_seen"]

    store = SeenStore(state_path)
    store.commit([], seen_jobs=jobs)

    entries = _state_json(state_path)["seen"]
    assert all(entry["first_seen"] == original for entry in entries.values()), (
        "migration invented a new first_seen and lost when the user first saw these roles"
    )
    assert all(entry["last_seen"] > original for entry in entries.values())


def test_a_version_1_file_survives_a_run_that_adds_nothing(state_path):
    """If run.py is not rewired to pass seen_jobs, the migration must still be
    harmless: legacy keys stay recognised, so nothing floods."""
    jobs = make_jobs(4)
    _write_v1_state(state_path, jobs)
    store = SeenStore(state_path)
    store.commit([make_job(url="https://example.com/jobs/brand-new")])
    assert SeenStore(state_path).filter_new(jobs) == []


def test_a_newer_state_version_is_still_quarantined(state_path):
    Path(state_path).write_text(json.dumps({"version": STATE_VERSION + 1, "seen": {}}))
    store = SeenStore(state_path)
    assert store.load_error, "an unreadable future version was accepted silently"
    corrupt = [p.name for p in Path(state_path).parent.iterdir() if ".corrupt-" in p.name]
    assert corrupt, "the unreadable file was not quarantined"


def test_the_committed_file_declares_the_current_version(state_path):
    SeenStore(state_path).commit(make_jobs(2))
    assert _state_json(state_path)["version"] == STATE_VERSION


# ---------------------------------------------------------------------------
# Per-district count baseline
# ---------------------------------------------------------------------------

def test_counts_are_recorded_and_survive_a_reopen(state_path):
    store = SeenStore(state_path)
    store.commit([], district_counts={"Denver Public Schools": 41, "Mapleton": 3})
    assert SeenStore(state_path).previous_counts() == {
        "Denver Public Schools": 41,
        "Mapleton": 3,
    }


def test_a_district_that_collapsed_to_zero_is_suspect(state_path):
    """The named hole: one broken selector in fifty districts currently reads
    as a quiet board, because the 'broken' signal needs every responding
    district to be empty."""
    store = SeenStore(state_path)
    store.commit([], district_counts={"Denver Public Schools": 40})
    store = SeenStore(state_path)
    assert store.suspect_districts({"Denver Public Schools": 0}) == [
        ("Denver Public Schools", 40, 0)
    ]


def test_a_district_that_lost_more_than_half_is_suspect(state_path):
    store = SeenStore(state_path)
    store.commit([], district_counts={"Aurora": 40})
    assert store.suspect_districts({"Aurora": 3}) == [("Aurora", 40, 3)]


# Derived from SUSPECT_DROP_RATIO rather than hardcoded, so tuning the
# threshold does not silently invalidate this test. The original version
# asserted "within half is fine" against a 0.5 ratio; the ratio was later
# tightened to 0.7 after a real 41% posting loss slipped through unflagged,
# which would have made the fixed numbers wrong without failing informatively.
@pytest.mark.parametrize(
    "current",
    [
        int(40 * SUSPECT_DROP_RATIO),       # exactly at it - exclusive, so fine
        int(40 * SUSPECT_DROP_RATIO) + 1,   # just inside
        40,                                  # unchanged
        55,                                  # grew
    ],
)
def test_a_district_above_the_drop_threshold_is_not_suspect(state_path, current):
    store = SeenStore(state_path)
    store.commit([], district_counts={"Aurora": 40})
    assert store.suspect_districts({"Aurora": current}) == []


# The threshold is exclusive: `current < previous * ratio`. So exactly
# int(40 * ratio) is NOT suspect, and one below it is.
@pytest.mark.parametrize(
    "current", [int(40 * SUSPECT_DROP_RATIO) - 1, int(40 * SUSPECT_DROP_RATIO) - 2, 0]
)
def test_a_district_at_or_below_the_drop_threshold_is_suspect(state_path, current):
    """The complement of the test above, so the boundary is pinned on both
    sides. A 41%-loss run on Cherry Creek is what motivated tightening it."""
    store = SeenStore(state_path)
    store.commit([], district_counts={"Aurora": 40})
    assert store.suspect_districts({"Aurora": current}) == [("Aurora", 40, current)]


def test_a_district_with_no_baseline_is_never_suspect(state_path):
    """First run for a newly-added district. No baseline means no opinion --
    guessing here would cry wolf on every registry addition."""
    store = SeenStore(state_path)
    store.commit([], district_counts={"Aurora": 40})
    assert store.suspect_districts({"Brand New SD": 0}) == []


def test_a_zero_baseline_is_never_suspect(state_path):
    store = SeenStore(state_path)
    store.commit([], district_counts={"Pueblo 70": 0})
    assert store.suspect_districts({"Pueblo 70": 0}) == []


def test_a_district_missing_from_this_run_is_not_reported(state_path):
    """A district that was not swept at all is the caller's business (it is
    already in districts_failed or simply unselected), not a count anomaly."""
    store = SeenStore(state_path)
    store.commit([], district_counts={"Aurora": 40, "Boulder Valley": 12})
    assert store.suspect_districts({"Aurora": 39}) == []


def test_suspects_are_ordered_worst_drop_first(state_path):
    store = SeenStore(state_path)
    store.commit([], district_counts={"Aurora": 40, "Boulder Valley": 12, "Mapleton": 4})
    assert store.suspect_districts({"Aurora": 1, "Boulder Valley": 0, "Mapleton": 0}) == [
        ("Aurora", 40, 1),
        ("Boulder Valley", 12, 0),
        ("Mapleton", 4, 0),
    ]


def test_count_matching_ignores_case_and_whitespace(state_path):
    store = SeenStore(state_path)
    store.commit([], district_counts={"Aurora  Public Schools": 40})
    assert store.suspect_districts({"aurora public schools": 0}) == [
        ("aurora public schools", 40, 0)
    ]


def test_recording_a_count_does_not_duplicate_a_renamed_spelling(state_path):
    store = SeenStore(state_path)
    store.commit([], district_counts={"Aurora  Public Schools": 40})
    store.commit([], district_counts={"aurora public schools": 38})
    assert len(store.previous_counts()) == 1


def test_the_ratio_and_floor_are_tunable(state_path):
    store = SeenStore(state_path)
    store.commit([], district_counts={"Aurora": 40})
    assert store.suspect_districts({"Aurora": 30}, ratio=0.9) == [("Aurora", 40, 30)]
    assert store.suspect_districts({"Aurora": 0}, min_previous=100) == []


@pytest.mark.parametrize(
    "current",
    [None, {}, [], "forty", {"Aurora": None}, {"Aurora": "lots"}, {"": 0}, {None: 0}],
    ids=repr,
)
def test_suspect_districts_tolerates_junk(state_path, current):
    store = SeenStore(state_path)
    store.commit([], district_counts={"Aurora": 40})
    assert store.suspect_districts(current) == []


def test_junk_counts_are_not_recorded(state_path):
    store = SeenStore(state_path)
    store.commit([], district_counts={"Aurora": "lots", "Boulder Valley": 12})
    assert store.previous_counts() == {"Boulder Valley": 12}


def test_a_corrupt_count_block_does_not_lose_the_seen_keys(state_path):
    jobs = make_jobs(3)
    SeenStore(state_path).commit(jobs, district_counts={"Aurora": 40})
    data = _state_json(state_path)
    data["district_counts"] = "not a map at all"
    Path(state_path).write_text(json.dumps(data))

    store = SeenStore(state_path)
    assert store.filter_new(jobs) == [], "a bad count block cost us the seen history"
    assert store.previous_counts() == {}
    assert store.suspect_districts({"Aurora": 0}) == []


def test_counts_survive_a_prune(state_path):
    store = SeenStore(state_path)
    store.commit(make_jobs(3), district_counts={"Aurora": 40})
    age_state_file(state_path, days=400)
    store = SeenStore(state_path)
    store.prune(older_than_days=120)
    assert SeenStore(state_path).previous_counts() == {"Aurora": 40}


def test_counts_accept_a_bare_integer_in_a_hand_edited_file(state_path):
    Path(state_path).write_text(json.dumps({
        "version": 2, "seen": {}, "district_counts": {"Aurora": 40},
    }))
    assert SeenStore(state_path).suspect_districts({"Aurora": 0}) == [("Aurora", 40, 0)]
