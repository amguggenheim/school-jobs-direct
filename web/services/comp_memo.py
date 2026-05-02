"""Comp Memo — render Comp Lab analysis dicts to self-contained HTML.

Server-side rendering only. CSP allows self/Google Fonts/Leaflet but NOT
Chart.js, so charts are rendered as inline SVG. The output HTML is meant
to be injected into the admin dashboard as innerHTML — it is fully
self-contained (inline styles, no external assets).

Visual design: Mercer/Korn Ferry-style memo. Serif typography, navy +
gold accent, horizontal bars for ranked comparisons, tabular figures.

Three defensibility layers (every memo, not optional):
  1. Audit trail — dollar amounts wrap in span.audit-num with data-source.
  2. Missing-data disclosure — coverage notice when <70% of peers have data.
  3. Scope footer — fixed disclosure of what is + is not modeled.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import html
import re
from typing import Optional


# ---------------------------------------------------------------------------
# Brand palette
# ---------------------------------------------------------------------------

NAVY = "#3a5a78"
NAVY_DEEP = "#2d4760"
GOLD = "#c19a3a"
GOLD_LIGHT = "#e6cf92"
INK = "#2a241e"
SLATE = "#56493c"
MUTED = "#8c7a64"
HAIRLINE = "#d6cbbf"
PAPER = "#fcfaf6"
STRIPE = "#f7f3ed"
POSITIVE = "#3d6b3d"
NEGATIVE = "#a83737"


# ---------------------------------------------------------------------------
# SVG horizontal-bar chart (focal in gold, peers in navy)
# ---------------------------------------------------------------------------

def render_svg_bar_chart(
    *, labels: list[str], values: list[float],
    highlight_index: Optional[int] = None,
    y_label: str = "",
    width: int = 720, height: Optional[int] = None,
) -> str:
    """Render a horizontal bar chart. Focal bar in gold, peers in navy.

    Width/height are SVG canvas dims; height auto-derives from row count
    if not supplied.
    """
    if not labels or not values or len(labels) != len(values):
        return (
            f'<svg width="{width}" height="60" viewBox="0 0 {width} 60" '
            f'xmlns="http://www.w3.org/2000/svg">'
            f'<text x="{width//2}" y="35" text-anchor="middle" '
            f'fill="{MUTED}" font-family="Georgia, serif" font-size="13">'
            f'No chart data available</text></svg>'
        )

    n = len(values)
    row_h = 26
    pad_top = 18
    pad_bot = 28
    if height is None:
        height = pad_top + pad_bot + n * row_h

    margin_l = 180
    margin_r = 90
    plot_w = width - margin_l - margin_r
    if plot_w < 200:
        margin_l = 120
        plot_w = width - margin_l - margin_r

    max_val = max(values) if any(v > 0 for v in values) else 1.0
    max_val_pad = max_val * 1.10 if max_val > 0 else 1.0

    def _fmt_val(v: float) -> str:
        if abs(v) >= 1000:
            return f"${v/1000:.0f}k"
        if abs(v) >= 100:
            return f"{v:.0f}"
        if 0 < abs(v) < 10:
            return f"{v:.2f}"
        return f"{v:.1f}"

    parts: list[str] = [
        f'<svg width="{width}" height="{height}" viewBox="0 0 {width} {height}" '
        f'xmlns="http://www.w3.org/2000/svg" '
        f'font-family="Charter, Iowan Old Style, Georgia, serif" '
        f'style="font-feature-settings: \'tnum\';">'
    ]

    # Hairline rule along plot left edge (axis)
    parts.append(
        f'<line x1="{margin_l}" y1="{pad_top}" x2="{margin_l}" y2="{height-pad_bot}" '
        f'stroke="{HAIRLINE}" stroke-width="1"/>'
    )
    # Light gridlines at 25/50/75/100% of max
    for frac in (0.25, 0.5, 0.75, 1.0):
        x = margin_l + plot_w * frac * (max_val / max_val_pad if max_val_pad else 1)
        parts.append(
            f'<line x1="{x:.1f}" y1="{pad_top}" x2="{x:.1f}" y2="{height-pad_bot}" '
            f'stroke="#ede5db" stroke-width="1" stroke-dasharray="2,3"/>'
        )

    bar_h = row_h * 0.62
    for i, (lbl, val) in enumerate(zip(labels, values)):
        y = pad_top + i * row_h + (row_h - bar_h) / 2
        bw = (val / max_val_pad) * plot_w if max_val_pad else 0
        is_focus = (highlight_index is not None and i == highlight_index)
        fill = GOLD if is_focus else NAVY
        parts.append(
            f'<rect x="{margin_l}" y="{y:.1f}" width="{max(0, bw):.1f}" height="{bar_h:.1f}" '
            f'fill="{fill}" rx="1"/>'
        )
        # Right-side value label
        parts.append(
            f'<text x="{margin_l + bw + 6:.1f}" y="{y + bar_h/2 + 4:.1f}" '
            f'fill="{INK}" font-size="12" font-weight="600">{_fmt_val(val)}</text>'
        )
        # Left-side district name
        label_short = lbl if len(lbl) <= 24 else lbl[:23] + "…"
        weight = "700" if is_focus else "500"
        color = INK if is_focus else SLATE
        parts.append(
            f'<text x="{margin_l - 8}" y="{y + bar_h/2 + 4:.1f}" text-anchor="end" '
            f'fill="{color}" font-size="12" font-weight="{weight}">{html.escape(label_short)}</text>'
        )

    # Axis caption (y_label is actually the x-axis units in horizontal layout)
    if y_label:
        parts.append(
            f'<text x="{margin_l + plot_w/2:.1f}" y="{height - 8}" text-anchor="middle" '
            f'fill="{MUTED}" font-size="10" font-style="italic">{html.escape(y_label)}</text>'
        )

    parts.append('</svg>')
    return "".join(parts)


def render_svg_grouped_bar(
    *, labels: list[str], groups: list[str], values: list[list[float]],
    highlight_index: Optional[int] = None,
    y_label: str = "",
    width: int = 760, height: int = 360,
) -> str:
    """Grouped vertical bar — one cluster per district label, bars per group.

    `values` is a list of lists: outer indexed by group, inner indexed by label.
    """
    if not labels or not groups or not values:
        return render_svg_bar_chart(labels=[], values=[], y_label=y_label, width=width)

    n_groups = len(groups)
    n_labels = len(labels)
    margin_l, margin_r, margin_t, margin_b = 64, 16, 30, 80
    plot_w = width - margin_l - margin_r
    plot_h = height - margin_t - margin_b

    # Flatten to find max
    flat = [v for row in values for v in row]
    max_val = max(flat) if any(v > 0 for v in flat) else 1.0
    max_val_pad = max_val * 1.12 if max_val > 0 else 1.0

    cluster_w = plot_w / n_labels
    bar_w = (cluster_w * 0.78) / n_groups
    inner_pad = (cluster_w * 0.22) / 2

    def _fmt_val(v: float) -> str:
        if abs(v) >= 1000:
            return f"${v/1000:.0f}k"
        if abs(v) >= 100:
            return f"{v:.0f}"
        return f"{v:.1f}"

    parts: list[str] = [
        f'<svg width="{width}" height="{height}" viewBox="0 0 {width} {height}" '
        f'xmlns="http://www.w3.org/2000/svg" '
        f'font-family="Charter, Iowan Old Style, Georgia, serif" '
        f'style="font-feature-settings: \'tnum\';">'
    ]
    # Axes
    parts.append(
        f'<line x1="{margin_l}" y1="{margin_t}" x2="{margin_l}" y2="{margin_t+plot_h}" '
        f'stroke="{HAIRLINE}" stroke-width="1"/>'
    )
    parts.append(
        f'<line x1="{margin_l}" y1="{margin_t+plot_h}" x2="{margin_l+plot_w}" y2="{margin_t+plot_h}" '
        f'stroke="{HAIRLINE}" stroke-width="1"/>'
    )
    # Y-axis labels (max + 0)
    parts.append(
        f'<text x="{margin_l-6}" y="{margin_t+5}" text-anchor="end" fill="{MUTED}" '
        f'font-size="10">{_fmt_val(max_val_pad)}</text>'
    )
    parts.append(
        f'<text x="{margin_l-6}" y="{margin_t+plot_h+4}" text-anchor="end" fill="{MUTED}" '
        f'font-size="10">0</text>'
    )

    # Group palette: focal-row uses GOLD shades, others NAVY shades
    group_colors_focal = [GOLD, GOLD_LIGHT, "#a3833a", "#dfba6a"]
    group_colors_peer = [NAVY, "#5a7a98", NAVY_DEEP, "#7a96b0"]

    for li, lbl in enumerate(labels):
        cluster_x0 = margin_l + li * cluster_w + inner_pad
        is_focus = (highlight_index is not None and li == highlight_index)
        for gi, _grp in enumerate(groups):
            v = values[gi][li] if gi < len(values) and li < len(values[gi]) else 0
            x = cluster_x0 + gi * bar_w
            bh = (v / max_val_pad) * plot_h if max_val_pad else 0
            y = margin_t + plot_h - bh
            fill = (group_colors_focal[gi % len(group_colors_focal)] if is_focus
                    else group_colors_peer[gi % len(group_colors_peer)])
            parts.append(
                f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_w:.1f}" height="{max(0, bh):.1f}" '
                f'fill="{fill}" rx="1"/>'
            )
        # Cluster label below
        label_short = lbl if len(lbl) <= 18 else lbl[:17] + "…"
        center_x = cluster_x0 + (n_groups * bar_w) / 2
        weight = "700" if is_focus else "500"
        color = INK if is_focus else SLATE
        parts.append(
            f'<text x="{center_x:.1f}" y="{margin_t + plot_h + 14:.1f}" '
            f'text-anchor="end" fill="{color}" font-size="10" font-weight="{weight}" '
            f'transform="rotate(-30 {center_x:.1f} {margin_t + plot_h + 14:.1f})">'
            f'{html.escape(label_short)}</text>'
        )

    # Legend
    legend_x = margin_l
    legend_y = margin_t - 18 if margin_t >= 30 else 8
    sw_w, sw_h = 10, 10
    cursor = legend_x
    for gi, grp in enumerate(groups):
        # Use peer color for legend swatches (consistent for all clusters)
        sw_color = group_colors_peer[gi % len(group_colors_peer)]
        parts.append(
            f'<rect x="{cursor}" y="{legend_y}" width="{sw_w}" height="{sw_h}" fill="{sw_color}"/>'
        )
        parts.append(
            f'<text x="{cursor + sw_w + 4}" y="{legend_y + sw_h - 1}" '
            f'fill="{SLATE}" font-size="10">{html.escape(grp)}</text>'
        )
        cursor += sw_w + 6 + 8 * len(grp) + 12

    if y_label:
        parts.append(
            f'<text x="14" y="{margin_t + plot_h/2}" '
            f'transform="rotate(-90 14 {margin_t + plot_h/2})" '
            f'text-anchor="middle" fill="{MUTED}" font-size="10" font-style="italic">'
            f'{html.escape(y_label)}</text>'
        )

    parts.append('</svg>')
    return "".join(parts)


def render_svg_line_chart(
    *, x: list[str], series: list[dict],
    y_label: str = "",
    width: int = 720, height: int = 320,
) -> str:
    """Line chart. `series` is [{label, values, highlight}]."""
    if not x or not series:
        return render_svg_bar_chart(labels=[], values=[], y_label=y_label, width=width)

    margin_l, margin_r, margin_t, margin_b = 64, 24, 30, 70
    plot_w = width - margin_l - margin_r
    plot_h = height - margin_t - margin_b
    n = len(x)
    # Flatten all numeric series to find range
    flat = [float(v) for s in series for v in (s.get("values") or []) if v is not None]
    if not flat:
        return render_svg_bar_chart(labels=[], values=[], y_label=y_label, width=width)
    max_val = max(flat)
    min_val = min(flat)
    max_val_pad = max_val * 1.10 if max_val > 0 else 1.0
    min_val_pad = min(min_val, 0) if min_val >= 0 else min_val * 1.10

    def _xpos(i: int) -> float:
        if n <= 1:
            return margin_l + plot_w / 2
        return margin_l + (i / (n - 1)) * plot_w

    def _ypos(v: float) -> float:
        if max_val_pad == min_val_pad:
            return margin_t + plot_h / 2
        return margin_t + plot_h - ((v - min_val_pad) / (max_val_pad - min_val_pad)) * plot_h

    def _fmt_val(v: float) -> str:
        if abs(v) >= 1000:
            return f"${v/1000:.0f}k"
        if abs(v) >= 100:
            return f"{v:.0f}"
        return f"{v:.1f}"

    parts: list[str] = [
        f'<svg width="{width}" height="{height}" viewBox="0 0 {width} {height}" '
        f'xmlns="http://www.w3.org/2000/svg" '
        f'font-family="Charter, Iowan Old Style, Georgia, serif" '
        f'style="font-feature-settings: \'tnum\';">'
    ]
    # Axes
    parts.append(
        f'<line x1="{margin_l}" y1="{margin_t}" x2="{margin_l}" y2="{margin_t+plot_h}" '
        f'stroke="{HAIRLINE}" stroke-width="1"/>'
    )
    parts.append(
        f'<line x1="{margin_l}" y1="{margin_t+plot_h}" x2="{margin_l+plot_w}" y2="{margin_t+plot_h}" '
        f'stroke="{HAIRLINE}" stroke-width="1"/>'
    )
    # Y ticks (max, mid, min)
    for v_tick in (max_val_pad, (max_val_pad + min_val_pad) / 2, min_val_pad):
        y = _ypos(v_tick)
        parts.append(
            f'<text x="{margin_l-6}" y="{y+3:.1f}" text-anchor="end" fill="{MUTED}" '
            f'font-size="10">{_fmt_val(v_tick)}</text>'
        )
        parts.append(
            f'<line x1="{margin_l}" y1="{y:.1f}" x2="{margin_l+plot_w}" y2="{y:.1f}" '
            f'stroke="#ede5db" stroke-width="1" stroke-dasharray="2,3"/>'
        )

    # X labels
    for i, xlbl in enumerate(x):
        xp = _xpos(i)
        parts.append(
            f'<text x="{xp:.1f}" y="{margin_t+plot_h+14}" text-anchor="middle" fill="{SLATE}" '
            f'font-size="10">{html.escape(str(xlbl))}</text>'
        )

    # Series
    for s in series:
        vals = s.get("values") or []
        is_focus = bool(s.get("highlight"))
        color = GOLD if is_focus else NAVY
        stroke_w = 2.4 if is_focus else 1.6
        # Path
        pts = []
        for i, v in enumerate(vals):
            if v is None:
                continue
            try:
                pts.append(f"{_xpos(i):.1f},{_ypos(float(v)):.1f}")
            except (TypeError, ValueError):
                continue
        if pts:
            d = "M " + " L ".join(pts)
            parts.append(
                f'<path d="{d}" stroke="{color}" stroke-width="{stroke_w}" fill="none"/>'
            )
        # Dots
        for i, v in enumerate(vals):
            if v is None:
                continue
            try:
                cx = _xpos(i)
                cy = _ypos(float(v))
            except (TypeError, ValueError):
                continue
            r = 3.5 if is_focus else 2.5
            parts.append(
                f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r}" fill="{color}"/>'
            )

    # Legend (top-right)
    leg_x = margin_l + plot_w - 140
    leg_y = margin_t + 4
    cursor_y = leg_y
    for s in series:
        is_focus = bool(s.get("highlight"))
        color = GOLD if is_focus else NAVY
        parts.append(
            f'<line x1="{leg_x}" y1="{cursor_y}" x2="{leg_x+18}" y2="{cursor_y}" '
            f'stroke="{color}" stroke-width="2.4"/>'
        )
        parts.append(
            f'<text x="{leg_x+22}" y="{cursor_y+3}" fill="{SLATE}" font-size="10">'
            f'{html.escape(str(s.get("label") or ""))}</text>'
        )
        cursor_y += 14

    if y_label:
        parts.append(
            f'<text x="14" y="{margin_t + plot_h/2}" '
            f'transform="rotate(-90 14 {margin_t + plot_h/2})" '
            f'text-anchor="middle" fill="{MUTED}" font-size="10" font-style="italic">'
            f'{html.escape(y_label)}</text>'
        )

    parts.append('</svg>')
    return "".join(parts)


# ---------------------------------------------------------------------------
# Memo styles — Mercer/Korn-Ferry style
# ---------------------------------------------------------------------------

_MEMO_CSS = (
    ".comp-memo{font-family:'Charter','Source Serif Pro','Iowan Old Style','Apple Garamond',Baskerville,Georgia,serif;"
    f"color:{INK};background:{PAPER};border:1px solid {HAIRLINE};border-radius:4px;"
    "padding:48px 70px 36px;max-width:840px;line-height:1.6;font-size:15px;"
    "font-feature-settings:'tnum';margin:0 auto;}"
    f".comp-memo .memo-head{{border-bottom:1px solid {HAIRLINE};padding-bottom:14px;margin-bottom:22px;"
    "display:grid;grid-template-columns:auto 1fr;gap:6px 14px;font-size:12px;}"
    f".comp-memo .memo-head .lbl{{color:{MUTED};text-transform:uppercase;letter-spacing:1.2px;font-size:10px;"
    "font-weight:600;font-family:'Helvetica Neue','Inter',sans-serif;align-self:center;}"
    f".comp-memo .memo-head .val{{color:{INK};font-size:13px;}}"
    f".comp-memo .gold-rule{{height:2px;background:{GOLD};width:48px;margin:0 0 14px 0;}}"
    f".comp-memo h1{{font-size:30px;color:{NAVY};margin:0 0 8px;letter-spacing:-0.005em;font-weight:700;line-height:1.15;}}"
    f".comp-memo .subtitle{{font-size:13px;color:{MUTED};margin-bottom:24px;font-style:italic;}}"
    f".comp-memo .view-badge{{display:inline-block;padding:3px 10px;background:{NAVY};color:#fff;border-radius:2px;"
    "font-size:9px;font-weight:700;letter-spacing:1.4px;text-transform:uppercase;font-family:'Helvetica Neue','Inter',sans-serif;"
    "margin-left:auto;}"
    f".comp-memo .view-badge.union{{background:{GOLD};color:{INK};}}"
    f".comp-memo .headline-pull{{margin:24px 0 28px;padding:18px 0;border-top:1px solid {HAIRLINE};border-bottom:1px solid {HAIRLINE};text-align:center;}}"
    f".comp-memo .headline-num{{font-size:56px;color:{GOLD};font-weight:700;line-height:1;letter-spacing:-0.01em;}}"
    f".comp-memo .headline-unit{{font-size:10px;color:{MUTED};text-transform:uppercase;letter-spacing:1.6px;margin-top:6px;font-family:'Helvetica Neue','Inter',sans-serif;font-weight:600;}}"
    f".comp-memo h2.section{{font-size:18px;color:{NAVY};margin:28px 0 10px;font-weight:700;border-bottom:1px solid {HAIRLINE};padding-bottom:5px;}}"
    ".comp-memo p.narrative{font-size:15px;margin:0 0 18px;}"
    f".comp-memo .chart-wrap{{margin:18px 0 24px;padding:14px 0;border-top:1px solid {HAIRLINE};border-bottom:1px solid {HAIRLINE};overflow-x:auto;}}"
    "@media (max-width: 720px){.comp-memo .chart-wrap svg{width:100%;height:auto;}}"
    "@media print{.comp-memo .chart-wrap svg{max-width:100%;}}"
    ".comp-memo table{width:100%;border-collapse:collapse;margin:14px 0 22px;font-size:12.5px;}"
    f".comp-memo th{{background:transparent;border-bottom:2px solid {NAVY};padding:7px 8px;text-align:left;"
    f"font-weight:700;color:{NAVY};font-family:'Helvetica Neue','Inter',sans-serif;font-size:10.5px;text-transform:uppercase;letter-spacing:0.6px;}}"
    f".comp-memo td{{border-bottom:1px solid {HAIRLINE};padding:7px 8px;color:{INK};}}"
    f".comp-memo tr:nth-child(even) td{{background:{STRIPE};}}"
    ".comp-memo td.num,.comp-memo th.num{text-align:right;}"
    f".comp-memo tr.median td{{font-weight:700;border-top:1px solid {NAVY};}}"
    f".comp-memo .audit-num{{border-bottom:1px dotted {GOLD};cursor:help;}}"
    f".comp-memo .audit-num:hover{{background:#fdf6e3;}}"
    f".comp-memo .coverage-note{{background:#fcf6e6;border-left:3px solid {GOLD};padding:10px 14px;margin:0 0 22px;"
    f"font-size:12px;color:{SLATE};font-style:italic;}}"
    f".comp-memo .scope-footer{{margin-top:32px;padding:14px 16px;background:{STRIPE};border:1px solid {HAIRLINE};"
    f"border-radius:2px;font-size:11px;color:{MUTED};line-height:1.5;font-family:'Helvetica Neue','Inter',sans-serif;}}"
    f".comp-memo .footnotes{{font-size:11px;color:{MUTED};border-top:1px solid {HAIRLINE};padding-top:12px;margin-top:18px;"
    "font-family:'Helvetica Neue','Inter',sans-serif;}"
    ".comp-memo .footnotes ol{margin:0;padding-left:18px;}"
    f".comp-memo .footnotes a{{color:{NAVY};word-break:break-all;}}"
    f".comp-memo .memo-id{{margin-top:14px;font-size:10px;color:{MUTED};text-align:right;letter-spacing:1.4px;text-transform:uppercase;font-family:'Helvetica Neue','Inter',sans-serif;}}"
    f".comp-memo .insufficient{{padding:14px;background:#fff4e6;border:1px solid {GOLD_LIGHT};border-radius:2px;"
    "color:#8c5a1a;font-size:13px;margin-bottom:18px;}"
    f".comp-memo .exec-summary{{margin:0 0 22px;padding:16px 18px;background:#fff;border:1px solid {HAIRLINE};border-left:3px solid {NAVY};border-radius:2px;}}"
    f".comp-memo .exec-summary h3{{margin:0 0 8px;font-size:11px;text-transform:uppercase;letter-spacing:1.4px;color:{NAVY};font-family:'Helvetica Neue','Inter',sans-serif;font-weight:700;}}"
    ".comp-memo .exec-summary ul{margin:8px 0 6px;padding-left:18px;}"
    ".comp-memo .exec-summary li{margin-bottom:6px;font-size:13.5px;}"
    f".comp-memo .exec-summary .closer{{margin:8px 0 0;font-size:13.5px;color:{INK};font-style:italic;}}"
)


_SCOPE_FOOTER_TEXT = (
    "Analysis covers base salary plus reported stipends only. PERA contribution rates and "
    "multipliers are statewide-standardized except DPS; HAS3 is the district-controlled lever in "
    "pension value. Working conditions (class size, prep periods), health benefits, and SAIP-style "
    "supplements not in the salary_rules schema are NOT modeled. These materially affect total "
    "compensation; consult source CBAs and PERA for full picture."
)


# ---------------------------------------------------------------------------
# Audit-trail helpers
# ---------------------------------------------------------------------------

_DOLLAR_RE = re.compile(r"(\$\s*[0-9]{1,3}(?:,[0-9]{3})+|\$\s*[0-9]+(?!,))")


def _wrap_audit_nums(html_fragment: str, *, district: str = "", year: str = "") -> str:
    """Wrap $X,XXX matches in a span.audit-num. Operates on already-escaped HTML."""
    if not html_fragment:
        return html_fragment
    src = html.escape(f"{district} {year}".strip()) if (district or year) else ""
    repl = (
        f'<span class="audit-num" data-source="{src}" '
        f'title="Source: {src or "see footnotes"}">\\1</span>'
    )
    return _DOLLAR_RE.sub(repl, html_fragment)


# ---------------------------------------------------------------------------
# Memo renderer
# ---------------------------------------------------------------------------

def render_memo(
    payload: dict, *, view: str = "district",
    exec_summary_md: Optional[str] = None,
    district: Optional[str] = None,
) -> str:
    """Render an analysis payload to standalone HTML.

    Optional `exec_summary_md` is markdown produced by comp_summary_llm.
    `district` is the focal district name for audit-trail data attributes.
    """
    view = (view or "district").lower()
    if view not in ("district", "union"):
        view = "district"

    title = html.escape(payload.get("title") or "")
    subtitle = html.escape(payload.get("subtitle") or "")
    headline_num = payload.get("headline_number")
    headline_unit = payload.get("headline_unit") or ""

    if isinstance(headline_num, float):
        if abs(headline_num) >= 1000:
            headline_str = f"${headline_num:,.0f}"
        elif "%" in headline_unit or "percentile" in headline_unit.lower() or "CAGR" in headline_unit or "growth" in headline_unit.lower() or "× " in headline_unit or "ratio" in headline_unit.lower():
            headline_str = f"{headline_num:.2f}" if "ratio" in headline_unit.lower() or "× " in headline_unit else f"{headline_num:.1f}"
        else:
            headline_str = f"{headline_num:,.1f}"
    elif isinstance(headline_num, int):
        if "$" in headline_unit:
            headline_str = f"${headline_num:,}"
        else:
            headline_str = f"{headline_num:,}"
    else:
        headline_str = str(headline_num) if headline_num is not None else "—"

    narrative = payload.get(
        "narrative_district" if view == "district" else "narrative_union"
    ) or ""
    narrative_html = _wrap_audit_nums(html.escape(narrative).replace("\n", "<br>"),
                                      district=district or "")

    chart = payload.get("chart") or {}
    chart_type = (chart.get("type") or "bar").lower()
    if chart_type == "grouped_bar":
        svg = render_svg_grouped_bar(
            labels=chart.get("labels") or [],
            groups=chart.get("groups") or [],
            values=chart.get("values") or [],
            highlight_index=chart.get("highlight_index"),
            y_label=chart.get("y_label") or "",
        )
    elif chart_type == "line":
        svg = render_svg_line_chart(
            x=chart.get("x") or chart.get("labels") or [],
            series=chart.get("series") or [],
            y_label=chart.get("y_label") or "",
        )
    else:
        svg = render_svg_bar_chart(
            labels=chart.get("labels") or [],
            values=chart.get("values") or [],
            highlight_index=chart.get("highlight_index"),
            y_label=chart.get("y_label") or "",
        )

    table = payload.get("table") or []
    table_html = _render_table(table, district=district or "")

    footnotes = payload.get("footnotes") or []
    fn_html = _render_footnotes(footnotes)

    insufficient_banner = ""
    if not payload.get("data_sufficient", True):
        reason = html.escape(payload.get("insufficient_reason") or "Insufficient data.")
        insufficient_banner = (
            f'<div class="insufficient"><strong>Insufficient data:</strong> {reason}</div>'
        )

    badge_class = "" if view == "district" else "union"
    badge_text = "HR / Comp" if view == "district" else "Union / Member"

    # Coverage / missing-data disclosure
    coverage = payload.get("coverage") or {}
    total_peers = int(coverage.get("total_peers") or 0)
    with_data = int(coverage.get("with_data") or 0)
    coverage_html = ""
    if total_peers > 0:
        ratio = with_data / total_peers if total_peers else 1.0
        if ratio < 0.7:
            missing = total_peers - with_data
            coverage_html = (
                f'<div class="coverage-note">Coverage note: {missing} of {total_peers} peers '
                f"don't publish the data needed for this analysis; analysis covers "
                f"{with_data} of {total_peers}.</div>"
            )

    # Memo header (TO/FROM/RE/DATE/PREPARED FOR)
    today = _dt.date.today().strftime("%B %d, %Y")
    focal = district or "—"
    re_line = (payload.get("title") or "Comp Analysis")
    head_role = "HR / Compensation Team" if view == "district" else "Union Researcher / Bargaining Team"
    memo_head = (
        '<div class="memo-head">'
        f'<span class="lbl">To</span><span class="val">{html.escape(head_role)}</span>'
        '<span class="lbl">From</span><span class="val">OneBoard Comp Lab</span>'
        f'<span class="lbl">Re</span><span class="val">{html.escape(re_line)} — {html.escape(focal)}</span>'
        f'<span class="lbl">Date</span><span class="val">{today}</span>'
        f'<span class="lbl">Prepared for</span><span class="val">{html.escape(focal)}</span>'
        '</div>'
    )

    # Exec summary (LLM, markdown bullets)
    exec_html = ""
    if exec_summary_md:
        exec_html = _render_exec_summary(exec_summary_md)

    # Memo ID — deterministic short hash
    memo_id = hashlib.sha1(
        f"{focal}|{re_line}|{today}|{view}".encode("utf-8")
    ).hexdigest()[:10].upper()

    return (
        f'<style>{_MEMO_CSS}</style>'
        f'<div class="comp-memo">'
        f'  {memo_head}'
        f'  <div class="gold-rule"></div>'
        f'  <div style="display:flex;align-items:flex-start;gap:12px;">'
        f'    <h1>{title}</h1>'
        f'    <span class="view-badge {badge_class}">{badge_text}</span>'
        f'  </div>'
        f'  <div class="subtitle">{subtitle}</div>'
        f'  {coverage_html}'
        f'  {insufficient_banner}'
        f'  {exec_html}'
        f'  <div class="headline-pull">'
        f'    <div class="headline-num">{headline_str}</div>'
        f'    <div class="headline-unit">{html.escape(headline_unit)}</div>'
        f'  </div>'
        f'  <h2 class="section">Findings</h2>'
        f'  <p class="narrative">{narrative_html}</p>'
        f'  <div class="chart-wrap">{svg}</div>'
        f'  <h2 class="section">Detail</h2>'
        f'  {table_html}'
        f'  <div class="scope-footer">{html.escape(_SCOPE_FOOTER_TEXT)}</div>'
        f'  {fn_html}'
        f'  <div class="memo-id">Memo ID · {memo_id}</div>'
        f'</div>'
    )


def _render_exec_summary(md: str) -> str:
    """Convert a small subset of markdown (bold, bullets) to HTML for the exec-summary block."""
    lines = (md or "").strip().splitlines()
    bullets: list[str] = []
    closer: str = ""
    title_seen = False
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if line.startswith("**Executive Summary**") or line.lower().startswith("# executive summary"):
            title_seen = True
            continue
        if line.startswith(("- ", "* ")):
            bullets.append(line[2:].strip())
        else:
            # First non-bullet, non-title line after bullets → treat as closer
            if bullets and not closer:
                closer = line
    # Convert **bold** in bullets/closer to <strong>
    def _bold(s: str) -> str:
        s = html.escape(s)
        return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)

    items = "".join(f"<li>{_bold(b)}</li>" for b in bullets if b)
    closer_html = f'<p class="closer">{_bold(closer)}</p>' if closer else ""
    if not items and not closer_html:
        return ""
    return (
        '<div class="exec-summary">'
        '<h3>Executive Summary</h3>'
        f'<ul>{items}</ul>'
        f'{closer_html}'
        '</div>'
    )


def _is_numeric_cell(s: str) -> bool:
    """Heuristic: is this cell a money/percent/ratio number we should right-align?"""
    if not s:
        return False
    t = s.strip()
    if t.startswith("$") or t.endswith("%"):
        return True
    if t.startswith("#"):  # rank like "#3"
        return False
    # Pure number-ish (e.g. "1.42", "60.0", "5,200")
    if re.fullmatch(r"-?\$?\s*[0-9][0-9,\.]*\s*[%×x]?", t):
        return True
    return False


def _render_table(table: list[list], *, district: str = "") -> str:
    if not table:
        return ""
    head = table[0]
    rows = table[1:]

    # Determine numeric columns from first 3 rows of data
    num_cols: set[int] = set()
    for r in rows[:3]:
        for ci, c in enumerate(r):
            if _is_numeric_cell(str(c)):
                num_cols.add(ci)

    def _th(ci: int, c) -> str:
        cls = ' class="num"' if ci in num_cols else ""
        return f'<th{cls}>{html.escape(str(c))}</th>'

    def _td(ci: int, c) -> str:
        cls = ' class="num"' if ci in num_cols else ""
        s = html.escape(str(c))
        if ci in num_cols:
            s = _wrap_audit_nums(s, district=district)
        return f'<td{cls}>{s}</td>'

    thead = "".join(_th(ci, c) for ci, c in enumerate(head))
    body_rows = []
    for row in rows:
        cells = "".join(_td(ci, c) for ci, c in enumerate(row))
        body_rows.append(f'<tr>{cells}</tr>')
    return (
        f'<table><thead><tr>{thead}</tr></thead>'
        f'<tbody>{"".join(body_rows)}</tbody></table>'
    )


def _render_footnotes(footnotes: list[str]) -> str:
    if not footnotes:
        return ""
    items: list[str] = []
    for fn in footnotes:
        s = str(fn)
        if "http://" in s or "https://" in s:
            if ": http" in s:
                label, url = s.split(": ", 1)
                items.append(
                    f'<li>{html.escape(label)}: '
                    f'<a href="{html.escape(url)}" target="_blank" rel="noopener noreferrer">'
                    f'{html.escape(url)}</a></li>'
                )
                continue
            items.append(
                f'<li><a href="{html.escape(s)}" target="_blank" rel="noopener noreferrer">'
                f'{html.escape(s)}</a></li>'
            )
        else:
            items.append(f'<li>{html.escape(s)}</li>')
    return f'<div class="footnotes"><ol>{"".join(items)}</ol></div>'
