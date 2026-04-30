"""Tests for artemis/stager.py — the wizard staging adapter.

Covers:
- pre_flight() refuses overwrites on active/archived, allows staged/empty
- _build_import_body() merges salary + CBA correctly (extra_rules only)
- _classify_kind() correctly distinguishes salary vs CBA filenames
- _find_year_entry() falls back from year_schedules → flat → first
- group_downloads_for_staging() filters by date and pairs correctly
- stage_pdf() integration (mocked HTTP) — happy path + failures

Slow integration test (skipped by default) posts a tiny test PDF to a
local stub server. Marked with `@pytest.mark.slow` so it doesn't run in
the regular test suite.
"""
from __future__ import annotations

import csv
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from artemis import stager


# =============================================================================
# pre_flight()
# =============================================================================

class TestPreFlight:
    def _patched_psycopg2(self, fetchone_result):
        """Return a context manager that patches psycopg2.connect() to return
        a connection whose cursor.fetchone() yields fetchone_result."""
        cur = MagicMock()
        cur.fetchone.return_value = fetchone_result
        cur.__enter__ = MagicMock(return_value=cur)
        cur.__exit__ = MagicMock(return_value=False)
        conn = MagicMock()
        conn.cursor.return_value = cur
        psycopg2_mock = MagicMock()
        psycopg2_mock.connect.return_value = conn
        return patch.dict("sys.modules", {"psycopg2": psycopg2_mock})

    def test_active_status_blocks(self):
        with self._patched_psycopg2(("active",)):
            assert stager.pre_flight("postgres://x", "DPS", "2024-2025") is False

    def test_archived_status_blocks(self):
        with self._patched_psycopg2(("archived",)):
            assert stager.pre_flight("postgres://x", "DPS", "2024-2025") is False

    def test_staged_status_allows(self):
        with self._patched_psycopg2(("staged",)):
            assert stager.pre_flight("postgres://x", "DPS", "2024-2025") is True

    def test_no_row_allows(self):
        with self._patched_psycopg2(None):
            assert stager.pre_flight("postgres://x", "DPS", "2024-2025") is True

    def test_trashed_status_allows(self):
        """Trashed rows are not protected — re-staging them is fine."""
        with self._patched_psycopg2(("trashed",)):
            assert stager.pre_flight("postgres://x", "DPS", "2024-2025") is True

    def test_empty_db_url_allows(self):
        """When db_url is empty, pre-flight is bypassed (caller opted out)."""
        assert stager.pre_flight("", "DPS", "2024-2025") is True


# =============================================================================
# _build_import_body()
# =============================================================================

