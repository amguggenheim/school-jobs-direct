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
import math
import re
from typing import Optional

from web.services.union_names import union_for


# ---------------------------------------------------------------------------
# Brand palette
# ---------------------------------------------------------------------------

NAVY = "#3a5a78"
NAVY_DEEP = "#2d4760"
# Focal-district accent — clay (was gold #c19a3a). Earth-toned, broadsheet,
# distinct from navy peer chrome but doesn't read as Tailwind yellow.
CLAY = "#9b6b3e"
CLAY_LIGHT = "#c08a5a"
# Back-compat aliases — older comp_memo helpers reference GOLD/GOLD_LIGHT.
# Re-pointed at clay so any unported call site is covered.
GOLD = CLAY
GOLD_LIGHT = CLAY_LIGHT
INK = "#2a241e"
SLATE = "#56493c"
MUTED = "#8c7a64"
HAIRLINE = "#d6cbbf"
PAPER = "#fcfaf6"
STRIPE = "#f7f3ed"
POSITIVE = "#3d6b3d"
NEGATIVE = "#a83737"


# ---------------------------------------------------------------------------
# Tick helpers
# ---------------------------------------------------------------------------

def _nice_step(rng: float, target: int = 6) -> float:
    """Pick a 'nice' tick step (1/2/2.5/5 × 10^n) for a value range.

    Used to put 5-7 ticks on a salary-style axis. e.g. range 0..120k → 20k step
    → 7 ticks {0, 20k, ..., 120k}. range 0..3 → 0.5 step. Avoids ugly
    machine-rounded values on the y-axis.
    """
    if rng <= 0:
        return 1.0
    raw = rng / max(1, target)
    mag = 10 ** math.floor(math.log10(raw)) if raw > 0 else 1.0
    norm = raw / mag
    if norm < 1.5:
        nice = 1.0
    elif norm < 3.0:
        nice = 2.0
    elif norm < 4.0:
        nice = 2.5
    elif norm < 7.0:
        nice = 5.0
    else:
        nice = 10.0
    return nice * mag


