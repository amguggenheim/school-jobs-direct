"""
Tests for web/services/gemini_extraction.py — pure functions + mocked Gemini API.

No real API keys or network calls. All Gemini and pdfplumber interactions are mocked.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from web.services.gemini_extraction import (
    _annotate_salary_rows,
    _audit_salary_rows,
    _close_truncated_json,
    _format_cba_notes,
    _normalize_cba_result,
    _parse_gemini_json,
    _pdf_table_hint,
    _run_cba_gemini,
    _run_salary_gemini,
    _sanitize_gemini_response,
    _sanitize_year_entry,
)
from web.services.salary_validator import SALARY_MAX, SALARY_MIN


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def good_schedule_rows():
    """A small valid 3-step, 2-lane schedule."""
    return [
        {"experience_years": 0, "education_lane": "BA", "salary_amount": 45_000},
        {"experience_years": 1, "education_lane": "BA", "salary_amount": 46_000},
        {"experience_years": 2, "education_lane": "BA", "salary_amount": 47_000},
        {"experience_years": 0, "education_lane": "MA", "salary_amount": 50_000},
        {"experience_years": 1, "education_lane": "MA", "salary_amount": 51_000},
        {"experience_years": 2, "education_lane": "MA", "salary_amount": 52_000},
    ]


@pytest.fixture
def non_monotonic_rows():
    """Step 2 pays less than step 1 — extraction error."""
    return [
        {"experience_years": 0, "education_lane": "BA", "salary_amount": 45_000},
        {"experience_years": 1, "education_lane": "BA", "salary_amount": 46_000},
        {"experience_years": 2, "education_lane": "BA", "salary_amount": 44_000},  # BAD
    ]


@pytest.fixture
def gemini_salary_response():
    """A well-formed Gemini extraction JSON."""
    return {
        "district_name": "Test District",
        "years": [{
            "school_year": "2025-2026",
            "schedule": [
                [0, "BA", 45000],
                [1, "BA", 46000],
                [0, "MA", 50000],
                [1, "MA", 51000],
            ],
            "extraction_flags": {
                "salary_table_pages": [3],
                "employee_classification": "Certified/Licensed Classroom Teacher",
                "document_status": "Adopted",
                "effective_date": "",
                "board_approval_date": "",
                "confidence": "high",
                "concerns": "",
            },
        }],
    }


# ===================================================================
# _sanitize_year_entry
# ===================================================================


class TestSanitizeYearEntry:
    def test_strips_unexpected_keys(self):
        entry = {
            "school_year": "2025-2026",
            "schedule": [[0, "BA", 45000]],
            "extraction_flags": {"confidence": "high"},
            "bogus_key": True,
        }
        result = _sanitize_year_entry(entry)
        assert "bogus_key" not in result
        assert result["school_year"] == "2025-2026"

    def test_keeps_compact_arrays(self):
        entry = {"schedule": [[0, "BA", 45000], [1, "MA", 50000]]}
        result = _sanitize_year_entry(entry)
        assert result["schedule"] == [[0, "BA", 45000], [1, "MA", 50000]]

    def test_strips_dict_schedule_extra_keys(self):
        entry = {"schedule": [
            {"experience_years": 0, "education_lane": "BA", "salary_amount": 45000, "extra": True},
        ]}
        result = _sanitize_year_entry(entry)
        assert "extra" not in result["schedule"][0]

    def test_strips_flags_extra_keys(self):
        entry = {"extraction_flags": {"confidence": "high", "hallucinated": "yes"}}
        result = _sanitize_year_entry(entry)
        assert "hallucinated" not in result["extraction_flags"]
        assert result["extraction_flags"]["confidence"] == "high"

    def test_handles_short_compact_arrays(self):
        """Arrays with < 3 elements should be dropped."""
        entry = {"schedule": [[0, "BA"], [1, "MA", 50000]]}
        result = _sanitize_year_entry(entry)
        assert len(result["schedule"]) == 1  # only the valid 3-element array


# ===================================================================
# _sanitize_gemini_response
# ===================================================================


class TestSanitizeGeminiResponse:
    def test_strips_top_level_extra_keys(self):
        raw = {"district_name": "Test", "years": [], "hallucination": True}
        result = _sanitize_gemini_response(raw)
        assert "hallucination" not in result

    def test_wraps_legacy_single_year_format(self):
        """Old format with school_year at top level should be wrapped into years[]."""
        raw = {
            "district_name": "Legacy",
            "school_year": "2024-2025",
            "schedule": [[0, "BA", 45000]],
        }
        result = _sanitize_gemini_response(raw)
        assert "years" in result
        assert len(result["years"]) == 1
        assert result["years"][0]["school_year"] == "2024-2025"

    def test_multi_year_passthrough(self, gemini_salary_response):
        result = _sanitize_gemini_response(gemini_salary_response)
        assert result["district_name"] == "Test District"
        assert len(result["years"]) == 1


# ===================================================================
# _close_truncated_json
# ===================================================================


class TestCloseTruncatedJson:
    def test_returns_none_for_complete_json(self):
        assert _close_truncated_json('{"a":1}') is None

    def test_closes_open_brace(self):
        result = _close_truncated_json('{"a":1')
        assert result is not None
        parsed = json.loads(result)
        assert parsed == {"a": 1}

    def test_closes_open_bracket(self):
        result = _close_truncated_json('[1,2,3')
        assert result is not None
        parsed = json.loads(result)
        assert parsed == [1, 2, 3]

    def test_closes_nested_structures(self):
        result = _close_truncated_json('{"a":[1,2,{"b":3')
        assert result is not None
        parsed = json.loads(result)
        assert parsed == {"a": [1, 2, {"b": 3}]}

    def test_handles_truncated_string(self):
        result = _close_truncated_json('{"key":"trunc')
        assert result is not None
        parsed = json.loads(result)
        assert parsed["key"] == "trunc"

    def test_strips_trailing_comma(self):
        result = _close_truncated_json('{"a":1,"b":2,')
        assert result is not None
        parsed = json.loads(result)
        assert parsed == {"a": 1, "b": 2}


# ===================================================================
# _parse_gemini_json
# ===================================================================


class TestParseGeminiJson:
    def test_valid_json(self):
        result = _parse_gemini_json('{"foo": "bar"}')
        assert result == {"foo": "bar"}

    def test_strips_markdown_fences(self):
        text = '```json\n{"a": 1}\n```'
        assert _parse_gemini_json(text) == {"a": 1}

    def test_removes_trailing_commas(self):
        text = '{"a": 1, "b": [2,]}'
        result = _parse_gemini_json(text)
        assert result == {"a": 1, "b": [2]}

    def test_handles_extra_data(self):
        """Gemini sometimes appends text after valid JSON."""
        text = '{"a": 1}\nextra stuff here'
        result = _parse_gemini_json(text)
        assert result == {"a": 1}

    def test_repairs_truncated_json(self):
        text = '{"years":[{"school_year":"2025-2026","schedule":[[0,"BA",45000]'
        result = _parse_gemini_json(text)
        assert "years" in result
        assert result["years"][0]["schedule"][0] == [0, "BA", 45000]

    def test_truncated_out_flag_set(self):
        text = '{"years":[{"school_year":"2025-2026","schedule":[[0,"BA",45000]'
        truncated = []
        _parse_gemini_json(text, _truncated_out=truncated)
        assert truncated == [True]

    def test_raises_on_unparseable(self):
        with pytest.raises(ValueError, match="Gemini JSON parse error"):
            _parse_gemini_json("this is not json at all ///")

    def test_sidecar_written_on_failure(self, tmp_path):
        sidecar = tmp_path / "debug.raw.txt"
        with pytest.raises(ValueError):
            _parse_gemini_json("totally broken ///", sidecar_path=sidecar)
        assert sidecar.exists()
        assert sidecar.read_text() == "totally broken ///"

    def test_escapes_rogue_quotes(self):
        """Unescaped quotes inside strings should be auto-fixed."""
        text = '{"title":"The "Best" Plan"}'
        result = _parse_gemini_json(text)
        assert "title" in result


# ===================================================================
# _annotate_salary_rows
# ===================================================================


class TestAnnotateSalaryRows:
    def test_all_ok_for_good_rows(self, good_schedule_rows):
        result = _annotate_salary_rows(good_schedule_rows)
        assert len(result) == len(good_schedule_rows)
        for r in result:
            assert r["validation"]["status"] == "ok"

    def test_monotonic_error_flagged(self, non_monotonic_rows):
        result = _annotate_salary_rows(non_monotonic_rows)
        step2 = [r for r in result if r["experience_years"] == 2][0]
        assert step2["validation"]["status"] == "error"
        assert step2["validation"]["type"] == "monotonic"
        assert "decreased" in step2["validation"]["msg"]

    def test_range_error_above_ceiling(self):
        rows = [
            {"experience_years": 0, "education_lane": "BA", "salary_amount": SALARY_MAX + 1},
        ]
        result = _annotate_salary_rows(rows)
        assert result[0]["validation"]["status"] == "error"
        assert result[0]["validation"]["type"] == "range"
        assert "exceeds ceiling" in result[0]["validation"]["msg"]

    def test_range_error_below_floor(self):
        rows = [
            {"experience_years": 0, "education_lane": "BA", "salary_amount": SALARY_MIN - 1},
        ]
        result = _annotate_salary_rows(rows)
        assert result[0]["validation"]["status"] == "error"
        assert result[0]["validation"]["type"] == "range"
        assert "below floor" in result[0]["validation"]["msg"]

    def test_override_takes_precedence(self, non_monotonic_rows):
        """Manually verified override should show 'verified', not 'error'."""
        overrides = {"BA_2": {"verified": True, "note": "Confirmed pg.12"}}
        result = _annotate_salary_rows(non_monotonic_rows, overrides=overrides)
        step2 = [r for r in result if r["experience_years"] == 2][0]
        assert step2["validation"]["status"] == "verified"
        assert "Confirmed pg.12" in step2["validation"]["msg"]

    def test_override_note_empty(self):
        rows = [
            {"experience_years": 0, "education_lane": "BA", "salary_amount": 45_000},
            {"experience_years": 1, "education_lane": "BA", "salary_amount": 44_000},
        ]
        overrides = {"BA_1": {"verified": True}}
        result = _annotate_salary_rows(rows, overrides=overrides)
        step1 = [r for r in result if r["experience_years"] == 1][0]
        assert step1["validation"]["status"] == "verified"
        assert step1["validation"]["msg"] == "Manually verified."

    def test_preserves_original_row_data(self, good_schedule_rows):
        result = _annotate_salary_rows(good_schedule_rows)
        for orig, ann in zip(good_schedule_rows, result):
            assert ann["experience_years"] == orig["experience_years"]
            assert ann["education_lane"] == orig["education_lane"]
            assert ann["salary_amount"] == orig["salary_amount"]


# ===================================================================
# _audit_salary_rows
# ===================================================================


class TestAuditSalaryRows:
    def test_ok_for_good_schedule(self, good_schedule_rows):
        result = _audit_salary_rows(good_schedule_rows)
        assert result["status"] == "OK"
        assert result["issues"] == []
        assert result["stats"]["total_rows"] == 6
        assert result["stats"]["lanes"] == ["BA", "MA"]
        assert result["stats"]["min_salary"] == 45_000
        assert result["stats"]["max_salary"] == 52_000

    def test_empty_rows(self):
        result = _audit_salary_rows([])
        assert result["status"] == "NEEDS_REVIEW"
        assert "No rows extracted" in result["issues"][0]

    def test_non_monotonic_flagged_as_issue(self, non_monotonic_rows):
        result = _audit_salary_rows(non_monotonic_rows)
        assert result["status"] == "NEEDS_REVIEW"
        assert any("Non-monotonic" in i for i in result["issues"])

    def test_out_of_bounds_flagged_as_issue(self):
        rows = [
            {"experience_years": 0, "education_lane": "BA", "salary_amount": SALARY_MAX + 5000},
        ]
        result = _audit_salary_rows(rows)
        assert result["status"] == "NEEDS_REVIEW"
        assert any("Out of bounds" in i for i in result["issues"])

    def test_below_floor_flagged(self):
        rows = [
            {"experience_years": 0, "education_lane": "BA", "salary_amount": 100},
        ]
        result = _audit_salary_rows(rows)
        assert result["status"] == "NEEDS_REVIEW"
        assert any("Out of bounds" in i for i in result["issues"])

    def test_completeness_warning(self):
        """Grid with many missing cells should flag low completeness."""
        # 3 lanes × 3 steps = 9 expected, but only 4 rows → 44% < 80%
        rows = [
            {"experience_years": 0, "education_lane": "BA", "salary_amount": 45_000},
            {"experience_years": 1, "education_lane": "MA", "salary_amount": 51_000},
            {"experience_years": 2, "education_lane": "PhD", "salary_amount": 60_000},
            {"experience_years": 0, "education_lane": "MA", "salary_amount": 50_000},
        ]
        result = _audit_salary_rows(rows)
        assert any("complete" in i.lower() for i in result["issues"])

    def test_override_suppresses_non_monotonic(self, non_monotonic_rows):
        overrides = {"BA_2": {"verified": True, "note": "Confirmed"}}
        result = _audit_salary_rows(non_monotonic_rows, overrides=overrides)
        assert not any("Non-monotonic" in i for i in result["issues"])

    def test_override_suppresses_out_of_bounds(self):
        rows = [
            {"experience_years": 0, "education_lane": "BA", "salary_amount": SALARY_MAX + 5000},
        ]
        overrides = {"BA_0": {"verified": True}}
        result = _audit_salary_rows(rows, overrides=overrides)
        assert result["status"] == "OK"
        assert result["issues"] == []

    def test_anchor_warning_denver_metro(self):
        rows = [
            {"experience_years": 0, "education_lane": "BA", "salary_amount": 30_100},
            {"experience_years": 1, "education_lane": "BA", "salary_amount": 35_000},
        ]
        result = _audit_salary_rows(rows, region="Denver Metro")
        assert any("BA step 0" in w for w in result["warnings"])

    def test_no_anchor_warning_when_in_range(self, good_schedule_rows):
        result = _audit_salary_rows(good_schedule_rows, region="Denver Metro")
        assert result["warnings"] == []

    def test_stats_completeness_100_pct(self, good_schedule_rows):
        result = _audit_salary_rows(good_schedule_rows)
        assert result["stats"]["completeness_pct"] == 100.0

    def test_issue_objects_have_keys(self, non_monotonic_rows):
        result = _audit_salary_rows(non_monotonic_rows)
        for obj in result["issue_objects"]:
            assert "key" in obj
            assert "lane" in obj
            assert "step" in obj
            assert "message" in obj

    def test_salary_floor_pattern_suppressed(self):
        """Adams 12 pattern: step 0 is a salary floor above step 1, but 1→N is monotonic."""
        rows = [
            {"experience_years": 0, "education_lane": "BA", "salary_amount": 60_320},
            {"experience_years": 1, "education_lane": "BA", "salary_amount": 45_000},
            {"experience_years": 2, "education_lane": "BA", "salary_amount": 46_000},
            {"experience_years": 3, "education_lane": "BA", "salary_amount": 47_000},
        ]
        result = _audit_salary_rows(rows)
        assert not any("Non-monotonic" in i for i in result["issues"])


# ===================================================================
# _normalize_cba_result
# ===================================================================


class TestNormalizeCbaResult:
    def test_coerces_string_dollar_amounts(self):
        data = {"rules": {"bilingual_stipend": {"v": "$5,000", "c": "Art. 5"}}}
        result = _normalize_cba_result(data)
        assert result["rules"]["bilingual_stipend"]["v"] == 5000.0

    def test_coerces_bare_number_string(self):
        data = {"rules": {"masters_stipend": {"v": "3500", "c": None}}}
        result = _normalize_cba_result(data)
        assert result["rules"]["masters_stipend"]["v"] == 3500.0

    def test_null_stays_null(self):
        data = {"rules": {"doctorate_stipend": {"v": None, "c": None}}}
        result = _normalize_cba_result(data)
        assert result["rules"]["doctorate_stipend"]["v"] is None

    def test_roles_string_to_list(self):
        data = {"rules": {"hard_to_fill_stipend": {"v": 2000, "roles": "SpEd, Math, Science"}}}
        result = _normalize_cba_result(data)
        assert result["rules"]["hard_to_fill_stipend"]["roles"] == ["SpEd", "Math", "Science"]

    def test_roles_null_to_empty_list(self):
        data = {"rules": {"hard_to_fill_stipend": {"v": 2000, "roles": None}}}
        result = _normalize_cba_result(data)
        assert result["rules"]["hard_to_fill_stipend"]["roles"] == []

    def test_longevity_bonuses_cleaned(self):
        data = {"rules": {"longevity_bonuses": [
            {"years_threshold": 20, "amount": "$1,500", "type": "flat", "recurring": True, "c": "p.12"},
            {"years_threshold": 25, "amount": "2000", "type": "percent", "recurring": False, "c": None},
            {"not_a_bonus": True},  # should be dropped
        ]}}
        result = _normalize_cba_result(data)
        bonuses = result["rules"]["longevity_bonuses"]
        assert len(bonuses) == 2
        assert bonuses[0]["amount"] == 1500.0
        assert bonuses[0]["recurring"] is True
        assert bonuses[1]["type"] == "percent"

    def test_longevity_non_list_becomes_empty(self):
        data = {"rules": {"longevity_bonuses": "invalid"}}
        result = _normalize_cba_result(data)
        assert result["rules"]["longevity_bonuses"] == []

    def test_other_direct_stipends_cleaned(self):
        data = {"rules": {"other_direct_stipends": [
            {"name": "NBCT Bonus", "v": "$2,500", "is_pct": False, "one_time": False, "c": "Art.10"},
            {"name": None, "v": 1000},  # no name → dropped
        ]}}
        result = _normalize_cba_result(data)
        ods = result["rules"]["other_direct_stipends"]
        assert len(ods) == 1
        assert ods[0]["v"] == 2500.0

    def test_htfme_coerces_to_int(self):
        data = {"rules": {"hard_to_fill_max_experience": {"v": "17", "roles": "Math", "c": "p.5"}}}
        result = _normalize_cba_result(data)
        assert result["rules"]["hard_to_fill_max_experience"]["v"] == 17
        assert result["rules"]["hard_to_fill_max_experience"]["roles"] == ["Math"]

    def test_nhp_coerces_fields(self):
        data = {"rules": {"new_hire_placement": {
            "max_experience_credited": "12",
            "out_of_field_credit_pct": "50",
            "notes": "At discretion",
            "c": "Art.3",
        }}}
        result = _normalize_cba_result(data)
        nhp = result["rules"]["new_hire_placement"]
        assert nhp["max_experience_credited"] == 12
        assert nhp["out_of_field_credit_pct"] == 50.0

    def test_bare_scalar_stipend_wrapped(self):
        """If Gemini returns a bare value instead of {v, c}, wrap it."""
        data = {"rules": {"hiring_bonus": 5000}}
        result = _normalize_cba_result(data)
        assert result["rules"]["hiring_bonus"] == {"v": 5000.0, "c": None}


# ===================================================================
# _format_cba_notes
# ===================================================================


class TestFormatCbaNotes:
    def test_empty_rules(self):
        assert _format_cba_notes({"rules": {}}) == ""

    def test_all_fields_rendered(self):
        data = {"rules": {
            "max_entry_experience": {"v": 12, "c": "Art. 5.1, p. 12"},
            "bilingual_stipend": {"v": 3000, "c": "Art. 8"},
            "masters_stipend": {"v": 1500, "c": None},
            "doctorate_stipend": {"v": 2000, "c": "p. 15"},
            "hard_to_fill_stipend": {"v": 4000, "roles": ["SpEd", "Math"], "c": "Art. 9"},
            "hiring_bonus": {"v": 1000, "c": None},
            "hard_to_fill_max_experience": {"v": 17, "roles": ["SpEd"], "c": "p. 6"},
            "new_hire_placement": {"out_of_field_credit_pct": 50, "notes": "Discretion", "c": "Art. 3"},
            "longevity_bonuses": [
                {"years_threshold": 20, "amount": 1500, "type": "flat", "recurring": True, "c": "p.20"},
            ],
            "other_direct_stipends": [
                {"name": "NBCT", "v": 2500, "is_pct": False, "one_time": False, "c": "Art.10"},
            ],
            "further_incentives_notes": "Title I schools get $2,000 extra.",
        }, "extraction_confidence": {"concerns": "Multi-year CBA — used 2025-26 values."}}
        result = _format_cba_notes(data)
        assert "Max entry: 12 yrs" in result
        assert "Bilingual/EL: +$3,000/yr" in result
        assert "MA add-on: +$1,500/yr" in result
        assert "Doctorate add-on: +$2,000/yr" in result
        assert "HTF stipend (SpEd, Math): +$4,000/yr" in result
        assert "Signing bonus: $1,000" in result
        assert "HTF max entry (SpEd): 17 yrs" in result
        assert "Out-of-field credit: 50%" in result
        assert "Placement: Discretion" in result
        assert "Longevity @20 yrs: +$1,500/yr" in result
        assert "NBCT: +$2,500/yr" in result
        assert "Title I schools" in result
        assert "Multi-year CBA" in result

    def test_one_time_stipend_no_yr_suffix(self):
        data = {"rules": {"other_direct_stipends": [
            {"name": "Lump sum", "v": 500, "is_pct": False, "one_time": True, "c": None},
        ]}}
        result = _format_cba_notes(data)
        assert "Lump sum: +$500" in result
        assert "/yr" not in result

    def test_pct_stipend(self):
        data = {"rules": {"other_direct_stipends": [
            {"name": "Bonus", "v": 1.2, "is_pct": True, "one_time": True, "c": None},
        ]}}
        result = _format_cba_notes(data)
        assert "1.2% of base" in result

    def test_longevity_one_time_label(self):
        data = {"rules": {"longevity_bonuses": [
            {"years_threshold": 30, "amount": 5000, "type": "flat", "recurring": False, "c": None},
        ]}}
        result = _format_cba_notes(data)
        assert "(one-time)" in result

    def test_longevity_percent_type(self):
        data = {"rules": {"longevity_bonuses": [
            {"years_threshold": 25, "amount": 3, "type": "percent", "recurring": True, "c": None},
        ]}}
        result = _format_cba_notes(data)
        assert "3%" in result


# ===================================================================
# _pdf_table_hint
# ===================================================================


class TestPdfTableHint:
    def test_returns_empty_on_import_error(self):
        """If pdfplumber isn't available, return empty string."""
        with patch.dict("sys.modules", {"pdfplumber": None}):
            result = _pdf_table_hint(b"not a real pdf")
        assert result == ""

    def test_returns_hint_with_mock_pdfplumber(self):
        mock_table = [
            ["Step", "BA", "MA", "PhD"],
            ["1", "45000", "50000", "55000"],
            ["2", "46000", "51000", "56000"],
            ["3", "47000", "52000", "57000"],
        ]
        mock_page = MagicMock()
        mock_page.extract_tables.return_value = [mock_table]

        mock_pdf = MagicMock()
        mock_pdf.pages = [mock_page]
        mock_pdf.__enter__ = lambda s: s
        mock_pdf.__exit__ = MagicMock(return_value=False)

        with patch("pdfplumber.open", return_value=mock_pdf):
            result = _pdf_table_hint(b"fake pdf bytes")

        assert "3 rows" in result
        assert "steps 1" in result
        assert "BA" in result
        assert "MA" in result

    def test_returns_empty_on_no_tables(self):
        mock_page = MagicMock()
        mock_page.extract_tables.return_value = []

        mock_pdf = MagicMock()
        mock_pdf.pages = [mock_page]
        mock_pdf.__enter__ = lambda s: s
        mock_pdf.__exit__ = MagicMock(return_value=False)

        with patch("pdfplumber.open", return_value=mock_pdf):
            result = _pdf_table_hint(b"fake pdf")

        assert result == ""

    def test_returns_empty_on_garbage_input(self):
        """Garbage bytes should not raise — returns empty string."""
        result = _pdf_table_hint(b"\x00\x01\x02garbage")
        assert result == ""


