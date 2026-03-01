"""
Unit tests for:
  - artemis/tuner.py  (pure log-analysis functions)
  - utils/sender.py   (Brevo email sender)
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))


# =============================================================================
# artemis/tuner.py
# =============================================================================

import artemis.tuner as tuner


class TestTokenize:
    def test_splits_url_into_words(self):
        tokens = tuner._tokenize("salary-schedule-2025.pdf")
        assert "salary" in tokens
        assert "schedule" in tokens

    def test_removes_stopwords(self):
        tokens = tuner._tokenize("school district board")
        # "school", "district", "board" are all stopwords
        assert tokens == []

    def test_lowercase_output(self):
        tokens = tuner._tokenize("CERTIFIED")
        assert "certified" in tokens

    def test_min_3_chars(self):
        tokens = tuner._tokenize("ab salary")
        assert "ab" not in tokens
        assert "salary" in tokens

    def test_empty_string(self):
        assert tuner._tokenize("") == []


class TestParseNoiseEntries:
    def _line(self, score, text, prefix=""):
        return f"{prefix}[Denver PS] [DISCARDED_NOISE] WAYBACK score={score}: {text}"

    def test_parses_basic_entry(self):
        line = self._line(350, "salary-schedule.pdf")
        entries = tuner.parse_noise_entries([line])
        assert len(entries) == 1
        assert entries[0]["score"] == 350

    def test_parses_negative_score(self):
        line = self._line(-700, "classified-documents.pdf")
        entries = tuner.parse_noise_entries([line])
        assert entries[0]["score"] == -700

    def test_ignores_non_noise_lines(self):
        entries = tuner.parse_noise_entries(["INFO Some normal log line"])
        assert entries == []

    def test_negative_score_identifies_kill_word(self):
        line = self._line(-700, "substitute-teacher-salary.pdf")
        entries = tuner.parse_noise_entries([line])
        assert entries[0]["killed_by"] is not None

    def test_tokens_extracted(self):
        line = self._line(380, "certified-salary-schedule.pdf")
        entries = tuner.parse_noise_entries([line])
        assert "certified" in entries[0]["tokens"] or "salary" in entries[0]["tokens"]

    def test_multiple_lines(self):
        lines = [
            self._line(350, "cert-salary.pdf"),
            self._line(380, "teacher-cba.pdf"),
            "INFO noise",
        ]
        entries = tuner.parse_noise_entries(lines)
        assert len(entries) == 2

    def test_timestamp_prefix_supported(self):
        line = "2026-02-27 10:30:00,123 [INFO] [Denver PS] [DISCARDED_NOISE] DIRECT score=320: salary.pdf"
        entries = tuner.parse_noise_entries([line])
        assert len(entries) == 1
        assert entries[0]["score"] == 320


class TestNearMisses:
    def _entry(self, score):
        return {"score": score, "text": "test", "tokens": [], "killed_by": None}

    def test_filters_within_range(self):
        entries = [self._entry(250), self._entry(350), self._entry(400), self._entry(450)]
        near = tuner._near_misses(entries)
        assert all(300 <= e["score"] <= 399 for e in near)
        assert len(near) == 1  # only 350

    def test_custom_range(self):
        entries = [self._entry(200), self._entry(250), self._entry(300)]
        near = tuner._near_misses(entries, low=200, high=260)
        assert len(near) == 2  # 200 and 250


class TestFalseNegatives:
    def _entry(self, score, killed_by):
        return {"score": score, "text": "test", "tokens": [], "killed_by": killed_by}

    def test_identifies_fn(self):
        entries = [
            self._entry(-600, "substitute"),  # -600 + 1000 = 400 → qualifies
            self._entry(-800, "classified"),  # -800 + 1000 = 200 → doesn't qualify
            self._entry(350, None),           # not negative
        ]
        fn = tuner._false_negatives(entries)
        assert len(fn) == 1
        assert fn[0]["score"] == -600

    def test_none_killed_by_excluded(self):
        entries = [{"score": -500, "text": "x", "tokens": [], "killed_by": None}]
        fn = tuner._false_negatives(entries)
        assert fn == []


class TestSuggestedWeight:
    def test_high_ratio_150(self):
        assert tuner._suggested_weight("word", 5, 10) == 150  # 50% → 150

    def test_ratio_30_100(self):
        # 6/20 = 0.30 → 100
        assert tuner._suggested_weight("word", 6, 20) == 100

    def test_ratio_15_75(self):
        # 3/20 = 0.15 → 75
        assert tuner._suggested_weight("word", 3, 20) == 75

    def test_low_ratio_50(self):
        assert tuner._suggested_weight("word", 1, 20) == 50  # 5% → 50


class TestCalibrate:
    def test_empty_log_returns_zero_summary(self):
        report = tuner.calibrate([])
        assert report["summary"]["total_discarded_noise"] == 0
        assert report["summary"]["near_misses_300_399"] == 0

    def test_near_miss_detected(self):
        lines = [
            "[DPS] [DISCARDED_NOISE] WAYBACK score=350: certified-salary.pdf",
            "[DPS] [DISCARDED_NOISE] WAYBACK score=350: teacher-cba.pdf",
        ]
        report = tuner.calibrate(lines)
        assert report["summary"]["near_misses_300_399"] == 2

    def test_report_keys_present(self):
        report = tuner.calibrate([])
        assert "near_miss_details" in report
        assert "false_negative_details" in report
        assert "kill_switch_review" in report
        assert "calibration_json" in report
        assert "all_candidate_words" in report

    def test_kill_switch_fn_counted(self):
        # score=-600 → -600 + 1000 = 400 ≥ 400 → qualifies as false negative
        lines = [
            "[DPS] [DISCARDED_NOISE] WAYBACK score=-600: substitute-salary.pdf",
        ]
        report = tuner.calibrate(lines)
        assert report["summary"]["kill_switch_false_negatives"] == 1

    def test_word_suggestions_in_calibration_json(self):
        # Two entries with same non-known word "ratification"
        lines = [
            "[DPS] [DISCARDED_NOISE] WAYBACK score=350: ratification-cert-salary.pdf",
            "[DPS] [DISCARDED_NOISE] WAYBACK score=360: ratification-2025-salary.pdf",
        ]
        report = tuner.calibrate(lines)
        # "ratification" appears in 2 entries → should potentially be suggested
        # (unless it's a stop word or already known)
        all_words = {item["word"] for item in report["all_candidate_words"]}
        # We just check structure is correct
        for item in report["all_candidate_words"]:
            assert "word" in item
            assert "frequency" in item


class TestCalibrateFromFiles:
    def test_no_log_files_returns_note(self, tmp_path):
        with patch("artemis.config.VAULT_ROOT", tmp_path):
            report = tuner.calibrate_from_files()
        assert "_note" in report or report["summary"]["total_discarded_noise"] == 0

    def test_reads_from_log_file(self, tmp_path):
        log_file = tmp_path / "artemis.log"
        log_file.write_text(
            "[DPS] [DISCARDED_NOISE] WAYBACK score=350: certified-salary.pdf\n"
        )
        with patch("artemis.config.VAULT_ROOT", tmp_path):
            report = tuner.calibrate_from_files()
        assert report["summary"]["total_discarded_noise"] >= 1


# =============================================================================
# utils/sender.py
# =============================================================================

from utils import sender


class TestSendEmail:
    def test_returns_false_when_no_api_key(self):
        with patch.dict("os.environ", {}, clear=True):
            result = sender.send_email("test@example.com", "Subject", "<p>Hi</p>")
        assert result is False

    def test_returns_false_when_empty_to_address(self):
        with patch.dict("os.environ", {"BREVO_API_KEY": "fake-key"}):
            result = sender.send_email("", "Subject", "<p>Hi</p>")
        assert result is False

    def test_returns_true_on_201(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 201
        with (
            patch.dict("os.environ", {"BREVO_API_KEY": "fake-key"}),
            patch("requests.post", return_value=mock_resp),
        ):
            result = sender.send_email("test@example.com", "Subject", "<p>Hi</p>")
        assert result is True

    def test_returns_true_on_200(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        with (
            patch.dict("os.environ", {"BREVO_API_KEY": "fake-key"}),
            patch("requests.post", return_value=mock_resp),
        ):
            result = sender.send_email("test@example.com", "Subject", "<p>Hello</p>")
        assert result is True

    def test_returns_false_on_non_2xx(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 400
        mock_resp.text = "Bad Request"
        with (
            patch.dict("os.environ", {"BREVO_API_KEY": "fake-key"}),
            patch("requests.post", return_value=mock_resp),
        ):
            result = sender.send_email("test@example.com", "Subject", "<p>Hi</p>")
        assert result is False

    def test_returns_false_on_exception(self):
        with (
            patch.dict("os.environ", {"BREVO_API_KEY": "fake-key"}),
            patch("requests.post", side_effect=Exception("Network error")),
        ):
            result = sender.send_email("test@example.com", "Subject", "<p>Hi</p>")
        assert result is False

    def test_sends_to_correct_url(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 201
        with (
            patch.dict("os.environ", {"BREVO_API_KEY": "test-key"}),
            patch("requests.post", return_value=mock_resp) as mock_post,
        ):
            sender.send_email("a@b.com", "S", "<p>B</p>")
        call_url = mock_post.call_args[0][0]
        assert "brevo.com" in call_url or "sendinblue.com" in call_url or "api.brevo" in call_url

    def test_includes_api_key_in_headers(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 201
        with (
            patch.dict("os.environ", {"BREVO_API_KEY": "my-secret-key"}),
            patch("requests.post", return_value=mock_resp) as mock_post,
        ):
            sender.send_email("a@b.com", "S", "<p>B</p>")
        headers = mock_post.call_args[1]["headers"]
        assert headers.get("api-key") == "my-secret-key"
