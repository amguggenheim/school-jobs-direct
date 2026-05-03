"""Tests for the multi-analysis memo restructure.

Covers:
  - Multi-payload render produces a Page-1 Competitiveness Scorecard
    table with one row per analysis.
  - HR (district) view contains HR vocabulary in the executive summary.
  - Union view contains union/bargaining vocabulary in the exec summary
    AND skips analyses tagged ``hr_only=True``.
  - Per-analysis deep-dive sections include title, key takeaway, chart,
    and methodology footer.
  - Single-payload backward compat still produces valid HTML containing
    the scorecard.
  - ``_apply_voice`` wraps with audience-specific intro/outro.
  - ``_derive_headline_metric`` falls back from explicit → summary →
    narrative → headline_number.
  - ``_derive_status`` traffic-lights from headline_metric / blob keywords.
"""
from __future__ import annotations

from web.services.comp_memo import (
    _apply_voice,
    _derive_headline_metric,
    _derive_status,
    render_memo,
)


# ---------------------------------------------------------------------------
# Sample payloads
# ---------------------------------------------------------------------------

def _peer_comp_payload(**overrides) -> dict:
    base = {
        "analysis_id": "peer_comp_at_point",
        "title": "Peer Comp at Point",
        "subtitle": "MA, year 5",
        "headline_number": -7850.0,
        "headline_unit": "$ gap vs peer median",
        "headline_metric": "10-yr earnings gap: $7,850 below peer median",
        "summary": "Cherry Creek SD trails the peer median by $7,850 at MA / year 5.",
        "narrative_district": "The district falls behind peers on talent acquisition. Bargaining team should review.",
        "narrative_union": "Members fall behind peers — union compensation case is strong.",
        "chart": {"type": "bar", "labels": ["Cherry Creek", "Boulder"], "values": [74005, 81855],
                  "highlight_index": 0, "y_label": "$"},
        "table": [["District", "Salary"], ["Cherry Creek", "$74,005"], ["Boulder", "$81,855"]],
        "audit": {"$74,005": "Cherry Creek SD, exp=5, lane=MA, year=2024-2025"},
        "description": "District's salary at (exp, lane) vs peer set; percentile + dollar gap to median.",
        "data_sufficient": True,
    }
    base.update(overrides)
    return base


def _growth_payload(**overrides) -> dict:
    base = {
        "analysis_id": "salary_growth_vs_peers",
        "title": "Salary Growth vs Peers",
        "subtitle": "5-yr CAGR",
        "headline_number": 2.4,
        "headline_unit": "% CAGR",
        "headline_metric": "5-yr CAGR 2.4% — at peer median",
        "narrative_district": "Growth at peer median.",
        "narrative_union": "Member raises track peer median.",
        "chart": {"type": "line", "x_labels": ["20-21", "21-22", "22-23", "23-24", "24-25"],
                  "series": [{"label": "Cherry Creek", "values": [50, 51, 53, 55, 56], "highlight": True}]},
        "table": [["Year", "Salary"], ["20-21", "$50k"], ["24-25", "$56k"]],
        "description": "5-yr CAGR at fixed exp/lane.",
        "data_sufficient": True,
    }
    base.update(overrides)
    return base


