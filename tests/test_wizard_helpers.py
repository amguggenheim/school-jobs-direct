"""Pure-helper tests for `scripts.wizard`.

Targets the audit + outlier + YoY logic plus CSV loaders. The interactive
CLI commands (`cmd_pdf`, `cmd_import`, `cmd_process`) are intentionally
left for end-to-end testing.
"""
from __future__ import annotations

import csv
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# wizard isn't packaged — make sure scripts/ is importable
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import wizard as wz  # type: ignore  # noqa: E402


# ── _parse_int ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("val,expected", [
    ("123", 123),
    ("1,234", 1234),
    ("  42 ", 42),
    ("", None),
    (None, None),
    ("notanint", None),
    ("0", 0),
])
def test_parse_int(val, expected):
    assert wz._parse_int(val) == expected


# ── _load_schedule_csv ─────────────────────────────────────────────────────

def test_load_schedule_csv_skips_malformed_rows(tmp_path):
    p = tmp_path / "schedule.csv"
    p.write_text(
        "district_name,school_year,experience_years,education_lane,salary_amount\n"
        "Adams 12,2025-2026,0,BA,40000\n"
        "Adams 12,2025-2026,not-an-int,BA,42000\n"  # malformed → skip
        "Adams 12,2025-2026,5,MA,50000\n",
        encoding="utf-8",
    )
    rows = wz._load_schedule_csv(p)
    assert len(rows) == 2
    assert rows[0]["experience_years"] == 0
    assert rows[1]["education_lane"] == "MA"


# ── _load_all_rules ────────────────────────────────────────────────────────

def test_load_all_rules_aggregates_files(tmp_path, monkeypatch):
    monkeypatch.setattr(wz, "DATA_DIR", tmp_path)
    (tmp_path / "salary_rules.csv").write_text(
        "district_name,school_year,max_entry_experience,nbct_stipend,notes\n"
        "Adams 12,2025-2026,10,5000,base notes\n",
        encoding="utf-8",
    )
    (tmp_path / "northern_salary_rules.csv").write_text(
        "district_name,school_year,max_entry_experience,nbct_stipend,notes\n"
        "Boulder Valley,2025-2026,7,,nothing\n",
        encoding="utf-8",
    )
    rules = wz._load_all_rules()
    assert "Adams 12" in rules
    assert rules["Adams 12"]["max_entry_experience"] == 10
    assert rules["Adams 12"]["stipends"]["nbct"] == 5000
    assert rules["Boulder Valley"]["stipends"] == {}


# ── _check_yoy ─────────────────────────────────────────────────────────────

def test_check_yoy_returns_none_when_prior_zero():
    assert wz._check_yoy(50000, {"entry_ba_salary": 0, "school_year": "2024"}) is None


def test_check_yoy_flags_identical_salary_as_likely_re_extract():
    msg = wz._check_yoy(50000, {"entry_ba_salary": 50000, "school_year": "2024-2025"})
    assert msg is not None
    assert "identical" in msg.lower()


def test_check_yoy_flags_decrease():
    msg = wz._check_yoy(48000, {"entry_ba_salary": 50000, "school_year": "2024-2025"})
    assert msg is not None
    assert "decreased" in msg.lower() or "regression" in msg.lower()


def test_check_yoy_flags_large_jump():
    msg = wz._check_yoy(56000, {"entry_ba_salary": 50000, "school_year": "2024-2025"})
    # 12% increase → flagged
    assert msg is not None
    assert "jumped" in msg.lower() or ">10%" in msg


def test_check_yoy_returns_none_for_normal_increase():
    # 5% increase → fine
    assert wz._check_yoy(52500, {"entry_ba_salary": 50000, "school_year": "2024"}) is None


# ── _iqr_outlier ───────────────────────────────────────────────────────────

def test_iqr_outlier_returns_none_for_small_sample():
    """Fewer than 3 known districts → no detection."""
    assert wz._iqr_outlier(50000, {"salaries": [40000, 45000], "median": 42500, "count": 2}, "X") is None


