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


def _get_key(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        if token:
            return token
    return (
        request.headers.get("x-admin-key", "")
        or request.query_params.get("key", "")
        or request.query_params.get("admin_key", "")
    )


def get_role(request: Request) -> str:
    """Return 'admin', 'guest', or raise 403."""
    key = _get_key(request)
    admin_api_key = os.environ.get("ADMIN_API_KEY", "")
    guest_api_key = os.environ.get("GUEST_API_KEY", "")
    if admin_api_key and key and secrets.compare_digest(key, admin_api_key):
        return "admin"
    if guest_api_key and key and secrets.compare_digest(key, guest_api_key):
        return "guest"
    raise HTTPException(status_code=403, detail="Invalid admin key.")


def require_admin(request: Request) -> None:
    """FastAPI dependency that validates admin or guest key."""
    get_role(request)


def require_admin_only(request: Request) -> None:
    """FastAPI dependency that requires full admin (not guest)."""
    if get_role(request) != "admin":
        raise HTTPException(status_code=403, detail="Admin access required.")
