"""Tests for the comp_memo tooltip / line chart / union-name additions.

Covers:
  - SVG bar/grouped charts wrap rects in <g><title> for native hover tooltips.
  - _wrap_audit_nums uses the audit dict when provided, falls back otherwise.
  - render_svg_line_chart emits one <polyline> per series and circle markers
    with <title> tooltips.
  - Y-axis renders 5-7 ticks across typical salary ranges.
  - union_for resolves Cherry Creek correctly and falls back gracefully.
"""
from __future__ import annotations

import re

from web.services.comp_memo import (
    _nice_ticks,
    _wrap_audit_nums,
    render_memo,
    render_svg_bar_chart,
    render_svg_grouped_bar,
    render_svg_line_chart,
)
from web.services.union_names import UNION_NAMES, union_for


# ---------------------------------------------------------------------------
# A. Hover tooltips on bar charts
# ---------------------------------------------------------------------------

def test_bar_chart_each_rect_has_title_tooltip():
    svg = render_svg_bar_chart(
        labels=["Cherry Creek", "Denver", "Boulder Valley"],
        values=[75000.0, 70000.0, 80000.0],
        highlight_index=0,
        y_label="Salary at experience=5",
    )
    # One <g><title>...</title><rect/></g> per bar
    assert svg.count("<rect ") == 3
    assert svg.count("<title>") == 3
    # Title text includes label + formatted value
    assert "Cherry Creek: $75k" in svg
    assert "Denver: $70k" in svg
    assert "Boulder Valley: $80k" in svg


def test_grouped_bar_chart_titles_include_label_and_group():
    svg = render_svg_grouped_bar(
        labels=["Cherry Creek", "Denver"],
        groups=["BA", "MA"],
        values=[[55000, 50000], [70000, 65000]],
        highlight_index=0,
        y_label="Salary",
    )
    # 2 districts × 2 groups = 4 data bars → 4 titles. (Legend swatches are
    # also <rect> elements but have no <title>, so titles == data bars.)
    assert svg.count("<title>") == 4
    assert "Cherry Creek — BA" in svg or "Cherry Creek &#8212; BA" in svg


# ---------------------------------------------------------------------------
# B. Audit-num tooltip lookup
# ---------------------------------------------------------------------------

def test_wrap_audit_nums_uses_audit_dict_when_present():
    audit = {
        "$74,005": "Cherry Creek SD, exp=5, lane=MA, year=2024-2025",
        "$72,000": "Peer median across 12 CO districts (2024-2025)",
    }
    out = _wrap_audit_nums(
        "Earns $74,005 vs $72,000 median.",
        district="Cherry Creek SD",
        year="2024-2025",
        audit=audit,
    )
    assert "Cherry Creek SD, exp=5, lane=MA, year=2024-2025" in out
    assert "Peer median across 12 CO districts (2024-2025)" in out
    # Both numbers must be wrapped
    assert out.count('class="audit-num"') == 2


def test_wrap_audit_nums_falls_back_when_key_missing():
    audit = {"$74,005": "Cherry Creek detail"}
    out = _wrap_audit_nums(
        "Earns $74,005, peer is $99,999.",
        district="Cherry Creek SD",
        year="2024-2025",
        audit=audit,
    )
    # First number uses dict; second falls back to "Source: ..."
    assert "Cherry Creek detail" in out
    assert "Source: Cherry Creek SD 2024-2025" in out


def test_wrap_audit_nums_no_audit_falls_back_legacy():
    out = _wrap_audit_nums("$50,000", district="Denver", year="2024-2025")
    assert 'class="audit-num"' in out
    assert "Source: Denver 2024-2025" in out


def test_wrap_audit_nums_percent_only_wraps_when_in_audit():
    # Without audit: don't wrap percentages (avoids dotted underline noise)
    out = _wrap_audit_nums("Up 10% YoY", district="Denver")
    assert 'class="audit-num"' not in out
    # With matching audit entry: wrap it
    audit = {"100.0%": "Cherry Creek 5-yr CAGR"}
    out2 = _wrap_audit_nums("Achieved 100.0% growth", district="Denver", audit=audit)
    assert 'class="audit-num"' in out2
    assert "Cherry Creek 5-yr CAGR" in out2


# ---------------------------------------------------------------------------
# C. Line chart
# ---------------------------------------------------------------------------