# ===================================================================
# _run_salary_gemini (mocked Gemini API)
# ===================================================================


class TestRunSalaryGemini:
    """Tests for the full extraction pipeline with mocked Gemini SDK."""

    def _build_mocks(self, response_json):
        """Create mock genai client, file upload, and generate_content response."""
        mock_resp = MagicMock()
        mock_resp.text = json.dumps(response_json)

        mock_uploaded = MagicMock()
        mock_uploaded.state = MagicMock()
        mock_uploaded.state.name = "ACTIVE"
        mock_uploaded.name = "files/test123"

        mock_client = MagicMock()
        mock_client.files.upload.return_value = mock_uploaded
        mock_client.files.get.return_value = mock_uploaded
        mock_client.models.generate_content.return_value = mock_resp
        mock_client.files.delete.return_value = None

        return mock_client

    @patch("pdfplumber.open", side_effect=Exception("no pdfplumber"))
    def test_successful_extraction(self, _mock_plumber, gemini_salary_response):
        mock_client = self._build_mocks(gemini_salary_response)

        with (
            patch.dict(
                "os.environ",
                {"GOOGLE_API_KEY": "fake-key"},
            ),
            patch("google.genai.Client", return_value=mock_client),
        ):
            result = _run_salary_gemini(b"%PDF-fake", "test.pdf")

        assert result["district_name"] == "Test District"
        assert len(result["years"]) == 1
        assert len(result["years"][0]["schedule"]) >= 4
        mock_client.files.delete.assert_called_once()

    @patch("pdfplumber.open", side_effect=Exception("no pdfplumber"))
    def test_safety_filter_no_text(self, _mock_plumber):
        """When Gemini triggers a safety filter, resp.text raises or is None."""
        mock_uploaded = MagicMock()
        mock_uploaded.state = MagicMock()
        mock_uploaded.state.name = "ACTIVE"
        mock_uploaded.name = "files/test-safety"

        mock_resp = MagicMock()
        mock_resp.text = None  # safety filter → no text

        mock_client = MagicMock()
        mock_client.files.upload.return_value = mock_uploaded
        mock_client.files.get.return_value = mock_uploaded
        mock_client.models.generate_content.return_value = mock_resp
        mock_client.files.delete.return_value = None

        with (
            patch.dict("os.environ", {"GOOGLE_API_KEY": "fake-key"}),
            patch("google.genai.Client", return_value=mock_client),
        ):
            # resp.text is None → json.loads(None) → TypeError or similar
            with pytest.raises(Exception):
                _run_salary_gemini(b"%PDF-fake", "test.pdf")

    @patch("pdfplumber.open", side_effect=Exception("no pdfplumber"))
    def test_empty_response_text(self, _mock_plumber):
        """Empty string from Gemini should raise ValueError."""
        mock_uploaded = MagicMock()
        mock_uploaded.state = MagicMock()
        mock_uploaded.state.name = "ACTIVE"
        mock_uploaded.name = "files/test-empty"

        mock_resp = MagicMock()
        mock_resp.text = ""

        mock_client = MagicMock()
        mock_client.files.upload.return_value = mock_uploaded
        mock_client.files.get.return_value = mock_uploaded
        mock_client.models.generate_content.return_value = mock_resp
        mock_client.files.delete.return_value = None

        with (
            patch.dict("os.environ", {"GOOGLE_API_KEY": "fake-key"}),
            patch("google.genai.Client", return_value=mock_client),
        ):
            with pytest.raises(Exception):
                _run_salary_gemini(b"%PDF-fake", "test.pdf")

    def test_missing_api_key_raises_503(self):
        with patch.dict("os.environ", {}, clear=False):
            # Ensure neither GOOGLE_API_KEY nor GEMINI_API_KEY is set
            import os
            old = os.environ.pop("GOOGLE_API_KEY", None)
            old_gemini = os.environ.pop("GEMINI_API_KEY", None)
            try:
                with pytest.raises(Exception) as exc_info:
                    _run_salary_gemini(b"%PDF-fake", "test.pdf")
                assert "503" in str(exc_info.value) or "GOOGLE_API_KEY" in str(exc_info.value)
            finally:
                if old is not None:
                    os.environ["GOOGLE_API_KEY"] = old
                if old_gemini is not None:
                    os.environ["GEMINI_API_KEY"] = old_gemini

    @patch("pdfplumber.open", side_effect=Exception("no pdfplumber"))
    def test_file_processing_timeout(self, _mock_plumber):
        """If Gemini file stays in PROCESSING state, should timeout."""
        mock_uploaded = MagicMock()
        mock_uploaded.state = MagicMock()
        mock_uploaded.state.name = "PROCESSING"
        mock_uploaded.name = "files/test-stuck"

        mock_client = MagicMock()
        mock_client.files.upload.return_value = mock_uploaded
        mock_client.files.get.return_value = mock_uploaded  # always PROCESSING
        mock_client.files.delete.return_value = None

        with (
            patch.dict("os.environ", {"GOOGLE_API_KEY": "fake-key"}),
            patch("google.genai.Client", return_value=mock_client),
            patch("time.sleep"),  # skip real sleeps
            patch("time.time", side_effect=[0, 0, 200]),  # start=0, check=0, check=200 (>120)
        ):
            with pytest.raises(RuntimeError, match="timed out"):
                _run_salary_gemini(b"%PDF-fake", "test.pdf")

    @patch("pdfplumber.open", side_effect=Exception("no pdfplumber"))
    def test_429_retry_exhausted(self, _mock_plumber):
        """If Gemini returns 429 on all 4 attempts, raise RuntimeError."""
        mock_uploaded = MagicMock()
        mock_uploaded.state = MagicMock()
        mock_uploaded.state.name = "ACTIVE"
        mock_uploaded.name = "files/test-429"

        mock_client = MagicMock()
        mock_client.files.upload.return_value = mock_uploaded
        mock_client.files.get.return_value = mock_uploaded
        mock_client.models.generate_content.side_effect = Exception("429 RESOURCE_EXHAUSTED")
        mock_client.files.delete.return_value = None

        with (
            patch.dict("os.environ", {"GOOGLE_API_KEY": "fake-key"}),
            patch("google.genai.Client", return_value=mock_client),
            patch("time.sleep"),
        ):
            with pytest.raises(RuntimeError, match="rate-limited"):
                _run_salary_gemini(b"%PDF-fake", "test.pdf")

        assert mock_client.models.generate_content.call_count == 4

    @patch("pdfplumber.open", side_effect=Exception("no pdfplumber"))
    def test_doc_column_follow_up(self, _mock_plumber):
        """If main extraction lacks DOC column, a follow-up pass should add it."""
        main_response = {
            "district_name": "Test",
            "years": [{
                "school_year": "2025-2026",
                "schedule": [
                    [0, "BA", 45000],
                    [0, "MA", 50000],
                ],
                "extraction_flags": {"confidence": "high"},
            }],
        }
        doc_response = {"lane_name": "DOC", "rows": [[0, 70000], [1, 71000]]}

        call_count = [0]

        def mock_generate(*args, **kwargs):
            call_count[0] += 1
            resp = MagicMock()
            if call_count[0] == 1:
                resp.text = json.dumps(main_response)
            else:
                resp.text = json.dumps(doc_response)
            return resp

        mock_uploaded = MagicMock()
        mock_uploaded.state = MagicMock()
        mock_uploaded.state.name = "ACTIVE"
        mock_uploaded.name = "files/test-doc"

        mock_client = MagicMock()
        mock_client.files.upload.return_value = mock_uploaded
        mock_client.files.get.return_value = mock_uploaded
        mock_client.models.generate_content.side_effect = mock_generate
        mock_client.files.delete.return_value = None

        with (
            patch.dict("os.environ", {"GOOGLE_API_KEY": "fake-key"}),
            patch("google.genai.Client", return_value=mock_client),
            patch("time.sleep"),
        ):
            result = _run_salary_gemini(b"%PDF-fake", "test.pdf")

        schedule = result["years"][0]["schedule"]
        doc_rows = [r for r in schedule if (r[1] if isinstance(r, list) else r.get("education_lane")) == "DOC"]
        assert len(doc_rows) == 2

    @patch("pdfplumber.open", side_effect=Exception("no pdfplumber"))
    def test_progress_callback_called(self, _mock_plumber, gemini_salary_response):
        mock_client = self._build_mocks(gemini_salary_response)
        progress_log = []

        with (
            patch.dict("os.environ", {"GOOGLE_API_KEY": "fake-key"}),
            patch("google.genai.Client", return_value=mock_client),
        ):
            _run_salary_gemini(b"%PDF-fake", "test.pdf", progress_cb=progress_log.append)

        assert len(progress_log) >= 2  # at least "Extracting…" and "Checking…"

    @patch("pdfplumber.open", side_effect=Exception("no pdfplumber"))
    def test_temp_file_cleaned_up(self, _mock_plumber, gemini_salary_response):
        """Temp file should be deleted even on success."""
        mock_client = self._build_mocks(gemini_salary_response)
        created_paths = []

        original_write = Path.unlink

        def track_unlink(self, *args, **kwargs):
            created_paths.append(str(self))
            return original_write(self, *args, **kwargs)

        with (
            patch.dict("os.environ", {"GOOGLE_API_KEY": "fake-key"}),
            patch("google.genai.Client", return_value=mock_client),
            patch.object(Path, "unlink", track_unlink),
        ):
            _run_salary_gemini(b"%PDF-fake", "test.pdf")

        assert len(created_paths) >= 1  # unlink was called


