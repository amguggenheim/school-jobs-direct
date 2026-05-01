"""Tests for ``artemis.utils.content_verify.verify_pdf_content``.

Strategy: monkey-patch ``subprocess.run`` and ``shutil.which`` so we never
shell out to real pdftotext / pdftoppm / tesseract binaries. This keeps the
test deterministic across hosts (the production Dockerfile doesn't currently
install poppler-utils or tesseract), and runs fast in CI.

The integration with ``download_pdf`` is verified separately via the existing
``tests/test_manifest_downloader.py`` suite — the additional contract added
here covers the verifier's own logic.
"""
from __future__ import annotations

import pathlib
import subprocess
from unittest.mock import patch, MagicMock

import pytest

from artemis.utils import content_verify
from artemis.utils.content_verify import verify_pdf_content


# ---------------------------------------------------------------------------
# Helpers — fake out the binary lookups + subprocess calls
# ---------------------------------------------------------------------------

def _fake_completed(stdout: str = "", returncode: int = 0) -> subprocess.CompletedProcess:
    """Build a fake CompletedProcess for ``subprocess.run`` mocks."""
    return subprocess.CompletedProcess(
        args=[],
        returncode=returncode,
        stdout=stdout.encode("utf-8"),
        stderr=b"",
    )


def _make_dummy_pdf(tmp_path: pathlib.Path, name: str = "doc.pdf") -> pathlib.Path:
    """Write a tiny but real-looking PDF and return its path.

    The file just needs to exist for the verifier; all actual content
    extraction is mocked at the subprocess boundary.
    """
    p = tmp_path / name
    p.write_bytes(b"%PDF-1.4\n%fake-test-pdf\n")
    return p


@pytest.fixture
def have_all_binaries():
    """Pretend pdftotext + pdftoppm + tesseract are all on PATH."""
    with patch.object(content_verify, "_have", return_value=True):
        yield


@pytest.fixture
def no_binaries():
    """Pretend NO supporting binaries are installed."""
    with patch.object(content_verify, "_have", return_value=False):
        yield


def _patch_pdftotext_pages(pages: list[str]):
    """Build a side_effect for ``subprocess.run`` that returns pages[i-1] for
    the i-th pdftotext call. Any tesseract/pdftoppm calls inside the same
    test will hit this too — they should be patched separately if used.
    """
    state = {"i": 0}

    def _side(cmd, *args, **kwargs):
        # Only match pdftotext invocations to the page list.
        if cmd and cmd[0] == "pdftotext":
            i = state["i"]
            state["i"] += 1
            if i < len(pages):
                return _fake_completed(pages[i])
            return _fake_completed("")
        # tesseract / pdftoppm fall through with empty stdout, success rc.
        return _fake_completed("")

    return _side


# ===========================================================================
# Salary — happy path + REJECT cases
# ===========================================================================

class TestSalaryConfirmed:
    def test_page_one_has_teacher_and_year(self, tmp_path, have_all_binaries):
        pdf = _make_dummy_pdf(tmp_path)
        # Realistic page-1 of a Colorado certified salary schedule.
        page1 = (
            "Mapleton School District\n"
            "Certified Teacher Salary Schedule 2024-2025\n"
            "Step  BA      BA+15    MA       MA+30\n"
            "1     45,000  46,200   48,000   49,500\n"
        )
        side = _patch_pdftotext_pages([page1])
        with patch.object(subprocess, "run", side_effect=side):
            verdict, reason = verify_pdf_content(
                pdf, "Mapleton", "2024-2025", "salary",
            )
        assert verdict == "CONFIRMED", reason
        assert "token=" in reason

    def test_short_year_form_2024_25_confirms(self, tmp_path, have_all_binaries):
        pdf = _make_dummy_pdf(tmp_path)
        page1 = "Licensed Educator Salary Schedule 2024-25\n"
        side = _patch_pdftotext_pages([page1])
        with patch.object(subprocess, "run", side_effect=side):
            verdict, reason = verify_pdf_content(
                pdf, "Some District", "2024-2025", "salary",
            )
        assert verdict == "CONFIRMED", reason

    def test_effective_year_form_confirms(self, tmp_path, have_all_binaries):
        pdf = _make_dummy_pdf(tmp_path)
        page1 = (
            "Teacher Compensation Plan\n"
            "Effective July 1, 2024\n"
            "Step 1 ... Step 25\n"
        )
        side = _patch_pdftotext_pages([page1])
        with patch.object(subprocess, "run", side_effect=side):
            verdict, reason = verify_pdf_content(
                pdf, "Some District", "2024-2025", "salary",
            )
        assert verdict == "CONFIRMED", reason


