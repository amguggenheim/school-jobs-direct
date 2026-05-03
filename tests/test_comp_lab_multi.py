"""Multi-analysis endpoint tests.

POST /api/admin/comp-lab/run-multi runs up to 5 analyses in a single
request, with optional year + experience ranges. When a year range is
given, time-series-capable analyses get a `time_series` chart payload.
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

from web.services import comp_lab  # noqa: E402


# ---------------------------------------------------------------------------
# Module-scoped TestClient (mirrors tests/test_salary_smoke.py pattern)
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def client():
    env_patch = {"ADMIN_API_KEY": "test-multi-key", "BASE_URL": "http://testserver"}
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


@pytest.fixture
def stub_data(monkeypatch):
    """Stub comp_lab DB-touching helpers — same shape as test_comp_lab_audit."""
    def _fake_salary(district, sy, exp, lane):
        lane_bump = {"BA": 0, "MA": 4000, "MA+30": 6000}.get(lane, 2000)
        # Make end years pay more than start years so growth analysis works.
        year_int = 2020
        if sy and "-" in sy:
            try:
                year_int = int(sy.split("-")[1])
            except ValueError:
                year_int = 2020
        return 40_000 + exp * 1_000 + lane_bump + (year_int - 2020) * 500

    monkeypatch.setattr(comp_lab, "_find_school_year", lambda db, n, hint=None: "2024-2025")
    monkeypatch.setattr(
        comp_lab, "_all_school_years_for",
        lambda db, n: [
            "2019-2020", "2020-2021", "2021-2022",
            "2022-2023", "2023-2024", "2024-2025",
        ],
    )
    monkeypatch.setattr(
        comp_lab, "_get_salary_at",
        lambda db, name, sy, exp, lane: (_fake_salary(name, sy, exp, lane), name, sy or "2024-2025", lane),
    )
    monkeypatch.setattr(
        comp_lab, "_max_salary_for",
        lambda db, name, sy, lane=None: _fake_salary(name, sy, 25, lane or "MA"),
    )
    monkeypatch.setattr(comp_lab, "_get_source_url", lambda db, n, sy: None)
    monkeypatch.setattr(
        comp_lab, "_get_district_meta",
        lambda db, n: {"name": n, "county": "", "coli_index": 100, "region": ""},
    )
    monkeypatch.setattr(
        comp_lab, "_get_stipends", lambda db, n, sy: {"nbct": 3000},
    )
    monkeypatch.setattr(
        comp_lab, "_project_lifetime",
        lambda db, n, sy, e, ln, horizon=30: [50000 + i * 1000 for i in range(horizon)],
    )
    # New helpers used by time_to_top and step_value_stagnation.
    monkeypatch.setattr(
        comp_lab, "_years_to_top_for", lambda db, n, sy, lane: 22,
    )
    monkeypatch.setattr(
        comp_lab, "_lane_schedule",
        lambda db, n, sy, lane: {y: 40_000 + y * 1_000 for y in range(0, 26)},
    )
    # No-op correlation footnote (the dedicated test re-stubs).
    monkeypatch.setattr(
        comp_lab, "_correlate_job_postings", lambda db, d, c: None,
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestRunMultiEndpoint:
    """Contract for /api/admin/comp-lab/run-multi."""

    def test_three_analysis_ids_returns_three_results_in_order(self, client, stub_data):
        ids = ["peer_comp_at_point", "top_of_scale", "recruiting_curve_ba0"]
        r = client.post(
            "/api/admin/comp-lab/run-multi",
            headers={"X-Admin-Key": "test-multi-key"},
            json={
                "analysis_ids": ids,
                "district": "Denver Public Schools",
                "peer_set": "denver_metro_large",
                "view": "district",
                "sample_exp_start": 5,
                "sample_exp_end": 5,
                "sample_lane": "MA",
            },
        )
        assert r.status_code == 200, r.text
        data = r.json()
        assert "results" in data
        assert len(data["results"]) == 3
        # Each slot should have a title (not an error)
        for i, slot in enumerate(data["results"]):
            assert "error" not in slot, f"slot {i} ({ids[i]}) errored: {slot}"
            assert slot["title"], f"slot {i} ({ids[i]}) missing title"

    def test_six_analysis_ids_returns_400(self, client, stub_data):
        r = client.post(
            "/api/admin/comp-lab/run-multi",
            headers={"X-Admin-Key": "test-multi-key"},
            json={
                "analysis_ids": [
                    "peer_comp_at_point", "top_of_scale", "recruiting_curve_ba0",
                    "lane_premium", "cola_adjusted", "stipend_gap_matrix",
                ],
                "district": "Denver Public Schools",
                "peer_set": "denver_metro_large",
                "view": "district",
            },
        )
        assert r.status_code in (400, 422), r.text  # 422 = pydantic validation; 400 = service-layer

    def test_year_range_attaches_time_series_to_capable_analyses(self, client, stub_data):
        """When year_start != year_end, peer_comp gets a time_series chart."""
        r = client.post(
            "/api/admin/comp-lab/run-multi",
            headers={"X-Admin-Key": "test-multi-key"},
            json={
                "analysis_ids": ["peer_comp_at_point", "stipend_gap_matrix"],
                "district": "Denver Public Schools",
                "peer_set": "denver_metro_large",
                "view": "district",
                "sample_exp_start": 5, "sample_exp_end": 5,
                "sample_lane": "MA",
                "year_start": "2020-2021",
                "year_end": "2024-2025",
            },
        )
        assert r.status_code == 200, r.text
        results = r.json()["results"]
        peer_comp = results[0]
        assert peer_comp["chart"]["type"] == "time_series"
        assert "x_labels" in peer_comp["chart"]
        assert len(peer_comp["chart"]["x_labels"]) == 5
        assert "series" in peer_comp["chart"]
        # The focal district series must be highlighted.
        focal = [s for s in peer_comp["chart"]["series"] if s.get("highlight")]
        assert len(focal) == 1
        assert focal[0]["label"] == "Denver Public Schools"
        assert len(focal[0]["values"]) == 5

        # stipend_gap_matrix is NOT time-series-capable — keeps bar chart.
        stipend = results[1]
        assert stipend["chart"]["type"] == "bar"


class TestServiceLayerCap:
    """The service function itself enforces the cap independent of pydantic."""

    def test_run_multi_analysis_raises_on_six_ids(self, stub_data):
        from unittest.mock import MagicMock
        with pytest.raises(ValueError, match="max length is 5"):
            comp_lab.run_multi_analysis(
                MagicMock(),
                analysis_ids=[
                    "peer_comp_at_point", "top_of_scale", "recruiting_curve_ba0",
                    "lane_premium", "cola_adjusted", "stipend_gap_matrix",
                ],
                district="Denver Public Schools",
            )