# ===================================================================
# _run_cba_gemini (mocked)
# ===================================================================


class TestRunCbaGemini:
    @patch("pdfplumber.open", side_effect=Exception("no pdfplumber"))
    def test_successful_cba_extraction(self, _mock_plumber):
        cba_response = {
            "meta": {"district": "Test", "effective_years": "2025-26"},
            "rules": {
                "max_entry_experience": {"v": 12, "c": "Art. 5"},
                "bilingual_stipend": {"v": "$3,000", "c": "Art. 8"},
                "longevity_bonuses": [],
                "other_direct_stipends": [],
            },
            "extraction_confidence": {"overall": "high", "fields_not_found": [], "concerns": None},
        }

        mock_resp = MagicMock()
        mock_resp.text = json.dumps(cba_response)

        mock_uploaded = MagicMock()
        mock_uploaded.state = MagicMock()
        mock_uploaded.state.name = "ACTIVE"
        mock_uploaded.name = "files/cba-test"

        mock_client = MagicMock()
        mock_client.files.upload.return_value = mock_uploaded
        mock_client.files.get.return_value = mock_uploaded
        mock_client.models.generate_content.return_value = mock_resp
        mock_client.files.delete.return_value = None

        with (
            patch.dict("os.environ", {"GOOGLE_API_KEY": "fake-key"}),
            patch("google.genai.Client", return_value=mock_client),
        ):
            result = _run_cba_gemini(b"%PDF-fake", "cba.pdf")

        assert result["meta"]["district"] == "Test"
        # _normalize_cba_result should have coerced the dollar string
        assert result["rules"]["bilingual_stipend"]["v"] == 3000.0

    def test_missing_api_key_raises_503(self):
        import os
        old = os.environ.pop("GOOGLE_API_KEY", None)
        old_gemini = os.environ.pop("GEMINI_API_KEY", None)
        try:
            with pytest.raises(Exception) as exc_info:
                _run_cba_gemini(b"%PDF-fake", "test.pdf")
            assert "503" in str(exc_info.value) or "GOOGLE_API_KEY" in str(exc_info.value)
        finally:
            if old is not None:
                os.environ["GOOGLE_API_KEY"] = old
            if old_gemini is not None:
                os.environ["GEMINI_API_KEY"] = old_gemini

    def test_429_retry_exhausted(self):
        mock_uploaded = MagicMock()
        mock_uploaded.state = MagicMock()
        mock_uploaded.state.name = "ACTIVE"
        mock_uploaded.name = "files/cba-429"

        mock_client = MagicMock()
        mock_client.files.upload.return_value = mock_uploaded
        mock_client.files.get.return_value = mock_uploaded
        mock_client.models.generate_content.side_effect = Exception("429 RESOURCE_EXHAUSTED")
        mock_client.files.delete.return_value = None

        with (
            patch.dict("os.environ", {"GOOGLE_API_KEY": "fake-key"}),
            patch("google.genai.Client", return_value=mock_client),
            patch("time.sleep"),
        ):
            with pytest.raises(RuntimeError, match="rate-limited"):
                _run_cba_gemini(b"%PDF-fake", "cba.pdf")

        assert mock_client.models.generate_content.call_count == 4

    def test_file_processing_failed_state(self):
        mock_uploaded = MagicMock()
        mock_uploaded.state = MagicMock()
        mock_uploaded.state.name = "FAILED"
        mock_uploaded.name = "files/cba-failed"

        mock_client = MagicMock()
        mock_client.files.upload.return_value = mock_uploaded
        mock_client.files.get.return_value = mock_uploaded
        mock_client.files.delete.return_value = None

        with (
            patch.dict("os.environ", {"GOOGLE_API_KEY": "fake-key"}),
            patch("google.genai.Client", return_value=mock_client),
        ):
            with pytest.raises(RuntimeError, match="FAILED"):
                _run_cba_gemini(b"%PDF-fake", "cba.pdf")

    def test_file_processing_timeout(self):
        mock_uploaded = MagicMock()
        mock_uploaded.state = MagicMock()
        mock_uploaded.state.name = "PROCESSING"
        mock_uploaded.name = "files/cba-stuck"

        mock_client = MagicMock()
        mock_client.files.upload.return_value = mock_uploaded
        mock_client.files.get.return_value = mock_uploaded
        mock_client.files.delete.return_value = None

        with (
            patch.dict("os.environ", {"GOOGLE_API_KEY": "fake-key"}),
            patch("google.genai.Client", return_value=mock_client),
            patch("time.sleep"),
            patch("time.time", side_effect=[0, 0, 200]),
        ):
            with pytest.raises(RuntimeError, match="timed out"):
                _run_cba_gemini(b"%PDF-fake", "cba.pdf")

    def test_non_429_exception_reraises(self):
        """Non-retryable errors should raise immediately, not retry."""
        mock_uploaded = MagicMock()
        mock_uploaded.state = MagicMock()
        mock_uploaded.state.name = "ACTIVE"
        mock_uploaded.name = "files/cba-err"

        mock_client = MagicMock()
        mock_client.files.upload.return_value = mock_uploaded
        mock_client.files.get.return_value = mock_uploaded
        mock_client.models.generate_content.side_effect = ValueError("bad model")
        mock_client.files.delete.return_value = None

        with (
            patch.dict("os.environ", {"GOOGLE_API_KEY": "fake-key"}),
            patch("google.genai.Client", return_value=mock_client),
        ):
            with pytest.raises(ValueError, match="bad model"):
                _run_cba_gemini(b"%PDF-fake", "cba.pdf")

        # Should NOT have retried
        assert mock_client.models.generate_content.call_count == 1


