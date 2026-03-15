"""Tests for artemis/utils/llm_scorer.py — LLM borderline candidate review."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from artemis.utils.llm_scorer import (
    LLM_FLOOR,
    _build_prompt,
    _parse_response,
    review_borderline,
)


class TestBuildPrompt:
    def test_basic_prompt(self):
        candidates = [
            {"url": "https://d.com/salary.pdf", "title": "Salary Schedule", "snippet": "2024-2025"},
        ]
        result = _build_prompt(candidates, "Denver Public Schools")
        assert "Denver Public Schools" in result
        assert "salary.pdf" in result
        assert "Salary Schedule" in result
        assert "[0]" in result

    def test_multiple_candidates(self):
        candidates = [
            {"url": "https://a.com/a.pdf", "title": "Doc A", "snippet": ""},
            {"url": "https://b.com/b.pdf", "title": "Doc B", "snippet": "Snippet B"},
        ]
        result = _build_prompt(candidates, "Test SD")
        assert "[0]" in result
        assert "[1]" in result
        assert "Doc A" in result
        assert "Snippet B" in result

    def test_empty_fields(self):
        candidates = [{"url": "https://d.com/x.pdf", "title": "", "snippet": ""}]
        result = _build_prompt(candidates, "Test")
        assert "[0]" in result

    def test_pdf_text_included(self):
        candidates = [
            {"url": "https://d.com/x.pdf", "title": "T", "snippet": "S",
             "_first_page_text": "SALARY SCHEDULE 2024-2025 Step Lane BA MA"},
        ]
        result = _build_prompt(candidates, "Test")
        assert "SALARY SCHEDULE" in result
        assert "PDF First Page" in result

    def test_long_values_truncated(self):
        candidates = [
            {"url": "https://d.com/" + "x" * 200 + ".pdf",
             "title": "T" * 200, "snippet": "S" * 200},
        ]
        result = _build_prompt(candidates, "Test")
        # URL truncated to 120 chars
        assert len([l for l in result.split("\n") if "URL:" in l][0]) < 200


class TestParseResponse:
    def test_valid_json_array(self):
        text = json.dumps([
            {"index": 0, "keep": True, "reason": "salary schedule"},
            {"index": 1, "keep": False, "reason": "bell schedule"},
        ])
        result = _parse_response(text, 2)
        assert result[0] == (True, "salary schedule")
        assert result[1] == (False, "bell schedule")

    def test_code_fenced_json(self):
        text = "```json\n" + json.dumps([
            {"index": 0, "keep": True, "reason": "CBA doc"},
        ]) + "\n```"
        result = _parse_response(text, 1)
        assert result[0] == (True, "CBA doc")

    def test_code_fenced_no_language(self):
        text = "```\n" + json.dumps([
            {"index": 0, "keep": False, "reason": "junk"},
        ]) + "\n```"
        result = _parse_response(text, 1)
        assert result[0] == (False, "junk")

    def test_invalid_json_returns_empty(self):
        result = _parse_response("not json at all", 1)
        assert result == {}

    def test_non_array_returns_empty(self):
        result = _parse_response('{"index": 0, "keep": true}', 1)
        assert result == {}

    def test_out_of_range_index_skipped(self):
        text = json.dumps([
            {"index": 5, "keep": True, "reason": "out of range"},
        ])
        result = _parse_response(text, 2)
        assert 5 not in result

    def test_negative_index_skipped(self):
        text = json.dumps([{"index": -1, "keep": True, "reason": "bad"}])
        result = _parse_response(text, 2)
        assert -1 not in result

    def test_non_dict_items_skipped(self):
        text = json.dumps([
            "not a dict",
            {"index": 0, "keep": True, "reason": "ok"},
        ])
        result = _parse_response(text, 1)
        assert result[0] == (True, "ok")

    def test_missing_index_skipped(self):
        text = json.dumps([{"keep": True, "reason": "no index"}])
        result = _parse_response(text, 1)
        assert result == {}

    def test_reason_truncated_to_50(self):
        text = json.dumps([{"index": 0, "keep": True, "reason": "x" * 100}])
        result = _parse_response(text, 1)
        assert len(result[0][1]) == 50


class TestReviewBorderline:
    def test_empty_candidates(self):
        assert review_borderline([], "Test", 400) == []

    @patch.dict("os.environ", {"GOOGLE_API_KEY": ""})
    def test_no_api_key(self):
        cands = [(200, {"url": "https://d.com/a.pdf", "title": "A"})]
        assert review_borderline(cands, "Test", 400) == []

    @patch.dict("os.environ", {"GOOGLE_API_KEY": "fake"})
    @patch("artemis.utils.llm_scorer._enrich_with_pdf_text")
    @patch("artemis.utils.llm_scorer._call_gemini")
    @patch("artemis.utils.llm_scorer.time.sleep")
    def test_promotes_approved_candidates(self, mock_sleep, mock_gemini, mock_enrich):
        mock_gemini.return_value = json.dumps([
            {"index": 0, "keep": True, "reason": "salary schedule"},
        ])
        cands = [(200, {"url": "https://d.com/salary.pdf", "title": "Salary"})]
        result = review_borderline(cands, "Test SD", 400)
        assert len(result) == 1
        assert result[0][0] == 400  # promoted score = min_score

    @patch.dict("os.environ", {"GOOGLE_API_KEY": "fake"})
    @patch("artemis.utils.llm_scorer._enrich_with_pdf_text")
    @patch("artemis.utils.llm_scorer._call_gemini")
    @patch("artemis.utils.llm_scorer.time.sleep")
    def test_rejects_disapproved(self, mock_sleep, mock_gemini, mock_enrich):
        mock_gemini.return_value = json.dumps([
            {"index": 0, "keep": False, "reason": "bell schedule"},
        ])
        cands = [(200, {"url": "https://d.com/bell.pdf", "title": "Bell Schedule"})]
        result = review_borderline(cands, "Test SD", 400)
        assert result == []

    @patch.dict("os.environ", {"GOOGLE_API_KEY": "fake"})
    @patch("artemis.utils.llm_scorer._enrich_with_pdf_text")
    @patch("artemis.utils.llm_scorer._call_gemini")
    @patch("artemis.utils.llm_scorer.time.sleep")
    def test_handles_no_response(self, mock_sleep, mock_gemini, mock_enrich):
        mock_gemini.return_value = None
        cands = [(200, {"url": "https://d.com/a.pdf", "title": "A"})]
        result = review_borderline(cands, "Test SD", 400)
        assert result == []

    @patch.dict("os.environ", {"GOOGLE_API_KEY": "fake"})
    @patch("artemis.utils.llm_scorer._enrich_with_pdf_text")
    @patch("artemis.utils.llm_scorer._call_gemini")
    @patch("artemis.utils.llm_scorer.time.sleep")
    def test_batching(self, mock_sleep, mock_gemini, mock_enrich):
        # Create 12 candidates to trigger 2 batches (batch size = 10)
        cands = [(200, {"url": f"https://d.com/{i}.pdf", "title": f"Doc {i}"})
                 for i in range(12)]
        mock_gemini.return_value = json.dumps([
            {"index": i, "keep": True, "reason": "ok"} for i in range(10)
        ])
        result = review_borderline(cands, "Test SD", 400)
        assert mock_gemini.call_count == 2

    @patch.dict("os.environ", {"GOOGLE_API_KEY": "fake"})
    @patch("artemis.utils.llm_scorer._enrich_with_pdf_text")
    @patch("artemis.utils.llm_scorer._call_gemini")
    @patch("artemis.utils.llm_scorer.time.sleep")
    def test_non_pdf_not_enriched(self, mock_sleep, mock_gemini, mock_enrich):
        mock_gemini.return_value = json.dumps([
            {"index": 0, "keep": False, "reason": "html"},
        ])
        cands = [(200, {"url": "https://d.com/page.html", "title": "Page"})]
        review_borderline(cands, "Test SD", 400)
        # _enrich_with_pdf_text should not be called (no PDF candidates)
        mock_enrich.assert_not_called()


class TestCallGemini:
    @patch.dict("os.environ", {"GOOGLE_API_KEY": ""})
    def test_no_api_key_returns_none(self):
        from artemis.utils.llm_scorer import _call_gemini
        assert _call_gemini("test prompt") is None

    @patch.dict("os.environ", {"GOOGLE_API_KEY": "fake"})
    def test_gemini_exception_returns_none(self):
        from artemis.utils.llm_scorer import _call_gemini
        mock_genai = MagicMock()
        mock_genai.Client.return_value.models.generate_content.side_effect = Exception("API error")
        with patch.dict("sys.modules", {"google.genai": mock_genai, "google": MagicMock(genai=mock_genai)}):
            result = _call_gemini("test")
        assert result is None