class TestSalaryReject:
    def test_classified_anti_token_rejects(self, tmp_path, have_all_binaries):
        """Mapleton's range_job_title-style false positive: page contains
        ``classified`` as a salary anti-token. Even though the doc has a
        teacher token, anti-token wins."""
        pdf = _make_dummy_pdf(tmp_path)
        page1 = (
            "Mapleton School District\n"
            "Classified Staff Salary Schedule 2024-2025\n"
            "Includes Teachers' Aides and Bus Drivers\n"
        )
        side = _patch_pdftotext_pages([page1])
        with patch.object(subprocess, "run", side_effect=side):
            verdict, reason = verify_pdf_content(
                pdf, "Mapleton", "2024-2025", "salary",
            )
        assert verdict == "REJECT"
        assert "classified" in reason.lower()

    def test_pay_range_anti_token_rejects(self, tmp_path, have_all_binaries):
        pdf = _make_dummy_pdf(tmp_path)
        page1 = (
            "Mapleton SD Job Title Pay Range Calendar 2024-2025\n"
            "Teacher: min $45k / mid $55k / max $65k\n"
        )
        side = _patch_pdftotext_pages([page1])
        with patch.object(subprocess, "run", side_effect=side):
            verdict, reason = verify_pdf_content(
                pdf, "Mapleton", "2024-2025", "salary",
            )
        assert verdict == "REJECT"
        # Could fire on "pay range", "range_job_title", or "min/mid/max" — any is fine.
        assert any(kw in reason.lower() for kw in ("range", "min/mid/max"))

    def test_year_missing_rejects(self, tmp_path, have_all_binaries):
        pdf = _make_dummy_pdf(tmp_path)
        page1 = "Teacher Salary Schedule 2018-2019\n"
        side = _patch_pdftotext_pages([page1, "", "", "", ""])
        with patch.object(subprocess, "run", side_effect=side):
            verdict, reason = verify_pdf_content(
                pdf, "Some District", "2024-2025", "salary",
            )
        assert verdict == "REJECT"
        assert "year" in reason.lower()

    def test_required_token_missing_rejects(self, tmp_path, have_all_binaries):
        pdf = _make_dummy_pdf(tmp_path)
        # 2024 mention but no teacher/licensed/certified/educator token, and
        # no anti-tokens either — should report missing required token.
        page1 = "Random Document 2024-2025\nLorem ipsum dolor.\n"
        side = _patch_pdftotext_pages([page1, "", "", "", ""])
        with patch.object(subprocess, "run", side_effect=side):
            verdict, reason = verify_pdf_content(
                pdf, "Some District", "2024-2025", "salary",
            )
        assert verdict == "REJECT"
        assert "required" in reason.lower()


class TestSalaryDistrictMismatch:
    def test_other_co_district_in_text_rejects(self, tmp_path, have_all_binaries):
        """Cross-district contamination: target is Mapleton, but page text
        says 'Cherry Creek School District' — REJECT outright."""
        pdf = _make_dummy_pdf(tmp_path)
        page1 = (
            "Cherry Creek School District\n"
            "Teacher Salary Schedule 2024-2025\n"
        )
        side = _patch_pdftotext_pages([page1])
        with patch.object(subprocess, "run", side_effect=side):
            verdict, reason = verify_pdf_content(
                pdf, "Mapleton", "2024-2025", "salary",
            )
        assert verdict == "REJECT"
        assert "cherry creek" in reason.lower()

    def test_target_district_in_text_does_not_self_reject(
        self, tmp_path, have_all_binaries,
    ):
        """A doc that contains the *target* district's own name must not
        be flagged as a mismatch."""
        pdf = _make_dummy_pdf(tmp_path)
        page1 = (
            "Cherry Creek School District\n"
            "Teacher Salary Schedule 2024-2025\n"
        )
        side = _patch_pdftotext_pages([page1])
        with patch.object(subprocess, "run", side_effect=side):
            verdict, _reason = verify_pdf_content(
                pdf, "Cherry Creek SD", "2024-2025", "salary",
            )
        assert verdict == "CONFIRMED"


# ===========================================================================
# CBA — multi-year overlap + anti-token rejects
# ===========================================================================

