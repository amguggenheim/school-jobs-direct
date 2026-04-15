"""Gemini-powered job title categorizer.

Used as a fallback when the regex matcher in utils/text_match.py fails to
classify a job title. Results are cached in the title_categorizations table
so we only pay Gemini once per unique title.

Batch-oriented: send up to BATCH_SIZE titles per API call for efficiency.
"""
from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

BATCH_SIZE = 50  # titles per Gemini call
_MODEL = "gemini-2.5-flash"

# Safety caps — prevent runaway spending if something goes wrong
# (e.g., a scraper suddenly returns thousands of junk titles).
#
# Per-scrape cap: max titles we'll classify in a single scrape run.
# At ~$0.00005/title this caps a single run at ~$0.05.
MAX_TITLES_PER_RUN = 1000

# Daily cap — resets with server restart (in-memory). At ~$0.00005/title
# this caps daily spend at ~$0.25. Override via GEMINI_DAILY_CAP env var.
MAX_TITLES_PER_DAY = int(os.environ.get("GEMINI_DAILY_CAP", "5000"))

# Feature flag — set GEMINI_CATEGORIZER_ENABLED=false to disable entirely
_ENABLED = os.environ.get("GEMINI_CATEGORIZER_ENABLED", "true").lower() in ("true", "1", "yes")

# In-memory daily counters (resets on deploy)
import threading
from datetime import datetime, timezone as _tz
_counter_lock = threading.Lock()
_daily_count = {"date": "", "count": 0}


def _check_and_bump(count: int) -> bool:
    """Increment the daily counter by `count`. Return False if it would exceed cap."""
    today = datetime.now(_tz.utc).strftime("%Y-%m-%d")
    with _counter_lock:
        if _daily_count["date"] != today:
            _daily_count["date"] = today
            _daily_count["count"] = 0
        if _daily_count["count"] + count > MAX_TITLES_PER_DAY:
            logger.warning(
                "Gemini daily cap hit (%d/%d) — skipping %d titles",
                _daily_count["count"], MAX_TITLES_PER_DAY, count,
            )
            return False
        _daily_count["count"] += count
        return True


def get_usage_stats() -> dict:
    """Return today's Gemini usage — for admin dashboard / daily email."""
    with _counter_lock:
        return {
            "date": _daily_count["date"],
            "count": _daily_count["count"],
            "daily_cap": MAX_TITLES_PER_DAY,
            "per_run_cap": MAX_TITLES_PER_RUN,
            "enabled": _ENABLED,
        }

# Categories the matcher uses — must stay in sync with utils/text_match.py.
_CATEGORIES = [
    "executive",
    "senior_admin",
    "school_admin",
    "instructional_coach",
    "summer_school",
    "student_support",
    "early_childhood",
    "sped/interventionist",
    "elementary",
    "secondary",
]

_PROMPT_TEMPLATE = """You are a K-12 job categorization system. Classify each job title into one of these categories:

- elementary (K-5 classroom teachers)
- secondary (middle/high teachers, all subjects including CTE, arts, PE)
- early_childhood (preschool, pre-k, infant/toddler teaching roles)
- sped/interventionist (special ed, gifted, vision teachers, learning specialists, behavior specialists that ARE teaching roles)
- student_support (counselors, SLPs, psychologists, social workers, liaisons serving students)
- instructional_coach (coaches, TOSA, instructional guides for teachers)
- school_admin (principals, deans, assistant principals at a single school)
- senior_admin (district-level directors, coordinators, curriculum specialists)
- executive (superintendent, chief officers)
- summer_school (summer programs, summer enrichment, ESY)
- EXCLUDE (aides, paras, substitutes, facilities, food service, IT, finance, security, athletics coaches, clerical, events, chaplains — NOT teaching roles)

For each title, return:
- category: one of the above (or EXCLUDE)
- confidence: 0.0-1.0 (1.0 = obviously correct, <0.7 = ambiguous)

Return ONLY a JSON array, no other text:
[
  {{"title": "3rd Grade Teacher", "category": "elementary", "confidence": 1.0}},
  {{"title": "Network Administrator", "category": "EXCLUDE", "confidence": 1.0}}
]

Titles to classify:
{titles_json}
"""


