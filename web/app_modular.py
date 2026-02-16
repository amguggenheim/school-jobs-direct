"""
OneBoard K12 - FastAPI Application Entry Point

A clean, modular K-12 school district job board aggregator.

This file is the application entry point - it's intentionally slim (~25 lines).
All business logic lives in services/, routes are in routes/, and middleware
is in middleware.py.

Architecture:
    - Routes: web/routes/*.py (public, wizard, admin, subscription, contact)
    - Services: web/services/*.py (scrape orchestrator, email, validation)
    - Storage: storage/postgres_db.py
    - Scrapers: scrapers/*.py
"""
import logging
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("school_jobs_direct")

# ---------------------------------------------------------------------------
# FastAPI Application
# ---------------------------------------------------------------------------

app = FastAPI(
    title="OneBoard K12",
    description="K-12 school district job board aggregator for Colorado",
    version="1.0.0",
    docs_url="/api/docs",
    redoc_url="/api/redoc",
)

# ---------------------------------------------------------------------------
# Middleware
# ---------------------------------------------------------------------------

from web.middleware import (
    rate_limit_middleware,
    https_redirect_middleware,
    security_headers_middleware,
    request_logging_middleware,
)

app.middleware("http")(rate_limit_middleware)
app.middleware("http")(https_redirect_middleware)
app.middleware("http")(security_headers_middleware)
app.middleware("http")(request_logging_middleware)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # TODO: Restrict in production
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# GZip compression
app.add_middleware(GZipMiddleware, minimum_size=1000)

# ---------------------------------------------------------------------------
# Static Files
# ---------------------------------------------------------------------------

_WEB_DIR = Path(__file__).parent
app.mount("/static", StaticFiles(directory=str(_WEB_DIR / "static")), name="static")

# ---------------------------------------------------------------------------
# Route Registration
# ---------------------------------------------------------------------------

from web.routes import public, wizard, admin, subscription, contact

# Public routes (homepage, job search, districts API)
app.include_router(public.router)

# Salary calculator
app.include_router(wizard.router)

# Admin operations (analytics, scraping, imports)
app.include_router(admin.router)

# Email subscriptions
app.include_router(subscription.router)

# Contact forms and district requests
app.include_router(contact.router)

# ---------------------------------------------------------------------------
# Lifecycle Events
# ---------------------------------------------------------------------------

@app.on_event("startup")
async def startup_event():
    """Initialize scheduled tasks and background jobs."""
    logger.info("OneBoard K12 starting up...")

    # TODO: Initialize scheduler for automated scraping
    # import os
    # if os.environ.get("RUN_SCRAPER", "").lower() == "true":
    #     from web.scheduler import init_scheduler
    #     init_scheduler()

    logger.info("OneBoard K12 ready! 🚀")


@app.on_event("shutdown")
async def shutdown_event():
    """Clean up resources on shutdown."""
    logger.info("OneBoard K12 shutting down...")

    # TODO: Stop scheduler
    # from web.scheduler import stop_scheduler
    # stop_scheduler()

    logger.info("OneBoard K12 stopped.")


# ---------------------------------------------------------------------------
# Exception Handlers
# ---------------------------------------------------------------------------

from fastapi import Request
from fastapi.responses import JSONResponse

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """Catch-all exception handler for unhandled errors."""
    logger.error(f"Unhandled exception: {exc}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error. Please try again later."}
    )


# ---------------------------------------------------------------------------
# Development Server
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "web.app:app",
        host="0.0.0.0",
        port=8000,
        reload=True,
        log_level="info"
    )
