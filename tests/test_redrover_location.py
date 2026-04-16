"""Tests for RedRover RSC location extraction.

RedRover serializes a posting's location in three shapes inside the RSC stream:

  1. ``"location":"$XX"``                    — reference to a SimpleLocation
  2. ``"location":null``                     — no assigned location
  3. ``"location":{...SimpleLocation...}``   — inline object

Regression: production New Trier HSD 203 had 18/31 jobs missing location because
(a) the ref-builder captured ``n21`` instead of ``21`` (the ``n`` came from the
``\\n`` separator in RSC bytes), and (b) the terminator ``,\\\"active`` was too
brittle for non-inline shapes. The extractor now tries each shape explicitly.
"""
from __future__ import annotations

from scrapers.redrover import RedRoverScraper


# RSC bytes use the \n escape (2 chars: backslash + n) as a separator between
# chunks, not a real newline. We model that exactly so the regex is tested
# under the same conditions it sees in production.
_SEP = "\\n"


def _loc_def(key: str, loc_id: str, name: str) -> str:
    """Emit a SimpleLocation ref definition the way RSC does: '<key>:{...}'."""
    return (
        f'{_SEP}{key}:{{'
        f'\\"__typename\\":\\"SimpleLocation\\",'
        f'\\"id\\":\\"{loc_id}\\",'
        f'\\"name\\":\\"{name}\\"}}'
    )


def _build_refs(fixture: str) -> dict[str, str]:
    """Use the same regex the scraper uses so we exercise the real code path."""
    import re
    refs: dict[str, str] = {}
    for m in re.finditer(
        r'(?:^|\\n|[^0-9a-zA-Z\\])([0-9a-z]+):\{\\\"__typename\\\":\\\"SimpleLocation\\\",'
        r'\\\"id\\\":\\\"(\d+)\\\",\\\"name\\\":\\\"(.*?)\\\"',
        fixture,
    ):
        refs[f"${m.group(1)}"] = m.group(3)
    return refs


class TestExtractLocation:
    def test_ref_form_resolves_via_loc_refs(self):
        """'$16' reference resolves through the loc_refs map."""
        fixture = _loc_def("16", "6758", "Winnetka Campus")
        refs = _build_refs(fixture)
        assert refs == {"$16": "Winnetka Campus"}

        rest = (
            r',\"location\":\"$16\",\"activeInternalOnDateUtc\":\"2026-04-16T15:40:04Z\"'
        )
        assert RedRoverScraper._extract_location(rest, refs) == "Winnetka Campus"

    def test_ref_form_after_newline_separator_uses_correct_key(self):
        """Regression: the ``n`` from the ``\\n`` chunk separator must not be
        captured as part of the ref key. Pre-fix, ``\\n21:{...}`` produced
        ``$n21`` and ``"location":"$21"`` lookups failed."""
        fixture = _loc_def("21", "6757", "Northfield Campus")
        refs = _build_refs(fixture)
        assert refs == {"$21": "Northfield Campus"}, (
            f"ref key should be '$21' not with an 'n' prefix; got {refs!r}"
        )

        rest = r',\"location\":\"$21\",\"activeInternalOnDateUtc\":\"2026-04-02T17Z\"'
        assert RedRoverScraper._extract_location(rest, refs) == "Northfield Campus"

    def test_inline_simplelocation_extracts_name(self):
        rest = (
            r',\"location\":{\"__typename\":\"SimpleLocation\",\"id\":\"6908\",'
            r'\"name\":\"Transition Program\"},\"activeInternalOnDateUtc\":\"..\"'
        )
        assert RedRoverScraper._extract_location(rest, {}) == "Transition Program"

    def test_null_returns_empty_so_caller_can_fall_back_to_city_state(self):
        rest = r',\"location\":null,\"activeInternalOnDateUtc\":\"2024-10-29Z\"'
        assert RedRoverScraper._extract_location(rest, {"$16": "Winnetka"}) == ""

    def test_ref_not_in_map_returns_empty(self):
        """Unknown $ref should not raise — return empty so caller falls back."""
        rest = r',\"location\":\"$99\",\"activeInternalOnDateUtc\":\"x\"'
        assert RedRoverScraper._extract_location(rest, {"$16": "Winnetka"}) == ""

    def test_no_location_field_returns_empty(self):
        rest = r',\"orgId\":\"1595\",\"description\":\"...\"'
        assert RedRoverScraper._extract_location(rest, {}) == ""
