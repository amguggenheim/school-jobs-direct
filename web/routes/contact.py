"""
Contact and district request routes for OneBoard K12.

Handles:
- General contact form
- District addition requests
- Platform detection for new districts
"""
import logging
import os
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, EmailStr, Field, HttpUrl

from web.dependencies import get_email_service
from services.email_service import EmailService

logger = logging.getLogger("school_jobs_direct")

# ---------------------------------------------------------------------------
# Router Setup
# ---------------------------------------------------------------------------

router = APIRouter(prefix="/api", tags=["contact"])


# ---------------------------------------------------------------------------
# Request Models
# ---------------------------------------------------------------------------

class ContactRequest(BaseModel):
    """General contact form submission."""
    name: str = Field(..., min_length=1, max_length=100)
    email: EmailStr
    message: str = Field(..., min_length=10, max_length=1000)


class DistrictDetectionRequest(BaseModel):
    """District platform detection request."""
    url: HttpUrl


class DistrictAdditionRequest(BaseModel):
    """Request to add a new district."""
    name: str = Field(..., min_length=1, max_length=200)
    url: HttpUrl
    region: str = Field(..., min_length=1, max_length=100)
    platform: str | None = None


# ---------------------------------------------------------------------------
# Contact Form
# ---------------------------------------------------------------------------

@router.post("/contact")
async def submit_contact_form(
    body: ContactRequest,
    email_service: EmailService = Depends(get_email_service),
):
    """
    Submit general contact form.

    Request Body:
        - name: Sender name
        - email: Sender email
        - message: Message content

    Sends email to admin with contact details.
    """
    try:
        html_body = f"""
        <html>
        <body style="font-family: Arial, sans-serif;">
            <h2 style="color: #1e3a5f;">New Contact Form Submission</h2>
            <table style="border-collapse: collapse;">
                <tr>
                    <td style="padding: 8px; font-weight: bold;">From:</td>
                    <td style="padding: 8px;">{body.name} ({body.email})</td>
                </tr>
                <tr>
                    <td style="padding: 8px; font-weight: bold; vertical-align: top;">Message:</td>
                    <td style="padding: 8px;">{body.message}</td>
                </tr>
            </table>
        </body>
        </html>
        """

        email_service.send_html_email(
            subject=f"OneBoard - Contact Form: {body.name}",
            html_body=html_body
        )

        return {"message": "Contact form submitted successfully. We'll respond within 24 hours."}

    except Exception as exc:
        logger.error(f"Failed to send contact form: {exc}")
        raise HTTPException(status_code=500, detail="Could not send contact form.")


# ---------------------------------------------------------------------------
# District Platform Detection
# ---------------------------------------------------------------------------

@router.post("/districts/detect")
async def detect_district_platform(body: DistrictDetectionRequest):
    """
    Detect which ATS platform a district uses.

    Request Body:
        - url: District careers URL

    Returns:
        - platform: Detected platform (applitrack, redrover, workday, etc.)
        - confidence: Detection confidence (high/medium/low)

    Used by the "Request a District" form to help users provide
    the correct information for new district additions.
    """
    url = str(body.url).lower()

    # Platform detection heuristics
    if "applitrack" in url:
        return {"platform": "applitrack", "confidence": "high"}
    elif "redrover" in url or "jobs.hrcloud" in url:
        return {"platform": "redrover", "confidence": "high"}
    elif "myworkdayjobs.com" in url:
        return {"platform": "workday", "confidence": "high"}
    elif "taleo" in url:
        return {"platform": "taleo", "confidence": "high"}
    elif "ultipro" in url:
        return {"platform": "ultipro", "confidence": "medium"}
    elif "schoolspring" in url:
        return {"platform": "schoolspring", "confidence": "medium"}
    elif "edjoin" in url:
        return {"platform": "edjoin", "confidence": "high"}
    else:
        return {"platform": "unknown", "confidence": "low"}


# ---------------------------------------------------------------------------
# District Addition Request
# ---------------------------------------------------------------------------

@router.post("/districts/request")
async def request_district_addition(
    body: DistrictAdditionRequest,
    email_service: EmailService = Depends(get_email_service),
):
    """
    Request a new district to be added to OneBoard.

    Request Body:
        - name: District name
        - url: District careers page URL
        - region: Geographic region (e.g., "Colorado - Denver Metro")
        - platform: ATS platform (optional, will be detected if not provided)

    Sends email to admin with district details for manual review and addition.
    """
    try:
        # If platform not provided, attempt detection
        platform = body.platform
        if not platform:
            url_lower = str(body.url).lower()
            if "applitrack" in url_lower:
                platform = "applitrack"
            elif "redrover" in url_lower:
                platform = "redrover"
            elif "workday" in url_lower:
                platform = "workday"
            else:
                platform = "unknown (manual review required)"

        html_body = f"""
        <html>
        <body style="font-family: Arial, sans-serif;">
            <h2 style="color: #1e3a5f;">New District Request</h2>
            <table style="border-collapse: collapse;">
                <tr>
                    <td style="padding: 8px; font-weight: bold;">District Name:</td>
                    <td style="padding: 8px;">{body.name}</td>
                </tr>
                <tr>
                    <td style="padding: 8px; font-weight: bold;">URL:</td>
                    <td style="padding: 8px;"><a href="{body.url}">{body.url}</a></td>
                </tr>
                <tr>
                    <td style="padding: 8px; font-weight: bold;">Region:</td>
                    <td style="padding: 8px;">{body.region}</td>
                </tr>
                <tr>
                    <td style="padding: 8px; font-weight: bold;">Detected Platform:</td>
                    <td style="padding: 8px;">{platform}</td>
                </tr>
            </table>
            <p style="margin-top: 20px; color: #555;">
                <strong>Next Steps:</strong><br>
                1. Verify the URL and platform<br>
                2. Add district to config/district_registry.yaml<br>
                3. Test scraper with: <code>GET /api/admin/scrape-test?district={body.name}</code><br>
                4. If successful, set active=true in database
            </p>
        </body>
        </html>
        """

        email_service.send_html_email(
            subject=f"OneBoard - District Request: {body.name}",
            html_body=html_body
        )

        return {
            "message": f"Request submitted! We'll review {body.name} and add it within 48 hours.",
            "detected_platform": platform
        }

    except Exception as exc:
        logger.error(f"Failed to send district request: {exc}")
        raise HTTPException(status_code=500, detail="Could not submit district request.")
