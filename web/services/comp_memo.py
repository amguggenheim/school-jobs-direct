"""Comp Memo — render Comp Lab analysis dicts to self-contained HTML.

Server-side rendering only. CSP allows self/Google Fonts/Leaflet but NOT
Chart.js, so charts are rendered as inline SVG. The output HTML is meant
to be injected into the admin dashboard as innerHTML — it is fully
self-contained (inline styles, no external assets except Google Fonts
which the dashboard already loads).
"""
from __future__ import annotations

import html
from typing import Optional


# ---------------------------------------------------------------------------
# SVG bar-chart helper
# ---------------------------------------------------------------------------

def render_svg_bar_chart(
    *, labels: list[str], values: list[float],
    highlight_index: Optional[int] = None,
    y_label: str = "",
    width: int = 720, height: int = 320,
) -> str:
    """Render a simple horizontal-x, vertical bars SVG bar chart.

    Highlights `highlight_index` in OneBoard's accent navy. Other bars use a
    muted bronze. Bar values are labeled on top.
    """
    if not labels or not values or len(labels) != len(values):
        return (
            f'<svg width="{width}" height="60" viewBox="0 0 {width} 60" '
            f'xmlns="http://www.w3.org/2000/svg">'
            f'<text x="{width//2}" y="35" text-anchor="middle" '
            f'fill="#a89880" font-family="Inter, sans-serif" font-size="13">'
            f'No chart data available</text></svg>'
        )

    # Layout
    margin_l, margin_r, margin_t, margin_b = 70, 20, 30, 90
    plot_w = width - margin_l - margin_r
    plot_h = height - margin_t - margin_b
    n = len(values)
    bar_gap = 8
    bar_w = max(8, (plot_w - bar_gap * (n - 1)) / n)

    max_val = max(values) if any(v > 0 for v in values) else 1.0
    # Pad max so labels don't clip
    max_val_pad = max_val * 1.12 if max_val > 0 else 1.0

    def _y(v: float) -> float:
        return margin_t + plot_h - (v / max_val_pad) * plot_h if max_val_pad else margin_t + plot_h

    def _fmt_val(v: float) -> str:
        # If looks like a dollar amount (>= 1000), abbreviate
        if abs(v) >= 1000:
            return f"${v/1000:.0f}k"
        if abs(v) >= 100:
            return f"{v:.0f}"
        if abs(v) > 0 and abs(v) < 10:
            return f"{v:.2f}"
        return f"{v:.1f}"

    parts: list[str] = [
        f'<svg width="{width}" height="{height}" viewBox="0 0 {width} {height}" '
        f'xmlns="http://www.w3.org/2000/svg" font-family="Inter, sans-serif">',
    ]

    # Axes
    parts.append(
        f'<line x1="{margin_l}" y1="{margin_t}" x2="{margin_l}" y2="{margin_t+plot_h}" '
        f'stroke="#d6cbbf" stroke-width="1"/>'
    )
    parts.append(
        f'<line x1="{margin_l}" y1="{margin_t+plot_h}" x2="{margin_l+plot_w}" y2="{margin_t+plot_h}" '
        f'stroke="#d6cbbf" stroke-width="1"/>'
    )

    # Y-axis label
    if y_label:
        parts.append(
            f'<text x="14" y="{margin_t + plot_h/2}" '
            f'transform="rotate(-90 14 {margin_t + plot_h/2})" '
            f'text-anchor="middle" fill="#6b5c4d" font-size="11" font-weight="600">'
            f'{html.escape(y_label)}</text>'
        )

    # Y-axis tick (max only — keep it minimal)
    parts.append(
        f'<text x="{margin_l-6}" y="{margin_t+5}" text-anchor="end" '
        f'fill="#a89880" font-size="10">{_fmt_val(max_val_pad)}</text>'
    )
    parts.append(
        f'<text x="{margin_l-6}" y="{margin_t+plot_h+4}" text-anchor="end" '
        f'fill="#a89880" font-size="10">0</text>'
    )

    # Bars
    for i, (lbl, val) in enumerate(zip(labels, values)):
        x = margin_l + i * (bar_w + bar_gap)
        y = _y(val)
        h = (margin_t + plot_h) - y
        is_focus = (highlight_index is not None and i == highlight_index)
        fill = "#3a5a78" if is_focus else "#c9b896"
        stroke = "#2d4760" if is_focus else "#a89880"
        parts.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_w:.1f}" height="{max(0,h):.1f}" '
            f'fill="{fill}" stroke="{stroke}" stroke-width="1" rx="2"/>'
        )
        # Value label on top
        parts.append(
            f'<text x="{x + bar_w/2:.1f}" y="{y - 6:.1f}" text-anchor="middle" '
            f'fill="#44403c" font-size="10" font-weight="600">{_fmt_val(val)}</text>'
        )
        # X-axis label (rotated for readability)
        label_short = lbl if len(lbl) <= 22 else lbl[:21] + "…"
        parts.append(
            f'<text x="{x + bar_w/2:.1f}" y="{margin_t + plot_h + 14:.1f}" '
            f'text-anchor="end" fill="#56493c" font-size="10" '
            f'transform="rotate(-35 {x + bar_w/2:.1f} {margin_t + plot_h + 14:.1f})">'
            f'{html.escape(label_short)}</text>'
        )

    parts.append('</svg>')
    return "".join(parts)