def _nice_ticks(lo: float, hi: float, target: int = 6) -> list[float]:
    """Return 5-7 'nice' tick values covering [lo, hi]."""
    if hi <= lo:
        return [lo, hi]
    step = _nice_step(hi - lo, target=target)
    if step <= 0:
        return [lo, hi]
    start = math.floor(lo / step) * step
    end = math.ceil(hi / step) * step
    ticks: list[float] = []
    v = start
    # Bound iteration so a degenerate step can't loop forever.
    for _ in range(64):
        ticks.append(v)
        if v >= end - 1e-9:
            break
        v += step
    if len(ticks) > 8:
        # Coarsen: every other
        ticks = ticks[::2]
    return ticks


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
    pad_bot = 36  # extra room for x-axis tick labels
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

    # Nice gridlines + tick labels at the bottom of the chart (5-7 ticks)
    ticks = _nice_ticks(0, max_val_pad, target=6)
    for tv in ticks:
        if max_val_pad <= 0:
            continue
        x = margin_l + (tv / max_val_pad) * plot_w
        # Skip ticks beyond the right edge with a small tolerance
        if x > margin_l + plot_w + 0.5:
            continue
        parts.append(
            f'<line x1="{x:.1f}" y1="{pad_top}" x2="{x:.1f}" y2="{height-pad_bot}" '
            f'stroke="#ede5db" stroke-width="1" stroke-dasharray="2,3"/>'
        )
        # Tick label below the plot
        parts.append(
            f'<text x="{x:.1f}" y="{height-pad_bot+12:.1f}" text-anchor="middle" '
            f'fill="{MUTED}" font-size="10">{_fmt_val(tv)}</text>'
        )

    bar_h = row_h * 0.62
    for i, (lbl, val) in enumerate(zip(labels, values)):
        y = pad_top + i * row_h + (row_h - bar_h) / 2
        bw = (val / max_val_pad) * plot_w if max_val_pad else 0
        is_focus = (highlight_index is not None and i == highlight_index)
        fill = GOLD if is_focus else NAVY
        # Wrap rect in <g><title>...</title> so native browser tooltip fires on hover.
        parts.append(
            f'<g><title>{html.escape(str(lbl))}: {_fmt_val(val)}</title>'
            f'<rect x="{margin_l}" y="{y:.1f}" width="{max(0, bw):.1f}" height="{bar_h:.1f}" '
            f'fill="{fill}" rx="1"/></g>'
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
    # Y-axis ticks (5-7 nice labels) + faint gridlines
    y_ticks = _nice_ticks(0, max_val_pad, target=6)
    for tv in y_ticks:
        if max_val_pad <= 0:
            continue
        ty = margin_t + plot_h - (tv / max_val_pad) * plot_h
        if ty < margin_t - 0.5 or ty > margin_t + plot_h + 0.5:
            continue
        parts.append(
            f'<text x="{margin_l-6}" y="{ty+3:.1f}" text-anchor="end" fill="{MUTED}" '
            f'font-size="10">{_fmt_val(tv)}</text>'
        )
        # Skip the bottom gridline (overlaps the x-axis line drawn above)
        if abs(ty - (margin_t + plot_h)) > 0.5:
            parts.append(
                f'<line x1="{margin_l}" y1="{ty:.1f}" x2="{margin_l+plot_w}" y2="{ty:.1f}" '
                f'stroke="#ede5db" stroke-width="1" stroke-dasharray="2,3"/>'
            )

    # Group palette: focal-row uses GOLD shades, others NAVY shades
    group_colors_focal = [GOLD, GOLD_LIGHT, "#a3833a", "#dfba6a"]
    group_colors_peer = [NAVY, "#5a7a98", NAVY_DEEP, "#7a96b0"]

    for li, lbl in enumerate(labels):
        cluster_x0 = margin_l + li * cluster_w + inner_pad
        is_focus = (highlight_index is not None and li == highlight_index)
        for gi, grp in enumerate(groups):
            v = values[gi][li] if gi < len(values) and li < len(values[gi]) else 0
            x = cluster_x0 + gi * bar_w
            bh = (v / max_val_pad) * plot_h if max_val_pad else 0
            y = margin_t + plot_h - bh
            fill = (group_colors_focal[gi % len(group_colors_focal)] if is_focus
                    else group_colors_peer[gi % len(group_colors_peer)])
            tip = f"{lbl} — {grp}: {_fmt_val(v)}"
            parts.append(
                f'<g><title>{html.escape(tip)}</title>'
                f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_w:.1f}" height="{max(0, bh):.1f}" '
                f'fill="{fill}" rx="1"/></g>'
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
    *,
    x_labels: Optional[list[str]] = None,
    series: Optional[list[dict]] = None,
    y_label: str = "",
    width: int = 720,
    height: int = 340,
    x: Optional[list[str]] = None,  # back-compat alias for x_labels
) -> str:
    """Line chart for time-series data.

    ``series`` is ``[{label, values, highlight}]``. ``highlight=True`` gets
    GOLD; non-highlighted series get NAVY at 60% stroke opacity (legend
    swatch matches). Each data point is a small circle with a native SVG
    ``<title>`` tooltip ("Year: $X").

    Accepts both ``x_labels=`` (current spec) and ``x=`` (legacy callsite).
    """
    xs = x_labels if x_labels is not None else (x or [])
    sers = series or []
    if not xs or not sers:
        return render_svg_bar_chart(labels=[], values=[], y_label=y_label, width=width)

    n = len(xs)
    # Bottom margin scales with whether labels need rotation.
    rotate_x = n > 6 or any(len(str(lbl)) > 5 for lbl in xs)
    margin_l, margin_r, margin_t, margin_b = 70, 28, 30, (84 if rotate_x else 60)
    plot_w = width - margin_l - margin_r
    plot_h = height - margin_t - margin_b

    # Flatten all numeric values to find range.
    flat: list[float] = []
    for s in sers:
        for v in (s.get("values") or []):
            if v is None:
                continue
            try:
                flat.append(float(v))
            except (TypeError, ValueError):
                continue
    if not flat:
        return render_svg_bar_chart(labels=[], values=[], y_label=y_label, width=width)

    max_val = max(flat)
    min_val = min(flat)
    if max_val == min_val:
        # Avoid a degenerate flat axis — pad symmetrically.
        pad = abs(max_val) * 0.10 if max_val else 1.0
        max_val_pad = max_val + pad
        min_val_pad = min_val - pad
    else:
        rng = max_val - min_val
        max_val_pad = max_val + rng * 0.08
        # For salary data (positive), keep axis floor at 0 unless data goes
        # below; for negative-tolerant data clamp under-pad to actual min.
        if min_val >= 0:
            min_val_pad = max(0.0, min_val - rng * 0.05)
        else:
            min_val_pad = min_val - rng * 0.08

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

    # Y ticks: 5-7 nice values
    y_ticks = _nice_ticks(min_val_pad, max_val_pad, target=6)
    for tv in y_ticks:
        ty = _ypos(tv)
        if ty < margin_t - 0.5 or ty > margin_t + plot_h + 0.5:
            continue
        parts.append(
            f'<text x="{margin_l-6}" y="{ty+3:.1f}" text-anchor="end" fill="{MUTED}" '
            f'font-size="10">{_fmt_val(tv)}</text>'
        )
        if abs(ty - (margin_t + plot_h)) > 0.5:
            parts.append(
                f'<line x1="{margin_l}" y1="{ty:.1f}" x2="{margin_l+plot_w}" y2="{ty:.1f}" '
                f'stroke="#ede5db" stroke-width="1" stroke-dasharray="2,3"/>'
            )

    # X labels
    for i, xlbl in enumerate(xs):
        xp = _xpos(i)
        s = html.escape(str(xlbl))
        if rotate_x:
            parts.append(
                f'<text x="{xp:.1f}" y="{margin_t+plot_h+14}" text-anchor="end" fill="{SLATE}" '
                f'font-size="10" transform="rotate(-35 {xp:.1f} {margin_t+plot_h+14})">{s}</text>'
            )
        else:
            parts.append(
                f'<text x="{xp:.1f}" y="{margin_t+plot_h+14}" text-anchor="middle" fill="{SLATE}" '
                f'font-size="10">{s}</text>'
            )

    # Series — one polyline per series; peer (non-highlight) at 60% opacity.
    for s in sers:
        vals = s.get("values") or []
        is_focus = bool(s.get("highlight"))
        color = GOLD if is_focus else NAVY
        opacity = "1.0" if is_focus else "0.6"
        stroke_w = 2.4 if is_focus else 1.6
        pts: list[tuple[int, float, float, float]] = []
        for i, v in enumerate(vals):
            if v is None:
                continue
            try:
                fv = float(v)
            except (TypeError, ValueError):
                continue
            pts.append((i, fv, _xpos(i), _ypos(fv)))
        if pts:
            poly_pts = " ".join(f"{cx:.1f},{cy:.1f}" for _, _, cx, cy in pts)
            parts.append(
                f'<polyline points="{poly_pts}" '
                f'fill="none" stroke="{color}" stroke-width="{stroke_w}" '
                f'stroke-opacity="{opacity}" stroke-linejoin="round" stroke-linecap="round"/>'
            )
        # Dot markers with hover tooltip
        r = 3.5 if is_focus else 2.5
        for i, v, cx, cy in pts:
            xlbl = xs[i] if i < len(xs) else ""
            tip = f"{html.escape(str(s.get('label') or ''))} — {html.escape(str(xlbl))}: {_fmt_val(v)}"
            parts.append(
                f'<g><title>{tip}</title>'
                f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r}" fill="{color}" '
                f'fill-opacity="{opacity}"/></g>'
            )

    # Legend below the chart, centered
    leg_y = margin_t + plot_h + (52 if rotate_x else 32)
    # Pre-compute legend widths to center
    swatch_w = 18
    gap = 8
    item_pad = 18
    item_widths: list[float] = []
    for s in sers:
        lbl = str(s.get("label") or "")
        item_widths.append(swatch_w + gap + 6.4 * len(lbl) + item_pad)
    total_w = sum(item_widths) - item_pad if item_widths else 0
    leg_x = margin_l + max(0.0, (plot_w - total_w) / 2)
    cursor = leg_x
    for s, iw in zip(sers, item_widths):
        is_focus = bool(s.get("highlight"))
        color = GOLD if is_focus else NAVY
        opacity = "1.0" if is_focus else "0.6"
        parts.append(
            f'<line x1="{cursor:.1f}" y1="{leg_y}" x2="{cursor+swatch_w:.1f}" y2="{leg_y}" '
            f'stroke="{color}" stroke-width="2.4" stroke-opacity="{opacity}"/>'
        )
        parts.append(
            f'<text x="{cursor+swatch_w+gap:.1f}" y="{leg_y+3}" fill="{SLATE}" font-size="10">'
            f'{html.escape(str(s.get("label") or ""))}</text>'
        )
        cursor += iw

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
    f".comp-memo .gold-rule{{height:2px;background:{NAVY};width:48px;margin:0 0 14px 0;}}"
    f".comp-memo h1{{font-size:30px;color:{NAVY};margin:0 0 8px;letter-spacing:-0.005em;font-weight:700;line-height:1.15;}}"
    f".comp-memo .subtitle{{font-size:13px;color:{MUTED};margin-bottom:24px;font-style:italic;}}"
    f".comp-memo .view-badge{{display:inline-block;padding:3px 10px;background:{NAVY};color:#fff;border-radius:2px;"
    "font-size:9px;font-weight:700;letter-spacing:1.4px;text-transform:uppercase;font-family:'Helvetica Neue','Inter',sans-serif;"
    "margin-left:auto;}"
    f".comp-memo .view-badge.union{{background:{SLATE};color:#fff;}}"
    f".comp-memo .headline-pull{{margin:24px 0 28px;padding:18px 0;border-top:1px solid {HAIRLINE};border-bottom:1px solid {HAIRLINE};text-align:center;}}"
    f".comp-memo .headline-num{{font-size:56px;color:{NAVY};font-weight:700;line-height:1;letter-spacing:-0.01em;}}"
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
    f".comp-memo .audit-num{{border-bottom:1px dotted {MUTED};cursor:help;}}"
    f".comp-memo .audit-num:hover{{background:{STRIPE};}}"
    f".comp-memo .coverage-note{{background:{STRIPE};border-left:3px solid {MUTED};padding:10px 14px;margin:0 0 22px;"
    f"font-size:12px;color:{SLATE};font-style:italic;}}"
    f".comp-memo .scope-footer{{margin-top:32px;padding:14px 16px;background:{STRIPE};border:1px solid {HAIRLINE};"
    f"border-radius:2px;font-size:11px;color:{MUTED};line-height:1.5;font-family:'Helvetica Neue','Inter',sans-serif;}}"
    f".comp-memo .footnotes{{font-size:11px;color:{MUTED};border-top:1px solid {HAIRLINE};padding-top:12px;margin-top:18px;"
    "font-family:'Helvetica Neue','Inter',sans-serif;}"
    ".comp-memo .footnotes ol{margin:0;padding-left:18px;}"
    f".comp-memo .footnotes a{{color:{NAVY};word-break:break-all;}}"
    f".comp-memo .memo-id{{margin-top:14px;font-size:10px;color:{MUTED};text-align:right;letter-spacing:1.4px;text-transform:uppercase;font-family:'Helvetica Neue','Inter',sans-serif;}}"
    f".comp-memo .insufficient{{padding:14px;background:{STRIPE};border:1px solid {HAIRLINE};border-radius:2px;"
    f"color:{SLATE};font-size:13px;margin-bottom:18px;}}"
    f".comp-memo .exec-summary{{margin:0 0 22px;padding:16px 18px;background:#fff;border:1px solid {HAIRLINE};border-left:3px solid {NAVY};border-radius:2px;}}"
    f".comp-memo .exec-summary h3{{margin:0 0 8px;font-size:11px;text-transform:uppercase;letter-spacing:1.4px;color:{NAVY};font-family:'Helvetica Neue','Inter',sans-serif;font-weight:700;}}"
    ".comp-memo .exec-summary ul{margin:8px 0 6px;padding-left:18px;}"
    ".comp-memo .exec-summary li{margin-bottom:6px;font-size:13.5px;}"
    f".comp-memo .exec-summary .closer{{margin:8px 0 0;font-size:13.5px;color:{INK};font-style:italic;}}"
    # --- Multi-analysis (scorecard + deep dive) additions ---
    f".comp-memo .scorecard{{margin:0 0 22px;}}"
    f".comp-memo .scorecard h2{{font-size:18px;color:{NAVY};margin:0 0 10px;font-weight:700;border-bottom:1px solid {HAIRLINE};padding-bottom:5px;}}"
    f".comp-memo .scorecard table{{margin:0 0 6px;}}"
    f".comp-memo .scorecard td.status{{font-weight:600;}}"
    f".comp-memo .scorecard td.status.below{{color:{NEGATIVE};}}"
    f".comp-memo .scorecard td.status.at{{color:{SLATE};}}"
    f".comp-memo .scorecard td.status.above{{color:{POSITIVE};}}"
    f".comp-memo .deep-dive{{margin:0 0 28px;}}"
    f".comp-memo .deep-dive .key-takeaway{{margin:6px 0 14px;padding:10px 14px;background:#fff;border-left:3px solid {NAVY};font-size:14px;font-weight:600;color:{INK};}}"
    f".comp-memo .deep-dive h2.dd-title{{font-size:18px;color:{NAVY};margin:0 0 4px;font-weight:700;border-bottom:1px solid {HAIRLINE};padding-bottom:5px;}}"
    f".comp-memo .deep-dive .dd-subtitle{{font-size:12px;color:{MUTED};font-style:italic;margin:0 0 10px;}}"
    f".comp-memo .methodology{{margin-top:10px;padding:10px 12px;background:{STRIPE};border:1px solid {HAIRLINE};border-radius:2px;font-size:10.5px;color:{MUTED};line-height:1.5;font-family:'Helvetica Neue','Inter',sans-serif;}}"
    f".comp-memo .methodology strong{{color:{SLATE};text-transform:uppercase;letter-spacing:1.2px;font-size:9.5px;}}"
    f".comp-memo .page-break{{height:0;border-top:1px dashed {HAIRLINE};margin:32px 0 24px;}}"
    "@media print{.comp-memo .page-break{page-break-after:always;break-after:page;border-top:0;height:0;margin:0;}"
    ".comp-memo .deep-dive{page-break-inside:avoid;break-inside:avoid;}"
    ".comp-memo .scorecard{page-break-after:always;break-after:page;}}"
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
_PERCENT_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?\s*%)")


