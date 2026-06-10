"""HTTP middleware — rate limiting, redirects, security headers, pageview logging.

Extracted from web/app.py. All middleware is registered via `register_middleware(app, db)`.
"""
from __future__ import annotations

import collections
import contextvars
import hashlib
import logging
import threading
import time as _time
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from web.config import settings

logger = logging.getLogger("school_jobs_direct")

# Request tracing context variable
_request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="no-id")


def _get_ip(request, rightmost: bool = True) -> str:
    """Extract client IP from X-Forwarded-For. Rightmost = proxy-appended (rate limiting).
    Leftmost = client-reported (analytics, may be spoofed)."""
    xff = request.headers.get("x-forwarded-for", "")
    if not xff:
        return (request.client.host if request.client else "unknown") or "unknown"
    parts = [p.strip() for p in xff.split(",") if p.strip()]
    if not parts:
        return (request.client.host if request.client else "unknown") or "unknown"
    return parts[-1] if rightmost else parts[0]


# ---------------------------------------------------------------------------
# Rate limiter — tiered sliding-window counter per IP
# ---------------------------------------------------------------------------
_RATE_WINDOW = settings.rate_window_seconds  # seconds

_RATE_LIMITS = {
    "read": {
        "limit": settings.rate_limit_read,
        "endpoints": ("/api/jobs", "/api/districts", "/api/stats", "/api/positions"),
    },
    "write": {
        "limit": settings.rate_limit_write,
        "endpoints": ("/api/subscribers", "/api/contact", "/api/districts/detect",
                     "/api/districts/request", "/api/unsubscribe"),
    },
    "calc": {
        "limit": settings.rate_limit_calc,
        "endpoints": (
            "/api/calculate-salary",
            "/api/calculate-lifetime-earnings",
            "/api/salary-roi",
            "/api/salary-compare",
        ),
    },
    "sensitive": {
        "limit": settings.rate_limit_sensitive,
        "endpoints": ("/api/preview-alert", "/api/test-alert"),
    },
    "ai": {
        "limit": settings.rate_limit_ai,
        "endpoints": (
            "/api/admin/salary-wizard/extract",
            "/api/admin/cba-rules-extract",
            "/api/analytics/ask",
        ),
    },
}

_rate_buckets: dict[str, dict[str, collections.deque]] = {}
_rate_request_count = 0
_rate_lock = threading.Lock()

# 5xx alerting — sliding-window counts per route template + per-route cooldown.
_FIVEXX_WINDOW_SECS = 300        # count 5xx within last 5 minutes
_FIVEXX_THRESHOLD = 3            # alert at 3+ in window
_FIVEXX_COOLDOWN_SECS = 3600     # at most one alert per route per hour
_fivexx_events: dict[str, collections.deque] = {}
_fivexx_last_alert: dict[str, float] = {}
_fivexx_lock = threading.Lock()


def _get_rate_limit_tier(path: str) -> tuple[int, str] | None:
    """Return (limit, tier_name) for a given path, or None if not rate-limited."""
    for tier_name, config in _RATE_LIMITS.items():
        if any(path.startswith(endpoint) for endpoint in config["endpoints"]):
            return (config["limit"], tier_name)
    return None


