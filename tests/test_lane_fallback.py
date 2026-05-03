"""Lane fallback chain tests (PhD → MA+90 → ... → MA).

The chain is shared between web/routes/salary.py (public calculator) and
web/services/comp_lab.py (admin Comp Lab). A bug here breaks PhD lookups
for districts like Jeffco that have no doctoral lane.
"""
from __future__ import annotations

from web.services.lane_fallback import LANE_FALLBACKS, lane_chain


class TestLaneFallbackTable:
    def test_phd_falls_to_edd_then_master_plus(self):
        chain = LANE_FALLBACKS["PhD"]
        assert chain[0] == "EdD"
        assert "MA+90" in chain
        assert chain[-1] == "MA"

    def test_edd_falls_to_phd_then_master_plus(self):
        chain = LANE_FALLBACKS["EdD"]
        assert chain[0] == "PhD"
        assert chain[-1] == "MA"

    def test_master_plus_chain_descends_monotonically(self):
        # MA+60 must NOT appear before MA+45 in the MA+90 chain
        chain = LANE_FALLBACKS["MA+90"]
        order = ["MA+60", "MA+45", "MA+30", "MA+15", "MA"]
        assert chain == order

    def test_ba_plus_only_falls_within_ba_family(self):
        # BA+45 must NOT fall back to MA — different degree
        chain = LANE_FALLBACKS["BA+45"]
        for ln in chain:
            assert ln.startswith("BA"), f"BA+45 fell to {ln} (mixed degrees)"

    def test_terminal_lanes_have_no_fallbacks(self):
        # MA and BA are terminal — no fallback chain
        assert "MA" not in LANE_FALLBACKS
        assert "BA" not in LANE_FALLBACKS


class TestLaneChain:
    def test_chain_starts_with_requested_lane(self):
        assert lane_chain("PhD")[0] == "PhD"
        assert lane_chain("MA+45")[0] == "MA+45"

    def test_unknown_lane_returns_just_itself(self):
        # Defensive: a typo'd or new lane shouldn't crash
        assert lane_chain("UNKNOWN") == ["UNKNOWN"]

    def test_phd_chain_walks_to_ma(self):
        chain = lane_chain("PhD")
        assert chain[-1] == "MA"
        assert "EdD" in chain
        assert "MA+90" in chain
