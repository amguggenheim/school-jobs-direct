"""Shared admin authentication dependency for FastAPI routes.

Usage in route files::

    from web.auth import require_admin

    @router.get("/api/admin/foo")
    async def foo(request: Request, _: None = Depends(require_admin)):
        ...
"""
from __future__ import annotations

import os
import secrets

from fastapi import HTTPException, Request


def require_admin(request: Request) -> None:
    """FastAPI dependency that validates the admin key (header or query param)."""
    key = (
        request.headers.get("x-admin-key", "")
        or request.query_params.get("key", "")
        or request.query_params.get("admin_key", "")
    )
    admin_api_key = os.environ.get("ADMIN_API_KEY", "")
    if not admin_api_key or not secrets.compare_digest(key, admin_api_key):
        raise HTTPException(status_code=403, detail="Invalid admin key.")
