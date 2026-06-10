"""Auth rejection tests — verify all admin routes reject unauthenticated requests.

Parametrized test that loops over every admin route, confirms it returns 401/403
without the ADMIN_API_KEY header. Uses TestClient pattern from test_app_routes.py.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

_ADMIN_KEY = "test-admin-key-abc123"


@pytest.fixture(scope="module")
def client():
    """TestClient with DB + scheduler patched."""
    env_patch = {"ADMIN_API_KEY": _ADMIN_KEY, "BASE_URL": "http://testserver"}
    with (
        patch("storage.postgres_db.PostgresDB.__init__", return_value=None),
        patch("storage.postgres_db.PostgresDB._create_tables"),
        patch("storage.postgres_db.PostgresDB.mark_interrupted_jobs", return_value=0),
        patch("storage.postgres_db.PostgresDB.list_job_tracking", return_value=[]),
        patch("web.app.APScheduler", create=True),
        patch.dict(os.environ, env_patch),
    ):
        from web.app import app
        with TestClient(app, raise_server_exceptions=False) as c:
            yield c


class TestAuthRejection:
    """Verify all admin routes reject requests without valid API key."""

    @pytest.mark.parametrize("path,method", [
        ("/api/admin/worker-status", "get"),
        ("/api/admin/send-stats-email", "post"),
        ("/api/admin/send-personal-slack", "post"),
        ("/api/admin/send-charter-alert", "post"),
        ("/api/admin/salary-export", "get"),
        ("/api/admin/salary-coverage", "get"),
    ])
    def test_admin_route_rejects_missing_key(self, client, path, method):
        """Admin routes should reject requests without API key."""
        func = getattr(client, method)
        response = func(path)
        assert response.status_code in (401, 403), f"{method.upper()} {path} did not reject"

    @pytest.mark.parametrize("path,method", [
        ("/api/admin/worker-status", "get"),
        ("/api/admin/send-stats-email", "post"),
        ("/api/admin/salary-export", "get"),
    ])
    def test_admin_route_rejects_invalid_key(self, client, path, method):
        """Admin routes should reject invalid API keys."""
        func = getattr(client, method)
        response = func(path, headers={"x-admin-key": "wrong-key"})
        assert response.status_code in (401, 403), f"{method.upper()} {path} accepted invalid key"

