"""
FastAPI middleware for security, rate limiting, and monitoring.
"""
import logging
import time
from collections import defaultdict
from datetime import datetime, timedelta

from fastapi import Request, Response
from fastapi.responses import JSONResponse

logger = logging.getLogger("school_jobs_direct")

# ---------------------------------------------------------------------------
# Rate Limiting
# ---------------------------------------------------------------------------

_rate_limit_store: dict[str, list[float]] = defaultdict(list)
_RATE_LIMIT_MAX_REQUESTS = 10
_RATE_LIMIT_WINDOW_SECONDS = 60


async def rate_limit_middleware(request: Request, call_next):
    """
    Rate limit API endpoints to prevent abuse.

    Limits: 10 requests per 60 seconds per IP address
    Applies to: /api/* endpoints only
    """
    if not request.url.path.startswith("/api/"):
        return await call_next(request)

    # Get client IP
    client_ip = request.client.host if request.client else "unknown"

    # Clean up old entries
    now = time.time()
    cutoff = now - _RATE_LIMIT_WINDOW_SECONDS
    _rate_limit_store[client_ip] = [
        ts for ts in _rate_limit_store[client_ip] if ts > cutoff
    ]

    # Check rate limit
    if len(_rate_limit_store[client_ip]) >= _RATE_LIMIT_MAX_REQUESTS:
        logger.warning(f"Rate limit exceeded for IP: {client_ip}")
        return JSONResponse(
            status_code=429,
            content={
                "detail": f"Rate limit exceeded. Max {_RATE_LIMIT_MAX_REQUESTS} "
                         f"requests per {_RATE_LIMIT_WINDOW_SECONDS} seconds."
            }
        )

    # Record this request
    _rate_limit_store[client_ip].append(now)

    return await call_next(request)


# ---------------------------------------------------------------------------
# HTTPS Redirect
# ---------------------------------------------------------------------------

async def https_redirect_middleware(request: Request, call_next):
    """
    Redirect HTTP requests to HTTPS in production.

    Skips localhost and health check endpoints.
    """
    # Skip for localhost and health checks
    if request.url.hostname in ("localhost", "127.0.0.1"):
        return await call_next(request)
    if request.url.path in ("/health", "/favicon.ico"):
        return await call_next(request)

    # Redirect HTTP to HTTPS
    if request.url.scheme == "http":
        https_url = request.url.replace(scheme="https")
        logger.info(f"Redirecting {request.url} → {https_url}")
        from fastapi.responses import RedirectResponse
        return RedirectResponse(url=str(https_url), status_code=301)

    return await call_next(request)


# ---------------------------------------------------------------------------
# Security Headers
# ---------------------------------------------------------------------------

async def security_headers_middleware(request: Request, call_next):
    """
    Add security headers to all responses.

    Headers:
    - X-Content-Type-Options: nosniff
    - X-Frame-Options: DENY
    - X-XSS-Protection: 1; mode=block
    - Referrer-Policy: strict-origin-when-cross-origin
    """
    response = await call_next(request)

    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"

    return response


# ---------------------------------------------------------------------------
# Request Logging
# ---------------------------------------------------------------------------

async def request_logging_middleware(request: Request, call_next):
    """
    Log all incoming requests with timing information.
    """
    start_time = time.time()

    # Process request
    response = await call_next(request)

    # Calculate duration
    duration_ms = (time.time() - start_time) * 1000

    # Log request
    logger.info(
        f"{request.method} {request.url.path} "
        f"→ {response.status_code} ({duration_ms:.0f}ms)"
    )

    return response
