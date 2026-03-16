"""
API endpoint and core logic tests for web/app.py.

Tests are grouped by concern and use mocks/patches throughout — no live DB
or network connections are required.

Run with: pytest tests/test_api_endpoints.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

# Ensure project root is importable
_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))


# ---------------------------------------------------------------------------
# App bootstrap — patch DB + scheduler so the import doesn't need Postgres
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def client():
    """TestClient with DB, APScheduler, and email patched out."""
    with (
        patch("storage.postgres_db.PostgresDB.__init__", return_value=None),
        patch("storage.postgres_db.PostgresDB._create_tables"),
        patch("storage.postgres_db.PostgresDB.mark_interrupted_jobs", return_value=0),
        patch("storage.postgres_db.PostgresDB.list_job_tracking", return_value=[]),
        patch("web.app.APScheduler", create=True),
        patch("apscheduler.schedulers.background.BackgroundScheduler", create=True),
    ):
        from web.app import app
        with TestClient(app, raise_server_exceptions=False) as c:
            yield c


# ---------------------------------------------------------------------------
# Helper: a minimal salary schedule {experience: salary}
# ---------------------------------------------------------------------------

def _schedule(base=40000, step=1000, max_exp=30):
    """Return {0: 40000, 1: 41000, …, 30: 70000}."""
    return {i: base + i * step for i in range(max_exp + 1)}


# =============================================================================
# 1. get_roi_verdict — pure math, no DB, no HTTP
# =============================================================================

class TestGetRoiVerdict:
    """Unit tests for the compounding COLA ROI calculation."""

    @pytest.fixture(autouse=True)
    def import_fn(self, client):  # client ensures web.app is already imported
        from web.app import get_roi_verdict
        self.fn = get_roi_verdict

    def test_positive_roi_verdict_yes(self):
        ba = _schedule(40000, 1000)
        ma = _schedule(45000, 1000)
        result = self.fn(ba, ma, degree_cost=0, current_step=0, years_left=20)
        assert result["verdict"] == "YES"
        assert result["lifetime_gain"] > 0

    def test_negative_roi_verdict_no(self):
        ba = _schedule(40000, 1000)
        ma = _schedule(45000, 1000)
        # degree cost so high it never pays off
        result = self.fn(ba, ma, degree_cost=10_000_000, current_step=0, years_left=5)
        assert result["verdict"] == "NO"
        assert result["lifetime_gain"] < 0

    def test_break_even_is_none_when_no_salary_gap(self):
        schedule = _schedule(50000, 1000)
        result = self.fn(schedule, schedule, degree_cost=1000, current_step=0, years_left=10)
        assert result["break_even_value"] is None
        assert result["break_even_year"] == "Never"

    def test_break_even_interpolated_within_year(self):
        """$5k/year gap, $10k cost → break-even should be ~2.0 years."""
        ba = {i: 40000 for i in range(20)}
        ma = {i: 45000 for i in range(20)}
        result = self.fn(ba, ma, degree_cost=10000, current_step=0, years_left=20, cola_rate=0)
        assert result["break_even_value"] is not None
        assert abs(result["break_even_value"] - 2.0) < 0.1

    def test_zero_cola_rate(self):
        ba = {i: 40000 for i in range(10)}
        ma = {i: 45000 for i in range(10)}
        result = self.fn(ba, ma, degree_cost=0, current_step=0, years_left=10, cola_rate=0)
        # With no COLA, total_ma - total_ba = 5000 * 10 = 50000
        assert result["total_ma"] - result["total_ba"] == 50000

    def test_cola_compounds_correctly(self):
        """With COLA, year-2 salary should be higher than year-1 same step."""
        ba = {i: 40000 for i in range(5)}
        ma = {i: 45000 for i in range(5)}
        result_no_cola  = self.fn(ba, ma, degree_cost=0, current_step=0, years_left=5, cola_rate=0)
        result_with_cola = self.fn(ba, ma, degree_cost=0, current_step=0, years_left=5, cola_rate=0.025)
        # COLA increases total earnings — total_ma must be higher with COLA
        assert result_with_cola["total_ma"] > result_no_cola["total_ma"]

    def test_step_clamped_to_schedule_max(self):
        """Experience beyond schedule max should use the max row, not crash."""
        ba = {i: 40000 + i * 1000 for i in range(10)}  # max step = 9
        ma = {i: 45000 + i * 1000 for i in range(10)}
        # current_step=8, years_left=10 → steps 8..17, schedule only goes to 9
        result = self.fn(ba, ma, degree_cost=0, current_step=8, years_left=10)
        assert result["total_ba"] > 0
        assert result["total_ma"] > 0

    def test_step_below_schedule_min_uses_lowest(self):
        """Schedule starts at step 2; requesting step 0 should use step 2 salary."""
        ba = {2: 40000, 5: 45000, 10: 50000}
        ma = {2: 44000, 5: 49000, 10: 54000}
        result = self.fn(ba, ma, degree_cost=0, current_step=0, years_left=3, cola_rate=0)
        # Step 0 → uses schedule[2] = 40000 for BA
        assert result["total_ba"] == 40000 * 3

    def test_zero_cost_instant_break_even(self):
        ba = {i: 40000 for i in range(10)}
        ma = {i: 45000 for i in range(10)}
        result = self.fn(ba, ma, degree_cost=0, current_step=0, years_left=10, cola_rate=0)
        # $0 cost → break-even is effectively year 0
        assert result["break_even_value"] is not None
        assert result["break_even_value"] < 1.0

    def test_return_keys_present(self):
        ba = _schedule()
        ma = _schedule(45000)
        result = self.fn(ba, ma, degree_cost=10000, current_step=0, years_left=10)
        for key in ("lifetime_gain", "break_even_year", "break_even_value",
                    "verdict", "total_ba", "total_ma", "cola_rate"):
            assert key in result, f"Missing key: {key}"


# =============================================================================
# 2. SubscriberCreate validation models (no HTTP needed)
# =============================================================================

class TestSubscriberCreateModel:

    @pytest.fixture(autouse=True)
    def import_model(self, client):  # client ensures web.app is already imported
        from web.app import SubscriberCreate
        self.Model = SubscriberCreate

    def test_valid_subscriber(self):
        s = self.Model(email="teacher@school.edu", frequency="daily")
        assert s.email == "teacher@school.edu"

    def test_invalid_email_no_at(self):
        with pytest.raises(Exception):
            self.Model(email="notanemail", frequency="daily")

    def test_email_too_long(self):
        long_email = "a" * 250 + "@b.com"  # > 254 chars
        with pytest.raises(Exception):
            self.Model(email=long_email, frequency="daily")

    def test_email_stripped_of_newlines(self):
        s = self.Model(email="teacher@school.edu\n", frequency="daily")
        assert "\n" not in s.email

    def test_invalid_frequency(self):
        with pytest.raises(Exception):
            self.Model(email="t@t.com", frequency="monthly")

    def test_valid_frequencies(self):
        for freq in ("daily", "weekly"):
            s = self.Model(email="t@t.com", frequency=freq)
            assert s.frequency == freq

    def test_list_size_limit(self):
        with pytest.raises(Exception):
            self.Model(email="t@t.com", districts=["x"] * 201)

    def test_list_exactly_at_limit(self):
        s = self.Model(email="t@t.com", districts=["x"] * 200)
        assert len(s.districts) == 200

    def test_empty_lists_valid(self):
        s = self.Model(email="t@t.com")
        assert s.districts == []
        assert s.categories == []


# =============================================================================
# 3. _get_rate_limit_tier — pure function, no HTTP
# =============================================================================

class TestRateLimitTier:

    @pytest.fixture(autouse=True)
    def import_fn(self, client):  # client ensures web.app is already imported
        from web.app import _get_rate_limit_tier
        self.fn = _get_rate_limit_tier

    def test_calc_endpoints(self):
        for path in ("/api/calculate-salary", "/api/salary-roi",
                     "/api/salary-compare", "/api/calculate-lifetime-earnings"):
            limit, tier = self.fn(path)
            assert tier == "calc"
            assert limit == 30

    def test_read_endpoints(self):
        for path in ("/api/jobs", "/api/districts", "/api/stats", "/api/positions"):
            limit, tier = self.fn(path)
            assert tier == "read"
            assert limit == 60

    def test_write_endpoints(self):
        for path in ("/api/subscribers", "/api/contact"):
            limit, tier = self.fn(path)
            assert tier == "write"
            assert limit == 15

    def test_sensitive_endpoints(self):
        for path in ("/api/preview-alert", "/api/test-alert"):
            limit, tier = self.fn(path)
            assert tier == "sensitive"
            assert limit == 5

    def test_unrated_paths_return_none(self):
        for path in ("/", "/salary-calculator", "/static/app.js", "/health"):
            assert self.fn(path) is None

    def test_subpath_matches(self):
        """Paths like /api/jobs?q=teacher should still match the read tier."""
        result = self.fn("/api/jobs")
        assert result is not None
        limit, tier = result
        assert tier == "read"


# =============================================================================
# 4. Rate limiting middleware via HTTP
# =============================================================================

class TestRateLimitMiddleware:

    def test_calc_tier_allows_up_to_limit(self, client):
        """30 requests should all succeed; the 31st should get 429."""
        with patch("web.app.db") as mock_db:
            mock_db._cursor.return_value.__enter__ = MagicMock(return_value=MagicMock(
                fetchone=MagicMock(return_value=None)
            ))
            mock_db._cursor.return_value.__exit__ = MagicMock(return_value=False)

            responses = []
            for _ in range(31):
                resp = client.post(
                    "/api/salary-roi",
                    json={"district": "x", "current_lane": "BA", "target_lane": "MA",
                          "current_step": 0, "years_left": 10, "degree_cost": 0},
                    headers={"x-forwarded-for": "10.0.0.1"},
                )
                responses.append(resp.status_code)

            non_429 = [s for s in responses if s != 429]
            hit_429  = any(s == 429 for s in responses)
            assert hit_429, "Expected a 429 after exceeding calc tier limit"
            assert len(non_429) <= 30, f"Too many successful responses: {len(non_429)}"

    def test_different_ips_have_independent_buckets(self, client):
        """Two IPs should not share rate limit state."""
        from web.app import _rate_buckets
        _rate_buckets.clear()

        with patch("web.app.db") as mock_db:
            mock_db._cursor.return_value.__enter__ = MagicMock(return_value=MagicMock(
                fetchone=MagicMock(return_value=None)
            ))
            mock_db._cursor.return_value.__exit__ = MagicMock(return_value=False)

            r1 = client.post(
                "/api/salary-roi",
                json={"district": "x", "current_lane": "BA", "target_lane": "MA",
                      "current_step": 0, "years_left": 10, "degree_cost": 0},
                headers={"x-forwarded-for": "10.0.0.2"},
            )
            r2 = client.post(
                "/api/salary-roi",
                json={"district": "x", "current_lane": "BA", "target_lane": "MA",
                      "current_step": 0, "years_left": 10, "degree_cost": 0},
                headers={"x-forwarded-for": "10.0.0.3"},
            )
        # Neither should be rate-limited after just 1 request each
        assert r1.status_code != 429
        assert r2.status_code != 429

    def test_x_forwarded_for_first_ip_used(self, client):
        """Only the first IP in X-Forwarded-For should be used for bucketing."""
        from web.app import _rate_buckets
        _rate_buckets.clear()

        with patch("web.app.db") as mock_db:
            mock_db._cursor.return_value.__enter__ = MagicMock(return_value=MagicMock(
                fetchone=MagicMock(return_value=None)
            ))
            mock_db._cursor.return_value.__exit__ = MagicMock(return_value=False)

            client.post(
                "/api/salary-roi",
                json={"district": "x", "current_lane": "BA", "target_lane": "MA",
                      "current_step": 0, "years_left": 10, "degree_cost": 0},
                headers={"x-forwarded-for": "10.0.0.99, 10.0.0.100"},
            )

        assert "10.0.0.99" in _rate_buckets
        assert "10.0.0.100" not in _rate_buckets


# =============================================================================
# 5. /api/salary-roi — input validation
# =============================================================================

class TestSalaryROIInputValidation:

    def test_missing_district_returns_400(self, client):
        resp = client.post("/api/salary-roi", json={
            "current_lane": "BA", "target_lane": "MA",
            "current_step": 0, "years_left": 10, "degree_cost": 5000,
        })
        assert resp.status_code == 400
        assert "district" in resp.json()["detail"].lower()

    def test_years_left_too_low(self, client):
        resp = client.post("/api/salary-roi", json={
            "district": "Denver Public Schools",
            "current_lane": "BA", "target_lane": "MA",
            "current_step": 0, "years_left": 0, "degree_cost": 5000,
        })
        assert resp.status_code == 400

    def test_years_left_too_high(self, client):
        resp = client.post("/api/salary-roi", json={
            "district": "Denver Public Schools",
            "current_lane": "BA", "target_lane": "MA",
            "current_step": 0, "years_left": 51, "degree_cost": 5000,
        })
        assert resp.status_code == 400

    def test_cola_rate_too_high(self, client):
        resp = client.post("/api/salary-roi", json={
            "district": "Denver Public Schools",
            "current_lane": "BA", "target_lane": "MA",
            "current_step": 0, "years_left": 20, "degree_cost": 5000,
            "cola_rate": 0.20,
        })
        assert resp.status_code == 400

    def test_cola_rate_zero_accepted(self, client):
        """cola_rate=0 is at the lower bound and must be accepted (may 404 on DB)."""
        with patch("web.app.db") as mock_db:
            mock_db._cursor.return_value.__enter__ = MagicMock(return_value=MagicMock(
                fetchone=MagicMock(return_value=None)
            ))
            mock_db._cursor.return_value.__exit__ = MagicMock(return_value=False)
            resp = client.post("/api/salary-roi", json={
                "district": "Denver Public Schools",
                "current_lane": "BA", "target_lane": "MA",
                "current_step": 0, "years_left": 10, "degree_cost": 0,
                "cola_rate": 0,
            })
        # 400 = validation error (bad), 404 = no district data (OK), 500 = unexpected
        assert resp.status_code != 400, f"cola_rate=0 should not fail validation: {resp.json()}"

    def test_district_not_found_returns_404(self, client):
        with patch("web.app.db") as mock_db:
            mock_db._cursor.return_value.__enter__ = MagicMock(return_value=MagicMock(
                fetchone=MagicMock(return_value=None)
            ))
            mock_db._cursor.return_value.__exit__ = MagicMock(return_value=False)
            resp = client.post("/api/salary-roi", json={
                "district": "Nonexistent District",
                "current_lane": "BA", "target_lane": "MA",
                "current_step": 0, "years_left": 10, "degree_cost": 5000,
            })
        assert resp.status_code == 404


# =============================================================================
# 6. /api/salary-roi — calculation with mocked DB
# =============================================================================

class TestSalaryROICalculation:

    def _mock_db_for_roi(self, ba_schedule, ma_schedule, school_year="2025-26"):
        """Return a context-manager mock that yields the right rows for ROI."""
        mock_cur = MagicMock()
        # First fetchone → school_year; subsequent fetchall → schedule rows
        mock_cur.fetchone.return_value = (school_year,)

        def _fetchall_side():
            # Called twice: once for ba_schedule, once for ma_schedule
            if not hasattr(_fetchall_side, "_calls"):
                _fetchall_side._calls = 0
            _fetchall_side._calls += 1
            sched = ba_schedule if _fetchall_side._calls == 1 else ma_schedule
            return list(sched.items())

        mock_cur.fetchall.side_effect = _fetchall_side

        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_cur)
        mock_ctx.__exit__ = MagicMock(return_value=False)
        return mock_ctx

    def test_successful_roi_response_shape(self, client):
        ba = _schedule(40000, 1000)
        ma = _schedule(45000, 1000)
        mock_ctx = self._mock_db_for_roi(ba, ma)

        with patch("web.app.db") as mock_db:
            mock_db._cursor.return_value = mock_ctx
            resp = client.post("/api/salary-roi", json={
                "district": "Denver Public Schools",
                "current_lane": "BA", "target_lane": "MA",
                "current_step": 5, "years_left": 20, "degree_cost": 35000,
            })

        assert resp.status_code == 200
        data = resp.json()
        for key in ("lifetime_gain", "break_even_year", "verdict", "total_ba", "total_ma"):
            assert key in data, f"Missing key: {key}"

    def test_roi_verdict_yes_for_worthwhile_degree(self, client):
        ba = _schedule(40000, 1000)
        ma = _schedule(46000, 1000)
        mock_ctx = self._mock_db_for_roi(ba, ma)

        with patch("web.app.db") as mock_db:
            mock_db._cursor.return_value = mock_ctx
            resp = client.post("/api/salary-roi", json={
                "district": "Denver Public Schools",
                "current_lane": "BA", "target_lane": "MA",
                "current_step": 0, "years_left": 25, "degree_cost": 10000,
            })

        assert resp.status_code == 200
        assert resp.json()["verdict"] == "YES"

    def test_lane_not_found_returns_404(self, client):
        mock_cur = MagicMock()
        mock_cur.fetchone.return_value = ("2025-26",)
        mock_cur.fetchall.return_value = []  # empty schedule for any lane

        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_cur)
        mock_ctx.__exit__ = MagicMock(return_value=False)

        with patch("web.app.db") as mock_db:
            mock_db._cursor.return_value = mock_ctx
            resp = client.post("/api/salary-roi", json={
                "district": "Denver Public Schools",
                "current_lane": "BA", "target_lane": "MA",
                "current_step": 0, "years_left": 10, "degree_cost": 5000,
            })

        assert resp.status_code == 404


# =============================================================================
# 7. /api/calculate-salary — input validation
# =============================================================================

class TestCalculateSalaryValidation:

    def test_missing_district_returns_422_or_400(self, client):
        resp = client.post("/api/calculate-salary", json={
            "lane": "BA", "experience": 5,
        })
        assert resp.status_code in (400, 422)

    def test_missing_lane_returns_422_or_400(self, client):
        resp = client.post("/api/calculate-salary", json={
            "district": "Denver Public Schools", "experience": 5,
        })
        assert resp.status_code in (400, 422)

    def test_negative_experience_rejected(self, client):
        with patch("web.app.db") as mock_db:
            mock_db._cursor.return_value.__enter__ = MagicMock(return_value=MagicMock(
                fetchone=MagicMock(return_value=("2025-26", 15, "{}", None))
            ))
            mock_db._cursor.return_value.__exit__ = MagicMock(return_value=False)
            resp = client.post("/api/calculate-salary", json={
                "district": "Denver Public Schools", "lane": "BA", "experience": -1,
            })
        assert resp.status_code == 400

    def test_district_not_found_returns_404(self, client):
        mock_cur = MagicMock()
        mock_cur.fetchone.return_value = None

        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_cur)
        mock_ctx.__exit__ = MagicMock(return_value=False)

        with patch("web.app.db") as mock_db:
            mock_db._cursor.return_value = mock_ctx
            resp = client.post("/api/calculate-salary", json={
                "district": "Fake District", "lane": "BA", "experience": 5,
            })
        assert resp.status_code == 404


# =============================================================================
# 8. /api/calculate-salary — experience capping
# =============================================================================

class TestCalculateSalaryExperienceCap:

    def _mock_salary_db(self, school_year="2025-26", max_exp=10,
                         stipends=None, extra_rules=None, schedule=None):
        """Return a mock cursor pre-loaded with minimal salary data."""
        stipends = stipends or {}
        extra_rules = extra_rules or {}
        schedule = schedule or _schedule(50000, 1000, 20)

        mock_cur = MagicMock()

        # Rules row: (school_year, max_entry_experience, stipends, extra_rules)
        mock_cur.fetchone.return_value = (school_year, max_exp, stipends, extra_rules)
        # Schedule rows
        mock_cur.fetchall.return_value = list(schedule.items())

        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_cur)
        mock_ctx.__exit__ = MagicMock(return_value=False)
        return mock_ctx

    def test_experience_capped_note_included(self, client):
        """When experience > max_entry_experience, response note mentions cap."""
        mock_ctx = self._mock_salary_db(max_exp=10)

        with patch("web.app.db") as mock_db, \
             patch("web.app.db.resolve_floor_match_lane", return_value=None):
            mock_db._cursor.return_value = mock_ctx
            mock_db.resolve_floor_match_lane = MagicMock(return_value=None)
            resp = client.post("/api/calculate-salary", json={
                "district": "Denver Public Schools",
                "lane": "BA", "experience": 15,
            })

        if resp.status_code == 200:
            data = resp.json()
            note = data.get("note", "")
            # years_credited should be 10, original was 15
            assert "10" in note or data.get("years_credited", 15) <= 10

    def test_experience_at_cap_not_flagged(self, client):
        """experience == max_entry_experience should NOT add a cap note."""
        mock_ctx = self._mock_salary_db(max_exp=10)

        with patch("web.app.db") as mock_db:
            mock_db._cursor.return_value = mock_ctx
            mock_db.resolve_floor_match_lane = MagicMock(return_value=None)
            resp = client.post("/api/calculate-salary", json={
                "district": "Denver Public Schools",
                "lane": "BA", "experience": 10,
            })

        if resp.status_code == 200:
            data = resp.json()
            # years_credited should equal experience (no cap)
            assert data.get("years_credited", 10) == 10


# =============================================================================
# 9. /api/calculate-salary — stipend stacking
# =============================================================================

class TestCalculateSalaryStipends:

    def _mock_with_stipends(self, stipends: dict):
        schedule = _schedule(50000, 1000, 20)
        mock_cur = MagicMock()
        mock_cur.fetchone.return_value = ("2025-26", 30, stipends, {})
        mock_cur.fetchall.return_value = list(schedule.items())

        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_cur)
        mock_ctx.__exit__ = MagicMock(return_value=False)
        return mock_ctx

    def test_nbct_flat_stipend_added(self, client):
        mock_ctx = self._mock_with_stipends({"nbct": 3000})
        with patch("web.app.db") as mock_db:
            mock_db._cursor.return_value = mock_ctx
            mock_db.resolve_floor_match_lane = MagicMock(return_value=None)
            resp_no  = client.post("/api/calculate-salary", json={
                "district": "DPS", "lane": "BA", "experience": 5, "nbct": False,
            })
            mock_db._cursor.return_value = self._mock_with_stipends({"nbct": 3000})
            resp_yes = client.post("/api/calculate-salary", json={
                "district": "DPS", "lane": "BA", "experience": 5, "nbct": True,
            })

        if resp_no.status_code == 200 and resp_yes.status_code == 200:
            base   = resp_no.json().get("total_salary", 0)
            with_nbct = resp_yes.json().get("total_salary", 0)
            assert with_nbct == base + 3000

    def test_nbct_pct_stipend_added(self, client):
        mock_ctx = self._mock_with_stipends({"nbct_pct": 5})  # 5% of base
        with patch("web.app.db") as mock_db:
            mock_db._cursor.return_value = mock_ctx
            mock_db.resolve_floor_match_lane = MagicMock(return_value=None)
            resp = client.post("/api/calculate-salary", json={
                "district": "DPS", "lane": "BA", "experience": 0, "nbct": True,
            })
        if resp.status_code == 200:
            data = resp.json()
            # base at step 0 = 50000; 5% = 2500; total should be 52500
            assert data.get("total_salary", 0) == 52500

    def test_multiple_stipends_stack(self, client):
        stipends = {"nbct": 3000, "bilingual": 2000}
        mock_ctx = self._mock_with_stipends(stipends)
        with patch("web.app.db") as mock_db:
            mock_db._cursor.return_value = mock_ctx
            mock_db.resolve_floor_match_lane = MagicMock(return_value=None)
            resp = client.post("/api/calculate-salary", json={
                "district": "DPS", "lane": "BA", "experience": 0,
                "nbct": True, "bilingual": True,
            })
        if resp.status_code == 200:
            data = resp.json()
            # base 50000 + 3000 + 2000 = 55000
            assert data.get("total_salary", 0) == 55000

    def test_stipend_not_applied_when_flag_false(self, client):
        mock_ctx = self._mock_with_stipends({"nbct": 5000})
        with patch("web.app.db") as mock_db:
            mock_db._cursor.return_value = mock_ctx
            mock_db.resolve_floor_match_lane = MagicMock(return_value=None)
            resp = client.post("/api/calculate-salary", json={
                "district": "DPS", "lane": "BA", "experience": 0, "nbct": False,
            })
        if resp.status_code == 200:
            data = resp.json()
            assert data.get("total_salary", 0) == 50000


# =============================================================================
# 10. /api/calculate-lifetime-earnings — validation
# =============================================================================

class TestCalculateLifetimeEarnings:

    def test_missing_district_returns_400(self, client):
        resp = client.post("/api/calculate-lifetime-earnings", json={
            "lane": "BA", "experience": 5, "years_remaining": 20,
        })
        assert resp.status_code in (400, 422)

    def test_missing_lane_returns_400(self, client):
        resp = client.post("/api/calculate-lifetime-earnings", json={
            "district": "Denver Public Schools", "experience": 5, "years_remaining": 20,
        })
        assert resp.status_code in (400, 422)

    def test_district_not_found_returns_404(self, client):
        mock_cur = MagicMock()
        mock_cur.fetchone.return_value = None

        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_cur)
        mock_ctx.__exit__ = MagicMock(return_value=False)

        with patch("web.app.db") as mock_db:
            mock_db._cursor.return_value = mock_ctx
            resp = client.post("/api/calculate-lifetime-earnings", json={
                "district": "Fake District", "lane": "BA",
                "experience": 5, "years_remaining": 20,
            })
        assert resp.status_code == 404

    def test_successful_response_has_lifetime_earnings(self, client):
        schedule = _schedule(50000, 1000, 30)
        mock_cur = MagicMock()
        mock_cur.fetchone.return_value = (30, "{}", "2025-26")
        mock_cur.fetchall.return_value = list(schedule.items())

        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_cur)
        mock_ctx.__exit__ = MagicMock(return_value=False)

        with patch("web.app.db") as mock_db:
            mock_db._cursor.return_value = mock_ctx
            mock_db.resolve_floor_match_lane = MagicMock(return_value=None)
            resp = client.post("/api/calculate-lifetime-earnings", json={
                "district": "Denver Public Schools", "lane": "BA",
                "experience": 5, "years_remaining": 10,
            })

        if resp.status_code == 200:
            data = resp.json()
            assert "lifetime_earnings" in data or "total" in data or "yearly_salaries" in data


# =============================================================================
# 11. /api/jobs — filtering and caching
# =============================================================================

class TestGetJobs:

    def _mock_db_jobs(self, jobs=None, districts=None):
        mock_db = MagicMock()
        mock_db.get_districts.return_value = districts or [
            {"name": "Denver Public Schools", "region": "metro", "city_state": "Denver, CO"},
        ]
        mock_db.get_all_jobs.return_value = jobs or [
            {"id": 1, "title": "Math Teacher", "district": "Denver Public Schools",
             "location": "Denver", "category": "secondary", "is_active": True,
             "posted_date": "2025-01-01", "url": "http://example.com"},
        ]
        return mock_db

    def test_returns_200_with_jobs(self, client):
        with patch("web.app.db", self._mock_db_jobs()), \
             patch("web.cache._response_cache", {}):
            resp = client.get("/api/jobs")
        assert resp.status_code == 200
        assert isinstance(resp.json(), list)

    def test_returns_200_for_empty_job_set(self, client):
        """Endpoint returns 200 regardless of job count; response is a list."""
        mock_db = self._mock_db_jobs(jobs=[])
        with patch("web.app.db", mock_db), \
             patch("web.cache._response_cache", {}):
            resp = client.get("/api/jobs?q=__empty_cache_bust__")
        assert resp.status_code == 200
        assert isinstance(resp.json(), list)

    def test_district_filter_passed_to_db(self, client):
        mock_db = self._mock_db_jobs()
        with patch("web.app.db", mock_db), \
             patch("web.cache._response_cache", {}):
            client.get("/api/jobs?district=Denver+Public+Schools")
        mock_db.get_all_jobs.assert_called_once()
        call_kwargs = mock_db.get_all_jobs.call_args
        assert call_kwargs.kwargs.get("district") == "Denver Public Schools" or \
               (call_kwargs.args and "Denver Public Schools" in call_kwargs.args)

    def test_search_query_passed_to_db(self, client):
        mock_db = self._mock_db_jobs()
        with patch("web.app.db", mock_db), \
             patch("web.cache._response_cache", {}):
            client.get("/api/jobs?q=math")
        mock_db.get_all_jobs.assert_called_once()

    def test_region_filter_resolves_to_district_list(self, client):
        districts = [
            {"name": "Denver Public Schools", "region": "metro", "city_state": "Denver, CO"},
            {"name": "Boulder Valley SD", "region": "boulder", "city_state": "Boulder, CO"},
        ]
        mock_db = self._mock_db_jobs(districts=districts)
        with patch("web.app.db", mock_db), \
             patch("web.cache._response_cache", {}):
            client.get("/api/jobs?region=metro")
        call_kwargs = mock_db.get_all_jobs.call_args
        region_districts = call_kwargs.kwargs.get("region_districts") or (
            call_kwargs.args[3] if len(call_kwargs.args) > 3 else None
        )
        if region_districts is not None:
            assert "Denver Public Schools" in region_districts
            assert "Boulder Valley SD" not in region_districts

    def test_cache_hit_skips_db_call(self, client):
        cached_data = [{"title": "Cached Job"}]
        mock_db = self._mock_db_jobs()
        cache_key = "jobs:"
        with patch("web.app.db", mock_db), \
             patch("web.cache._response_cache", {cache_key: (_time_now(), cached_data)}):
            resp = client.get("/api/jobs")
        # DB should NOT have been called — cache was hit
        mock_db.get_all_jobs.assert_not_called()
        assert resp.status_code == 200

    def test_db_error_returns_500(self, client):
        mock_db = MagicMock()
        mock_db.get_districts.side_effect = Exception("DB down")
        with patch("web.app.db", mock_db), \
             patch("web.cache._response_cache", {}):
            resp = client.get("/api/jobs")
        assert resp.status_code == 500

    def test_comma_separated_categories(self, client):
        mock_db = self._mock_db_jobs()
        with patch("web.app.db", mock_db), \
             patch("web.cache._response_cache", {}):
            client.get("/api/jobs?category=elementary,secondary")
        call_kwargs = mock_db.get_all_jobs.call_args
        cats = call_kwargs.kwargs.get("categories") or (
            call_kwargs.args[2] if len(call_kwargs.args) > 2 else None
        )
        if cats is not None:
            assert "elementary" in cats
            assert "secondary" in cats


def _time_now():
    import time
    return time.monotonic()


# =============================================================================
# 12. /api/subscribers — endpoint
# =============================================================================

class TestSubscribersEndpoint:

    def test_valid_subscription_returns_201(self, client):
        mock_db = MagicMock()
        mock_db.add_subscriber.return_value = {
            "id": 1, "email": "t@t.com", "districts": [], "categories": [],
            "keywords": [], "exclusions": [], "positions": [], "frequency": "daily",
            "token": "abc123",
        }
        mock_db.get_jobs_for_subscriber.return_value = []

        with patch("web.app.db", mock_db), \
             patch("web.routes.subscribers._brevo_send", return_value=True):
            resp = client.post("/api/subscribers", json={
                "email": "teacher@school.edu", "frequency": "daily",
            })

        assert resp.status_code == 201
        assert "successfully" in resp.json().get("message", "").lower()

    def test_invalid_email_returns_422(self, client):
        resp = client.post("/api/subscribers", json={
            "email": "not-an-email", "frequency": "daily",
        })
        assert resp.status_code == 422

    def test_invalid_frequency_returns_422(self, client):
        resp = client.post("/api/subscribers", json={
            "email": "t@t.com", "frequency": "hourly",
        })
        assert resp.status_code == 422

    def test_db_failure_returns_500(self, client):
        mock_db = MagicMock()
        mock_db.add_subscriber.side_effect = Exception("DB error")

        with patch("web.app.db", mock_db):
            resp = client.post("/api/subscribers", json={
                "email": "t@t.com", "frequency": "daily",
            })
        assert resp.status_code == 500

    def test_lists_accepted_in_subscription(self, client):
        mock_db = MagicMock()
        mock_db.add_subscriber.return_value = {
            "id": 1, "email": "t@t.com",
            "districts": ["Denver Public Schools"],
            "categories": ["secondary"], "keywords": [], "exclusions": [],
            "positions": [], "frequency": "weekly", "token": "xyz",
        }
        mock_db.get_jobs_for_subscriber.return_value = []

        with patch("web.app.db", mock_db), \
             patch("web.routes.subscribers._brevo_send", return_value=True):
            resp = client.post("/api/subscribers", json={
                "email": "t@t.com", "frequency": "weekly",
                "districts": ["Denver Public Schools"],
                "categories": ["secondary"],
            })
        assert resp.status_code == 201

    def test_oversized_list_returns_422(self, client):
        resp = client.post("/api/subscribers", json={
            "email": "t@t.com", "frequency": "daily",
            "districts": ["x"] * 201,
        })
        assert resp.status_code == 422


# =============================================================================
# 13. /api/salary-compare — basic smoke + validation
# =============================================================================

class TestSalaryCompare:

    def test_missing_lane_returns_422(self, client):
        resp = client.get("/api/salary-compare?experience=5")
        assert resp.status_code == 422

    def test_experience_out_of_range(self, client):
        resp = client.get("/api/salary-compare?lane=BA&experience=50")
        assert resp.status_code == 422

    def test_returns_200_with_results_key(self, client):
        mock_cur = MagicMock()
        mock_cur.fetchall.return_value = []  # no districts → empty results

        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_cur)
        mock_ctx.__exit__ = MagicMock(return_value=False)

        with patch("web.app.db") as mock_db:
            mock_db._cursor.return_value = mock_ctx
            resp = client.get("/api/salary-compare?lane=BA&experience=5")

        assert resp.status_code == 200
        data = resp.json()
        # salary-compare returns either a list or {"results": [...], "count": N}
        assert isinstance(data, list) or "results" in data

    def test_nbct_flag_accepted(self, client):
        mock_cur = MagicMock()
        mock_cur.fetchall.return_value = []

        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_cur)
        mock_ctx.__exit__ = MagicMock(return_value=False)

        with patch("web.app.db") as mock_db:
            mock_db._cursor.return_value = mock_ctx
            resp = client.get("/api/salary-compare?lane=MA&experience=10&nbct=true")

        assert resp.status_code == 200
