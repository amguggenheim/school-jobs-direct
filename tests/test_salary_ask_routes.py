"""Tests for POST /api/salary-ask — the natural-language salary chatbot.

Gemini is always mocked via `_extract_salary_params`. These tests verify:
  - Input validation (empty / too long)
  - Missing-district path (400 with explanation)
  - Unknown-district path (404)
  - Ambiguous-district path (200 + disambiguation)
  - Happy path delegates to calculate_salary and wraps the result
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

_ADMIN_KEY = "test-admin-key-abc123"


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


def _extracted(district="Jefferson County Public Schools", **overrides):
    """Factory for the dict shape `_extract_salary_params` returns."""
    base = {
        "district": district,
        "experience": 5,
        "lane": "MA",
        "credits": None,
        "nbct": False,
        "bilingual": False,
        "sped": False,
        "hard_to_fill": False,
        "explanation": "5-year MA teacher in Jeffco",
    }
    base.update(overrides)
    return base


class TestInputValidation:
    @pytest.fixture(autouse=True)
    def _clear_rate(self):
        from web.middleware import _rate_buckets
        _rate_buckets.clear()

    def test_empty_question_rejected(self, client):
        r = client.post("/api/salary-ask", json={"question": ""})
        assert r.status_code == 422  # pydantic validation error

    def test_question_too_long_rejected(self, client):
        r = client.post("/api/salary-ask", json={"question": "x" * 501})
        assert r.status_code == 422

    def test_missing_question_field_rejected(self, client):
        r = client.post("/api/salary-ask", json={})
        assert r.status_code == 422


class TestDistrictResolution:
    @pytest.fixture(autouse=True)
    def _clear_rate(self):
        from web.middleware import _rate_buckets
        _rate_buckets.clear()

    def test_empty_district_from_extraction_returns_400(self, client):
        """Gemini couldn't find a district — must ask user for one, not crash."""
        with patch(
            "web.routes.salary._extract_salary_params",
            return_value=_extracted(district="", explanation="Not a salary question."),
        ):
            r = client.post("/api/salary-ask", json={"question": "what is 2+2?"})
        assert r.status_code == 400
        assert "district" in r.json()["detail"].lower() or "salary" in r.json()["detail"].lower()

    def test_unknown_district_returns_404(self, client):
        import web.app as app_mod
        with (
            patch("web.routes.salary._extract_salary_params",
                  return_value=_extracted(district="Hogwarts")),
            patch.object(app_mod.db, "fuzzy_match_district", return_value=[]),
        ):
            r = client.post("/api/salary-ask", json={"question": "Hogwarts teacher pay?"})
        assert r.status_code == 404
        assert "Hogwarts" in r.json()["detail"]

    def test_ambiguous_district_returns_disambiguation_not_calc(self, client):
        """Two+ matches → 200 with disambiguation, no calculate_salary call."""
        import web.app as app_mod
        with (
            patch("web.routes.salary._extract_salary_params",
                  return_value=_extracted(district="Adams")),
            patch.object(app_mod.db, "fuzzy_match_district",
                         return_value=["Adams 12 Five Star Schools", "Adams 14"]),
            patch("web.routes.salary.calculate_salary") as calc_mock,
        ):
            r = client.post("/api/salary-ask", json={"question": "Adams teacher pay?"})
        assert r.status_code == 200
        body = r.json()
        assert "disambiguation" in body
        assert body["disambiguation"]["input"] == "Adams"
        assert body["disambiguation"]["matches"] == ["Adams 12 Five Star Schools", "Adams 14"]
        # Critical: calculate_salary must NOT be called when ambiguous.
        calc_mock.assert_not_called()


class TestHappyPath:
    @pytest.fixture(autouse=True)
    def _clear_rate(self):
        from web.middleware import _rate_buckets
        _rate_buckets.clear()

    def test_single_match_calls_calculate_salary_with_resolved_name(self, client):
        """Unambiguous fuzzy match must overwrite the user's fragment
        with the canonical district name before calling the calculator."""
        import web.app as app_mod

        canonical = "Jefferson County Public Schools"
        calc_result = {
            "district": canonical,
            "school_year": "2025-2026",
            "base_salary": 65000,
            "total_salary": 65000,
            "credited_experience": 5,
            "lane": "MA",
            "stipends": [],
            "signon_bonuses": [],
            "notes": "",
            "coli_index": 100,
            "coli_county": "Jefferson",
            "adjusted_salary": 65000,
            "no_cba": False,
            "max_salary_in_lane": None,
            "longevity_notes": "",
            "longevity_bonuses": [],
            "further_incentives_notes": "",
        }

        captured = {}
        def _capture(body):
            captured["body"] = body
            return calc_result

        with (
            patch("web.routes.salary._extract_salary_params",
                  return_value=_extracted(district="Jeffco")),
            patch.object(app_mod.db, "fuzzy_match_district", return_value=[canonical]),
            patch("web.routes.salary.calculate_salary", side_effect=_capture),
        ):
            r = client.post("/api/salary-ask", json={"question": "5-year MA in Jeffco?"})

        assert r.status_code == 200
        body = r.json()
        assert body["extracted"]["district"] == canonical, (
            "extracted district should be rewritten to canonical name"
        )
        assert body["result"] == calc_result
        # The SalaryCalcRequest passed to calculate_salary must carry the canonical name,
        # not the user's fragment ("Jeffco").
        assert captured["body"].district == canonical
        assert captured["body"].experience == 5
        assert captured["body"].lane == "MA"

    def test_stipend_flags_forwarded_to_calculator(self, client):
        """NBCT / bilingual / sped / hard_to_fill flags must flow through."""
        import web.app as app_mod
        canonical = "Denver Public Schools"
        captured = {}

        with (
            patch("web.routes.salary._extract_salary_params",
                  return_value=_extracted(
                      district="DPS", nbct=True, bilingual=True, sped=False,
                      hard_to_fill=True, credits=30, lane="MA+30")),
            patch.object(app_mod.db, "fuzzy_match_district", return_value=[canonical]),
            patch("web.routes.salary.calculate_salary",
                  side_effect=lambda b: captured.setdefault("body", b) or {"district": canonical}),
        ):
            r = client.post("/api/salary-ask", json={"question": "NBCT bilingual DPS"})

        assert r.status_code == 200
        body_sent = captured["body"]
        assert body_sent.nbct is True
        assert body_sent.bilingual is True
        assert body_sent.sped is False
        assert body_sent.hard_to_fill is True
        assert body_sent.credits == 30
        assert body_sent.lane == "MA+30"