def _cost_of_parity_payload(**overrides) -> dict:
    base = {
        "analysis_id": "cost_of_parity",
        "title": "Cost of Parity",
        "subtitle": "Closing peer-median gap",
        "headline_number": 1_200_000,
        "headline_unit": "$ to close gap",
        "headline_metric": "$1.2M to close MA-track parity gap",
        "narrative_district": "Bringing all teachers to peer median costs $1.2M annually.",
        "narrative_union": "(should not be shown in union view)",
        "hr_only": True,
        "chart": {"type": "bar", "labels": ["Gap"], "values": [1_200_000], "y_label": "$"},
        "table": [["Lane", "$ to close"], ["MA", "$1,200,000"]],
        "description": "Aggregate dollar cost to bring all teachers to the peer median.",
        "data_sufficient": True,
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# A. Multi-payload scorecard
# ---------------------------------------------------------------------------

def test_multi_payload_renders_scorecard_table():
    payloads = [_peer_comp_payload(), _growth_payload()]
    out = render_memo(payloads, view="district", district="Cherry Creek SD")
    assert 'class="scorecard"' in out
    assert "Competitiveness Scorecard" in out
    # Three columns
    assert "<th>Analysis</th>" in out
    assert "<th>Key Metric</th>" in out
    assert "<th>Status</th>" in out


def test_scorecard_has_one_row_per_analysis():
    payloads = [_peer_comp_payload(), _growth_payload()]
    out = render_memo(payloads, view="district", district="Cherry Creek SD")
    # Exactly one <tr> per analysis inside the scorecard <tbody>.
    sc_open = out.index('class="scorecard"')
    sc_close = out.index("</section>", sc_open)
    sc_chunk = out[sc_open:sc_close]
    tbody_open = sc_chunk.index("<tbody>")
    tbody_close = sc_chunk.index("</tbody>")
    body = sc_chunk[tbody_open:tbody_close]
    assert body.count("<tr>") == 2


def test_scorecard_uses_headline_metric_as_key_metric():
    payloads = [_peer_comp_payload()]
    out = render_memo(payloads, view="district", district="Cherry Creek SD")
    assert "10-yr earnings gap: $7,850 below peer median" in out


def test_scorecard_status_traffic_light_below():
    p = _peer_comp_payload(headline_metric="$7,850 below peer median at MA/5")
    out = render_memo([p], view="district", district="Cherry Creek SD")
    assert "Below peer median" in out
    assert 'class="status below"' in out


def test_scorecard_status_traffic_light_above():
    p = _peer_comp_payload(headline_metric="$2,000 above peer median")
    out = render_memo([p], view="district", district="Cherry Creek SD")
    assert "Above peer median" in out
    assert 'class="status above"' in out


# ---------------------------------------------------------------------------
# B. Audience-specific exec summary voice
# ---------------------------------------------------------------------------

def test_district_view_exec_summary_uses_hr_vocabulary():
    payloads = [_peer_comp_payload(), _growth_payload()]
    out = render_memo(payloads, view="district", district="Cherry Creek SD")
    # HR voice intro is present
    assert "Market Position" in out
    # HR voice outro is present
    assert "budget defense" in out.lower() or "pay-structure" in out.lower()


def test_union_view_exec_summary_uses_union_vocabulary():
    payloads = [_peer_comp_payload(), _growth_payload()]
    out = render_memo(payloads, view="union", district="Cherry Creek School District")
    # Union voice intro is present
    assert "Member Compensation" in out
    # Union voice outro mentions bargaining
    assert "bargaining" in out.lower()


def test_apply_voice_district_swaps_union_terms():
    nar = "Members fall behind on bargaining ask."
    out = _apply_voice(nar, "district")
    # The original "Members fall behind" / "bargaining ask" should be
    # gone, replaced with HR vocabulary.
    assert "members fall behind" not in out.lower()
    assert "bargaining ask" not in out.lower()
    assert "Market Position" in out


def test_apply_voice_union_swaps_market_terms():
    nar = "The district trails on market position; talent acquisition is harder."
    out = _apply_voice(nar, "union")
    assert "market position" not in out.lower()
    assert "talent acquisition" not in out.lower()
    assert "Member" in out  # from intro


def test_apply_voice_idempotent_on_already_voiced_text():
    nar = "Cherry Creek SD trails the peer median by $7,850."
    once = _apply_voice(nar, "district")
    twice = _apply_voice(once, "district")
    # No double-prefix
    assert twice.count("Market Position Briefing") == 1


# ---------------------------------------------------------------------------
# C. hr_only analyses skipped in union view
# ---------------------------------------------------------------------------

def test_hr_only_analysis_skipped_in_union_view():
    payloads = [_peer_comp_payload(), _cost_of_parity_payload()]
    out = render_memo(payloads, view="union", district="Cherry Creek School District")
    # The cost-of-parity row should NOT appear in the union scorecard
    assert "Cost of Parity" not in out
    # The HR-only narrative should not leak in either
    assert "should not be shown in union view" not in out


def test_hr_only_analysis_kept_in_district_view():
    payloads = [_peer_comp_payload(), _cost_of_parity_payload()]
    out = render_memo(payloads, view="district", district="Cherry Creek SD")
    assert "Cost of Parity" in out


def test_filtering_to_zero_payloads_in_union_view_does_not_crash():
    # Only-HR-only analyses + union view → fall back to "no analyses"
    out = render_memo([_cost_of_parity_payload()], view="union", district="Cherry Creek School District")
    assert "<svg" in out or "No analyses available" in out
    # Should not raise


# ---------------------------------------------------------------------------
# D. Per-analysis deep-dive sections
# ---------------------------------------------------------------------------

def test_deep_dive_includes_title_takeaway_chart_methodology():
    payloads = [_peer_comp_payload()]
    out = render_memo(payloads, view="district", district="Cherry Creek SD")
    # Title in deep dive
    assert 'class="deep-dive"' in out
    assert 'class="dd-title"' in out
    # Key takeaway block
    assert "Key Takeaway." in out
    assert "10-yr earnings gap: $7,850 below peer median" in out
    # Chart present (svg)
    assert "<svg" in out
    # Methodology footer with description (description text is HTML-escaped,
    # so apostrophe → &#x27;).
    assert 'class="methodology"' in out
    assert "salary at (exp, lane)" in out
    assert "Methodology" in out


def test_multi_deep_dives_have_page_breaks_between_them():
    payloads = [_peer_comp_payload(), _growth_payload()]
    out = render_memo(payloads, view="district", district="Cherry Creek SD")
    # At least one page-break div between the two deep dives
    assert 'class="page-break"' in out
    # Print CSS hint present
    assert "page-break-after" in out or "break-after:page" in out


# ---------------------------------------------------------------------------
# E. Single-payload backward compat
# ---------------------------------------------------------------------------

def test_single_payload_still_produces_valid_html():
    p = _peer_comp_payload()
    out = render_memo(p, view="district", district="Cherry Creek SD")
    assert "<style>" in out
    assert 'class="comp-memo"' in out
    # Scorecard is shown even for single payloads now
    assert 'class="scorecard"' in out
    # Deep dive is shown
    assert 'class="deep-dive"' in out


def test_single_payload_union_view_keeps_union_prepared_for():
    p = _peer_comp_payload()
    out = render_memo(p, view="union", district="Cherry Creek School District")
    assert "Cherry Creek Education Association" in out


def test_single_payload_district_view_keeps_district_prepared_for():
    p = _peer_comp_payload()
    out = render_memo(p, view="district", district="Cherry Creek School District")
    assert (
        'Prepared for</span><span class="val">Cherry Creek School District'
        in out
    )


def test_multi_envelope_form_also_works():
    """Backend may pass {multi: True, analyses: [...]} envelope."""
    envelope = {"multi": True, "analyses": [_peer_comp_payload(), _growth_payload()]}
    out = render_memo(envelope, view="district", district="Cherry Creek SD")
    assert 'class="scorecard"' in out
    assert "Peer Comp at Point" in out
    assert "Salary Growth vs Peers" in out


# ---------------------------------------------------------------------------
# F. headline_metric derivation
# ---------------------------------------------------------------------------

def test_derive_headline_metric_prefers_explicit_field():
    p = {"headline_metric": "explicit metric", "summary": "fallback summary"}
    assert _derive_headline_metric(p) == "explicit metric"


def test_derive_headline_metric_falls_back_to_summary_first_sentence():
    p = {"summary": "Cherry Creek trails by $7,850. More detail follows."}
    out = _derive_headline_metric(p)
    assert out == "Cherry Creek trails by $7,850."


def test_derive_headline_metric_falls_back_to_narrative():
    p = {"narrative_district": "Big finding here. Other stuff."}
    assert _derive_headline_metric(p) == "Big finding here."


def test_derive_headline_metric_falls_back_to_headline_number():
    p = {"headline_number": 1234.0, "headline_unit": "$ gap"}
    out = _derive_headline_metric(p)
    assert "1,234" in out
    assert "$" in out


# ---------------------------------------------------------------------------
# G. status derivation
# ---------------------------------------------------------------------------

def test_derive_status_from_explicit_below():
    label, cls = _derive_status({"status": "Below peer median by a lot"})
    assert cls == "below"


def test_derive_status_from_keyword_above():
    label, cls = _derive_status({"headline_metric": "Salary above peer median"})
    assert cls == "above"


def test_derive_status_from_negative_headline_number_with_gap_unit():
    label, cls = _derive_status({"headline_number": -5000, "headline_unit": "$ gap vs peer median"})
    assert cls == "below"


def test_derive_status_unknown_returns_em_dash():
    label, cls = _derive_status({"title": "Random"})
    assert label == "—"
    assert cls == ""


# ---------------------------------------------------------------------------
# H. List with empty payloads doesn't crash
# ---------------------------------------------------------------------------

def test_empty_list_does_not_crash():
    out = render_memo([], view="district", district="X")
    assert "<svg" in out or "No analyses" in out


# ---------------------------------------------------------------------------
# Honest-memo positioning header
# ---------------------------------------------------------------------------

# A short stable phrase from the disclaimer — sturdy against minor wording
# tweaks but tight enough to confirm the actual paragraph rendered.
_DISCLAIMER_FRAGMENT = "We make causal claims only where the data supports them"


def test_memo_includes_honest_positioning_header_single_payload():
    out = render_memo(_peer_comp_payload(), view="district", district="Cherry Creek SD")
    assert _DISCLAIMER_FRAGMENT in out, (
        "Single-payload memo must include the honest-memo positioning disclaimer"
    )
    # And the methodology-note styling: italic + muted color, NOT a banner.
    assert "memo-disclaimer" in out
    assert "font-style:italic" in out


def test_memo_includes_honest_positioning_header_multi_payload():
    payloads = [_peer_comp_payload(), _growth_payload()]
    out = render_memo(payloads, view="district", district="Cherry Creek SD")
    assert _DISCLAIMER_FRAGMENT in out


def test_honest_positioning_header_appears_once_not_per_analysis():
    # Five analyses → still one disclaimer. The disclaimer is a memo-level
    # methodology note, not a per-section banner.
    payloads = [
        _peer_comp_payload(),
        _growth_payload(),
        _peer_comp_payload(headline_metric="other 1"),
        _growth_payload(headline_metric="other 2"),
        _peer_comp_payload(headline_metric="other 3"),
    ]
    out = render_memo(payloads, view="district", district="Cherry Creek SD")
    assert out.count(_DISCLAIMER_FRAGMENT) == 1, (
        f"Expected disclaimer once per memo, got {out.count(_DISCLAIMER_FRAGMENT)}"
    )


def test_honest_positioning_header_present_in_union_view():
    out = render_memo(
        _peer_comp_payload(), view="union",
        district="Cherry Creek School District",
    )
    assert _DISCLAIMER_FRAGMENT in out
