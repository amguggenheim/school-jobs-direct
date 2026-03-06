"""Tests for web/services/task_resumption.py — targeting uncovered lines.

Covers:
  - resume_interrupted_tasks: artemis branch, unknown job type, exception in resume
  - _resume_extract: PDF found via source_file, PDF found via pdf_key fallback,
    thread body success + failure paths
  - _resume_artemis: thread body success + failure paths

Run with: pytest tests/test_task_resumption.py -v
"""
from __future__ import annotations

import collections
import threading
from pathlib import Path
from unittest.mock import MagicMock, mock_open, patch, call

import pytest

from web.services.task_resumption import (
    resume_interrupted_tasks,
    _mark_not_resumable,
    _resume_extract,
    _resume_artemis,
    MAX_RESUME_AGE_HOURS,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_app_module(interrupted_jobs=None):
    app = MagicMock()
    app.db.get_interrupted_jobs.return_value = interrupted_jobs or []
    app.job_tracker = MagicMock()
    return app


# ===========================================================================
# resume_interrupted_tasks — artemis branch (lines 63-65)
# ===========================================================================

class TestResumeArtemisViaDispatch:
    """Lines 63-65: the artemis branch inside the for-loop."""

    def test_artemis_job_dispatched_and_counted(self):
        app = _make_app_module([
            {"job_id": "art-1", "job_type": "artemis", "payload": {"district": "Denver"}},
        ])

        with patch("web.services.task_resumption._resume_artemis") as mock_ra:
            result = resume_interrupted_tasks(app)

        assert result == 1
        mock_ra.assert_called_once_with(app, app.job_tracker, "art-1", {"district": "Denver"})


# ===========================================================================
# resume_interrupted_tasks — unknown job type (line 73)
# ===========================================================================

class TestUnknownJobType:
    """Line 73: unknown job_type is logged and skipped."""

    def test_unknown_type_skipped(self):
        app = _make_app_module([
            {"job_id": "unk-1", "job_type": "magic", "payload": {}},
        ])

        result = resume_interrupted_tasks(app)

        assert result == 0
        # tracker should NOT be called for unknown types
        app.job_tracker.update.assert_not_called()


# ===========================================================================
# resume_interrupted_tasks — exception during resume (lines 74-76)
# ===========================================================================

class TestResumeException:
    """Lines 74-76: exception in a resume handler marks not resumable."""

    def test_exception_marks_not_resumable(self):
        app = _make_app_module([
            {"job_id": "ext-err", "job_type": "extract", "payload": {"source_file": "x.pdf"}},
        ])

        with patch("web.services.task_resumption._resume_extract", side_effect=RuntimeError("boom")):
            result = resume_interrupted_tasks(app)

        assert result == 0
        # Should have called update with error status
        app.job_tracker.update.assert_called_once()
        kw = app.job_tracker.update.call_args[1]
        assert kw["status"] == "error"
        assert "boom" in kw["error"]
        app.job_tracker.flush.assert_called_once_with("ext-err")


# ===========================================================================
# _resume_extract — PDF found via source_file (line 110)
# ===========================================================================

class TestResumeExtractSourceFile:
    """Line 110: pdf_path set from source_file when file exists on disk."""

    @patch("threading.Thread")
    def test_pdf_found_via_source_file(self, mock_thread):
        tracker = MagicMock()
        app = MagicMock()
        payload = {"source_file": "salary.pdf", "pdf_key": ""}

        with patch("web.services.task_resumption.Path") as MockPath:
            # Build the chain: Path(__file__).resolve().parent.parent.parent / "data" / "wizard_pdfs"
            mock_root = MagicMock()
            MockPath.return_value.resolve.return_value.parent.parent.parent = mock_root

            mock_data_dir = MagicMock()
            mock_root.__truediv__ = MagicMock(return_value=mock_data_dir)

            mock_pdf_dir = MagicMock()
            mock_data_dir.__truediv__ = MagicMock(return_value=mock_pdf_dir)

            mock_candidate = MagicMock()
            mock_candidate.exists.return_value = True  # PDF exists!
            mock_pdf_dir.__truediv__ = MagicMock(return_value=mock_candidate)

            _resume_extract(app, tracker, "ext-src", payload)

        # Thread should be started (PDF was found)
        mock_thread.assert_called_once()
        mock_thread.return_value.start.assert_called_once()

        # Payload should be reset
        assert payload["status"] == "running"
        assert payload["progress"] == "Resuming after deploy..."
        assert payload["error"] is None


# ===========================================================================
# _resume_extract — PDF found via pdf_key fallback (lines 115-117)
# ===========================================================================

class TestResumeExtractPdfKeyFallback:
    """Lines 115-117: fallback search by pdf_key in filename."""

    @patch("threading.Thread")
    def test_pdf_found_via_key_fallback(self, mock_thread):
        tracker = MagicMock()
        app = MagicMock()
        payload = {"source_file": "missing.pdf", "pdf_key": "abc123"}

        with patch("web.services.task_resumption.Path") as MockPath:
            mock_root = MagicMock()
            MockPath.return_value.resolve.return_value.parent.parent.parent = mock_root

            mock_data_dir = MagicMock()
            mock_root.__truediv__ = MagicMock(return_value=mock_data_dir)

            mock_pdf_dir = MagicMock()
            mock_data_dir.__truediv__ = MagicMock(return_value=mock_pdf_dir)

            # source_file candidate does NOT exist
            mock_candidate = MagicMock()
            mock_candidate.exists.return_value = False
            mock_pdf_dir.__truediv__ = MagicMock(return_value=mock_candidate)

            # But iterdir finds a match by pdf_key
            mock_found_file = MagicMock()
            mock_found_file.name = "denver_abc123_salary.pdf"
            mock_found_file.suffix = ".pdf"
            mock_pdf_dir.iterdir.return_value = [mock_found_file]

            _resume_extract(app, tracker, "ext-key", payload)

        mock_thread.assert_called_once()
        mock_thread.return_value.start.assert_called_once()
        assert payload["status"] == "running"


# ===========================================================================
# _resume_extract — thread body success (lines 124-165)
# ===========================================================================

class TestResumeExtractThreadBody:
    """Lines 131-165: the _run() closure inside _resume_extract."""

    def test_thread_body_success(self):
        """Runs the actual thread target to cover the success path."""
        tracker = MagicMock()
        job_ref = {"status": "running", "progress": "", "result": None}
        tracker.get_ref.return_value = job_ref
        app = MagicMock()
        payload = {"source_file": "test.pdf", "pdf_key": ""}

        captured_target = {}

        def capture_thread(**kwargs):
            captured_target["fn"] = kwargs.get("target")
            t = MagicMock()
            t.start = MagicMock()
            return t

        with patch("web.services.task_resumption.Path") as MockPath:
            mock_root = MagicMock()
            MockPath.return_value.resolve.return_value.parent.parent.parent = mock_root

            mock_data_dir = MagicMock()
            mock_root.__truediv__ = MagicMock(return_value=mock_data_dir)

            mock_pdf_dir = MagicMock()
            mock_data_dir.__truediv__ = MagicMock(return_value=mock_pdf_dir)

            mock_candidate = MagicMock()
            mock_candidate.exists.return_value = True
            mock_candidate.name = "test.pdf"
            mock_pdf_dir.__truediv__ = MagicMock(return_value=mock_candidate)

            with patch("threading.Thread", side_effect=capture_thread):
                _resume_extract(app, tracker, "ext-run", payload)

        # Now execute the captured thread target
        assert "fn" in captured_target

        fake_result = {"district": "Denver", "rows": []}
        with patch("web.services.task_resumption.open", mock_open(read_data=b"fake pdf"), create=True), \
             patch("web.services.gemini_extraction._run_salary_gemini", return_value=fake_result):
            captured_target["fn"]()

        assert job_ref["status"] == "done"
        assert job_ref["result"] == fake_result
        assert "resumed after deploy" in job_ref["progress"].lower()
        tracker.flush.assert_called()

    def test_thread_body_failure(self):
        """Runs the thread target to cover the exception path."""
        tracker = MagicMock()
        job_ref = {"status": "running", "progress": "", "error": None}
        tracker.get_ref.return_value = job_ref
        app = MagicMock()
        payload = {"source_file": "test.pdf", "pdf_key": ""}

        captured_target = {}

        def capture_thread(**kwargs):
            captured_target["fn"] = kwargs.get("target")
            t = MagicMock()
            t.start = MagicMock()
            return t

        with patch("web.services.task_resumption.Path") as MockPath:
            mock_root = MagicMock()
            MockPath.return_value.resolve.return_value.parent.parent.parent = mock_root

            mock_data_dir = MagicMock()
            mock_root.__truediv__ = MagicMock(return_value=mock_data_dir)

            mock_pdf_dir = MagicMock()
            mock_data_dir.__truediv__ = MagicMock(return_value=mock_pdf_dir)

            mock_candidate = MagicMock()
            mock_candidate.exists.return_value = True
            mock_candidate.name = "test.pdf"
            mock_pdf_dir.__truediv__ = MagicMock(return_value=mock_candidate)

            with patch("threading.Thread", side_effect=capture_thread):
                _resume_extract(app, tracker, "ext-fail", payload)

        # Execute with Gemini raising an error
        with patch("web.services.task_resumption.open", mock_open(read_data=b"fake pdf"), create=True), \
             patch("web.services.gemini_extraction._run_salary_gemini", side_effect=RuntimeError("Gemini down")):
            captured_target["fn"]()

        assert job_ref["status"] == "error"
        assert "Gemini down" in job_ref["error"]
        tracker.flush.assert_called()

    def test_thread_body_success_no_job_ref(self):
        """Cover the case where tracker.get_ref returns None after extraction."""
        tracker = MagicMock()
        # First call (for progress_cb) returns a dict, post-extraction call returns None
        tracker.get_ref.side_effect = [{"progress": ""}, None]
        app = MagicMock()
        payload = {"source_file": "test.pdf", "pdf_key": ""}

        captured_target = {}

        def capture_thread(**kwargs):
            captured_target["fn"] = kwargs.get("target")
            t = MagicMock()
            return t

        with patch("web.services.task_resumption.Path") as MockPath:
            mock_root = MagicMock()
            MockPath.return_value.resolve.return_value.parent.parent.parent = mock_root
            mock_data_dir = MagicMock()
            mock_root.__truediv__ = MagicMock(return_value=mock_data_dir)
            mock_pdf_dir = MagicMock()
            mock_data_dir.__truediv__ = MagicMock(return_value=mock_pdf_dir)
            mock_candidate = MagicMock()
            mock_candidate.exists.return_value = True
            mock_candidate.name = "test.pdf"
            mock_pdf_dir.__truediv__ = MagicMock(return_value=mock_candidate)

            with patch("threading.Thread", side_effect=capture_thread):
                _resume_extract(app, tracker, "ext-noref", payload)

        with patch("web.services.task_resumption.open", mock_open(read_data=b"fake pdf"), create=True), \
             patch("web.services.gemini_extraction._run_salary_gemini", return_value={}):
            # Should not crash even if get_ref returns None
            captured_target["fn"]()

    def test_thread_body_failure_no_job_ref(self):
        """Cover exception path when tracker.get_ref returns None."""
        tracker = MagicMock()
        tracker.get_ref.return_value = None
        app = MagicMock()
        payload = {"source_file": "test.pdf", "pdf_key": ""}

        captured_target = {}

        def capture_thread(**kwargs):
            captured_target["fn"] = kwargs.get("target")
            t = MagicMock()
            return t

        with patch("web.services.task_resumption.Path") as MockPath:
            mock_root = MagicMock()
            MockPath.return_value.resolve.return_value.parent.parent.parent = mock_root
            mock_data_dir = MagicMock()
            mock_root.__truediv__ = MagicMock(return_value=mock_data_dir)
            mock_pdf_dir = MagicMock()
            mock_data_dir.__truediv__ = MagicMock(return_value=mock_pdf_dir)
            mock_candidate = MagicMock()
            mock_candidate.exists.return_value = True
            mock_candidate.name = "test.pdf"
            mock_pdf_dir.__truediv__ = MagicMock(return_value=mock_candidate)

            with patch("threading.Thread", side_effect=capture_thread):
                _resume_extract(app, tracker, "ext-noref2", payload)

        with patch("web.services.task_resumption.open", side_effect=FileNotFoundError("gone"), create=True):
            # Should not crash
            captured_target["fn"]()


# ===========================================================================
# _resume_artemis — thread body (lines 189-233)
# ===========================================================================

class TestResumeArtemisThreadBody:
    """Lines 188-233: the _run() closure inside _resume_artemis."""

    def test_thread_body_success(self):
        """Executes the captured thread target for a successful artemis run."""
        tracker = MagicMock()
        app = MagicMock()
        payload = {"district": "Denver", "status": "interrupted"}

        captured_target = {}

        def capture_thread(**kwargs):
            captured_target["fn"] = kwargs.get("target")
            t = MagicMock()
            t.start = MagicMock()
            return t

        with patch("threading.Thread", side_effect=capture_thread):
            _resume_artemis(app, tracker, "art-run", payload)

        assert "fn" in captured_target

        job_ref = payload  # _resume_artemis mutates payload in place
        # tracker.get_ref is called inside _run to get the live job dict
        tracker.get_ref.return_value = job_ref

        fake_district = [{"name": "Denver", "portal_type": "web-only"}]
        fake_result = {"scored_candidates": 5}

        with patch("web.services.task_resumption.Path") as MockPath, \
             patch.dict("sys.modules", {}), \
             patch("artemis.main.load_districts", return_value=fake_district) as mock_load, \
             patch("artemis.main.run_district_for_web", return_value=fake_result) as mock_run:
            captured_target["fn"]()

        assert job_ref["status"] == "done"
        assert "5 PDFs" in job_ref["progress"]
        tracker.flush.assert_called()

    def test_thread_body_no_districts_found(self):
        """Cover the path where load_districts returns empty list."""
        tracker = MagicMock()
        app = MagicMock()
        payload = {"district": "Nonexistent", "status": "interrupted"}

        captured_target = {}

        def capture_thread(**kwargs):
            captured_target["fn"] = kwargs.get("target")
            t = MagicMock()
            return t

        with patch("threading.Thread", side_effect=capture_thread):
            _resume_artemis(app, tracker, "art-empty", payload)

        tracker.get_ref.return_value = payload

        with patch("web.services.task_resumption.Path"), \
             patch("artemis.main.load_districts", return_value=[]):
            captured_target["fn"]()

        assert payload["status"] == "error"
        assert "not found" in payload["error"].lower()
        tracker.flush.assert_called()

    def test_thread_body_exception(self):
        """Cover the exception handler in _run()."""
        tracker = MagicMock()
        app = MagicMock()
        payload = {"district": "Denver", "status": "interrupted"}

        captured_target = {}

        def capture_thread(**kwargs):
            captured_target["fn"] = kwargs.get("target")
            t = MagicMock()
            return t

        with patch("threading.Thread", side_effect=capture_thread):
            _resume_artemis(app, tracker, "art-exc", payload)

        tracker.get_ref.return_value = payload

        with patch("web.services.task_resumption.Path"), \
             patch("artemis.main.load_districts", side_effect=RuntimeError("import fail")):
            captured_target["fn"]()

        assert payload["status"] == "error"
        assert "import fail" in payload["error"]
        tracker.flush.assert_called()


# ===========================================================================
# Multiple jobs in one batch
# ===========================================================================

class TestMultipleJobs:
    """Multiple interrupted jobs of different types in one batch."""

    def test_mixed_batch(self):
        app = _make_app_module([
            {"job_id": "ext-1", "job_type": "extract", "payload": {"source_file": "a.pdf"}},
            {"job_id": "art-1", "job_type": "artemis", "payload": {"district": "Denver"}},
            {"job_id": "dig-1", "job_type": "dig", "payload": {}},
            {"job_id": "bd-1", "job_type": "bulk-discover", "payload": {}},
            {"job_id": "unk-1", "job_type": "zzzz", "payload": {}},
        ])

        with patch("web.services.task_resumption._resume_extract") as mock_ext, \
             patch("web.services.task_resumption._resume_artemis") as mock_art:
            result = resume_interrupted_tasks(app)

        # extract + artemis = 2 resumed
        assert result == 2
        mock_ext.assert_called_once()
        mock_art.assert_called_once()
        # dig + bulk-discover = 2 calls to update (mark not resumable)
        assert app.job_tracker.update.call_count == 2
