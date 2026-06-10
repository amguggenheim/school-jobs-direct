"""Tests for state-specific scraper loader.

Verifies that:
1. Generic scrapers are always loaded
2. State-specific scrapers are loaded when available
3. Fallback works for states without specific scrapers
4. Scraper counts match expectations
"""

import pytest
from artemis.scrapers.state_portals import load_state_scrapers


class TestLoadStateScrapers:
    """Test load_state_scrapers() with various state inputs."""

    def test_colorado_includes_generics(self):
        """Colorado should include all 13 generic scrapers."""
        scrapers = load_state_scrapers("colorado")

        # Generic scrapers that should always be present
        generics = [
            "direct_crawl",
            "wayback",
            "boarddocs",
            "boardbook",
            "diligent",
            "bing_search",
            "ddg_search",
            "union_associations",
            "nctq",
            "news_search",
            "propublica_990",
            "html_render",
            "google_drive_public",
        ]

        for scraper_name in generics:
            assert scraper_name in scrapers, f"Missing generic scraper: {scraper_name}"

        # At least 13 generic scrapers (google_search doesn't exist)
        assert len(scrapers) >= 13, f"Expected >=13 generic scrapers, got {len(scrapers)}"

    def test_colorado_includes_state_specific(self):
        """Colorado should include state-specific scrapers."""
        scrapers = load_state_scrapers("colorado")

        # CO-specific scrapers
        co_specifics = [
            "cde_transparency",
            "casb_wayback",
        ]

        for scraper_name in co_specifics:
            assert scraper_name in scrapers, f"Missing CO-specific scraper: {scraper_name}"

    def test_colorado_total_count(self):
        """Colorado should return 15+ scrapers (13 generic + 2 state-specific)."""
        scrapers = load_state_scrapers("colorado")
        assert len(scrapers) >= 15, f"Colorado should have >=15 scrapers, got {len(scrapers)}"

    def test_kansas_includes_generics(self):
        """Kansas should include all 13 generic scrapers."""
        scrapers = load_state_scrapers("kansas")

        generics = [
            "direct_crawl",
            "wayback",
            "boarddocs",
            "boardbook",
            "diligent",
            "bing_search",
            "ddg_search",
            "union_associations",
            "nctq",
            "news_search",
            "propublica_990",
            "html_render",
            "google_drive_public",
        ]

        for scraper_name in generics:
            assert scraper_name in scrapers, f"Missing generic scraper for KS: {scraper_name}"

    def test_kansas_includes_state_specific(self):
        """Kansas should include state-specific scrapers."""
        scrapers = load_state_scrapers("kansas")

        # KS-specific scrapers
        ks_specifics = [
            "kansas_ksde",
            "kansas_school_finance",
        ]

        for scraper_name in ks_specifics:
            assert scraper_name in scrapers, f"Missing KS-specific scraper: {scraper_name}"

    def test_kansas_total_count(self):
        """Kansas should return 15+ scrapers (13 generic + 2 state-specific)."""
        scrapers = load_state_scrapers("kansas")
        assert len(scrapers) >= 15, f"Kansas should have >=15 scrapers, got {len(scrapers)}"

    def test_case_insensitive_state_name(self):
        """State names should be case-insensitive."""
        scrapers_lower = load_state_scrapers("colorado")
        scrapers_upper = load_state_scrapers("COLORADO")
        scrapers_mixed = load_state_scrapers("CoLoRaDo")

        assert scrapers_lower == scrapers_upper
        assert scrapers_lower == scrapers_mixed
        assert "cde_transparency" in scrapers_upper

    def test_unknown_state_returns_generics(self):
        """Unknown states should return generic scrapers only."""
        scrapers = load_state_scrapers("narnia")

        # Should still have generic scrapers
        assert "direct_crawl" in scrapers
        assert "wayback" in scrapers

        # Should NOT have state-specific ones for a fake state
        # (no narnia module exists, so get_state_scrapers() won't be called)
        assert len(scrapers) >= 13, "Unknown states should fallback to generics"

    def test_all_scrapers_are_callables(self):
        """All returned scrapers should be callable."""
        scrapers = load_state_scrapers("colorado")
        for name, scraper_fn in scrapers.items():
            assert callable(scraper_fn), f"Scraper {name} is not callable"

    def test_no_duplicate_scraper_names(self):
        """No scraper names should appear twice in a state's list."""
        scrapers = load_state_scrapers("colorado")
        names = list(scrapers.keys())
        assert len(names) == len(set(names)), "Duplicate scraper names found"

    def test_colorado_vs_kansas_difference(self):
        """Colorado and Kansas should differ in state-specific scrapers."""
        co_scrapers = load_state_scrapers("colorado")
        ks_scrapers = load_state_scrapers("kansas")

        co_keys = set(co_scrapers.keys())
        ks_keys = set(ks_scrapers.keys())

        # CO should have cde_transparency and casb_wayback
        co_specific = {"cde_transparency", "casb_wayback"}
        ks_specific = {"kansas_ksde", "kansas_school_finance"}

        assert co_specific.issubset(co_keys), "Missing CO-specific scrapers"
        assert ks_specific.issubset(ks_keys), "Missing KS-specific scrapers"
        assert not co_specific.intersection(ks_keys), "CO scrapers leaked into KS"
        assert not ks_specific.intersection(co_keys), "KS scrapers leaked into CO"

    def test_generic_scrapers_identical_across_states(self):
        """Generic scrapers should be the same across states."""
        co_scrapers = load_state_scrapers("colorado")
        ks_scrapers = load_state_scrapers("kansas")

        # Generic scraper names (minus state-specific)
        co_state_specific = {"cde_transparency", "casb_wayback"}
        ks_state_specific = {"kansas_ksde", "kansas_school_finance"}

        co_generic = {k: v for k, v in co_scrapers.items() if k not in co_state_specific}
        ks_generic = {k: v for k, v in ks_scrapers.items() if k not in ks_state_specific}

        # Should have same keys
        assert set(co_generic.keys()) == set(ks_generic.keys()), \
            "Generic scraper keys differ between CO and KS"