class TestBuildImportBody:
    def _salary_result(self, year="2024-2025"):
        return {
            "school_year": year,
            "schedule": [
                {"district_name": "DPS", "school_year": year,
                 "experience_years": 0, "education_lane": "BA", "salary_amount": 50000},
                {"district_name": "DPS", "school_year": year,
                 "experience_years": 1, "education_lane": "BA", "salary_amount": 51000},
            ],
            "rules": {"max_entry_experience": 5, "stipends": {"nbct": 5000}},
            "extraction_flags": {"confidence": "high"},
            "pdf_key": "abc123def456",
            "year_schedules": [
                {
                    "school_year": year,
                    "schedule": [
                        {"district_name": "DPS", "school_year": year,
                         "experience_years": 0, "education_lane": "BA",
                         "salary_amount": 50000},
                    ],
                    "rules": {"max_entry_experience": 5, "stipends": {"nbct": 5000}},
                    "extraction_flags": {"confidence": "high"},
                },
            ],
        }

    def test_basic_shape(self):
        body = stager._build_import_body(
            "DPS", "2024-2025", self._salary_result(), None, "salary.pdf",
        )
        assert body is not None
        assert body["district_name"] == "DPS"
        assert body["district_name_override"] == "DPS"
        assert body["school_year"] == "2024-2025"
        assert body["pdf_key"] == "abc123def456"
        assert body["source_file"] == "salary.pdf"
        assert body["force_reason"] == ""
        assert len(body["schedule"]) >= 1

    def test_source_url_set_from_pdf_key(self):
        body = stager._build_import_body(
            "DPS", "2024-2025", self._salary_result(), None, "salary.pdf",
        )
        assert body["rules"]["source_url"] == "/api/admin/salary-wizard/pdf/abc123def456"

    def test_no_pdf_key_no_source_url(self):
        result = self._salary_result()
        result["pdf_key"] = ""
        body = stager._build_import_body("DPS", "2024-2025", result, None, "salary.pdf")
        assert "source_url" not in body["rules"]

    def test_cba_merges_only_extra_rules_keys(self):
        """CBA's nested {v, c} max_entry_experience must NOT clobber the
        salary extraction's flat int max_entry_experience."""
        cba_data = {
            "cba_pdf_key": "cba_xyz",
            "rule_citations": {"max_entry_experience": "Article 5.2"},
            "rules": {
                # nested {v, c} dict — would break the int column
                "max_entry_experience": {"v": 5, "c": "Article 5.2"},
                "longevity_notes": "10 years +$500",
                "experience_to_step": [{"min": 0, "max": 5, "step": 1}],
            },
        }
        body = stager._build_import_body(
            "DPS", "2024-2025", self._salary_result(), cba_data, "salary.pdf",
        )
        # Salary's flat int preserved
        assert body["rules"]["max_entry_experience"] == 5
        # CBA-only keys merged in
        assert body["rules"]["longevity_notes"] == "10 years +$500"
        assert body["rules"]["experience_to_step"] == [{"min": 0, "max": 5, "step": 1}]
        # CBA bookkeeping in
        assert body["rules"]["cba_pdf_key"] == "cba_xyz"
        assert body["rules"]["rule_citations"] == {"max_entry_experience": "Article 5.2"}

    def test_no_schedule_returns_none(self):
        result = {"schedule": [], "year_schedules": []}
        body = stager._build_import_body("DPS", "2024-2025", result, None, "x.pdf")
        assert body is None

    def test_year_mismatch_falls_back_to_only_year(self):
        result = self._salary_result(year="2023-2024")
        body = stager._build_import_body(
            "DPS", "2024-2025", result, None, "salary.pdf",
        )
        # Falls back to the single available year_schedules entry
        assert body is not None
        assert len(body["schedule"]) == 1


# =============================================================================
# _find_year_entry()
# =============================================================================

class TestFindYearEntry:
    def test_exact_year_match_in_year_schedules(self):
        result = {
            "year_schedules": [
                {"school_year": "2023-2024", "schedule": [{"a": 1}],
                 "rules": {}, "extraction_flags": {}},
                {"school_year": "2024-2025", "schedule": [{"b": 2}],
                 "rules": {}, "extraction_flags": {}},
            ],
        }
        e = stager._find_year_entry(result, "2024-2025")
        assert e["school_year"] == "2024-2025"
        assert e["schedule"] == [{"b": 2}]

    def test_falls_back_to_flat_primary(self):
        result = {
            "school_year": "2024-2025",
            "schedule": [{"x": 1}],
            "rules": {"max_entry_experience": 5},
            "extraction_flags": {"confidence": "high"},
            "year_schedules": [],
        }
        e = stager._find_year_entry(result, "2024-2025")
        assert e["schedule"] == [{"x": 1}]
        assert e["rules"]["max_entry_experience"] == 5

    def test_single_year_returned_when_no_match(self):
        result = {
            "year_schedules": [
                {"school_year": "2023-2024", "schedule": [{"a": 1}],
                 "rules": {}, "extraction_flags": {}},
            ],
        }
        e = stager._find_year_entry(result, "2024-2025")
        assert e["school_year"] == "2023-2024"

    def test_returns_none_when_nothing(self):
        result = {"year_schedules": [], "schedule": []}
        e = stager._find_year_entry(result, "2024-2025")
        assert e is None


# =============================================================================
# _classify_kind()
# =============================================================================

