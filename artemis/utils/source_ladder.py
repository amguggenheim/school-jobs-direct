"""Adaptive source ladder — dynamically order scouts by historical yield.

Queries artemis_source_runs to prioritize high-yield sources and stop early
when gap-aware target years are covered.

Design: Part 2 of artemis_improvements_design.md.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger("artemis")


class SourceYield:
    """Historical yield statistics for a (district, scraper) pair."""

    def __init__(
        self,
        scraper: str,
        attempts: int,
        total_downloaded: int,
        last_run_at: Optional[datetime] = None,
    ):
        self.scraper = scraper
        self.attempts = attempts
        self.total_downloaded = total_downloaded
        self.last_run_at = last_run_at or datetime.now(timezone.utc)

    def is_productive(self) -> bool:
        """True if this scraper has historically downloaded candidates."""
        return self.total_downloaded > 0

    def is_stale(self, days: int = 7) -> bool:
        """True if last run is older than N days."""
        if not self.last_run_at:
            return True
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        return self.last_run_at < cutoff


def fetch_source_yields(
    db,
    district_name: str,
    days: int = 30,
) -> Dict[str, SourceYield]:
    """Query artemis_source_runs for this district's per-scraper history.

    Returns empty dict if db is None or query fails (graceful degradation).
    """
    if not db:
        return {}

    try:
        stats = db.get_artemis_source_stats(district_name, days=days)
    except Exception as exc:
        logger.warning(
            "[%s] fetch_source_yields failed: %s — using full ladder fallback",
            district_name, exc,
        )
        return {}

    yields: Dict[str, SourceYield] = {}
    for row in stats:
        scraper = row.get("scraper")
        if not scraper:
            continue
        yield_obj = SourceYield(
            scraper=scraper,
            attempts=row.get("attempts", 0) or 0,
            total_downloaded=row.get("total_downloaded") or 0,
            last_run_at=row.get("last_run_at"),
        )
        yields[scraper] = yield_obj

    return yields


def build_adaptive_ladder(
    scrapers: List[str],
    db,
    district_name: str,
) -> Tuple[List[str], Dict[str, SourceYield]]:
    """Reorder scrapers by historical yield, grouping into tiers.

    Returns (ordered_scrapers, yields_dict).

    Tier 1 (High Yield): scrapers with total_downloaded > 0, sorted DESC.
    Tier 2 (Medium Yield): scrapers with attempts > 0 but total_downloaded = 0.
    Tier 3 (Unexplored): scrapers with no history.

    Returns Tier 1 + Tier 2 by default. Tier 3 is held back for fallback
    only if gap coverage fails (not implemented in this version).

    Graceful degradation: if DB is unavailable or yields are empty,
    returns the input scrapers list unchanged.
    """
    yields = fetch_source_yields(db, district_name, days=30)

    # If no yield data (no DB or no history), use original order
    if not yields:
        logger.info("[%s] adaptive ladder: no DB data — using default scraper order", district_name)
        return scrapers, {}

    # Tier 1: productive (downloaded > 0), sorted by downloads DESC
    tier1 = []
    for s in scrapers:
        if s in yields and yields[s].is_productive():
            tier1.append(s)
    tier1.sort(key=lambda s: yields[s].total_downloaded, reverse=True)

    # Tier 2: tried but unproductive (attempts > 0, downloaded = 0)
    tier2 = []
    for s in scrapers:
        if s not in tier1:
            y = yields.get(s, SourceYield(s, 0, 0))
            if y.attempts > 0:
                tier2.append(s)

    # Tier 3: unexplored (no history)
    tier3 = []
    for s in scrapers:
        if s not in tier1 and s not in tier2:
            tier3.append(s)

    # For now, return Tier 1 + Tier 2; Tier 3 added only on demand if needed
    ordered = tier1 + tier2

    # Log the ladder composition
    logger.info(
        "[%s] adaptive ladder: Tier 1 (%d productive): %s | "
        "Tier 2 (%d zero): %s | Tier 3 (%d new): %s",
        district_name,
        len(tier1),
        tier1[:3] if tier1 else "(none)",
        len(tier2),
        tier2[:3] if tier2 else "(none)",
        len(tier3),
        tier3[:3] if tier3 else "(none)",
    )

    return ordered, yields


def _parse_school_year_start(school_year: str) -> Optional[int]:
    """Extract school-year start integer from a year string.

    Reused from gap_hunter.py pattern:
      `2024-2025` → 2024
      `2024-25` → 2024
      `2024` → 2024
      `garbage` → None
    """
    if not school_year:
        return None
    m = re.match(r"\s*(20\d\d)", school_year)
    return int(m.group(1)) if m else None


def years_covered_in_candidates(candidates: List[dict]) -> set[int]:
    """Extract school-year start integers from candidate metadata.

    Looks at the `year` field (e.g. from candidate dicts returned by
    scout functions) and pulls the first 4-digit year starting with "20".

    Returns empty set if no years are found.
    """
    years: set[int] = set()
    for cand in candidates:
        year_str = cand.get("year", "")
        start = _parse_school_year_start(year_str)
        if start is not None:
            years.add(start)
    return years


def check_gap_covered(
    candidates: List[dict],
    target_years: List[int],
) -> bool:
    """Check if all target years are represented in candidates.

    Returns True if `target_years` is empty or if every year in `target_years`
    is found in at least one candidate's `year` field.

    Returns False if any target year is missing.

    Never raises — on year-extraction failure, returns False (conservative:
    assume gap is NOT covered, keep scouting).
    """
    if not target_years:
        return True  # No target years → considered "covered"

    try:
        covered_years = years_covered_in_candidates(candidates)
        gap_years_set = set(target_years)
        return gap_years_set.issubset(covered_years)
    except Exception as exc:
        # Year extraction failed — assume worst case (gap NOT covered)
        logger.warning("check_gap_covered failed: %s — assuming gap not covered", exc)
        return False