# ===================================================================
# _run_salary_gemini — gap-row third pass (mocked pdfplumber + Gemini)
# ===================================================================


class TestRunSalaryGeminiGapPass:
    """Tests for the gap-row recovery when pdfplumber detects more steps than Gemini extracted."""

    def _build_mock_client(self, responses):
        """Build mock client that returns responses in sequence."""
        call_idx = [0]

        def mock_generate(*args, **kwargs):
            resp = MagicMock()
            resp.text = responses[min(call_idx[0], len(responses) - 1)]
            call_idx[0] += 1
            return resp

        mock_uploaded = MagicMock()
        mock_uploaded.state = MagicMock()
        mock_uploaded.state.name = "ACTIVE"
        mock_uploaded.name = "files/gap-test"

        mock_client = MagicMock()
        mock_client.files.upload.return_value = mock_uploaded
        mock_client.files.get.return_value = mock_uploaded
        mock_client.models.generate_content.side_effect = mock_generate
        mock_client.files.delete.return_value = None
        return mock_client

    def _build_pdfplumber_mock(self, max_step=10, n_lanes=2):
        """Build mock pdfplumber that returns a table with n_lanes columns and max_step rows."""
        headers = ["Step"] + [f"Lane{i}" for i in range(n_lanes)]
        rows = [[str(s)] + [str(40000 + s * 1000 + i * 100) for i in range(n_lanes)]
                for s in range(1, max_step + 1)]
        table = [headers] + rows

        mock_page = MagicMock()
        mock_page.extract_tables.return_value = [table]

        mock_pdf = MagicMock()
        mock_pdf.pages = [mock_page]
        mock_pdf.__enter__ = lambda s: s
        mock_pdf.__exit__ = MagicMock(return_value=False)
        return mock_pdf

    def test_gap_rows_added(self):
        """When Gemini extracts only steps 0-5 but pdfplumber sees 10, gap pass fills the rest."""
        main_response = json.dumps({
            "district_name": "Gap Test",
            "years": [{
                "school_year": "2025-2026",
                "schedule": [[s, "BA", 45000 + s * 1000] for s in range(6)],
                "extraction_flags": {"confidence": "high"},
            }],
        })
        gap_response = json.dumps({
            "rows": [[s, "BA", 45000 + s * 1000] for s in range(5, 11)],
        })

        mock_client = self._build_mock_client([main_response, gap_response])
        mock_pdf = self._build_pdfplumber_mock(max_step=10, n_lanes=1)

        with (
            patch.dict("os.environ", {"GOOGLE_API_KEY": "fake-key"}),
            patch("google.genai.Client", return_value=mock_client),
            patch("pdfplumber.open", return_value=mock_pdf),
            patch("time.sleep"),
        ):
            result = _run_salary_gemini(b"%PDF-fake", "test.pdf")

        schedule = result["years"][0]["schedule"]
        max_step = max(r[0] if isinstance(r, list) else r.get("experience_years", 0) for r in schedule)
        assert max_step >= 10

    def test_gap_pass_skipped_when_complete(self):
        """When Gemini already extracted all steps, no gap pass should run."""
        main_response = json.dumps({
            "district_name": "Complete",
            "years": [{
                "school_year": "2025-2026",
                "schedule": [[s, "BA", 45000 + s * 1000] for s in range(1, 6)],
                "extraction_flags": {"confidence": "high"},
            }],
        })

        mock_client = self._build_mock_client([main_response])
        mock_pdf = self._build_pdfplumber_mock(max_step=5, n_lanes=1)

        with (
            patch.dict("os.environ", {"GOOGLE_API_KEY": "fake-key"}),
            patch("google.genai.Client", return_value=mock_client),
            patch("pdfplumber.open", return_value=mock_pdf),
            patch("time.sleep"),
        ):
            result = _run_salary_gemini(b"%PDF-fake", "test.pdf")

        # Only 1 call: the main extraction (no DOC follow-up needed since BA has "ba" not doc)
        # DOC pass may still fire, but gap pass should NOT
        schedule = result["years"][0]["schedule"]
        assert len(schedule) == 5

    def test_gap_pass_handles_failure_gracefully(self):
        """If gap pass fails, original data should still be returned."""
        main_response = json.dumps({
            "district_name": "Gap Fail",
            "years": [{
                "school_year": "2025-2026",
                "schedule": [[s, "BA", 45000 + s * 1000] for s in range(3)],
                "extraction_flags": {"confidence": "high"},
            }],
        })

        call_count = [0]

        def mock_generate(*args, **kwargs):
            call_count[0] += 1
            resp = MagicMock()
            if call_count[0] == 1:
                resp.text = main_response
            else:
                raise Exception("Gemini exploded")
            return resp

        mock_uploaded = MagicMock()
        mock_uploaded.state = MagicMock()
        mock_uploaded.state.name = "ACTIVE"
        mock_uploaded.name = "files/gap-fail"

        mock_client = MagicMock()
        mock_client.files.upload.return_value = mock_uploaded
        mock_client.files.get.return_value = mock_uploaded
        mock_client.models.generate_content.side_effect = mock_generate
        mock_client.files.delete.return_value = None

        mock_pdf = self._build_pdfplumber_mock(max_step=10, n_lanes=1)

        with (
            patch.dict("os.environ", {"GOOGLE_API_KEY": "fake-key"}),
            patch("google.genai.Client", return_value=mock_client),
            patch("pdfplumber.open", return_value=mock_pdf),
            patch("time.sleep"),
        ):
            result = _run_salary_gemini(b"%PDF-fake", "test.pdf")

        # Original 3 rows still present
        schedule = result["years"][0]["schedule"]
        assert len(schedule) >= 3

    def test_gap_pass_nested_years_format(self):
        """Gap response in full nested {years: [{schedule: ...}]} format should work."""
        main_response = json.dumps({
            "district_name": "Nested",
            "years": [{
                "school_year": "2025-2026",
                "schedule": [[s, "BA", 45000 + s * 1000] for s in range(3)],
                "extraction_flags": {"confidence": "high"},
            }],
        })
        gap_response = json.dumps({
            "years": [{"schedule": [[s, "BA", 45000 + s * 1000] for s in range(3, 11)]}],
        })

        mock_client = self._build_mock_client([main_response, gap_response])
        mock_pdf = self._build_pdfplumber_mock(max_step=10, n_lanes=1)

        with (
            patch.dict("os.environ", {"GOOGLE_API_KEY": "fake-key"}),
            patch("google.genai.Client", return_value=mock_client),
            patch("pdfplumber.open", return_value=mock_pdf),
            patch("time.sleep"),
        ):
            result = _run_salary_gemini(b"%PDF-fake", "test.pdf")

        schedule = result["years"][0]["schedule"]
        max_step = max(r[0] for r in schedule)
        assert max_step >= 10