def test_iqr_outlier_uses_30pct_fallback_for_3_districts():
    dist = {"salaries": [40000, 50000, 60000], "median": 50000, "count": 3}
    # 50000 vs median 50000 → 0% off → ok
    assert wz._iqr_outlier(50000, dist, "Entry BA") is None
    # 70000 vs median 50000 → 40% off → flagged
    msg = wz._iqr_outlier(70000, dist, "Entry BA")
    assert msg is not None
    assert "above" in msg.lower()


def test_iqr_outlier_uses_iqr_for_large_sample():
    dist = {
        "salaries": sorted([40000, 42000, 45000, 48000, 50000, 52000, 54000, 60000]),
        "median": 49000,
        "count": 8,
    }
    # Inside IQR range — no flag
    assert wz._iqr_outlier(50000, dist, "X") is None
    # Far above upper fence — flagged
    msg = wz._iqr_outlier(120000, dist, "Entry BA")
    assert msg is not None
    assert "outlier" in msg.lower()


# ── _outlier_check ─────────────────────────────────────────────────────────

def test_outlier_check_returns_empty_for_empty_schedule():
    db = MagicMock()
    assert wz._outlier_check([], db) == []


def test_outlier_check_skips_when_dist_too_small():
    schedule = [{"experience_years": 0, "education_lane": "BA", "salary_amount": 50000}]
    db = MagicMock()
    db.get_entry_salary_distribution.return_value = {"salaries": [], "count": 1, "median": 0}
    assert wz._outlier_check(schedule, db) == []


def test_outlier_check_returns_message_for_outlier():
    schedule = [
        {"experience_years": 0, "education_lane": "BA", "salary_amount": 200000},
        {"experience_years": 0, "education_lane": "MA", "salary_amount": 200000},
    ]
    db = MagicMock()
    db.get_entry_salary_distribution.return_value = {
        "salaries": [40000, 42000, 45000, 48000, 50000, 52000, 54000],
        "count": 7,
        "median": 48000,
    }
    issues = wz._outlier_check(schedule, db)
    # Both BA and MA flagged
    assert len(issues) == 2


# ── audit_district — minimal happy path ────────────────────────────────────

def test_audit_district_no_rows_returns_needs_review():
    out = wz.audit_district([], None)
    assert out["status"] == "NEEDS_REVIEW"
    assert "No salary data found" in out["issues"]


def test_audit_district_flags_low_extraction_confidence():
    rows = [{"experience_years": 0, "education_lane": "BA", "salary_amount": 50000,
             "school_year": "2025-2026", "district_name": "X"}]
    flags = {"confidence": "low", "concerns": "blurry table"}
    out = wz.audit_district(rows, None, extraction_flags=flags)
    assert any("LOW" in i for i in out["issues"])


def test_audit_district_flags_proposed_doc_status():
    rows = [{"experience_years": 0, "education_lane": "BA", "salary_amount": 50000,
             "school_year": "2025-2026", "district_name": "X"}]
    flags = {"document_status": "Proposed"}
    out = wz.audit_district(rows, None, extraction_flags=flags)
    assert any("Proposed" in i for i in out["issues"])


def test_audit_district_flags_wrong_employee_classification():
    rows = [{"experience_years": 0, "education_lane": "BA", "salary_amount": 50000,
             "school_year": "2025-2026", "district_name": "X"}]
    flags = {"employee_classification": "Classified support staff"}
    out = wz.audit_district(rows, None, extraction_flags=flags)
    assert any("classified" in i.lower() for i in out["issues"])


def test_audit_district_flags_missing_classification():
    rows = [{"experience_years": 0, "education_lane": "BA", "salary_amount": 50000,
             "school_year": "2025-2026", "district_name": "X"}]
    # Non-empty flags WITHOUT employee_classification → triggers the missing flag
    out = wz.audit_district(rows, None, extraction_flags={"document_status": "Adopted"})
    assert any("employee_classification" in i for i in out["issues"])


