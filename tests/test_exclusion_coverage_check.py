"""Tests for `scripts.exclusion_coverage_check.check_exclusion_coverage`.

Mocks the rollup config load and the DB cursor so we can drive coverage %
deterministically and verify the Slack-firing decision matrix.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

from scripts import exclusion_coverage_check as ecc


def _cursor_ctx(cur):
    ctx = MagicMock()
    ctx.__enter__ = lambda s: cur
    ctx.__exit__ = MagicMock(return_value=False)
    return ctx


def _fake_db(reasons):
    db = MagicMock()
    cur = MagicMock()
    cur.fetchall.return_value = [(r,) for r in reasons]
    db._cursor.return_value = _cursor_ctx(cur)
    return db


_SAMPLE_ROLLUPS = [
    {"label": "Athletics", "exact": ["coach"], "contains": ["athletic"]},
    {"label": "Facilities", "exact": [], "contains": ["custodian", "maintenance"]},
]


class TestCheckExclusionCoverage:
    def test_skips_when_rollups_missing(self):
        with patch.object(ecc, "_load_rollups", return_value=None):
            db = _fake_db([])
            result = ecc.check_exclusion_coverage(db)
        assert result["status"] == "skipped"

    def test_skips_when_sample_below_threshold(self):
        """< 50 reasons: no Slack, no coverage computation, status=skipped.

        Avoids noisy alerts during low-volume weeks (holidays, etc.)."""
        reasons = ["coach"] * 10
        with (
            patch.object(ecc, "_load_rollups", return_value=_SAMPLE_ROLLUPS),
            patch.object(ecc, "slack_notify") as slack,
        ):
            db = _fake_db(reasons)
            result = ecc.check_exclusion_coverage(db)
        assert result["status"] == "skipped"
        assert result["total"] == 10
        slack.assert_not_called()

    def test_no_slack_when_coverage_above_threshold(self):
        """100% coverage with sample >= 50 → no alert."""
        reasons = ["coach"] * 60
        with (
            patch.object(ecc, "_load_rollups", return_value=_SAMPLE_ROLLUPS),
            patch.object(ecc, "slack_notify") as slack,
        ):
            db = _fake_db(reasons)
            result = ecc.check_exclusion_coverage(db)
        assert result["status"] == "ok"
        assert result["coverage_pct"] == 100.0
        assert result["alerted"] is False
        slack.assert_not_called()

    def test_slack_fires_when_coverage_below_threshold(self):
        """50/100 = 50% coverage, sample >= 50 → Slack alert fires."""
        reasons = ["coach"] * 50 + ["mystery_pattern"] * 50
        with (
            patch.object(ecc, "_load_rollups", return_value=_SAMPLE_ROLLUPS),
            patch.object(ecc, "slack_notify") as slack,
        ):
            db = _fake_db(reasons)
            result = ecc.check_exclusion_coverage(db)
        assert result["alerted"] is True
        assert result["coverage_pct"] == 50.0
        slack.assert_called_once()
        msg = slack.call_args[0][0]
        # Top untriaged reason should appear in the alert text
        assert "mystery_pattern" in msg

    def test_coverage_pct_computed_correctly(self):
        """75% coverage: 75 covered, 25 uncovered."""
        reasons = (["coach"] * 40 + ["custodian role"] * 35
                   + ["weird_pattern"] * 25)
        with (
            patch.object(ecc, "_load_rollups", return_value=_SAMPLE_ROLLUPS),
            patch.object(ecc, "slack_notify"),
        ):
            db = _fake_db(reasons)
            result = ecc.check_exclusion_coverage(db)
        assert result["total"] == 100
        assert result["covered"] == 75
        assert result["uncovered"] == 25
        assert result["coverage_pct"] == 75.0

    def test_title_aware_reasons_count_as_covered(self):
        """`technician` / `llm excluded` / `manual excluded` route via
        admin_core.js title-aware bucketing — the coverage metric must
        treat them as covered without inspecting the title."""
        reasons = ["technician"] * 30 + ["manual excluded"] * 30
        with (
            patch.object(ecc, "_load_rollups", return_value=_SAMPLE_ROLLUPS),
            patch.object(ecc, "slack_notify") as slack,
        ):
            db = _fake_db(reasons)
            result = ecc.check_exclusion_coverage(db)
        assert result["coverage_pct"] == 100.0
        slack.assert_not_called()

    def test_top_uncovered_in_summary(self):
        """The 5 most-frequent uncovered reasons should be returned for
        admin debugging."""
        reasons = (["coach"] * 50  # covered
                   + ["alpha"] * 20 + ["beta"] * 15 + ["gamma"] * 10
                   + ["delta"] * 5 + ["epsilon"] * 4 + ["zeta"] * 3)
        with (
            patch.object(ecc, "_load_rollups", return_value=_SAMPLE_ROLLUPS),
            patch.object(ecc, "slack_notify"),
        ):
            db = _fake_db(reasons)
            result = ecc.check_exclusion_coverage(db)
        top = result["top_uncovered"]
        assert len(top) == 5
        # Counter.most_common returns (label, count) ordered desc
        assert top[0] == ("alpha", 20)
        assert top[-1][0] in {"epsilon", "delta"}


class TestRollupForHelper:
    def test_exact_match(self):
        bucket = ecc._rollup_for("coach", _SAMPLE_ROLLUPS)
        assert bucket == "Athletics"

    def test_contains_match(self):
        bucket = ecc._rollup_for("athletic director", _SAMPLE_ROLLUPS)
        assert bucket == "Athletics"

    def test_no_match_returns_none(self):
        assert ecc._rollup_for("nope", _SAMPLE_ROLLUPS) is None

    def test_title_aware_short_circuits(self):
        assert ecc._rollup_for("technician", []) == "__title_aware__"
        assert ecc._rollup_for("LLM Excluded", []) == "__title_aware__"
