"""End-to-end tests for utils.text_match.matches_any_title_with_attribution.

Exercises the REAL function against the real config/job_titles.txt — no
mocks. The orchestrator and recent-categorizations cache replayability all
depend on this function returning the right (category, pattern, section)
tuple, so it deserves coverage that doesn't go through patched layers.

Note: matches_any_title_with_attribution does NOT apply exclusions — that's
is_excluded()'s job. So an "excluded" title from a categorizer perspective
is one that simply has no matching category pattern (returns None tuple).
"""
from __future__ import annotations

from pathlib import Path

import pytest

from utils.config_loader import load_job_titles
from utils.text_match import matches_any_title_with_attribution

REPO_ROOT = Path(__file__).resolve().parent.parent
JOB_TITLES_PATH = str(REPO_ROOT / "config" / "job_titles.txt")


@pytest.fixture(scope="module")
def title_categories():
    return load_job_titles(JOB_TITLES_PATH)


def test_athletics_coach_does_not_categorize(title_categories):
    """A bare 'Football Coach' has no positive category pattern — only an
    exclusion. The categorizer should return (None, None, None); the
    exclusion layer above handles dropping it."""
    cat, _pattern, _section = matches_any_title_with_attribution(
        "Football Coach", title_categories, ""
    )
    assert cat is None


def test_music_teacher_categorizes_as_secondary(title_categories):
    cat, pattern, section = matches_any_title_with_attribution(
        "Music Teacher", title_categories, ""
    )
    assert cat == "secondary"
    assert pattern is not None and "music" in pattern.lower()
    assert section == "secondary"


def test_theater_teacher_categorizes_as_secondary(title_categories):
    cat, pattern, section = matches_any_title_with_attribution(
        "Theater Teacher", title_categories, ""
    )
    assert cat == "secondary"
    assert pattern is not None and (
        "theater" in pattern.lower() or "drama" in pattern.lower()
    )
    assert section == "secondary"


def test_drama_teacher_categorizes_as_secondary(title_categories):
    cat, _pattern, section = matches_any_title_with_attribution(
        "Drama Teacher", title_categories, ""
    )
    assert cat == "secondary"
    assert section == "secondary"


def test_excluded_only_title_returns_none_tuple(title_categories):
    """A pure custodian title has no positive category — categorizer returns
    None and the exclusion layer catches it elsewhere."""
    cat, pattern, section = matches_any_title_with_attribution(
        "Custodian", title_categories, ""
    )
    assert (cat, pattern, section) == (None, None, None)


def test_unmatched_title_returns_none_tuple(title_categories):
    """A title with no pattern hit at all returns the empty tuple."""
    cat, pattern, section = matches_any_title_with_attribution(
        "Quantum Reticulator Engineer", title_categories, ""
    )
    assert (cat, pattern, section) == (None, None, None)


def test_principal_wins_over_school_level(title_categories):
    """Phase 1 (admin) precedes phase 2 (school level): a principal title
    even at an elementary school must categorize as school_admin."""
    cat, _pattern, section = matches_any_title_with_attribution(
        "Principal, Elementary", title_categories, "Lincoln Elementary School"
    )
    assert cat == "school_admin"
    assert section == "school_admin"