def _wrap_audit_nums(
    html_fragment: str,
    *,
    district: str = "",
    year: str = "",
    audit: Optional[dict[str, str]] = None,
) -> str:
    """Wrap $X,XXX (and X.X% if in audit dict) matches in a span.audit-num.

    Operates on already-escaped HTML. When ``audit`` is provided, each
    matched token is looked up *verbatim* (e.g. ``"$74,005"``); a hit
    becomes the tooltip ("Cherry Creek SD, exp=5, lane=MA, year=2024-2025").
    Misses fall back to the legacy "Source: <district> <year>" hint.
    """
    if not html_fragment:
        return html_fragment
    src = html.escape(f"{district} {year}".strip()) if (district or year) else ""
    fallback_title = f"Source: {src or 'see footnotes'}"

    def _sub(match: re.Match) -> str:
        token = match.group(1)
        # Audit dict lookups use the unescaped token; the regex never matches
        # HTML entities so token == raw user-visible string.
        title = None
        if audit:
            title = audit.get(token)
            if title is None:
                # Try whitespace-collapsed key (e.g. "$ 74,005" → "$74,005")
                compact = re.sub(r"\s+", "", token)
                title = audit.get(compact)
        if title is None:
            title = fallback_title
        return (
            f'<span class="audit-num" data-source="{src}" '
            f'title="{html.escape(title)}">{token}</span>'
        )

    out = _DOLLAR_RE.sub(_sub, html_fragment)

    # Wrap percentages only when the audit dict has a hit — we don't want
    # a sea of dotted underlines on every "10%" in narrative text otherwise.
    if audit:
        def _pct_sub(match: re.Match) -> str:
            token = match.group(1)
            title = audit.get(token) or audit.get(re.sub(r"\s+", "", token))
            if not title:
                return token
            return (
                f'<span class="audit-num" data-source="{src}" '
                f'title="{html.escape(title)}">{token}</span>'
            )
        out = _PERCENT_RE.sub(_pct_sub, out)

    return out


