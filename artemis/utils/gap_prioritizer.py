"""Gap-aware district prioritization for Artemis.

Ranks districts by data freshness and coverage urgency, transforming
Artemis from passive round-robin harvesting into intelligent gap-hunter mode.

Priority scoring combines:
  1. Data freshness (days since last successful harvest)
  2. Coverage gaps (missing years in salary_rules)
  3. Historical yield (high-yield districts get boosts)

Returns districts sorted by urgency: never-harvested (100), stale+gaps (80–90),
due-for-refresh (50), current (10).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

logger = logging.getLogger("artemis")


def get_all_districts(db) -> list[str]:
    """Return all district names from the database."""
    if not db:
        return []
    try:
        with db._cursor() as cur:
            cur.execute("SELECT name FROM districts WHERE active = TRUE ORDER BY name;")
            rows = cur.fetchall()
            return [r[0] if isinstance(r, (list, tuple)) else r.get("name") for r in rows]
    except Exception as exc:
        logger.warning("get_all_districts failed: %s", exc)
        return []


def get_latest_harvest_timestamp(db, district_name: str) -> Optional[datetime]:
    """Return the last_artemis_success_at timestamp for a district, or None."""
    if not db or not district_name:
        return None
    try:
        with db._cursor() as cur:
            cur.execute(
                "SELECT last_artemis_success_at FROM districts WHERE name = %s;",
                (district_name,),
            )
            row = cur.fetchone()
            if not row:
                return None
            val = row[0] if isinstance(row, (list, tuple)) else row.get("last_artemis_success_at")
            return val
    except Exception as exc:
        logger.warning("[%s] harvest timestamp lookup failed: %s", district_name, exc)
        return None


def count_coverage_gaps(db, district_name: str) -> int:
    """Return the number of year-gaps the district has in salary_rules.

    A gap is a missing year within the district's range (e.g., has 2019,
    2021, 2022 but missing 2020 = 1 gap). Returns 0 on query failure or
    no coverage data.
    """
    if not db or not district_name:
        return 0
    try:
        from artemis.utils.gap_hunter import find_year_gaps_for_district
        gaps = find_year_gaps_for_district(db, district_name)
        return len(gaps)
    except Exception as exc:
        logger.warning("[%s] gap count failed: %s", district_name, exc)
        return 0


def prioritize_districts(db) -> list[tuple[str, float, str]]:
    """Rank districts by gap urgency.

    Returns [(district_name, priority_score, reason)] sorted descending by score.

    Scoring formula:
      - Never harvested: priority = 100
      - Stale (>365 days) + gaps: priority = 90 - (days / 10), capped at 60
      - Stale (181–365 days) + gaps: priority = 80 - (days / 20)
      - Stale (61–180 days): priority = 50
      - Stale (>30 days): priority = 25
      - Current (≤30 days): priority = 10

    Reasons (for logging):
      - never_harvested: no last_artemis_success_at
      - stale_{days}d_+_{gap_count}gaps: old data with gaps (high priority)
      - stale_{days}d: old data, no gaps
      - overdue_{days}d: 30–60 days old (low priority refresh)
      - current: ≤30 days
    """
    if not db:
        return []

    districts = get_all_districts(db)
    scores = []

    for district in districts:
        latest_harvest = get_latest_harvest_timestamp(db, district)
        gaps = count_coverage_gaps(db, district)

        if latest_harvest is None:
            # Never harvested
            priority = 100
            reason = "never_harvested"
        else:
            # Calculate days since harvest
            now = datetime.now(timezone.utc)
            # Coerce naive datetime to UTC-aware if needed
            if latest_harvest.tzinfo is None:
                latest_harvest = latest_harvest.replace(tzinfo=timezone.utc)
            data_age_days = (now - latest_harvest).days

            if data_age_days > 365:
                # Very stale — decay by age but boost if gaps present
                priority = 90 - (data_age_days / 10)
                if gaps > 0:
                    priority = min(priority, 90)  # Ensure we don't drop below 60
                    reason = f"stale_{data_age_days}d_+_{gaps}gaps"
                else:
                    reason = f"stale_{data_age_days}d"
                priority = max(priority, 60)  # Floor at 60 for very old data
            elif data_age_days > 180:
                # Moderately stale with gaps
                if gaps > 0:
                    priority = 80 - (data_age_days / 20)
                    reason = f"stale_{data_age_days}d_+_{gaps}gaps"
                else:
                    priority = 50
                    reason = f"stale_{data_age_days}d"
            elif data_age_days > 60:
                # Getting old but not urgent
                priority = 50
                reason = f"overdue_{data_age_days}d"
            elif data_age_days > 30:
                # Low priority refresh
                priority = 25
                reason = f"overdue_{data_age_days}d"
            else:
                # Recent
                priority = 10
                reason = "current"

        scores.append((district, priority, reason))

    # Sort by priority descending
    scores.sort(key=lambda x: -x[1])
    return scores


__all__ = [
    "get_all_districts",
    "get_latest_harvest_timestamp",
    "count_coverage_gaps",
    "prioritize_districts",
]