# ===================================================================
# _pdf_table_hint — multi-page merging
# ===================================================================


class TestPdfTableHintMultiPage:
    def test_merges_continuation_pages(self):
        """Tables spanning adjacent pages should be merged."""
        headers = ["Step", "BA", "MA"]
        page1_table = [headers] + [[str(s), str(40000 + s * 1000), str(45000 + s * 1000)] for s in range(1, 6)]
        page2_table = [headers] + [[str(s), str(40000 + s * 1000), str(45000 + s * 1000)] for s in range(6, 11)]

        mock_page1 = MagicMock()
        mock_page1.extract_tables.return_value = [page1_table]
        mock_page2 = MagicMock()
        mock_page2.extract_tables.return_value = [page2_table]

        mock_pdf = MagicMock()
        mock_pdf.pages = [mock_page1, mock_page2]
        mock_pdf.__enter__ = lambda s: s
        mock_pdf.__exit__ = MagicMock(return_value=False)

        with patch("pdfplumber.open", return_value=mock_pdf):
            result = _pdf_table_hint(b"fake pdf")

        assert "10 rows" in result
        assert "spanning 2 PDF pages" in result

    def test_skips_non_numeric_header_page(self):
        """A page whose first data row is all text (repeated header) should not merge."""
        headers = ["Step", "BA", "MA"]
        page1_table = [headers] + [["1", "40000", "45000"], ["2", "41000", "46000"], ["3", "42000", "47000"]]
        page2_table = [headers, ["Step", "BA", "MA"], ["More", "text", "here"]]  # repeated header, no data

        mock_page1 = MagicMock()
        mock_page1.extract_tables.return_value = [page1_table]
        mock_page2 = MagicMock()
        mock_page2.extract_tables.return_value = [page2_table]

        mock_pdf = MagicMock()
        mock_pdf.pages = [mock_page1, mock_page2]
        mock_pdf.__enter__ = lambda s: s
        mock_pdf.__exit__ = MagicMock(return_value=False)

        with patch("pdfplumber.open", return_value=mock_pdf):
            result = _pdf_table_hint(b"fake pdf")

        assert "3 rows" in result
        assert "spanning" not in result


