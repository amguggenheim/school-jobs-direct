"""Tests for artemis/utils/manifest.py and artemis/utils/downloader.py.

Manifest invariants:
  1. New path → CSV created with header row
  2. Existing CSV → in-memory state loaded on construction
  3. already_have_url / already_have_hash dedup semantics
  4. Hash dedup is per-district (same hash, different district is NOT a dup)
  5. record() persists to CSV and updates in-memory sets
  6. skip_url() blocks re-checking without writing a CSV row
  7. Concurrent record() calls don't corrupt the CSV or in-memory state

Downloader invariants:
  1. sanitize_filename() percent-decoding, special-char stripping, truncation
  2. build_filename() format: {source}_{date}_{name}.pdf
  3. download_pdf() URL-first dedup → False without network call
  4. download_pdf() success path → file written, manifest recorded, True returned
  5. download_pdf() too-small response → False, no file written
  6. download_pdf() bad magic bytes → False, no file written
  7. download_pdf() hash dedup → False + skip_url(), no manifest row
  8. download_pdf() network failure → False after retries exhausted
  9. _check_budget() raises SessionBudgetExceeded when cumulative bytes exceeded
 10. _check_budget() accumulates across calls

Run with: pytest tests/test_manifest_downloader.py -v
"""
from __future__ import annotations

import csv
import hashlib
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import artemis.utils.downloader as dl_module
from artemis.utils.downloader import (
    SessionBudgetExceeded,
    _check_budget,
    build_filename,
    download_pdf,
    sanitize_filename,
)
from artemis.utils.manifest import Manifest
from artemis.config import MIN_PDF_BYTES, MAX_FILENAME_LENGTH


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _make_pdf(size: int = MIN_PDF_BYTES + 1000) -> bytes:
    """Return fake but valid-looking PDF bytes of the requested size."""
    header = b"%PDF-1.4\n"
    padding = b"x" * (size - len(header))
    return header + padding


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ===========================================================================
# Manifest
# ===========================================================================

class TestManifestInit:
    def test_new_path_creates_csv_with_header(self, tmp_path):
        """A Manifest pointed at a non-existent path creates the CSV with headers."""
        p = tmp_path / "manifest.csv"
        assert not p.exists()
        Manifest(p)
        assert p.exists()
        with open(p, newline="") as f:
            reader = csv.DictReader(f)
            assert set(reader.fieldnames) == {
                "district", "source", "url", "filename",
                "download_date", "file_size_bytes", "sha256_hash",
            }

    def test_new_manifest_is_empty(self, tmp_path):
        m = Manifest(tmp_path / "manifest.csv")
        assert not m.already_have_url("http://example.com/file.pdf")
        assert not m.already_have_hash("District A", "abc123")

    def test_existing_csv_loaded_on_init(self, tmp_path):
        """Records written to disk are loaded back into in-memory state."""
        p = tmp_path / "manifest.csv"
        m1 = Manifest(p)
        m1.record("District A", "wayback", "http://ex.com/a.pdf",
                   "wayback_2020_a.pdf", 50000, "hash1")

        # Second Manifest on same path should see the record
        m2 = Manifest(p)
        assert m2.already_have_url("http://ex.com/a.pdf")
        assert m2.already_have_hash("District A", "hash1")

    def test_load_ignores_rows_with_empty_url(self, tmp_path):
        """Rows with blank URL are silently skipped during load."""
        p = tmp_path / "manifest.csv"
        fieldnames = ["district", "source", "url", "filename",
                      "download_date", "file_size_bytes", "sha256_hash"]
        with open(p, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=fieldnames)
            w.writeheader()
            w.writerow({"district": "D", "source": "wayback", "url": "",
                         "filename": "f.pdf", "download_date": "2024-01-01",
                         "file_size_bytes": "1000", "sha256_hash": "abc"})
        m = Manifest(p)
        assert not m.already_have_url("")
        assert not m.already_have_hash("D", "abc")

    def test_nested_dest_dir_created(self, tmp_path):
        """Manifest creates parent directories if they don't exist."""
        p = tmp_path / "subdir" / "deep" / "manifest.csv"
        Manifest(p)
        assert p.exists()


