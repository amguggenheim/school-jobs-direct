"""Additive smoke checks for compound-kill scoring contract.

Behavioral coverage lives in test_artemis_scorer_compound_kill.py.
These checks lock down concrete edge cases that aren't covered there.
"""
from __future__ import annotations

import pytest

from artemis.utils.scorer import score


@pytest.mark.parametrize(
    "url",
    [
        "https://example.org/hr/substitute_teacher_pay.pdf",
        "https://example.org/files/bus_driver_salary_schedule.pdf",
    ],
)
def test_compound_kill_with_relevance_scores_positive(url):
    """Kill word + positive signal in same URL → net positive."""
    assert score(url=url) > 0


def test_kill_phrase_is_hard_kill_even_with_relevance():
    """Kill phrases (multi-word, unambiguous) are not downgraded."""
    s = score(url="https://example.org/teacher_bell_schedule.pdf")
    assert s == -1000