# ---------------------------------------------------------------------------
# Audience-specific narrative voice
# ---------------------------------------------------------------------------

# Keyword swaps that nudge tone toward the target audience without changing
# the underlying numbers. Applied with word-boundary matching (case-aware:
# preserves capitalization when source is capitalized).
_HR_VOICE_SWAPS = (
    ("teachers fall behind", "the district trails on talent retention"),
    ("members fall behind", "the district trails on talent retention"),
    ("falling behind", "losing market position"),
    ("members deserve", "the district must offer"),
    ("bargaining ask", "compensation proposal"),
    ("bargaining team", "compensation team"),
    ("worth fighting for", "worth defending in budget"),
    ("union", "compensation"),
)
_UNION_VOICE_SWAPS = (
    ("market position", "member value"),
    ("market competitiveness", "member value"),
    ("competitive analysis", "member compensation review"),
    ("talent acquisition", "recruiting and retention"),
    ("talent retention", "member retention"),
    ("recruiting liability", "respect gap"),
    ("fiscal responsibility", "budget priorities"),
    ("compensation team", "bargaining team"),
    ("compensation proposal", "bargaining ask"),
    ("budget defense", "bargaining proposals"),
    ("losing market position", "falling behind"),
)

_HR_INTRO = "Market Position Briefing. "
_HR_OUTRO = " These findings inform budget defense and pay-structure proposals."
_UNION_INTRO = "Member Compensation Briefing. "
_UNION_OUTRO = (
    " These findings should anchor bargaining proposals and member-facing communications."
)


