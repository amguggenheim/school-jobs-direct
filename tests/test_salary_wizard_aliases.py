"""Tests for salary-alias CRUD endpoints and the alias-loading helper.

Targets the alias-related branches of `web/routes/salary_wizard.py` that
the existing `test_salary_wizard.py` doesn't cover.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

_ADMIN_KEY = "test-admin-key-abc123"
HEADERS = {"x-admin-key": _ADMIN_KEY}


@pytest.fixture(scope="module")
def client():
    env_patch = {"ADMIN_API_KEY": _ADMIN_KEY, "BASE_URL": "http://testserver"}
    with (
        patch("storage.postgres_db.PostgresDB.__init__", return_value=None),
        patch("storage.postgres_db.PostgresDB._create_tables"),
        patch("storage.postgres_db.PostgresDB.mark_interrupted_jobs", return_value=0),
        patch("storage.postgres_db.PostgresDB.list_job_tracking", return_value=[]),
        patch("web.app.APScheduler", create=True),
        patch("apscheduler.schedulers.background.BackgroundScheduler", create=True),
        patch.dict(os.environ, env_patch),
    ):
        from web.app import app
        with TestClient(app, raise_server_exceptions=False) as c:
            yield c


def _cursor_ctx():
    cur = MagicMock()
    ctx = MagicMock()
    ctx.__enter__ = lambda s: cur
    ctx.__exit__ = MagicMock(return_value=False)
    return cur, ctx


# ── GET /api/admin/salary-aliases ──────────────────────────────────────────

class TestGetSalaryAliases:
    def test_unauthenticated_returns_403(self, client):
        r = client.get("/api/admin/salary-aliases")
        assert r.status_code in (401, 403)

    def test_returns_alias_dict(self, client):
        r = client.get("/api/admin/salary-aliases", headers=HEADERS)
        assert r.status_code == 200
        body = r.json()
        assert "aliases" in body
        assert isinstance(body["aliases"], dict)


# ── POST /api/admin/salary-aliases ─────────────────────────────────────────

class TestAddSalaryAlias:
    def test_unauthenticated_returns_403(self, client):
        r = client.post("/api/admin/salary-aliases", json={"alias": "a", "canonical": "B"})
        assert r.status_code in (401, 403)

    def test_missing_alias_returns_400(self, client):
        r = client.post(
            "/api/admin/salary-aliases", headers=HEADERS,
            json={"alias": "", "canonical": "Adams 12"},
        )
        assert r.status_code == 400

    def test_missing_canonical_returns_400(self, client):
        r = client.post(
            "/api/admin/salary-aliases", headers=HEADERS,
            json={"alias": "Adams Twelve", "canonical": ""},
        )
        assert r.status_code == 400

    def test_valid_add_persists_in_memory(self, client):
        from web.utils.salary_names import _SALARY_NAME_ALIASES
        # Use a unique key so we can clean up + don't collide with real aliases
        unique_alias = "__test_alias_xyz__"
        if unique_alias in _SALARY_NAME_ALIASES:
            del _SALARY_NAME_ALIASES[unique_alias]

        cur, ctx = _cursor_ctx()
        import web.app as app_mod
        with patch.object(app_mod.db, "_cursor", return_value=ctx):
            r = client.post(
                "/api/admin/salary-aliases", headers=HEADERS,
                json={"alias": unique_alias, "canonical": "Real District"},
            )
        assert r.status_code == 200
        assert r.json() == {"ok": True}
        assert _SALARY_NAME_ALIASES.get(unique_alias) == "Real District"
        # cleanup
        del _SALARY_NAME_ALIASES[unique_alias]

    def test_db_persist_failure_is_swallowed(self, client):
        """A DB insert failure should be logged but the alias still
        persists in memory and the endpoint still returns 200."""
        from web.utils.salary_names import _SALARY_NAME_ALIASES
        unique_alias = "__test_alias_db_fail__"
        if unique_alias in _SALARY_NAME_ALIASES:
            del _SALARY_NAME_ALIASES[unique_alias]

        import web.app as app_mod
        with patch.object(app_mod.db, "_cursor", side_effect=RuntimeError("db down")):
            r = client.post(
                "/api/admin/salary-aliases", headers=HEADERS,
                json={"alias": unique_alias, "canonical": "X"},
            )
        assert r.status_code == 200
        assert _SALARY_NAME_ALIASES.get(unique_alias) == "X"
        del _SALARY_NAME_ALIASES[unique_alias]


# ── DELETE /api/admin/salary-aliases ───────────────────────────────────────

class TestDeleteSalaryAlias:
    def test_unauthenticated_returns_403(self, client):
        r = client.request(
            "DELETE", "/api/admin/salary-aliases",
            json={"alias": "x"},
        )
        assert r.status_code in (401, 403)

    def test_missing_alias_returns_400(self, client):
        r = client.request(
            "DELETE", "/api/admin/salary-aliases",
            headers=HEADERS, json={"alias": ""},
        )
        assert r.status_code == 400

    def test_unknown_alias_returns_404(self, client):
        r = client.request(
            "DELETE", "/api/admin/salary-aliases",
            headers=HEADERS, json={"alias": "__definitely_not_a_real_alias__"},
        )
        assert r.status_code == 404

    def test_valid_delete_removes_from_memory(self, client):
        from web.utils.salary_names import _SALARY_NAME_ALIASES
        unique_alias = "__delete_me_alias__"
        _SALARY_NAME_ALIASES[unique_alias] = "Foo"

        cur, ctx = _cursor_ctx()
        import web.app as app_mod
        with patch.object(app_mod.db, "_cursor", return_value=ctx):
            r = client.request(
                "DELETE", "/api/admin/salary-aliases",
                headers=HEADERS, json={"alias": unique_alias},
            )
        assert r.status_code == 200
        assert unique_alias not in _SALARY_NAME_ALIASES

    def test_db_delete_failure_is_swallowed(self, client):
        from web.utils.salary_names import _SALARY_NAME_ALIASES
        unique_alias = "__delete_db_fail__"
        _SALARY_NAME_ALIASES[unique_alias] = "Foo"

        import web.app as app_mod
        with patch.object(app_mod.db, "_cursor", side_effect=RuntimeError("nope")):
            r = client.request(
                "DELETE", "/api/admin/salary-aliases",
                headers=HEADERS, json={"alias": unique_alias},
            )
        # Still 200 even though DB delete failed
        assert r.status_code == 200
        assert unique_alias not in _SALARY_NAME_ALIASES


# ── _load_aliases_from_db ──────────────────────────────────────────────────

class TestLoadAliasesFromDb:
    def test_loads_rows_into_memory_dict(self):
        from web.routes.salary_wizard import _load_aliases_from_db
        from web.utils.salary_names import _SALARY_NAME_ALIASES

        marker_alias = "__loaded_from_db__"
        # Ensure clean state
        _SALARY_NAME_ALIASES.pop(marker_alias, None)

        cur = MagicMock()
        cur.fetchall.return_value = [(marker_alias, "Loaded District")]
        ctx = MagicMock()
        ctx.__enter__ = lambda s: cur
        ctx.__exit__ = MagicMock(return_value=False)

        import web.app as app_mod
        with patch.object(app_mod.db, "_cursor", return_value=ctx):
            _load_aliases_from_db()

        assert _SALARY_NAME_ALIASES.get(marker_alias) == "Loaded District"
        del _SALARY_NAME_ALIASES[marker_alias]

    def test_does_not_overwrite_existing_in_memory_aliases(self):
        from web.routes.salary_wizard import _load_aliases_from_db
        from web.utils.salary_names import _SALARY_NAME_ALIASES

        key = "__preexisting__"
        _SALARY_NAME_ALIASES[key] = "InMemoryValue"

        cur = MagicMock()
        cur.fetchall.return_value = [(key, "DBValue")]
        ctx = MagicMock()
        ctx.__enter__ = lambda s: cur
        ctx.__exit__ = MagicMock(return_value=False)

        import web.app as app_mod
        with patch.object(app_mod.db, "_cursor", return_value=ctx):
            _load_aliases_from_db()

        assert _SALARY_NAME_ALIASES[key] == "InMemoryValue"
        del _SALARY_NAME_ALIASES[key]

    def test_db_failure_is_swallowed(self):
        from web.routes.salary_wizard import _load_aliases_from_db
        import web.app as app_mod
        with patch.object(app_mod.db, "_cursor", side_effect=RuntimeError("no table")):
            # Should not raise
            _load_aliases_from_db()


# ── Backward-compat shim names ─────────────────────────────────────────────

class TestBackwardCompatShims:
    def test_persist_alias_to_file_calls_db_persist(self):
        from web.routes import salary_wizard as sw
        with patch.object(sw, "_persist_alias_to_db") as mock:
            sw._persist_alias_to_file("a", "B")
        mock.assert_called_once_with("a", "B")

    def test_remove_alias_from_file_calls_db_remove(self):
        from web.routes import salary_wizard as sw
        with patch.object(sw, "_remove_alias_from_db") as mock:
            sw._remove_alias_from_file("a")
        mock.assert_called_once_with("a")
