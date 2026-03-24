"""Branded HTML email builder — extracted from web/app.py."""
from __future__ import annotations

import os

BASE_URL = os.environ.get("BASE_URL", "https://oneboardk12.com")
_EMAIL_PHYSICAL_ADDRESS = os.environ.get("EMAIL_PHYSICAL_ADDRESS", "3333 Traverwood Dr, Ann Arbor, MI 48105")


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
            bg = "#f8f9fa" if idx % 2 else "#ffffff"
            url = escape(job.get("url", "#"), quote=True)
            job_title = escape(job.get("title", "Untitled"))
            district = escape(job.get("district", ""))
            rows_html += (
                f'<tr style="background:{bg};">'
                f'<td style="padding:10px 16px;border-bottom:1px solid #e9ecef;">'
                f'<a href="{url}" style="color:#3a5a78;text-decoration:none;'
                f'font-weight:500;">{job_title}</a></td>'
                f'<td style="padding:10px 16px;border-bottom:1px solid #e9ecef;color:#6c757d;">'
                f"{district}</td></tr>"
            )
        truncated_note = ""
        if len(jobs) > max_rows:
            truncated_note = (
                f'<p style="font-size:13px;color:#6c757d;margin:8px 0 0;">Showing {max_rows} of '
                f"{len(jobs)} matches.</p>"
            )
        table_html = (
            '<table width="100%" cellpadding="0" cellspacing="0" '
            'style="border-collapse:collapse;margin-top:12px;">'
            '<tr style="background:#f1f3f5;">'
            '<th style="padding:10px 16px;text-align:left;font-size:12px;'
            'color:#495057;text-transform:uppercase;letter-spacing:0.5px;'
            'font-weight:600;">Title</th>'
            '<th style="padding:10px 16px;text-align:left;font-size:12px;'
            'color:#495057;text-transform:uppercase;letter-spacing:0.5px;'
            'font-weight:600;">District</th>'
            f"</tr>{rows_html}</table>{truncated_note}"
        )
    else:
        table_html = (
            '<p style="color:#6c757d;font-size:15px;">'
            "No matching jobs right now &mdash; "
            "we'll email you as soon as something comes up.</p>"
        )

    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1.0">'
        "</head><body style=\"margin:0;padding:0;background:#f4f6f8;"
        'font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,Helvetica Neue,Arial,sans-serif;">'
        '<table width="100%" cellpadding="0" cellspacing="0" style="background:#f4f6f8;">'
        "<tr><td align=\"center\" style=\"padding:24px 10px;\">"
        # Container
        '<table width="600" cellpadding="0" cellspacing="0" '
        'style="max-width:600px;width:100%;background:#ffffff;border-radius:10px;'
        'overflow:hidden;box-shadow:0 1px 4px rgba(0,0,0,0.08);">'
        # Header bar — text logo matching site navbar
        '<tr><td style="background:#ffffff;padding:24px 28px;text-align:center;'
        'border-bottom:1px solid #e9ecef;">'
        '<span style="font-family:Georgia,serif;font-size:24px;font-weight:700;'
        'color:#241f1c;">One</span>'
        '<span style="font-family:Georgia,serif;font-size:24px;font-weight:700;'
        'color:#3a5a78;">Board</span>'
        "</td></tr>"
        # Title + intro
        f"<tr><td style=\"padding:28px 28px 12px;\">"
        f'<h2 style="margin:0 0 10px;color:#212529;font-size:20px;'
        f'font-weight:600;">{escape(title)}</h2>'
        f'<p style="margin:0 0 16px;color:#6c757d;font-size:15px;line-height:1.6;">'
        f"{intro}</p></td></tr>"
        # Job table
        f'<tr><td style="padding:0 28px 24px;">{table_html}</td></tr>'
        # CTA button
        '<tr><td align="center" style="padding:8px 28px 28px;">'
        f'<a href="{BASE_URL}" style="display:inline-block;background:#3a5a78;color:#ffffff;'
        "padding:12px 32px;border-radius:6px;text-decoration:none;font-size:15px;"
        'font-weight:600;">View all jobs &rarr;</a></td></tr>'
        # Footer
        '<tr><td style="padding:20px 28px;background:#f8f9fa;'
        'border-top:1px solid #e9ecef;text-align:center;">'
        f'<span style="font-size:12px;color:#6c757d;">'
        f'<a href="{unsub_link}" style="color:#6c757d;text-decoration:underline;">Unsubscribe</a>'
        f" &middot; OneBoard</span>"
        f'<br><span style="font-size:11px;color:#adb5bd;">{_EMAIL_PHYSICAL_ADDRESS}</span>'
        f"</td></tr>"
        "</table></td></tr></table></body></html>"
    )
