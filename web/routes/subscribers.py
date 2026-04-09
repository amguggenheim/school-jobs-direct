"""Subscriber, contact, and district-request API routes.

Extracted from web/app.py — no logic changes, just moved to its own module.

Endpoints:
  POST /api/subscribers         — create email subscription
  POST /api/preview-alert       — preview matching jobs without saving
  POST /api/test-alert          — send test email with matching jobs
  GET  /api/unsubscribe         — deactivate subscription
  POST /api/districts/detect    — auto-detect ATS platform from URL
  POST /api/districts/request   — submit district addition request
  POST /api/contact             — submit feedback/feature request
"""
from __future__ import annotations

import html as _html

import logging
import os
from urllib.parse import quote

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, field_validator
from starlette.concurrency import run_in_threadpool

from utils.sender import send_email as _brevo_send

logger = logging.getLogger("school_jobs_direct")

router = APIRouter()


def _get_app():
    """Late import to avoid circular dependency. Returns web.app module."""
    import web.app as _app
    return _app


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _sanitize_email(v: str) -> str:
    """Strip newlines and whitespace from email to prevent header injection."""
    return v.replace("\r", "").replace("\n", "").strip()


# ---------------------------------------------------------------------------
# Pydantic request models
# ---------------------------------------------------------------------------

class SubscriberCreate(BaseModel):
    email: str
    districts: list[str] = []
    categories: list[str] = []
    keywords: list[str] = []
    exclusions: list[str] = []
    positions: list[str] = []
    frequency: str = "daily"
    # Honeypot — hidden in the UI; real users never fill it.
    website: str = ""

    @field_validator("email")
    @classmethod
    def validate_email(cls, v):
        v = _sanitize_email(v)
        if not v or "@" not in v or len(v) > 254:
            raise ValueError("Invalid email address")
        return v

    @field_validator("frequency")
    @classmethod
    def validate_frequency(cls, v):
        if v not in ("daily", "weekly"):
            raise ValueError("Frequency must be daily or weekly")
        return v

    @field_validator("districts", "categories", "keywords", "exclusions", "positions")
    @classmethod
    def limit_list_size(cls, v):
        if len(v) > 200:
            raise ValueError("Too many items")
        return v


class ContactMessage(BaseModel):
    email: str = ""
    message: str
    # Honeypot — hidden in the UI; real users never fill it.
    website: str = ""

    @field_validator("email")
    @classmethod
    def validate_email(cls, v):
        if v:
            v = _sanitize_email(v)
            if "@" not in v or len(v) > 254:
                raise ValueError("Invalid email address")
        return v

    @field_validator("message")
    @classmethod
    def limit_message(cls, v):
        if len(v) > 5000:
            raise ValueError("Message too long (max 5000 characters)")
        return v


class DistrictDetectRequest(BaseModel):
    url: str

    @field_validator("url")
    @classmethod
    def validate_url(cls, v):
        if len(v) > 2000:
            raise ValueError("URL too long")
        return v


class DistrictRequestBody(BaseModel):
    url: str
    name: str = ""
    detected_platform: str = ""
    region: str = ""
    # Honeypot — hidden in the UI; real users never fill it.
    website: str = ""

    @field_validator("url")
    @classmethod
    def validate_url(cls, v):
        if len(v) > 2000:
            raise ValueError("URL too long")
        return v


# ---------------------------------------------------------------------------
# Internal email helpers
# ---------------------------------------------------------------------------

def _get_co_district_names(db) -> list[str]:
    """Return names of all active Colorado districts, or empty list on failure."""
    try:
        from web.routes.jobs import _CO_REGIONS
        all_districts = db.get_districts(active_only=True)
        return [d["name"] for d in all_districts if d.get("region", "") in _CO_REGIONS]
    except Exception:
        return []