def register_middleware(app: FastAPI, db) -> None:
    """Register all HTTP middleware on the FastAPI app instance."""

    # NOTE: FastAPI middleware runs in reverse registration order (last registered = first to run).
    # Register in reverse priority: request_tracing first (runs last/earliest), www_redirect last (runs first).

    @app.middleware("http")
    async def request_tracing(request: Request, call_next):
        """Generate and store request ID in context for correlation across logs."""
        request_id = uuid.uuid4().hex[:8]
        request.state.request_id = request_id
        _request_id_var.set(request_id)
        return await call_next(request)

    @app.middleware("http")
    async def rate_limit(request: Request, call_next):
        """Tiered rate limiter with separate limits for read/write/sensitive endpoints."""
        global _rate_request_count
        with _rate_lock:
            _rate_request_count += 1

            # O(n) cleanup: only remove expired IPs, not iterate all IPs every time.
            # Run once per 500 requests. Clean up expired tiers first, then remove IPs with no tiers.
            if _rate_request_count % 500 == 0:
                now_sweep = _time.monotonic()
                # For each IP, clean up expired tier buckets
                expired_ips = []
                for ip, tiers in _rate_buckets.items():
                    # Remove expired tier buckets (empty or last entry is older than window)
                    expired_tiers = [
                        tier_name for tier_name, dq in tiers.items()
                        if not dq or dq[-1] < now_sweep - _RATE_WINDOW
                    ]
                    for tier in expired_tiers:
                        del tiers[tier]
                    # Remove IP only if ALL tiers are gone
                    if not tiers:
                        expired_ips.append(ip)
                # Remove IPs with no remaining tiers
                for ip in expired_ips:
                    del _rate_buckets[ip]

        path = request.url.path
        tier_info = _get_rate_limit_tier(path)

        if tier_info:
            limit, tier_name = tier_info
            ip = _get_ip(request, rightmost=True)
            now = _time.monotonic()

            with _rate_lock:
                if ip not in _rate_buckets:
                    _rate_buckets[ip] = {}
                if tier_name not in _rate_buckets[ip]:
                    _rate_buckets[ip][tier_name] = collections.deque()

                bucket = _rate_buckets[ip][tier_name]

                while bucket and bucket[0] < now - _RATE_WINDOW:
                    bucket.popleft()

                if len(bucket) >= limit:
                    logger.warning(f"Rate limit exceeded for IP {ip} on {tier_name} tier ({path})")
                    return JSONResponse(
                        {"detail": f"Too many requests. Please wait a minute and try again."},
                        status_code=429,
                    )
                bucket.append(now)

        return await call_next(request)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        """Add security headers and cache-control for static assets."""
        response = await call_next(request)
        path = request.url.path
        if (
            path == "/admin/salary-guide"
            or path.startswith("/api/admin/cba/pdf/")
            or path.startswith("/api/admin/salary-wizard/pdf/")
        ):
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
        else:
            response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' https://unpkg.com https://storage.ko-fi.com "
            "https://cdn.jsdelivr.net https://cdnjs.cloudflare.com; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://unpkg.com; "
            "font-src 'self' https://fonts.gstatic.com; "
            "img-src 'self' data: https:; "
            "connect-src 'self'; "
            "frame-src https://ko-fi.com; "
            "object-src 'none'; "
            "base-uri 'self'"
        )
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "public, max-age=86400"
        elif not request.url.path.startswith("/api/") and not request.url.path.startswith("/admin"):
            content_type = response.headers.get("content-type", "")
            if "text/html" in content_type:
                response.headers["Cache-Control"] = "public, max-age=300, must-revalidate"
        return response

    @app.middleware("http")
    async def log_pageviews(request: Request, call_next):
        """Log page views and set visitor cookie for return-visit tracking."""
        response = await call_next(request)

        # Set visitor cookie if missing (random UUID, 2-year expiry, no personal data)
        visitor_id = request.cookies.get("ob_vid", "")
        if not visitor_id:
            visitor_id = uuid.uuid4().hex[:16]
            response.set_cookie(
                "ob_vid", visitor_id,
                max_age=63072000,  # 2 years
                httponly=True,
                samesite="lax",
                secure=request.headers.get("x-forwarded-proto") == "https",
            )

        _TRACKED_PATHS = {"/", "/index.html", "/salary-calculator"}
        if (response.status_code == 200 and
            request.url.path in _TRACKED_PATHS and
            request.method == "GET"):
            try:
                client_ip = _get_ip(request, rightmost=False)
                ip_hash = hashlib.sha256(client_ip.encode()).hexdigest()[:16]
                user_agent = request.headers.get("user-agent", "")[:500]

                await run_in_threadpool(db.log_pageview, request.url.path, ip_hash, user_agent, visitor_id)
            except Exception as e:
                logger.error(f"Failed to log pageview: {e}")

        return response

    @app.middleware("http")
    async def https_redirect(request: Request, call_next):
        """Redirect HTTP → HTTPS on Render (detected via X-Forwarded-Proto)."""
        proto = request.headers.get("x-forwarded-proto", "https")
        if proto == "http" and request.url.path != "/health":
            url = request.url.replace(scheme="https")
            return RedirectResponse(url=str(url), status_code=301)
        return await call_next(request)

    @app.middleware("http")
    async def www_redirect(request: Request, call_next):
        """Redirect www.oneboardk12.com → oneboardk12.com (301)."""
        host = request.headers.get("host", "")
        if host.startswith("www."):
            url = str(request.url).replace("://www.", "://", 1)
            return RedirectResponse(url=url, status_code=301)
        return await call_next(request)

    @app.middleware("http")
    async def fivexx_alerter(request: Request, call_next):
        """Slack-alert when a route returns 5xx repeatedly within a short window.

        Uses the route template (e.g. "/api/admin/cba/pdf/{cba_pdf_key}") so
        many distinct keys hitting the same broken handler aggregate. Cooldown
        prevents alert spam.
        """
        response = await call_next(request)
        if response.status_code < 500:
            return response
        route = request.scope.get("route")
        route_key = getattr(route, "path", None) or request.url.path
        now = _time.monotonic()
        with _fivexx_lock:
            events = _fivexx_events.setdefault(route_key, collections.deque(maxlen=64))
            events.append(now)
            while events and events[0] < now - _FIVEXX_WINDOW_SECS:
                events.popleft()
            if len(events) >= _FIVEXX_THRESHOLD:
                last = _fivexx_last_alert.get(route_key, 0.0)
                if now - last >= _FIVEXX_COOLDOWN_SECS:
                    _fivexx_last_alert[route_key] = now
                    try:
                        from utils.slack import notify as _slack
                        _slack(
                            f":rotating_light: *5xx burst:* `{route_key}` returned "
                            f"{len(events)} server errors in the last "
                            f"{_FIVEXX_WINDOW_SECS // 60} min."
                        )
                    except Exception as exc:
                        logger.warning("5xx Slack alert failed: %s", exc)
        return response

    @app.exception_handler(Exception)
    async def global_exception_handler(request: Request, exc: Exception):
        logger.error("Unhandled exception on %s: %s", request.url.path, exc, exc_info=True)
        return JSONResponse({"detail": "Internal server error."}, status_code=500)
