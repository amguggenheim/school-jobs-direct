"""Gemini-powered location inferrer.

Used as a fallback when a scraper returns a job with no location field.
Given (district, title, url, snippet), Gemini extracts a school name or
"District-wide" where it can. Low-confidence results are returned as empty
strings — the orchestrator treats those as "still missing" and preserves
existing missing-location handling (anomaly detection, admin surfacing).

Results are cached in the location_inferences table keyed on (district,
title_lower) so we pay Gemini at most once per unique posting.

Batch-oriented: up to BATCH_SIZE jobs per API call.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
from datetime import datetime, timezone as _tz
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

BATCH_SIZE = 50  # jobs per Gemini call
_MODEL = "gemini-2.5-flash"

# Strict-mode confidence floor. Below this, we return empty string and the
# job stays in missing-location state. Matches _GEMINI_CONFIDENCE_FLOOR in
# scrape_orchestrator.py.
CONFIDENCE_FLOOR = 0.70

# Safety caps — same shape as gemini_categorizer.py. At ~$0.0001/job this
# caps single-run spend at ~$0.10 and daily at ~$0.50.
MAX_JOBS_PER_RUN = 1000
MAX_JOBS_PER_DAY = int(os.environ.get("GEMINI_LOCATION_DAILY_CAP", "5000"))

# Feature flag — set GEMINI_LOCATION_INFERRER_ENABLED=false to disable.
_ENABLED = os.environ.get("GEMINI_LOCATION_INFERRER_ENABLED", "true").lower() in (
    "true",
    "1",
    "yes",
)

_counter_lock = threading.Lock()
_daily_count = {"date": "", "count": 0}


def _check_and_bump(count: int) -> bool:
    today = datetime.now(_tz.utc).strftime("%Y-%m-%d")
    with _counter_lock:
        if _daily_count["date"] != today:
            _daily_count["date"] = today
            _daily_count["count"] = 0
        if _daily_count["count"] + count > MAX_JOBS_PER_DAY:
            logger.warning(
                "Gemini location-inferrer daily cap hit (%d/%d) — skipping %d jobs",
                _daily_count["count"], MAX_JOBS_PER_DAY, count,
            )
            return False
        _daily_count["count"] += count
        return True


def get_usage_stats() -> dict:
    """Today's location-inferrer Gemini usage — for admin dashboard."""
    with _counter_lock:
        return {
            "date": _daily_count["date"],
            "count": _daily_count["count"],
            "daily_cap": MAX_JOBS_PER_DAY,
            "per_run_cap": MAX_JOBS_PER_RUN,
            "enabled": _ENABLED,
        }


def is_available() -> bool:
    if not _ENABLED:
        return False
    return bool(os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY"))


_PROMPT_TEMPLATE = """You are a K-12 job location extractor. For each job posting, infer the work location (specific school name) from the title, URL, and snippet. If the posting is clearly district-wide (district office, floater, multi-school), use "District-wide". If you cannot tell with reasonable certainty, use "" (empty string) with low confidence.

Rules:
- Prefer a specific school name (e.g., "Lincoln Elementary School") over vague terms.
- Do NOT guess a school from the district name alone. "Denver Public Schools" is NOT a school.
- District-level roles (coordinators, directors, superintendents) → "District-wide".
- If the title mentions "K-5", "elementary", "high school" but no specific building, return "" (too vague).
- Return confidence 0.0-1.0 reflecting how sure you are the inferred location is correct.

Return ONLY a JSON array keyed by the integer index you were given:
[
  {{"idx": 0, "location": "Lincoln Elementary School", "confidence": 0.95}},
  {{"idx": 1, "location": "District-wide", "confidence": 0.85}},
  {{"idx": 2, "location": "", "confidence": 0.2}}
]

Jobs to process:
{jobs_json}
"""


def infer_batch(jobs: List[Dict[str, str]]) -> List[Dict[str, Any]]:
    """Infer locations for a batch of jobs.

    Each input dict needs keys: district, title. Optional: url, snippet.
    Returns list of {"location": str, "confidence": float} in the same order.
    Empty string + 0.0 confidence means "could not infer / unavailable".
    """
    if not jobs:
        return []
    if not is_available():
        return [{"location": "", "confidence": 0.0} for _ in jobs]

    if len(jobs) > MAX_JOBS_PER_RUN:
        logger.warning(
            "Gemini location-inferrer per-run cap hit — received %d jobs, "
            "truncating to %d.",
            len(jobs), MAX_JOBS_PER_RUN,
        )
        jobs = jobs[:MAX_JOBS_PER_RUN]

    if not _check_and_bump(len(jobs)):
        return [{"location": "", "confidence": 0.0} for _ in jobs]

    # Monthly USD cap (shared across all Gemini services)
    from web.services import gemini_budget
    if not gemini_budget.allow():
        logger.warning("Gemini monthly cap reached — skipping location inference")
        return [{"location": "", "confidence": 0.0} for _ in jobs]

    try:
        from google import genai
    except ImportError:
        logger.error("google.genai not installed")
        return [{"location": "", "confidence": 0.0} for _ in jobs]

    key = os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY")
    client = genai.Client(api_key=key)

    results: List[Dict[str, Any]] = [None] * len(jobs)  # type: ignore[list-item]
    for start in range(0, len(jobs), BATCH_SIZE):
        chunk = jobs[start : start + BATCH_SIZE]
        payload = [
            {
                "idx": i,
                "district": (j.get("district") or "").strip(),
                "title": (j.get("title") or "").strip(),
                "url": (j.get("url") or "").strip(),
                "snippet": (j.get("snippet") or "").strip()[:500],
            }
            for i, j in enumerate(chunk)
        ]
        prompt = _PROMPT_TEMPLATE.format(jobs_json=json.dumps(payload, indent=2))
        try:
            resp = client.models.generate_content(model=_MODEL, contents=prompt)
            gemini_budget.record(resp, model=_MODEL)
            text = (getattr(resp, "text", "") or "").strip()
            parsed = _extract_json_array(text)
            if parsed is None:
                logger.warning(
                    "Gemini location-inferrer returned unparseable response for "
                    "batch of %d: %s",
                    len(chunk), text[:200],
                )
                for i in range(len(chunk)):
                    results[start + i] = {"location": "", "confidence": 0.0}
                continue

            by_idx = {
                int(r["idx"]): r
                for r in parsed
                if isinstance(r, dict) and "idx" in r
            }
            for i in range(len(chunk)):
                r = by_idx.get(i)
                if r is None:
                    results[start + i] = {"location": "", "confidence": 0.0}
                    continue
                loc = str(r.get("location", "") or "").strip()
                try:
                    conf = float(r.get("confidence", 0.0))
                except (TypeError, ValueError):
                    conf = 0.0
                results[start + i] = {"location": loc, "confidence": conf}
        except Exception as exc:
            logger.error("Gemini location-inferrer batch failed: %s", exc)
            for i in range(len(chunk)):
                results[start + i] = {"location": "", "confidence": 0.0}

    # Fill any holes defensively
    return [r if r is not None else {"location": "", "confidence": 0.0} for r in results]


_JSON_ARRAY_RE = re.compile(r"\[\s*\{.*\}\s*\]", re.DOTALL)


def _extract_json_array(text: str) -> Optional[List[Dict[str, Any]]]:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    m = _JSON_ARRAY_RE.search(text)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