def _apply_voice(narrative: str, view: str) -> str:
    """Lightly translate narrative tone for the target audience.

    Pure keyword swap + framing wrapper; never invents numbers or claims.
    Idempotent on already-voiced text (the wrappers are detected and not
    re-applied). Returns the input unchanged for unknown views.
    """
    if not narrative:
        return narrative
    view = (view or "district").lower()
    swaps = _HR_VOICE_SWAPS if view == "district" else (_UNION_VOICE_SWAPS if view == "union" else ())
    out = narrative
    for needle, repl in swaps:
        # Case-insensitive substring swap; cheaper than per-word boundaries
        # for these multi-word phrases and good enough — these aren't
        # ambiguous fragments.
        pat = re.compile(re.escape(needle), re.IGNORECASE)
        out = pat.sub(repl, out)
    intro = _HR_INTRO if view == "district" else _UNION_INTRO
    outro = _HR_OUTRO if view == "district" else _UNION_OUTRO
    if intro.strip() not in out:
        out = intro + out.lstrip()
    if outro.strip() not in out:
        out = out.rstrip() + outro
    return out


# ---------------------------------------------------------------------------
# Headline-metric + scorecard derivation
# ---------------------------------------------------------------------------

def _derive_headline_metric(payload: dict) -> str:
    """One-sentence Key Takeaway.

    Preference order: explicit `headline_metric` > first sentence of
    `summary` > first sentence of view-neutral narrative > headline number
    + unit > "—".
    """
    if not isinstance(payload, dict):
        return "—"
    explicit = payload.get("headline_metric")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    summary = payload.get("summary")
    if isinstance(summary, str) and summary.strip():
        return _first_sentence(summary)
    nar = payload.get("narrative_district") or payload.get("narrative_union") or ""
    if isinstance(nar, str) and nar.strip():
        return _first_sentence(nar)
    hn = payload.get("headline_number")
    hu = payload.get("headline_unit") or ""
    if hn is not None:
        if isinstance(hn, (int, float)) and abs(hn) >= 1000:
            return f"${hn:,.0f} ({hu})".strip(" ()")
        return f"{hn} {hu}".strip()
    return "—"


def _first_sentence(s: str) -> str:
    """Return the first sentence of `s`, capped at ~180 chars."""
    s = (s or "").strip()
    if not s:
        return ""
    m = re.search(r"[.!?](\s|$)", s)
    sent = s[: m.start() + 1] if m else s
    if len(sent) > 180:
        sent = sent[:177].rstrip() + "…"
    return sent


def _derive_status(payload: dict) -> tuple[str, str]:
    """Return (label, css_class) for the scorecard Status cell.

    css_class is one of: 'below', 'at', 'above', '' (unknown). Inferred
    from explicit `status`, then headline_metric / summary keywords, then
    headline_number sign for delta-style metrics.
    """
    if not isinstance(payload, dict):
        return "—", ""
    # Explicit override wins
    explicit = payload.get("status")
    if isinstance(explicit, str) and explicit.strip():
        low = explicit.lower()
        if "below" in low:
            return explicit, "below"
        if "above" in low:
            return explicit, "above"
        if low.startswith("at") or "median" in low and "below" not in low and "above" not in low:
            return explicit, "at"
        return explicit, ""
    # Keyword sniff on the metric/summary
    blob = " ".join(
        str(payload.get(k) or "")
        for k in ("headline_metric", "summary", "narrative_district", "narrative_union")
    ).lower()
    if "below peer" in blob or "trails peer" in blob or "lags peer" in blob or "below median" in blob:
        return "Below peer median", "below"
    if "above peer" in blob or "leads peer" in blob or "above median" in blob:
        return "Above peer median", "above"
    if "at peer median" in blob or "at the median" in blob or "matches peer" in blob:
        return "At peer median", "at"
    # Fallback on headline_number sign for $-gap-style metrics
    hn = payload.get("headline_number")
    hu = (payload.get("headline_unit") or "").lower()
    if isinstance(hn, (int, float)) and ("gap" in hu or "delta" in hu or "vs" in hu or "diff" in hu):
        if hn < -100:
            return "Below peer median", "below"
        if hn > 100:
            return "Above peer median", "above"
        return "At peer median", "at"
    return "—", ""


