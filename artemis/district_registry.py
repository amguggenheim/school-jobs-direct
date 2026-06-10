"""Multi-state district registry with state-scoped fuzzy matching.

Generalizes the single-state Colorado CSV format to support arbitrary states.
Each district is uniquely identified by (state, name) to prevent cross-state collisions.

Usage:
    registry = DistrictRegistry.load_csv(Path("data/colorado_districts.csv"), state="CO")
    registry = DistrictRegistry.load_csv(Path("data/delaware_districts.csv"), state="DE")
    registry = DistrictRegistry.load_multi_csv([
        (Path("data/colorado_districts.csv"), "CO"),
        (Path("data/delaware_districts.csv"), "DE"),
    ])

    # Exact lookup
    dist = registry.get("CO", "Denver Public Schools")

    # Fuzzy match within a state (no cross-state collisions)
    matches = registry.fuzzy_match("CO", "Denver")

    # Get all districts in a state
    co_dists = registry.get_by_state("CO")
"""

from __future__ import annotations

import csv
import logging
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


@dataclass
class District:
    """Represents a single school district in the registry.

    Attributes:
        state: Two-letter state code (e.g., "CO", "DE")
        name: Official district name
        domain: Main website domain
        boarddocs_url: BoardDocs portal URL (if applicable)
        diligent_url: Diligent portal URL (if applicable)
        boardbook_url: BoardBook portal URL (if applicable)
        website_url: Main website URL
        portal_type: Type of board portal (diligent, boarddocs, boardbook, etc.)
        county: County name
        coli_index: Cost-of-living index (baseline 100)
        hr_salary_url: Direct link to salary schedule page
    """

    state: str
    name: str
    domain: str
    boarddocs_url: Optional[str] = None
    diligent_url: Optional[str] = None
    boardbook_url: Optional[str] = None
    website_url: Optional[str] = None
    portal_type: Optional[str] = None
    county: Optional[str] = None
    coli_index: Optional[int] = None
    hr_salary_url: Optional[str] = None

    # Extra fields from raw CSV (preserve for downstream compatibility)
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        """Convert to dictionary for serialization."""
        d = {
            "state": self.state,
            "name": self.name,
            "domain": self.domain,
            "boarddocs_url": self.boarddocs_url,
            "diligent_url": self.diligent_url,
            "boardbook_url": self.boardbook_url,
            "website_url": self.website_url,
            "portal_type": self.portal_type,
            "county": self.county,
            "coli_index": self.coli_index,
            "hr_salary_url": self.hr_salary_url,
        }
        d.update(self.extra)
        return d


