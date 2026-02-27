"""Artemis unified relevance scorer.

Single source of truth for PDF relevance scoring. All scrapers call score()
instead of maintaining their own scoring logic.

Two scoring tiers:
  URL tier   — applied to the URL alone (identical weights to score_url() in
               wayback.py; preserves all test_wayback_precision.py assertions)
  Rich tier  — additive bonus applied when filename/title/snippet are non-empty

INSTANT_WIN_SCORE = 1000 requires multiple strong signals firing simultaneously
(e.g. district name + year + holy-grail keyword + doc-type phrase).

No artificial 0-100 cap.
"""
from __future__ import annotations

import re

# ---------------------------------------------------------------------------
# URL-tier constants (must exactly match the old score_url() in wayback.py)
# ---------------------------------------------------------------------------

_URL_HOLY_GRAIL   = ("certified", "teacher", "cba", "negotiated")
_URL_STRONG_MATCH = ("salary", "schedule")
_URL_KILL_SWITCH  = (
    "classified", "mental", "bus", "substitute", "admin", "minutes",
    # Non-salary "schedule" documents — "schedule" alone (+100) would otherwise pass
    "facility", "facilities", "rental", "assessment", "requester",
    "bell_schedule", "game_schedule", "event_schedule",
    # Job/position descriptions (e.g. superintendent_job_description.pdf)
    "job_description", "job_desc", "position_description",
)

# ---------------------------------------------------------------------------
# Rich-tier constants
# ---------------------------------------------------------------------------

_RICH_HOLY_GRAIL   = ("certified", "teacher", "cba", "negotiated", "licensed", "ratif")
_RICH_STRONG_MATCH = ("salary", "schedule", "agreement", "compensation")
_RICH_KILL_SWITCH  = (
    "classified", "mental", "bus", "substitute", "admin", "minutes",
    "facility", "facilities", "rental", "assessment", "requester",
)

# doc-type phrases that confirm this is the right document type
_DOC_TYPE_PHRASES = (
    "salary schedule",
    "collective bargaining",
    "negotiated agreement",
    "master agreement",
    "compensation schedule",
    "pay schedule",
    "salary grid",
    "salary matrix",
    "teacher salary",
    "certified salary",
)

# Small common words to exclude from district-name bonus
_DISTRICT_STOPWORDS = frozenset({
    "the", "a", "an", "and", "or", "of", "in", "at", "to", "for",
    "public", "school", "schools", "district", "unified", "community",
    "county", "city",
})


def score(
    url: str,
    filename: str = "",
    title: str = "",
    snippet: str = "",
    district: str = "",
    year: str = "",
    doc_type: str = "any",
) -> int:
    """Score a PDF candidate for salary/CBA relevance.

    Parameters
    ----------
    url       : The PDF URL (always evaluated)
    filename  : Original filename from the source (BoardDocs attachment name, etc.)
    title     : Page or search-result title
    snippet   : Short text excerpt (Google snippet, agenda item text, etc.)
    district  : District name — used for per-word bonus
    year      : Target year string, e.g. "2019" or "2019-20"
    doc_type  : Reserved for future use; currently unused

    Returns
    -------
    int — unbounded; > 0 = candidate worth downloading, ≤ 0 = skip
    """
    total = 0

    # ------------------------------------------------------------------
    # URL tier — identical to the old score_url() behaviour
    # ------------------------------------------------------------------
    u = url.lower()

    for kw in _URL_HOLY_GRAIL:
        if kw in u:
            total += 200

    for kw in _URL_STRONG_MATCH:
        if kw in u:
            total += 100

    if year:
        yr = str(year)
        if yr in u:
            total += 300
        elif len(yr) == 4:
            short = yr[-2:]
            next_short = str(int(yr) + 1)[-2:]
            if f"{short}-{next_short}" in u or f"{short}_{next_short}" in u:
                total += 300

    for kw in _URL_KILL_SWITCH:
        if kw in u:
            total -= 1000

    # ------------------------------------------------------------------
    # Rich tier — additive; only fires when extra context is provided
    # ------------------------------------------------------------------
    rich_text = " ".join(filter(None, [filename, title, snippet])).lower()
    if not rich_text.strip():
        return total

    # Holy-grail in text
    for kw in _RICH_HOLY_GRAIL:
        if kw in rich_text:
            total += 150

    # Strong-match in text
    for kw in _RICH_STRONG_MATCH:
        if kw in rich_text:
            total += 75

    # Year in text (higher confidence signal than URL)
    if year:
        yr = str(year)
        if yr in rich_text:
            total += 200
        elif len(yr) == 4:
            short = yr[-2:]
            next_short = str(int(yr) + 1)[-2:]
            if f"{short}-{next_short}" in rich_text or f"{short}_{next_short}" in rich_text:
                total += 200

    # District-name word bonus
    if district:
        all_fields = " ".join(filter(None, [url, filename, title, snippet])).lower()
        words = re.findall(r"[a-z]+", district.lower())
        for w in words:
            if w not in _DISTRICT_STOPWORDS and len(w) > 2 and w in all_fields:
                total += 20

    # Doc-type phrase bonus
    for phrase in _DOC_TYPE_PHRASES:
        if phrase in rich_text:
            total += 200
            break  # only count once

    # Kill-switch in text
    for kw in _RICH_KILL_SWITCH:
        if kw in rich_text:
            total -= 1000

    return total