def is_available() -> bool:
    """True if a Gemini API key is configured AND feature flag is on."""
    if not _ENABLED:
        return False
    return bool(os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY"))


def categorize_batch(titles: List[str]) -> List[Dict[str, Any]]:
    """Classify a batch of titles via Gemini.

    Returns list of {"title": str, "category": str, "confidence": float}.
    Missing/errored titles default to {"category": "__UNKNOWN__", "confidence": 0.0}.
    """
    if not titles:
        return []
    if not is_available():
        return [{"title": t, "category": "__UNKNOWN__", "confidence": 0.0} for t in titles]

    # Per-run cap — refuse to process more than MAX_TITLES_PER_RUN titles
    if len(titles) > MAX_TITLES_PER_RUN:
        logger.warning(
            "Gemini per-run cap hit — received %d titles, truncating to %d. "
            "This usually means a scraper is returning garbage.",
            len(titles), MAX_TITLES_PER_RUN,
        )
        titles = titles[:MAX_TITLES_PER_RUN]

    # Daily cap — check before making API calls
    if not _check_and_bump(len(titles)):
        return [{"title": t, "category": "__UNKNOWN__", "confidence": 0.0} for t in titles]

    # Monthly USD cap (shared across all Gemini services)
    from web.services import gemini_budget
    if not gemini_budget.allow():
        logger.warning("Gemini monthly cap reached — skipping categorization")
        return [{"title": t, "category": "__UNKNOWN__", "confidence": 0.0} for t in titles]

    try:
        from google import genai
    except ImportError:
        logger.error("google.genai not installed")
        return [{"title": t, "category": "__UNKNOWN__", "confidence": 0.0} for t in titles]

    key = os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY")
    client = genai.Client(api_key=key)

    results: List[Dict[str, Any]] = []
    for i in range(0, len(titles), BATCH_SIZE):
        chunk = titles[i : i + BATCH_SIZE]
        prompt = _PROMPT_TEMPLATE.format(titles_json=json.dumps(chunk, indent=2))
        try:
            resp = client.models.generate_content(model=_MODEL, contents=prompt)
            gemini_budget.record(resp, model=_MODEL)
            text = (getattr(resp, "text", "") or "").strip()
            parsed = _extract_json_array(text)
            if parsed is None:
                logger.warning(
                    "Gemini returned unparseable response for batch of %d titles: %s",
                    len(chunk),
                    text[:200],
                )
                results.extend(
                    {"title": t, "category": "__UNKNOWN__", "confidence": 0.0} for t in chunk
                )
                continue

            # Match each title to its classification result by title string
            by_title = {_norm(r.get("title", "")): r for r in parsed if isinstance(r, dict)}
            for t in chunk:
                r = by_title.get(_norm(t))
                if r and r.get("category"):
                    cat = _canonicalize_category(str(r["category"]).strip())
                    conf = float(r.get("confidence", 0.5))
                    results.append({"title": t, "category": cat, "confidence": conf})
                else:
                    results.append({"title": t, "category": "__UNKNOWN__", "confidence": 0.0})
        except Exception as exc:
            logger.error("Gemini categorization batch failed: %s", exc)
            results.extend(
                {"title": t, "category": "__UNKNOWN__", "confidence": 0.0} for t in chunk
            )

    return results


def _norm(s: str) -> str:
    return (s or "").strip().lower()


def _canonicalize_category(cat: str) -> str:
    """Normalize Gemini's category string to match our canonical names."""
    low = cat.strip().lower()
    # Handle hyphen variants
    low = low.replace("sped / interventionist", "sped/interventionist")
    low = low.replace("sped-interventionist", "sped/interventionist")
    if low == "exclude":
        return "__EXCLUDED__"
    if low in _CATEGORIES:
        return low
    # Fuzzy match to nearest known category
    for c in _CATEGORIES:
        if c in low or low in c:
            return c
    return "__UNKNOWN__"


_JSON_ARRAY_RE = re.compile(r"\[\s*\{.*\}\s*\]", re.DOTALL)


def _extract_json_array(text: str) -> Optional[List[Dict[str, Any]]]:
    """Pull the first valid JSON array out of Gemini's response text."""
    # Gemini sometimes wraps output in ```json ... ``` fences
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