class TestManifestDedup:
    def test_already_have_url_false_then_true(self, tmp_path):
        m = Manifest(tmp_path / "manifest.csv")
        url = "http://district.edu/salary.pdf"
        assert not m.already_have_url(url)
        m.record("D", "google", url, "google_unknown_salary.pdf", 50000, "h1")
        assert m.already_have_url(url)

    def test_already_have_hash_false_then_true(self, tmp_path):
        m = Manifest(tmp_path / "manifest.csv")
        assert not m.already_have_hash("District A", "deadbeef")
        m.record("District A", "wayback", "http://ex.com/a.pdf",
                  "wayback_2020_a.pdf", 50000, "deadbeef")
        assert m.already_have_hash("District A", "deadbeef")

    def test_hash_dedup_is_per_district(self, tmp_path):
        """Same hash in district A does NOT trigger dedup for district B."""
        m = Manifest(tmp_path / "manifest.csv")
        m.record("District A", "wayback", "http://ex.com/a.pdf",
                  "wayback_2020_a.pdf", 50000, "sharedhash")
        assert m.already_have_hash("District A", "sharedhash")
        assert not m.already_have_hash("District B", "sharedhash")

    def test_url_dedup_is_global(self, tmp_path):
        """Same URL recorded for district A is also deduped for district B."""
        m = Manifest(tmp_path / "manifest.csv")
        url = "http://shared.edu/salary.pdf"
        m.record("District A", "wayback", url, "file.pdf", 50000, "h1")
        assert m.already_have_url(url)  # still deduped regardless of district


class TestManifestRecord:
    def test_record_appends_csv_row(self, tmp_path):
        p = tmp_path / "manifest.csv"
        m = Manifest(p)
        m.record("Denver Public Schools", "boarddocs",
                  "http://dpsk12.org/salary.pdf", "boarddocs_2024_salary.pdf",
                  75000, "abc123")

        with open(p, newline="") as f:
            rows = list(csv.DictReader(f))
        assert len(rows) == 1
        assert rows[0]["district"] == "Denver Public Schools"
        assert rows[0]["source"] == "boarddocs"
        assert rows[0]["url"] == "http://dpsk12.org/salary.pdf"
        assert rows[0]["sha256_hash"] == "abc123"

    def test_record_multiple_rows(self, tmp_path):
        p = tmp_path / "manifest.csv"
        m = Manifest(p)
        for i in range(5):
            m.record(f"District {i}", "wayback",
                      f"http://ex.com/{i}.pdf", f"file{i}.pdf",
                      50000, f"hash{i}")

        with open(p, newline="") as f:
            rows = list(csv.DictReader(f))
        assert len(rows) == 5

    def test_record_sets_today_date(self, tmp_path):
        from datetime import date
        p = tmp_path / "manifest.csv"
        m = Manifest(p)
        m.record("D", "wayback", "http://ex.com/a.pdf", "a.pdf", 50000, "h1")
        with open(p, newline="") as f:
            rows = list(csv.DictReader(f))
        assert rows[0]["download_date"] == date.today().isoformat()


class TestManifestSkipUrl:
    def test_skip_url_blocks_in_memory_without_csv_row(self, tmp_path):
        """skip_url() marks URL seen in-memory but writes no CSV row."""
        p = tmp_path / "manifest.csv"
        m = Manifest(p)
        url = "http://ex.com/dup.pdf"
        m.skip_url(url)

        assert m.already_have_url(url)

        # No CSV row should have been written
        with open(p, newline="") as f:
            rows = list(csv.DictReader(f))
        assert len(rows) == 0

    def test_skip_url_not_persisted_to_next_run(self, tmp_path):
        """skip_url() is in-memory only — a new Manifest on the same path won't see it."""
        p = tmp_path / "manifest.csv"
        m1 = Manifest(p)
        m1.skip_url("http://ex.com/ephemeral.pdf")

        m2 = Manifest(p)
        assert not m2.already_have_url("http://ex.com/ephemeral.pdf")