# ---------------------------------------------------------------------------
# Memo renderer
# ---------------------------------------------------------------------------

def render_memo(
    payload, *, view: str = "district",
    exec_summary_md: Optional[str] = None,
    district: Optional[str] = None,
) -> str:
    """Render an analysis payload (or list of payloads) to standalone HTML.

    Single payload → 1-section memo with a 1-row scorecard. List or
    ``{"multi": True, "analyses": [...]}`` → multi-page memo: Page 1 is
    the Competitiveness Scorecard + audience-tuned Executive Summary,
    Page 2+ is per-analysis deep dives.

    Optional ``exec_summary_md`` is markdown produced by comp_summary_llm.
    ``district`` is the focal district name for audit-trail data attributes.
    """
    # ---- Normalize to a list of payloads ----
    if isinstance(payload, dict) and payload.get("multi") and isinstance(payload.get("analyses"), list):
        payloads: list[dict] = list(payload["analyses"])
    elif isinstance(payload, list):
        payloads = list(payload)
    else:
        payloads = [payload] if isinstance(payload, dict) else []

    view = (view or "district").lower()
    if view not in ("district", "union"):
        view = "district"

    # Hide HR-only analyses from union view entirely.
    if view == "union":
        payloads = [p for p in payloads if not (isinstance(p, dict) and p.get("hr_only"))]

    # If after filtering nothing is left, fall through to a stub so callers
    # don't 500.
    if not payloads:
        payloads = [{"title": "No analyses available", "data_sufficient": False,
                     "insufficient_reason": "No analyses match the current view."}]

    return _render_memo_multi(
        payloads,
        view=view,
        exec_summary_md=exec_summary_md,
        district=district,
    )


def _format_headline(headline_num, headline_unit: str) -> str:
    """Format the big pull-quote headline number — preserves legacy logic."""
    if isinstance(headline_num, float):
        if abs(headline_num) >= 1000:
            return f"${headline_num:,.0f}"
        hu_low = headline_unit.lower()
        if (
            "%" in headline_unit
            or "percentile" in hu_low
            or "CAGR" in headline_unit
            or "growth" in hu_low
            or "× " in headline_unit
            or "ratio" in hu_low
        ):
            return (
                f"{headline_num:.2f}"
                if "ratio" in hu_low or "× " in headline_unit
                else f"{headline_num:.1f}"
            )
        return f"{headline_num:,.1f}"
    if isinstance(headline_num, int):
        if "$" in headline_unit:
            return f"${headline_num:,}"
        return f"{headline_num:,}"
    return str(headline_num) if headline_num is not None else "—"


def _render_chart(payload: dict) -> str:
    """Route a payload's chart spec to the appropriate SVG renderer."""
    chart = payload.get("chart") or {}
    chart_type = (chart.get("type") or "bar").lower()
    if chart_type == "grouped_bar":
        return render_svg_grouped_bar(
            labels=chart.get("labels") or [],
            groups=chart.get("groups") or [],
            values=chart.get("values") or [],
            highlight_index=chart.get("highlight_index"),
            y_label=chart.get("y_label") or "",
        )
    if chart_type in ("line", "time_series"):
        return render_svg_line_chart(
            x_labels=chart.get("x_labels") or chart.get("x") or chart.get("labels") or [],
            series=chart.get("series") or [],
            y_label=chart.get("y_label") or "",
        )
    return render_svg_bar_chart(
        labels=chart.get("labels") or [],
        values=chart.get("values") or [],
        highlight_index=chart.get("highlight_index"),
        y_label=chart.get("y_label") or "",
    )


def _render_coverage_note(payload: dict) -> str:
    coverage = payload.get("coverage") or {}
    total_peers = int(coverage.get("total_peers") or 0)
    with_data = int(coverage.get("with_data") or 0)
    if total_peers <= 0:
        return ""
    ratio = with_data / total_peers if total_peers else 1.0
    if ratio >= 0.7:
        return ""
    missing = total_peers - with_data
    return (
        f'<div class="coverage-note">Coverage note: {missing} of {total_peers} peers '
        f"don't publish the data needed for this analysis; analysis covers "
        f"{with_data} of {total_peers}.</div>"
    )


def _render_methodology(payload: dict) -> str:
    """Small-print Methodology footer for a deep-dive section."""
    desc = payload.get("description") or payload.get("methodology") or ""
    audit = payload.get("audit") if isinstance(payload.get("audit"), dict) else None
    bits: list[str] = []
    if isinstance(desc, str) and desc.strip():
        bits.append(html.escape(desc.strip()))
    if audit:
        # Audit dict already documents how each cell was computed; just
        # surface the count so reviewers know it's there.
        bits.append(f"{len(audit)} audit-trail cells; hover dollar amounts to see (district, exp, lane, year).")
    if not bits:
        return ""
    return (
        '<div class="methodology"><strong>Methodology.</strong> '
        + " ".join(bits)
        + "</div>"
    )


