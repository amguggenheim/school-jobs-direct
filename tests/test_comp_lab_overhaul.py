"""Tests for the Comp Lab content overhaul.

Covers:
  - Drops: internal_equity, step_compression
  - Adds: total_comp_snapshot, time_to_top, step_value_stagnation, cost_of_parity
  - Reframes: lifetime_ladder (CPI + peer-median gap), stipend_gap_matrix (base caveat)
  - `needs: list[str]` on every analysis
  - `hr_only: True` on cost_of_parity
  - default year_start = year_end - 3 in the multi route
  - _correlate_job_postings: COUNT(*)-based no-causality footnote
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

from web.services import comp_lab  # noqa: E402


# ---------------------------------------------------------------------------
# Catalog membership invariants — drops + adds
# ---------------------------------------------------------------------------

class TestCatalogMembership:
    """The dropdown is the user-facing contract; assert the deltas explicitly."""

    def test_internal_equity_dropped_from_catalog(self):
        ids = {a["id"] for a in comp_lab.ANALYSIS_CATALOG}
        assert "internal_equity" not in ids

    def test_internal_equity_dropped_from_dispatch(self):
        assert "internal_equity" not in comp_lab.ANALYSIS_RUNNERS

    def test_step_compression_dropped_from_catalog(self):
        ids = {a["id"] for a in comp_lab.ANALYSIS_CATALOG}
        assert "step_compression" not in ids

    def test_step_compression_dropped_from_dispatch(self):
        assert "step_compression" not in comp_lab.ANALYSIS_RUNNERS

    def test_step_value_stagnation_added(self):
        ids = {a["id"] for a in comp_lab.ANALYSIS_CATALOG}
        assert "step_value_stagnation" in ids
        assert "step_value_stagnation" in comp_lab.ANALYSIS_RUNNERS

    def test_total_comp_snapshot_added(self):
        ids = {a["id"] for a in comp_lab.ANALYSIS_CATALOG}
        assert "total_comp_snapshot" in ids
        assert "total_comp_snapshot" in comp_lab.ANALYSIS_RUNNERS

    def test_time_to_top_added(self):
        ids = {a["id"] for a in comp_lab.ANALYSIS_CATALOG}
        assert "time_to_top" in ids
        assert "time_to_top" in comp_lab.ANALYSIS_RUNNERS

    def test_cost_of_parity_added(self):
        ids = {a["id"] for a in comp_lab.ANALYSIS_CATALOG}
        assert "cost_of_parity" in ids
        assert "cost_of_parity" in comp_lab.ANALYSIS_RUNNERS


# ---------------------------------------------------------------------------
# Per-analysis declarations
# ---------------------------------------------------------------------------

class TestNeedsDeclarations:
    """Every analysis declares a non-empty `needs: list[str]`."""

    def test_every_analysis_has_needs_field(self):
        for cat in comp_lab.ANALYSIS_CATALOG:
            assert "needs" in cat, f"{cat['id']} missing 'needs' field"
            assert isinstance(cat["needs"], list), (
                f"{cat['id']} needs is not a list (got {type(cat['needs']).__name__})"
            )
            assert len(cat["needs"]) > 0, f"{cat['id']} has empty needs"
            for n in cat["needs"]:
                assert isinstance(n, str) and n.strip(), (
                    f"{cat['id']} needs entry must be a non-empty string"
                )

    def test_cost_of_parity_is_hr_only(self):
        cat = next(
            c for c in comp_lab.ANALYSIS_CATALOG if c["id"] == "cost_of_parity"
        )
        assert cat.get("hr_only") is True

    def test_total_comp_snapshot_needs_stipend_role(self):
        cat = next(
            c for c in comp_lab.ANALYSIS_CATALOG if c["id"] == "total_comp_snapshot"
        )
        assert "stipend role" in cat["needs"]

    def test_salary_growth_needs_year_range(self):
        cat = next(
            c for c in comp_lab.ANALYSIS_CATALOG if c["id"] == "salary_growth_vs_peers"
        )
        assert "year range" in cat["needs"]


# ---------------------------------------------------------------------------
# Reframe: lifetime_ladder real_wage toggle changes headline
# ---------------------------------------------------------------------------

class TestLifetimeLadderRealWage:
    """The CPI-adjusted headline must differ from nominal."""

    @pytest.fixture
    def stubbed_db(self, monkeypatch):
        monkeypatch.setattr(
            comp_lab, "_find_school_year",
            lambda db, n, hint=None: "2024-2025",
        )
        monkeypatch.setattr(
            comp_lab, "_get_source_url", lambda db, n, sy: None,
        )
        # Flat 30-year projection: simple integers so we can compute deltas.
        monkeypatch.setattr(
            comp_lab, "_project_lifetime",
            lambda db, n, sy, e, ln, horizon=30: [
                50_000 + i * 1_000 for i in range(horizon)
            ],
        )
        return MagicMock()

    def test_real_wage_changes_headline(self, stubbed_db):
        peers = ["Peer A", "Peer B"]
        nom = comp_lab.analysis_lifetime_ladder(
            stubbed_db, district="Cherry Creek Schools", peers=peers,
            sample_exp=0, sample_lane="MA", real_wage=False,
        )
        real = comp_lab.analysis_lifetime_ladder(
            stubbed_db, district="Cherry Creek Schools", peers=peers,
            sample_exp=0, sample_lane="MA", real_wage=True,
        )
        # Both produce a number; CPI deflation makes real < nominal for a
        # forward-projected schedule.
        assert nom["headline_number"] != real["headline_number"], (
            "real_wage=True must change first-10-yr cumulative; got identical "
            f"headlines: {nom['headline_number']} vs {real['headline_number']}"
        )
        assert real["headline_number"] < nom["headline_number"], (
            "real-wage cumulative should be smaller than nominal"
        )
        assert "real" in (real["headline_unit"] or "").lower()

    def test_nominal_narrative_does_not_say_real(self, stubbed_db):
        nom = comp_lab.analysis_lifetime_ladder(
            stubbed_db, district="Cherry Creek Schools",
            peers=["Peer A", "Peer B"],
            sample_exp=0, sample_lane="MA", real_wage=False,
        )
        nar = nom["narrative_district"]
        # Nominal narrative should not advertise CPI adjustment as the basis.
        assert "today's dollars" not in nar
        assert "(real)" not in nar


# ---------------------------------------------------------------------------
# Reframe: stipend_gap_matrix base-salary caveat
# ---------------------------------------------------------------------------

class TestStipendGapBaseCaveat:
    """Caveat fires when focal base > peer median + $5k at MA/10."""

    def test_caveat_appears_when_focal_base_above_peer_median(self, monkeypatch):
        # Focal pays $80k base at MA/10; peers pay $70k median. $10k > $5k → caveat.
        def _salary(db, name, sy, exp, lane):
            if exp == 10 and lane.upper() == "MA":
                if "Cherry Creek" in name:
                    return (80_000, name, sy or "2024-2025", lane)
                return (70_000, name, sy or "2024-2025", lane)
            return (50_000, name, sy or "2024-2025", lane)

        monkeypatch.setattr(comp_lab, "_find_school_year", lambda db, n, hint=None: "2024-2025")
        monkeypatch.setattr(comp_lab, "_get_salary_at", _salary)
        monkeypatch.setattr(comp_lab, "_get_source_url", lambda db, n, sy: None)
        monkeypatch.setattr(
            comp_lab, "_get_stipends",
            lambda db, n, sy: {"nbct": 1000} if "Cherry Creek" not in n else {},
        )
        # Make sure we don't pull in any DB-correlation noise.
        monkeypatch.setattr(comp_lab, "_correlate_job_postings", lambda db, d, c: None)

        result = comp_lab.analysis_stipend_gap_matrix(
            MagicMock(), district="Cherry Creek Schools",
            peers=["Peer A", "Peer B", "Peer C"],
        )
        nar = result["narrative_district"]
        assert "more than peer-median base salary at MA/10y" in nar, (
            f"Expected base-salary caveat in narrative; got: {nar!r}"
        )

    def test_caveat_absent_when_focal_base_at_or_below_peer_median(self, monkeypatch):
        def _salary(db, name, sy, exp, lane):
            return (60_000, name, sy or "2024-2025", lane)

        monkeypatch.setattr(comp_lab, "_find_school_year", lambda db, n, hint=None: "2024-2025")
        monkeypatch.setattr(comp_lab, "_get_salary_at", _salary)
        monkeypatch.setattr(comp_lab, "_get_source_url", lambda db, n, sy: None)
        monkeypatch.setattr(
            comp_lab, "_get_stipends",
            lambda db, n, sy: {"nbct": 1000},
        )
        monkeypatch.setattr(comp_lab, "_correlate_job_postings", lambda db, d, c: None)

        result = comp_lab.analysis_stipend_gap_matrix(
            MagicMock(), district="Cherry Creek Schools",
            peers=["Peer A", "Peer B", "Peer C"],
        )
        nar = result["narrative_district"]
        assert "more than peer-median base salary" not in nar, (
            f"Did not expect base-salary caveat; got: {nar!r}"
        )


# ---------------------------------------------------------------------------
# Default year_start = year_end - 3 in the route handler
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def client():
    env_patch = {"ADMIN_API_KEY": "test-overhaul-key", "BASE_URL": "http://testserver"}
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
def stubbed_for_route(monkeypatch):
    def _fake_salary(district, sy, exp, lane):
        return 50_000 + exp * 1_000

    monkeypatch.setattr(comp_lab, "_find_school_year", lambda db, n, hint=None: "2024-2025")
    monkeypatch.setattr(
        comp_lab, "_all_school_years_for",
        lambda db, n: ["2021-2022", "2022-2023", "2023-2024", "2024-2025"],
    )
    monkeypatch.setattr(
        comp_lab, "_get_salary_at",
        lambda db, n, sy, e, ln: (_fake_salary(n, sy, e, ln), n, sy or "2024-2025", ln),
    )
    monkeypatch.setattr(
        comp_lab, "_max_salary_for", lambda db, n, sy, lane=None: 90_000,
    )
    monkeypatch.setattr(comp_lab, "_get_source_url", lambda db, n, sy: None)
    monkeypatch.setattr(
        comp_lab, "_get_district_meta",
        lambda db, n: {"name": n, "county": "", "coli_index": 100, "region": ""},
    )
    monkeypatch.setattr(comp_lab, "_get_stipends", lambda db, n, sy: {"nbct": 3000})
    monkeypatch.setattr(
        comp_lab, "_project_lifetime",
        lambda db, n, sy, e, ln, horizon=30: [50000 + i * 1000 for i in range(horizon)],
    )
    monkeypatch.setattr(comp_lab, "_years_to_top_for", lambda db, n, sy, lane: 22)
    monkeypatch.setattr(
        comp_lab, "_lane_schedule",
        lambda db, n, sy, lane: {y: 40_000 + y * 1_000 for y in range(0, 26)},
    )
    monkeypatch.setattr(comp_lab, "_correlate_job_postings", lambda db, d, c: None)


class TestYearStartDefault:
    """Multi route: when only year_end is supplied, default year_start = year_end - 3."""

    def test_year_start_defaults_to_three_years_before_year_end(
        self, client, stubbed_for_route,
    ):
        # peer_comp_at_point IS time-series-capable; with a 3-year window we
        # should see 4 x_labels (2021-2022, 2022-2023, 2023-2024, 2024-2025).
        r = client.post(
            "/api/admin/comp-lab/run-multi",
            headers={"X-Admin-Key": "test-overhaul-key"},
            json={
                "analysis_ids": ["peer_comp_at_point"],
                "district": "Cherry Creek Schools",
                "peer_set": "denver_metro_large",
                "view": "district",
                "sample_exp_start": 5, "sample_exp_end": 5,
                "sample_lane": "MA",
                # year_start deliberately omitted
                "year_end": "2024-2025",
            },
        )
        assert r.status_code == 200, r.text
        slot = r.json()["results"][0]
        chart = slot["chart"]
        assert chart["type"] == "time_series", (
            f"With auto-defaulted year_start, expected time_series chart; got "
            f"{chart['type']}. The default-3-year-window logic likely failed to fire."
        )
        # 2021-2022, 2022-2023, 2023-2024, 2024-2025 = 4 years inclusive
        assert len(chart["x_labels"]) == 4, (
            f"Expected 4 x_labels for a 3-year-back window; got {chart['x_labels']!r}"
        )


# ---------------------------------------------------------------------------
# _correlate_job_postings — COUNT-based no-causality footnote
# ---------------------------------------------------------------------------

class TestCorrelateJobPostings:
    """Returns a no-causality footnote when active postings exceed the threshold."""

    def test_returns_footnote_when_count_above_threshold(self):
        db = MagicMock()
        # Mock the cursor context manager: 12 active SpEd postings.
        cur = MagicMock()
        cur.fetchone.return_value = (12,)
        cm = MagicMock()
        cm.__enter__.return_value = cur
        cm.__exit__.return_value = False
        db._cursor.return_value = cm

        note = comp_lab._correlate_job_postings(db, "Cherry Creek Schools", "sped")
        assert note is not None
        assert "12" in note
        assert "correlative" in note.lower()
        assert "causal" in note.lower()  # no-causality disclaimer required

    def test_returns_none_when_count_below_threshold(self):
        db = MagicMock()
        cur = MagicMock()
        cur.fetchone.return_value = (3,)  # below threshold (5)
        cm = MagicMock()
        cm.__enter__.return_value = cur
        cm.__exit__.return_value = False
        db._cursor.return_value = cm

        note = comp_lab._correlate_job_postings(db, "Cherry Creek Schools", "sped")
        assert note is None, (
            f"Below-threshold counts should not produce a footnote; got {note!r}"
        )

    def test_returns_none_for_unknown_category(self):
        db = MagicMock()
        note = comp_lab._correlate_job_postings(db, "Cherry Creek Schools", "unknown_role")
        assert note is None


# ---------------------------------------------------------------------------
# HR-only gating (cost_of_parity)
# ---------------------------------------------------------------------------

class TestHrOnlyGating:
    """cost_of_parity must be hidden from non-HR views."""

    def test_run_multi_drops_hr_only_for_union_view(self, stubbed_for_route):
        # Union view should silently drop cost_of_parity from the batch.
        results = comp_lab.run_multi_analysis(
            MagicMock(),
            analysis_ids=["peer_comp_at_point", "cost_of_parity"],
            district="Cherry Creek Schools",
            view="union",
        )
        # Only peer_comp_at_point should run.
        assert len(results) == 1
        assert results[0].get("analysis_id") == "peer_comp_at_point"

    def test_run_multi_keeps_hr_only_for_district_view(self, stubbed_for_route):
        results = comp_lab.run_multi_analysis(
            MagicMock(),
            analysis_ids=["peer_comp_at_point", "cost_of_parity"],
            district="Cherry Creek Schools",
            view="district",
        )
        assert len(results) == 2
        ids = {r.get("analysis_id") for r in results}
        assert ids == {"peer_comp_at_point", "cost_of_parity"}


# ---------------------------------------------------------------------------
# Meta endpoint exposes needs + hr_only
# ---------------------------------------------------------------------------

class TestAnalysesMetaEndpoint:
    """The frontend reads `needs` and `hr_only` to render input hints."""

    def test_meta_endpoint_exposes_needs_per_analysis(self, client):
        r = client.get(
            "/api/admin/comp-lab/analyses",
            headers={"X-Admin-Key": "test-overhaul-key"},
        )
        assert r.status_code == 200, r.text
        data = r.json()
        assert "analyses" in data
        for a in data["analyses"]:
            assert "needs" in a, f"{a.get('id')!r} missing needs"
            assert isinstance(a["needs"], list)

    def test_meta_endpoint_exposes_hr_only_for_cost_of_parity(self, client):
        r = client.get(
            "/api/admin/comp-lab/analyses",
            headers={"X-Admin-Key": "test-overhaul-key"},
        )
        assert r.status_code == 200, r.text
        data = r.json()
        cop = next(a for a in data["analyses"] if a["id"] == "cost_of_parity")
        assert cop.get("hr_only") is True


# ---------------------------------------------------------------------------
# Specialist comparison table — new analysis
# ---------------------------------------------------------------------------

class TestSpecialistComparisonTable:
    """The new comparative-reference analysis (specialist_comparison_table)."""

    def test_in_catalog_and_dispatch(self):
        ids = {a["id"] for a in comp_lab.ANALYSIS_CATALOG}
        assert "specialist_comparison_table" in ids
        assert "specialist_comparison_table" in comp_lab.ANALYSIS_RUNNERS

    def test_category_is_comparative_reference(self):
        cat = next(
            c for c in comp_lab.ANALYSIS_CATALOG
            if c["id"] == "specialist_comparison_table"
        )
        assert cat.get("category") == "Comparative reference"

    def test_why_matters_is_set(self):
        cat = next(
            c for c in comp_lab.ANALYSIS_CATALOG
            if c["id"] == "specialist_comparison_table"
        )
        wm = cat.get("why_matters")
        assert isinstance(wm, str) and wm.strip(), (
            "specialist_comparison_table must declare a non-empty why_matters string"
        )

    def test_specialist_sample_points_table_present(self):
        # Hardcoded role-canonical sample points used by the analysis.
        assert "sped" in comp_lab.SPECIALIST_SAMPLE_POINTS
        assert "bilingual" in comp_lab.SPECIALIST_SAMPLE_POINTS
        assert "nbct" in comp_lab.SPECIALIST_SAMPLE_POINTS
        for k, v in comp_lab.SPECIALIST_SAMPLE_POINTS.items():
            assert "exp" in v and "lane" in v and "title_pattern" in v, (
                f"SPECIALIST_SAMPLE_POINTS[{k!r}] missing required keys"
            )

    def test_runs_against_synthetic_db_and_returns_required_keys(
        self, monkeypatch,
    ):
        # Stub salary + stipend lookups; jobs-table helpers (_count_active_postings,
        # _posting_trend_quarterly, _get_district_enrollment) tolerate the
        # MagicMock cursor and return zero / None gracefully.
        monkeypatch.setattr(
            comp_lab, "_find_school_year",
            lambda db, name, hint=None: "2024-2025",
        )
        monkeypatch.setattr(
            comp_lab, "_get_salary_at",
            lambda db, name, sy, exp, lane: (
                70_000 + (5_000 if "Cherry Creek" in name else 0),
                name, sy or "2024-2025", lane,
            ),
        )
        monkeypatch.setattr(comp_lab, "_get_source_url", lambda db, n, sy: None)
        monkeypatch.setattr(
            comp_lab, "_get_stipends",
            lambda db, n, sy: {"sped": 2_500},
        )
        monkeypatch.setattr(
            comp_lab, "_get_district_enrollment",
            lambda db, n: 50_000 if "Cherry Creek" in n else 30_000,
        )
        monkeypatch.setattr(
            comp_lab, "_count_active_postings",
            lambda db, n, pat: 12 if "Cherry Creek" in n else 4,
        )
        monkeypatch.setattr(
            comp_lab, "_posting_trend_quarterly",
            lambda db, n, pat, quarters=4: (
                [6, 8, 10, 12] if "Cherry Creek" in n else [4, 4, 4, 4]
            ),
        )
        result = comp_lab.analysis_specialist_comparison_table(
            MagicMock(),
            district="Cherry Creek Schools",
            peers=["Denver Public Schools", "Aurora Public Schools"],
            specialist_category="sped",
        )
        assert result["title"] == "Specialist Comparison Table"
        for k in (
            "headline_number", "headline_metric", "status", "table",
            "chart", "narrative_district", "narrative_union", "footnotes", "audit",
        ):
            assert k in result, f"missing key: {k}"
        # Narrative must explicitly call out correlation, not causation.
        nar = result["narrative_district"].lower()
        assert "correlated" in nar or "correlation" in nar or "correlative" in nar, (
            "specialist_comparison_table narrative must invoke 'correlated' framing"
        )
        assert (
            "not a causal" in nar or "not causal" in nar
            or "does not establish" in nar
        ), "narrative must explicitly disclaim causation"
        # Footnotes should include research-literature citations.
        all_fn = " ".join(result["footnotes"])
        assert "Hanushek" in all_fn
        assert "Clotfelter" in all_fn
        assert "Cowan" in all_fn or "Goldhaber" in all_fn
        assert "Ingersoll" in all_fn

    def test_narrative_lists_inline_confounders(self, monkeypatch):
        monkeypatch.setattr(comp_lab, "_find_school_year", lambda db, n, hint=None: "2024-2025")
        monkeypatch.setattr(
            comp_lab, "_get_salary_at",
            lambda db, n, sy, e, ln: (70_000, n, sy or "2024-2025", ln),
        )
        monkeypatch.setattr(comp_lab, "_get_source_url", lambda db, n, sy: None)
        monkeypatch.setattr(comp_lab, "_get_stipends", lambda db, n, sy: {"sped": 2_500})
        monkeypatch.setattr(comp_lab, "_get_district_enrollment", lambda db, n: None)
        monkeypatch.setattr(comp_lab, "_count_active_postings", lambda db, n, p: 0)
        monkeypatch.setattr(comp_lab, "_posting_trend_quarterly", lambda db, n, p, quarters=4: [0, 0, 0, 0])
        result = comp_lab.analysis_specialist_comparison_table(
            MagicMock(), district="Cherry Creek Schools",
            peers=["Denver Public Schools"], specialist_category="sped",
        )
        all_fn = " ".join(result["footnotes"]).lower()
        # Five canonical confounders should be listed inline (in the footnotes).
        assert "program" in all_fn or "caseload" in all_fn
        assert "working condition" in all_fn
        assert "shortage" in all_fn
        assert "retirement" in all_fn
        assert "building" in all_fn

    def test_falls_back_to_stipend_category_when_specialist_category_missing(
        self, monkeypatch,
    ):
        # Frontend may continue sending stipend_category for backward compat.
        monkeypatch.setattr(comp_lab, "_find_school_year", lambda db, n, hint=None: "2024-2025")
        monkeypatch.setattr(
            comp_lab, "_get_salary_at",
            lambda db, n, sy, e, ln: (70_000, n, sy or "2024-2025", ln),
        )
        monkeypatch.setattr(comp_lab, "_get_source_url", lambda db, n, sy: None)
        monkeypatch.setattr(comp_lab, "_get_stipends", lambda db, n, sy: {"bilingual": 1_500})
        monkeypatch.setattr(comp_lab, "_get_district_enrollment", lambda db, n: 25_000)
        monkeypatch.setattr(comp_lab, "_count_active_postings", lambda db, n, p: 3)
        monkeypatch.setattr(comp_lab, "_posting_trend_quarterly", lambda db, n, p, quarters=4: [2, 3, 3, 3])
        result = comp_lab.analysis_specialist_comparison_table(
            MagicMock(), district="Cherry Creek Schools",
            peers=["Denver Public Schools"], stipend_category="bilingual",
        )
        # Should resolve to the bilingual specialist row regardless of which
        # param the caller used.
        assert "Bilingual" in result["subtitle"] or "Bilingual" in result["title"]


# ---------------------------------------------------------------------------
# 4-category analysis picker — every analysis must declare category + why_matters
# ---------------------------------------------------------------------------

class TestAnalysisCategoryAndWhyMatters:
    """The picker groups analyses into 4 named categories. Backend is the
    source of truth: every catalog entry must declare `category` and a
    non-empty `why_matters` line."""

    ALLOWED_CATEGORIES = {
        "Position vs peers",
        "Career trajectory",
        "Specific gaps",
        "Comparative reference",
    }

    def test_every_analysis_has_category(self):
        for cat in comp_lab.ANALYSIS_CATALOG:
            assert "category" in cat, f"{cat['id']} missing 'category'"
            assert isinstance(cat["category"], str) and cat["category"].strip(), (
                f"{cat['id']} category must be a non-empty string"
            )

    def test_every_analysis_has_why_matters(self):
        for cat in comp_lab.ANALYSIS_CATALOG:
            assert "why_matters" in cat, f"{cat['id']} missing 'why_matters'"
            assert isinstance(cat["why_matters"], str) and cat["why_matters"].strip(), (
                f"{cat['id']} why_matters must be a non-empty string"
            )

    def test_categories_in_allowed_set(self):
        for cat in comp_lab.ANALYSIS_CATALOG:
            assert cat["category"] in self.ALLOWED_CATEGORIES, (
                f"{cat['id']} category {cat['category']!r} not in "
                f"{sorted(self.ALLOWED_CATEGORIES)}"
            )

    def test_specialist_comparison_is_only_comparative_reference(self):
        # The "uses job posting data" badge in the picker is gated on
        # category=='Comparative reference'. Currently only one analysis
        # belongs there; adding a second would require revisiting the badge
        # heuristic in admin_comp_lab.js.
        comparative = [
            c for c in comp_lab.ANALYSIS_CATALOG
            if c["category"] == "Comparative reference"
        ]
        assert len(comparative) == 1
        assert comparative[0]["id"] == "specialist_comparison_table"

    def test_meta_endpoint_exposes_category_and_why_matters(self, client):
        r = client.get(
            "/api/admin/comp-lab/analyses",
            headers={"X-Admin-Key": "test-overhaul-key"},
        )
        assert r.status_code == 200, r.text
        data = r.json()
        for a in data["analyses"]:
            assert "category" in a, f"{a.get('id')!r} missing category in API response"
            assert "why_matters" in a, f"{a.get('id')!r} missing why_matters in API response"
            assert a["category"] in self.ALLOWED_CATEGORIES


# ---------------------------------------------------------------------------
# UX issue fixes — issue 7 coverage
# ---------------------------------------------------------------------------

class TestSalaryGrowthDescriptionCopy:
    """Description must not hardcode '5-year' — window varies with year range."""

    def test_description_does_not_hardcode_five_year(self):
        cat = next(
            c for c in comp_lab.ANALYSIS_CATALOG
            if c["id"] == "salary_growth_vs_peers"
        )
        assert "5-year" not in cat["description"], (
            f"description still hardcodes '5-year'; got: {cat['description']!r}"
        )

    def test_description_mentions_multi_year(self):
        cat = next(
            c for c in comp_lab.ANALYSIS_CATALOG
            if c["id"] == "salary_growth_vs_peers"
        )
        assert "Multi-year" in cat["description"], (
            f"description should say 'Multi-year'; got: {cat['description']!r}"
        )

    def test_why_matters_does_not_hardcode_five_year(self):
        cat = next(
            c for c in comp_lab.ANALYSIS_CATALOG
            if c["id"] == "salary_growth_vs_peers"
        )
        wm = cat.get("why_matters", "")
        assert "5-year" not in wm, (
            f"why_matters still hardcodes '5-year'; got: {wm!r}"
        )
        assert "selected window" in wm or "window" in wm, (
            f"why_matters should mention 'window'; got: {wm!r}"
        )


class TestAnalysisCapIsThree:
    """Per-memo analysis cap is 3 (was 5) — tightened picker UX."""

    def test_route_pydantic_max_length_is_three(self, client, stubbed_for_route):
        """4 ids should now 422."""
        r = client.post(
            "/api/admin/comp-lab/run-multi",
            headers={"X-Admin-Key": "test-overhaul-key"},
            json={
                "analysis_ids": [
                    "peer_comp_at_point", "top_of_scale",
                    "recruiting_curve_ba0", "lane_premium",
                ],
                "district": "Cherry Creek Schools",
                "peer_set": "denver_metro_large",
                "view": "district",
                "sample_lane": "MA",
                "year_end": "2024-2025",
            },
        )
        assert r.status_code == 422, (
            f"4 analysis_ids should be rejected by max_length=3; got {r.status_code}: {r.text}"
        )

    def test_route_accepts_three_ids(self, client, stubbed_for_route):
        r = client.post(
            "/api/admin/comp-lab/run-multi",
            headers={"X-Admin-Key": "test-overhaul-key"},
            json={
                "analysis_ids": [
                    "peer_comp_at_point", "top_of_scale", "recruiting_curve_ba0",
                ],
                "district": "Cherry Creek Schools",
                "peer_set": "denver_metro_large",
                "view": "district",
                "sample_lane": "MA",
                "year_end": "2024-2025",
            },
        )
        assert r.status_code == 200, (
            f"3 analysis_ids must still be accepted; got {r.status_code}: {r.text}"
        )

    def test_service_layer_message_says_three(self, stubbed_for_route):
        with pytest.raises(ValueError, match="max length is 3"):
            comp_lab.run_multi_analysis(
                MagicMock(),
                analysis_ids=[
                    "peer_comp_at_point", "top_of_scale",
                    "recruiting_curve_ba0", "lane_premium",
                ],
                district="Cherry Creek Schools",
            )


class TestSampleExpSingleValue:
    """sample_exp is a single int. Range aliases still accepted as deprecated."""

    def test_route_accepts_single_sample_exp(self, client, stubbed_for_route):
        r = client.post(
            "/api/admin/comp-lab/run-multi",
            headers={"X-Admin-Key": "test-overhaul-key"},
            json={
                "analysis_ids": ["peer_comp_at_point"],
                "district": "Cherry Creek Schools",
                "peer_set": "denver_metro_large",
                "view": "district",
                "sample_exp": 7,
                "sample_lane": "MA",
                "year_end": "2024-2025",
            },
        )
        assert r.status_code == 200, r.text
        slot = r.json()["results"][0]
        # Subtitle of peer_comp_at_point includes the experience point.
        assert "7 years" in slot.get("subtitle", ""), (
            f"sample_exp=7 should appear in subtitle; got {slot.get('subtitle')!r}"
        )

    def test_route_falls_back_to_deprecated_start_alias(self, client, stubbed_for_route):
        # Old clients that still send sample_exp_start should not 400.
        r = client.post(
            "/api/admin/comp-lab/run-multi",
            headers={"X-Admin-Key": "test-overhaul-key"},
            json={
                "analysis_ids": ["peer_comp_at_point"],
                "district": "Cherry Creek Schools",
                "peer_set": "denver_metro_large",
                "view": "district",
                "sample_exp_start": 8,
                "sample_exp_end": 14,
                "sample_lane": "MA",
                "year_end": "2024-2025",
            },
        )
        assert r.status_code == 200, r.text
        slot = r.json()["results"][0]
        # start wins (no more midpoint averaging).
        assert "8 years" in slot.get("subtitle", ""), (
            f"sample_exp_start=8 should win over end=14; got {slot.get('subtitle')!r}"
        )

    def test_service_accepts_sample_exp_kwarg(self, stubbed_for_route):
        results = comp_lab.run_multi_analysis(
            MagicMock(),
            analysis_ids=["peer_comp_at_point"],
            district="Cherry Creek Schools",
            sample_exp=12,
        )
        assert len(results) == 1 and "error" not in results[0]
        assert "12 years" in results[0]["subtitle"]


class TestMissingLaneRendering:
    """Empty lane cells render as '—' (em-dash), not the string 'no data'.

    When the lane is genuinely absent from a district's schedule (vs missing
    only at the requested experience point), the cell shows 'n/a' and a
    footnote names the district.
    """

    def test_no_data_string_eradicated(self, monkeypatch):
        """No analysis emits the literal string 'no data' in its table cells."""
        # Stub salary lookups so peer_comp returns None for two peers.
        def _fake_salary(db, n, sy, e, ln):
            if n in ("PeerNoData", "Boulder Valley SD"):
                return None
            return (60_000, n, sy, ln)

        monkeypatch.setattr(comp_lab, "_find_school_year", lambda db, n, hint=None: "2024-2025")
        monkeypatch.setattr(comp_lab, "_get_salary_at", _fake_salary)
        monkeypatch.setattr(comp_lab, "_get_source_url", lambda db, n, sy: None)
        # No district has the lane — exercises the n/a path.
        monkeypatch.setattr(comp_lab, "_district_has_lane", lambda db, n, ln, sy=None: n != "Boulder Valley SD")

        result = comp_lab.analysis_peer_comp_at_point(
            MagicMock(),
            district="Cherry Creek Schools",
            peers=["Denver Public Schools", "PeerNoData", "Boulder Valley SD"],
            sample_exp=5, sample_lane="BA", year="2024-2025",
        )
        flat = " ".join(str(c) for row in result["table"] for c in row)
        assert "no data" not in flat, (
            f"'no data' string must not appear in table cells; got: {flat!r}"
        )
        # PeerNoData lacks the lane entry but the district has the lane,
        # so its cell is em-dash. Boulder Valley lacks the lane entirely,
        # so its cell is n/a.
        assert "n/a" in flat
        # Footnote should name Boulder Valley.
        joined_footnotes = " ".join(result.get("footnotes", []))
        assert "Boulder Valley" in joined_footnotes
        assert "lane not in schedule" in joined_footnotes

    def test_district_has_lane_helper_returns_bool(self):
        # No DB call when lane is empty — returns False quickly.
        assert comp_lab._district_has_lane(MagicMock(), "Anywhere", "") is False
