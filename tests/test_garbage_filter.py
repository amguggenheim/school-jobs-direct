"""Tests for `artemis.utils.garbage_filter`.

Locks the precision contract: drops obvious noise, keeps anything with
positive signal, defers ambiguous cases to the scorer.
"""
from __future__ import annotations

import pytest

from artemis.utils.garbage_filter import is_garbage


# ── Drops (negative-only) ──────────────────────────────────────────────────

@pytest.mark.parametrize("filename", [
    "board_agenda_april_2024.pdf",
    "school_board_minutes_2024.pdf",
    "district_policy_3140.pdf",
    "spring_newsletter_2024.pdf",
    "school_calendar_2024-2025.pdf",
    "staff_directory.pdf",
    "student_handbook_2024.pdf",   # NB: student vs staff — student drops
    "supply_list_grade_3.pdf",
    "lunch_menu_october.pdf",
    "field_trip_permission.pdf",
])
def test_obvious_garbage_dropped(filename):
    v = is_garbage(filename=filename)
    assert not v.keep, f"expected DROP for {filename!r}, got keep ({v.reason})"


def test_bell_schedule_dropped():
    v = is_garbage(url="https://district.org/bell_schedule_2024.pdf",
                   filename="bell_schedule_2024.pdf")
    assert not v.keep


def test_dot_separated_negative_dropped():
    """Dots between tokens (filename.with.dots.pdf) normalize to spaces."""
    v = is_garbage(filename="board.minutes.january.2024.pdf")
    assert not v.keep


# ── Keeps (positive signal) ────────────────────────────────────────────────

@pytest.mark.parametrize("filename", [
    "teacher_salary_schedule_2024.pdf",
    "certified_salary_2024.pdf",
    "negotiated_agreement_2024-2025.pdf",
    "master_agreement_2022-2025.pdf",
    "collective_bargaining_agreement_2024.pdf",
    "compensation_plan_2024.pdf",
    "ratification_summary_2024.pdf",
    "stipend_schedule_2024.pdf",
    "step_and_lane_2024.pdf",
])
def test_positive_signal_kept(filename):
    v = is_garbage(filename=filename)
    assert v.keep, f"expected KEEP for {filename!r}, got drop ({v.reason})"


def test_positive_overrides_negative():
    """A filename with both 'salary' AND 'minutes' — positive wins."""
    v = is_garbage(filename="board_minutes_with_salary_attachment.pdf")
    assert v.keep


def test_staff_handbook_kept():
    """Staff handbooks contain compensation rules for non-union districts —
    keep even though 'handbook' is a negative-only token in isolation."""
    v = is_garbage(filename="staff_handbook_2024-2025.pdf")
    assert v.keep
    assert "handbook" in v.reason.lower()


def test_employee_handbook_kept():
    v = is_garbage(filename="employee_handbook_2024.pdf")
    assert v.keep


def test_personnel_handbook_kept():
    v = is_garbage(filename="personnel_handbook.pdf")
    assert v.keep


# ── Ambiguous (defer) ──────────────────────────────────────────────────────

def test_ambiguous_deferred_to_scorer():
    """No positive, no negative — keep so the scorer can evaluate."""
    v = is_garbage(filename="document_2024.pdf")
    assert v.keep
    assert "defer" in v.reason.lower()


def test_empty_input_kept():
    v = is_garbage()
    assert v.keep
    assert "empty" in v.reason.lower()


def test_empty_strings_kept():
    v = is_garbage(url="", filename="", title="", snippet="")
    assert v.keep


# ── Cross-field signal ─────────────────────────────────────────────────────

def test_positive_in_title_overrides_negative_in_filename():
    """Title has CBA-shaped phrase, filename is generic-policy-shaped —
    title positive wins."""
    v = is_garbage(
        filename="document_2024.pdf",
        title="Master Agreement 2022-2025",
    )
    assert v.keep


def test_negative_in_url_only_dropped():
    """URL alone with only negative signal → drop."""
    v = is_garbage(url="https://district.org/board/agendas/april2024.pdf")
    assert not v.keep


def test_positive_in_snippet_overrides_negative_url():
    """Snippet says 'CBA' — keep regardless of URL having 'agenda'."""
    v = is_garbage(
        url="https://district.org/agenda/foo.pdf",
        snippet="The 2024 negotiated agreement was ratified...",
    )
    assert v.keep


# ── Filter verdict shape ───────────────────────────────────────────────────

def test_verdict_truthy_when_keep():
    v = is_garbage(filename="teacher_salary_2024.pdf")
    assert bool(v) is True


def test_verdict_falsy_when_drop():
    v = is_garbage(filename="board_minutes_2024.pdf")
    assert bool(v) is False


# ── Reason strings (for log + debug) ───────────────────────────────────────

def test_drop_reason_names_negative_token():
    v = is_garbage(filename="newsletter_spring.pdf")
    assert not v.keep
    assert "newsletter" in v.reason.lower()


def test_keep_reason_says_positive_token():
    v = is_garbage(filename="salary_schedule_2024.pdf")
    assert v.keep
    assert "positive" in v.reason.lower()