def test_line_chart_emits_polyline_per_series():
    svg = render_svg_line_chart(
        x_labels=["2020-2021", "2021-2022", "2022-2023", "2023-2024", "2024-2025"],
        series=[
            {"label": "Cherry Creek", "values": [50000, 53000, 56000, 60000, 65000], "highlight": True},
            {"label": "Peer median", "values": [48000, 50000, 52000, 55000, 58000], "highlight": False},
            {"label": "Peer 75th", "values": [52000, 54000, 57000, 60000, 64000], "highlight": False},
        ],
        y_label="MA, year 5 ($)",
    )
    # Three series → three polylines
    assert svg.count("<polyline ") == 3
    # Highlighted series uses the focal accent (clay, was gold);
    # peers use NAVY at 60% opacity. Asserting via the module constants
    # so a future palette swap doesn't require a test update.
    from web.services.comp_memo import GOLD, NAVY
    assert GOLD in svg  # focal accent (currently clay #9b6b3e)
    assert NAVY in svg
    assert 'stroke-opacity="0.6"' in svg
    # Each datapoint gets a circle with a <title> tooltip
    assert svg.count("<circle ") == 15  # 5 points × 3 series
    assert svg.count("<title>") >= 15


def test_line_chart_handles_legacy_x_kwarg():
    # Backward compat: comp_lab.py historically uses x= not x_labels=
    svg = render_svg_line_chart(
        x=["2024", "2025"],
        series=[{"label": "X", "values": [1, 2], "highlight": True}],
    )
    assert "<polyline " in svg


def test_line_chart_handles_none_values():
    svg = render_svg_line_chart(
        x_labels=["2020", "2021", "2022"],
        series=[{"label": "Sparse", "values": [50000, None, 60000], "highlight": True}],
    )
    # None is skipped — only 2 dots, polyline connects the present points
    assert svg.count("<circle ") == 2
    assert svg.count("<polyline ") == 1


def test_line_chart_empty_returns_placeholder():
    svg = render_svg_line_chart(x_labels=[], series=[])
    assert "<svg" in svg
    assert "No chart data available" in svg


# ---------------------------------------------------------------------------
# D. Y-axis ticks (5-7 across typical salary ranges)
# ---------------------------------------------------------------------------

def _count_y_ticks_in_svg(svg: str) -> int:
    """Count y-axis tick labels.

    Y-tick labels are end-anchored, font-size 10, and have no rotation
    transform (rotated x-axis labels would also be end-anchored). Inner
    text is a numeric value that may include $/k.
    """
    pat = re.compile(
        r'<text\s+x="[\d.\-]+"\s+y="[\d.\-]+"\s+text-anchor="end"\s+'
        r'fill="[^"]+"\s+font-size="10">([^<]+)</text>'
    )
    out = 0
    for m in pat.finditer(svg):
        body = m.group(1).strip()
        # Numeric tick labels (incl. $/k/-/. ); skip alphabetic cluster labels
        if re.fullmatch(r'-?\$?[\d.,kKmM]+', body):
            out += 1
    return out


def test_grouped_bar_has_5_to_7_y_ticks_for_salary_range():
    svg = render_svg_grouped_bar(
        labels=["A", "B", "C", "D"],
        groups=["BA", "MA"],
        values=[[50000, 55000, 60000, 65000], [70000, 75000, 80000, 85000]],
        y_label="$",
    )
    n = _count_y_ticks_in_svg(svg)
    assert 5 <= n <= 8, f"expected 5-7 (or 8) y-axis ticks, got {n}"


def test_line_chart_has_5_to_7_y_ticks_for_salary_range():
    svg = render_svg_line_chart(
        x_labels=["2020", "2021", "2022", "2023", "2024"],
        series=[{"label": "x", "values": [50000, 60000, 70000, 85000, 100000], "highlight": True}],
        y_label="$",
    )
    n = _count_y_ticks_in_svg(svg)
    assert 5 <= n <= 8, f"expected 5-7 (or 8) y-axis ticks, got {n}"


def test_nice_ticks_returns_clean_numbers():
    ticks = _nice_ticks(0, 100000, target=6)
    assert len(ticks) >= 5
    assert len(ticks) <= 8
    # All ticks should be round to a clean step (multiples of 20k for this range)
    step = ticks[1] - ticks[0] if len(ticks) > 1 else 1
    for t in ticks:
        assert abs(t / step - round(t / step)) < 1e-6, f"tick {t} not aligned to step {step}"


