"""
Email subscription routes for OneBoard K12.

Handles:
- Newsletter/alert subscriptions
- Email preview and testing
- Unsubscribe management
"""
import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, EmailStr, Field
from starlette.concurrency import run_in_threadpool

from web.dependencies import get_db, get_email_service
from storage.postgres_db import PostgresDB
from services.email_service import EmailService

logger = logging.getLogger("school_jobs_direct")

# ---------------------------------------------------------------------------
# Router Setup
# ---------------------------------------------------------------------------

router = APIRouter(prefix="/api", tags=["subscription"])


# ---------------------------------------------------------------------------
# Request Models
# ---------------------------------------------------------------------------

class SubscriberRequest(BaseModel):
    """Email subscription request."""
    email: EmailStr = Field(..., description="Subscriber email address")
    frequency: str = Field("daily", description="Email frequency: daily or weekly")
    categories: list[str] | None = Field(None, description="Job categories to subscribe to")


class AlertPreviewRequest(BaseModel):
    """Preview email alert request."""
    email: EmailStr


class AlertTestRequest(BaseModel):
    """Test email alert request."""
    subscriber_id: int


# ---------------------------------------------------------------------------
# Subscription Management
# ---------------------------------------------------------------------------

@router.post("/subscribers")
async def create_subscriber(
    body: SubscriberRequest,
    db: PostgresDB = Depends(get_db),
):
    """
    Subscribe to email job alerts.

    Request Body:
        - email: Email address
        - frequency: "daily" or "weekly"
        - categories: Optional list of job categories to filter

    Returns:
        - subscriber_id: Unique subscriber ID
        - message: Confirmation message
    """
    try:
        subscriber_id = await run_in_threadpool(
            db.add_subscriber,
            body.email,
            body.frequency,
            body.categories
        )
        return {
            "subscriber_id": subscriber_id,
            "message": f"Successfully subscribed {body.email} to {body.frequency} alerts!"
        }
    except Exception as exc:
        logger.error(f"Failed to add subscriber: {exc}")
        raise HTTPException(status_code=500, detail="Could not subscribe email.")


@router.get("/unsubscribe", response_class=HTMLResponse)
async def unsubscribe_page(
    token: str = Query(..., description="Unsubscribe token"),
    db: PostgresDB = Depends(get_db),
):
    """
    Unsubscribe from email alerts using token from email link.

    Query params:
        - token: Unsubscribe token (base64-encoded subscriber ID)

    Returns:
        HTML page confirming unsubscription
    """
    import base64

    try:
        # Decode token to get subscriber ID
        subscriber_id = int(base64.urlsafe_b64decode(token).decode())

        # Remove subscriber
        await run_in_threadpool(db.remove_subscriber, subscriber_id)

        html = """
        <html>
        <head><title>Unsubscribed - OneBoard K12</title></head>
        <body style="font-family: Arial, sans-serif; max-width: 600px; margin: 50px auto; padding: 20px;">
            <h1 style="color: #2c3e50;">✓ Successfully Unsubscribed</h1>
            <p style="color: #555; line-height: 1.6;">
                You have been removed from our email list. You will no longer receive job alerts.
            </p>
            <p style="color: #555;">
                If this was a mistake, you can re-subscribe at
                <a href="https://oneboardk12.com">OneBoard K12</a>.
            </p>
        </body>
        </html>
        """
        return HTMLResponse(content=html)

    except Exception as exc:
        logger.error(f"Failed to unsubscribe: {exc}")
        html = """
        <html>
        <head><title>Error - OneBoard K12</title></head>
        <body style="font-family: Arial, sans-serif; max-width: 600px; margin: 50px auto; padding: 20px;">
            <h1 style="color: #c0392b;">Unsubscribe Failed</h1>
            <p style="color: #555;">
                We couldn't process your unsubscribe request. The link may be invalid or expired.
            </p>
            <p style="color: #555;">
                Please contact support at admin@oneboardk12.com
            </p>
        </body>
        </html>
        """
        return HTMLResponse(content=html, status_code=400)


# ---------------------------------------------------------------------------
# Email Preview & Testing
# ---------------------------------------------------------------------------

@router.post("/preview-alert")
async def preview_alert(
    body: AlertPreviewRequest,
    db: PostgresDB = Depends(get_db),
):
    """
    Preview what the email alert will look like for a given email.

    Request Body:
        - email: Email address to preview for

    Returns:
        - HTML preview of the email
        - Job count
    """
    try:
        # Get jobs for this subscriber's preferences
        # TODO: Implement subscriber preferences lookup
        jobs = await run_in_threadpool(db.get_all_jobs, limit=10)

        # Build preview HTML
        from web.app import _build_alert_html
        html = _build_alert_html(jobs)

        return {
            "job_count": len(jobs),
            "html_preview": html,
        }
    except Exception as exc:
        logger.error(f"Failed to preview alert: {exc}")
        raise HTTPException(status_code=500, detail="Could not generate preview.")


@router.post("/test-alert")
async def test_alert(
    body: AlertTestRequest,
    db: PostgresDB = Depends(get_db),
    email_service: EmailService = Depends(get_email_service),
):
    """
    Send a test email alert to a subscriber.

    Request Body:
        - subscriber_id: Subscriber ID to send test to

    Returns:
        - Confirmation that test email was sent
    """
    try:
        # Get subscriber info
        subscriber = await run_in_threadpool(db.get_subscriber, body.subscriber_id)
        if not subscriber:
            raise HTTPException(status_code=404, detail="Subscriber not found")

        # Get jobs for this subscriber
        jobs = await run_in_threadpool(
            db.get_all_jobs,
            categories=subscriber.get("categories"),
            limit=10
        )

        # Build and send email
        from web.app import _build_alert_html
        html = _build_alert_html(jobs)

        email_service.send_html_email(
            subject=f"[TEST] OneBoard K12 - {len(jobs)} New Jobs",
            html_body=html,
            to_address=subscriber["email"]
        )

        return {
            "message": f"Test alert sent to {subscriber['email']}",
            "job_count": len(jobs)
        }

    except HTTPException:
        raise
    except Exception as exc:
        logger.error(f"Failed to send test alert: {exc}")
        raise HTTPException(status_code=500, detail="Could not send test alert.")