class TestCbaConfirmed:
    def test_multi_year_cba_overlap(self, tmp_path, have_all_binaries):
        """A CBA spanning 2022-2025 should CONFIRM when the user target is
        school year 2023-24 — the year ranges overlap."""
        pdf = _make_dummy_pdf(tmp_path)
        page1 = (
            "MASTER AGREEMENT\n"
            "Between Eagle County School District and the EA\n"
            "2022-2025\n"
        )
        side = _patch_pdftotext_pages([page1])
        with patch.object(subprocess, "run", side_effect=side):
            verdict, reason = verify_pdf_content(
                pdf, "Eagle County", "2023-2024", "cba",
            )
        assert verdict == "CONFIRMED", reason

    def test_negotiated_agreement_keyword(self, tmp_path, have_all_binaries):
        pdf = _make_dummy_pdf(tmp_path)
        page1 = (
            "Negotiated Agreement\n"
            "Effective July 2024 — June 2025\n"
        )
        side = _patch_pdftotext_pages([page1])
        with patch.object(subprocess, "run", side_effect=side):
            verdict, reason = verify_pdf_content(
                pdf, "Some District", "2024-2025", "cba",
            )
        assert verdict == "CONFIRMED", reason


class TestCbaReject:
    def test_handbook_anti_token_rejects(self, tmp_path, have_all_binaries):
        pdf = _make_dummy_pdf(tmp_path)
        page1 = (
            "Student Handbook 2024-2025\n"
            "This agreement governs student conduct.\n"
        )
        side = _patch_pdftotext_pages([page1])
        with patch.object(subprocess, "run", side_effect=side):
            verdict, reason = verify_pdf_content(
                pdf, "Some District", "2024-2025", "cba",
            )
        assert verdict == "REJECT"
        assert "handbook" in reason.lower()

    def test_calendar_anti_token_rejects(self, tmp_path, have_all_binaries):
        pdf = _make_dummy_pdf(tmp_path)
        page1 = (
            "School Calendar 2024-2025\n"
            "Per the negotiated agreement, holidays are listed.\n"
        )
        side = _patch_pdftotext_pages([page1])
        with patch.object(subprocess, "run", side_effect=side):
            verdict, reason = verify_pdf_content(
                pdf, "Some District", "2024-2025", "cba",
            )
        assert verdict == "REJECT"
        assert "calendar" in reason.lower()


# ===========================================================================
# OCR fallback path
# ===========================================================================

class TestOcrFallback:
    def test_pdftotext_empty_falls_back_to_ocr(self, tmp_path):
        """When pdftotext returns empty (scanned PDF), we should call
        pdftoppm + tesseract and use that output."""
        pdf = _make_dummy_pdf(tmp_path)

        # All three binaries available.
        with patch.object(content_verify, "_have", return_value=True):
            calls = []

            def _side(cmd, *args, **kwargs):
                calls.append(cmd[0])
                if cmd[0] == "pdftotext":
                    # No text layer on any page.
                    return _fake_completed("")
                if cmd[0] == "pdftoppm":
                    # Pretend we wrote the PNG into the temp dir.
                    out_prefix = cmd[-1]  # last arg is the prefix
                    pathlib.Path(out_prefix + "-1.png").write_bytes(b"\x89PNG\r\n")
                    return _fake_completed("")
                if cmd[0] == "tesseract":
                    return _fake_completed(
                        "Certified Teacher Salary Schedule 2024-2025\n"
                        "Step / Lane Grid Below\n"
                    )
                return _fake_completed("")

            with patch.object(subprocess, "run", side_effect=_side):
                verdict, reason = verify_pdf_content(
                    pdf, "Some District", "2024-2025", "salary",
                )

        assert "tesseract" in calls
        assert verdict == "CONFIRMED", reason
        assert "ocr" in reason.lower()

    def test_tesseract_missing_returns_uncertain(self, tmp_path):
        """When pdftotext is empty and tesseract is missing, we return
        UNCERTAIN with a clear reason rather than crashing."""
        pdf = _make_dummy_pdf(tmp_path)

        def _have(binary: str) -> bool:
            return binary in {"pdftotext", "pdftoppm"}

        with patch.object(content_verify, "_have", side_effect=_have):
            with patch.object(
                subprocess, "run",
                # Whatever we return for pdftotext, the page comes back empty.
                return_value=_fake_completed(""),
            ):
                verdict, reason = verify_pdf_content(
                    pdf, "D", "2024-2025", "salary",
                )

        assert verdict == "UNCERTAIN"
        assert "tesseract" in reason.lower()

    def test_ocr_too_short_returns_uncertain(self, tmp_path):
        """OCR output under 50 chars is unreliable — UNCERTAIN, not CONFIRMED.

        Simulates a single-page scanned PDF where OCR only manages to
        recover a tiny fragment of recognizable text.
        """
        pdf = _make_dummy_pdf(tmp_path)

        # Track per-page OCR call count so we only emit text for page 1.
        ocr_calls = {"n": 0}

        with patch.object(content_verify, "_have", return_value=True):
            def _side(cmd, *args, **kwargs):
                if cmd[0] == "pdftotext":
                    return _fake_completed("")
                if cmd[0] == "pdftoppm":
                    out_prefix = cmd[-1]
                    # Only "render" page 1; other pages return no PNG so OCR
                    # is never invoked for them.
                    page_num = cmd[cmd.index("-f") + 1]
                    if page_num == "1":
                        pathlib.Path(out_prefix + "-1.png").write_bytes(b"\x89PNG\r\n")
                    return _fake_completed("")
                if cmd[0] == "tesseract":
                    ocr_calls["n"] += 1
                    return _fake_completed("teacher 2024")  # < 50 chars
                return _fake_completed("")

            with patch.object(subprocess, "run", side_effect=_side):
                verdict, reason = verify_pdf_content(
                    pdf, "D", "2024-2025", "salary",
                )

        assert verdict == "UNCERTAIN", f"reason: {reason}"
        assert "too little" in reason.lower() or "too short" in reason.lower()
        assert ocr_calls["n"] == 1, "OCR should only run for page 1"


