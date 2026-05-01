"""Active gap-hunter — turns the system from passive collector into
gap-aware scout.

Without this, Artemis runs the same wayback/direct/ddg scouts for every
district every time, regardless of which years that district is already
covered for. With it, a district that has 2019, 2021, 2022 in the
salary_rules table but is missing 2020 will trigger a year-targeted
deeper search (per-year wayback iteration with the wider 36-month window)
specifically for the 2020 gap.

This complements the per-year wayback mode (Artemis v2 #2) — that
provides the *capability* to query a specific year; this provides the
*decision* about which year to query for which district.
"""
from __future__ import annotations

import logging
import re
from typing import Optional

logger = logging.getLogger("artemis")

# School year range we care about. 2018 is the floor (most districts
# don't have public records older than this online); current_year + 1
# is the ceiling (next year's contracts often surface in spring).
_FLOOR_YEAR = 2018
_CEILING_OFFSET = 1  # current_year + 1

# Maximum gap years to surface per district per run — keeps the
# downstream wayback per-year loop bounded.
_MAX_GAPS_PER_DISTRICT = 5


def _current_year() -> int:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).year


def _parse_school_year_start(school_year: str) -> Optional[int]:
    """Turn a school-year string into the start year integer.

    `2024-2025` → 2024
    `2024-25`   → 2024
    `2024`      → 2024
    `garbage`   → None
    """
    if not school_year:
        return None
    m = re.match(r"\s*(20\d\d)", school_year)
    if not m:
        return None
    return int(m.group(1))


def find_year_gaps_for_district(db, district_name: str) -> list[int]:
    """Return the list of school-year start integers that this district
    is MISSING from its salary_rules coverage.

    "Missing" means: the floor-to-ceiling year range has gaps that aren't
    represented in salary_rules. Status doesn't matter — staged/active/
    archived rows all count as covered for gap-detection purposes.

    Returns [] when:
      - The district has no salary_rules rows at all (not a gap, just
        absent — handle via initial-acquisition workflow, not gap hunter)
      - DB query fails

    Examples:
      Has 2019, 2020, 2021, 2022, 2023, 2024 → no gaps → []
      Has 2019,       2021, 2022, 2023, 2024 → [2020]
      Has 2019,       2021,       2023       → [2020, 2022]
      Has only 2024                          → [] (no internal gaps)
    """
    if not db or not district_name:
        return []
    try:
        with db._cursor() as cur:
            cur.execute(
                "SELECT school_year FROM salary_rules WHERE district_name = %s",
                (district_name,),
            )
            rows = cur.fetchall()
    except Exception as exc:
        logger.warning(
            "gap_hunter: salary_rules query failed for %s: %s",
            district_name, exc,
        )
        return []

    covered: set[int] = set()
    for r in rows:
        start = _parse_school_year_start(r[0] if isinstance(r, (list, tuple)) else r.get("school_year"))
        if start is not None:
            covered.add(start)

    if not covered:
        # No rows at all → not a gap, an initial-acquisition case
        return []

    lo = max(_FLOOR_YEAR, min(covered))
    hi = max(covered)  # only look for INTERNAL gaps, not future years
    gaps = [y for y in range(lo, hi + 1) if y not in covered]
    return gaps[:_MAX_GAPS_PER_DISTRICT]


def gap_aware_target_years(
    db,
    district_name: str,
    *,
    include_recent: bool = True,
) -> list[int]:
    """Return the target years to feed into wayback.discover_per_year.

    Combines:
      - Internal gaps (years inside the district's existing range that
        aren't covered)
      - Recent years (current and prior) if `include_recent` and they
        aren't already covered — keeps freshness for active districts

    Returns [] when there's nothing useful to target.
    """
    gaps = set(find_year_gaps_for_district(db, district_name))

    if include_recent:
        cy = _current_year()
        for y in (cy, cy - 1):
            # Only add if not already covered. Use a fresh query? Cheaper
            # to just include — wayback's per-year cache will hit if we
            # already scouted this year recently.
            gaps.add(y)

    if not gaps:
        return []

    return sorted(g for g in gaps if g >= _FLOOR_YEAR)


__all__ = [
    "find_year_gaps_for_district",
    "gap_aware_target_years",
]
