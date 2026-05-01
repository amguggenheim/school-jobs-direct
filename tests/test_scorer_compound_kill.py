"""Additive smoke checks for compound-kill scoring contract.

Behavioral coverage lives in test_artemis_scorer_compound_kill.py.
These checks lock down concrete edge cases that aren't covered there.
"""
from __future__ import annotations

import pytest

from artemis.utils.scorer import score


@pytest.mark.parametrize(
    "url,filename",
    [
        ("https://example.org/hr/substitute_teacher_pay.pdf",
         "substitute_teacher_pay.pdf"),
        ("https://example.org/files/bus_driver_salary_schedule.pdf",
         "bus_driver_salary_schedule.pdf"),
    ],
)
def test_compound_kill_with_relevance_scores_positive(url, filename):
    """Kill word in URL + positive signal in filename/title → rich-tier
    compensates for URL-tier soft-kill, net positive.

    Per the 2026-05-01 refactor (URL-tier-to-filter), URL alone no longer
    scores positively. Production orchestrator always supplies a filename
    derived from the URL, which carries the same signal into rich-tier.
    Here we mirror that real call shape — score() gets URL + filename,
    just like every real call site.
    """
    assert score(url=url, filename=filename) > 0


def test_kill_phrase_is_hard_kill_even_with_relevance():
    """Kill phrases (multi-word, unambiguous) are not downgraded."""
    s = score(url="https://example.org/teacher_bell_schedule.pdf")
    assert s == -1000