class TestManifestThreadSafety:
    def test_concurrent_records_no_corruption(self, tmp_path):
        """50 threads recording simultaneously all land in the CSV with no lost rows."""
        p = tmp_path / "manifest.csv"
        m = Manifest(p)
        errors: list[Exception] = []

        def _record(i: int):
            try:
                m.record(
                    f"District {i}", "wayback",
                    f"http://ex.com/{i}.pdf", f"file{i}.pdf",
                    50000, f"hash{i:04d}",
                )
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_record, args=(i,)) for i in range(50)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors, f"Exceptions during concurrent record(): {errors}"

        with open(p, newline="") as f:
            rows = list(csv.DictReader(f))
        assert len(rows) == 50

    def test_concurrent_reads_while_writing(self, tmp_path):
        """already_have_url() called from many threads while record() runs in another."""
        p = tmp_path / "manifest.csv"
        m = Manifest(p)
        url = "http://ex.com/shared.pdf"
        results: list[bool] = []

        def _write():
            m.record("D", "wayback", url, "f.pdf", 50000, "h1")

        def _read():
            results.append(m.already_have_url(url))

        writer = threading.Thread(target=_write)
        readers = [threading.Thread(target=_read) for _ in range(20)]

        writer.start()
        for r in readers:
            r.start()
        writer.join()
        for r in readers:
            r.join()

        # After write completes, URL must be present — no assertion error allowed
        assert m.already_have_url(url)


# ===========================================================================
# sanitize_filename / build_filename
# ===========================================================================

class TestSanitizeFilename:
    def test_docstring_example(self):
        result = sanitize_filename(
            "Certified%20Salary%20Schedule%202023-24%20(final).pdf"
        )
        assert result == "Certified_Salary_Schedule_2023-24_final_"

    def test_strips_pdf_extension(self):
        assert not sanitize_filename("salary.pdf").endswith(".pdf")

    def test_strips_uppercase_pdf_extension(self):
        assert not sanitize_filename("salary.PDF").endswith(".PDF")

    def test_spaces_become_underscores(self):
        result = sanitize_filename("teacher salary schedule.pdf")
        assert " " not in result
        assert "_" in result

    def test_special_chars_replaced(self):
        result = sanitize_filename("salary (2024).pdf")
        assert "(" not in result
        assert ")" not in result

    def test_collapses_multiple_underscores(self):
        result = sanitize_filename("salary___schedule.pdf")
        assert "__" not in result

    def test_truncates_to_max_length(self):
        long_name = "a" * (MAX_FILENAME_LENGTH + 50) + ".pdf"
        result = sanitize_filename(long_name)
        assert len(result) <= MAX_FILENAME_LENGTH

    def test_keeps_dashes_and_dots(self):
        result = sanitize_filename("salary-2023-24.v2.pdf")
        assert "-" in result
        assert "." in result

    def test_empty_string(self):
        result = sanitize_filename("")
        assert isinstance(result, str)


class TestBuildFilename:
    def test_format(self):
        name = build_filename("wayback", "2024-01-15",
                               "http://ex.com/certified_salary.pdf")
        assert name.startswith("wayback_2024-01-15_")
        assert name.endswith(".pdf")

    def test_strips_non_date_chars_from_date(self):
        name = build_filename("google", "unknown-date!!", "http://ex.com/a.pdf")
        # "unknown-date!!" → digits and dashes only → "-" remains but no letters
        assert "!" not in name

    def test_empty_date_becomes_unknown(self):
        name = build_filename("direct", "", "http://ex.com/a.pdf")
        assert "unknown" in name

    def test_uses_last_url_segment(self):
        name = build_filename("boarddocs", "2024-01-01",
                               "http://ex.com/path/to/salary_schedule_2024.pdf")
        assert "salary_schedule_2024" in name

    def test_trailing_slash_url(self):
        """URL ending in / uses 'document' as the filename stem."""
        name = build_filename("direct", "2024-01-01", "http://ex.com/")
        assert "document" in name


# ===========================================================================
# download_pdf
# ===========================================================================

@pytest.fixture(autouse=True)
def reset_session_budget():
    """Reset the module-level session byte counter before every test."""
    dl_module._session_bytes = 0
    yield
    dl_module._session_bytes = 0


def _mock_manifest(*, has_url=False, has_hash=False):
    m = MagicMock(spec=Manifest)
    m.already_have_url.return_value = has_url
    m.already_have_hash.return_value = has_hash
    return m


