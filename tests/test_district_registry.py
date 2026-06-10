"""Tests for the multi-state district registry.

Tests verify:
- CSV loading (single state and multi-state)
- State-scoped exact and fuzzy matching
- Cross-state collision avoidance
- Caching behavior
- Edge cases (empty rows, missing fields, extra columns)
"""

from __future__ import annotations

import csv
import tempfile
from pathlib import Path

import pytest

from artemis.district_registry import District, DistrictRegistry


@pytest.fixture
def temp_data_dir():
    """Create a temporary directory for test CSVs."""
    with tempfile.TemporaryDirectory() as tmpdir:
        yield Path(tmpdir)


def _write_csv(path: Path, rows: list[dict], headers: list[str] | None = None) -> None:
    """Helper to write a test CSV file."""
    headers = headers or [
        "district",
        "domain",
        "boarddocs_url",
        "diligent_url",
        "boardbook_url",
        "website_url",
        "portal_type",
        "county",
        "coli_index",
        "hr_salary_url",
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=headers)
        w.writeheader()
        for row in rows:
            w.writerow({h: row.get(h, "") for h in headers})


class TestDistrictRegistry:
    """Test the DistrictRegistry class."""

    def test_load_single_state_csv(self, temp_data_dir):
        """Test loading a single-state CSV."""
        co_csv = temp_data_dir / "colorado_districts.csv"
        _write_csv(
            co_csv,
            [
                {
                    "district": "Denver Public Schools",
                    "domain": "dpsk12.org",
                    "website_url": "https://www.dpsk12.org",
                    "county": "Denver",
                },
                {
                    "district": "Aurora Public Schools",
                    "domain": "aurorak12.org",
                    "website_url": "https://www.aurorak12.org",
                    "county": "Adams",
                },
            ],
        )

        registry = DistrictRegistry().load_csv(co_csv, "CO")
        co_dists = registry.get_by_state("CO")
        assert len(co_dists) == 2
        assert co_dists[0].name == "Aurora Public Schools"  # Alphabetical
        assert co_dists[1].name == "Denver Public Schools"

    def test_load_multi_state_csv(self, temp_data_dir):
        """Test loading multiple state CSVs."""
        co_csv = temp_data_dir / "colorado_districts.csv"
        de_csv = temp_data_dir / "delaware_districts.csv"

        _write_csv(
            co_csv,
            [{"district": "Denver Public Schools", "domain": "dpsk12.org"}],
        )
        _write_csv(
            de_csv,
            [{"district": "Christina School District", "domain": "christinak12.org"}],
        )

        registry = DistrictRegistry().load_multi_csv(
            [(co_csv, "CO"), (de_csv, "DE")]
        )

        assert len(registry.get_by_state("CO")) == 1
        assert len(registry.get_by_state("DE")) == 1
        assert registry.get("CO", "Denver Public Schools") is not None
        assert registry.get("DE", "Christina School District") is not None

    def test_get_by_state_returns_sorted_list(self, temp_data_dir):
        """Test that get_by_state returns districts sorted by name."""
        co_csv = temp_data_dir / "colorado_districts.csv"
        _write_csv(
            co_csv,
            [
                {"district": "Zebra School District", "domain": "zebra.org"},
                {"district": "Aurora Public Schools", "domain": "aurora.org"},
                {"district": "Denver Public Schools", "domain": "denver.org"},
            ],
        )

        registry = DistrictRegistry().load_csv(co_csv, "CO")
        co_dists = registry.get_by_state("CO")
        names = [d.name for d in co_dists]
        assert names == ["Aurora Public Schools", "Denver Public Schools", "Zebra School District"]

    def test_fuzzy_match_within_state(self, temp_data_dir):
        """Test fuzzy matching within a single state."""
        co_csv = temp_data_dir / "colorado_districts.csv"
        _write_csv(
            co_csv,
            [
                {"district": "Denver Public Schools", "domain": "dpsk12.org"},
                {"district": "Adams 12 Five Star", "domain": "adams12.org"},
            ],
        )

        registry = DistrictRegistry().load_csv(co_csv, "CO")

        # Exact substring match
        matches = registry.fuzzy_match("CO", "Adams")
        assert len(matches) == 1
        assert matches[0].name == "Adams 12 Five Star"

        # Fuzzy match
        matches = registry.fuzzy_match("CO", "Denver")
        assert len(matches) == 1
        assert matches[0].name == "Denver Public Schools"

        # Partial fuzzy match
        matches = registry.fuzzy_match("CO", "Denv")
        assert len(matches) >= 1
        assert matches[0].name == "Denver Public Schools"

    def test_fuzzy_match_respects_threshold(self, temp_data_dir):
        """Test that fuzzy matching respects the threshold parameter."""
        co_csv = temp_data_dir / "colorado_districts.csv"
        _write_csv(
            co_csv,
            [{"district": "Yellowstone Public Schools", "domain": "yellowstone.org"}],
        )

        registry = DistrictRegistry().load_csv(co_csv, "CO")

        # Low threshold should find it
        matches = registry.fuzzy_match("CO", "yellow", threshold=0.5)
        assert len(matches) == 1

        # High threshold should not find it
        matches = registry.fuzzy_match("CO", "red", threshold=0.95)
        assert len(matches) == 0

    def test_cross_state_collision_avoidance(self, temp_data_dir):
        """Test that districts with the same name in different states don't collide."""
        co_csv = temp_data_dir / "colorado_districts.csv"
        de_csv = temp_data_dir / "delaware_districts.csv"

        # Both states have a "Lincoln School District"
        _write_csv(
            co_csv,
            [
                {
                    "district": "Lincoln School District",
                    "domain": "lincoln-co.org",
                    "county": "Lincoln County",
                }
            ],
        )
        _write_csv(
            de_csv,
            [
                {
                    "district": "Lincoln School District",
                    "domain": "lincoln-de.org",
                    "county": "Sussex County",
                }
            ],
        )

        registry = DistrictRegistry().load_multi_csv(
            [(co_csv, "CO"), (de_csv, "DE")]
        )

        # Both should be in the registry
        co_dist = registry.get("CO", "Lincoln School District")
        de_dist = registry.get("DE", "Lincoln School District")

        assert co_dist is not None
        assert de_dist is not None
        assert co_dist.county == "Lincoln County"
        assert de_dist.county == "Sussex County"
        assert co_dist.state == "CO"
        assert de_dist.state == "DE"

    def test_fuzzy_match_no_cross_state_collisions(self, temp_data_dir):
        """Test that fuzzy matching in one state doesn't return results from another."""
        co_csv = temp_data_dir / "colorado_districts.csv"
        de_csv = temp_data_dir / "delaware_districts.csv"

        _write_csv(
            co_csv,
            [{"district": "Denver Public Schools", "domain": "dpsk12.org"}],
        )
        _write_csv(
            de_csv,
            [{"district": "Delaware City School District", "domain": "delcity.org"}],
        )

        registry = DistrictRegistry().load_multi_csv(
            [(co_csv, "CO"), (de_csv, "DE")]
        )

        # Fuzzy match "Denver" in CO should only return CO districts
        co_matches = registry.fuzzy_match("CO", "Denver")
        assert len(co_matches) == 1
        assert co_matches[0].name == "Denver Public Schools"
        assert co_matches[0].state == "CO"

        # Fuzzy match "Delaware" in DE should only return DE districts
        de_matches = registry.fuzzy_match("DE", "Delaware")
        assert len(de_matches) == 1
        assert de_matches[0].name == "Delaware City School District"
        assert de_matches[0].state == "DE"

        # Fuzzy match "Denver" in DE should return nothing
        de_no_match = registry.fuzzy_match("DE", "Denver")
        assert len(de_no_match) == 0

    def test_get_exact_lookup(self, temp_data_dir):
        """Test exact district lookup by state + name."""
        co_csv = temp_data_dir / "colorado_districts.csv"
        _write_csv(
            co_csv,
            [{"district": "Denver Public Schools", "domain": "dpsk12.org"}],
        )

        registry = DistrictRegistry().load_csv(co_csv, "CO")

        # Exact match
        dist = registry.get("CO", "Denver Public Schools")
        assert dist is not None
        assert dist.name == "Denver Public Schools"

        # Non-existent district — get() returns None since fuzzy match fails
        # (no similar district exists)
        dist = registry.get("CO", "Martian Unified School District")
        assert dist is None

        # Wrong state — get() will try fuzzy match in DE but find nothing
        dist = registry.get("DE", "Denver Public Schools")
        assert dist is None

    def test_get_fallback_to_fuzzy(self, temp_data_dir):
        """Test that get() falls back to fuzzy matching."""
        co_csv = temp_data_dir / "colorado_districts.csv"
        _write_csv(
            co_csv,
            [{"district": "Denver Public Schools", "domain": "dpsk12.org"}],
        )

        registry = DistrictRegistry().load_csv(co_csv, "CO")

        # Fuzzy match through get()
        dist = registry.get("CO", "Denver")
        assert dist is not None
        assert dist.name == "Denver Public Schools"

    def test_district_dataclass_fields(self, temp_data_dir):
        """Test that District objects have all expected fields."""
        co_csv = temp_data_dir / "colorado_districts.csv"
        headers = [
            "district",
            "domain",
            "boarddocs_url",
            "diligent_url",
            "boardbook_url",
            "website_url",
            "portal_type",
            "county",
            "coli_index",
            "hr_salary_url",
        ]
        _write_csv(
            co_csv,
            [
                {
                    "district": "Denver Public Schools",
                    "domain": "dpsk12.org",
                    "boarddocs_url": "",
                    "diligent_url": "https://dpsk12.community.highbond.com",
                    "boardbook_url": "",
                    "website_url": "https://www.dpsk12.org",
                    "portal_type": "diligent",
                    "county": "Denver",
                    "coli_index": "100",
                    "hr_salary_url": "",
                }
            ],
            headers=headers,
        )

        registry = DistrictRegistry().load_csv(co_csv, "CO")
        dist = registry.get("CO", "Denver Public Schools")

        assert dist.state == "CO"
        assert dist.name == "Denver Public Schools"
        assert dist.domain == "dpsk12.org"
        assert dist.diligent_url == "https://dpsk12.community.highbond.com"
        assert dist.website_url == "https://www.dpsk12.org"
        assert dist.portal_type == "diligent"
        assert dist.county == "Denver"
        assert dist.coli_index == 100
        assert dist.boarddocs_url is None
        assert dist.hr_salary_url is None

    def test_empty_rows_skipped(self, temp_data_dir):
        """Test that empty district rows are skipped."""
        co_csv = temp_data_dir / "colorado_districts.csv"
        with open(co_csv, "w", newline="", encoding="utf-8") as f:
            f.write("district,domain\n")
            f.write("Denver Public Schools,dpsk12.org\n")
            f.write(",\n")  # Empty row
            f.write("  ,  \n")  # Whitespace row

        registry = DistrictRegistry().load_csv(co_csv, "CO")
        co_dists = registry.get_by_state("CO")
        assert len(co_dists) == 1
        assert co_dists[0].name == "Denver Public Schools"

    def test_extra_columns_preserved(self, temp_data_dir):
        """Test that extra columns are preserved in district.extra."""
        co_csv = temp_data_dir / "colorado_districts.csv"
        headers = ["district", "domain", "extra_field"]
        _write_csv(
            co_csv,
            [
                {
                    "district": "Denver Public Schools",
                    "domain": "dpsk12.org",
                    "extra_field": "custom_value",
                }
            ],
            headers=headers,
        )

        registry = DistrictRegistry().load_csv(co_csv, "CO")
        dist = registry.get("CO", "Denver Public Schools")

        assert "extra_field" in dist.extra
        assert dist.extra["extra_field"] == "custom_value"

    def test_all_districts(self, temp_data_dir):
        """Test getting all districts across all states."""
        co_csv = temp_data_dir / "colorado_districts.csv"
        de_csv = temp_data_dir / "delaware_districts.csv"

        _write_csv(
            co_csv,
            [
                {"district": "Denver Public Schools", "domain": "dpsk12.org"},
                {"district": "Aurora Public Schools", "domain": "aurorak12.org"},
            ],
        )
        _write_csv(
            de_csv,
            [{"district": "Christina School District", "domain": "christinak12.org"}],
        )

        registry = DistrictRegistry().load_multi_csv(
            [(co_csv, "CO"), (de_csv, "DE")]
        )
        all_dists = registry.all_districts()

        assert len(all_dists) == 3
        # Should be sorted by (state, name)
        names_by_state = [(d.state, d.name) for d in all_dists]
        assert names_by_state == [
            ("CO", "Aurora Public Schools"),
            ("CO", "Denver Public Schools"),
            ("DE", "Christina School District"),
        ]

    def test_count_by_state(self, temp_data_dir):
        """Test counting districts per state."""
        co_csv = temp_data_dir / "colorado_districts.csv"
        de_csv = temp_data_dir / "delaware_districts.csv"

        _write_csv(
            co_csv,
            [
                {"district": "Denver Public Schools", "domain": "dpsk12.org"},
                {"district": "Aurora Public Schools", "domain": "aurorak12.org"},
            ],
        )
        _write_csv(
            de_csv,
            [{"district": "Christina School District", "domain": "christinak12.org"}],
        )

        registry = DistrictRegistry().load_multi_csv(
            [(co_csv, "CO"), (de_csv, "DE")]
        )
        counts = registry.count_by_state()

        assert counts == {"CO": 2, "DE": 1}

    def test_to_dict_roundtrip(self, temp_data_dir):
        """Test converting District to dict preserves all fields."""
        co_csv = temp_data_dir / "colorado_districts.csv"
        _write_csv(
            co_csv,
            [
                {
                    "district": "Denver Public Schools",
                    "domain": "dpsk12.org",
                    "website_url": "https://www.dpsk12.org",
                    "county": "Denver",
                    "coli_index": "100",
                }
            ],
        )

        registry = DistrictRegistry().load_csv(co_csv, "CO")
        dist = registry.get("CO", "Denver Public Schools")
        d = dist.to_dict()

        assert d["state"] == "CO"
        assert d["name"] == "Denver Public Schools"
        assert d["domain"] == "dpsk12.org"
        assert d["county"] == "Denver"
        assert d["coli_index"] == 100

    def test_file_not_found(self, temp_data_dir):
        """Test that FileNotFoundError is raised for missing CSV."""
        missing_csv = temp_data_dir / "nonexistent.csv"
        registry = DistrictRegistry()

        with pytest.raises(FileNotFoundError):
            registry.load_csv(missing_csv, "CO")

    def test_caching_get_by_state(self, temp_data_dir):
        """Test that get_by_state results are cached."""
        co_csv = temp_data_dir / "colorado_districts.csv"
        _write_csv(
            co_csv,
            [{"district": "Denver Public Schools", "domain": "dpsk12.org"}],
        )

        registry = DistrictRegistry().load_csv(co_csv, "CO")

        # First call caches the result
        result1 = registry.get_by_state("CO")
        result2 = registry.get_by_state("CO")

        # Should return the same list object from cache
        assert result1 is result2

    def test_cache_invalidated_on_load(self, temp_data_dir):
        """Test that cache is invalidated when loading new data."""
        co_csv = temp_data_dir / "colorado_districts.csv"
        _write_csv(
            co_csv,
            [{"district": "Denver Public Schools", "domain": "dpsk12.org"}],
        )

        registry = DistrictRegistry().load_csv(co_csv, "CO")
        result1 = registry.get_by_state("CO")
        assert len(result1) == 1

        # Load more districts
        _write_csv(
            co_csv,
            [
                {"district": "Denver Public Schools", "domain": "dpsk12.org"},
                {"district": "Aurora Public Schools", "domain": "aurorak12.org"},
            ],
        )
        registry.load_csv(co_csv, "CO")
        result2 = registry.get_by_state("CO")

        # Cache should be invalidated, result2 should have 2 districts
        assert result1 is not result2
        assert len(result2) == 2