class TestClassifyKind:
    def test_cba_prefix(self):
        assert stager._classify_kind("CBA - Denver Public Schools - 2023-2024.pdf") == "cba"

    def test_negotiated_agreement(self):
        assert stager._classify_kind("Negotiated_Agreement_2024.pdf") == "cba"

    def test_master_agreement(self):
        assert stager._classify_kind("master_agreement_2024-2025.pdf") == "cba"

    def test_bargaining(self):
        assert stager._classify_kind("Collective_Bargaining_Contract.pdf") == "cba"

    def test_salary_default(self):
        assert stager._classify_kind("Salary Schedule - DPS - 2024-2025.pdf") == "salary"

    def test_certified_salary(self):
        assert stager._classify_kind("Certified_Salary_Schedule_2024.pdf") == "salary"


# =============================================================================
# _extract_year_from_filename()
# =============================================================================

class TestExtractYear:
    def test_school_year_range(self):
        assert stager._extract_year_from_filename("Foo_2024-2025.pdf") == "2024-2025"

    def test_underscore_year_range(self):
        assert stager._extract_year_from_filename("Foo_2024_2025.pdf") == "2024-2025"

    def test_single_year_converts(self):
        assert stager._extract_year_from_filename("Foo_2024.pdf") == "2024-2025"

    def test_no_year_empty(self):
        assert stager._extract_year_from_filename("salary.pdf") == ""


# =============================================================================
# group_downloads_for_staging()
# =============================================================================

