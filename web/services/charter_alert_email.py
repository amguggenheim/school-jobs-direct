"""Branded HTML email for the non-PERA Denver charter ELA/ELD alert.

Pulls the OneBoard aesthetic — Playfair/Georgia display serif, navy
``#3a5a78`` accents, gold ``#c19a3a`` rule, cream ``#faf8f5`` body — into
an email-safe inline-CSS template. Distinct from the generic
``web/utils/email_html.py`` daily-subscriber template so we can iterate
on this without touching what existing subscribers receive.

Each district group renders as a "signal box" (gold left rule, cream
background, Charter/Georgia value styling) borrowed from
``data/specialist_signal_wireframe.html``.
"""
from __future__ import annotations

import os
from html import escape
from typing import Iterable

BASE_URL = os.environ.get("BASE_URL", "https://oneboardk12.com")


# Email clients strip <head><style>, so everything is inline.
_NAVY = "#3a5a78"
_NAVY_DARK = "#2d4760"
_CREAM = "#faf8f5"
_SAND = "#f5f0eb"
_WARM_900 = "#241f1c"
_WARM_700 = "#44403c"
_WARM_600 = "#56493c"
_WARM_400 = "#7d6b5a"
_WARM_300 = "#a8967e"
_DIVIDER = "#e0d8cc"
_BOX_CREAM = "#fffefb"
# Three warm-earth accents spread across the lightness range so each
# network is unmistakably distinct. All squarely in the clay → walnut
# family — no green, no gold, no cool tones.
_TERRACOTTA = "#c47352"     # bright clay / terracotta (lightest)
_CINNAMON = "#9c603a"       # cinnamon / amber-brown (mid)
_WALNUT = "#5e3a2a"         # deep walnut (darkest)

_DISTRICT_ACCENTS: dict[str, str] = {
    "DSST Public Schools":   _TERRACOTTA,
    "KIPP Colorado":         _CINNAMON,
    "Rocky Mountain Prep":   _WALNUT,
}
# Fallback when a district isn't in the table above
_DEFAULT_ACCENT = _CINNAMON

# Site fonts — match oneboardk12.com (Playfair Display for display,
# Newsreader for body, both with Georgia fallback for clients that
# strip Google Fonts).
_FONT_DISPLAY = "'Playfair Display', Georgia, serif"
_FONT_BODY = "'Newsreader', Georgia, serif"