def _send_welcome_email(subscriber: dict) -> None:
    """Send a welcome email with current matching jobs to a new subscriber."""
    app = _get_app()
    email_addr = subscriber.get("email", "")
    if not email_addr:
        logger.warning("Welcome email skipped: subscriber dict missing email field.")
        return

    try:
        # Scope to Colorado districts when subscriber selected "All Districts"
        sub = dict(subscriber)
        if not sub.get("districts"):
            sub["districts"] = _get_co_district_names(app.db)
        matching_jobs = app.db.get_jobs_for_subscriber(sub)
        token = subscriber.get("unsubscribe_token", "")
        unsub_link = f"{app.BASE_URL}/api/unsubscribe?email={quote(email_addr)}&token={quote(token)}"

        frequency = subscriber.get("frequency", "daily")
        schedule_note = "every morning" if frequency == "daily" else "once a week"

        intro = (
            f"You're all set. Expect an email {schedule_note} with new job "
            "postings that match your preferences."
        )
        html_body = app._build_email_html(
            title="Welcome to OneBoard!",
            intro=intro,
            jobs=matching_jobs,
            unsub_link=unsub_link,
        )

        subject = f"Welcome to OneBoard \u2014 {len(matching_jobs)} jobs match your alert"
        if _brevo_send(email_addr, subject, html_body):
            logger.info("Sent welcome email to %s (%d jobs).", email_addr, len(matching_jobs))
    except Exception as exc:
        logger.error("Failed to send welcome email to %s: %s", email_addr, exc)


def _send_district_request_email(name: str, url: str, region: str, platform: str) -> None:
    """Send an email to the admin with a district addition request."""
    admin_email = os.environ.get("ADMIN_EMAIL")
    if not admin_email:
        logger.warning("ADMIN_EMAIL not configured; cannot send district request email.")
        return

    # Escape user-supplied values to prevent HTML injection in admin emails
    s_name = _html.escape(name)
    s_url = _html.escape(url)
    s_region = _html.escape(region)
    s_platform = _html.escape(platform)

    html_body = (
        f"<html><body>"
        f"<h2>New District Request</h2>"
        f"<table style='border-collapse:collapse;'>"
        f"<tr><td style='padding:8px;font-weight:bold;'>District Name:</td>"
        f"<td style='padding:8px;'>{s_name}</td></tr>"
        f"<tr><td style='padding:8px;font-weight:bold;'>URL:</td>"
        f"<td style='padding:8px;'><a href='{s_url}'>{s_url}</a></td></tr>"
        f"<tr><td style='padding:8px;font-weight:bold;'>Region:</td>"
        f"<td style='padding:8px;'>{s_region}</td></tr>"
        f"<tr><td style='padding:8px;font-weight:bold;'>Detected Platform:</td>"
        f"<td style='padding:8px;'>{s_platform}</td></tr>"
        f"</table>"
        f"</body></html>"
    )

    subject = f"OneBoard - District Request: {name}"
    if _brevo_send(admin_email, subject, html_body):
        logger.info("Sent district request email for %s to %s.", name, admin_email)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@router.post("/api/subscribers")
async def create_subscriber(body: SubscriberCreate, background_tasks: BackgroundTasks):
    """Create a new email subscription and send a welcome email."""
    app = _get_app()
    if body.website:
        logger.info("Honeypot tripped on /api/subscribers (email=%s)", body.email)
        return JSONResponse(
            content={"message": "Subscription created successfully."},
            status_code=201,
        )
    try:
        subscriber = await run_in_threadpool(
            app.db.add_subscriber,
            email=body.email,
            districts=body.districts,
            categories=body.categories,
            keywords=body.keywords,
            exclusions=body.exclusions,
            positions=body.positions,
            frequency=body.frequency,
        )
    except Exception as exc:
        logger.error("Failed to create subscriber: %s", exc)
        raise HTTPException(status_code=500, detail="Could not create subscription.")

    # Send welcome email with current matching jobs in the background
    background_tasks.add_task(_send_welcome_email, subscriber)

    return JSONResponse(
        content={"message": "Subscription created successfully."},
        status_code=201,
    )


