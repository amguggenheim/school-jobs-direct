"""Structured metadata extraction from salary PDFs using Gemini LLM.

Extracts:
  - effective_date: "Effective July 1, 2025"
  - amendment_date: "Amended March 15, 2025"
  - union_name: "Denver Classroom Teachers Association"
  - negotiation_date: "Negotiated 2024-2025"
  - school_year: "2025-2026"
  - document_type: "Salary Schedule", "CBA", "Side Letter"
  - has_stipends: True if lists bonuses/stipends
  - has_lanes: True if education level lanes
  - is_draft: True if "draft", "proposed", "pending"

Designed for integration with artemis/utils/llm_scorer.py during the existing
Gemini review — no additional API call, just augmented prompt.
"""
from __future__ import annotations

import json
import logging
import os
import re
from typing import Optional

logger = logging.getLogger("artemis")


def _extract_metadata_from_text(pdf_text: str, filename: str) -> dict:
    """Extract structured metadata using regex patterns as a fallback.

    Used for quick pattern matching before (or instead of) LLM review.
    Handles the most common patterns seen in Colorado salary schedules.
    """
    text_lower = pdf_text.lower()
    filename_lower = filename.lower()
    combined = f"{filename_lower} {text_lower}"

    metadata = {
        "effective_date": None,
        "amendment_date": None,
        "union_name": None,
        "negotiation_date": None,
        "school_year": None,
        "document_type": None,
        "has_stipends": False,
        "has_lanes": False,
        "is_draft": False,
    }

    # ── Effective date ──
    # "Effective July 1, 2025" or "effective 07/01/2025" or "effective 2025"
    m = re.search(
        r"effective\s+(?:as\s+of\s+)?(?:january|february|march|april|may|june|july|august|september|october|november|december|jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)\s+\d{1,2},?\s+\d{4}|effective\s+\d{1,2}/\d{1,2}/\d{4}|effective\s+\d{4}",
        combined,
        re.IGNORECASE,
    )
    if m:
        metadata["effective_date"] = m.group(0).strip()

    # ── Amendment date ──
    # "Amended March 15, 2025" or "amended 2024"
    m = re.search(
        r"amend[a-z]*\s+(?:january|february|march|april|may|june|july|august|september|october|november|december|jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)\s+\d{1,2},?\s+\d{4}|amend[a-z]*\s+\d{4}",
        combined,
        re.IGNORECASE,
    )
    if m:
        metadata["amendment_date"] = m.group(0).strip()

    # ── School year ──
    # "2025-2026" or "2025/2026" or "SY 2025-26" or "school year 2025-26"
    m = re.search(r"(?:school\s+year|sy)\s*:?\s*(20\d{2})[/\-](20\d{2}|\\d{2})", combined, re.IGNORECASE)
    if m:
        y1, y2 = m.group(1), m.group(2)
        # Handle "2025-26" → "2025-2026"
        if len(y2) == 2:
            y2 = y1[:2] + y2
        metadata["school_year"] = f"{y1}-{y2}"
    else:
        # Try bare year range
        m = re.search(r"(20\d{2})[/\-](20\d{2})", combined)
        if m:
            metadata["school_year"] = f"{m.group(1)}-{m.group(2)}"

    # ── Document type ──
    if re.search(r"\bcba\b|collective\s+bargaining|master\s+agreement|negotiated\s+agreement", combined, re.IGNORECASE):
        metadata["document_type"] = "CBA"
    elif re.search(r"salary\s+schedule|salary\s+grid|step\s+and\s+lane|pay\s+schedule", combined, re.IGNORECASE):
        metadata["document_type"] = "Salary Schedule"
    elif re.search(r"stipend\s+schedule|stipend\s+list", combined, re.IGNORECASE):
        metadata["document_type"] = "Stipend Schedule"
    elif re.search(r"side\s+letter|memorandum\s+of\s+understanding|mou", combined, re.IGNORECASE):
        metadata["document_type"] = "Side Letter"
    elif re.search(r"contract|agreement", combined, re.IGNORECASE):
        metadata["document_type"] = "Agreement"

    # ── Stipends ──
    if re.search(
        r"stipend|bonus|extra\s+pay|additional\s+compensation|extra\s+duty|longevity|bilingual|ncate|masters\s+degree",
        combined,
        re.IGNORECASE,
    ):
        metadata["has_stipends"] = True

    # ── Lanes (education levels) ──
    if re.search(r"\blane|degree|ba|ma|phd|m\.a\.|b\.a\.|masters|bachelor|doctorate|step\s+and\s+lane", combined, re.IGNORECASE):
        metadata["has_lanes"] = True

    # ── Draft status ──
    if re.search(r"\bdraft\b|proposed|pending|temporary|not\s+final", combined, re.IGNORECASE):
        metadata["is_draft"] = True

    return metadata


