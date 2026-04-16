"""Artemis unified relevance scorer — v3.

Comprehensive rewrite based on analysis of actual run logs showing:
  - Wayback downloading bell schedules, meal flyers, supply lists, yearbooks,
    vaccination letters, ACT prep guides, brand books, org charts, etc.
  - Opaque URLs (DisplayFile.aspx, GetFile.ashx) scoring 500+ with zero signal
  - Kill-switches failing on percent-encoded URLs (Bell%20Schedule)
  - "schedule" alone scoring +100 and combining with year (+300) to let
    every school document through

Root causes fixed:
  1. URL-decode before scoring — kill-switches now see real words
  2. "schedule" removed as standalone signal — only scores in compounds
     like "salary schedule", "compensation schedule"
  3. Require at least one salary/CBA keyword to download — year alone is
     not enough (every school PDF has a year in it)
  4. Opaque URLs (no parseable filename) get zero URL-tier score instead
     of riding year matches to 500+

Scoring philosophy:
  - A PDF must show RELEVANCE (salary/CBA keyword) to score > 0
  - Year match is a BONUS on relevant docs, not standalone signal
  - Kill-switches prevent known-bad categories from sneaking through
  - Rich tier rescues borderline URLs when title/filename add context
  - Opaque URLs can only score via rich tier (title/snippet must carry them)
"""
from __future__ import annotations

import re
import urllib.parse

# ---------------------------------------------------------------------------
# URL-tier constants
# ---------------------------------------------------------------------------

# These MUST appear in URL or rich text for a document to be worth downloading.
# Without at least one, the document scores 0 regardless of year matches.
_RELEVANCE_KEYWORDS = frozenset({
    "salary", "cba", "negotiated", "certified", "teacher", "licensed",
    "compensation", "agreement", "bargaining", "stipend", "pay",
    "wage", "ratif", "master_agreement", "mou",
    "contract", "labor", "union", "step_and_lane", "pay_scale",
    "pay_grade", "salary_grid", "salary_matrix", "wage_scale",
    # Non-union districts: handbooks contain compensation rules
    "employee_handbook", "staff_handbook", "personnel_handbook",
    "employee_manual", "staff_manual",
})

_URL_HOLY_GRAIL   = ("certified", "teacher", "cba", "negotiated")
_URL_STRONG_MATCH = ("salary",)  # "schedule" removed — too broad alone

# Kill-switches — word-boundary regex, URL tier only.
_URL_KILL_WORDS = (
    "mental",
    "bus",
    "substitute",
    "facility",
    "facilities",
    "rental",
    "assessment",
    "requester",
    "bell",
    "game",
    "event",
    "athletic",
    "sport",
    "tuition",
    "fee_schedule",
    "supply",
    "newsletter",
    "calendar",
    "student_handbook",
    "parent_handbook",
    "family_handbook",
    "brochure",
    "flyer",
    "yearbook",
    "textbook",
    "workday",
    "workdays",
    # Vendor / finance noise — common BoardDocs attachments that are not salary docs
    "invoice",
    "purchase_order",
    "sales_order",
    "superintendent_search",
    "award_letter",
)

_KILL_PATTERN = re.compile(
    r"(?:^|[/\-_\.?&= ])"
    r"("
    + "|".join(re.escape(kw) for kw in _URL_KILL_WORDS)
    + r")"
    r"(?:$|[/\-_\.?&= ])",
    re.IGNORECASE,
)

_URL_KILL_PHRASES = (
    "bell_schedule", "bell-schedule", "bell schedule",
    "game_schedule", "game-schedule", "game schedule",
    "event_schedule", "event-schedule", "event schedule",
    "fee_schedule", "fee-schedule", "fee schedule",
    "tuition_schedule", "tuition-schedule", "tuition schedule",
    "job_description", "job_desc", "position_description", "jobdescription",
    "supply_list", "supply-list", "supply list",
    "scholarship_application", "scholarship-application", "scholarship application",
    "referral_form", "referral-form", "referral form",
    "workers_compensation", "workers-compensation", "workers compensation",
    "workers_comp", "workers-comp", "workers comp",
    # Job descriptions — not salary schedules
    "job description", "job-description",
    "position description", "position-description",
    # Vendor / finance noise
    "purchase order", "sales order", "award letter",
    "superintendent search", "training contract", "pd contract",
    "professional services agreement", "cooperative agreement",
    "intergovernmental agreement",
)

# ---------------------------------------------------------------------------
# Rich-tier constants (POSITIVE SIGNALS ONLY)
# ---------------------------------------------------------------------------

_RICH_HOLY_GRAIL   = ("certified", "teacher", "cba", "negotiated", "licensed", "ratif")
_RICH_STRONG_MATCH = ("salary", "agreement", "compensation", "pay", "bargaining", "stipend", "wage", "contract")
# NOTE: "schedule" intentionally absent — only scores via doc-type phrases

