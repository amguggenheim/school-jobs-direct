"""Artemis unified relevance scorer.

Single source of truth for PDF relevance scoring. All scrapers call score()
instead of maintaining their own scoring logic.

Two scoring tiers:
  URL tier   — applied to the URL alone (keyword matching + kill-switches)
  Rich tier  — additive bonus when filename/title/snippet are provided
               Rich tier is POSITIVE ONLY — no kill-switches here.
               Its job is to rescue borderline URLs with extra context.

INSTANT_WIN_SCORE = 1000 requires multiple strong signals firing simultaneously
(e.g. district name + year + holy-grail keyword + doc-type phrase).

No artificial 0-100 cap.

Kill-switch rules:
  - Applied in URL tier ONLY (not double-counted in rich tier)
  - Use word-boundary matching, not substring matching
    e.g. "bus" kills "bus_driver.pdf" but NOT "business_services.pdf"
  - "admin" and "minutes" are intentionally excluded — they appear in
    legitimate URL paths too often and cause false negatives
"""
from __future__ import annotations

import re

# ---------------------------------------------------------------------------
# URL-tier constants
# ---------------------------------------------------------------------------

_URL_HOLY_GRAIL   = ("certified", "teacher", "cba", "negotiated")
_URL_STRONG_MATCH = ("salary", "schedule")

# Kill-switches — only applied via word-boundary regex, only in URL tier.
# "admin" removed: too many legitimate paths like /admin/documents/salary.pdf
# "minutes" removed: board minutes often contain salary schedule attachments
_URL_KILL_WORDS = (
    "classified",
    "mental",
    "bus",
    "substitute",
    "facility",
    "facilities",
    "rental",
    "assessment",
    "requester",
    # NOTE: "bell", "game", "event" removed — they appear in legitimate
    # school names (/bell/salary.pdf, /evergreen-events/) and would cause
    # false negatives.  The compound phrases below handle the actual bad
    # patterns (bell_schedule, game_schedule, etc.) without those risks.
    "job_description",
    "job_desc",
    "position_description",
    "newsletter",
    "yearbook",
)

# Pre-compiled word-boundary pattern for kill-switches.
# Matches whole words separated by common URL delimiters: / - _ . ? & =
_KILL_PATTERN = re.compile(
    r"(?:^|[/\-_\.?&= ])"
    r"("
    + "|".join(re.escape(kw) for kw in _URL_KILL_WORDS)
    + r")"
    r"(?:$|[/\-_\.?&= ])",
    re.IGNORECASE,
)

# Compound kill phrases — underscore and dash variants only.
# Space variants omitted: URLs never contain literal spaces, so
# "bell schedule" (with space) was dead code here.
_URL_KILL_PHRASES = (
    "bell_schedule", "bell-schedule",
    "game_schedule", "game-schedule",
    "event_schedule", "event-schedule",
    "fee_schedule", "fee-schedule",
    "supply_list", "supply-list",
)

# ---------------------------------------------------------------------------
# Rich-tier constants (POSITIVE SIGNALS ONLY — no kill-switches)
# ---------------------------------------------------------------------------

_RICH_HOLY_GRAIL   = ("certified", "teacher", "cba", "negotiated", "licensed", "ratif")
_RICH_STRONG_MATCH = ("salary", "schedule", "agreement", "compensation", "pay")

# Doc-type phrases that confirm this is the right document type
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
    "licensed staff salary",
    "certified staff",
    "teacher pay",
    "personnel salary",
    "staff compensation",
)

# Small common words to exclude from district-name bonus
_DISTRICT_STOPWORDS = frozenset({
    "the", "a", "an", "and", "or", "of", "in", "at", "to", "for",
    "public", "school", "schools", "district", "unified", "community",
    "county", "city",
})


def _count_kill_words(text: str) -> int:
    """Count kill-switch matches using word-boundary matching.

    Returns the number of kill-switch words found. Each one costs -1000.
    Uses regex word boundaries based on common URL/path delimiters so that
    'bus' matches '/bus_driver/' but not '/business/'.
    """
    count = len(_KILL_PATTERN.findall(text.lower()))
    # Also check compound phrases (substring is fine — they're specific)
    t = text.lower()
    for phrase in _URL_KILL_PHRASES:
        if phrase in t:
            count += 1
    return count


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
    # URL tier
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

    # Kill-switches — word-boundary matching, URL tier ONLY
    total -= _count_kill_words(u) * 1000

    # ------------------------------------------------------------------
    # Rich tier — POSITIVE SIGNALS ONLY, no kill-switches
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

    # Year in text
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

    return total