def test_nice_ticks_50k_to_100k():
    ticks = _nice_ticks(50000, 100000, target=6)
    assert 5 <= len(ticks) <= 8


# ---------------------------------------------------------------------------
# E. Union name resolution
# ---------------------------------------------------------------------------

def test_union_for_cherry_creek_returns_ccea():
    assert union_for("Cherry Creek School District") == "Cherry Creek Education Association"
    assert union_for("Cherry Creek Schools") == "Cherry Creek Education Association"


def test_union_for_unknown_district_falls_back():
    out = union_for("Some Tiny SD 99")
    assert "Some Tiny SD 99" in out
    assert "teachers" in out.lower()


def test_union_for_empty_input_safe():
    # Doesn't crash on empty / falsy input
    out = union_for("")
    assert isinstance(out, str)
    assert out  # non-empty


def test_union_names_dict_covers_required_co_districts():
    # Spot-check the spec-required mappings exist
    required = [
        "Cherry Creek School District",
        "Denver Public Schools",
        "Jefferson County Public Schools",
        "Boulder Valley SD",
        "Poudre School District",
        "Adams 12 Five Star Schools",
        "Aurora Public Schools",
    ]
    for d in required:
        assert d in UNION_NAMES, f"missing required district mapping: {d}"
        assert "Education Association" in UNION_NAMES[d] or "Classroom Teachers" in UNION_NAMES[d]


# ---------------------------------------------------------------------------
# render_memo — union view uses union name in "Prepared for"
# ---------------------------------------------------------------------------

def test_render_memo_union_view_prepares_for_union():
    payload = {
        "title": "Comp Snapshot",
        "subtitle": "MA, year 5",
        "headline_number": 75000.0,
        "headline_unit": "MA · year 5",
        "narrative_district": "District-side narrative",
        "narrative_union": "Union-side narrative",
        "chart": {"type": "bar", "labels": ["Cherry Creek"], "values": [75000.0]},
        "table": [["District", "Salary"], ["Cherry Creek", "$75,000"]],
        "data_sufficient": True,
    }
    html = render_memo(payload, view="union", district="Cherry Creek School District")
    assert "Cherry Creek Education Association" in html
    # The "Prepared for" line specifically (not just somewhere in the body)
    assert "Prepared for</span><span class=\"val\">Cherry Creek Education Association" in html


def test_render_memo_district_view_keeps_district_name():
    payload = {
        "title": "Comp Snapshot",
        "headline_number": 75000.0,
        "headline_unit": "MA · year 5",
        "narrative_district": "x",
        "chart": {"type": "bar", "labels": ["Cherry Creek"], "values": [75000.0]},
    }
    html = render_memo(payload, view="district", district="Cherry Creek School District")
    assert "Prepared for</span><span class=\"val\">Cherry Creek School District" in html
    # Must NOT have rewritten this header in district view
    assert "Prepared for</span><span class=\"val\">Cherry Creek Education Association" not in html


def test_render_memo_pipes_audit_dict_through_to_table_and_narrative():
    payload = {
        "title": "x",
        "headline_number": 1.0,
        "narrative_district": "Earns $74,005 here.",
        "chart": {"type": "bar", "labels": ["a"], "values": [1]},
        "table": [["District", "Salary"], ["Cherry Creek", "$74,005"]],
        "audit": {"$74,005": "CCSD exp=5 lane=MA year=2024-2025"},
    }
    html = render_memo(payload, view="district", district="Cherry Creek SD")
    # Audit detail must appear in titles (twice — narrative + table cell)
    assert html.count("CCSD exp=5 lane=MA year=2024-2025") >= 2


def test_render_memo_time_series_chart_routes_to_line_renderer():
    payload = {
        "title": "Trend",
        "headline_number": 10.0,
        "headline_unit": "% growth",
        "narrative_district": "x",
        "chart": {
            "type": "time_series",
            "x_labels": ["2020", "2021", "2022", "2023", "2024"],
            "series": [
                {"label": "Cherry Creek", "values": [50000, 53000, 56000, 60000, 65000], "highlight": True},
            ],
            "y_label": "Salary",
        },
    }
    html = render_memo(payload, view="district", district="Cherry Creek SD")
    assert "<polyline " in html
    assert "<circle " in html