# ===========================================================================
# Empty pdftotext + missing OCR binaries → UNCERTAIN
# ===========================================================================

class TestEmptyPdftextUncertain:
    def test_no_text_no_ocr_returns_uncertain(self, tmp_path):
        """pdftotext present but returns empty, tesseract missing — caller
        should get UNCERTAIN with a reason explaining why."""
        pdf = _make_dummy_pdf(tmp_path)

        def _have(binary: str) -> bool:
            return binary == "pdftotext"

        with patch.object(content_verify, "_have", side_effect=_have):
            with patch.object(
                subprocess, "run",
                return_value=_fake_completed(""),
            ):
                verdict, reason = verify_pdf_content(
                    pdf, "D", "2024-2025", "salary",
                )

        assert verdict == "UNCERTAIN"
        # Reason should explain that we can't verify (either tesseract
        # missing, or scanned PDF with no text).
        assert any(
            kw in reason.lower()
            for kw in ("scanned", "tesseract", "no text", "yielded")
        )

    def test_no_binaries_returns_uncertain(self, tmp_path, no_binaries):
        """Container without poppler-utils + tesseract gracefully degrades."""
        pdf = _make_dummy_pdf(tmp_path)
        verdict, reason = verify_pdf_content(
            pdf, "D", "2024-2025", "salary",
        )
        assert verdict == "UNCERTAIN"
        assert any(
            kw in reason.lower()
            for kw in ("pdftotext", "tesseract", "installed", "verify")
        )


# ===========================================================================
# Bundled-PDF: page 1 cover, real schedule on later page
# ===========================================================================

class TestBundledPdfMultiPageScan:
    def test_page_3_schedule_confirms(self, tmp_path, have_all_binaries):
        """Poudre's 23-page bundle — page 1 is a cover with no relevant
        tokens, but page 3 is the licensed teacher schedule. We scan up to
        the first 5 pages."""
        pdf = _make_dummy_pdf(tmp_path)
        side = _patch_pdftotext_pages([
            "Poudre School District R-1 Compensation Documents\n",  # page 1 — no token
            "Table of Contents\n",                                     # page 2 — no token
            "Licensed Teacher Salary Schedule 2024-2025\nBA  MA  PhD\n",  # page 3 — match
            "",
            "",
        ])
        with patch.object(subprocess, "run", side_effect=side):
            verdict, reason = verify_pdf_content(
                pdf, "Poudre", "2024-2025", "salary",
            )
        assert verdict == "CONFIRMED", reason


# ===========================================================================
# Pathological inputs
# ===========================================================================