def _render_deep_dive_section(
    payload: dict, *, view: str, district: Optional[str], index: int,
) -> str:
    """Render one analysis as a Page-2+ deep-dive section (no memo header).

    Page-break hint is applied via CSS .deep-dive { page-break-inside:avoid }.
    The first deep-dive doesn't need a leading page break (the scorecard
    pushes itself).
    """
    title = html.escape(payload.get("title") or "")
    subtitle = html.escape(payload.get("subtitle") or "")
    headline_num = payload.get("headline_number")
    headline_unit = payload.get("headline_unit") or ""
    headline_str = _format_headline(headline_num, headline_unit)

    audit = payload.get("audit") if isinstance(payload.get("audit"), dict) else None

    narrative = payload.get(
        "narrative_district" if view == "district" else "narrative_union"
    ) or ""
    narrative_voiced = _apply_voice(narrative, view) if narrative else ""
    narrative_html = _wrap_audit_nums(
        html.escape(narrative_voiced).replace("\n", "<br>"),
        district=district or "",
        audit=audit,
    )

    svg = _render_chart(payload)

    table = payload.get("table") or []
    table_html = _render_table(table, district=district or "", audit=audit)

    footnotes = payload.get("footnotes") or []
    fn_html = _render_footnotes(footnotes)

    insufficient_banner = ""
    if not payload.get("data_sufficient", True):
        reason = html.escape(payload.get("insufficient_reason") or "Insufficient data.")
        insufficient_banner = (
            f'<div class="insufficient"><strong>Insufficient data:</strong> {reason}</div>'
        )

    coverage_html = _render_coverage_note(payload)
    methodology_html = _render_methodology(payload)
    key_takeaway = html.escape(_derive_headline_metric(payload))

    page_break = '<div class="page-break"></div>' if index > 0 else ""

    headline_pull = ""
    if headline_num is not None:
        headline_pull = (
            f'<div class="headline-pull">'
            f'<div class="headline-num">{headline_str}</div>'
            f'<div class="headline-unit">{html.escape(headline_unit)}</div>'
            f'</div>'
        )

    return (
        f'{page_break}'
        f'<section class="deep-dive">'
        f'<h2 class="dd-title">{title}</h2>'
        f'<div class="dd-subtitle">{subtitle}</div>'
        f'<div class="key-takeaway">Key Takeaway. {key_takeaway}</div>'
        f'{coverage_html}'
        f'{insufficient_banner}'
        f'{headline_pull}'
        f'<p class="narrative">{narrative_html}</p>'
        f'<div class="chart-wrap">{svg}</div>'
        f'{table_html}'
        f'{methodology_html}'
        f'{fn_html}'
        f'</section>'
    )


def _render_scorecard(
    payloads: list[dict], *, view: str, district: str,
) -> str:
    """Page-1 Competitiveness Scorecard table (one row per analysis)."""
    rows_html: list[str] = []
    for p in payloads:
        analysis_title = html.escape(str(p.get("title") or "Analysis"))
        key_metric = html.escape(_derive_headline_metric(p))
        status_label, status_cls = _derive_status(p)
        status_html = (
            f'<td class="status {status_cls}">{html.escape(status_label)}</td>'
            if status_cls else
            f'<td class="status">{html.escape(status_label)}</td>'
        )
        rows_html.append(
            f'<tr><td>{analysis_title}</td><td>{key_metric}</td>{status_html}</tr>'
        )

    label = "Competitiveness Scorecard"
    if view == "union":
        label = "Member Compensation Scorecard"
    return (
        '<section class="scorecard">'
        f'<h2>{label}</h2>'
        '<table>'
        '<thead><tr>'
        '<th>Analysis</th><th>Key Metric</th><th>Status</th>'
        '</tr></thead>'
        f'<tbody>{"".join(rows_html)}</tbody>'
        '</table>'
        '</section>'
    )


def _compose_exec_summary_from_metrics(payloads: list[dict], view: str) -> str:
    """Fallback exec summary when no LLM markdown was supplied.

    Returns an HTML block (matching the .exec-summary CSS) with one bullet
    per analysis (its key takeaway) plus an audience-tuned closer.
    """
    if not payloads:
        return ""
    bullets: list[str] = []
    for p in payloads:
        title = str(p.get("title") or "Analysis")
        metric = _derive_headline_metric(p)
        bullets.append(f"<strong>{html.escape(title)}.</strong> {html.escape(metric)}")
    items = "".join(f"<li>{b}</li>" for b in bullets)
    intro = _HR_INTRO.strip() if view == "district" else _UNION_INTRO.strip()
    outro = _HR_OUTRO.strip() if view == "district" else _UNION_OUTRO.strip()
    return (
        '<div class="exec-summary">'
        f'<h3>Executive Summary</h3>'
        f'<p style="margin:0 0 8px;font-size:13.5px;"><strong>{html.escape(intro)}</strong></p>'
        f'<ul>{items}</ul>'
        f'<p class="closer">{html.escape(outro)}</p>'
        '</div>'
    )


def _wrap_exec_summary_with_voice(html_block: str, view: str) -> str:
    """Prepend audience intro / append outro to an LLM-rendered exec summary.

    The LLM block is already a ``<div class="exec-summary">…</div>``. We
    insert a leading <p><strong>Intro.</strong></p> right after the <h3>
    and a trailing <p class="closer"> before </div>. Idempotent if the
    intro/outro are already present (substring check).
    """
    if not html_block:
        return html_block
    intro = _HR_INTRO.strip() if view == "district" else _UNION_INTRO.strip()
    outro = _HR_OUTRO.strip() if view == "district" else _UNION_OUTRO.strip()

    out = html_block
    if intro not in out:
        # Insert after the </h3>
        out = out.replace(
            "</h3>",
            f"</h3><p style=\"margin:0 0 8px;font-size:13.5px;\"><strong>{html.escape(intro)}</strong></p>",
            1,
        )
    if outro not in out:
        # Insert before the closing </div> of .exec-summary
        out = out.replace(
            "</div>",
            f'<p class="closer">{html.escape(outro)}</p></div>',
            1,
        )
    return out