class TestDownloadPdfDedup:
    def test_url_dedup_returns_false_without_network(self, tmp_path):
        """If the URL is already in the manifest, return False immediately."""
        manifest = _mock_manifest(has_url=True)
        with patch("artemis.utils.downloader.requests.Session") as mock_sess:
            result = download_pdf(
                "http://ex.com/salary.pdf", "District A", "wayback",
                tmp_path, manifest,
            )
        assert result is False
        mock_sess.assert_not_called()

    def test_hash_dedup_returns_false_and_calls_skip_url(self, tmp_path):
        """Same content (hash match) → False + skip_url(), no manifest.record()."""
        pdf_data = _make_pdf()
        manifest = _mock_manifest(has_url=False, has_hash=True)

        mock_resp = MagicMock()
        mock_resp.content = pdf_data
        mock_resp.raise_for_status = MagicMock()

        with patch("artemis.utils.downloader.time.sleep"), \
             patch("artemis.utils.downloader.requests.Session") as mock_sess_cls:
            mock_sess = MagicMock()
            mock_sess.get.return_value = mock_resp
            mock_sess_cls.return_value = mock_sess

            result = download_pdf(
                "http://ex.com/salary.pdf", "District A", "wayback",
                tmp_path, manifest,
            )

        assert result is False
        manifest.skip_url.assert_called_once_with("http://ex.com/salary.pdf")
        manifest.record.assert_not_called()


class TestDownloadPdfSuccess:
    def test_success_returns_true_and_writes_file(self, tmp_path):
        pdf_data = _make_pdf()
        manifest = _mock_manifest()

        mock_resp = MagicMock()
        mock_resp.content = pdf_data
        mock_resp.raise_for_status = MagicMock()

        with patch("artemis.utils.downloader.requests.Session") as mock_sess_cls:
            mock_sess = MagicMock()
            mock_sess.get.return_value = mock_resp
            mock_sess_cls.return_value = mock_sess

            result = download_pdf(
                "http://ex.com/salary.pdf", "District A", "wayback",
                tmp_path, manifest,
            )

        assert result is True
        written = list(tmp_path.glob("*.pdf"))
        assert len(written) == 1

    def test_success_calls_manifest_record(self, tmp_path):
        pdf_data = _make_pdf()
        manifest = _mock_manifest()

        mock_resp = MagicMock()
        mock_resp.content = pdf_data
        mock_resp.raise_for_status = MagicMock()

        with patch("artemis.utils.downloader.requests.Session") as mock_sess_cls:
            mock_sess = MagicMock()
            mock_sess.get.return_value = mock_resp
            mock_sess_cls.return_value = mock_sess

            download_pdf(
                "http://ex.com/salary.pdf", "District A", "boarddocs",
                tmp_path, manifest, date_str="2024-01-15",
            )

        manifest.record.assert_called_once()
        call_kwargs = manifest.record.call_args
        args = call_kwargs[0] if call_kwargs[0] else list(call_kwargs[1].values())
        assert "District A" in args
        assert "boarddocs" in args

    def test_uses_provided_session(self, tmp_path):
        """Passes the caller's session object through instead of creating a new one."""
        pdf_data = _make_pdf()
        manifest = _mock_manifest()

        mock_resp = MagicMock()
        mock_resp.content = pdf_data
        mock_resp.raise_for_status = MagicMock()

        caller_session = MagicMock()
        caller_session.get.return_value = mock_resp

        with patch("artemis.utils.downloader.requests.Session") as mock_new_sess:
            download_pdf(
                "http://ex.com/salary.pdf", "D", "wayback",
                tmp_path, manifest, session=caller_session,
            )

        # Should use the provided session, not create a new one
        mock_new_sess.assert_not_called()
        caller_session.get.assert_called_once()

    def test_connect_timeout_is_req_timeout(self, tmp_path):
        """Verifies the (connect, read) timeout tuple is used."""
        from artemis.config import REQ_TIMEOUT, DOWNLOAD_TIMEOUT_S
        pdf_data = _make_pdf()
        manifest = _mock_manifest()

        mock_resp = MagicMock()
        mock_resp.content = pdf_data
        mock_resp.raise_for_status = MagicMock()

        sess = MagicMock()
        sess.get.return_value = mock_resp

        download_pdf("http://ex.com/salary.pdf", "D", "wayback",
                      tmp_path, manifest, session=sess)

        _, call_kwargs = sess.get.call_args
        assert call_kwargs["timeout"] == (REQ_TIMEOUT, DOWNLOAD_TIMEOUT_S)