_DOC_TYPE_PHRASES = (
    "salary schedule",
    "collective bargaining",
    "collaborative bargaining",
    "negotiated agreement",
    "master agreement",
    "master contract",
    "bargaining agreement",
    "labor agreement",
    "labor contract",
    "employment agreement",
    "employment contract",
    "teacher contract",
    "union contract",
    "union agreement",
    "working agreement",
    "compensation schedule",
    "pay schedule",
    "salary grid",
    "salary matrix",
    "salary table",
    "teacher salary",
    "certified salary",
    "licensed staff salary",
    "certified staff",
    "teacher pay",
    "personnel salary",
    "staff compensation",
    "salary scale",
    "pay scale",
    "wage schedule",
    "wage scale",
    "step and lane",
    "pay grade",
    # Additional phrases found in Colorado CBAs
    "salary placement",
    "lane change",
    "lane differential",
    "salary advancement",
    "teacher compensation",
    "professional agreement",
    "professional negotiation",
    "classified salary",
    "exempt salary",
    "compensation plan",
    "pay plan",
    "salary range",
    "compensation package",
    # Non-union district documents
    "employee handbook",
    "staff handbook",
    "personnel handbook",
    "employee manual",
    "staff manual",
    "personnel manual",
    "board adopted salary",
    "board-adopted salary",
    "board determined compensation",
    "board-determined compensation",
    "total compensation",
    "benefits guide",
    "compensation philosophy",
)

# Rich-tier kill words — document types that are NEVER salary schedules.
# Narrower than _URL_KILL_WORDS: excludes "classified" (valid in
# "Classified Staff Salary Schedule"), "mental" (valid in "mental health
# stipend"), etc. Only includes unambiguous false-positive document types.
_RICH_KILL_WORDS = (
    "calendar", "handbook", "newsletter", "brochure", "flyer",
    "yearbook", "textbook", "workday", "workdays",
    "scholarship application", "referral form",
    "workers compensation", "workers comp",
    "invoice", "purchase order", "sales order",
    "superintendent search", "award letter",
    "job description", "position description",
)

_RICH_KILL_PATTERN = re.compile(
    r"(?:^|[\s/\-_\.?&= ])"
    r"("
    + "|".join(re.escape(kw) for kw in _RICH_KILL_WORDS)
    + r")"
    r"(?:$|[\s/\-_\.?&= ])",
    re.IGNORECASE,
)


def _count_rich_kill_words(text: str) -> int:
    """Count rich-tier kill-switch matches (narrower list than URL kills)."""
    return len(_RICH_KILL_PATTERN.findall(text))


_DISTRICT_STOPWORDS = frozenset({
    "the", "a", "an", "and", "or", "of", "in", "at", "to", "for",
    "public", "school", "schools", "district", "unified", "community",
    "county", "city",
})


def _has_kill_phrase(text: str) -> bool:
    """Check if text contains an explicit kill phrase (unambiguous non-salary doc type).

    Kill phrases are multi-word constructs like "bell schedule", "job description"
    that are NEVER salary documents. Kill words alone (e.g., "newsletter") can appear
    in salary-adjacent contexts and should only block via relevance gate, not kill gate.
    """
    for phrase in _URL_KILL_PHRASES:
        if phrase in text:
            return True
    return False


def _count_kill_words(text: str) -> int:
    """Count kill-switch matches using word-boundary matching."""
    count = len(_KILL_PATTERN.findall(text))
    for phrase in _URL_KILL_PHRASES:
        if phrase in text:
            count += 1
    return count


def _has_relevance(text: str) -> bool:
    """Check if text contains at least one salary/CBA relevance keyword.

    This is the gate: without relevance, a PDF scores 0.
    Year matches and district name matches alone are not enough —
    every school PDF has a year and a district name in the URL.
    """
    return any(kw in text for kw in _RELEVANCE_KEYWORDS)


def _year_variants(year: str) -> tuple[str, ...]:
    """Generate common school-year representations for a start year.

    Districts label salary schedules with wildly inconsistent year formats.
    This expands "2024" into all of:
      2024, 2025 (end-year rollover),
      24-25, 24_25, 2024-25, 2024_25, 2024/25,
      2024-2025, 2024_2025, 2024/2025,
      sy2425, sy 2024-25, sy 24-25, sy2024-25
    so a single call to ``score(..., year="2024")`` matches docs titled
    "SY 2024-25", "2024/25 Salary Schedule", "2025 Teacher Pay", etc.
    """
    yr = str(year).strip()
    if not yr.isdigit() or len(yr) != 4:
        return (yr,) if yr else ()
    start = int(yr)
    end = start + 1
    short_a, short_b = yr[-2:], str(end)[-2:]
    return (
        yr,                              # 2024
        str(end),                        # 2025 (end-year rollover)
        f"{short_a}-{short_b}",          # 24-25
        f"{short_a}_{short_b}",          # 24_25
        f"{yr}-{short_b}",               # 2024-25
        f"{yr}_{short_b}",               # 2024_25
        f"{yr}/{short_b}",               # 2024/25
        f"{yr}-{end}",                   # 2024-2025
        f"{yr}_{end}",                   # 2024_2025
        f"{yr}/{end}",                   # 2024/2025
        f"sy{short_a}{short_b}",         # sy2425
        f"sy {yr}-{short_b}",            # sy 2024-25
        f"sy {short_a}-{short_b}",       # sy 24-25
        f"sy{yr}-{short_b}",             # sy2024-25
    )