# ---------------------------------------------------------------------------
# Memo renderer
# ---------------------------------------------------------------------------

_MEMO_CSS = """
  .comp-memo { font-family: 'Inter', system-ui, sans-serif; color: #44403c;
               background: #fff; border: 1px solid #d6cbbf; border-radius: 10px;
               padding: 28px 32px; max-width: 820px; line-height: 1.55; }
  .comp-memo h1 { font-family: 'Playfair Display', Georgia, serif;
                  font-size: 22px; color: #3a5a78; margin: 0 0 6px;
                  letter-spacing: -0.01em; }
  .comp-memo .subtitle { font-size: 13px; color: #8c7a64; margin-bottom: 18px; }
  .comp-memo .headline { background: #faf8f5; border: 1px solid #ede5db;
                         border-radius: 8px; padding: 14px 16px; margin-bottom: 18px;
                         display: flex; align-items: baseline; gap: 12px; }
  .comp-memo .headline-num { font-family: 'Playfair Display', Georgia, serif;
                             font-size: 30px; color: #3a5a78; font-weight: 700; }
  .comp-memo .headline-unit { font-size: 12px; color: #6b5c4d;
                              text-transform: uppercase; letter-spacing: 0.5px; }
  .comp-memo .view-badge { display: inline-block; padding: 3px 10px;
                           background: #3a5a78; color: #fff; border-radius: 4px;
                           font-size: 10px; font-weight: 700;
                           letter-spacing: 0.6px; text-transform: uppercase;
                           margin-left: auto; }
  .comp-memo .view-badge.union { background: #b85c38; }
  .comp-memo p.narrative { font-size: 14px; margin-bottom: 18px; }
  .comp-memo .chart-wrap { background: #faf8f5; border: 1px solid #ede5db;
                           border-radius: 8px; padding: 12px; margin-bottom: 18px;
                           overflow-x: auto; }
  .comp-memo table { width: 100%; border-collapse: collapse; margin-bottom: 18px;
                     font-size: 12px; }
  .comp-memo th { background: #f5f0eb; border: 1px solid #d6cbbf;
                  padding: 6px 8px; text-align: left; font-weight: 600;
                  color: #56493c; }
  .comp-memo td { border: 1px solid #ede5db; padding: 6px 8px; }
  .comp-memo tr:nth-child(even) td { background: #faf8f5; }
  .comp-memo .footnotes { font-size: 11px; color: #8c7a64;
                          border-top: 1px solid #ede5db; padding-top: 10px; }
  .comp-memo .footnotes ol { margin: 0; padding-left: 18px; }
  .comp-memo .footnotes a { color: #3a5a78; word-break: break-all; }
  .comp-memo .insufficient { padding: 14px; background: #fff4e6;
                             border: 1px solid #f0c890; border-radius: 6px;
                             color: #8c5a1a; font-size: 13px; }
"""


def render_memo(payload: dict, *, view: str = "district") -> str:
    """Render an analysis payload to standalone HTML."""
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
        elif "%" in headline_unit or "percentile" in headline_unit.lower() or "CAGR" in headline_unit:
            headline_str = f"{headline_num:.1f}"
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
    narrative_html = html.escape(narrative).replace("\n", "<br>")

    chart = payload.get("chart") or {}
    svg = render_svg_bar_chart(
        labels=chart.get("labels") or [],
        values=chart.get("values") or [],
        highlight_index=chart.get("highlight_index"),
        y_label=chart.get("y_label") or "",
    )

    table = payload.get("table") or []
    table_html = _render_table(table)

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

    return (
        f'<style>{_MEMO_CSS}</style>'
        f'<div class="comp-memo">'
        f'  <div style="display:flex;align-items:center;gap:12px;">'
        f'    <h1>{title}</h1>'
        f'    <span class="view-badge {badge_class}">{badge_text} View</span>'
        f'  </div>'
        f'  <div class="subtitle">{subtitle}</div>'
        f'  {insufficient_banner}'
        f'  <div class="headline">'
        f'    <span class="headline-num">{headline_str}</span>'
        f'    <span class="headline-unit">{html.escape(headline_unit)}</span>'
        f'  </div>'
        f'  <p class="narrative">{narrative_html}</p>'
        f'  <div class="chart-wrap">{svg}</div>'
        f'  {table_html}'
        f'  {fn_html}'
        f'</div>'
    )


def _render_table(table: list[list]) -> str:
    if not table:
        return ""
    head = table[0]
    rows = table[1:]
    thead = "".join(f'<th>{html.escape(str(c))}</th>' for c in head)
    body_rows = []
    for row in rows:
        cells = "".join(f'<td>{html.escape(str(c))}</td>' for c in row)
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
        # Linkify URLs found inside the footnote
        if "http://" in s or "https://" in s:
            # Heuristic: if the footnote is "label: url", link the url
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
