"""Admin pay grade as a leadership-level signal in classification.

Aaron, 2026-12-07: a posting that carries an admin pay grade (Cherry
Creek ADMIN09, Aurora APT 3, Adams 14 ADM-04) is on an administrator
salary schedule, so treat the grade as a leadership-level signal. A
classified hourly grade is not a signal. A missing dollar salary must
never count against a posting — absence of dollars is not evidence about
the role.

Meeting point with the salary resolver (jobsweep.salary_lookup): the
resolver enriches postings before classification and attaches `pay_grade`
("ADMIN09", "APT 3", "ADM-04"); run.py passes that grade text into
resolve_verdict/classify_role, and the filter decides admin-ness itself
(filters.is_admin_pay_grade) so the classifier stays pure and testable
without the resolver or its cache. The last test locks the two
definitions together: for every grade label, the filter's verdict and
the resolver's grade_signal agree on whether it is admin.
"""

from __future__ import annotations

import json

import pytest

from jobsweep import run as run_mod
from jobsweep.filters import classify_role, is_admin_pay_grade
from jobsweep.scrape import SweepResult
from jobsweep.target import resolve_verdict, target_decision_with_family

ADMIN_GRADES = [
    "ADMIN09",
    "admin09",
    "Range 9, Grade ADMIN09",
    "Pay Range: Range 9, Grade ADMIN09",
    "APT 3",
    "Salary Range: APT 3",
    "ATP 3",
    "ADM-04",
    "PAY GRADE: ADM-04",
]

NOT_ADMIN_GRADES = [
    "Classified Grade O",
    "Classified Grade N",
    "GRADE: G18",
    "Grade G18 (Hourly Range / Step 1 - Step 8: $28.00 - $35.38)",
    "ESP08",
    "ESP11",
    "Range 08, Grade ESP08",
    "CS grade",
    "Grade 4, $19.41/hour",
    "$91,000 to $130,000 per year",
    "$28.00 - $35.38 per hour",
    "CERTIFIED",
    "",
    None,
    "Admin Assistant",
    "Administrator, Grade 9",
]


@pytest.mark.parametrize("grade", ADMIN_GRADES)
def test_admin_pay_grade_detected(grade):
    assert is_admin_pay_grade(grade), grade


@pytest.mark.parametrize("grade", NOT_ADMIN_GRADES)
def test_non_admin_grade_not_detected(grade):
    assert not is_admin_pay_grade(grade), grade


# Titles the word tables drop ONLY for lack of a recognized domain.
NO_DOMAIN_TITLES = [
    "Coordinator of Special Projects",
    "Director - Planning",
    "Director of Special Projects",
    "Administrator, Special Projects",
]


@pytest.mark.parametrize("title", NO_DOMAIN_TITLES)
def test_admin_grade_keeps_no_domain_title_as_unsure(title):
    assert not classify_role(title)["keep"]
    verdict = classify_role(title, pay_grade="ADMIN09")
    assert verdict["keep"], (title, verdict)
    assert verdict["reason"].startswith("unsure:"), verdict
    assert "admin pay grade" in verdict["reason"], verdict
    assert "ADMIN09" in verdict["reason"], verdict


@pytest.mark.parametrize("title", NO_DOMAIN_TITLES)
def test_admin_grade_variants_all_signal(title):
    for grade in ("APT 3", "ADM-04", "Range 9, Grade ADMIN09"):
        assert classify_role(title, pay_grade=grade)["keep"], (title, grade)


@pytest.mark.parametrize("title", NO_DOMAIN_TITLES)
def test_classified_grade_does_not_rescue(title):
    for grade in ("Classified Grade O", "GRADE: G18", "ESP08", "ESP11"):
        assert not classify_role(title, pay_grade=grade)["keep"], (title, grade)


@pytest.mark.parametrize("title", [
    # Positive out-of-scope / off-discipline drops: the grade does not
    # change the subject, so these stay dropped even on an admin schedule.
    "Director of Facilities",
    "Director of Mathematics",
    "Nutrition Services Manager",
    "Before and After School Assistant Director",
])
def test_admin_grade_never_overrides_out_of_scope(title):
    assert not classify_role(title, pay_grade="ADMIN09")["keep"], title