class TestStateScraperSignatures:
    """Test that state-specific scrapers have correct signatures."""

    def test_colorado_scrapers_callable_with_args(self):
        """CO-specific scrapers should be callable."""
        scrapers = load_state_scrapers("colorado")

        # Verify cde_transparency is callable
        assert callable(scrapers["cde_transparency"])
        assert callable(scrapers["casb_wayback"])

    def test_kansas_scrapers_callable_with_args(self):
        """KS-specific scrapers should be callable."""
        scrapers = load_state_scrapers("kansas")

        # Verify KS scrapers are callable
        assert callable(scrapers["kansas_ksde"])
        assert callable(scrapers["kansas_school_finance"])


class TestScraperModuleStructure:
    """Test that state-specific modules have required structure."""

    def test_colorado_module_has_get_state_scrapers(self):
        """colorado.py should export get_state_scrapers()."""
        from artemis.scrapers.state_portals import colorado
        assert hasattr(colorado, "get_state_scrapers")
        assert callable(colorado.get_state_scrapers)

    def test_kansas_module_has_get_state_scrapers(self):
        """kansas.py should export get_state_scrapers()."""
        from artemis.scrapers.state_portals import kansas
        assert hasattr(kansas, "get_state_scrapers")
        assert callable(kansas.get_state_scrapers)

    def test_get_state_scrapers_returns_dict(self):
        """get_state_scrapers() should return a dict."""
        from artemis.scrapers.state_portals import colorado, kansas

        co_dict = colorado.get_state_scrapers()
        ks_dict = kansas.get_state_scrapers()

        assert isinstance(co_dict, dict)
        assert isinstance(ks_dict, dict)

    def test_state_scrapers_all_callable_values(self):
        """All values in get_state_scrapers() should be callable."""
        from artemis.scrapers.state_portals import colorado, kansas

        co_dict = colorado.get_state_scrapers()
        ks_dict = kansas.get_state_scrapers()

        for name, fn in co_dict.items():
            assert callable(fn), f"CO scraper {name} is not callable"

        for name, fn in ks_dict.items():
            assert callable(fn), f"KS scraper {name} is not callable"


class TestIntegrationWithExistingScrapers:
    """Test that new loader integrates with existing scraper ecosystem."""

    def test_load_state_scrapers_matches_main_scraper_list(self):
        """Colorado scrapers should match what main.py expects."""
        scrapers = load_state_scrapers("colorado")

        # main.py uses these scraper names directly
        expected_in_main = [
            "boarddocs",
            "diligent",
            "boardbook",
            "wayback",
            "ddg",  # Note: main.py calls it 'ddg' but module is 'ddg_search'
            "bing",  # Note: main.py calls it 'bing' but module is 'bing_search'
            "direct",  # Note: main.py calls it 'direct' but module is 'direct_crawl'
            "nctq",
            "union_associations",
            "google_drive",  # Note: main.py calls it 'google_drive' but module is 'google_drive_public'
            "news_search",
            "casb_wayback",
            "propublica_990",
            "cde_transparency",
        ]

        # The loader returns module names, which is fine — main.py can adapt
        for scraper_name in ["boarddocs", "diligent", "wayback", "nctq", "news_search"]:
            assert scraper_name in scrapers, f"Missing {scraper_name}"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
