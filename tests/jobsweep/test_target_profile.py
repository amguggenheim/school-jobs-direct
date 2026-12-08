"""Target profile, location scope, and JSON export: edge cases first.

Fixture rows in fixtures/cps_sample.json are real CPS postings (harvested
2026-12-06), not invented titles.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from jobsweep import run as run_mod
from jobsweep.filters import classify_role
from jobsweep.scope import SCOPE_IN, SCOPE_OUT, SCOPE_UNKNOWN, decide_scope, parse_location
from jobsweep.scrape import SweepResult
from jobsweep.target import (
    family_words, grade_level_detail, is_clear_non_leadership, is_support_role, resolve_verdict, target_decision,
)

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "cps_sample.json").read_text())
SCOPE = {
    "include_prefixes": ["North/Northwest Side"],
    "district_level_prefixes": ["Central"],
    "exclude_prefixes": ["West Side", "Southwest Side", "South Side", "Far South Side"],
    "ambiguous_prefixes": ["Multiple Locations"],
}


def decide(title):
    verdict = classify_role(title)
    assert verdict["keep"], f"classify_role dropped {title!r}: {verdict}"
    return target_decision(title, verdict)


# ---- target profile -------------------------------------------------------

@pytest.mark.parametrize("title", [
    "Temporary (Acting) Assistant Principal (Approx Dec 11- April 6) | Spanish Bilingual Req.",
    "Anticipated Temporary Assistant Principal (Spanish bilingual, Feb-June)",
    "Associate Principal",
    "Youth Intervention Specialist | Dean of Students (Spanish Bilingual Required))",
    "Dean of Culture",
    "Instructional Coach",
    "Literacy Coach",
    "Instructional Support Leader, Network 4",
    "EL Program Equity Manager",
    "Literacy Content Specialist",
])
def test_target_matches(title):
    match, reason = decide(title)
    assert match, (title, reason)


@pytest.mark.parametrize("title,reason_part", [
    ("Principal", "principal"),
    ("Superintendent", "superintendent"),
    ("Deputy Superintendent of Schools", "superintendent"),
    ("Chief Academic Officer", "chief"),
    ("Executive Director, Literacy", "executive level"),  # literacy, but executive: shown as Other
    ("Manager, OSD Academic Access", "outside"),
])
def test_target_misses_carry_a_reason(title, reason_part):
    match, reason = decide(title)
    assert not match
    assert reason_part in reason


def test_deans_assistant_never_matches():
    # classify_role already drops it; the target layer must independently refuse.
    title = "Middle School Dean's Assistant"
    assert not classify_role(title)["keep"]
    assert target_decision(title, {"keep": True, "bucket": "school_admin"})[0] is False
    assert target_decision("Dean's Assistant", {"bucket": "school_admin"})[0] is False


def test_district_topic_needs_district_level_evidence():
    # Reversed 2026-12-06 (user decision d): district-level is decided from
    # evidence in the title / location, NOT from the classifier's bucket.
    assert target_decision("Equity Specialist", {"bucket": "district_admin"})[0]
    assert target_decision("Equity Specialist", {"bucket": "school_admin"})[0]   # specialist title
    assert not target_decision("Equity Lead", {"bucket": "district_admin"})[0]   # no evidence
    assert target_decision("Equity Lead", {"bucket": "school_admin"}, district_level_location=True)[0]
    # literacy counts at any level
    assert target_decision("Literacy Specialist", {"bucket": "school_admin"})[0]


def _resolved(title):
    """classify_role plus the safety-net rescue, exactly as run.py does it."""
    return resolve_verdict(title)


# (title, expected) where expected is True (Target), False (kept but Other),
# or None (may vanish: clear non-leadership). Real-world naming variety on
# purpose: pipes, parentheses, double spaces, ALL CAPS, either word order.
VARIANTS = [
    # English / ELA / humanities department leader family
    ("English Department Chair", True), ("English Dept. Chairperson", True),
    ("Chair, English Department", True), ("Department Chair - ELA", True),
    ("ENGLISH DEPARTMENT COORDINATOR", True), ("English  Dept   Head", True),
    ("Humanities Department Coordinator", True), ("Humanities Department Chair", True),
    ("Language Arts Department Lead", True), ("Communication Arts Division Head", True),
    ("English Content Area Leader", True), ("Co-Chair, English", True),
    ("Lead Teacher, English", True), ("ELA Team Lead", True),
    ("Reading Department Facilitator", True), ("Head of English | Grades 9-12", True),
    ("English Language Arts Program Coordinator (High School)", True),
    ("Literacy Department Chair", True),
    # assistant / associate / vice principal
    ("Assistant Principal", True), ("Asst. Principal - High School", True),
    ("Asst Prin", True), ("ASSISTANT PRINCIPAL (HS)", True), ("Associate Principal", True),
    ("Vice-Principal", True), ("Vice Principal | Middle School", True), ("AP", True),
    ("Assistant Principal/Athletic Director", True),
    # dean family
    ("Dean of Students", True), ("Dean of Culture", True), ("Dean of Academics", True),
    ("Dean of Instruction", True), ("Assistant Dean", True), ("Dean", True),
    ("DEAN OF STUDENTS (HIGH SCHOOL)", True),
    ("Dean's Assistant", None), ("Dean's Secretary", None), ("Middle School Dean's Assistant", None),
    # coach family
    ("Instructional Coach", True), ("Literacy Coach", True), ("Reading Coach", True),
    ("ELA Coach - High School", True), ("Content Coach (English)", True),
    ("Academic Coach", True), ("Teacher Coach", True), ("Instructional Specialist", True),
    ("Instructional Support Leader, Network 4", True), ("TOSA - Instructional Coach", True),
    ("Literacy Interventionist", True),
    # TOSA admin family (2026-12-07: admin TOSA is a target, AP overlap)
    ("TOSA - Administrative", True), ("Admin. TOSA", True), ("TOSA Admin", True),
    ("Administrative Teacher on Special Assignment", True),
    ("TOSA - Administrative Intern", None),
    # English-learner family (2026-12-07: its own family, matched before
    # generic English; an EL leadership rank needs no district evidence)
    ("EL Coordinator", True), ("ELL Program Manager", True), ("ESL Coordinator", True),
    ("ELD Specialist | District Office", True), ("Director of Emergent Bilingual Programs", True),
    ("Multilingual Learner Coordinator", True), ("Bilingual Education Manager", True),
    ("Dual Language Program Specialist", True), ("Newcomer Program Coordinator", True),
    ("Director of Language Acquisition", True),
    ("Culturally and Linguistically Diverse Education Coordinator", True),
    ("Bilingual Coordinator", True),
    # English-scoped C&I (2026-12-07): target only with an English-domain word
    ("Director of English Curriculum", True), ("Coordinator of ELA Instruction", True),
    ("Director of Literacy", True), ("Coordinator of English Language Arts", True),
    ("Chief of English Curriculum", True),
    # equity family (district level)
    ("Equity Coordinator", True), ("Director of Diversity, Equity & Inclusion", True),
    ("DEI Manager", True), ("Belonging and Inclusion Coordinator", True),
    ("Culturally Responsive Practices Specialist", True),
    ("CLDE Specialist", True), ("Coordinator - Language and Cultural Engagement", True),
    # negatives that must NOT be target
    ("Special Education Instructional Coach", False), ("World Languages Department Chair", None),
    ("Instructional Coach - Math and Literacy", True),
    ("Principal", False), ("Superintendent", False), ("Deputy Superintendent", False),
    ("Chief Academic Officer", False), ("Executive Director, Literacy", False),
    ("Director of Facilities", None), ("Inclusion Facilitator", None),
    ("Elementary Literacy Coordinator", False), ("Assistant Principal - Elementary School", False),
    ("Dean of Students, Primary School", False), ("Director of Curriculum and Instruction", False),
    ("Director of Teaching and Learning", False), ("Coordinator of Curriculum", False),
    ("Director of Professional Development", False),
    ("Bilingual Coordinator of Family Engagement", False),
    # may vanish: clear non-leadership
    ("English Teacher", None), ("6th Grade ELA Bilingual Teacher (Spanish)", None),
    ("Bilingual Sp Educ Classrm Asst", None), ("Special Ed Classroom Assist (Bilingual - Spanish)", None),
    ("AP Calculus Teacher", None), ("Math Department Chair", None),
    ("Lead Custodial Worker", None), ("English Department Secretary", None),
    ("Citywide Bilingual Translator", None),
]


@pytest.mark.parametrize("title,expected", VARIANTS)
def test_variant_table(title, expected):
    verdict = _resolved(title)
    if expected is None:
        # Allowed to vanish, but if it survives it must not be Target.
        assert not (verdict["keep"] and target_decision(title, verdict)[0]), title
        return
    assert verdict["keep"], f"{title!r} vanished before the target layer: {verdict}"
    match, reason = target_decision(title, verdict)
    assert match is expected, (title, match, reason)


def test_variant_table_is_big_enough():
    assert len(VARIANTS) >= 60


def test_rescued_posting_lands_in_other_with_reason():
    # classify_role rejects this as "no leadership signal"; it names a family word.
    title = "Bilingual Newsletter Editor"
    verdict = _resolved(title)
    if verdict.get("rescued"):
        match, reason = target_decision(title, verdict)
        assert not match and "silently dropped" in reason


def test_bilingual_requirement_is_not_a_topic():
    for title in ("School Assistant-Bilingual Preferred", "Part-Time Miscellaneous Employee (Spanish Bilingual Preferred)"):
        v = _resolved(title)
        assert not v["keep"], title      # a hiring requirement, not an EL role


# ---- grade level ----------------------------------------------------------

@pytest.mark.parametrize("title,school,expected", [
    ("Assistant Principal", "Lincoln Elementary School", "elementary"),
    ("Assistant Principal", "Whitney Elem", "elementary"),
    ("Assistant Principal (K-5)", "", "elementary"),
    ("Dean of Students - PreK", "", "elementary"),
    ("Assistant Principal", "Jones K-8 Academy", "secondary"),
    ("Assistant Principal 6-12", "", "secondary"),
    ("Assistant Principal", "Roosevelt High School", "secondary"),
    ("Assistant Principal", "Lincoln Middle School", "secondary"),
    ("Assistant Principal", "Junior High School", "secondary"),
    ("Assistant Principal", "Steinmetz College Prep", "secondary"),  # Fable review: college prep is secondary
    ("Assistant Principal", "", "unknown"),
    ("Assistant Principal", "Elementary and Middle School", "secondary"),
    ("Literacy Coordinator K-12", "", "secondary"),
])
def test_grade_level(title, school, expected):
    assert grade_level_detail(title, school)[0] == expected


def test_elementary_goes_to_other_and_unknown_is_not_flagged():
    verdict = _resolved("Assistant Principal")
    assert target_decision("Assistant Principal", verdict, "Lincoln Elementary School") == (False, "elementary level")
    match, reason = target_decision("Assistant Principal", verdict, "")
    assert match and "grade level unknown" not in reason
    match, reason = target_decision("Assistant Principal", verdict, "Roosevelt High School")
    assert match and "unknown" not in reason


# ---- safety net over the real CPS harvest ------------------------------------

RAW = Path(__file__).resolve().parents[2] / "data" / "jobsweep_review" / "cps_raw.json"


@pytest.mark.skipif(not RAW.exists(), reason="CPS harvest not on this machine")
def test_no_family_title_in_cps_harvest_is_silently_dropped():
    rows = json.loads(RAW.read_text())
    checked = 0
    for row in rows:
        words = family_words(row["title"])
        if not words:
            continue
        checked += 1
        verdict = resolve_verdict(row["title"])
        if verdict["keep"]:
            continue
        assert is_clear_non_leadership(verdict["reason"]) or is_support_role(row["title"]), (
            f"{row['title']!r} names {words} but was dropped for: {verdict['reason']}"
        )
    assert checked > 50


@pytest.mark.parametrize("junk", [None, "", b"\xff\xfe", 12345, "\U0001F600" * 500])
def test_target_never_raises(junk):
    assert isinstance(target_decision(junk, {})[0], bool)
    assert target_decision(junk, None)[0] in (True, False)


# ---- location scope -------------------------------------------------------

def test_parse_location_shapes():
    assert parse_location("North/Northwest Side-3436 West Wilson Avenue (Theo)") == ("North/Northwest Side", "Theo")
    assert parse_location("Multiple Locations") == ("Multiple Locations", "")
    assert parse_location("") == ("", "")
    assert parse_location(None) == ("", "")
    assert parse_location("3436 West Wilson Avenue") == ("", "")   # no dash, has digits: unknown


def test_scope_rules():
    assert decide_scope(SCOPE, "North/Northwest Side-1 Main (X)", "school_admin")[0] == SCOPE_IN
    assert decide_scope(SCOPE, "Central-42 W Madison St (42 W Madison)", "district_admin")[0] == SCOPE_IN
    assert decide_scope(SCOPE, "Central-42 W Madison St (42 W Madison)", "curriculum_instruction")[0] == SCOPE_IN
    # a school-level role at the district office is out of scope
    assert decide_scope(SCOPE, "Central-42 W Madison St (42 W Madison)", "school_admin")[0] == SCOPE_OUT
    assert decide_scope(SCOPE, "Southwest Side-501 W 35th St (Bridgeport)", "curriculum_instruction")[0] == SCOPE_OUT
    for loc in ("", None, "Multiple Locations", "no digits or dash here 12"):
        assert decide_scope(SCOPE, loc, "school_admin")[0] == SCOPE_UNKNOWN
    # no config: never filtered
    assert decide_scope(None, "West Side-1 X", "school_admin")[0] == SCOPE_IN


def test_fixture_end_to_end_classification():
    rows = {}
    for job in FIXTURE:
        verdict = classify_role(job["title"])
        if not verdict["keep"]:
            continue
        scope, _ = decide_scope(SCOPE, job["location"], verdict["bucket"])
        match, _why = target_decision(job["title"], verdict)
        rows[(job["title"][:30], job["location"].split("-")[0])] = (scope, match)
    assert rows[("Literacy Content Specialist", "Southwest Side")] == (SCOPE_OUT, True)
    assert rows[("EL Program Equity Manager", "Central")] == (SCOPE_IN, True)
    assert rows[("Instructional Support Leader", "Central")] == (SCOPE_IN, True)
    assert rows[("Assistant Principal", "West Side")][0] == SCOPE_OUT
    assert rows[("Assistant Principal", "North/Northwest Side")] == (SCOPE_IN, True)
    assert rows[("Manager, OSD Academic Access", "Central")] == (SCOPE_IN, False)


# ---- whole pipeline through run.main ---------------------------------------

def _run(monkeypatch, tmp_path, extra_jobs=(), profile=None):
    districts = [
        {"name": "Chicago Public Schools", "region": "Chicago Suburbs", "report_region": "Chicago North Side",
         "url": "https://x.test", "scraper": "taleo", "location_scope": SCOPE},
        {"name": "Denver Test SD", "region": "Denver Metro", "url": "https://y.test", "scraper": "generic_html"},
    ]
    jobs = [dict(j) for j in FIXTURE] + [
        {"district": "Denver Test SD", "title": "Assistant Principal", "url": "https://y.test/1",
         "location": "", "posted_date": "2026-12-01", "salary_raw": "$100,000"},
        {"district": "Denver Test SD", "title": "Director of Facilities", "url": "https://y.test/2", "location": ""},
    ] + list(extra_jobs)
    monkeypatch.setattr(run_mod.sweep_config, "load_districts", lambda *a, **k: districts)
    monkeypatch.setattr(run_mod.sweep_config, "load_scraping_settings", lambda: {})
    monkeypatch.setattr(run_mod, "sweep", lambda *a, **k: SweepResult(
        jobs=jobs, districts_attempted=2, districts_ok=2))
    out = tmp_path / "out.json"
    argv = ["--report", "--no-jitter", "--state", str(tmp_path / "seen.json"), "--json", str(out)]
    if profile:
        argv += ["--profile", profile]
    code = run_mod.main(argv)
    return code, json.loads(out.read_text())


def test_pipeline_default_is_target_and_nothing_vanishes(monkeypatch, tmp_path, capsys):
    code, data = _run(monkeypatch, tmp_path)
    text = capsys.readouterr().out
    assert code == 0
    assert data["run"]["profile"] == "target"
    titles_t = {(r["title"][:25], r["area"]) for r in data["target_matches"]}
    assert ("Assistant Principal", "North/Northwest Side") in titles_t
    # Denver AP with an empty location: kept, flagged unknown, region carried
    denver = [r for r in data["target_matches"] if r["district"] == "Denver Test SD"]
    assert denver and denver[0]["area_unknown"] and denver[0]["region"] == "Denver Metro"
    assert denver[0]["salary"] == "$100,000"
    # out-of-area is counted, not listed, and said in the report
    assert data["out_of_area_total"] > 0
    assert all(r["area"] != "West Side" for r in data["target_matches"] + data["other_leadership"])
    assert "Out of area" in text and "Near misses — other leadership" in text
    # an in-scope leadership role that misses the profile is shown with a reason
    other = {r["title"]: r for r in data["other_leadership"]}
    assert "Manager, OSD Academic Access" in other
    assert other["Manager, OSD Academic Access"]["target_reason"]
    assert other["Manager, OSD Academic Access"]["region"] == "Chicago North Side"
    # every swept district has a status row; salary is never invented —
    # a salary appears only when the posting stated it (Denver Test SD)
    # or a resolver looked it up in the posting's own district's published
    # data and recorded the source (the CPS Assistant Principal resolves
    # from CPS's own published range, not from thin air).
    names = {d["district"]: d["status"] for d in data["districts"]}
    assert names["Chicago Public Schools"] == "ok" and names["Denver Test SD"] == "ok"
    for record in data["target_matches"]:
        if record["salary"] is None:
            continue
        assert record["salary_source"] or record["district"] == "Denver Test SD"
    cps_ap = [r for r in data["target_matches"]
              if r["district"] == "Chicago Public Schools" and r["title"] == "Assistant Principal"]
    assert cps_ap and cps_ap[0]["salary"] == "$127,629–$156,815 · public data"
    assert cps_ap[0]["salary_basis"] == "public-range"


def test_pipeline_broad_escape_hatch(monkeypatch, tmp_path, capsys):
    code, data = _run(monkeypatch, tmp_path, profile="broad")
    assert code == 0 and data["run"]["profile"] == "broad"
    assert data["target_matches"] == []
    assert all(r["target_match"] is None for r in data["other_leadership"])
    assert "OneBoard admin sweep" in capsys.readouterr().out


def test_pipeline_unmatched_location_does_not_crash(monkeypatch, tmp_path):
    extra = [{"district": "Chicago Public Schools", "title": "Dean of Students", "url": "https://x.test/9",
              "location": None}]
    _, data = _run(monkeypatch, tmp_path, extra_jobs=extra)
    dean = [r for r in data["target_matches"] if r["title"] == "Dean of Students"]
    assert dean and dean[0]["area_unknown"] and dean[0]["area"] is None


def test_out_of_area_jobs_are_named_in_the_json(monkeypatch, tmp_path):
    _, data = _run(monkeypatch, tmp_path)
    jobs = data["out_of_area_jobs"]
    assert len(jobs) == data["out_of_area_total"] > 0
    assert all(set(j) == {"title", "district", "url", "area"} for j in jobs)
    assert all(j["district"] == "Chicago Public Schools" and j["url"] for j in jobs)
    assert {j["area"] for j in jobs} <= {"West Side", "Southwest Side", "South Side", "Far South Side", "Central"}
    # counts stay too, and agree with the list
    by_area = {}
    for j in jobs:
        by_area[j["area"]] = by_area.get(j["area"], 0) + 1
    assert by_area == {r["area"]: r["count"] for r in data["out_of_area"]}


def test_cps_elementary_school_name_is_unknown_and_untagged(monkeypatch, tmp_path):
    districts_extra = [{"district": "Chicago Public Schools", "title": "Assistant Principal", "url": "https://x.test/e1",
                        "location": "North/Northwest Side-1 Main St (Lincoln Elementary School)"},
                       {"district": "Chicago Public Schools", "title": "Assistant Principal - Elementary", "url": "https://x.test/e2",
                        "location": "North/Northwest Side-1 Main St (Lincoln Elementary School)"}]
    import yaml
    reg = yaml.safe_load((Path(__file__).resolve().parents[2] / "config" / "district_registry.yaml").read_text())
    cps = reg["districts"]["Chicago Public Schools"] if "districts" in reg else reg["Chicago Public Schools"]
    assert cps["elementary_means_k8"] is True
    assert cps["known_served_shortfall"] is True
    # run with the flag set on the test district
    monkeypatch.setattr(run_mod.sweep_config, "load_districts", lambda *a, **k: [
        {"name": "Chicago Public Schools", "region": "Chicago Suburbs", "report_region": "Chicago North Side",
         "url": "https://x.test", "scraper": "taleo", "location_scope": SCOPE, "elementary_means_k8": True,
         "known_served_shortfall": True}])
    monkeypatch.setattr(run_mod.sweep_config, "load_scraping_settings", lambda: {})
    monkeypatch.setattr(run_mod, "sweep", lambda *a, **k: SweepResult(jobs=districts_extra, districts_attempted=1, districts_ok=1))
    out = tmp_path / "o.json"
    run_mod.main(["--report", "--no-jitter", "--state", str(tmp_path / "s.json"), "--json", str(out)])
    data = json.loads(out.read_text())
    target = [r for r in data["target_matches"] if r["url"] == "https://x.test/e1"]
    assert target and target[0]["grade_level"] == "unknown" and "CPS elementary" not in target[0]["target_reason"]
    other = [r for r in data["other_leadership"] if r["url"] == "https://x.test/e2"]
    assert other and other[0]["target_reason"] == "elementary level"
    cps_row = [d for d in data["districts"] if d.get("district") == "Chicago Public Schools"]
    assert cps_row and cps_row[0].get("known_served_shortfall") is True


# User decision 2026-12-06: these real CPS titles were dropped in the first
# fixed sweep and must be visible in Other leadership.
import pytest as _pytest
from jobsweep.target import resolve_verdict as _rv, target_decision as _td


@_pytest.mark.parametrize("title", [
    "Grading Practices Coordinator",
    "Transition Specialist, High School Networks",
    "Interventionist (Dual certified)",
])
def test_user_requested_other_leadership(title):
    verdict = _rv(title)
    assert verdict.get("keep"), verdict
    is_target, _why = _td(title, verdict)
    assert is_target is False


# Fable round 2 (real sweep 2026-12-06): two real target losses.
def test_dps_ela_teacher_qualification_specialist_is_target():
    from jobsweep.target import resolve_verdict
    title = "SPECIALIST, ELA TEACHER QUALIFICATION"
    v = resolve_verdict(title)
    assert v.get("keep"), v


def test_school_year_suffix_does_not_make_role_school_level():
    from jobsweep.target import _district_evidence, _norm
    title = "English Learners Curriculum Specialist - 2027-28 School Year"
    assert _district_evidence(_norm(title), "", "District", False)
    assert _district_evidence(_norm("Director of Equity - 2027-2028 School Year"), "", "", False)


def test_dps_ela_specialist_at_central_office_is_target():
    title = "SPECIALIST, ELA TEACHER QUALIFICATION"
    from jobsweep.target import _district_evidence, _norm
    assert _district_evidence(_norm(title), "", "Emily Griffith Campus", False)


# User decision 2026-12-06: CPS ELPT is a teaching role and stays dropped.
def test_cps_elpt_stays_dropped():
    from jobsweep.target import resolve_verdict
    for title in ("English Learner Prg Teacher", "ELPT-English Learner Prg Teacher"):
        assert not resolve_verdict(title).get("keep"), title


# User decision 2026-12-06: principal / superintendent / chief / executive
# roles are dropped to the audit, not shown as Other leadership.
def test_unwanted_leadership_reasons_cover_real_verdicts():
    from jobsweep.run import UNWANTED_LEADERSHIP_REASONS
    from jobsweep.target import resolve_verdict, target_decision
    for title in ("Principal", "High School Principal", "Superintendent",
                  "Chief Academic Officer", "Executive Director of Teaching and Learning"):
        is_target, why = target_decision(title, resolve_verdict(title))
        assert not is_target
        assert why.split(" [")[0] in UNWANTED_LEADERSHIP_REASONS, (title, why)
    # Assistant principals are untouched.
    assert target_decision("Assistant Principal", resolve_verdict("Assistant Principal"))[0]


# Kept-count accounting (Dec 7, 2026: the run reported total_kept_in_scope
# 118 while target + other + out-of-area summed to 119). Root cause: 22
# not-wanted postings were counted in total_kept AND in dropped — the
# exclusion ran after total_kept was frozen. They are now excluded before
# kept is counted, so the parts add up: kept = target + other, and
# scraped = dropped + out-of-area + other + target, with no posting in
# two buckets at once.
def test_kept_count_reconciles_with_lists(monkeypatch, tmp_path):
    districts = [
        {"name": "Denver Test SD", "region": "Denver Metro",
         "url": "https://y.test", "scraper": "generic_html"},
        {"name": "Chicago Public Schools", "region": "Chicago Suburbs",
         "url": "https://x.test", "scraper": "taleo",
         "location_scope": {
             "include_prefixes": ["North/Northwest Side"],
             "district_level_prefixes": ["Central"],
             "exclude_prefixes": ["West Side", "South Side"],
             "ambiguous_prefixes": ["Multiple Locations"],
         }},
    ]
    jobs = [
        {"district": "Denver Test SD", "title": "Assistant Principal",
         "url": "https://y.test/1", "location": ""},
        {"district": "Denver Test SD", "title": "Director of Curriculum and Instruction",
         "url": "https://y.test/2", "location": ""},
        {"district": "Denver Test SD", "title": "Principal",
         "url": "https://y.test/3", "location": ""},
        {"district": "Denver Test SD", "title": "5th Grade Teacher",
         "url": "https://y.test/4", "location": ""},
        {"district": "Chicago Public Schools", "title": "Assistant Principal",
         "url": "https://x.test/5", "location": "West Side-1234 W St (Some School)"},
    ]
    monkeypatch.setattr(run_mod.sweep_config, "load_districts", lambda *a, **k: districts)
    monkeypatch.setattr(run_mod.sweep_config, "load_scraping_settings", lambda: {})
    monkeypatch.setattr(run_mod, "sweep", lambda *a, **k: SweepResult(
        jobs=[dict(j) for j in jobs], districts_attempted=2, districts_ok=2))
    out = tmp_path / "out.json"
    code = run_mod.main(["--report", "--no-jitter", "--state", str(tmp_path / "seen.json"),
                         "--json", str(out)])
    assert code == 0
    data = json.loads(out.read_text())
    run = data["run"]
    assert run["total_scraped"] == 5
    assert len(data["target_matches"]) == 1
    assert len(data["other_leadership"]) == 1
    assert data["out_of_area_total"] == 1
    # kept-in-scope is exactly the two shown lists: the not-wanted principal
    # is in dropped, not in kept.
    assert run["total_kept_in_scope"] == 2
    assert run["total_kept_in_scope"] == len(data["target_matches"]) + len(data["other_leadership"])
    assert run["total_new"] == 2
    reasons = [r["reason"] for r in data["dropped"]]
    assert reasons.count("not wanted: principal (not assistant/associate)") == 1
    assert len(data["dropped"]) == 2
    # The funnel closes, and no posting sits in two buckets at once.
    assert (len(data["dropped"]) + data["out_of_area_total"]
            + len(data["other_leadership"]) + len(data["target_matches"])) == 5
    keys = ([r["url"] for r in data["target_matches"]]
            + [r["url"] for r in data["other_leadership"]]
            + [r["url"] for r in data["out_of_area_jobs"]]
            + [r["url"] for r in data["dropped"]])
    assert len(keys) == len(set(keys)) == 5
    assert any("set aside as not-wanted leadership" in n for n in run["notes"])