class TestDownloadPdfValidation:
    def test_too_small_returns_false(self, tmp_path):
        """Response smaller than MIN_PDF_BYTES is rejected."""
        manifest = _mock_manifest()
        small_data = b"%PDF" + b"x" * 10  # valid magic, too small

        mock_resp = MagicMock()
        mock_resp.content = small_data
        mock_resp.raise_for_status = MagicMock()

        with patch("artemis.utils.downloader.requests.Session") as mock_sess_cls:
            mock_sess = MagicMock()
            mock_sess.get.return_value = mock_resp
            mock_sess_cls.return_value = mock_sess

            result = download_pdf(
                "http://ex.com/salary.pdf", "D", "wayback", tmp_path, manifest,
            )

        assert result is False
        manifest.record.assert_not_called()

    def test_bad_magic_bytes_returns_false(self, tmp_path):
        """Response not starting with %PDF is rejected."""
        manifest = _mock_manifest()
        bad_data = b"<!DOCTYPE html>" + b"x" * MIN_PDF_BYTES

        mock_resp = MagicMock()
        mock_resp.content = bad_data
        mock_resp.raise_for_status = MagicMock()

        with patch("artemis.utils.downloader.requests.Session") as mock_sess_cls:
            mock_sess = MagicMock()
            mock_sess.get.return_value = mock_resp
            mock_sess_cls.return_value = mock_sess

            result = download_pdf(
                "http://ex.com/salary.pdf", "D", "wayback", tmp_path, manifest,
            )

        assert result is False
        manifest.record.assert_not_called()


class TestDownloadPdfNetworkFailure:
    def test_all_retries_exhausted_returns_false(self, tmp_path):
        """If every attempt raises, return False after DOWNLOAD_RETRIES+1 tries."""
        from artemis.config import DOWNLOAD_RETRIES
        manifest = _mock_manifest()

        sess = MagicMock()
        sess.get.side_effect = ConnectionError("refused")

        with patch("artemis.utils.downloader.time.sleep"):
            result = download_pdf(
                "http://ex.com/salary.pdf", "D", "wayback",
                tmp_path, manifest, session=sess,
            )

        assert result is False
        assert sess.get.call_count == DOWNLOAD_RETRIES + 1
        manifest.record.assert_not_called()

    def test_retry_sleeps_between_attempts(self, tmp_path):
        """Retries call time.sleep() between attempts."""
        manifest = _mock_manifest()
        sess = MagicMock()
        sess.get.side_effect = ConnectionError("refused")

        with patch("artemis.utils.downloader.time.sleep") as mock_sleep:
            download_pdf(
                "http://ex.com/salary.pdf", "D", "wayback",
                tmp_path, manifest, session=sess,
            )

        assert mock_sleep.call_count >= 1


# ===========================================================================
# Session budget
# ===========================================================================

class TestSessionBudget:
    def test_under_budget_does_not_raise(self):
        _check_budget(1000)  # well under 500 MB

    def test_over_budget_raises(self):
        from artemis.config import MAX_SESSION_MB
        # Pre-fill to just under the limit
        dl_module._session_bytes = MAX_SESSION_MB * 1_000_000 - 1
        with pytest.raises(SessionBudgetExceeded):
            _check_budget(1_000_000)

    def test_accumulates_across_calls(self):
        _check_budget(100)
        _check_budget(200)
        assert dl_module._session_bytes == 300

    def test_budget_checked_after_successful_download(self, tmp_path):
        """_check_budget is called after a successful download."""
        pdf_data = _make_pdf()
        manifest = _mock_manifest()

        mock_resp = MagicMock()
        mock_resp.content = pdf_data
        mock_resp.raise_for_status = MagicMock()

        sess = MagicMock()
        sess.get.return_value = mock_resp

        with patch("artemis.utils.downloader._check_budget") as mock_budget:
            download_pdf(
                "http://ex.com/salary.pdf", "D", "wayback",
                tmp_path, manifest, session=sess,
            )

        mock_budget.assert_called_once_with(len(pdf_data))

    def test_budget_exceeded_raises_after_write(self, tmp_path):
        """SessionBudgetExceeded propagates out of download_pdf when limit is hit."""
        from artemis.config import MAX_SESSION_MB
        dl_module._session_bytes = MAX_SESSION_MB * 1_000_000  # already at limit

        pdf_data = _make_pdf()
        manifest = _mock_manifest()

        mock_resp = MagicMock()
        mock_resp.content = pdf_data
        mock_resp.raise_for_status = MagicMock()

        sess = MagicMock()
        sess.get.return_value = mock_resp

        with pytest.raises(SessionBudgetExceeded):
            download_pdf(
                "http://ex.com/salary.pdf", "D", "wayback",
                tmp_path, manifest, session=sess,
            )