# ===================================================================
# _run_salary_gemini — FAILED file state
# ===================================================================


class TestRunSalaryGeminiFailed:
    @patch("pdfplumber.open", side_effect=Exception("no pdfplumber"))
    def test_failed_state_raises(self, _mock_plumber):
        mock_uploaded = MagicMock()
        mock_uploaded.state = MagicMock()
        mock_uploaded.state.name = "FAILED"
        mock_uploaded.name = "files/test-failed"

        mock_client = MagicMock()
        mock_client.files.upload.return_value = mock_uploaded
        mock_client.files.get.return_value = mock_uploaded
        mock_client.files.delete.return_value = None

        with (
            patch.dict("os.environ", {"GOOGLE_API_KEY": "fake-key"}),
            patch("google.genai.Client", return_value=mock_client),
        ):
            with pytest.raises(RuntimeError, match="FAILED"):
                _run_salary_gemini(b"%PDF-fake", "test.pdf")

    @patch("pdfplumber.open", side_effect=Exception("no pdfplumber"))
    def test_non_429_exception_not_retried(self, _mock_plumber):
        """Non-retryable errors should raise on first attempt."""
        mock_uploaded = MagicMock()
        mock_uploaded.state = MagicMock()
        mock_uploaded.state.name = "ACTIVE"
        mock_uploaded.name = "files/test-err"

        mock_client = MagicMock()
        mock_client.files.upload.return_value = mock_uploaded
        mock_client.files.get.return_value = mock_uploaded
        mock_client.models.generate_content.side_effect = ValueError("invalid input")
        mock_client.files.delete.return_value = None

        with (
            patch.dict("os.environ", {"GOOGLE_API_KEY": "fake-key"}),
            patch("google.genai.Client", return_value=mock_client),
        ):
            with pytest.raises(ValueError, match="invalid input"):
                _run_salary_gemini(b"%PDF-fake", "test.pdf")

        assert mock_client.models.generate_content.call_count == 1


