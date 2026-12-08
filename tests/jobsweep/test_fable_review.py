"""Table-driven tests for the Fable blind review and the harness review cases."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from jobsweep.target import (
    grade_level, grade_level_detail, resolve_verdict, target_decision,
)

from .fable_cases import FABLE_CASES

REVIEW_DIR = Path(__file__).resolve().parents[2] / "data" / "jobsweep_review"


def outcome(title, school="", **kw):
    verdict = resolve_verdict(title)
    if not verdict.get("keep"):
        return "X", verdict.get("reason", "")
    match, why = target_decision(title, verdict, school, **kw)
    return ("T" if match else "O"), why


def _ok(expected, got):
    return {"T": got == "T", "O": got == "O", "X": got == "X", "V": got in ("T", "O"),
            "N": got in ("O", "X")}[expected]


def _load_review_cases():
    # data/jobsweep_review/ is local-only review data (never committed), so a
    # fresh clone has no review_cases.py. Same treatment as the CPS harvest
    # below: no data, no cases — rather than failing collection outright.
    path = REVIEW_DIR / "review_cases.py"
    if not path.exists():
        return []
    spec = importlib.util.spec_from_file_location("review_cases", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # User correction: a math coach is outside the focus and may be dropped.
    return [(t, "X" if t == "Math Instructional Coach" else e) for t, e in module.CASES]


@pytest.mark.parametrize("title,expected", FABLE_CASES)
def test_fable_case(title, expected):
    got, why = outcome(title)
    assert _ok(expected, got), (title, expected, got, why)


@pytest.mark.parametrize("title,expected", _load_review_cases())
def test_review_case(title, expected):
    got, why = outcome(title)
    assert _ok(expected, got), (title, expected, got, why)


def test_fable_table_covers_the_review():
    assert len(FABLE_CASES) >= 150


# ---- user decisions -------------------------------------------------------

@pytest.mark.parametrize("title", ["Reading Teacher", "Literacy Teacher", "Title I Reading Teacher",
                                   "Reading Recovery Teacher", "Reading Teacher/Specialist"])
def test_classroom_literacy_is_other_with_reason(title):
    assert outcome(title) == ("O", "classroom literacy role")


@pytest.mark.parametrize("title", ["Rangeview HS 1/2 CLDE Teacher Leader", "Teacher Leader - Equity",
                                   "EL / ESL Department Chair"])
def test_school_level_el_equity_reason(title):
    assert outcome(title) == ("O", "school-level EL/equity role")


def test_district_level_evidence():
    # CPS Central location: district-level even for a bare title.
    assert outcome("Equity Lead", district_level_location=True)[0] == "T"
    assert outcome("Equity Lead")[0] == "O"
    assert outcome("ESL Lead", location="Central-1 X (District Office)")[0] == "T"
    assert outcome("ESL Coordinator, District-wide")[0] == "T"
    # Aaron, 2026-12-07: school-based leadership positions are targets.
    assert outcome("ESL Coordinator - Lincoln High School")[0] == "T"
    # literacy stays Target at any level; English chair too
    assert outcome("Literacy Specialist")[0] == "T"
    assert outcome("English Department Chair")[0] == "T"


@pytest.mark.parametrize("title", ["Grade Level Chair", "Team Leader 7th Grade", "Site Leader",
                                   "Climate Team Lead", "Grade Level Lead - 9th"])
def test_stipends_stay_dropped(title):
    assert outcome(title)[0] == "X"


# ---- grade level ------------------------------------------------------------

@pytest.mark.parametrize("title,school,expected", [
    ("Assistant Principal", "Lincoln Lower School", "elementary"),
    ("Assistant Principal - PK-8", "", "secondary"),
    ("Assistant Principal", "PreK-12 Academy", "secondary"),
    ("Assistant Principal K-6", "", "elementary"),
    ("Assistant Principal 5-6", "", "secondary"),
    ("Assistant Principal 1st-5th", "", "elementary"),
    ("Assistant Principal Grades 6 to 8", "", "secondary"),
    ("Assistant Principal", "Fifth Grade Center", "elementary"),
    ("Assistant Principal", "9th Grade Academy", "secondary"),
    ("Assistant Principal", "Smith ES", "elementary"),
    ("Assistant Principal", "Post Secondary Center", "unknown"),
    ("Assistant Principal", "Senior High", "secondary"),
    ("Assistant Principal", "Upper School", "secondary"),
    ("Assistant Principal", "Head Start Center", "elementary"),
    ("Assistant Principal", "District Office Elementary Services", "unknown"),
    ("Assistant Principal", "Middle East Academy", "unknown"),
    ("Assistant Principal", "Spanish Academy", "unknown"),
    ("Assistant Principal SY26-27", "", "unknown"),
    ("Assistant Principal", "Lincoln Elementary School", "elementary"),
    ("Assistant Principal - Elementary", "Lane Tech High School", "elementary"),   # title wins
])
def test_grade_rule(title, school, expected):
    assert grade_level(title, school) == expected


def test_cps_elementary_means_k8_flag():
    assert grade_level_detail("Assistant Principal", "Smith Elementary School", True) == ("unknown", "CPS elementary, usually K-8")
    assert grade_level_detail("Assistant Principal", "Smith Elem", True)[0] == "unknown"
    # title-level elementary still demotes, and other elementary markers are not softened
    assert grade_level_detail("Assistant Principal - Elementary", "Smith School", True)[0] == "elementary"
    assert grade_level_detail("Assistant Principal", "Smith Early Childhood Center", True)[0] == "elementary"
    verdict = resolve_verdict("Assistant Principal")
    match, why = target_decision("Assistant Principal", verdict, "Smith Elementary", elementary_means_k8=True)
    assert match and "CPS elementary, usually K-8" in why
    assert target_decision("Assistant Principal", verdict, "Smith Elementary")[1] == "elementary level"


# ---- location scope fixes (review section 4, bug 1) --------------------------

from jobsweep.scope import (  # noqa: E402
    SCOPE_IN, SCOPE_OUT, SCOPE_UNKNOWN, decide_scope, is_district_level_area, parse_location,
)

CPS_SCOPE = {
    "include_prefixes": ["North/Northwest Side"],
    "district_level_prefixes": ["Central"],
    "exclude_prefixes": ["West Side", "Southwest Side", "South Side", "Far South Side"],
    "ambiguous_prefixes": ["Multiple Locations"],
}


@pytest.mark.parametrize("location,bucket,expected", [
    ("Central-42 W Madison St (42 W Madison)", "executive", SCOPE_IN),
    ("Central-42 W Madison St (42 W Madison)", "unclassified", SCOPE_IN),
    ("Central-42 W Madison St (42 W Madison)", "school_admin", SCOPE_OUT),
    ("Citywide-1 Main", "district_admin", SCOPE_UNKNOWN),
    ("Network 1-1 Main", "district_admin", SCOPE_UNKNOWN),
    ("Various Locations", "school_admin", SCOPE_UNKNOWN),
    ("TBD", "school_admin", SCOPE_UNKNOWN),
    ("West Side-1 Main (X)", "school_admin", SCOPE_OUT),
    ("Far South Side-1 Main (X)", "school_admin", SCOPE_OUT),
    ("North-Northwest Side-4420 N Beacon St (X)", "school_admin", SCOPE_UNKNOWN),   # not silently out
    ("North/Northwest Side-4420 N Beacon St (X)", "school_admin", SCOPE_IN),
])
def test_scope_fixes(location, bucket, expected):
    assert decide_scope(CPS_SCOPE, location, bucket)[0] == expected


def test_parse_location_keeps_hyphenated_area():
    assert parse_location("North-Northwest Side-4420 N Beacon St (Courtenay)") == ("North-Northwest Side", "Courtenay")
    assert parse_location("Central-42 W Madison St (42 W Madison)") == ("Central", "42 W Madison")
    assert parse_location("Far South Side - 11 Main (X)")[0] == "Far South Side"


def test_is_district_level_area():
    assert is_district_level_area(CPS_SCOPE, "Central-42 W Madison St (42 W Madison)")
    assert not is_district_level_area(CPS_SCOPE, "West Side-1 Main (X)")
    assert not is_district_level_area(None, "Central-1")


# ---- found by mining the 834 real CPS postings -------------------------------

@pytest.mark.parametrize("title,expected", [
    ("(    Lead Coach  )  Regular Teacher", "O"),
    ("ELPT (ACCESS Testing Coordinator) Now-March 1", "O"),
    ("Early Childhood Professional Learning Specialist (Teacher-Citywide)", "V"),
    ("Math Specialist Teacher curriculum", "X"),
    ("Hourly Pre-K Support BILINGUAL", "V"),
    ("3rd Grade - TAT (ELA)", "V"),
    ("Network School Support Administrator, Network 5", "O"),
    ("Administrative Hearing Officer", "O"),
])
def test_real_cps_titles(title, expected):
    got, why = outcome(title)
    assert _ok(expected, got), (title, expected, got, why)