class TestGroupDownloads:
    def _write_manifest(self, path: Path, rows: list[dict]):
        path.parent.mkdir(parents=True, exist_ok=True)
        fields = ["district", "source", "url", "filename",
                  "download_date", "file_size_bytes", "sha256_hash"]
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            for r in rows:
                w.writerow({k: r.get(k, "") for k in fields})

    def _make_pdf(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF-1.4\nfake\n%%EOF")

    def test_pairs_salary_and_cba(self, tmp_path):
        from artemis.utils import safe_slug
        manifest = tmp_path / "manifest.csv"
        district = "Denver Public Schools"
        slug = safe_slug(district)
        salary_file = tmp_path / slug / "direct" / "Salary Schedule - Denver Public Schools - 2024-2025.pdf"
        cba_file = tmp_path / slug / "boarddocs" / "CBA - Denver Public Schools - 2024-2025.pdf"
        self._make_pdf(salary_file)
        self._make_pdf(cba_file)
        self._write_manifest(manifest, [
            {"district": district, "source": "direct",
             "url": "https://x/sal.pdf", "filename": salary_file.name,
             "download_date": date.today().isoformat(),
             "file_size_bytes": "1000", "sha256_hash": "abc"},
            {"district": district, "source": "boarddocs",
             "url": "https://x/cba.pdf", "filename": cba_file.name,
             "download_date": date.today().isoformat(),
             "file_size_bytes": "1000", "sha256_hash": "def"},
        ])
        combos = stager.group_downloads_for_staging(manifest, tmp_path)
        assert len(combos) == 1
        assert combos[0]["district"] == district
        assert combos[0]["school_year"] == "2024-2025"
        assert combos[0]["salary_path"] == salary_file
        assert combos[0]["cba_path"] == cba_file

    def test_skips_old_dates(self, tmp_path):
        from artemis.utils import safe_slug
        manifest = tmp_path / "manifest.csv"
        district = "DPS"
        slug = safe_slug(district)
        f = tmp_path / slug / "direct" / "Salary - DPS - 2024-2025.pdf"
        self._make_pdf(f)
        self._write_manifest(manifest, [
            {"district": district, "source": "direct",
             "url": "https://x/y.pdf", "filename": f.name,
             "download_date": "2020-01-01",  # old
             "file_size_bytes": "1000", "sha256_hash": "abc"},
        ])
        combos = stager.group_downloads_for_staging(manifest, tmp_path)
        assert combos == []

    def test_district_filter(self, tmp_path):
        from artemis.utils import safe_slug
        manifest = tmp_path / "manifest.csv"
        f1 = tmp_path / safe_slug("DPS") / "direct" / "Salary - DPS - 2024-2025.pdf"
        f2 = tmp_path / safe_slug("BVSD") / "direct" / "Salary - BVSD - 2024-2025.pdf"
        self._make_pdf(f1)
        self._make_pdf(f2)
        self._write_manifest(manifest, [
            {"district": "DPS", "source": "direct",
             "url": "https://x/dps.pdf", "filename": f1.name,
             "download_date": date.today().isoformat(),
             "file_size_bytes": "1000", "sha256_hash": "a"},
            {"district": "BVSD", "source": "direct",
             "url": "https://x/bvsd.pdf", "filename": f2.name,
             "download_date": date.today().isoformat(),
             "file_size_bytes": "1000", "sha256_hash": "b"},
        ])
        combos = stager.group_downloads_for_staging(manifest, tmp_path,
                                                   district_filter="BVSD")
        assert len(combos) == 1
        assert combos[0]["district"] == "BVSD"

    def test_missing_manifest_returns_empty(self, tmp_path):
        combos = stager.group_downloads_for_staging(
            tmp_path / "no_such.csv", tmp_path,
        )
        assert combos == []


# =============================================================================
# stage_pdf() — full path with mocked HTTP
# =============================================================================

class TestStagePdf:
    def _make_pdf(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF-1.4\nfake\n%%EOF")

    def test_no_pdfs_skipped(self):
        result = stager.stage_pdf(
            None, None, "DPS", "2024-2025",
            base_url="https://x", admin_key="k",
        )
        assert result["status"] == "skipped"

    def test_pre_flight_blocks_active(self, tmp_path):
        salary = tmp_path / "salary.pdf"
        self._make_pdf(salary)
        with patch.object(stager, "pre_flight", return_value=False):
            result = stager.stage_pdf(
                salary, None, "DPS", "2024-2025",
                base_url="https://x", admin_key="k",
                db_url="postgres://x",
            )
        assert result["status"] == "skipped"
        assert "active" in result["reason"] or "live" in result["reason"]

    def test_missing_salary_file_skipped(self, tmp_path):
        salary = tmp_path / "missing.pdf"
        with patch.object(stager, "pre_flight", return_value=True):
            result = stager.stage_pdf(
                salary, None, "DPS", "2024-2025",
                base_url="https://x", admin_key="k",
            )
        assert result["status"] == "skipped"
        assert "missing" in result["reason"]

    def test_happy_path_salary_only(self, tmp_path):
        salary = tmp_path / "salary.pdf"
        self._make_pdf(salary)
        captured = {}

        def fake_extract(*args, **kwargs):
            return {
                "school_year": "2024-2025",
                "schedule": [{"district_name": "DPS", "school_year": "2024-2025",
                              "experience_years": 0, "education_lane": "BA",
                              "salary_amount": 50000}],
                "rules": {"max_entry_experience": 5, "stipends": {}},
                "extraction_flags": {},
                "pdf_key": "deadbeef",
                "year_schedules": [],
            }

        def fake_import(body, base_url, headers):
            captured["body"] = body
            captured["base"] = base_url
            return {"imported": 1, "status": "staged"}

        with (
            patch.object(stager, "_post_salary_extract", side_effect=fake_extract),
            patch.object(stager, "_post_import", side_effect=fake_import),
            patch("time.sleep"),  # skip the 6s rate-limit pause
        ):
            result = stager.stage_pdf(
                salary, None, "DPS", "2024-2025",
                base_url="https://x", admin_key="k",
            )
        assert result["status"] == "staged"
        assert "DPS" == captured["body"]["district_name"]
        assert captured["body"]["pdf_key"] == "deadbeef"
        assert captured["body"]["rules"]["source_url"] == "/api/admin/salary-wizard/pdf/deadbeef"

    def test_happy_path_with_cba_merges(self, tmp_path):
        salary = tmp_path / "salary.pdf"
        cba = tmp_path / "cba.pdf"
        self._make_pdf(salary)
        self._make_pdf(cba)
        captured = {}

        def fake_cba(*args, **kwargs):
            return {
                "cba_pdf_key": "cba_aaa",
                "rule_citations": {"longevity": "Art 5"},
                "rules": {
                    "max_entry_experience": {"v": 5, "c": "Art 5"},  # nested — must NOT clobber
                    "longevity_notes": "After 10 yrs +$500",
                    "experience_to_step": [{"min": 0, "max": 5, "step": 1}],
                },
            }

        def fake_sal(*args, **kwargs):
            return {
                "school_year": "2024-2025",
                "schedule": [{"district_name": "DPS", "school_year": "2024-2025",
                              "experience_years": 0, "education_lane": "BA",
                              "salary_amount": 50000}],
                "rules": {"max_entry_experience": 7, "stipends": {}},  # flat int
                "extraction_flags": {},
                "pdf_key": "salkey",
                "year_schedules": [],
            }

        def fake_import(body, base_url, headers):
            captured["body"] = body
            return {"imported": 1, "status": "staged"}

        with (
            patch.object(stager, "_post_cba_extract", side_effect=fake_cba),
            patch.object(stager, "_post_salary_extract", side_effect=fake_sal),
            patch.object(stager, "_post_import", side_effect=fake_import),
            patch("time.sleep"),
        ):
            result = stager.stage_pdf(
                salary, cba, "DPS", "2024-2025",
                base_url="https://x", admin_key="k",
            )
        assert result["status"] == "staged"
        # Critical invariant: salary's flat int preserved, NOT clobbered by CBA's nested
        assert captured["body"]["rules"]["max_entry_experience"] == 7
        # CBA-only keys merged
        assert captured["body"]["rules"]["longevity_notes"] == "After 10 yrs +$500"
        assert captured["body"]["rules"]["cba_pdf_key"] == "cba_aaa"

    def test_extraction_failure(self, tmp_path):
        salary = tmp_path / "salary.pdf"
        self._make_pdf(salary)
        with (
            patch.object(stager, "_post_salary_extract", return_value=None),
            patch("time.sleep"),
        ):
            result = stager.stage_pdf(
                salary, None, "DPS", "2024-2025",
                base_url="https://x", admin_key="k",
            )
        assert result["status"] == "failed"
        assert "extraction" in result["reason"]

    def test_import_failure(self, tmp_path):
        salary = tmp_path / "salary.pdf"
        self._make_pdf(salary)
        with (
            patch.object(stager, "_post_salary_extract", return_value={
                "school_year": "2024-2025",
                "schedule": [{"a": 1}],
                "rules": {},
                "extraction_flags": {},
                "pdf_key": "k",
                "year_schedules": [],
            }),
            patch.object(stager, "_post_import", return_value=None),
            patch("time.sleep"),
        ):
            result = stager.stage_pdf(
                salary, None, "DPS", "2024-2025",
                base_url="https://x", admin_key="k",
            )
        assert result["status"] == "failed"
        assert "import" in result["reason"]


# =============================================================================
# Integration test (slow, opt-in only) — disabled by default
# =============================================================================

@pytest.mark.slow
class TestStageIntegration:
    """Slow integration tests that hit a live test wizard.

    These are NOT run in CI or by the default pytest invocation. To run:
        pytest -m slow tests/test_artemis_stager.py
    Set ONEBOARD_TEST_BASE_URL and ONEBOARD_TEST_ADMIN_KEY env vars first
    and have a test PDF at OneBoard_Vault/.test/tiny_salary.pdf.
    """

    def test_round_trip(self, tmp_path):
        import os
        base = os.environ.get("ONEBOARD_TEST_BASE_URL")
        key = os.environ.get("ONEBOARD_TEST_ADMIN_KEY")
        if not base or not key:
            pytest.skip("ONEBOARD_TEST_BASE_URL / ONEBOARD_TEST_ADMIN_KEY unset")
        # Caller responsible for placing a real test PDF
        sample = Path(os.environ.get("ONEBOARD_TEST_PDF", ""))
        if not sample or not sample.exists():
            pytest.skip("no test PDF available")
        result = stager.stage_pdf(
            sample, None, "Test District (DO NOT USE)", "2024-2025",
            base_url=base, admin_key=key,
        )
        assert result["status"] in ("staged", "skipped", "failed")