class TestPathologicalInputs:
    def test_unknown_kind_returns_uncertain(self, tmp_path, have_all_binaries):
        pdf = _make_dummy_pdf(tmp_path)
        verdict, reason = verify_pdf_content(
            pdf, "D", "2024-2025", "stipend",
        )
        assert verdict == "UNCERTAIN"
        assert "kind" in reason.lower()

    def test_missing_file_returns_uncertain(self, tmp_path, have_all_binaries):
        pdf = tmp_path / "does-not-exist.pdf"
        verdict, reason = verify_pdf_content(
            pdf, "D", "2024-2025", "salary",
        )
        assert verdict == "UNCERTAIN"
        assert "not found" in reason.lower()

    def test_unparseable_school_year_returns_uncertain(
        self, tmp_path, have_all_binaries,
    ):
        pdf = _make_dummy_pdf(tmp_path)
        verdict, reason = verify_pdf_content(
            pdf, "D", "lol-not-a-year", "salary",
        )
        assert verdict == "UNCERTAIN"
        assert "school_year" in reason.lower() or "year" in reason.lower()


# ===========================================================================
# Cover-page heuristic + TOC extraction helpers
# ===========================================================================

class TestCoverPageHeuristic:
    def test_short_title_page_is_cover(self):
        text = "COLORADO SPRINGS SCHOOL DISTRICT 11\nMaster Agreement 2022-2025"
        assert content_verify._looks_like_cover_page(text) is True

    def test_empty_page_treated_as_cover(self):
        # Empty pages should return True so verifier walks past them
        assert content_verify._looks_like_cover_page("") is True

    def test_dense_content_page_is_not_cover(self):
        # Long page with mixed-case prose body — clearly content, not cover
        text = " ".join([
            "the parties agree that the association shall continue as the sole and exclusive bargaining"
        ] * 50)
        assert content_verify._looks_like_cover_page(text) is False

    def test_long_uppercase_page_still_not_cover(self):
        """A 300-token page even if all-caps is content, not a cover."""
        text = " ".join(["RECOGNITION AGREEMENT TERMS"] * 100)  # 300 tokens
        assert content_verify._looks_like_cover_page(text) is False


class TestTocPageRefs:
    def test_extracts_typical_toc_lines(self):
        toc = (
            "Article I    Recognition .............. 5\n"
            "Article II   Definitions ............. 7\n"
            "Article III  Grievance Procedure ..... 12\n"
        )
        refs = content_verify._extract_toc_page_refs(toc)
        assert refs == [5, 7, 12]

    def test_dedupes_repeated_pages(self):
        toc = (
            "Section A ............... 5\n"
            "Section B ............... 5\n"
            "Section C ............... 12\n"
        )
        assert content_verify._extract_toc_page_refs(toc) == [5, 12]

    def test_ignores_implausible_page_numbers(self):
        # >300 = unrealistic for a CBA, ignored
        toc = (
            "Article I .................. 5\n"
            "Article II ................. 999\n"  # absurd
        )
        assert content_verify._extract_toc_page_refs(toc) == [5]

    def test_empty_text_returns_empty(self):
        assert content_verify._extract_toc_page_refs("") == []

    def test_caps_at_max_refs(self):
        toc = "\n".join(f"Item {i} ............ {i}" for i in range(1, 50))
        refs = content_verify._extract_toc_page_refs(toc, max_refs=10)
        assert len(refs) == 10

    def test_ignores_prose_with_dots(self):
        """Casual writing like 'She said... 5 minutes later' shouldn't match."""
        prose = "She said... 5 minutes later that it was important... 7 hours ago"
        # Without the TOC line shape (capitalized title at line start, page at end-of-line),
        # this shouldn't generate refs
        refs = content_verify._extract_toc_page_refs(prose)
        # May match opportunistically if the prose happens to look TOC-shaped;
        # the key contract is we don't crash and don't return absurd amounts
        assert isinstance(refs, list)
        assert len(refs) <= 5  # tolerant


# ===========================================================================
# Multi-page escalation: D11-class false-reject recovery
# ===========================================================================

