"""
Dependency Injection Container for FastAPI routes.

Provides singleton instances of services and resources to route handlers.
This centralizes initialization and makes testing easier (can inject mocks).
"""
import os
from pathlib import Path
from typing import Generator

from storage.postgres_db import PostgresDB
from web.services.scrape_orchestrator import ScrapeOrchestrator
from web.services.email_service import EmailService

# ---------------------------------------------------------------------------
# Singletons initialized at module load
# ---------------------------------------------------------------------------

# Project root for path resolution
_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)

# Database connection
DATABASE_URL = os.environ.get("DATABASE_URL", "")
_db_instance = PostgresDB(DATABASE_URL)

# Scrape orchestrator
_orchestrator_instance = ScrapeOrchestrator(_db_instance, Path(_PROJECT_ROOT))

# Email service
_email_service_instance = EmailService()


# ---------------------------------------------------------------------------
# Dependency Providers (used with FastAPI Depends)
# ---------------------------------------------------------------------------

def get_db() -> PostgresDB:
    """
    Provide database instance to routes.

    Usage:
        @router.get("/api/jobs")
        async def get_jobs(db: PostgresDB = Depends(get_db)):
            return db.get_jobs()
    """
    return _db_instance


def get_orchestrator() -> ScrapeOrchestrator:
    """
    Provide scrape orchestrator to admin routes.

    Usage:
        @router.post("/api/admin/trigger-scrape")
        async def trigger_scrape(
            orchestrator: ScrapeOrchestrator = Depends(get_orchestrator)
        ):
            orchestrator.run_scrape()
    """
    return _orchestrator_instance


def get_email_service() -> EmailService:
    """
    Provide email service to routes.

    Usage:
        @router.post("/api/test-email")
        async def test_email(
            email_service: EmailService = Depends(get_email_service)
        ):
            email_service.send_html_email(...)
    """
    return _email_service_instance


def get_project_root() -> Path:
    """
    Provide project root path.

    Usage:
        @router.get("/some-path")
        async def handler(root: Path = Depends(get_project_root)):
            config_path = root / "config" / "settings.yaml"
    """
    return Path(_PROJECT_ROOT)


# ---------------------------------------------------------------------------
# Admin Authentication Dependency
# ---------------------------------------------------------------------------

def verify_admin_key(x_admin_key: str | None = None) -> str:
    """
    Verify admin API key from header.

    Usage:
        @router.post("/api/admin/secure-endpoint")
        async def secure_endpoint(
            admin_key: str = Depends(verify_admin_key)
        ):
            # Only reaches here if key is valid
            return {"status": "authorized"}

    Raises:
        HTTPException(403): If key is missing or invalid
    """
    import secrets
    from fastapi import HTTPException, Header

    admin_api_key = os.environ.get("ADMIN_API_KEY")
    if not admin_api_key:
        raise HTTPException(
            status_code=403,
            detail="Admin API not configured"
        )

    if not x_admin_key:
        raise HTTPException(
            status_code=403,
            detail="Missing X-Admin-Key header"
        )

    if not secrets.compare_digest(x_admin_key, admin_api_key):
        raise HTTPException(
            status_code=403,
            detail="Invalid admin key"
        )

    return x_admin_key