@router.post("/api/preview-alert")
async def preview_alert(body: SubscriberCreate):
    """Return matched jobs for the given alert criteria without saving or emailing."""
    app = _get_app()
    try:
        districts = body.districts or await run_in_threadpool(_get_co_district_names, app.db)
        fake_subscriber = {
            "email": body.email or "preview@example.com",
            "districts": districts,
            "categories": body.categories,
            "keywords": body.keywords,
            "exclusions": body.exclusions,
            "positions": body.positions,
        }
        matching_jobs = await run_in_threadpool(app.db.get_jobs_for_subscriber, fake_subscriber)
        serialized = app._serialize_rows(matching_jobs)
        results = [
            {
                "title": j.get("title", "Untitled"),
                "district": j.get("district", ""),
                "url": j.get("url", ""),
                "category": j.get("category", ""),
                "posted_date": j.get("posted_date", ""),
            }
            for j in serialized
        ]
        return JSONResponse(content={"jobs": results, "count": len(results)})
    except Exception as exc:
        logger.error("Preview alert failed: %s", exc)
        raise HTTPException(status_code=500, detail="Could not preview alert.")


@router.post("/api/test-alert")
async def test_alert(body: SubscriberCreate):
    """Match jobs and send a real test email to the provided address."""
    app = _get_app()
    if not body.email:
        raise HTTPException(status_code=400, detail="Email address is required.")

    try:
        districts = body.districts or await run_in_threadpool(_get_co_district_names, app.db)
        fake_subscriber = {
            "email": body.email,
            "districts": districts,
            "categories": body.categories,
            "keywords": body.keywords,
            "exclusions": body.exclusions,
            "positions": body.positions,
        }
        matching_jobs = await run_in_threadpool(app.db.get_jobs_for_subscriber, fake_subscriber)

        if not matching_jobs:
            return JSONResponse(content={"message": "No matching jobs found. No email sent.", "count": 0})

        html_body = app._build_email_html(
            title="Test Alert",
            intro=f"This is a test email with {len(matching_jobs)} matching job(s).",
            jobs=matching_jobs,
            unsub_link="#",
        )

        subject = f"OneBoard - Test Alert ({len(matching_jobs)} jobs)"
        if not _brevo_send(body.email, subject, html_body):
            raise HTTPException(status_code=500, detail="Failed to send test email.")

        logger.info("Sent test alert email to %s (%d jobs).", body.email, len(matching_jobs))
        return JSONResponse(content={"message": f"Test email sent to {body.email} with {len(matching_jobs)} jobs.", "count": len(matching_jobs)})
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Test alert failed: %s", exc)
        raise HTTPException(status_code=500, detail="Could not send test alert.")


@router.get("/api/unsubscribe", response_class=HTMLResponse)
async def unsubscribe(
    email: str = Query(..., description="Subscriber email"),
    token: str = Query(..., description="Unsubscribe token"),
):
    """Deactivate a subscriber if email + token match. Returns simple HTML page."""
    app = _get_app()
    try:
        success = await run_in_threadpool(app.db.deactivate_subscriber, email=email, token=token)
    except Exception as exc:
        logger.error("Unsubscribe error: %s", exc)
        return HTMLResponse(
            content="<html><body><h1>Error</h1><p>Something went wrong.</p></body></html>",
            status_code=500,
        )

    if success:
        return HTMLResponse(
            content=(
                "<html><body>"
                "<h1>Unsubscribed</h1>"
                "<p>You have been successfully unsubscribed from OneBoard notifications.</p>"
                "</body></html>"
            )
        )
    return HTMLResponse(
        content=(
            "<html><body>"
            "<h1>Not Found</h1>"
            "<p>Could not find a matching subscription. You may have already unsubscribed.</p>"
            "</body></html>"
        ),
        status_code=404,
    )


