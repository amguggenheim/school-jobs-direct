"""English learners as its own target family, and old postings staying in.

Family (Aaron, 2026-12-07): English learners is a target family separate
from English (ELA) — keep both. An EL-domain word plus a leadership rank
matches BEFORE generic English, so an EL title never lands in English C&I
or English chair. An EL leadership rank needs no district evidence (the
rank is the district shape, the way a C&I rank is); the grade-level check
still demotes elementary, and classroom EL teaching has no rank word here.

Age (Aaron, 2026-12-07): a posting older than 60 days stays included.
There is no posted-date cutoff in the pipeline — the probe below runs
90- and 400-day-old postings through the real run pipeline. The only age
rule is the snapshot carry-forward cap (recovery.MAX_SNAPSHOT_AGE_DAYS,
90 days): when a district's scrape fails, its last-good postings are
carried forward for 90 days.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from jobsweep import run as run_mod
from jobsweep.scrape import SweepResult
from jobsweep.target import resolve_verdict, target_decision_with_family

# (title, family) — bare tables only (decisions={} disables the recorded
# decisions file, so these prove the word tables, not the seeds).
EL_TARGETS = [
    ("Director of English Learner Programs", "english_learners"),
    ("EL Coordinator", "english_learners"),
    ("ELD Specialist | District Office", "english_learners"),
    ("Bilingual Coordinator", "english_learners"),
    ("Director of Emergent Bilingual Programs", "english_learners"),
    ("ELL Program Manager", "english_learners"),
    ("ESL Coordinator", "english_learners"),
    ("Multilingual Learner Coordinator", "english_learners"),
    ("Bilingual Education Manager", "english_learners"),
    ("Dual Language Program Specialist", "english_learners"),
    ("Newcomer Program Coordinator", "english_learners"),
    ("Director of Language Acquisition", "english_learners"),
    ("English Language Development Coordinator", "english_learners"),
    ("Director of English Language Development", "english_learners"),
    ("CLDE Specialist", "english_learners"),
    ("Coordinator - Language and Cultural Engagement", "english_learners"),
    # A chief over EL programs is a target, not an executive exclusion.
    ("Chief of English Learner Programs", "english_learners"),
    # School-based leadership is a target too (Aaron, 2026-12-07).
    ("ESL Coordinator - Lincoln High School", "english_learners"),
]

# (title, family) — English (ELA) titles that must NOT move families.
ELA_UNCHANGED = [
    ("Director of English Curriculum", "english_ci"),
    ("Coordinator of ELA Instruction", "english_ci"),
    ("Director of Literacy", "english_ci"),
    ("Coordinator of English Language Arts", "english_ci"),
    ("Chief of English Curriculum", "english_ci"),
    ("English Department Chair", "english_chair"),
    ("English Department Coordinator", "english_chair"),
    ("Humanities Department Chair", "english_chair"),
]


def _decide(title):
    verdict = resolve_verdict(title, decisions={})
    assert verdict["keep"], f"{title!r} dropped before the target layer: {verdict}"
    return target_decision_with_family(title, verdict, decisions={})


@pytest.mark.parametrize("title,family", EL_TARGETS)
def test_el_title_is_target_in_english_learners_family(title, family):
    match, _why, got = _decide(title)
    assert match, (title, _why)
    assert got == family, (title, got)


@pytest.mark.parametrize("title,family", ELA_UNCHANGED)
def test_ela_title_stays_in_its_family(title, family):
    match, _why, got = _decide(title)
    assert match, (title, _why)
    assert got == family, (title, got)


@pytest.mark.parametrize("title", [
    # Family engagement is not EL work (bare "bilingual" companion rule).
    "Bilingual Coordinator of Family Engagement",
    # Classroom EL teaching has no leadership rank: out, as before.
    "EL Teacher",
    "ESL Teacher",
    "English Learner Teacher",
])
def test_el_non_leadership_is_not_a_target(title):
    verdict = resolve_verdict(title, decisions={})
    if verdict["keep"]:
        match, _why, _fam = target_decision_with_family(title, verdict, decisions={})
        assert not match, (title, _why)


def test_el_family_order_is_before_english_ci():
    from jobsweep.families import FAMILY_ENGLISH_CI, FAMILY_ENGLISH_LEARNERS, family_index

    assert family_index(FAMILY_ENGLISH_LEARNERS) < family_index("equity")
    assert family_index(FAMILY_ENGLISH_CI) < family_index(FAMILY_ENGLISH_LEARNERS)


# ---- old postings through the real pipeline -------------------------------

def _run_jobs(monkeypatch, tmp_path, jobs):
    districts = [
        {"name": "Denver Test SD", "region": "Denver Metro", "url": "https://y.test",
         "scraper": "generic_html"},
    ]
    monkeypatch.setattr(run_mod.sweep_config, "load_districts", lambda *a, **k: districts)
    monkeypatch.setattr(run_mod.sweep_config, "load_scraping_settings", lambda: {})
    monkeypatch.setattr(run_mod, "sweep", lambda *a, **k: SweepResult(
        jobs=[dict(j) for j in jobs], districts_attempted=1, districts_ok=1))
    out = tmp_path / "out.json"
    code = run_mod.main(["--report", "--no-jitter", "--state", str(tmp_path / "seen.json"),
                         "--json", str(out)])
    assert code == 0
    return json.loads(out.read_text())


def _days_ago(n: int) -> str:
    return (date.today() - timedelta(days=n)).isoformat()


def test_postings_older_than_60_days_stay_included(monkeypatch, tmp_path):
    """A 90-day-old EL target, a 400-day-old ELA target, and a 90-day-old
    generic-C&I near miss all flow through the real pipeline."""
    jobs = [
        {"district": "Denver Test SD", "title": "Director of English Learner Programs",
         "url": "https://y.test/1", "location": "", "posted_date": _days_ago(90)},
        {"district": "Denver Test SD", "title": "Director of English Curriculum",
         "url": "https://y.test/2", "location": "", "posted_date": _days_ago(400)},
        {"district": "Denver Test SD", "title": "Director of Curriculum and Instruction",
         "url": "https://y.test/3", "location": "", "posted_date": _days_ago(90)},
    ]
    data = _run_jobs(monkeypatch, tmp_path, jobs)
    targets = {r["title"]: r for r in data["target_matches"]}
    assert targets["Director of English Learner Programs"]["family"] == "english_learners"
    assert targets["Director of English Learner Programs"]["posted_date"] == _days_ago(90)
    assert targets["Director of English Curriculum"]["family"] == "english_ci"
    assert targets["Director of English Curriculum"]["posted_date"] == _days_ago(400)
    other = {r["title"]: r for r in data["other_leadership"]}
    assert "Director of Curriculum and Instruction" in other
    assert other["Director of Curriculum and Instruction"]["posted_date"] == _days_ago(90)
