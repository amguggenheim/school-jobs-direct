"""Scraper diagnostic bot — uses Gemini to diagnose circuit-broken scrapers.

When a district's circuit breaker trips (3 consecutive zero-job runs),
this module fetches the district's URL, sends the HTML + error history
to Gemini, and stores a plain-English diagnosis. An email alert is sent
to the admin with the diagnosis.
"""
from __future__ import annotations

import logging
import os
from typing import Any

import requests

logger = logging.getLogger("school_jobs_direct")

_MAX_HTML_BYTES = 10_000  # First 10KB of HTML — enough for Gemini to see structure


def diagnose_district(db: Any, district_name: str, district_url: str, scraper_type: str) -> None:
    """Fetch HTML from the district URL, send to Gemini for diagnosis, store + email result."""

    # 1. Capture HTML sample
    html_sample = _fetch_html_sample(district_url)

    # 2. Get recent errors from scrape_runs
    recent_errors = _get_recent_errors(db, district_name)

    # 3. Build prompt and call Gemini
    diagnosis = _call_gemini(district_name, district_url, scraper_type, html_sample, recent_errors)
    if not diagnosis:
        return

    # 4. Store diagnosis
    try:
        db.set_district_diagnosis(district_name, diagnosis)
    except Exception as exc:
        logger.warning("Failed to store diagnosis for %s: %s", district_name, exc)

    # 5. Email admin
    _email_diagnosis(district_name, district_url, scraper_type, diagnosis)

    logger.info("Diagnosis complete for %s: %s", district_name, diagnosis[:120])


def _fetch_html_sample(url: str) -> str:
    """Fetch the first 10KB of HTML from a URL. Returns error description on failure."""
    try:
        resp = requests.get(url, timeout=15, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        })
        status = resp.status_code
        body = resp.text[:_MAX_HTML_BYTES]
        return f"HTTP {status}\n{body}"
    except Exception as exc:
        return f"Failed to fetch URL: {exc}"


def _get_recent_errors(db: Any, district_name: str) -> str:
    """Pull last 3 error messages from scrape_runs."""
    try:
        sql = """
            SELECT errors, run_time FROM scrape_runs
            WHERE district = %s AND errors IS NOT NULL AND errors != ''
            ORDER BY run_time DESC LIMIT 3
        """
        with db._cursor() as cur:
            cur.execute(sql, (district_name,))
            rows = cur.fetchall()
        if not rows:
            return "No recent error messages recorded."
        lines = []
        for errors, run_time in rows:
            lines.append(f"[{run_time}] {errors}")
        return "\n".join(lines)
    except Exception as exc:
        return f"Could not retrieve error history: {exc}"


def _call_gemini(
    district_name: str,
    district_url: str,
    scraper_type: str,
    html_sample: str,
    recent_errors: str,
) -> str:
    """Send context to Gemini and get a diagnosis. Returns empty string on failure."""
    api_key = os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        logger.warning("GOOGLE_API_KEY not set — skipping scraper diagnosis")
        return ""

    try:
        from google import genai
    except ImportError:
        logger.warning("google-genai not installed — skipping scraper diagnosis")
        return ""

    prompt = f"""You are a web scraping diagnostic expert. A scraper for a school district
job board has failed 3 consecutive times with zero results.

District: {district_name}
Scraper type: {scraper_type}
URL: {district_url}

Recent error messages:
{recent_errors}

Current response from the URL (first 10KB):
{html_sample}

Diagnose the most likely cause of failure in 2-3 sentences. Focus on:
- Site structure changes (new HTML layout, changed class names or IDs)
- Blocked access (403, CAPTCHA, Cloudflare, bot detection)
- URL redirects or domain changes
- Missing job listing elements (empty page, maintenance mode)
- ATS platform migration (switched from one system to another)

Be specific about what you see in the HTML. If the page returned jobs normally,
say so — the issue may be in the scraper's parsing logic rather than the site."""

    try:
        client = genai.Client(api_key=api_key)
        resp = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
            config={"http_options": {"timeout": 30_000}},  # 30s timeout
        )
        return resp.text.strip() if resp.text else ""
    except Exception as exc:
        logger.warning("Gemini diagnosis call failed for %s: %s", district_name, exc)
        return ""


def _email_diagnosis(district_name: str, district_url: str, scraper_type: str, diagnosis: str) -> None:
    """Email the diagnosis to the admin."""
    admin_email = os.environ.get("ADMIN_EMAIL")
    if not admin_email:
        return

    from utils.sender import send_email

    subject = f"Scraper Diagnosis: {district_name}"
    html_body = f"""
    <h2>Scraper Diagnosis: {district_name}</h2>
    <p><b>Scraper type:</b> {scraper_type}</p>
    <p><b>URL:</b> <a href="{district_url}">{district_url}</a></p>
    <h3>AI Diagnosis</h3>
    <p>{diagnosis}</p>
    <p style="color:#888;font-size:12px">Circuit breaker tripped after 3 consecutive zero-job runs.
    District will be auto-retried after 24h cooldown.</p>
    """

    try:
        send_email(admin_email, subject, html_body)
    except Exception as exc:
        logger.warning("Failed to email diagnosis for %s: %s", district_name, exc)
