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

import os
import re
import urllib.parse

# 2026-05-01: URL-tier is filter-only by default. Set ARTEMIS_URL_TIER_LEGACY=1
# to restore additive URL-tier scoring for diagnostic A/B testing.
_URL_TIER_LEGACY = bool(os.environ.get("ARTEMIS_URL_TIER_LEGACY"))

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
# "Classified Staff Salary Schedule"). Symmetric with URL kill list for
# the high-noise tokens (mental/bus/substitute/facility/rental) so a rich
# title stack like "Certified Mental Salary Schedule 2024-2025" can't
# bypass the URL-tier soft kill via +825 of rich-tier bonuses.
_RICH_KILL_WORDS = (
    "calendar", "handbook", "newsletter", "brochure", "flyer",
    "yearbook", "textbook", "workday", "workdays",
    "scholarship application", "referral form",
    "workers compensation", "workers comp",
    "invoice", "purchase order", "sales order",
    "superintendent search", "award letter",
    "job description", "position description",
    # Symmetric with URL kill list — gated by _RICH_KILL_ALLOWLIST below
    # so legitimate niche compounds (bus driver salary, substitute teacher
    # salary, mental health stipend) survive.
    "mental", "bus", "substitute", "facility", "rental",
)

# Phrases where a rich-tier kill word is part of a legitimate doc title.
# When ANY of these appears in rich_text, the rich-tier kill is waived
# entirely (similar to URL-tier compound rescue logic). Without an
# allowlist match, the kill fires hard at -1000 per match.
_RICH_KILL_ALLOWLIST = (
    "bus driver salary", "bus driver pay",
    "substitute teacher salary", "substitute teacher pay", "substitute salary schedule",
    "facility manager salary",
    "classified mental",  # "Classified Mental Health Counselor Salary" type docs
    "mental health",      # mental health stipend / counselor / benefits compounds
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
    # Normalize separators so underscored keywords (e.g. "employee_handbook")
    # match real-world text using spaces or hyphens ("employee-handbook").
    normalized = text.replace("-", "_").replace(" ", "_")
    return any(kw in normalized for kw in _RELEVANCE_KEYWORDS)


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
        f"{short_a}/{short_b}",          # 24/25
        f"{yr}-{short_b}",               # 2024-25
        f"{yr}_{short_b}",               # 2024_25
        f"{yr}/{short_b}",               # 2024/25
        f"{yr}-{end}",                   # 2024-2025
        f"{yr}_{end}",                   # 2024_2025
        f"{yr}/{end}",                   # 2024/2025
        f"sy{short_a}{short_b}",         # sy2425
        f"sy {yr}-{short_b}",            # sy 2024-25
        f"sy {yr}-{end}",                # sy 2024-2025
        f"sy {short_a}-{short_b}",       # sy 24-25
        f"sy{yr}-{short_b}",             # sy2024-25
        f"sy {short_a}/{short_b}",       # sy 24/25
        f"sy{short_a}/{short_b}",        # sy24/25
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
    """Detect URLs that carry no keyword signal in path OR query.

    Examples (truly opaque): DisplayFile.aspx?itemId=12345, GetFile.ashx?key=ABC
    Examples (NOT opaque despite opaque path): /files.aspx?path=/hr/teacher-salary.pdf —
    the query string carries the actual keywords. URL-tier scoring should run.

    Returns True only when neither path nor query contains a holy-grail or
    strong-match URL keyword.
    """
    parsed = urllib.parse.urlparse(url)
    path = parsed.path.lower()
    query = parsed.query.lower()
    if any(kw in query for kw in _URL_HOLY_GRAIL + _URL_STRONG_MATCH):
        return False  # query has signal — let URL-tier score it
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
    return_breakdown: bool = False,
) -> int | dict:
    """Score a PDF candidate for salary/CBA relevance.

    Key behavior:
      - URL is decoded before scoring (fixes percent-encoding bypass)
      - At least one relevance keyword must appear SOMEWHERE (URL, filename,
        title, or snippet) for the score to be > 0
      - Year match is a bonus multiplier, not a standalone signal
      - Opaque URLs (DisplayFile.aspx, GetFile.ashx) get zero URL-tier
        score and can only pass via rich-tier context

    Args:
      url, filename, title, snippet, district, year: Scoring inputs
      return_breakdown: If True, return a dict with score breakdown; else int

    Returns:
      If return_breakdown=False: int final score
      If return_breakdown=True: dict with keys {score, url_tier, rich_tier, kill_gates}
    """
    # Decode percent-encoding FIRST — this is critical.
    # Without this, "Bell%20Schedule" bypasses the "bell" kill-switch
    # because % is not in the delimiter set.
    u = urllib.parse.unquote(url).lower()

    rich_text = " ".join(filter(None, [filename, title, snippet])).lower()
    all_text = (u + " " + rich_text).strip()

    # Track component scores for breakdown
    url_tier = 0
    rich_tier = 0
    kill_gates = 0

    # ---- KILL GATE: explicit kill phrases kill BEFORE relevance gate ----
    # "bell_schedule", "job_description" etc. are unambiguously NOT salary docs.
    # Kill them immediately, even without salary keywords. Check ALL text — a
    # title like "Bell Schedule for Teachers" sneaks past a URL-only check
    # because the URL is opaque (e.g., DisplayFile.aspx?id=...).
    if _has_kill_phrase(all_text):
        kill_gates = -1000
        if return_breakdown:
            return {"score": -1000, "url_tier": 0, "rich_tier": 0, "kill_gates": -1000}
        return -1000

    # ---- GATE: relevance check across ALL fields ----
    # Without at least one salary/CBA keyword, score is 0.
    # This prevents year-only matches from downloading bell schedules,
    # supply lists, yearbooks, newsletters, etc.
    if not _has_relevance(all_text):
        if return_breakdown:
            return {"score": 0, "url_tier": 0, "rich_tier": 0, "kill_gates": 0}
        return 0

    total = 0

    # ------------------------------------------------------------------
    # URL tier
    # ------------------------------------------------------------------
    # 2026-05-01 architectural refactor (post-LLM review):
    # URL-tier is now FILTER-ONLY, not a scorer.
    #
    # Why: URL-tier scoring was overfit to one state's URL conventions
    # (CO districts that use Edlio/Finalsite with semantic paths like
    # /staff/salary/teacher-pay-2024.pdf). For states like DE where every
    # district uses SharpSchool CDN paths (/UserFiles/Servers/Server_58809/
    # File/foo.pdf), URL-tier saw nothing in the path and scored 0 — every
    # candidate fell below MIN_DOWNLOAD_SCORE despite being a real CBA.
    #
    # The cleaner architecture: URL-tier drops obvious negatives (kill
    # words/phrases, opaque viewers); rich-tier (title + filename + snippet
    # + year) does the actual ranking; content-verify gates downloaded files.
    # Rich-tier already provides the signals URL-tier was duplicating,
    # just slightly lower-weighted.
    #
    # Set _URL_TIER_LEGACY=True to restore previous behavior (additive
    # URL-tier points). Useful only for diagnostic comparison.

    if not _is_opaque_url(u):
        # Kill-switches — word-boundary, URL tier only. These run in
        # filter mode too, since dropping obvious negatives is the whole
        # point of keeping URL-tier in the pipeline at all.
        kill_count = _count_kill_words(u)
        if _URL_TIER_LEGACY:
            # Legacy positive scoring (preserved for diagnostic A/B)
            positive_signal_hits = 0
            for kw in _URL_HOLY_GRAIL:
                if kw in u:
                    url_tier += 200
                    positive_signal_hits += 1
            for kw in _URL_STRONG_MATCH:
                if kw in u:
                    url_tier += 100
                    positive_signal_hits += 1
            if _year_matches(u, year):
                url_tier += 300
            if kill_count:
                penalty = 80 if positive_signal_hits >= 1 else 1000
                url_tier -= kill_count * penalty
            total += url_tier
        else:
            # Filter mode (default): kill-only, no positive points.
            # If a kill word fires AND no positive signal exists in the
            # URL, hard-kill (-1000). If a positive signal would have
            # fired in legacy mode, downgrade to a soft penalty (-80) so
            # genuine compound names like "bus_driver_salary_schedule"
            # can still pass via rich-tier.
            if kill_count:
                has_positive = any(kw in u for kw in _URL_HOLY_GRAIL + _URL_STRONG_MATCH)
                penalty = 80 if has_positive else 1000
                url_tier -= kill_count * penalty
                kill_gates += url_tier  # Track the kill-gate penalty
                total += url_tier
            # In filter mode, url_tier may be negative (kill only) but not counted
            # as separate; it's part of the filter. For breakdown, we still track it.

    # ------------------------------------------------------------------
    # Rich tier — POSITIVE SIGNALS ONLY
    # ------------------------------------------------------------------
    if rich_text.strip():
        for kw in _RICH_HOLY_GRAIL:
            if kw in rich_text:
                rich_tier += 150

        for kw in _RICH_STRONG_MATCH:
            if kw in rich_text:
                rich_tier += 75

        # Year in rich text — checks all school-year variants.
        if _year_matches(rich_text, year):
            rich_tier += 200

        # District-name word bonus
        if district:
            words = re.findall(r"[a-z]+", district.lower())
            for w in words:
                if w not in _DISTRICT_STOPWORDS and len(w) > 2 and w in all_text:
                    rich_tier += 20

        # Doc-type phrase bonus (checks both URL and rich text)
        # +300: these are the highest-confidence signals — "salary schedule",
        # "master agreement", etc. Must be enough to carry yearless DDG results.
        # Normalize underscores/hyphens to spaces so "salary_schedule.pdf" hits
        # the same way "salary schedule.pdf" does. Without this normalization,
        # post-2026-05-01 (URL-tier-to-filter), candidates whose only signal was
        # an underscore-separated filename like bus_driver_salary_schedule.pdf
        # silently lost the doc-type bonus and fell below the score gate.
        all_text_normalized = re.sub(r"[_\-]+", " ", all_text)
        for phrase in _DOC_TYPE_PHRASES:
            if phrase in all_text or phrase in all_text_normalized:
                rich_tier += 300
                break

        # Recency bonus — newer school years are more valuable.
        # Recency bonus: relative to current year so the gate doesn't rot.
        # Within 2 years = +100, within 4 years = +50, older = +0.
        if year:
            try:
                yr_int = int(str(year)[:4])
                from datetime import datetime as _dt
                current_year = _dt.now().year
                if yr_int >= current_year - 2:
                    rich_tier += 100
                elif yr_int >= current_year - 4:
                    rich_tier += 50
            except ValueError:
                pass

        # Rich-tier kill — catches "Teacher Calendar", "Employee Workdays" etc.
        # that pass the relevance gate via "teacher"/"licensed" but aren't salary docs.
        # Symmetric with URL kill for high-noise tokens (mental/bus/substitute/
        # facility/rental); legitimate compounds in _RICH_KILL_ALLOWLIST waive
        # the kill so docs like "Bus Driver Salary Schedule" or "Mental Health
        # Stipend" still score positively.
        rich_kill_count = _count_rich_kill_words(rich_text)
        if rich_kill_count:
            # Normalize underscores/hyphens to spaces before the allowlist match —
            # filenames like "bus_driver_salary_schedule.pdf" are functionally the
            # same as "bus driver salary schedule" and should hit the allowlist.
            # Pre-2026-05-01 this didn't matter because URL-tier carried enough
            # positive signal for compound URLs to clear MIN_DOWNLOAD_SCORE; now
            # rich-tier is the primary signal and the allowlist must work on
            # filename-shaped strings.
            rich_normalized = re.sub(r"[_\-]+", " ", rich_text)
            if not any(
                p in rich_text or p in rich_normalized
                for p in _RICH_KILL_ALLOWLIST
            ):
                rich_tier_penalty = rich_kill_count * 1000
                rich_tier -= rich_tier_penalty
                kill_gates -= rich_tier_penalty

    total += rich_tier

    if return_breakdown:
        return {
            "score": total,
            "url_tier": url_tier,
            "rich_tier": rich_tier,
            "kill_gates": kill_gates,
        }
    return total