def _render_memo_multi(
    payloads: list[dict], *, view: str,
    exec_summary_md: Optional[str], district: Optional[str],
) -> str:
    """Build the full multi-page memo: header → scorecard + summary → deep dives."""
    today = _dt.date.today().strftime("%B %d, %Y")
    focal = district or "—"
    head_role = "HR / Compensation Team" if view == "district" else "Union Researcher / Bargaining Team"
    prepared_for = union_for(focal) if view == "union" else focal

    # The memo "Re" line summarizes the batch — first analysis title (or
    # generic if multi).
    if len(payloads) == 1:
        re_line = payloads[0].get("title") or "Comp Analysis"
        memo_title = payloads[0].get("title") or "Comp Analysis"
        memo_subtitle = payloads[0].get("subtitle") or ""
    else:
        re_line = f"Compensation Memo ({len(payloads)} analyses)"
        memo_title = (
            "Member Compensation Memo" if view == "union" else "Competitiveness Memo"
        )
        memo_subtitle = f"{focal} — {len(payloads)} analyses"

    memo_head = (
        '<div class="memo-head">'
        f'<span class="lbl">To</span><span class="val">{html.escape(head_role)}</span>'
        '<span class="lbl">From</span><span class="val">OneBoard Comp Lab</span>'
        f'<span class="lbl">Re</span><span class="val">{html.escape(re_line)} — {html.escape(focal)}</span>'
        f'<span class="lbl">Date</span><span class="val">{today}</span>'
        f'<span class="lbl">Prepared for</span><span class="val">{html.escape(prepared_for)}</span>'
        '</div>'
    )

    # Honest-memo positioning: a single methodology note (not a banner) telling
    # the reader these are observed gaps, mostly correlational. Rendered once
    # per memo regardless of how many analyses are stacked. See the wireframe
    # at data/specialist_signal_wireframe.html for the canonical voice.
    memo_disclaimer = (
        '<p class="memo-disclaimer" style="font-size:11px;font-style:italic;'
        f'color:{MUTED};margin:12px 0;">'
        'This memo presents observed compensation gaps and recruiting signals. '
        'We make causal claims only where the data supports them — most '
        'findings here are correlational. Use as evidence for further '
        'investigation, not as conclusions.'
        '</p>'
    )

    badge_class = "" if view == "district" else "union"
    badge_text = "HR / Comp" if view == "district" else "Union / Member"

    # Exec summary: prefer LLM markdown, else compose from metrics. Either
    # way, wrap with audience-specific intro/outro.
    if exec_summary_md:
        exec_html = _wrap_exec_summary_with_voice(_render_exec_summary(exec_summary_md), view)
    else:
        exec_html = _compose_exec_summary_from_metrics(payloads, view)

    scorecard_html = _render_scorecard(payloads, view=view, district=focal)

    # Deep dives — one per analysis. The page-break div between scorecard
    # and first deep-dive comes from index==0 logic in section renderer:
    # we force a leading break before the first deep-dive too, since the
    # scorecard page is its own concept.
    deep_dives_html: list[str] = []
    for i, p in enumerate(payloads):
        # Force a page break after the scorecard before the FIRST deep-dive
        # too. The CSS already does this via .scorecard{page-break-after}
        # in print, but we add a visible-on-screen separator with index>=0.
        section = _render_deep_dive_section(p, view=view, district=district, index=max(i, 1))
        if i == 0:
            # Replace the leading page-break div with one always shown
            # (so screens get a separator between scorecard and first dive).
            pass
        deep_dives_html.append(section)

    # Memo ID — deterministic short hash
    memo_id = hashlib.sha1(
        f"{focal}|{re_line}|{today}|{view}|{len(payloads)}".encode("utf-8")
    ).hexdigest()[:10].upper()

    return (
        f'<style>{_MEMO_CSS}</style>'
        f'<div class="comp-memo">'
        f'  {memo_head}'
        f'  {memo_disclaimer}'
        f'  <div class="gold-rule"></div>'
        f'  <div style="display:flex;align-items:flex-start;gap:12px;">'
        f'    <h1>{html.escape(memo_title)}</h1>'
        f'    <span class="view-badge {badge_class}">{badge_text}</span>'
        f'  </div>'
        f'  <div class="subtitle">{html.escape(memo_subtitle)}</div>'
        # ---- Page 1 ----
        f'  {scorecard_html}'
        f'  {exec_html}'
        # ---- Page 2+ (deep dives) ----
        f'  {"".join(deep_dives_html)}'
        f'  <div class="scope-footer">{html.escape(_SCOPE_FOOTER_TEXT)}</div>'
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


def _render_table(
    table: list[list],
    *,
    district: str = "",
    audit: Optional[dict[str, str]] = None,
) -> str:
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
            s = _wrap_audit_nums(s, district=district, audit=audit)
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
