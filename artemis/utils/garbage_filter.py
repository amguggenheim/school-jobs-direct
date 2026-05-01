"""Cheap pre-filter — garbage suppression before content-verify.

The 2026-05-01 URL-tier-to-filter refactor pushes more candidates through
to download + content-verify. Without a coarse pre-filter, the verifier
becomes the cost bottleneck (each call is one or more pdftotext + maybe
OCR + maybe pdfinfo subprocess invocations).

This filter is:
  - Near-zero cost (string operations, no I/O)
  - Tuned for safe rejection — high precision on dropping garbage,
    very low rate of dropping real candidates (target <5%)
  - Independent of URL-tier: works on filename + title + snippet alone,
    so it stays useful even when URL is opaque

Drops candidates whose only signal is generic non-salary content:
  - "agenda", "minutes", "policy", "handbook", "newsletter",
    "calendar", "directory", "policies", etc.
  - …UNLESS they ALSO carry a strong positive signal (CBA, salary,
    teacher, certified, etc.)

This is NOT a scorer — it returns a binary keep/drop verdict. Borderline
cases pass through to the unified scorer for full ranking.
"""
from __future__ import annotations

import re
from dataclasses import dataclass


# Generic-noise tokens that appear on basically every K-12 district site
# and don't usually signal salary/CBA content. When ALL signal in a
# candidate is dominated by these, drop without download.
_NEGATIVE_TOKENS = (
    "agenda", "agendas",
    "minutes",
    "policy", "policies",
    "newsletter", "newsletters",
    "calendar", "calendars",
    "directory", "directories",
    "handbook", "handbooks",   # student/parent — staff handbooks are kept by positive tokens
    "flyer", "flyers",
    "brochure", "brochures",
    "yearbook",
    "report-card", "report card", "report_card",
    "menu", "menus",
    "bell-schedule", "bell schedule", "bell_schedule",
    "fee-schedule", "fee schedule", "fee_schedule",
    "lunch-menu", "lunch menu", "lunch_menu",
    "transportation",
    "supply-list", "supply list", "supply_list",
    "field-trip", "field trip", "field_trip",
)

# Strong positive tokens — if any of these are present, we keep the
# candidate regardless of how many negative tokens it has. Staff handbooks
# can carry compensation language, so handbook passes when paired with
# "staff" or "employee".
_POSITIVE_TOKENS = (
    "salary", "cba", "negotiated", "agreement", "compensation",
    "bargaining", "stipend", "wage",
    "step and lane", "step_and_lane", "step-and-lane",
    "pay scale", "pay schedule", "pay grade",
    "salary schedule", "salary_schedule", "salary-schedule",
    "master agreement", "master_agreement", "master-agreement",
    "teacher pay", "teacher_pay", "teacher-pay",
    "certified salary", "licensed salary",
    "compensation plan",
    "ratification",
)

# Compound tokens that score positive only when paired with the right context.
# E.g., "handbook" alone is negative; "staff handbook" / "employee handbook" /
# "personnel handbook" are positive (compensation rules live there for
# non-union districts).
_HANDBOOK_RESCUE = (
    "staff handbook", "employee handbook", "personnel handbook",
    "staff_handbook", "employee_handbook", "personnel_handbook",
    "staff-handbook", "employee-handbook", "personnel-handbook",
)


@dataclass
class FilterVerdict:
    keep: bool
    reason: str

    def __bool__(self) -> bool:
        return self.keep


def _normalize(text: str) -> str:
    """Lowercase + collapse separators so 'salary_schedule' and
    'salary schedule' and 'salary-schedule' all match the same patterns."""
    return re.sub(r"[_\-\.]+", " ", (text or "").lower())


def _has_any(text_norm: str, tokens) -> bool:
    return any(t in text_norm for t in tokens)


def is_garbage(
    *,
    url: str = "",
    filename: str = "",
    title: str = "",
    snippet: str = "",
) -> FilterVerdict:
    """Return whether the candidate looks like generic K-12 noise.

    Inputs are the same shape the unified scorer takes; pass whichever
    fields the scout yielded.

    Decision rule:
      - has any positive token (in any field) → KEEP
      - has any handbook-rescue phrase → KEEP (covers staff/employee
        handbooks that may carry compensation rules)
      - otherwise has any negative token → DROP
      - none of the above → KEEP (defer to scorer)

    The default is to keep, not drop. Pre-filter only fires when the
    signal-to-noise ratio is unambiguously bad.
    """
    combined = " ".join(filter(None, [url, filename, title, snippet]))
    text_norm = _normalize(combined)

    if not text_norm:
        # Nothing to evaluate — defer to the scorer (may still get 0).
        return FilterVerdict(keep=True, reason="empty input")

    # Positive signal — always keep
    if _has_any(text_norm, _POSITIVE_TOKENS):
        return FilterVerdict(keep=True, reason="positive token present")

    # Handbook rescue — staff/employee/personnel handbooks pass
    if _has_any(text_norm, _HANDBOOK_RESCUE):
        return FilterVerdict(keep=True, reason="staff-handbook context")

    # Negative-only signal — drop
    if _has_any(text_norm, _NEGATIVE_TOKENS):
        # Find which negative token tripped it for the reason string
        hit = next(t for t in _NEGATIVE_TOKENS if t in text_norm)
        return FilterVerdict(keep=False, reason=f"negative token: {hit!r}")

    # Neither positive nor negative signal — defer
    return FilterVerdict(keep=True, reason="no clear signal — defer to scorer")


__all__ = ["FilterVerdict", "is_garbage"]