@router.post("/api/districts/detect")
async def detect_district_platform(body: DistrictDetectRequest):
    """Auto-detect the ATS platform from a given URL."""
    url_lower = body.url.lower()

    if "applitrack.com" in url_lower or "generalasp.com" in url_lower:
        platform = "applitrack"
    elif "redroverk12.com" in url_lower:
        platform = "redrover"
    elif "schoolspring.com" in url_lower:
        platform = "schoolspring"
    elif "myworkdayjobs.com" in url_lower or "workday" in url_lower:
        platform = "workday"
    elif "oraclecloud.com" in url_lower:
        platform = "oracle_hcm"
    elif "edjoin.org" in url_lower:
        platform = "edjoin"
    else:
        platform = "unknown"

    supported = platform != "unknown"
    return JSONResponse(content={"platform": platform, "supported": supported})


@router.post("/api/districts/request")
async def request_district(body: DistrictRequestBody):
    """Save a district addition request and notify admin via email."""
    app = _get_app()
    if body.website:
        logger.info("Honeypot tripped on /api/districts/request (url=%s)", body.url)
        return JSONResponse(
            content={"message": "District request submitted for review. We'll add it after verifying jobs import correctly."},
            status_code=201,
        )
    # Detect platform if not provided
    platform = body.detected_platform
    if not platform:
        url_lower = body.url.lower()
        if "applitrack.com" in url_lower or "generalasp.com" in url_lower:
            platform = "applitrack"
        elif "redroverk12.com" in url_lower:
            platform = "redrover"
        elif "schoolspring.com" in url_lower:
            platform = "schoolspring"
        elif "myworkdayjobs.com" in url_lower or "workday" in url_lower:
            platform = "workday"
        elif "oraclecloud.com" in url_lower:
            platform = "oracle_hcm"
        elif "edjoin.org" in url_lower:
            platform = "edjoin"

    try:
        app.db.add_district_request(
            url=body.url,
            name=body.name,
            detected_platform=platform or "",
        )
    except Exception as exc:
        logger.error("Failed to save district request: %s", exc)
        raise HTTPException(status_code=500, detail="Could not save district request.")

    # Send admin notification email
    _send_district_request_email(
        name=body.name,
        url=body.url,
        region=body.region,
        platform=platform or "unknown",
    )

    return JSONResponse(
        content={"message": "District request submitted for review. We'll add it after verifying jobs import correctly."},
        status_code=201,
    )


@router.post("/api/contact")
async def submit_contact(body: ContactMessage):
    """Receive feedback/feature request and email it to admin."""
    if body.website:
        logger.info("Honeypot tripped on /api/contact (email=%s)", body.email or "anon")
        return JSONResponse(content={"message": "Thanks for your feedback!"}, status_code=201)
    if not body.message.strip():
        raise HTTPException(status_code=400, detail="Message is required.")

    admin_email = os.environ.get("ADMIN_EMAIL")
    from_label = body.email or "Anonymous"

    if not admin_email:
        # Still accept the message — just log it
        logger.info("Contact message from %s (ADMIN_EMAIL not set): %s", from_label, body.message)
        return JSONResponse(content={"message": "Thanks for your feedback!"}, status_code=201)

    from html import escape as _html_escape
    html_body = (
        f"<html><body>"
        f"<h2>OneBoard Feedback</h2>"
        f"<p><strong>From:</strong> {_html_escape(from_label)}</p>"
        f"<p><strong>Message:</strong></p>"
        f"<p style='white-space:pre-wrap;'>{_html_escape(body.message)}</p>"
        f"</body></html>"
    )

    subject = f"OneBoard Feedback{' from ' + body.email if body.email else ''}"
    _brevo_send(admin_email, subject, html_body)
    logger.info("Sent contact email from %s.", from_label)

    return JSONResponse(content={"message": "Thanks for your feedback!"}, status_code=201)