def build_charter_alert_html(
    *,
    recipient_first_name: str,
    districts: Iterable[tuple[str, list[dict]]],
    unsub_link: str,
) -> str:
    """Render the pretty charter-alert email.

    Args:
        recipient_first_name: e.g. "Carla". Used in the greeting.
        districts: iterable of ``(district_name, jobs)`` pairs in the
            order they should appear. ``jobs`` is a list of dicts with
            keys ``title``, ``url``, ``location``, ``posted_date``.
        unsub_link: full URL to the unsubscribe endpoint for this
            recipient.

    Returns:
        Complete ``<!DOCTYPE html>`` document, email-client-safe.
    """
    districts = list(districts)
    total_jobs = sum(len(jobs) for _, jobs in districts)
    district_count = len(districts)

    sections_html = "\n".join(
        _render_district_section(name, jobs,
                                 accent=_DISTRICT_ACCENTS.get(name, _DEFAULT_ACCENT))
        for name, jobs in districts
        if jobs
    )

    if not sections_html:
        sections_html = (
            f'<p style="font-family:{_FONT_BODY};font-size:15px;'
            f'color:{_WARM_600};line-height:1.7;font-style:italic;'
            f'padding:24px 0;text-align:center;">'
            f"Nothing new across the three networks today &mdash; "
            f"we&rsquo;ll be back tomorrow morning.</p>"
        )

    greeting = (
        f"Hi {escape(recipient_first_name)} &mdash; here&rsquo;s today&rsquo;s "
        f"roundup of English / ELA / ELD / literacy / multilingual roles at "
        f"the three non-PERA Denver charter networks."
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>OneBoard &mdash; charter ELA/ELD signal</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Playfair+Display:wght@400;500;600;700&amp;family=Newsreader:ital,wght@0,300;0,400;0,500;0,600;1,400&amp;display=swap" rel="stylesheet">
</head>
<body style="margin:0;padding:0;background:{_SAND};font-family:{_FONT_BODY};color:{_WARM_900};">
<table width="100%" cellpadding="0" cellspacing="0" border="0" style="background:{_SAND};">
<tr><td align="center" style="padding:32px 12px;">

<table width="620" cellpadding="0" cellspacing="0" border="0"
       style="max-width:620px;width:100%;background:{_CREAM};
              border:1px solid {_DIVIDER};border-radius:4px;
              box-shadow:0 4px 12px rgba(36,31,28,0.07);">

  <!-- Masthead -->
  <tr><td style="padding:32px 36px 24px;border-bottom:1px solid {_DIVIDER};text-align:center;">
    <span style="font-family:{_FONT_DISPLAY};font-size:28px;
                 font-weight:700;letter-spacing:-0.01em;color:{_WARM_900};">One</span><span
          style="font-family:{_FONT_DISPLAY};font-size:28px;
                 font-weight:700;letter-spacing:-0.01em;color:{_NAVY};">Board</span>
  </td></tr>

  <!-- Subheader -->
  <tr><td style="padding:36px 36px 8px;text-align:center;">
    <div style="font-family:{_FONT_DISPLAY};font-size:24px;
                font-weight:600;color:{_WARM_900};letter-spacing:-0.01em;
                line-height:1.3;">
      Non-PERA Denver Charters &middot; ELA &middot; ELD
    </div>
    <div style="font-family:{_FONT_BODY};font-size:14px;color:{_WARM_600};
                margin-top:8px;font-style:italic;">
      {total_jobs} open posting{('' if total_jobs == 1 else 's')} across {district_count} network{('' if district_count == 1 else 's')}
    </div>
  </td></tr>

  <!-- Greeting -->
  <tr><td style="padding:14px 36px 24px;font-family:{_FONT_BODY};font-size:15px;
                 line-height:1.7;color:{_WARM_700};">
    {greeting}
  </td></tr>

  <!-- District sections -->
  <tr><td style="padding:0 36px 8px;">
    {sections_html}
  </td></tr>

  <!-- CTA -->
  <tr><td align="center" style="padding:24px 36px 36px;">
    <a href="{escape(BASE_URL, quote=True)}"
       style="display:inline-block;background:{_NAVY};color:#ffffff;
              padding:13px 30px;border-radius:3px;text-decoration:none;
              font-family:{_FONT_BODY};font-size:14px;font-weight:600;
              letter-spacing:0.04em;">
      View all jobs at OneBoard &rsaquo;
    </a>
  </td></tr>

  <!-- Footer -->
  <tr><td style="padding:22px 36px 26px;background:{_SAND};
                 border-top:1px solid {_DIVIDER};text-align:center;">
    <div style="font-family:{_FONT_BODY};font-size:11px;color:{_WARM_400};
                letter-spacing:0.05em;line-height:1.7;">
      <a href="{escape(unsub_link, quote=True)}"
         style="color:{_WARM_400};text-decoration:underline;">Unsubscribe</a>
      &nbsp;&middot;&nbsp;
      OneBoard K-12 &middot; Denver, CO
    </div>
    <div style="font-family:{_FONT_BODY};font-size:10px;color:{_WARM_300};
                margin-top:8px;font-style:italic;">
      Curated daily &middot; oneboardk12.com
    </div>
  </td></tr>

</table>

</td></tr></table>
</body></html>"""


def _render_district_section(name: str, jobs: list[dict], *, accent: str) -> str:
    """A signal-box-styled section for one district. ``accent`` colors
    both the left rule and the row-level posted-date eyebrows so each
    network is visually distinct without leaving the warm-earth family.
    """
    rows = "\n".join(
        _render_job_row(j, i, len(jobs), accent=accent) for i, j in enumerate(jobs)
    )
    return f"""
    <table width="100%" cellpadding="0" cellspacing="0" border="0"
           style="margin:0 0 18px;border-collapse:collapse;
                  background:{_BOX_CREAM};border:1px solid {_DIVIDER};
                  border-left:4px solid {accent};">
      <tr><td style="padding:16px 20px 8px;">
        <div style="font-family:{_FONT_DISPLAY};font-size:16px;
                    font-weight:700;color:{_WARM_900};letter-spacing:-0.01em;">
          {escape(name)}
        </div>
        <div style="font-family:{_FONT_BODY};font-size:11px;color:{_WARM_400};
                    margin-top:2px;letter-spacing:0.04em;">
          {len(jobs)} open posting{('' if len(jobs) == 1 else 's')}
        </div>
      </td></tr>
      <tr><td style="padding:0 20px 16px;">
        {rows}
      </td></tr>
    </table>
    """


def _render_job_row(job: dict, idx: int, total: int, *, accent: str) -> str:
    title = escape(job.get("title", "Untitled"))
    url = escape(job.get("url", "#"), quote=True)
    location = (job.get("location") or "").strip()
    posted = (job.get("posted_date") or "").strip()

    is_last = idx == total - 1
    border = "" if is_last else f"border-bottom:1px solid {_DIVIDER};"

    # Posted date goes ABOVE the title — eyebrow-style, district-accent
    # uppercase. Location stays under the title in italic warm-400.
    posted_eyebrow = ""
    if posted:
        posted_eyebrow = (
            f'<div style="font-family:{_FONT_BODY};font-size:10px;'
            f'color:{accent};letter-spacing:0.12em;text-transform:uppercase;'
            f'font-weight:600;margin-bottom:4px;">'
            f'{escape(posted)}</div>'
        )

    location_line = ""
    if location:
        location_line = (
            f'<div style="font-family:{_FONT_BODY};font-size:12px;'
            f'color:{_WARM_400};font-style:italic;margin-top:4px;">'
            f'{escape(location)}</div>'
        )

    return f"""
        <table width="100%" cellpadding="0" cellspacing="0" border="0"
               style="border-collapse:collapse;{border}">
          <tr><td style="padding:12px 0 12px;">
            {posted_eyebrow}
            <a href="{url}"
               style="font-family:{_FONT_DISPLAY};
                      font-size:15px;color:{_WARM_900};text-decoration:none;
                      font-weight:600;line-height:1.4;">
              {title}
            </a>
            {location_line}
          </td></tr>
        </table>
    """