# ===================================================================
# _parse_gemini_json — edge cases for truncated repair
# ===================================================================


class TestParseGeminiJsonTruncatedEdge:
    def test_truncated_after_colon_stripped(self):
        """Truncation right after a ':' should strip the incomplete trailing entry."""
        text = '{"years":[{"schedule":[[0,"BA",45000]],"school_year":'
        result = _parse_gemini_json(text)
        assert "years" in result

    def test_deeply_nested_truncation(self):
        text = '{"years":[{"schedule":[[0,"BA",45000],[1,"BA",46000],[2,"BA",'
        result = _parse_gemini_json(text)
        assert "years" in result
        # The incomplete trailing row gets stripped
        schedule = result["years"][0]["schedule"]
        assert len(schedule) >= 2


# ===================================================================
# _sanitize_gemini_response — edge cases
# ===================================================================


class TestSanitizeGeminiResponseEdge:
    def test_non_dict_year_entries_dropped(self):
        raw = {"district_name": "Test", "years": ["not a dict", {"school_year": "2025-2026"}]}
        result = _sanitize_gemini_response(raw)
        assert len(result["years"]) == 1

    def test_non_list_schedule_preserved(self):
        raw = {"district_name": "Test", "years": [{"schedule": "not a list"}]}
        result = _sanitize_gemini_response(raw)
        assert result["years"][0]["schedule"] == "not a list"

    def test_empty_years_array(self):
        raw = {"district_name": "Test", "years": []}
        result = _sanitize_gemini_response(raw)
        assert result["years"] == []


