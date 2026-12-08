"""Canonical salary handling for job listings.

Every ATS states compensation differently. Observed live, verbatim:

  AppliTrack  (Niles 219)  "SALARY RANGE: Target hiring range for this
                            position will be between $180,000 to $200,000
                            per year."
  AppliTrack  (HSD 214)    "Wage Classification: Annual Salary
                            ( $211,064.00 to $221,744.00)"
  AppliTrack  (Littleton)  "STARTING SALARY: Grade 4, $19.41/hour"
  Workday     (Douglas)    "Full Salary Range: $20.25 USD - $32.28 USD Hourly"
  Oracle HCM  (DPS)        "Salary Range: $50,059 - $59,774"
  JazzHR      (KIPP)       JSON-LD baseSalary {unitText: YEAR, value: 93177}
  SchoolSpring(HSD 128)    payMin=100000.0 payMax=120000.0 salaryCode="Per Year"
  RedRover    (Weld RE-4)  payTypeId="HOURLY" minPay=21.93 maxPay=26.74

This module is the single parser for all of them, mirroring how
`utils/dates.py` is the single posted-date parser. Normalization happens
here, at the scraper boundary, not in downstream consumers.

THE ABSOLUTE RULE
-----------------
Never fabricate, infer, estimate or interpolate a salary. We only ever
report what a posting itself stated. Concretely:

  * `salary_raw` holds verbatim text from the posting, or "".
  * `salary_min` / `salary_max` are populated ONLY on a confident parse.
    Ambiguous prose ("Commensurate with experience", "Per administrator
    salary schedule", Cherry Creek's "PAY RANGE: Range 9") leaves them
    `None` here — the *parser* never resolves a grade. Grade resolution
    happens later, in the enrichment stage (``jobsweep.salary_lookup``),
    which looks the grade up in the district's own published schedule
    and records the source. The parser's job stays what it was: report
    only what the posting stated.
  * `salary_period` is "" unless the posting actually said the period. We
    do NOT guess "year" from a figure's magnitude, and we never annualize
    an hourly rate.

A plausible-looking wrong number is far worse than a blank, because the
user makes real decisions on it.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from html import unescape as _html_unescape
from typing import Any

# ── Period vocabulary ────────────────────────────────────────────────────
#
# Canonical period values are deliberately few: "year", "hour", "day",
# "week", "month", or "" for unknown. The digest renders the period
# verbatim, so a value we can't justify stays empty.

PERIOD_YEAR = "year"
PERIOD_HOUR = "hour"
PERIOD_DAY = "day"
PERIOD_WEEK = "week"
PERIOD_MONTH = "month"

_VALID_PERIODS = frozenset(
    {PERIOD_YEAR, PERIOD_HOUR, PERIOD_DAY, PERIOD_WEEK, PERIOD_MONTH, ""}
)

# Longest-first so "per year" wins over "year" and "hourly" over "hour".
_PERIOD_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"per\s+annum", PERIOD_YEAR),
    (r"per\s+year", PERIOD_YEAR),
    (r"/\s*year", PERIOD_YEAR),
    (r"/\s*yr\b", PERIOD_YEAR),
    (r"\bannually\b", PERIOD_YEAR),
    (r"\bannualized\b", PERIOD_YEAR),
    (r"\bannual\b", PERIOD_YEAR),
    (r"\ba\s+year\b", PERIOD_YEAR),
    (r"\byearly\b", PERIOD_YEAR),
    (r"\bper\s+school\s+year\b", PERIOD_YEAR),
    (r"\byear\b", PERIOD_YEAR),
    (r"\byr\b", PERIOD_YEAR),
    (r"per\s+hour", PERIOD_HOUR),
    (r"/\s*hour", PERIOD_HOUR),
    (r"/\s*hr\b", PERIOD_HOUR),
    (r"\bhourly\b", PERIOD_HOUR),
    (r"\ban\s+hour\b", PERIOD_HOUR),
    (r"\bhour\b", PERIOD_HOUR),
    (r"\bhrs?\b", PERIOD_HOUR),
    (r"per\s+diem", PERIOD_DAY),
    (r"per\s+day", PERIOD_DAY),
    (r"/\s*day", PERIOD_DAY),
    (r"\bdaily\b", PERIOD_DAY),
    (r"\ba\s+day\b", PERIOD_DAY),
    (r"\bday\b", PERIOD_DAY),
    (r"per\s+week", PERIOD_WEEK),
    (r"/\s*week", PERIOD_WEEK),
    (r"/\s*wk\b", PERIOD_WEEK),
    (r"\bweekly\b", PERIOD_WEEK),
    (r"\bweek\b", PERIOD_WEEK),
    (r"per\s+month", PERIOD_MONTH),
    (r"/\s*month", PERIOD_MONTH),
    (r"/\s*mo\b", PERIOD_MONTH),
    (r"\bmonthly\b", PERIOD_MONTH),
    (r"\bmonth\b", PERIOD_MONTH),
)

_PERIOD_RE = re.compile(
    "|".join(f"(?P<p{i}>{pat})" for i, (pat, _) in enumerate(_PERIOD_PATTERNS)),
    re.IGNORECASE,
)
_PERIOD_BY_GROUP = {f"p{i}": period for i, (_, period) in enumerate(_PERIOD_PATTERNS)}

# Structured period codes emitted by ATS APIs, mapped to our vocabulary.
# RedRover uses payTypeId; SchoolSpring uses salaryCode; Schema.org JSON-LD
# uses unitText. STIPEND is deliberately absent — see _STIPEND_PAY_TYPES.
_PERIOD_CODES: dict[str, str] = {
    "hour": PERIOD_HOUR, "hourly": PERIOD_HOUR, "per hour": PERIOD_HOUR,
    "h": PERIOD_HOUR,
    "day": PERIOD_DAY, "daily": PERIOD_DAY, "per day": PERIOD_DAY,
    "d": PERIOD_DAY,
    "week": PERIOD_WEEK, "weekly": PERIOD_WEEK, "per week": PERIOD_WEEK,
    "w": PERIOD_WEEK,
    "month": PERIOD_MONTH, "monthly": PERIOD_MONTH, "per month": PERIOD_MONTH,
    "m": PERIOD_MONTH,
    "year": PERIOD_YEAR, "yearly": PERIOD_YEAR, "annual": PERIOD_YEAR,
    "annually": PERIOD_YEAR, "per year": PERIOD_YEAR, "salaried": PERIOD_YEAR,
    "salary": PERIOD_YEAR, "y": PERIOD_YEAR, "per annum": PERIOD_YEAR,
    "per school year": PERIOD_YEAR,
}

# Pay-type codes that denote supplemental money, not a base salary. A
# RedRover posting with payTypeId=STIPEND and minPay=2641 is an extra-duty
# stipend; reporting it as the job's salary would be flatly wrong.
_STIPEND_PAY_TYPES = frozenset(
    {"stipend", "extra duty", "extra_duty", "extraduty", "supplemental",
     "bonus", "differential", "per_diem_stipend"}
)

# ── Plausibility bounds ──────────────────────────────────────────────────
#
# These do NOT invent a figure; they only reject a parse we cannot stand
# behind. Niles 219's "SALARY RANGE: CS grade with $3/hr differential"
# is the live case that motivated the hourly floor — $3/hr is not anyone's
# pay rate, it is an add-on.

_BOUNDS: dict[str, tuple[float, float]] = {
    PERIOD_HOUR: (7.25, 500.0),          # federal minimum wage → absurd
    PERIOD_DAY: (50.0, 5_000.0),
    PERIOD_WEEK: (200.0, 25_000.0),
    PERIOD_MONTH: (800.0, 100_000.0),
    PERIOD_YEAR: (10_000.0, 1_000_000.0),
}
# Period unknown: accept anything that falls inside the union of the
# above, so a verbatim figure still reaches the digest, but with no
# period claimed.
_UNKNOWN_BOUNDS = (7.25, 1_000_000.0)

# Hard cap on stored verbatim text. Districts embed whole paragraphs after
# a "SALARY RANGE:" label; the digest only has room for a phrase.
MAX_RAW_LENGTH = 300

# ── Disqualifiers ────────────────────────────────────────────────────────
#
# A figure sitting next to one of these words is supplemental pay, a
# reimbursement or a deduction — never the base salary for the role.

_NOT_BASE_PAY_RE = re.compile(
    r"\b(?:"
    r"stipend|differential|bonus|supplement(?:al|s)?|extra[\s-]?duty|"
    r"reimburse(?:ment|d)?|allowance|relocation|signing|referral|"
    r"co[\s-]?pay|deductible|premium|fee|dues|fine|penalty|"
    r"per[\s-]?credit|per[\s-]?course|per[\s-]?game|per[\s-]?session|"
    r"tuition|scholarship|grant|budget|donation"
    r")\b"
    # A season's coaching contract is extra-duty money, not the role's pay
    # rate for any period we can name. Wheeling 21's wrestling coach, live:
    # "Position contract pay rate for the season: $3,392.00". Rendered as
    # "($3,392)" next to a job title that figure reads as an annual salary,
    # which is the plausible-but-false shape this module exists to refuse.
    # The prose survives in `raw`, so the reader still sees "for the season".
    r"|(?:for|per)\s+(?:the\s+)?season\b",
    re.IGNORECASE,
)

# A range the posting itself qualifies as applying to a *different* work
# schedule than the job being advertised. Wheeling 21, live, on a posting
# titled "Special Education Resource Teacher - PART TIME":
#
#   "Annualized Salary Range: $52,457 - $67,403 (Full-time).
#    This is a .50 FTE position."
#
# Those numbers are real, and they are not this job's pay — they are twice
# it. Emitting them would overstate a half-time salary by 100%, so the
# numbers are refused and the verbatim prose (which states the FTE) is
# shown instead. Only an explicitly fractional FTE counts: "1.0 FTE" is a
# full-time job and must keep its numbers.
_FTE_FRACTION_RE = re.compile(
    r"(?P<fte>\d*\.\d+|\d{1,3})\s*(?P<pct>%)?\s*F\.?\s?T\.?\s?E\b",
    re.IGNORECASE,
)


def _is_part_time_qualified(text: str, start: int, end: int) -> bool:
    """True if a fractional FTE sits near the amount at [start, end).

    A fractional FTE means the quoted figure describes a fuller schedule
    than the job on offer, so the figure is not this posting's pay.
    """
    window = text[max(0, start - _DISQUALIFY_WINDOW):end + _DISQUALIFY_WINDOW]
    for m in _FTE_FRACTION_RE.finditer(window):
        raw_fte = m.group("fte")
        try:
            value = float(raw_fte)
        except ValueError:
            continue
        if m.group("pct"):
            value /= 100.0
        elif value > 1.0:
            # "260 FTE" is a day count or a headcount, not a share of a job.
            continue
        if 0 < value < 1.0:
            return True
    return False

# Compensation statements that are real but numberless. These belong in
# `salary_raw` so the digest can show the prose; they must never yield a
# number. Cherry Creek's "PAY RANGE : Range 9" is handled separately —
# a schedule band reference is not captured at all, because "(Range 9)"
# in the email would be noise rather than information.
#
# Split into two strengths because the same phrase means different things
# depending on whether a compensation label introduced it:
#
#   * STRONG phrases are about pay no matter where they appear. "Commensurate
#     with experience" in the middle of a paragraph is still a statement about
#     this job's pay.
#   * WEAK phrases are about pay only next to a salary label. A bare "TBD" or
#     "negotiable" is far more often about a start date, a classroom
#     assignment or an interview time ("Approximate Dates: TBD", live at
#     Wilmette 39), and reporting that as the job's compensation is noise.
_PROSE_STRONG_RE = re.compile(
    r"(?:"
    r"commensurate\s+with\s+(?:experience|qualifications)|"
    r"\bD\.?O\.?E\.?\b|"
    r"depend(?:s|ent|ing)?\s+(?:up)?on\s+experience|"
    r"based\s+(?:up)?on\s+experience|"
    r"according\s+to\s+(?:the\s+)?(?:\w+\s+){0,3}salary\s+schedule|"
    r"(?:per|as\s+per)\s+(?:the\s+)?(?:\w+\s+){0,3}salary\s+schedule|"
    r"salary\s+schedule\s+(?:applies|based)|"
    # "Competitive hourly wage established by the current Support Staff Union
    # contractual bargaining agreement" — Wilmette 39's Head Custodian, live.
    r"competitive\s+(?:\w+\s+){0,2}(?:salary|salaries|wage|wages|pay|compensation|rate)"
    r")",
    re.IGNORECASE,
)
_PROSE_WEAK_RE = re.compile(
    r"(?:\bnegotiable\b|to\s+be\s+determined|\bT\.?B\.?D\.?\b)",
    re.IGNORECASE,
)
# Either strength. Used when a compensation label is already in scope.
_PROSE_ONLY_RE = re.compile(
    f"(?:{_PROSE_STRONG_RE.pattern}|{_PROSE_WEAK_RE.pattern})",
    re.IGNORECASE,
)

# ── Amount matching ──────────────────────────────────────────────────────

# Currency symbols seen in the wild plus the unicode fullwidth dollar
# sign, which AppliTrack's latin-1 round-trip occasionally produces.
_CURRENCY = r"[$$＄€£¥₹]"

# A number with optional thousands/decimal separators and an optional
# K/M magnitude suffix. Grouping is validated later, not in the regex,
# because US ("95,000.00") and European ("95.000,00") orders both occur.
_NUM = r"\d{1,3}(?:[.,  \s]\d{3})*(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?"
_SUFFIX = r"\s*(?:[Kk]\b|[Mm]\b|thousand\b|million\b)?"

# Strict: a currency symbol is required. Used on prose, where a bare
# number is far more likely to be "253 Days" or "Grade 5" than money.
_AMOUNT_STRICT = re.compile(
    rf"{_CURRENCY}\s*(?P<num>{_NUM})(?P<suffix>{_SUFFIX})",
)
# Lenient: no currency symbol required. Used only when a caller already
# knows the string is a compensation value (e.g. the value of a field
# literally labelled "Salary").
_AMOUNT_LENIENT = re.compile(
    rf"{_CURRENCY}?\s*(?P<num>{_NUM})(?P<suffix>{_SUFFIX})",
)

# Range separators. "and" is accepted only after the word "between",
# because an unanchored "and" happily joins two unrelated figures
# ("benefits worth $5,000 and a salary of $90,000").
_RANGE_SEP = r"(?:\s*(?:-|‐|‑|‒|–|—|―|to|through|thru|up\s+to)\s*)"
_RANGE_SEP_BETWEEN = r"(?:\s*(?:-|‐|‑|‒|–|—|―|to|through|thru|and)\s*)"

# Noise that may sit between the two halves of a range: a currency code
# ("$20.25 USD - $32.28 USD"), or a period word.
_INTERSTITIAL = r"(?:\s*(?:USD|CAD|EUR|GBP|US)\b)?(?:\s*(?:per\s+\w+|hourly|annually|annual|yearly|daily|monthly|/\s*\w+))?"

# Single-sided range cues.
_OPEN_UPPER_RE = re.compile(
    r"\b(?:up\s+to|no\s+more\s+than|not\s+to\s+exceed|maximum\s+of|max(?:imum)?)\b",
    re.IGNORECASE,
)
_OPEN_LOWER_RE = re.compile(
    r"\b(?:start(?:s|ing)?(?:\s+at)?|begin(?:s|ning)?(?:\s+at)?|from|"
    r"at\s+least|minimum(?:\s+of)?|min(?:imum)?|as\s+low\s+as|base)\b",
    re.IGNORECASE,
)

# Labels that introduce a compensation statement, in priority order.
# Tier 1 are explicit ranges; tier 2 are single figures or vaguer labels.
# Matched case-insensitively against prose.
_LABEL_TIERS: tuple[tuple[str, ...], ...] = (
    (
        r"full\s+salary\s+range",
        r"salary\s+range",
        r"pay\s+range",
        r"wage\s+range",
        r"compensation\s+range",
        r"hiring\s+range",
        r"target\s+hiring\s+range",
        r"salary\s+band",
        r"pay\s+band",
        r"annual\s+salary",
        r"salary\s+schedule\s+range",
    ),
    (
        r"starting\s+salary",
        r"start(?:ing)?\s+pay",
        r"hourly\s+rate",
        r"rate\s+of\s+pay",
        r"pay\s+rate",
        r"wage\s+classification",
        r"salary",
        r"compensation",
        r"wage",
        r"remuneration",
        # "pays" as well as "pay": Wheeling 21 states five of its postings'
        # rates as "This position pays $20.00 per hour", which `\bpay\b`
        # could never match because the trailing "s" eats the boundary.
        r"\bpays?\b",
    ),
)

# How far past a label to look for the figure. Niles 219 puts 55 chars of
# preamble ("Target hiring range for this position will be between ...")
# between the label and the number.
_LABEL_WINDOW = 220
# How far around a matched amount to look for a period word.
_PERIOD_LOOKAHEAD = 40
_PERIOD_LOOKBEHIND = 45
# How far around a matched amount to look for a disqualifying word.
_DISQUALIFY_WINDOW = 60


@dataclass(frozen=True)
class SalaryParse:
    """Outcome of parsing a compensation statement.

    `raw` is verbatim text from the posting (possibly truncated), and is
    the only field we are ever willing to show when parsing is uncertain.
    `minimum` / `maximum` are set only on a confident parse; `period` only
    when the posting actually stated it.
    """

    raw: str = ""
    minimum: float | None = None
    maximum: float | None = None
    period: str = ""

    @property
    def has_number(self) -> bool:
        return self.minimum is not None or self.maximum is not None

    def __bool__(self) -> bool:
        return bool(self.raw) or self.has_number


EMPTY = SalaryParse()


# ── Text helpers ─────────────────────────────────────────────────────────


def _clean_text(value: Any) -> str:
    """Unescape HTML entities, drop tags, and collapse whitespace."""
    if value is None:
        return ""
    s = str(value)
    if not s.strip():
        return ""
    if "<" in s and ">" in s:
        s = re.sub(r"<(?:script|style)\b[^>]*>.*?</(?:script|style)>", " ", s,
                   flags=re.IGNORECASE | re.DOTALL)
        s = re.sub(r"<[^>]+>", " ", s)
    # Two passes: entities can be double-encoded (&amp;nbsp;) in AppliTrack.
    s = _html_unescape(_html_unescape(s))
    s = s.replace(" ", " ").replace("​", "")
    return re.sub(r"\s+", " ", s).strip()


def _truncate_raw(s: str) -> str:
    """Trim verbatim text to a length the digest can render."""
    s = s.strip(" \t :;,-–—")
    if len(s) <= MAX_RAW_LENGTH:
        return s
    cut = s[:MAX_RAW_LENGTH]
    # Prefer a sentence or clause boundary so the excerpt reads cleanly.
    for stop in (". ", "; ", ", ", " "):
        idx = cut.rfind(stop)
        if idx > MAX_RAW_LENGTH * 0.6:
            return cut[:idx].rstrip(" .,;") + "…"
    return cut.rstrip() + "…"


def _to_float(num: str, suffix: str = "") -> float | None:
    """Convert a matched numeric string to a float.

    Handles US ("95,000.00"), European ("95.000,00"), space/narrow-space
    grouping ("95 000"), and K/M magnitude suffixes ("95K").
    """
    if not num:
        return None
    s = num.strip()
    # Normalize exotic spaces used as thousands separators.
    s = s.replace(" ", " ").replace(" ", " ")
    has_dot, has_comma = "." in s, "," in s

    if has_dot and has_comma:
        # Whichever separator appears last is the decimal point.
        dec = "." if s.rfind(".") > s.rfind(",") else ","
        grp = "," if dec == "." else "."
        s = s.replace(grp, "").replace(" ", "").replace(dec, ".")
    elif has_comma:
        parts = s.split(",")
        tail = parts[-1]
        if len(parts) == 2 and len(tail) == 2:
            # "1234,56" — European decimal comma.
            s = s.replace(" ", "").replace(",", ".")
        elif all(len(p) == 3 for p in parts[1:]):
            # "95,000" / "1,234,567" — thousands separators.
            s = s.replace(",", "").replace(" ", "")
        else:
            return None  # Unrecognizable grouping; refuse to guess.
    elif has_dot:
        parts = s.split(".")
        tail = parts[-1]
        if len(parts) == 2 and len(tail) in (1, 2):
            s = s.replace(" ", "")  # ordinary decimal
        elif all(len(p) == 3 for p in parts[1:]):
            # "95.000" / "1.234.567" — European thousands separators.
            s = s.replace(".", "").replace(" ", "")
        else:
            return None
    else:
        s = s.replace(" ", "")

    try:
        value = float(s)
    except ValueError:
        return None

    low = (suffix or "").strip().lower()
    if low in ("k", "thousand"):
        value *= 1_000
    elif low in ("m", "million"):
        value *= 1_000_000
    return value


def _detect_period(text: str) -> str:
    """Return the period word stated in `text`, or "" if none is."""
    m = _PERIOD_RE.search(text or "")
    if not m:
        return ""
    for name, period in _PERIOD_BY_GROUP.items():
        if m.group(name):
            return period
    return ""


def _in_bounds(value: float, period: str) -> bool:
    """True if `value` is plausible pay for `period`."""
    low, high = _BOUNDS.get(period, _UNKNOWN_BOUNDS)
    return low <= value <= high


def normalize_period(raw: Any) -> str:
    """Map an ATS period code or phrase to our vocabulary, else "".

    Accepts Schema.org `unitText` ("YEAR"), RedRover `payTypeId`
    ("HOURLY"), SchoolSpring `salaryCode` ("Per Year"), and free text.
    """
    if not raw:
        return ""
    s = _clean_text(raw).strip().lower().strip(".")
    if not s:
        return ""
    if s in _PERIOD_CODES:
        return _PERIOD_CODES[s]
    return _detect_period(s)


def is_stipend_pay_type(raw: Any) -> bool:
    """True if an ATS pay-type code marks this as supplemental pay.

    RedRover emits payTypeId=STIPEND with real amounts (e.g. 2641-3782)
    for extra-duty assignments. Those are not the role's salary.
    """
    if not raw:
        return False
    s = _clean_text(raw).strip().lower().replace("-", " ")
    return s in _STIPEND_PAY_TYPES or bool(_NOT_BASE_PAY_RE.search(s))


# ── Core parsing ─────────────────────────────────────────────────────────


def _find_amounts(text: str, strict: bool) -> list[tuple[int, int, float, str]]:
    """Return (start, end, value, suffix) for each currency amount found."""
    pattern = _AMOUNT_STRICT if strict else _AMOUNT_LENIENT
    out: list[tuple[int, int, float, str]] = []
    for m in pattern.finditer(text):
        value = _to_float(m.group("num"), m.group("suffix"))
        if value is None:
            continue
        out.append((m.start(), m.end(), value, m.group("suffix") or ""))
    return out


def _is_disqualified(text: str, start: int, end: int) -> bool:
    """True if a disqualifying word sits near the amount at [start, end)."""
    window = text[max(0, start - _DISQUALIFY_WINDOW):end + _DISQUALIFY_WINDOW]
    return bool(_NOT_BASE_PAY_RE.search(window))


def _period_near(text: str, start: int, end: int) -> str:
    """Find the period word stated around the amount at [start, end).

    Looks after the amount first ("$22.00 per hour", "$32.28 USD Hourly"),
    then before it ("Annual Salary ( $211,064.00 )", "hourly rate of $20").
    """
    after = text[end:end + _PERIOD_LOOKAHEAD]
    period = _detect_period(after)
    if period:
        return period
    before = text[max(0, start - _PERIOD_LOOKBEHIND):start]
    return _detect_period(before)


def _build(
    text: str,
    amounts: list[tuple[int, int, float, str]],
    raw: str,
) -> SalaryParse:
    """Assemble a SalaryParse from amounts found in `text`.

    Pairs the first two amounts into a range when a range separator joins
    them; otherwise treats the first amount as single-sided, using the
    surrounding wording to decide which side is open.
    """
    if not amounts:
        return SalaryParse(raw=_truncate_raw(raw))

    first = amounts[0]
    if _is_disqualified(text, first[0], first[1]):
        # The figure is a stipend/differential/reimbursement. Keep the
        # prose so the reader can judge, but claim no number.
        return SalaryParse(raw=_truncate_raw(raw))
    last = amounts[1] if len(amounts) >= 2 else first
    if _is_part_time_qualified(text, first[0], last[1]):
        # The range belongs to a fuller schedule than the advertised job.
        # Prose only — see _FTE_FRACTION_RE.
        return SalaryParse(raw=_truncate_raw(raw))

    low: float | None = None
    high: float | None = None
    period = _period_near(text, first[0], first[1])

    # Try to pair with the next amount as a range.
    if len(amounts) >= 2:
        second = amounts[1]
        between = text[first[1]:second[0]]
        preamble = text[max(0, first[0] - 30):first[0]]
        sep = _RANGE_SEP_BETWEEN if re.search(r"\bbetween\b", preamble, re.IGNORECASE) else _RANGE_SEP
        joined = re.fullmatch(rf"{_INTERSTITIAL}{sep}{_INTERSTITIAL}", between, re.IGNORECASE)
        if joined and not _is_disqualified(text, second[0], second[1]):
            low, high = first[2], second[2]
            if not period:
                period = _period_near(text, second[0], second[1])

    if low is None:
        # Single figure. Decide whether it is a floor or a ceiling.
        value = first[2]
        lead = text[max(0, first[0] - 45):first[0]]
        trail = text[first[1]:first[1] + 12]
        if _OPEN_UPPER_RE.search(lead):
            high = value
        elif _OPEN_LOWER_RE.search(lead) or trail.lstrip().startswith("+"):
            low = value
        else:
            low = high = value

    # Transposed range ("$120,000 - $95,000"): an obvious typo, so order
    # them. The verbatim text is preserved untouched in `raw`.
    if low is not None and high is not None and low > high:
        low, high = high, low

    # Plausibility gate. If either end is implausible for the stated
    # period, drop BOTH numbers — a half-parsed range is misleading.
    for value in (low, high):
        if value is not None and not _in_bounds(value, period):
            return SalaryParse(raw=_truncate_raw(raw))

    if period not in _VALID_PERIODS:
        period = ""
    return SalaryParse(raw=_truncate_raw(raw), minimum=low, maximum=high, period=period)


def parse_salary(raw: Any, *, strict: bool = False) -> SalaryParse:
    """Parse a compensation string into verbatim text plus optional numbers.

    `strict=True` requires a currency symbol, which is what prose needs
    ("Work Calendar: 253 Days" must not read as money). The default
    accepts a bare number, for callers handing us the value of a field
    that was literally labelled "Salary".

    Returns `EMPTY` when there is nothing worth showing.
    """
    text = _clean_text(raw)
    if not text:
        return EMPTY

    amounts = _find_amounts(text, strict=strict)
    if not amounts:
        # No figure. Keep the text only if it is a recognized compensation
        # statement; otherwise we would be storing arbitrary prose.
        if _PROSE_ONLY_RE.search(text):
            return SalaryParse(raw=_truncate_raw(text))
        return EMPTY
    return _build(text, amounts, text)


# How far past a refused figure we will read looking for the word that
# disqualified it. Long enough for "/hr differential" and for
# "(Full-time). This is a .50 FTE", short enough that the quote stays a
# phrase rather than a paragraph.
_QUALIFIER_TAIL = 80


def _qualifier_end(window: str, start: int) -> int:
    """Index just past the word that disqualified the figure at `start`.

    Returns `start` unchanged when the disqualifier sat *before* the figure
    and is therefore already inside the quote — Wheeling 21's "pay rate for
    the season: $3,392.00" needs no extension, and extending it would only
    tack on "Please see attached job description".
    """
    tail = window[start:start + _QUALIFIER_TAIL]
    if not tail:
        return start
    ends = [m.end() for m in _NOT_BASE_PAY_RE.finditer(tail)]
    for m in _FTE_FRACTION_RE.finditer(tail):
        try:
            value = float(m.group("fte"))
        except ValueError:
            continue
        if m.group("pct"):
            value /= 100.0
        if 0 < value < 1.0:
            ends.append(m.end())
    return start + min(ends) if ends else start


def extract_salary_from_text(text: Any) -> SalaryParse:
    """Find a compensation statement inside a block of prose or HTML.

    Scans for a salary label (highest-priority tier first) and reads the
    figure that follows it. Falls back to a numberless compensation
    phrase, so "Commensurate with experience" still reaches `salary_raw`.

    This is the workhorse for AppliTrack, Oracle HCM and Workday, whose
    salary statements are embedded in a job description.
    """
    body = _clean_text(text)
    if not body:
        return EMPTY

    for tier in _LABEL_TIERS:
        tier_re = re.compile(
            r"(?:^|[\s>•(\[])(" + "|".join(tier) + r")\s*[:\-–]?\s*",
            re.IGNORECASE,
        )
        best: SalaryParse | None = None
        for m in tier_re.finditer(body):
            window = body[m.end():m.end() + _LABEL_WINDOW]
            if not window:
                continue
            amounts = _find_amounts(window, strict=True)
            if amounts:
                # Keep the label in the verbatim text so the reader sees
                # what the number was called.
                end = amounts[min(1, len(amounts) - 1)][1]
                raw = body[m.start(1):m.end() + end]
                parsed = _build(window, amounts, raw)
                if parsed.has_number:
                    return parsed
                # `_build` refused the figure. Quoting the label plus the
                # bare number would put the very figure we just rejected in
                # front of the reader: Niles 219's "SALARY RANGE : CS grade
                # with $3/hr differential" became the prose "SALARY RANGE :
                # CS grade with $3", which reads as $3 pay. Quote the clause
                # instead, through the word that disqualified it, so the
                # reader sees the figure *and* why it is not the salary.
                #
                # The label is dropped from this one quote on purpose. It is
                # the least informative part, and keeping it is what pushed
                # Wheeling 21's part-time range past the digest's display cap
                # — truncating away the ".50 FTE" the quote exists to show.
                best = best or SalaryParse(
                    raw=_truncate_raw(
                        body[m.end():m.end() + _qualifier_end(window, end)]
                    )
                )
            elif _PROSE_ONLY_RE.search(window):
                phrase = _PROSE_ONLY_RE.search(window)
                raw = body[m.start(1):m.end() + phrase.end()]
                best = best or SalaryParse(raw=_truncate_raw(raw))
        if best is not None:
            return best

    # No label at all. Accept a bare numberless compensation phrase
    # ("Commensurate with experience" standing on its own).
    phrase = _PROSE_ONLY_RE.search(body)
    if phrase:
        start = max(0, phrase.start() - 30)
        return SalaryParse(raw=_truncate_raw(body[start:phrase.end() + 30]))
    return EMPTY


def salary_from_numbers(
    minimum: Any = None,
    maximum: Any = None,
    period: Any = "",
    *,
    pay_type: Any = None,
    raw: str = "",
) -> SalaryParse:
    """Build a SalaryParse from an ATS's own structured numeric fields.

    Used by SchoolSpring (`payMin`/`payMax`/`salaryCode`), RedRover
    (`minPay`/`maxPay`/`payTypeId`), EdJoin (`salaryMin`/`salaryMax`) and
    Schema.org JSON-LD. No text parsing is involved, so this is the
    highest-confidence path.

    Returns `EMPTY` when `pay_type` marks the money as supplemental, so a
    RedRover STIPEND row never becomes a salary.
    """
    if pay_type is not None and is_stipend_pay_type(pay_type):
        return EMPTY

    canonical = normalize_period(period) or normalize_period(pay_type)

    def _num(value: Any) -> float | None:
        if value is None or value == "":
            return None
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            out = float(value)
        else:
            out = _to_float(_clean_text(value))
        if out is None or out <= 0:
            return None
        return out

    low, high = _num(minimum), _num(maximum)
    if low is None and high is None:
        return parse_salary(raw) if raw else EMPTY

    if low is not None and high is not None and low > high:
        low, high = high, low
    for value in (low, high):
        if value is not None and not _in_bounds(value, canonical):
            return parse_salary(raw) if raw else EMPTY

    return SalaryParse(
        raw=_truncate_raw(raw) if raw else format_salary(low, high, canonical),
        minimum=low,
        maximum=high,
        period=canonical,
    )


# Schema.org JobPosting.baseSalary — emitted by JazzHR and by any ATS that
# bothers with structured data. Highest-confidence text-side source.
_JSONLD_RE = re.compile(
    r'<script[^>]*type\s*=\s*["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)


def extract_jsonld_salary(html: Any) -> SalaryParse:
    """Pull `baseSalary` out of a page's Schema.org JobPosting JSON-LD.

    Returns `EMPTY` when the page has no JSON-LD, no JobPosting node, or
    no `baseSalary`. Malformed JSON is skipped rather than raised.
    """
    if not html:
        return EMPTY
    text = str(html)
    if "ld+json" not in text.lower():
        return EMPTY

    for block in _JSONLD_RE.finditer(text):
        payload = block.group(1).strip()
        if not payload:
            continue
        try:
            data = json.loads(payload)
        except (ValueError, TypeError):
            continue
        found = _walk_jsonld(data)
        if found:
            return found
    return EMPTY


def _walk_jsonld(node: Any, _depth: int = 0) -> SalaryParse | None:
    """Depth-first search for a baseSalary node in parsed JSON-LD."""
    if _depth > 8:
        return None
    if isinstance(node, list):
        for item in node:
            found = _walk_jsonld(item, _depth + 1)
            if found:
                return found
        return None
    if not isinstance(node, dict):
        return None

    for key in ("baseSalary", "estimatedSalary"):
        if key in node:
            parsed = _parse_monetary_amount(node[key])
            if parsed:
                return parsed
    for value in node.values():
        if isinstance(value, (dict, list)):
            found = _walk_jsonld(value, _depth + 1)
            if found:
                return found
    return None


def _parse_monetary_amount(node: Any) -> SalaryParse | None:
    """Parse a Schema.org MonetaryAmount / QuantitativeValue node."""
    if isinstance(node, (int, float)) and not isinstance(node, bool):
        return salary_from_numbers(node, node) or None
    if isinstance(node, str):
        return parse_salary(node) or None
    if not isinstance(node, dict):
        return None

    value = node.get("value", node)
    period = node.get("unitText") or ""
    if isinstance(value, dict):
        period = value.get("unitText") or period
        low = value.get("minValue")
        high = value.get("maxValue")
        single = value.get("value")
        if low is None and high is None and single is not None:
            low = high = single
    elif isinstance(value, (int, float, str)):
        low = high = value
    else:
        return None

    parsed = salary_from_numbers(low, high, period)
    return parsed or None


# ── Rendering ────────────────────────────────────────────────────────────

_PERIOD_LABELS = {
    PERIOD_YEAR: "/yr",
    PERIOD_HOUR: "/hr",
    PERIOD_DAY: "/day",
    PERIOD_WEEK: "/wk",
    PERIOD_MONTH: "/mo",
}


def format_salary(
    minimum: float | None,
    maximum: float | None,
    period: str = "",
) -> str:
    """Render a parsed range for display, e.g. "$95,000 - $120,443/yr".

    Hourly and daily figures keep cents; annual figures are shown whole.
    Returns "" when there is no number.
    """
    if minimum is None and maximum is None:
        return ""

    def _fmt(value: float) -> str:
        if period in (PERIOD_HOUR, PERIOD_DAY) or (value < 1000 and value % 1):
            return f"${value:,.2f}"
        return f"${value:,.0f}"

    suffix = _PERIOD_LABELS.get(period, "")
    if minimum is not None and maximum is not None:
        if minimum == maximum:
            return f"{_fmt(minimum)}{suffix}"
        return f"{_fmt(minimum)} - {_fmt(maximum)}{suffix}"
    if minimum is not None:
        return f"From {_fmt(minimum)}{suffix}"
    return f"Up to {_fmt(maximum)}{suffix}"


def salary_display(listing: Any) -> str:
    """Best display string for a JobListing, or "" if it stated nothing.

    Prefers the parsed range (compact and scannable) and falls back to the
    posting's verbatim prose, which is all we have for "Commensurate with
    experience" style statements.
    """
    formatted = format_salary(
        getattr(listing, "salary_min", None),
        getattr(listing, "salary_max", None),
        getattr(listing, "salary_period", "") or "",
    )
    if formatted:
        return formatted
    return (getattr(listing, "salary_raw", "") or "").strip()


def apply_to_listing(listing: Any, parsed: SalaryParse | None) -> bool:
    """Write a SalaryParse onto a JobListing. Returns True if anything set.

    Never clears an existing value with an empty one, so a cheap list-page
    extraction is not overwritten by a failed detail fetch.
    """
    if parsed is None or not parsed:
        return False
    changed = False
    if parsed.raw and not getattr(listing, "salary_raw", ""):
        listing.salary_raw = parsed.raw
        changed = True
    if parsed.minimum is not None and getattr(listing, "salary_min", None) is None:
        listing.salary_min = parsed.minimum
        changed = True
    if parsed.maximum is not None and getattr(listing, "salary_max", None) is None:
        listing.salary_max = parsed.maximum
        changed = True
    if parsed.period and not getattr(listing, "salary_period", ""):
        listing.salary_period = parsed.period
        changed = True
    return changed