def test_audit_district_flags_procomp_pay_model():
    rows = [{"experience_years": 0, "education_lane": "BA", "salary_amount": 50000,
             "school_year": "2025-2026", "district_name": "X"}]
    rules = {
        "pay_model": "procomp",
        "compensation_addons": {
            "model_name": "ProComp",
            "total_max_addon": 15000,
            "note": "Add-ons cover differentials.",
        },
    }
    out = wz.audit_district(rows, rules)
    assert any("ProComp" in i or "BASE salary" in i for i in out["issues"])


def test_audit_district_flags_unparseable_effective_date():
    rows = [{"experience_years": 0, "education_lane": "BA", "salary_amount": 50000,
             "school_year": "2025-2026", "district_name": "X"}]
    flags = {"effective_date": "not-a-date", "employee_classification": "Certified Teacher"}
    out = wz.audit_district(rows, None, extraction_flags=flags)
    assert any("could not be parsed" in i for i in out["issues"])


# ── _gemini_result_to_rows ─────────────────────────────────────────────────

def test_gemini_result_to_rows_legacy_single_year():
    result = {
        "district_name": "Adams 12",
        "school_year": "2025-2026",
        "schedule": [
            {"experience_years": 0, "education_lane": "BA", "salary_amount": 50000},
            {"experience_years": 1, "education_lane": "BA", "salary_amount": 51000},
        ],
        "rules": {"max_entry_experience": "10"},
    }
    out = wz._gemini_result_to_rows(result)
    assert len(out) == 1
    name, year, rows, rules, flags = out[0]
    assert name == "Adams 12"
    assert year == "2025-2026"
    assert len(rows) == 2
    assert rules["max_entry_experience"] == 10


def test_gemini_result_to_rows_multi_year():
    result = {
        "district_name": "Adams 12",
        "years": [
            {"school_year": "2024-2025", "schedule": [
                {"experience_years": 0, "education_lane": "BA", "salary_amount": 48000},
            ], "rules": {}},
            {"school_year": "2025-2026", "schedule": [
                {"experience_years": 0, "education_lane": "BA", "salary_amount": 50000},
            ], "rules": {}},
        ],
    }
    out = wz._gemini_result_to_rows(result)
    assert len(out) == 2
    assert {y for _, y, *_ in out} == {"2024-2025", "2025-2026"}


def test_gemini_result_to_rows_requires_district_name():
    with pytest.raises(ValueError, match="district_name"):
        wz._gemini_result_to_rows({"district_name": ""})


def test_gemini_result_to_rows_skips_malformed_rows(caplog):
    result = {
        "district_name": "X",
        "school_year": "2025",
        "schedule": [
            {"experience_years": 0, "education_lane": "BA", "salary_amount": 50000},
            {"experience_years": "garbage", "education_lane": "BA", "salary_amount": 51000},
            {"experience_years": 2, "education_lane": "BA", "salary_amount": 52000},
        ],
    }
    out = wz._gemini_result_to_rows(result)
    name, year, rows, *_ = out[0]
    assert len(rows) == 2  # malformed dropped


def test_gemini_result_to_rows_normalizes_longevity_bonuses():
    result = {
        "district_name": "X",
        "school_year": "2025",
        "schedule": [{"experience_years": 0, "education_lane": "BA", "salary_amount": 50000}],
        "rules": {
            "longevity_bonuses": [
                {"step": "10", "amount": "1500", "note": "10yr"},
                {"step": "garbage", "amount": "2000"},     # invalid step
                {"step": "20", "amount": "0"},             # zero amount → dropped
            ],
        },
    }
    *_, rules, _ = wz._gemini_result_to_rows(result)[0]
    assert len(rules["longevity_bonuses"]) == 1
    assert rules["longevity_bonuses"][0]["step"] == 10