# ===================================================================
# _normalize_cba_result — additional edge cases
# ===================================================================


class TestNormalizeCbaResultEdge:
    def test_invalid_longevity_years_skipped(self):
        data = {"rules": {"longevity_bonuses": [
            {"years_threshold": "not_a_number", "amount": 1000, "type": "flat", "recurring": True},
        ]}}
        result = _normalize_cba_result(data)
        assert result["rules"]["longevity_bonuses"] == []

    def test_longevity_missing_amount_skipped(self):
        data = {"rules": {"longevity_bonuses": [
            {"years_threshold": 20, "amount": None},
        ]}}
        result = _normalize_cba_result(data)
        assert result["rules"]["longevity_bonuses"] == []

    def test_htfme_invalid_v_becomes_none(self):
        data = {"rules": {"hard_to_fill_max_experience": {"v": "not_a_number", "roles": [], "c": None}}}
        result = _normalize_cba_result(data)
        assert result["rules"]["hard_to_fill_max_experience"]["v"] is None

    def test_htfme_non_dict_replaced(self):
        data = {"rules": {"hard_to_fill_max_experience": "garbage"}}
        result = _normalize_cba_result(data)
        assert result["rules"]["hard_to_fill_max_experience"] == {"v": None, "roles": [], "c": None}

    def test_nhp_invalid_max_experience_becomes_none(self):
        data = {"rules": {"new_hire_placement": {"max_experience_credited": "abc", "notes": ""}}}
        result = _normalize_cba_result(data)
        assert result["rules"]["new_hire_placement"]["max_experience_credited"] is None

    def test_other_direct_stipends_non_list(self):
        data = {"rules": {"other_direct_stipends": "not a list"}}
        result = _normalize_cba_result(data)
        assert result["rules"]["other_direct_stipends"] == []

    def test_longevity_invalid_type_defaults_flat(self):
        data = {"rules": {"longevity_bonuses": [
            {"years_threshold": 20, "amount": 1000, "type": "bogus", "recurring": True, "c": None},
        ]}}
        result = _normalize_cba_result(data)
        assert result["rules"]["longevity_bonuses"][0]["type"] == "flat"

    def test_longevity_non_bool_recurring_defaults_true(self):
        data = {"rules": {"longevity_bonuses": [
            {"years_threshold": 20, "amount": 1000, "type": "flat", "recurring": "yes", "c": None},
        ]}}
        result = _normalize_cba_result(data)
        assert result["rules"]["longevity_bonuses"][0]["recurring"] is True

    def test_longevity_step_alias(self):
        """'step' key should be accepted as alias for 'years_threshold'."""
        data = {"rules": {"longevity_bonuses": [
            {"step": 25, "amount": 2000, "type": "flat", "recurring": True, "c": None},
        ]}}
        result = _normalize_cba_result(data)
        assert result["rules"]["longevity_bonuses"][0]["years_threshold"] == 25
