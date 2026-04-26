"""Tests for the exclusion-rollup config + title-aware routers.

Two categories:
1. Every `!pattern` in config/job_titles.txt has a rollup home (or is in
   KNOWN_ORPHANS).
2. The technician + llm/manual title-aware routers route correctly.

The JS source of truth is web/static/admin_core.js (`_technicianBucket`,
`_llmManualBucket`, `ROLLUPS`). A concurrent migration is extracting
ROLLUPS into config/exclusion_rollups.json. If that file isn't there yet,
test 1 skips cleanly.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
JOB_TITLES = REPO_ROOT / "config" / "job_titles.txt"
ROLLUPS_JSON = REPO_ROOT / "config" / "exclusion_rollups.json"
ORPHANS_TXT = Path(__file__).parent / "exclusion_rollup_orphans.txt"

# Reasons handled by the title-aware routers regardless of ROLLUPS config.
ROUTER_HANDLED = {"technician", "technicians", "llm excluded", "manual excluded"}

# Snapshot of exclusion patterns that don't (yet) have a rollup home.
# Lives in `tests/exclusion_rollup_orphans.txt` so it's easy to scan/edit.
# To improve coverage: pick patterns from this file, add them to a rollup in
# `config/exclusion_rollups.json`, then remove from the orphans file.
# The test ratchets in one direction: a NEW orphan introduced after this
# snapshot fails CI; reducing the orphan list never fails.
def _load_known_orphans() -> set[str]:
    if not ORPHANS_TXT.exists():
        return set()
    return {
        line.strip().lower()
        for line in ORPHANS_TXT.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
KNOWN_ORPHANS: set[str] = _load_known_orphans()


def _parse_exclusions(path: Path) -> list[str]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s.startswith("!"):
            continue
        s = s[1:]
        if s.endswith("+"):
            s = s[:-1]
        s = s.strip().lower()
        if s:
            out.append(s)
    return out


def _has_rollup_home(pattern: str, rollups: list[dict]) -> bool:
    if pattern in ROUTER_HANDLED:
        return True
    for ru in rollups:
        if pattern in (ru.get("exact") or []):
            return True
        for sub in ru.get("contains") or []:
            if sub and sub in pattern:
                return True
    return False


def test_every_exclusion_has_rollup_home():
    if not ROLLUPS_JSON.exists():
        pytest.skip("rollup config not yet externalized")
    rollups = json.loads(ROLLUPS_JSON.read_text(encoding="utf-8"))
    patterns = _parse_exclusions(JOB_TITLES)
    orphans = sorted(
        {p for p in patterns if not _has_rollup_home(p, rollups)} - KNOWN_ORPHANS
    )
    assert not orphans, (
        f"Exclusion patterns without a rollup home: {orphans}. "
        "Add to config/exclusion_rollups.json or to the KNOWN_ORPHANS set."
    )


# --- Title-aware router reimplementation (translated from admin_core.js) ---

def _word_re(pattern: str) -> re.Pattern:
    return re.compile(pattern, re.IGNORECASE)


_TECH_HEALTH = _word_re(
    r"\b(behavior|behavioral|aba|registered behavior|rbt|deaf-?blind|"
    r"intervener|therapy|therapist|health technician)\b"
)
_TECH_IT = _word_re(
    r"\b(computer|it support|it tech|network|broadcast|media|library|"
    r"technology technician|av|audio.?visual)\b"
)
_TECH_HR = _word_re(r"\b(human resources|hr |payroll|accounting|accounts payable)\b")


def technician_bucket(title: str) -> str:
    t = (title or "").lower()
    if _TECH_HEALTH.search(t):
        return "Health"
    if _TECH_IT.search(t):
        return "IT & Technology"
    if _TECH_HR.search(t):
        return "HR, Finance & Legal"
    return "Facilities, Trades, Security & Transportation"


_LM_ATHLETICS = _word_re(r"\b(swimming|swim instructor|coach|athletic)\b")
_LM_JROTC = _word_re(r"\b(jrotc|naval science|military science)\b")
_LM_FOOD = _word_re(r"\b(food service|nutrition|cafeteria|kitchen|chef|cook)\b")
_LM_FAC = _word_re(
    r"\b(groundskeeper|grounds|facilities|maintenance|custodial|hvac|plumber|"
    r"electrician|driver|bus driver|sub bus|route bus)\b"
)
_LM_IT = _word_re(
    r"\b(information technology|database administrator|network|"
    r"systems administrator|multimedia|data analyst|peoplesoft|technology operations)\b"
)
_LM_HEALTH = _word_re(
    r"\b(bcba|speech and language|speech language|slp|occupational therapist|"
    r"physical therapist|nurse|nursing|behavioral|behavior analyst)\b"
)
_LM_HR = _word_re(
    r"\b(accounting|budget|payroll|human resources|hr |recruiting|recruiter|"
    r"benefits|labor relations|alumni relations|communications|wellness|"
    r"alternative licensure|staff belonging|council member|database administrator)\b"
)
_LM_SUB = _word_re(r"\b(substitute|sub teacher|teacher pool)\b")
_LM_TEMPS = _word_re(r"\b(student teacher|intern)\b")
_LM_PARA = _word_re(
    r"\b(intensive learning|staff assistant|math assistant|student services coor)\b"
)


def llm_manual_bucket(title: str) -> str:
    t = (title or "").lower()
    if _LM_ATHLETICS.search(t):
        return "Athletics & Coaching"
    if _LM_JROTC.search(t):
        return "JROTC"
    if _LM_FOOD.search(t):
        return "Food Service & Nutrition"
    if _LM_FAC.search(t):
        return "Facilities, Trades, Security & Transportation"
    if _LM_IT.search(t):
        return "IT & Technology"
    if _LM_HEALTH.search(t):
        return "Health"
    if _LM_HR.search(t):
        return "HR, Finance & Legal"
    if _LM_SUB.search(t):
        return "Substitutes"
    if _LM_TEMPS.search(t):
        return "Temps, Student Workers & Interns"
    if _LM_PARA.search(t):
        return "Paraeducator / Aide"
    return "HR, Finance & Legal"


@pytest.mark.parametrize(
    "title,expected",
    [
        ("Behavior Technician", "Health"),
        ("HVAC Technician", "Facilities, Trades, Security & Transportation"),
        ("IT Support Technician", "IT & Technology"),
        ("HR Technician", "HR, Finance & Legal"),
        ("Library Technician", "IT & Technology"),
        ("Payroll Technician", "HR, Finance & Legal"),
    ],
)
def test_technician_router(title, expected):
    assert technician_bucket(title) == expected


@pytest.mark.parametrize(
    "title,expected",
    [
        ("Swimming Instructor", "Athletics & Coaching"),
        ("Bus Driver", "Facilities, Trades, Security & Transportation"),
        ("BCBA", "Health"),
        ("Recruiter", "HR, Finance & Legal"),
        ("JROTC Instructor", "JROTC"),
        ("Cafeteria Worker", "Food Service & Nutrition"),
        ("Substitute Teacher", "Substitutes"),
        ("Student Teacher Placement", "Temps, Student Workers & Interns"),
        ("Random Director", "HR, Finance & Legal"),  # default catch-all
    ],
)
def test_llm_manual_router(title, expected):
    assert llm_manual_bucket(title) == expected
