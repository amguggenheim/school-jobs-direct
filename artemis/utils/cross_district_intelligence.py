"""Cross-district intelligence for Artemis — detect patterns across districts.

Analyzes successful harvests to identify related districts likely to have
similar documents. Four pattern types:

  1. Union associations — districts sharing the same union
  2. BoardDocs shortnames — districts using the same board portal
  3. Negotiation clusters — districts that bargained together
  4. Neighboring districts — geographically adjacent districts in the same region

These patterns are used to:
  - Suggest next districts to harvest after a successful run
  - Prioritize multi-district sweeps with shared characteristics
  - Plan gap-aware harvests (if District A negotiated with B and C, prioritize
    all three in the same sweep)
"""
from __future__ import annotations

import csv
import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from storage.postgres_db import PostgresDB

logger = logging.getLogger("artemis")


class CrossDistrictIntelligence:
    """Detect and leverage patterns across districts."""

    def __init__(self, db: Optional[PostgresDB] = None, districts_csv: Optional[Path] = None):
        """Initialize cross-district intelligence.

        Args:
            db: PostgresDB instance (optional, for union map + manifest queries)
            districts_csv: Path to data/colorado_districts.csv (optional, for registry)
        """
        self.db = db
        self.districts_csv = districts_csv or (
            Path(__file__).resolve().parent.parent.parent / "data" / "colorado_districts.csv"
        )

        # Load registry once at init
        self._registry = self._load_registry()

        # Build indices for fast queries
        self._domain_index: dict[str, list[str]] = {}  # domain → [districts]
        self._portal_index: dict[str, list[str]] = {}  # portal_type+shortname → [districts]
        self._county_index: dict[str, list[str]] = {}  # county → [districts]
        self._build_indices()

    # ---------------------------------------------------------------- Registry
    def _load_registry(self) -> dict[str, dict]:
        """Load districts from CSV into memory.

        Returns:
            {district_name: {domain, county, portal_type, boarddocs_url, ...}}
        """
        registry = {}
        if not self.districts_csv.exists():
            logger.warning("districts CSV not found: %s", self.districts_csv)
            return registry

        try:
            with open(self.districts_csv, newline="", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    if not row.get("district"):
                        continue
                    name = row["district"].strip()
                    registry[name] = {
                        "domain": row.get("domain", "").strip(),
                        "county": row.get("county", "").strip(),
                        "portal_type": row.get("portal_type", "").strip(),
                        "boarddocs_url": row.get("boarddocs_url", "").strip(),
                        "diligent_url": row.get("diligent_url", "").strip(),
                        "boardbook_url": row.get("boardbook_url", "").strip(),
                        "website_url": row.get("website_url", "").strip(),
                        "coli_index": row.get("coli_index", "").strip(),
                    }
        except Exception as e:
            logger.warning("Failed to load districts CSV: %s", e)

        return registry

    # ---------------------------------------------------------------- Indexing
    def _build_indices(self) -> None:
        """Build lookup indices from registry."""
        for district, row in self._registry.items():
            domain = row.get("domain", "").strip()
            county = row.get("county", "").strip()
            portal_type = row.get("portal_type", "").strip()

            # Domain → districts
            if domain:
                self._domain_index.setdefault(domain, []).append(district)

            # County → districts
            if county:
                self._county_index.setdefault(county, []).append(district)

            # Portal shortname → districts
            # Extract shortname from BoardDocs URL: go.boarddocs.com/co/{shortname}/Board.nsf
            if portal_type == "boarddocs":
                url = row.get("boarddocs_url", "")
                if url:
                    m = re.search(r"/co/([a-z0-9]+)/Board", url)
                    if m:
                        shortname = m.group(1)
                        key = f"boarddocs:{shortname}"
                        self._portal_index.setdefault(key, []).append(district)

    # ================================================================ Pattern Detection
    def find_related_districts(
        self,
        district: str,
        union_name: str = "",
        shortname: str = "",
        source_file: Optional[Path] = None,
    ) -> dict[str, list[str]]:
        """Find districts related to the given district via multiple patterns.

        Args:
            district: The reference district name
            union_name: Union name extracted from metadata (optional)
            shortname: BoardDocs shortname (optional)
            source_file: Path to downloaded PDF (optional, for OCR-based union extraction)

        Returns:
            {pattern_type: [related_districts, ...]}
            Pattern types: "union", "boarddocs_portal", "county_neighbors", "direct_domain"
        """
        results = {}

        # Remove self from all results
        def _exclude_self(districts: list[str]) -> list[str]:
            return [d for d in districts if d != district]

        # 1. Union-based: same local association
        if union_name:
            union_related = self._find_by_union_name(union_name)
            if union_related:
                results["union"] = _exclude_self(union_related)

        # 2. Try extracting union from PDF content
        if source_file and not union_name:
            extracted_union = self._extract_union_from_pdf(source_file)
            if extracted_union:
                union_related = self._find_by_union_name(extracted_union)
                if union_related:
                    results["union_extracted"] = _exclude_self(union_related)

        # 3. BoardDocs portal: same shortname
        if shortname:
            portal_related = self._find_by_boarddocs_shortname(shortname)
            if portal_related:
                results["boarddocs_portal"] = _exclude_self(portal_related)

        # 4. Geographic neighbors: same county
        county = self._registry.get(district, {}).get("county", "")
        if county:
            county_related = self._county_index.get(county, [])
            if len(county_related) > 1:
                results["county_neighbors"] = _exclude_self(county_related)

        return results

    # ================================================================ Pattern Queries
    def _find_by_union_name(self, union_name: str) -> list[str]:
        """Find all districts with the same union (via local mapping).

        Args:
            union_name: Union name string (e.g., "Denver Classroom Teachers Association")

        Returns:
            List of district names sharing this union
        """
        # Load the union mapping
        from web.services.union_names import UNION_NAMES

        matching = []
        for district, mapped_union in UNION_NAMES.items():
            if mapped_union.lower() == union_name.lower():
                matching.append(district)

        return matching

    def _find_by_boarddocs_shortname(self, shortname: str) -> list[str]:
        """Find all districts using the same BoardDocs shortname.

        Args:
            shortname: BoardDocs shortname (e.g., "d11", "adams12", "thompson")

        Returns:
            List of districts using this shortname
        """
        key = f"boarddocs:{shortname.lower()}"
        return self._portal_index.get(key, [])

    def _extract_union_from_pdf(self, pdf_path: Path) -> Optional[str]:
        """Extract union name from PDF metadata or text.

        Looks for union mentions in the first few pages of a PDF.
        Returns a normalized union name or None.

        Args:
            pdf_path: Path to the downloaded PDF

        Returns:
            Union name string (e.g., "DCTA", "JCEA") or None
        """
        if not pdf_path.exists():
            return None

        try:
            import shutil
            from pathlib import Path as PathlibPath

            # Check for pdftotext availability
            if not shutil.which("pdftotext"):
                return None

            import subprocess
            import tempfile

            # Extract text from first 3 pages
            with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as tmp:
                try:
                    subprocess.run(
                        ["pdftotext", "-l", "3", str(pdf_path), tmp.name],
                        capture_output=True,
                        timeout=10.0,
                        check=False,
                    )
                    tmp.flush()

                    with open(tmp.name, "r", encoding="utf-8", errors="ignore") as f:
                        text = f.read().lower()

                    # Colorado union patterns
                    union_patterns = {
                        "dcta": r"\bdcta\b|Denver Classroom Teachers",
                        "jcea": r"\bjcea\b|Jefferson County Education",
                        "bvea": r"\bbvea\b|Boulder Valley Education",
                        "pea": r"\bpea\b|Poudre Education",
                        "dcea": r"\bdcea\b|Douglas County Education",
                        "cea": r"\bcea\b|Cherry Creek Education",
                    }

                    for name, pattern in union_patterns.items():
                        if re.search(pattern, text, re.IGNORECASE):
                            return name.upper()

                finally:
                    PathlibPath(tmp.name).unlink(missing_ok=True)

        except Exception as e:
            logger.debug("Failed to extract union from PDF: %s", e)

        return None

    # ================================================================ Negotiation Clusters
    def find_negotiation_clusters(self, db: Optional[PostgresDB] = None) -> dict[str, list[str]]:
        """Find districts that likely negotiated together (via salary_rules metadata).

        Requires DATABASE_URL and a deployed salary_rules table with metadata
        on co-negotiated districts.

        Args:
            db: PostgresDB instance (optional; uses self.db if not provided)

        Returns:
            {primary_district: [partner_districts, ...]}
        """
        if not (db or self.db):
            logger.debug("negotiation_clusters: no DB available")
            return {}

        clusters = {}
        try:
            # Query salary_rules for any metadata about negotiated partners
            # This is a placeholder; actual schema may store this in extra_rules JSONB
            # For now, return empty — the schema doesn't yet have explicit cluster tracking
            pass
        except Exception as e:
            logger.warning("Failed to query negotiation clusters: %s", e)

        return clusters

    # ================================================================ Manifest queries
    def query_manifest_by_union(self, db: Optional[PostgresDB] = None) -> dict[str, list[str]]:
        """Query the manifest for PDFs mentioning specific unions.

        Groups districts by inferred union (from filename/metadata patterns).

        Args:
            db: PostgresDB instance (optional; uses self.db if not provided)

        Returns:
            {union_name: [districts, ...]}
        """
        if not (db or self.db):
            logger.debug("query_manifest_by_union: no DB available")
            return {}

        # Placeholder: would read artemis_manifest or similar table
        # For now, return empty — integration happens post-implementation
        return {}

    # ================================================================ Logging / Reporting
    def suggest_next_districts(
        self,
        current_district: str,
        related: dict[str, list[str]],
    ) -> str:
        """Format related districts as a suggestion log line.

        Args:
            current_district: The district we just harvested
            related: Result from find_related_districts()

        Returns:
            Formatted log line (or empty string if no related districts)
        """
        if not related:
            return ""

        suggestions = []
        for pattern_type, districts in related.items():
            if districts:
                suggestions.append(f"{pattern_type}: {', '.join(districts[:3])}")

        if not suggestions:
            return ""

        return f"Suggested next for {current_district}: {' | '.join(suggestions)}"

    # ================================================================ Utility
    def get_district_info(self, district: str) -> dict:
        """Return metadata for a district from the registry.

        Args:
            district: District name

        Returns:
            Registry row dict (domain, county, portal_type, URLs, etc.)
        """
        return self._registry.get(district, {})

    def list_districts_by_county(self, county: str) -> list[str]:
        """List all districts in a given county.

        Args:
            county: County name

        Returns:
            List of district names
        """
        return self._county_index.get(county, [])

    def list_districts_by_portal_type(self, portal_type: str) -> list[str]:
        """List all districts using a specific board portal type.

        Args:
            portal_type: "boarddocs", "diligent", "boardbook", "unknown"

        Returns:
            List of district names
        """
        districts = []
        for district, row in self._registry.items():
            if row.get("portal_type", "").strip().lower() == portal_type.lower():
                districts.append(district)
        return districts