class DistrictRegistry:
    """Multi-state district registry with state-scoped fuzzy matching.

    Districts are keyed by (state, name) to prevent cross-state collisions.
    All matching operations are scoped to a single state to avoid false positives
    (e.g., "Denver" appearing in multiple states).
    """

    def __init__(self):
        """Initialize empty registry."""
        self.districts: dict[tuple[str, str], District] = {}
        self._state_cache: dict[str, list[District]] = {}

    def load_csv(self, csv_path: Path, state: str) -> DistrictRegistry:
        """Load districts from a single-state CSV file.

        Args:
            csv_path: Path to CSV file
            state: Two-letter state code (e.g., "CO", "DE")

        Returns:
            self for chaining

        Raises:
            FileNotFoundError: If CSV file does not exist
        """
        if not csv_path.exists():
            raise FileNotFoundError(f"District CSV not found: {csv_path}")

        with open(csv_path, encoding="utf-8") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames is None:
                logger.warning(f"Empty CSV file: {csv_path}")
                return self

            for row in reader:
                if not row.get("district") or not row["district"].strip():
                    continue  # Skip empty rows

                name = row["district"].strip()
                dist = District(
                    state=state,
                    name=name,
                    domain=row.get("domain", "").strip() or "",
                    boarddocs_url=row.get("boarddocs_url", "").strip() or None,
                    diligent_url=row.get("diligent_url", "").strip() or None,
                    boardbook_url=row.get("boardbook_url", "").strip() or None,
                    website_url=row.get("website_url", "").strip() or None,
                    portal_type=row.get("portal_type", "").strip() or None,
                    county=row.get("county", "").strip() or None,
                    coli_index=_parse_int(row.get("coli_index", "")),
                    hr_salary_url=row.get("hr_salary_url", "").strip() or None,
                )

                # Preserve any extra columns
                standard_cols = {
                    "district", "domain", "boarddocs_url", "diligent_url",
                    "boardbook_url", "website_url", "portal_type", "county",
                    "coli_index", "hr_salary_url"
                }
                for key, val in row.items():
                    if key not in standard_cols and val.strip():
                        dist.extra[key] = val.strip()

                key = (state, name)
                self.districts[key] = dist

                # Invalidate cache
                self._state_cache.pop(state, None)

        logger.info(
            f"Loaded {len([d for (s, _), d in self.districts.items() if s == state])} "
            f"districts from {state}"
        )
        return self

    def load_multi_csv(self, paths: list[tuple[Path, str]]) -> DistrictRegistry:
        """Load districts from multiple state CSVs.

        Args:
            paths: List of (csv_path, state_code) tuples.
                   Process in order; earlier CSVs win on name collisions.

        Returns:
            self for chaining
        """
        for csv_path, state in paths:
            self.load_csv(csv_path, state)
        return self

    def get_by_state(self, state: str) -> list[District]:
        """Get all districts in a state.

        Results are cached for performance.

        Args:
            state: Two-letter state code

        Returns:
            List of District objects, sorted by name
        """
        if state in self._state_cache:
            return self._state_cache[state]

        dists = sorted(
            [d for (s, _), d in self.districts.items() if s == state],
            key=lambda d: d.name,
        )
        self._state_cache[state] = dists
        return dists

    def fuzzy_match(
        self, state: str, query: str, threshold: float = 0.7
    ) -> list[District]:
        """Fuzzy match districts within a state.

        Prevents cross-state collisions by restricting search to a single state.
        Results are sorted by match ratio (highest first).

        Args:
            state: Two-letter state code
            query: Search string (partial name OK)
            threshold: Minimum match ratio (0.0-1.0, default 0.7 for >70% match)

        Returns:
            List of matching District objects, sorted by match ratio (descending)
        """
        state_districts = self.get_by_state(state)
        query_lower = query.lower()
        matches = []

        for dist in state_districts:
            dist_name_lower = dist.name.lower()

            # Try exact substring match first (cheap)
            if query_lower in dist_name_lower:
                matches.append((1.0, dist))
                continue

            # Try fuzzy match
            ratio = SequenceMatcher(None, query_lower, dist_name_lower).ratio()
            if ratio >= threshold:
                matches.append((ratio, dist))

        # Sort by ratio descending
        return [d for _, d in sorted(matches, key=lambda x: -x[0])]

    def get(self, state: str, name: str) -> Optional[District]:
        """Get exact district by state + name.

        Falls back to fuzzy match if exact name not found.

        Args:
            state: Two-letter state code
            name: District name

        Returns:
            District object, or None if not found
        """
        key = (state, name)
        if key in self.districts:
            return self.districts[key]

        # Fallback to fuzzy match
        matches = self.fuzzy_match(state, name)
        if matches:
            return matches[0]

        return None

    def all_districts(self) -> list[District]:
        """Get all districts across all states.

        Returns:
            List of all District objects, sorted by (state, name)
        """
        return sorted(self.districts.values(), key=lambda d: (d.state, d.name))

    def count_by_state(self) -> dict[str, int]:
        """Get district count per state.

        Returns:
            Dict mapping state code to district count
        """
        result = {}
        for state in set(s for s, _ in self.districts.keys()):
            result[state] = len(self.get_by_state(state))
        return dict(sorted(result.items()))


def _parse_int(val: str | None) -> Optional[int]:
    """Parse integer from string, return None if empty or unparseable."""
    if not val or not val.strip():
        return None
    try:
        return int(val.strip())
    except ValueError:
        return None
