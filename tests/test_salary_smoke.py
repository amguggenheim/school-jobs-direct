"""
Salary calculator smoke tests — contract lock for refactoring.

These tests pin the exact response shapes, field names, and calculation
results of all five salary endpoints.  They MUST pass identically before
AND after the salary calculator is extracted from web/app.py into its own
module.  If a test breaks after a move, the refactor introduced a bug.

Run with: pytest tests/test_salary_smoke.py -v

Endpoints covered:
  GET  /api/salary-rules/{district}
  POST /api/calculate-salary
  POST /api/salary-roi
  POST /api/calculate-lifetime-earnings
  GET  /api/salary-compare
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


# ---------------------------------------------------------------------------
# Module-scoped client — DB + scheduler patched, ADMIN_API_KEY set
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def client():
    env_patch = {"ADMIN_API_KEY": "test-smoke-key", "BASE_URL": "http://testserver"}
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


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _cursor_ctx(cur):
    """Wrap a MagicMock cursor in a context manager for db._cursor()."""
    ctx = MagicMock()
    ctx.__enter__ = lambda s: cur
    ctx.__exit__ = MagicMock(return_value=False)
    return ctx


def _schedule(base: int = 50000, step: int = 1000, max_exp: int = 30) -> dict:
    """Build a simple salary schedule: {0: base, 1: base+step, ...}."""
    return {i: base + i * step for i in range(max_exp + 1)}


# =============================================================================
# 1. GET /api/salary-rules/{district} — response shape contract
# =============================================================================

class TestSalaryRulesContract:
    """Lock the exact response shape of /api/salary-rules/{district}."""

    @pytest.fixture(autouse=True)
    def _clear_rate(self):
        import web.app as app_mod
        app_mod._rate_buckets.clear()

    def test_known_district_returns_all_fields(self, client):
        import web.app as app_mod
        cur = MagicMock()
        cur.fetchone.return_value = (
            10,                             # max_entry_experience
            {"nbct": 3000},                 # lane_definitions (actually stipends via JSONB)
            {"sped": 1500},                 # stipends
            "2025-2026",                    # school_year
        )
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.get("/api/salary-rules/Denver Public Schools")

        assert r.status_code == 200
        data = r.json()
        # Exact keys the frontend depends on
        assert "max_entry_experience" in data
        assert "lane_definitions" in data
        assert "stipends" in data
        assert "school_year" in data

    def test_unknown_district_returns_error(self, client):
        """No row found → error response (currently 500 due to broad except)."""
        import web.app as app_mod
        cur = MagicMock()
        cur.fetchone.return_value = None
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.get("/api/salary-rules/Nonexistent District")
        # The endpoint catches HTTPException(404) in a broad except and re-raises
        # as 500. Accept either status code so this test survives the fix.
        assert r.status_code in (404, 500)


# =============================================================================
# 2. POST /api/calculate-salary — full response shape contract
# =============================================================================

class TestCalculateSalaryContract:
    """Pin every field in the calculate-salary response."""

    @pytest.fixture(autouse=True)
    def _clear_rate(self):
        import web.app as app_mod
        app_mod._rate_buckets.clear()

    def _make_cur(self, rules_row, salary_amount):
        """Standard mock: rules row → salary lookup → return salary."""
        cur = MagicMock()
        cur.fetchone.side_effect = [rules_row, (salary_amount,)]
        return cur

    def test_response_shape_all_required_fields(self, client):
        """The response MUST contain these exact keys — frontend depends on them."""
        import web.app as app_mod
        cur = self._make_cur(
            rules_row=(10, {}, "2025-2026", {}),
            salary_amount=55000,
        )
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/calculate-salary", json={
                "district": "Denver Public Schools",
                "experience": 5, "lane": "BA",
            })
        assert r.status_code == 200
        data = r.json()

        required_keys = {
            "district", "school_year", "base_salary", "credited_experience",
            "lane", "stipends", "total_salary", "signon_bonuses",
            "longevity_notes", "longevity_bonuses", "further_incentives_notes",
            "notes",
        }
        assert required_keys.issubset(data.keys()), \
            f"Missing keys: {required_keys - data.keys()}"

    def test_exact_values_simple_case(self, client):
        """No stipends, no cap — base_salary == total_salary."""
        import web.app as app_mod
        cur = self._make_cur(
            rules_row=(15, {}, "2025-2026", {}),
            salary_amount=55000,
        )
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/calculate-salary", json={
                "district": "Test District", "experience": 5, "lane": "BA",
            })
        assert r.status_code == 200
        data = r.json()
        assert data["base_salary"] == 55000
        assert data["total_salary"] == 55000
        assert data["credited_experience"] == 5
        assert data["lane"] == "BA"
        assert data["stipends"] == []
        assert data["notes"] == ""

    def test_experience_cap_applies_correctly(self, client):
        """experience=20, max_entry=10 → credited_experience=10, note mentions cap."""
        import web.app as app_mod
        cur = self._make_cur(
            rules_row=(10, {}, "2025-2026", {}),
            salary_amount=60000,
        )
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/calculate-salary", json={
                "district": "Test District", "experience": 20, "lane": "BA",
            })
        assert r.status_code == 200
        data = r.json()
        assert data["credited_experience"] == 10
        assert "capped" in data["notes"].lower() or "10" in data["notes"]

    def test_nbct_flat_stipend_exact_math(self, client):
        """base=50000 + NBCT=3000 → total=53000."""
        import web.app as app_mod
        cur = self._make_cur(
            rules_row=(None, {"nbct": 3000}, "2025-2026", {}),
            salary_amount=50000,
        )
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/calculate-salary", json={
                "district": "Test District", "experience": 0, "lane": "BA",
                "nbct": True,
            })
        assert r.status_code == 200
        data = r.json()
        assert data["base_salary"] == 50000
        assert data["total_salary"] == 53000
        assert len(data["stipends"]) == 1
        assert data["stipends"][0]["name"] == "NBCT District Bonus"
        assert data["stipends"][0]["amount"] == 3000

    def test_nbct_pct_stipend_exact_math(self, client):
        """base=50000, nbct_pct=5 → pct_amount=int(50000*5/100)=2500, total=52500."""
        import web.app as app_mod
        cur = self._make_cur(
            rules_row=(None, {"nbct_pct": 5}, "2025-2026", {}),
            salary_amount=50000,
        )
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/calculate-salary", json={
                "district": "Test District", "experience": 0, "lane": "BA",
                "nbct": True,
            })
        assert r.status_code == 200
        data = r.json()
        assert data["total_salary"] == 52500

    def test_bilingual_stipend(self, client):
        """base=50000 + bilingual=2000 → total=52000."""
        import web.app as app_mod
        cur = self._make_cur(
            rules_row=(None, {"bilingual": 2000}, "2025-2026", {}),
            salary_amount=50000,
        )
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/calculate-salary", json={
                "district": "Test District", "experience": 0, "lane": "BA",
                "bilingual": True,
            })
        assert r.status_code == 200
        assert r.json()["total_salary"] == 52000

    def test_sped_flat_stipend(self, client):
        """base=50000 + sped=1500 → total=51500."""
        import web.app as app_mod
        cur = self._make_cur(
            rules_row=(None, {"sped": 1500}, "2025-2026", {}),
            salary_amount=50000,
        )
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/calculate-salary", json={
                "district": "Test District", "experience": 0, "lane": "BA",
                "sped": True,
            })
        assert r.status_code == 200
        assert r.json()["total_salary"] == 51500

    def test_sped_pct_stipend(self, client):
        """base=50000, sped_pct=10 → pct_amount=int(50000*10/100)=5000, total=55000."""
        import web.app as app_mod
        cur = self._make_cur(
            rules_row=(None, {"sped_pct": 10}, "2025-2026", {}),
            salary_amount=50000,
        )
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/calculate-salary", json={
                "district": "Test District", "experience": 0, "lane": "BA",
                "sped": True,
            })
        assert r.status_code == 200
        assert r.json()["total_salary"] == 55000

    def test_sped_flat_plus_pct_stack(self, client):
        """base=50000 + sped=1500 + sped_pct=10 → 1500 + 5000 = 6500 → total=56500."""
        import web.app as app_mod
        cur = self._make_cur(
            rules_row=(None, {"sped": 1500, "sped_pct": 10}, "2025-2026", {}),
            salary_amount=50000,
        )
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/calculate-salary", json={
                "district": "Test District", "experience": 0, "lane": "BA",
                "sped": True,
            })
        assert r.status_code == 200
        assert r.json()["total_salary"] == 56500

    def test_hard_to_fill_stipend(self, client):
        """base=50000 + hard_to_fill=4000 → total=54000."""
        import web.app as app_mod
        cur = self._make_cur(
            rules_row=(None, {"hard_to_fill": 4000}, "2025-2026", {}),
            salary_amount=50000,
        )
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/calculate-salary", json={
                "district": "Test District", "experience": 0, "lane": "BA",
                "hard_to_fill": True,
            })
        assert r.status_code == 200
        assert r.json()["total_salary"] == 54000

    def test_all_stipends_stack(self, client):
        """All stipends active: nbct=3000 + bilingual=2000 + sped=1500 + htf=4000.
        base=50000 → total=60500."""
        import web.app as app_mod
        cur = self._make_cur(
            rules_row=(None, {
                "nbct": 3000, "bilingual": 2000,
                "sped": 1500, "hard_to_fill": 4000,
            }, "2025-2026", {}),
            salary_amount=50000,
        )
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/calculate-salary", json={
                "district": "Test District", "experience": 0, "lane": "BA",
                "nbct": True, "bilingual": True, "sped": True,
                "hard_to_fill": True,
            })
        assert r.status_code == 200
        assert r.json()["total_salary"] == 60500

    def test_phd_stipend_in_phd_lane(self, client):
        """PhD lane triggers PhD stipend: base=60000 + phd=2000 → 62000."""
        import web.app as app_mod
        cur = self._make_cur(
            rules_row=(None, {"phd": 2000}, "2025-2026", {}),
            salary_amount=60000,
        )
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/calculate-salary", json={
                "district": "Test District", "experience": 0, "lane": "PhD",
            })
        assert r.status_code == 200
        assert r.json()["total_salary"] == 62000

    def test_signon_bonuses_not_added_to_total(self, client):
        """Sign-on bonuses are listed but NOT added to total_salary."""
        import web.app as app_mod
        cur = self._make_cur(
            rules_row=(None, {"hiring_bonus": 5000}, "2025-2026", {}),
            salary_amount=50000,
        )
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/calculate-salary", json={
                "district": "Test District", "experience": 0, "lane": "BA",
            })
        assert r.status_code == 200
        data = r.json()
        assert data["total_salary"] == 50000  # sign-on NOT added
        assert len(data["signon_bonuses"]) == 1
        assert data["signon_bonuses"][0]["amount"] == 5000

    def test_lane_fallback_phd_to_ma(self, client):
        """PhD requested but not in DB → falls back to MA. Note mentions lane."""
        import web.app as app_mod
        cur = MagicMock()
        cur.fetchone.side_effect = [
            (None, {}, "2025-2026", {}),  # rules
            None,                          # PhD not found
            # Fallback chain: EdD, MA+90, MA+60, MA+45, MA+30, MA+15, MA
            None,  # EdD
            None,  # MA+90
            None,  # MA+60
            None,  # MA+45
            None,  # MA+30
            None,  # MA+15
            (65000,),  # MA found
        ]
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/calculate-salary", json={
                "district": "Test District", "experience": 0, "lane": "PhD",
            })
        assert r.status_code == 200
        data = r.json()
        assert data["lane"] == "MA"
        assert data["base_salary"] == 65000
        assert "MA" in data["notes"]

    def test_no_rules_falls_back_to_schedule_year(self, client):
        """No salary_rules row → uses salary_schedules school_year."""
        import web.app as app_mod
        cur = MagicMock()
        cur.fetchone.side_effect = [
            None,            # no salary_rules
            ("2024-2025",),  # school_year from salary_schedules
            (48000,),        # salary amount
        ]
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/calculate-salary", json={
                "district": "Test District", "experience": 0, "lane": "BA",
            })
        assert r.status_code == 200
        data = r.json()
        assert data["school_year"] == "2024-2025"
        assert data["base_salary"] == 48000

    def test_step_band_conversion(self, client):
        """Districts like BVSD: experience_to_step maps 8-14 yrs → step 1."""
        import web.app as app_mod
        extra_rules = {
            "experience_to_step": [
                {"min": 0, "max": 7, "step": 0},
                {"min": 8, "max": 14, "step": 1},
                {"min": 15, "max": 21, "step": 2},
                {"min": 22, "max": 999, "step": 3},
            ]
        }
        cur = MagicMock()
        cur.fetchone.side_effect = [
            (None, {}, "2025-2026", extra_rules),  # rules — no max_exp
            (55000,),  # salary for step 1 (experience 10 maps to step 1)
        ]
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/calculate-salary", json={
                "district": "Boulder Valley SD", "experience": 10, "lane": "BA",
            })
        assert r.status_code == 200
        data = r.json()
        # credited_experience should be years (10), not the converted step number (1)
        assert data["credited_experience"] == 10

    def test_cherry_creek_hard_to_hire_note(self, client):
        """Cherry Creek gets a special hard-to-hire note."""
        import web.app as app_mod
        cur = self._make_cur(
            rules_row=(10, {}, "2025-2026", {}),
            salary_amount=55000,
        )
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/calculate-salary", json={
                "district": "Cherry Creek School District",
                "experience": 5, "lane": "BA",
            })
        assert r.status_code == 200
        assert "hard-to-hire" in r.json()["notes"].lower()


# =============================================================================
# 3. POST /api/salary-roi — response shape contract
# =============================================================================

class TestSalaryRoiContract:
    """Pin the salary-roi response shape and exact ROI math."""

    @pytest.fixture(autouse=True)
    def _clear_rate(self):
        import web.app as app_mod
        app_mod._rate_buckets.clear()

    def test_response_shape_all_fields(self, client):
        """Pin every key the frontend reads."""
        import web.app as app_mod
        ba = _schedule(45000, 1000, 30)
        ma = _schedule(50000, 1000, 30)

        cur = MagicMock()
        cur.fetchone.return_value = ("2025-2026",)
        cur.fetchall.side_effect = [
            list(ba.items()),  # current lane schedule
            list(ma.items()),  # target lane schedule
        ]
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/salary-roi", json={
                "district": "Denver Public Schools",
                "current_lane": "BA", "target_lane": "MA",
                "current_step": 5, "years_left": 20,
                "degree_cost": 30000, "cola_rate": 0.025,
            })
        assert r.status_code == 200
        data = r.json()

        required_keys = {
            "lifetime_gain", "break_even_year", "break_even_value",
            "verdict", "total_ba", "total_ma", "cola_rate",
            "district", "current_lane", "target_lane", "school_year",
            "degree_cost", "years_left",
        }
        assert required_keys.issubset(data.keys()), \
            f"Missing keys: {required_keys - data.keys()}"

    def test_positive_roi_returns_yes(self, client):
        """When MA earnings - BA earnings > degree_cost → verdict=YES."""
        import web.app as app_mod
        ba = _schedule(45000, 1000, 30)
        ma = _schedule(55000, 1000, 30)  # 10k/yr gap

        cur = MagicMock()
        cur.fetchone.return_value = ("2025-2026",)
        cur.fetchall.side_effect = [
            list(ba.items()),
            list(ma.items()),
        ]
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/salary-roi", json={
                "district": "DPS", "current_lane": "BA", "target_lane": "MA",
                "current_step": 0, "years_left": 20, "degree_cost": 30000,
            })
        assert r.status_code == 200
        data = r.json()
        assert data["verdict"] == "YES"
        assert data["lifetime_gain"] > 0
        assert data["break_even_value"] is not None

    def test_negative_roi_returns_no(self, client):
        """Huge degree cost, short career → verdict=NO."""
        import web.app as app_mod
        ba = _schedule(45000, 1000, 30)
        ma = _schedule(46000, 1000, 30)

        cur = MagicMock()
        cur.fetchone.return_value = ("2025-2026",)
        cur.fetchall.side_effect = [
            list(ba.items()),
            list(ma.items()),
        ]
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/salary-roi", json={
                "district": "DPS", "current_lane": "BA", "target_lane": "MA",
                "current_step": 0, "years_left": 3, "degree_cost": 500000,
            })
        assert r.status_code == 200
        assert r.json()["verdict"] == "NO"

    def test_zero_cola_no_compounding(self, client):
        """With cola_rate=0, total_ba and total_ma are pure sums."""
        import web.app as app_mod
        ba = {0: 40000}  # only step 0
        ma = {0: 45000}

        cur = MagicMock()
        cur.fetchone.return_value = ("2025-2026",)
        cur.fetchall.side_effect = [
            list(ba.items()),
            list(ma.items()),
        ]
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/salary-roi", json={
                "district": "DPS", "current_lane": "BA", "target_lane": "MA",
                "current_step": 0, "years_left": 1, "degree_cost": 0,
                "cola_rate": 0.0,
            })
        assert r.status_code == 200
        data = r.json()
        assert data["total_ba"] == 40000
        assert data["total_ma"] == 45000
        assert data["lifetime_gain"] == 5000

    def test_missing_district_returns_400(self, client):
        r = client.post("/api/salary-roi", json={
            "current_lane": "BA", "target_lane": "MA",
            "current_step": 0, "years_left": 20,
        })
        assert r.status_code in (400, 422)

    def test_years_left_out_of_range(self, client):
        r = client.post("/api/salary-roi", json={
            "district": "DPS", "current_lane": "BA", "target_lane": "MA",
            "current_step": 0, "years_left": 0,
        })
        assert r.status_code in (400, 422)

    def test_district_not_found_returns_404(self, client):
        import web.app as app_mod
        cur = MagicMock()
        cur.fetchone.return_value = None  # no school year found
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/salary-roi", json={
                "district": "Nonexistent", "current_lane": "BA",
                "target_lane": "MA", "current_step": 0, "years_left": 20,
            })
        assert r.status_code == 404


# =============================================================================
# 4. POST /api/calculate-lifetime-earnings — response shape contract
# =============================================================================

class TestLifetimeEarningsContract:
    """Pin the lifetime-earnings response shape and math."""

    @pytest.fixture(autouse=True)
    def _clear_rate(self):
        import web.app as app_mod
        app_mod._rate_buckets.clear()

    def test_response_shape_all_fields(self, client):
        import web.app as app_mod
        schedule = _schedule(50000, 1000, 30)
        cur = MagicMock()
        cur.fetchone.return_value = (30, {}, "2025-2026", {})  # rules
        cur.fetchall.return_value = list(schedule.items())

        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/calculate-lifetime-earnings", json={
                "district": "Denver Public Schools", "lane": "BA",
                "experience": 5, "years_remaining": 10,
            })
        assert r.status_code == 200
        data = r.json()

        required_keys = {
            "district", "lane", "current_experience",
            "years_remaining", "lifetime_earnings", "school_year",
        }
        assert required_keys.issubset(data.keys()), \
            f"Missing keys: {required_keys - data.keys()}"

    def test_exact_lifetime_no_stipends(self, client):
        """10 years at flat 50000/yr → lifetime=500000."""
        import web.app as app_mod
        schedule = {i: 50000 for i in range(31)}  # flat salary
        cur = MagicMock()
        cur.fetchone.return_value = (None, {}, "2025-2026", {})
        cur.fetchall.return_value = list(schedule.items())

        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/calculate-lifetime-earnings", json={
                "district": "Test", "lane": "BA",
                "experience": 0, "years_remaining": 10,
            })
        assert r.status_code == 200
        assert r.json()["lifetime_earnings"] == 500000

    def test_lifetime_with_step_increases(self, client):
        """5 years, starting at step 0: 50000+51000+52000+53000+54000 = 260000."""
        import web.app as app_mod
        schedule = _schedule(50000, 1000, 30)
        cur = MagicMock()
        cur.fetchone.return_value = (None, {}, "2025-2026", {})
        cur.fetchall.return_value = list(schedule.items())

        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/calculate-lifetime-earnings", json={
                "district": "Test", "lane": "BA",
                "experience": 0, "years_remaining": 5,
            })
        assert r.status_code == 200
        assert r.json()["lifetime_earnings"] == 260000

    def test_lifetime_with_nbct_stipend(self, client):
        """5 years flat 50000 + nbct=3000/yr → 5*(50000+3000)=265000."""
        import web.app as app_mod
        schedule = {i: 50000 for i in range(31)}
        cur = MagicMock()
        cur.fetchone.return_value = (None, {"nbct": 3000}, "2025-2026", {})
        cur.fetchall.return_value = list(schedule.items())

        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/calculate-lifetime-earnings", json={
                "district": "Test", "lane": "BA",
                "experience": 0, "years_remaining": 5, "nbct": True,
            })
        assert r.status_code == 200
        assert r.json()["lifetime_earnings"] == 265000

    def test_lifetime_clamped_at_max_step(self, client):
        """Schedule goes to step 5, but experience goes past — salary clamps."""
        import web.app as app_mod
        # schedule: 0=50000, 1=51000, ..., 5=55000
        schedule = _schedule(50000, 1000, 5)
        cur = MagicMock()
        cur.fetchone.return_value = (None, {}, "2025-2026", {})
        cur.fetchall.return_value = list(schedule.items())

        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/calculate-lifetime-earnings", json={
                "district": "Test", "lane": "BA",
                "experience": 4, "years_remaining": 5,
            })
        assert r.status_code == 200
        # years: 54000 + 55000 + 55000 + 55000 + 55000 = 274000
        assert r.json()["lifetime_earnings"] == 274000

    def test_missing_district_returns_400(self, client):
        r = client.post("/api/calculate-lifetime-earnings", json={
            "lane": "BA", "experience": 0, "years_remaining": 10,
        })
        assert r.status_code in (400, 422)

    def test_missing_lane_returns_400(self, client):
        r = client.post("/api/calculate-lifetime-earnings", json={
            "district": "DPS", "experience": 0, "years_remaining": 10,
        })
        assert r.status_code in (400, 422)

    def test_district_not_found_returns_404(self, client):
        import web.app as app_mod
        cur = MagicMock()
        cur.fetchone.return_value = None
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.post("/api/calculate-lifetime-earnings", json={
                "district": "Nonexistent", "lane": "BA",
                "experience": 0, "years_remaining": 10,
            })
        assert r.status_code == 404


# =============================================================================
# 5. GET /api/salary-compare — response shape contract
# =============================================================================

class TestSalaryCompareContract:
    """Pin the salary-compare response shape."""

    @pytest.fixture(autouse=True)
    def _clear_rate(self):
        import web.app as app_mod
        app_mod._rate_buckets.clear()

    def test_empty_db_returns_empty_results(self, client):
        import web.app as app_mod
        cur = MagicMock()
        cur.fetchall.return_value = []  # no districts
        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.get("/api/salary-compare?lane=BA&experience=5")
        assert r.status_code == 200
        data = r.json()
        assert data["results"] == []
        assert data["count"] == 0

    def test_single_district_response_shape(self, client):
        """Pin every field in a salary-compare result entry."""
        import web.app as app_mod
        cur = MagicMock()
        # fetchall for DISTINCT ON districts query
        cur.fetchall.return_value = [
            ("Denver Public Schools", 10, {"nbct": 3000}, "2025-2026", {}),
        ]
        # fetchone for per-district salary lookup
        cur.fetchone.return_value = (55000,)

        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.get("/api/salary-compare?lane=BA&experience=5")

        assert r.status_code == 200
        data = r.json()
        assert data["count"] == 1
        entry = data["results"][0]

        required_keys = {
            "district", "school_year", "base_salary", "total_salary",
            "credited_experience", "lane", "stipends_applied",
            "stipends_available", "signon_bonuses",
            "longevity_notes", "longevity_bonuses",
            "further_incentives_notes", "notes",
        }
        assert required_keys.issubset(entry.keys()), \
            f"Missing keys: {required_keys - entry.keys()}"

    def test_compare_applies_nbct_when_flagged(self, client):
        """salary-compare with nbct=true adds NBCT to total."""
        import web.app as app_mod
        cur = MagicMock()
        cur.fetchall.return_value = [
            ("DPS", None, {"nbct": 3000}, "2025-2026", {}),
        ]
        cur.fetchone.return_value = (50000,)

        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.get("/api/salary-compare?lane=BA&experience=0&nbct=true")

        assert r.status_code == 200
        data = r.json()
        assert data["count"] == 1
        assert data["results"][0]["total_salary"] == 53000

    def test_compare_sorted_by_total_descending(self, client):
        """Results must be sorted by total_salary descending."""
        import web.app as app_mod
        cur = MagicMock()
        cur.fetchall.return_value = [
            ("Low District", None, {}, "2025-2026", {}),
            ("High District", None, {}, "2025-2026", {}),
        ]
        # Alternate: Low gets 40000, High gets 60000
        cur.fetchone.side_effect = [(40000,), (60000,)]

        with patch.object(app_mod.db, "_cursor", return_value=_cursor_ctx(cur)):
            r = client.get("/api/salary-compare?lane=BA&experience=0")

        assert r.status_code == 200
        results = r.json()["results"]
        assert len(results) == 2
        assert results[0]["total_salary"] >= results[1]["total_salary"]

    def test_missing_lane_returns_422(self, client):
        r = client.get("/api/salary-compare?experience=5")
        assert r.status_code == 422