def _year_matches(text: str, year: str) -> bool:
    """True if any school-year variant of ``year`` appears in ``text``.

    ``text`` should already be lowercased by callers — variants are emitted
    lowercase to match.
    """
    if not year:
        return False
    return any(v and v in text for v in _year_variants(year))


def _is_opaque_url(url: str) -> bool:
    """Detect URLs that carry no keyword signal in the path.

    Examples: DisplayFile.aspx?itemId=12345, GetFile.ashx?key=ABC
    These can only be scored by rich-tier context (title, snippet).
    """
    path = urllib.parse.urlparse(url).path.lower()
    opaque_patterns = (
        "displayfile", "getfile", "download.aspx", "downloadfile",
        "filedownload", "viewfile", "openfile", "docviewer",
        "file.ashx", "blob",
        "resource-manager/view",  # Finalsite /fs/resource-manager/view/{uuid}
    )
    return any(p in path for p in opaque_patterns)


def score(
    url: str,
    filename: str = "",
    title: str = "",
    snippet: str = "",
    district: str = "",
    year: str = "",
) -> int:
    """Score a PDF candidate for salary/CBA relevance.

    Key behavior:
      - URL is decoded before scoring (fixes percent-encoding bypass)
      - At least one relevance keyword must appear SOMEWHERE (URL, filename,
        title, or snippet) for the score to be > 0
      - Year match is a bonus multiplier, not a standalone signal
      - Opaque URLs (DisplayFile.aspx, GetFile.ashx) get zero URL-tier
        score and can only pass via rich-tier context
    """
    # Decode percent-encoding FIRST — this is critical.
    # Without this, "Bell%20Schedule" bypasses the "bell" kill-switch
    # because % is not in the delimiter set.
    u = urllib.parse.unquote(url).lower()

    rich_text = " ".join(filter(None, [filename, title, snippet])).lower()
    all_text = (u + " " + rich_text).strip()

    # ---- KILL GATE: explicit kill phrases kill BEFORE relevance gate ----
    # "bell_schedule", "job_description" etc. are unambiguously NOT salary docs.
    # Kill them immediately, even without salary keywords.
    if _has_kill_phrase(u):
        return -1000

    # ---- GATE: relevance check across ALL fields ----
    # Without at least one salary/CBA keyword, score is 0.
    # This prevents year-only matches from downloading bell schedules,
    # supply lists, yearbooks, newsletters, etc.
    if not _has_relevance(all_text):
        return 0

    total = 0

    # ------------------------------------------------------------------
    # URL tier
    # ------------------------------------------------------------------

    # Opaque URLs get no URL-tier score — rich tier must carry them
    if not _is_opaque_url(u):
        for kw in _URL_HOLY_GRAIL:
            if kw in u:
                total += 200

        for kw in _URL_STRONG_MATCH:
            if kw in u:
                total += 100

        # Year bonus — only fires if URL already has relevance signal.
        # Checks all school-year variants (24-25, 2024-25, SY2425, 2025, etc.)
        # so we don't miss docs labeled with non-standard year forms.
        if _year_matches(u, year):
            total += 300

        # Kill-switches — word-boundary, URL tier only
        # These can override a positive score (e.g., "mental" in "mental_health_salary")
        total -= _count_kill_words(u) * 1000

    # ------------------------------------------------------------------
    # Rich tier — POSITIVE SIGNALS ONLY
    # ------------------------------------------------------------------
    if not rich_text.strip():
        return total

    for kw in _RICH_HOLY_GRAIL:
        if kw in rich_text:
            total += 150

    for kw in _RICH_STRONG_MATCH:
        if kw in rich_text:
            total += 75

    # Year in rich text — checks all school-year variants.
    if _year_matches(rich_text, year):
        total += 200

    # District-name word bonus
    if district:
        words = re.findall(r"[a-z]+", district.lower())
        for w in words:
            if w not in _DISTRICT_STOPWORDS and len(w) > 2 and w in all_text:
                total += 20

    # Doc-type phrase bonus (checks both URL and rich text)
    # +300: these are the highest-confidence signals — "salary schedule",
    # "master agreement", etc. Must be enough to carry yearless DDG results.
    for phrase in _DOC_TYPE_PHRASES:
        if phrase in all_text:
            total += 300
            break

    # Recency bonus — newer school years are more valuable.
    # 2024+ = +100, 2022-2023 = +50, older = +0.
    if year:
        try:
            yr_int = int(str(year)[:4])
            if yr_int >= 2024:
                total += 100
            elif yr_int >= 2022:
                total += 50
        except ValueError:
            pass

    # Rich-tier kill — catches "Teacher Calendar", "Employee Workdays" etc.
    # that pass the relevance gate via "teacher"/"licensed" but aren't salary docs.
    # Uses a narrower list than URL kills — words like "classified" and "mental"
    # are valid in titles (e.g., "Classified Staff Salary Schedule").
    total -= _count_rich_kill_words(rich_text) * 500

    return total