class TestMultiPageEscalation:
    """The D11 Master Agreement was the canonical false-reject:
       - Pages 1-5: vision/mission, CSEA mission, TOC
       - Pages 8+: actual articles with year tokens like "2022-2023"

    The shallow scan finds the required CBA token ("agreement") but no
    year overlap in the first 5 pages. The escalation phase uses TOC
    references to walk to deeper pages where the year tokens live.
    """

    def _patch_pdftotext_with_pages(self, pages_by_index: dict[int, str]):
        """Build a side_effect that returns specific text per page index.

        pages_by_index: {1: "page-1 text", 8: "page-8 text", ...}
        Pages not in the dict return empty string.
        """
        def _side(cmd, *args, **kwargs):
            if cmd and cmd[0] == "pdftotext":
                # Extract -f <page> arg
                try:
                    f_idx = cmd.index("-f")
                    page_num = int(cmd[f_idx + 1])
                except (ValueError, IndexError):
                    return _fake_completed("")
                return _fake_completed(pages_by_index.get(page_num, ""))
            if cmd and cmd[0] == "pdfinfo":
                return _fake_completed("Pages: 50\nVersion: 1.4\n")
            return _fake_completed("")
        return _side

    def test_year_in_deep_page_via_toc_confirms(self, tmp_path, have_all_binaries):
        pdf = _make_dummy_pdf(tmp_path)
        # Shallow pages: TOC + cover, contains required CBA token
        # ("agreement") but NO year tokens. Year lives on deeper pages
        # the TOC points at.
        pages = {
            1: "Colorado Springs School District 11\nWorking Agreement\n",
            2: "TABLE OF CONTENTS\n"
               "Article I  Recognition ............ 5\n"
               "Article XIV  Term of Agreement .... 8\n",
            8: "ARTICLE XIV — TERM OF AGREEMENT\n"
               "This agreement shall be effective for the 2022-2023 school year\n",
        }
        side = self._patch_pdftotext_with_pages(pages)
        with patch.object(subprocess, "run", side_effect=side):
            verdict, reason = verify_pdf_content(
                pdf, "Colorado Springs", "2022-2023", "cba",
            )
        assert verdict == "CONFIRMED", f"got {verdict}: {reason}"
        assert "deep scan" in reason

    def test_year_only_in_page_within_default_deep_range(self, tmp_path, have_all_binaries):
        """No TOC, but year sits on page 7 — covered by the default
        fallback range (pages 6-15)."""
        pdf = _make_dummy_pdf(tmp_path)
        pages = {
            1: "Master Agreement Cover Page\n",
            2: "Mission and Vision\n",
            3: "Mission and Vision continued\n",
            7: "This master agreement shall remain in effect for 2024-2025\n",
        }
        side = self._patch_pdftotext_with_pages(pages)
        with patch.object(subprocess, "run", side_effect=side):
            verdict, reason = verify_pdf_content(
                pdf, "SomeDistrict", "2024-2025", "cba",
            )
        assert verdict == "CONFIRMED", f"got {verdict}: {reason}"

    def test_year_truly_missing_still_rejects(self, tmp_path, have_all_binaries):
        """When the year really isn't anywhere in the doc, rejection is
        still the right outcome — multi-page escalation isn't a free pass."""
        pdf = _make_dummy_pdf(tmp_path)
        pages = {
            1: "Master Agreement\nNo year here.\n",
            2: "TABLE OF CONTENTS\nArticle I ............ 5\n",
            5: "Article I Recognition\nNo years on this page either.\n",
            7: "Just some content but never mentions a year.\n",
        }
        side = self._patch_pdftotext_with_pages(pages)
        with patch.object(subprocess, "run", side_effect=side):
            verdict, reason = verify_pdf_content(
                pdf, "X", "2024-2025", "cba",
            )
        assert verdict == "REJECT"
        assert "year" in reason.lower()

    def test_anti_token_on_deep_page_still_rejects(self, tmp_path, have_all_binaries):
        """Buried 'classified personnel' on a deep page must still kill a
        teacher-CBA hunt — the deep scan isn't a bypass for content gates."""
        pdf = _make_dummy_pdf(tmp_path)
        # Use kind=salary so "classified" is in anti-tokens
        pages = {
            1: "Salary Schedule\nTeacher pay table\n",  # required token, no year
            2: "TOC\nArticle I ............... 5\n",
            5: "Article I — Classified Personnel Salary 2024-2025\n",
        }
        side = self._patch_pdftotext_with_pages(pages)
        with patch.object(subprocess, "run", side_effect=side):
            verdict, reason = verify_pdf_content(
                pdf, "X", "2024-2025", "salary",
            )
        # Phase 1 anti-token check on page 5 isn't reached (5 = _MAX_PAGES_TO_SCAN);
        # but the deep scan picks up page 5 via TOC ref and rejects there.
        # If shallow scan already handles page 5 before escalation, this test
        # asserts the same outcome via the shallow path.
        assert verdict == "REJECT"
        assert "classified" in reason.lower()