def extract_pdf_metadata(pdf_text: str, filename: str) -> dict:
    """Extract structured metadata from salary PDF using Gemini (or regex fallback).

    This is designed to be called during llm_scorer.py's existing Gemini review,
    adding extraction to the existing prompt rather than making a separate API call.

    Args:
        pdf_text: extracted text from the PDF (first page or more)
        filename: original filename (e.g., "Salary_Schedule_2025-2026.pdf")

    Returns:
        dict with keys: effective_date, amendment_date, union_name,
                       negotiation_date, school_year, document_type,
                       has_stipends, has_lanes, is_draft
    """
    # Fallback to regex-based extraction (always available)
    # In llm_scorer.py integration, this will be augmented with Gemini output.
    return _extract_metadata_from_text(pdf_text, filename)


def _call_gemini_for_metadata(pdf_text: str, filename: str) -> Optional[dict]:
    """Call Gemini Flash to extract structured metadata.

    This is an optional enhancement — called only if Gemini API is available
    and budget allows. Falls back gracefully to regex extraction on any failure.

    Returns dict with metadata keys, or None if extraction failed.
    """
    try:
        from google import genai
    except ImportError:
        return None

    api_key = os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        return None

    _EXTRACTION_PROMPT = """Extract structured metadata from this salary PDF excerpt. Return ONLY a JSON object.

For each field, return the exact text from the document or null if not found:
- effective_date: "Effective [date]" pattern
- amendment_date: "Amended [date]" pattern
- union_name: name of the teachers union/association
- negotiation_date: when was this CBA negotiated (year range or date)
- school_year: school year (e.g., "2025-2026")
- document_type: "Salary Schedule", "CBA", "Side Letter", "Stipend Schedule", or null
- has_stipends: boolean — true if stipends/bonuses are listed
- has_lanes: boolean — true if education/degree lanes are present
- is_draft: boolean — true if marked as draft/proposed/pending

Return ONLY the JSON object, no other text."""

    try:
        # Budget gate (skip if monthly cap already blown)
        try:
            from web.services import gemini_budget
        except ImportError:
            gemini_budget = None

        if gemini_budget is not None and not gemini_budget.allow():
            logger.debug("Gemini monthly cap reached — metadata extraction skipped")
            return None

        client = genai.Client(api_key=api_key)
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=[
                {"role": "user", "parts": [{"text": _EXTRACTION_PROMPT + "\n\nFilename: " + filename + "\n\nPDF Text:\n" + pdf_text[:2000]}]},
            ],
        )

        if gemini_budget is not None:
            gemini_budget.record(response, model="gemini-2.5-flash")

        # Parse response
        text = response.text.strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[1] if "\n" in text else text[3:]
            if text.endswith("```"):
                text = text[:-3]
            text = text.strip()

        metadata = json.loads(text)
        # Validate schema — strip unknown keys
        valid_keys = {"effective_date", "amendment_date", "union_name", "negotiation_date",
                      "school_year", "document_type", "has_stipends", "has_lanes", "is_draft"}
        return {k: v for k, v in metadata.items() if k in valid_keys}
    except Exception as exc:
        logger.debug("Metadata extraction via Gemini failed: %s", exc)
        return None


def merge_metadata(regex_metadata: dict, llm_metadata: Optional[dict]) -> dict:
    """Merge regex-based and LLM-based metadata, preferring LLM results.

    Args:
        regex_metadata: baseline extraction from regex patterns
        llm_metadata: optional enrichment from Gemini

    Returns:
        merged dict with LLM values preferred where present
    """
    if not llm_metadata:
        return regex_metadata

    result = dict(regex_metadata)
    for key in llm_metadata:
        if llm_metadata[key] is not None:
            result[key] = llm_metadata[key]
    return result
