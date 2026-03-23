"""Branded HTML email builder — extracted from web/app.py."""
from __future__ import annotations

import os

BASE_URL = os.environ.get("BASE_URL", "https://oneboardk12.com")
_EMAIL_PHYSICAL_ADDRESS = os.environ.get("EMAIL_PHYSICAL_ADDRESS", "OneBoard, Denver, CO")


def _build_email_html(
    title: str,
    intro: str,
    jobs: list,
    unsub_link: str,
    *,
    max_rows: int = 50,
) -> str:
    """Return a branded HTML email string with an optional job table."""
    from html import escape

    # Job table rows
    if jobs:
        displayed = jobs[:max_rows]
        rows_html = ""
        for idx, job in enumerate(displayed):
            bg = "#f5f0eb" if idx % 2 else "#ffffff"
            url = escape(job.get("url", "#"), quote=True)
            job_title = escape(job.get("title", "Untitled"))
            district = escape(job.get("district", ""))
            rows_html += (
                f'<tr style="background:{bg};">'
                f'<td style="padding:10px 14px;border-bottom:1px solid #ede5db;">'
                f'<a href="{url}" style="color:#3a5a78;text-decoration:none;'
                f'font-family:Georgia,serif;">{job_title}</a></td>'
                f'<td style="padding:10px 14px;border-bottom:1px solid #ede5db;color:#6b5c4d;'
                f'font-family:Georgia,serif;">'
                f"{district}</td></tr>"
            )
        truncated_note = ""
        if len(jobs) > max_rows:
            truncated_note = (
                f'<p style="font-size:13px;color:#7d6b5a;margin:8px 0 0;">Showing {max_rows} of '
                f"{len(jobs)} matches.</p>"
            )
        table_html = (
            '<table width="100%" cellpadding="0" cellspacing="0" '
            'style="border-collapse:collapse;margin-top:10px;">'
            '<tr style="background:#f5f0eb;">'
            '<th style="padding:10px 14px;text-align:left;font-size:13px;'
            'color:#56493c;text-transform:uppercase;letter-spacing:0.5px;'
            'font-family:Georgia,serif;">Title</th>'
            '<th style="padding:10px 14px;text-align:left;font-size:13px;'
            'color:#56493c;text-transform:uppercase;letter-spacing:0.5px;'
            'font-family:Georgia,serif;">District</th>'
            f"</tr>{rows_html}</table>{truncated_note}"
        )
    else:
        table_html = (
            '<p style="color:#6b5c4d;font-size:15px;font-family:Georgia,serif;">'
            "No matching jobs right now &mdash; "
            "we'll email you as soon as something comes up.</p>"
        )

    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1.0">'
        "</head><body style=\"margin:0;padding:0;background:#faf8f5;"
        "font-family:Georgia,'Times New Roman',serif;\">"
        '<table width="100%" cellpadding="0" cellspacing="0" style="background:#faf8f5;">'
        "<tr><td align=\"center\" style=\"padding:20px 10px;\">"
        # Container
        '<table width="600" cellpadding="0" cellspacing="0" '
        'style="max-width:600px;width:100%;background:#ffffff;border-radius:8px;'
        'overflow:hidden;box-shadow:0 2px 8px rgba(0,0,0,0.06);'
        'border:1px solid #ede5db;">'
        # Header bar
        "<tr><td style=\"background:#3a5a78;padding:20px 24px;text-align:center;\">"
        f'<img src="{BASE_URL}/static/logo.png" alt="OneBoard" '
        'width="180" height="48" border="0" style="display:block;margin:0 auto;">'
        "</td></tr>"
        # Title + intro
        f"<tr><td style=\"padding:28px 24px 10px;\">"
        f'<h2 style="margin:0 0 10px;color:#3a5a78;font-size:20px;'
        f"font-family:Georgia,serif;\">{escape(title)}</h2>"
        f'<p style="margin:0 0 16px;color:#6b5c4d;font-size:15px;line-height:1.6;'
        f'font-family:Georgia,serif;">'
        f"{intro}</p></td></tr>"
        # Job table
        f'<tr><td style="padding:0 24px 20px;">{table_html}</td></tr>'
        # CTA button
        '<tr><td align="center" style="padding:10px 24px 28px;">'
        f'<a href="{BASE_URL}" style="display:inline-block;background:#3a5a78;color:#ffffff;'
        "padding:12px 28px;border-radius:6px;text-decoration:none;font-size:15px;"
        'font-family:Georgia,serif;font-weight:bold;">View all jobs &rarr;</a></td></tr>'
        # Footer
        '<tr><td style="padding:18px 24px;background:#f5f0eb;'
        'border-top:1px solid #d6cbbf;text-align:center;">'
        f'<span style="font-size:12px;color:#7d6b5a;font-family:Georgia,serif;">'
        f'<a href="{unsub_link}" style="color:#7d6b5a;text-decoration:underline;">Unsubscribe</a>'
        f" &middot; OneBoard</span>"
        f'<br><span style="font-size:9px;color:#f5f0eb;">{_EMAIL_PHYSICAL_ADDRESS}</span>'
        f"</td></tr>"
        "</table></td></tr></table></body></html>"
    )