def test_missing_salary_never_counts_against_a_posting():
    """The same title classifies identically with no pay info, with
    dollars but no grade, and with an empty grade — dollars are never
    read as a keep/drop test."""
    for title in NO_DOMAIN_TITLES + ["Assistant Principal", "EL Coordinator"]:
        base = classify_role(title)
        assert classify_role(title, pay_grade="$95,000 - $110,000") == base
        assert classify_role(title, pay_grade="") == base
        assert classify_role(title, pay_grade=None) == base


def test_grade_boost_flows_through_resolve_verdict():
    verdict = resolve_verdict("Coordinator of Special Projects", decisions={},
                              pay_grade="ADMIN09")
    assert verdict["keep"] and verdict["reason"].startswith("unsure:")
    # Kept as unsure, it lands in Other with a reason — visible, not a target.
    match, reason, _fam = target_decision_with_family(
        "Coordinator of Special Projects", verdict, decisions={})
    assert not match and "admin pay grade" in reason


def test_filter_and_resolver_agree_on_what_is_admin():
    """The filter's admin-grade regex and the resolver's grade_signal must
    agree on every grade label: two definitions of 'admin' that disagree
    would silently re-drop a title the other side kept. The resolver's
    signal is defined on the parsed label, so the comparison runs each
    raw string through extract_pay_grade first (its contract)."""
    from jobsweep.salary_lookup import extract_pay_grade, grade_signal

    cases = {
        "ADMIN09": True, "admin09": True, "Range 9, Grade ADMIN09": True,
        "APT 3": True, "ATP 3": True, "ADM-04": True,
        "ESP08": False, "ESP11": False, "CERTIFIED": False,
        "CLASSIFIED": False, "Grade 4, $19.41/hour": False, "": False,
    }
    # "ADM04" (no hyphen) is deliberately absent: no board writes it —
    # Adams 14 writes ADM-04 — and the resolver's parser does not accept
    # it, so it is not a form the two definitions must agree on. The
    # filter's broader match on it is harmless if it ever appears.
    for raw, expected_admin in cases.items():
        assert is_admin_pay_grade(raw) is expected_admin, raw
        label = extract_pay_grade(raw)
        assert (grade_signal(label) == "admin") is expected_admin, (raw, label)


def test_grade_boost_flows_through_the_run_pipeline(monkeypatch, tmp_path):
    """A posting whose only leadership evidence is its admin pay grade
    (grade in salary_raw, as scraped today) is kept by the real pipeline
    and shown as a near miss with the grade in the reason. The dollars-only
    posting is a near miss too — but via the pre-existing safety-net rescue
    ("leadership role, domain not recognized"), not via the grade: the two
    paths are distinguishable by their reasons."""
    districts = [
        {"name": "Denver Test SD", "region": "Denver Metro", "url": "https://y.test",
         "scraper": "generic_html"},
    ]
    jobs = [
        {"district": "Denver Test SD", "title": "Coordinator of Special Projects",
         "url": "https://y.test/1", "location": "",
         "salary_raw": "Range 9, Grade ADMIN09"},
        {"district": "Denver Test SD", "title": "Director - Planning",
         "url": "https://y.test/2", "location": "", "salary_raw": "$105,073 - $165,249"},
    ]
    monkeypatch.setattr(run_mod.sweep_config, "load_districts", lambda *a, **k: districts)
    monkeypatch.setattr(run_mod.sweep_config, "load_scraping_settings", lambda: {})
    monkeypatch.setattr(run_mod, "sweep", lambda *a, **k: SweepResult(
        jobs=[dict(j) for j in jobs], districts_attempted=1, districts_ok=1))
    out = tmp_path / "out.json"
    code = run_mod.main(["--report", "--no-jitter", "--state", str(tmp_path / "seen.json"),
                         "--json", str(out)])
    assert code == 0
    data = json.loads(out.read_text())
    other = {r["title"]: r for r in data["other_leadership"]}
    assert "Coordinator of Special Projects" in other
    assert "admin pay grade" in other["Coordinator of Special Projects"]["target_reason"]
    assert "Director - Planning" in other
    assert other["Director - Planning"]["target_reason"] == "leadership role, domain not recognized"
