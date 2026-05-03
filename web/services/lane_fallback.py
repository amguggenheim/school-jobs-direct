"""Shared lane fallback chain.

When a district doesn't have a row at the requested lane (e.g. Jeffco
returns no PhD data), callers should walk down to the next-highest lane
the district DOES have. This mirrors the behavior of the public salary
calculator (`_resolve_salary_lane` in `web/routes/salary.py`).

Centralized here so comp_lab + salary calculator stay in sync — a change
to the chain only needs editing in one place.
"""
from __future__ import annotations

LANE_FALLBACKS: dict[str, list[str]] = {
    "PhD":   ["EdD", "MA+90", "MA+60", "MA+45", "MA+30", "MA+15", "MA"],
    "EdD":   ["PhD", "MA+90", "MA+60", "MA+45", "MA+30", "MA+15", "MA"],
    "MA+90": ["MA+60", "MA+45", "MA+30", "MA+15", "MA"],
    "MA+60": ["MA+45", "MA+30", "MA+15", "MA"],
    "MA+45": ["MA+30", "MA+15", "MA"],
    "MA+30": ["MA+15", "MA"],
    "MA+15": ["MA"],
    "BA+90": ["BA+60", "BA+45", "BA+30", "BA+15", "BA"],
    "BA+60": ["BA+45", "BA+30", "BA+15", "BA"],
    "BA+45": ["BA+30", "BA+15", "BA"],
    "BA+30": ["BA+15", "BA"],
    "BA+15": ["BA"],
}


def lane_chain(lane: str) -> list[str]:
    """Return [lane, *fallbacks] — the full lookup order for a requested lane."""
    return [lane, *LANE_FALLBACKS.get(lane, [])]
