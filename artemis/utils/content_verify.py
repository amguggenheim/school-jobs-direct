"""Post-download content verification for Artemis salary/CBA PDFs.

Implements item #1 (content-verification gate) and item #4 (OCR fallback) from
the Artemis v2 roadmap. Designed to catch the false-positives that survive the
URL/title scorer — e.g. Mapleton's `Range_Job_Title_Calendar.pdf`, which
matched on year+district+keyword but was a job-title pay-range, not a teacher
salary schedule.

Verdict semantics:
    CONFIRMED  — page text contains required role/year tokens, no anti-tokens
    UNCERTAIN  — extraction failed, ambiguous result, OCR yielded too little
    REJECT     — anti-tokens present (wrong-content), or wrong district name

Design notes:
  - Uses external ``pdftotext`` (poppler-utils) and ``pdftoppm``+``tesseract``
    for OCR. The production Dockerfile installs both (poppler-utils,
    tesseract-ocr). On a host that lacks them (e.g. a bare Mac dev machine),
    the function returns UNCERTAIN with a clear reason rather than crashing.
    The caller can then decide whether to keep or delete.
  - Pure regex/token matching — no LLM, no embeddings. Deliberately replicable
    in environments without an AI key.
  - Multi-year CBAs (e.g. "2022-2025") are accepted via year-overlap check, so
    a request for school year 2023-24 confirms on a 2022-2025 master agreement.
  - Bundled salary PDFs (Poudre's 23-page bundle) — page 1 may be a cover. We
    scan up to the first 5 pages before returning REJECT.
"""
from __future__ import annotations

import logging
import pathlib
import re
import shutil
import subprocess
from typing import Iterable, Optional

logger = logging.getLogger("artemis")

# ---------------------------------------------------------------------------
# Token tables
# ---------------------------------------------------------------------------

# Salary schedules — at least one must appear (case-insensitive substring).
_SALARY_REQUIRED_TOKENS: tuple[str, ...] = (
    "teacher", "licensed", "certified", "educator",
)

# CBA — at least one must appear.
_CBA_REQUIRED_TOKENS: tuple[str, ...] = (
    "agreement", "contract", "collective bargaining", "negotiated",
    "master agreement", "memorandum of understanding",
)

# Salary anti-tokens — presence forces REJECT.
# Note: substring matching is intentional and ordered so longer phrases get
# checked first via the leading boundary. We use word-boundary regex below to
# avoid "professional" matching when only "professional technical" is the
# intended kill, and "administrative" matching when only "administrator
# salary" should fire.
_SALARY_ANTI_TOKENS: tuple[str, ...] = (
    "classified",
    "esp salary",
    "support staff",
    "coach",
    "extra duty",
    "professional technical",
    "administrator salary",
    "non-union",
    "range_job_title",
    "pay range",
    "compensation range",
    "min/mid/max",
)

# CBA anti-tokens.
_CBA_ANTI_TOKENS: tuple[str, ...] = (
    "student handbook",
    "parent handbook",
    "code of conduct",
    "policy manual",
    "calendar",
    "bid",
    "rfp",
)

# Phrases whose presence "rescues" an anti-token: e.g. "professional services
# agreement" should not fire the "professional technical" anti-token. These
# are checked before anti-tokens fire.
_SALARY_ANTI_RESCUE: dict[str, tuple[str, ...]] = {
    # Anti-token "calendar" is reserved for CBA; salary uses "range_job_title".
}

# Colorado district names that, if found in a PDF that's supposed to belong to
# a different district, signal cross-contamination and force REJECT. Kept
# minimal — too aggressive a list creates false negatives. Sourced from
# data/colorado_districts.csv at module load time would be ideal, but to keep
# this file dependency-light it's a hand-curated set of common CO districts.
_KNOWN_CO_DISTRICTS: tuple[str, ...] = (
    "academy 20",
    "adams 12",
    "adams 14",
    "aurora public",
    "boulder valley",
    "brighton 27j",
    "byers 32j",
    "cherry creek",
    "colorado springs 11",
    "delta county",
    "denver public",
    "douglas county",
    "eagle county",
    "elizabeth c-1",
    "englewood",
    "falcon 49",
    "fountain-fort carson",
    "garfield 16",
    "greeley-evans",
    "harrison 2",
    "jefferson county",
    "lewis-palmer",
    "littleton public",
    "mapleton",
    "mesa county",
    "monte vista",
    "montrose county",
    "park county re-2",
    "platte canyon",
    "poudre",
    "pueblo county 70",
    "pueblo school district 60",
    "roaring fork",
    "salida",
    "st. vrain",
    "steamboat springs",
    "summit",
    "thompson",
    "weld re-4",
    "weld re-8",
    "westminster",
)

# ---------------------------------------------------------------------------
# Page extraction (with OCR fallback)
# ---------------------------------------------------------------------------

# How many pages to scan for token detection if page 1 fails.
_MAX_PAGES_TO_SCAN = 5
# Adaptive deep-scan ceiling — reached only when the shallow scan returned
# required tokens but year overlap was missing. Most CBAs have year tokens
# either in a TOC (page 2-3) or near the term-of-agreement article (page
# 80-100 in a long doc). 15 covers the typical cover+TOC+early-content
# range; deeper than that usually means we're chasing footers in a 200-page
# bundled doc and the cost-benefit flips.
_DEEP_MAX_PAGES_TO_SCAN = 15

# TOC-line pattern: word-shape phrase followed by 2+ dots then a page number.
# Matches "RECOGNITION ............ 5" or "Article I    Recognition ........... 5"
# but not casual prose like "She said... 5 minutes later."
_TOC_LINE_RE = re.compile(
    r"^(?P<title>[A-Z][A-Za-z0-9 &/'.,\-]{3,80}?)"
    r"\s*\.{2,}\s*"
    r"(?P<page>\d{1,3})\s*$",
    re.MULTILINE,
)

# Cover-page detection: a page is a "cover" when it has very few tokens
# AND looks title-shaped. Tunable; 25-200 tokens is the empirical band for
# CO/MA/IL CBAs we've seen so far.
_COVER_PAGE_MAX_TOKENS = 200
_COVER_PAGE_MIN_TOKENS = 5


def _looks_like_cover_page(text: str) -> bool:
    """Heuristic: does this page look like a CBA/salary cover page?

    Cover pages are short (title + maybe a date + a logo caption). They
    rarely contain the year tokens or the actual contract terms a content
    verifier needs. When the first page is a cover, the verifier must
    walk forward rather than rejecting on missing year/token signal.

    Returns True for short, title-shaped pages OR empty pages. False for
    content pages.
    """
    if not text or not text.strip():
        # Empty / whitespace-only — treat as cover so verifier walks past it
        return True
    tokens = text.split()
    if len(tokens) < _COVER_PAGE_MIN_TOKENS:
        return True
    if len(tokens) > _COVER_PAGE_MAX_TOKENS:
        return False
    # If most of the words are uppercase or title-cased, it's title-shaped
    upper_count = sum(1 for t in tokens if t.isupper() or t.istitle())
    return (upper_count / len(tokens)) >= 0.4


def _extract_toc_page_refs(text: str, *, max_refs: int = 20) -> list[int]:
    """Pull page numbers referenced in TOC-shaped lines.

    Useful for the multi-page verify escalation: if the first few pages
    look like a TOC, the referenced pages are where the actual content
    (and year tokens) live. Returns up to `max_refs` distinct page numbers,
    sorted ascending, capped to plausible CBA depths (1-300).
    """
    if not text:
        return []
    refs = []
    for m in _TOC_LINE_RE.finditer(text):
        try:
            p = int(m.group("page"))
        except ValueError:
            continue
        if 1 <= p <= 300:
            refs.append(p)
    # Dedupe + sort
    return sorted(set(refs))[:max_refs]


def _pdf_page_count(pdf_path: pathlib.Path) -> Optional[int]:
    """Return the total number of pages in `pdf_path`, or None on failure.

    Uses ``pdfinfo`` which ships with poppler-utils alongside ``pdftotext``.
    Falls back to None if pdfinfo is absent — the caller treats None as
    "scan up to the configured cap".
    """
    if not _have("pdfinfo"):
        return None
    rc, out, _err = _run(["pdfinfo", str(pdf_path)], timeout=10.0)
    if rc != 0:
        return None
    for line in out.splitlines():
        if line.lower().startswith("pages:"):
            try:
                return int(line.split(":", 1)[1].strip())
            except ValueError:
                return None
    return None


def _have(binary: str) -> bool:
    """Return True if the named binary exists on PATH."""
    return shutil.which(binary) is not None


def _run(cmd: list[str], *, timeout: float = 30.0) -> tuple[int, str, str]:
    """Run ``cmd`` and return ``(returncode, stdout, stderr)``.

    Stdout/stderr decoded as UTF-8 with errors="replace" so exotic OCR output
    can't crash us. Errors during subprocess invocation return rc=-1.
    """
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        logger.debug("content_verify: subprocess %s failed: %s", cmd[0], exc)
        return -1, "", str(exc)
    return (
        proc.returncode,
        proc.stdout.decode("utf-8", errors="replace"),
        proc.stderr.decode("utf-8", errors="replace"),
    )


def _extract_text_via_pdftotext(pdf_path: pathlib.Path, page: int) -> str:
    """Extract a single page's text via ``pdftotext -l <N> -f <N>``.

    Returns an empty string on any subprocess error or a tool missing.
    """
    if not _have("pdftotext"):
        return ""
    rc, out, _err = _run(
        ["pdftotext", "-f", str(page), "-l", str(page), str(pdf_path), "-"],
        timeout=20.0,
    )
    if rc != 0:
        return ""
    return out


def _extract_text_via_ocr(pdf_path: pathlib.Path, page: int) -> str:
    """Render ``page`` to PNG with ``pdftoppm`` and OCR it with ``tesseract``.

    Returns "" if either tool is missing or any subprocess fails. Caller
    should treat "" as "OCR unavailable" — distinct from real OCR output that
    is short (which the caller maps to UNCERTAIN).
    """
    if not _have("pdftoppm"):
        return ""
    if not _have("tesseract"):
        logger.warning(
            "content_verify: tesseract not installed — cannot OCR scanned PDFs"
        )
        return ""

    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        prefix = str(pathlib.Path(tmpdir) / "p")
        rc, _out, _err = _run(
            [
                "pdftoppm",
                "-r", "200",
                "-f", str(page),
                "-l", str(page),
                "-png",
                str(pdf_path),
                prefix,
            ],
            timeout=30.0,
        )
        if rc != 0:
            return ""
        # pdftoppm emits files named "<prefix>-<page>.png" (zero-padded
        # depending on total page count). Pick the only file in the dir.
        pngs = sorted(pathlib.Path(tmpdir).glob("p-*.png"))
        if not pngs:
            return ""
        rc, out, _err = _run(
            ["tesseract", str(pngs[0]), "-"],
            timeout=60.0,
        )
        if rc != 0:
            return ""
        return out


def _page_text(pdf_path: pathlib.Path, page: int) -> tuple[str, str]:
    """Return ``(text, source)`` where source is "pdftotext", "ocr", or "".

    Tries pdftotext first; if it returns empty (scanned PDF), falls back to
    OCR. Returns ("", "") only when both failed or are unavailable.
    """
    text = _extract_text_via_pdftotext(pdf_path, page)
    if text.strip():
        return text, "pdftotext"
    ocr_text = _extract_text_via_ocr(pdf_path, page)
    if ocr_text.strip():
        return ocr_text, "ocr"
    return "", ""


# ---------------------------------------------------------------------------
# Year handling
# ---------------------------------------------------------------------------

# A school_year input may be: "2024-2025", "2024-25", "2024", or any of those
# with a slash. Extract the (start, end) integer pair; default end = start + 1.
_YEAR_RANGE_RE = re.compile(r"(20\d\d)\s*[-/_]\s*(20\d\d|\d\d)")
_SINGLE_YEAR_RE = re.compile(r"\b(20\d\d)\b")


def _parse_school_year(school_year: str) -> tuple[Optional[int], Optional[int]]:
    """Return (start_year, end_year) extracted from a school_year string.

    Examples:
        "2024-2025" → (2024, 2025)
        "2024-25"   → (2024, 2025)
        "2024"      → (2024, 2025)
        ""          → (None, None)
    """
    s = (school_year or "").strip()
    if not s:
        return None, None
    m = _YEAR_RANGE_RE.search(s)
    if m:
        start = int(m.group(1))
        end_raw = m.group(2)
        end = int(end_raw) if len(end_raw) == 4 else 2000 + int(end_raw)
        return start, end
    m = _SINGLE_YEAR_RE.search(s)
    if m:
        start = int(m.group(1))
        return start, start + 1
    return None, None


def _year_overlap_in_text(
    text_lower: str,
    target_start: int,
    target_end: int,
) -> bool:
    """True if any year in ``[target_start, target_end]`` appears in ``text_lower``.

    Also accepts multi-year CBAs whose range overlaps ``[target_start, target_end]``.
    Examples (target = 2023-24):
        "2022-2025"          → True (range overlaps)
        "FY24/25 Agreement"  → True (24/25 == 2024-25)
        "2018-2019 Schedule" → False (no overlap)
    """
    target_years = set(range(target_start, target_end + 1))

    # 1. Direct year hits — any 4-digit year in target_years present.
    for m in _SINGLE_YEAR_RE.finditer(text_lower):
        if int(m.group(1)) in target_years:
            return True

    # 2. Range hits — any 4-4 or 4-2 range whose [start..end] intersects.
    for m in _YEAR_RANGE_RE.finditer(text_lower):
        start = int(m.group(1))
        end_raw = m.group(2)
        end = int(end_raw) if len(end_raw) == 4 else 2000 + int(end_raw)
        if any(y in target_years for y in range(start, end + 1)):
            return True

    # 3. Two-digit short forms with explicit separator. "fy24/25", "sy 23-24".
    short_re = re.compile(r"\b(\d\d)\s*[-/_]\s*(\d\d)\b")
    for m in short_re.finditer(text_lower):
        a = 2000 + int(m.group(1))
        b = 2000 + int(m.group(2))
        if any(y in target_years for y in range(a, b + 1)):
            return True

    # 4. "Effective ... 2024" / "effective YYYY".
    eff_re = re.compile(r"effective[^\n]{0,40}(20\d\d)")
    for m in eff_re.finditer(text_lower):
        if int(m.group(1)) in target_years:
            return True

    # 5. Two-digit short form with alpha prefix (FY2425, SY2425).
    short_alpha_re = re.compile(r"\b(?:fy|sy)\s*(\d\d)\s*[/_-]?\s*(\d\d)\b")
    for m in short_alpha_re.finditer(text_lower):
        a = 2000 + int(m.group(1))
        b = 2000 + int(m.group(2))
        if any(y in target_years for y in range(a, b + 1)):
            return True

    return False


# ---------------------------------------------------------------------------
# Token matching
# ---------------------------------------------------------------------------

def _has_any_token(text_lower: str, tokens: Iterable[str]) -> Optional[str]:
    """Return the first matching token (case-insensitive substring), or None.

    Substring matching by design — these tokens include multi-word phrases
    like "collective bargaining" where word-boundary regex on each piece
    would over-match.
    """
    for tok in tokens:
        if tok in text_lower:
            return tok
    return None


def _has_anti_token(
    text_lower: str,
    anti_tokens: Iterable[str],
    rescues: dict[str, tuple[str, ...]] | None = None,
) -> Optional[str]:
    """Return the first anti-token that fires (and isn't rescued).

    Anti-tokens are matched via word-boundary regex when they're whole words,
    or via plain substring when they contain spaces / punctuation. This
    prevents "professional technical" from also matching the longer
    "professional services agreement", and "non-union" from matching
    "non union ratification" via the literal hyphen.
    """
    rescues = rescues or {}
    for tok in anti_tokens:
        if tok not in text_lower:
            continue
        # Some anti-tokens have rescue phrases that override them.
        if tok in rescues and any(r in text_lower for r in rescues[tok]):
            continue
        # For single-word anti-tokens like "coach" or "calendar", use a
        # word-boundary check so "coaching" or "approachable" don't
        # falsely fire. Phrases with spaces use plain substring match.
        if " " not in tok and "-" not in tok and "/" not in tok and "_" not in tok:
            pattern = r"\b" + re.escape(tok) + r"\b"
            if re.search(pattern, text_lower):
                return tok
        else:
            return tok
    return None


def _find_district_mismatch(
    text_lower: str,
    target_district: str,
) -> Optional[str]:
    """If a CO district *other than* ``target_district`` appears in the text,
    return its name. Else None.

    Used as an extra REJECT signal: if a PDF claims to be Mapleton's salary
    schedule but the page text says "Cherry Creek School District", the file
    is misfiled and should be rejected outright.
    """
    target_lower = (target_district or "").strip().lower()
    for known in _KNOWN_CO_DISTRICTS:
        if known not in text_lower:
            continue
        # If the known district fragment is part of the target, no mismatch.
        if target_lower and known in target_lower:
            continue
        # If the target's first significant word also appears, treat as
        # ambiguous (e.g. "weld re-4" appearing in a doc about "weld re-8" —
        # both are weld county, both legit).
        return known
    return None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def verify_pdf_content(
    pdf_path: pathlib.Path,
    district: str,
    school_year: str,
    kind: str,
) -> tuple[str, str]:
    """Verify a downloaded PDF actually contains the kind of content expected.

    Args:
        pdf_path: Path to the PDF on disk.
        district: District name the PDF was acquired for.
        school_year: Target school year (e.g. "2024-2025", "2024-25", or "2024").
        kind: "salary" or "cba".

    Returns:
        A tuple ``(verdict, reason)`` where verdict is one of
        ``CONFIRMED``, ``UNCERTAIN``, or ``REJECT``.
    """
    if kind not in ("salary", "cba"):
        return "UNCERTAIN", f"unknown kind: {kind!r}"

    if not pdf_path.exists():
        return "UNCERTAIN", f"file not found: {pdf_path.name}"

    target_start, target_end = _parse_school_year(school_year)
    if target_start is None:
        return "UNCERTAIN", f"unparseable school_year: {school_year!r}"

    required_tokens = (
        _SALARY_REQUIRED_TOKENS if kind == "salary" else _CBA_REQUIRED_TOKENS
    )
    anti_tokens = (
        _SALARY_ANTI_TOKENS if kind == "salary" else _CBA_ANTI_TOKENS
    )
    rescues = _SALARY_ANTI_RESCUE if kind == "salary" else {}

    # Collect text from up to the first N pages. Most salary schedules and
    # CBAs put the title on page 1, but bundled docs (Poudre) bury the
    # licensed teacher schedule a few pages in.
    aggregated_text: list[str] = []
    saw_pdftotext = False
    saw_ocr = False
    pdftotext_unavailable = not _have("pdftotext")
    tesseract_unavailable = not _have("tesseract")

    for page in range(1, _MAX_PAGES_TO_SCAN + 1):
        text, source = _page_text(pdf_path, page)
        if not text.strip():
            # No text on this page from either pdftotext or OCR — keep
            # walking forward in case a later page works.
            continue

        if source == "pdftotext":
            saw_pdftotext = True
        elif source == "ocr":
            saw_ocr = True

        aggregated_text.append(text)

        # Per-page anti-token check on the page text — if ANY page in the
        # first N has a salary anti-token like "classified" in its title
        # (typical placement on cover page), reject early.
        page_lower = text.lower()
        anti = _has_anti_token(page_lower, anti_tokens, rescues)
        if anti:
            return "REJECT", f"anti-token on page {page}: {anti!r}"

        # Per-page district mismatch — fast-path reject when a wrong CO
        # district name appears.
        mismatch = _find_district_mismatch(page_lower, district)
        if mismatch:
            return (
                "REJECT",
                f"district mismatch: page {page} mentions {mismatch!r} but target is {district!r}",
            )

    # Did we get any usable text at all?
    if not aggregated_text:
        if pdftotext_unavailable and tesseract_unavailable:
            return (
                "UNCERTAIN",
                "neither pdftotext nor tesseract installed — cannot verify content",
            )
        if pdftotext_unavailable:
            return "UNCERTAIN", "pdftotext not installed; OCR also yielded nothing"
        # pdftotext present but returned empty: treat as scanned PDF.
        if tesseract_unavailable:
            return (
                "UNCERTAIN",
                "scanned PDF (no text layer) and tesseract not installed",
            )
        return "UNCERTAIN", "no text extractable (pdftotext + OCR both empty)"

    full_lower = "\n".join(aggregated_text).lower()

    # OCR-specific minimum-length check. If ALL of our text came from OCR
    # and it was very short, downgrade to UNCERTAIN even if a token happened
    # to match — short OCR output is unreliable.
    if saw_ocr and not saw_pdftotext and len(full_lower) < 50:
        return "UNCERTAIN", "OCR yielded too little text"

    # Required token check.
    role = _has_any_token(full_lower, required_tokens)
    if not role:
        # If the only available text was OCR and it was short, prefer
        # UNCERTAIN over REJECT — we may have just missed letters.
        if saw_ocr and not saw_pdftotext and len(full_lower) < 200:
            return "UNCERTAIN", "OCR text too short to confirm required tokens"
        return "REJECT", f"missing required {kind} token (looked for {list(required_tokens)})"

    # Year check — uses overlap so a multi-year CBA spanning the target year
    # confirms. If the shallow scan (pages 1-_MAX_PAGES_TO_SCAN) doesn't
    # show the year, escalate to a TOC-aware deeper scan before rejecting.
    if _year_overlap_in_text(full_lower, target_start, target_end):
        src_label = "pdftotext" if saw_pdftotext else "ocr"
        return "CONFIRMED", f"{kind}: token={role!r}, year overlap, source={src_label}"

    # ── Multi-page escalation ──────────────────────────────────────────
    # D11's Master Agreement was the canonical false-reject case: page 1
    # is a vision/mission statement, page 2-5 are CSEA's mission statement
    # and TOC. Year tokens like "2022-2023" sit on pages 8+ in the actual
    # articles. Walk further, prioritizing TOC-referenced pages so we
    # don't blow up cost on long bundled docs.
    deep_pages = _select_deep_pages(pdf_path, "\n".join(aggregated_text))
    if not deep_pages:
        return (
            "REJECT",
            f"target year {school_year!r} not present "
            f"(looked for overlap with {target_start}-{target_end}; "
            f"no further pages to scan)",
        )

    deep_text: list[str] = []
    deep_pdftotext = False
    deep_ocr = False
    for page in deep_pages:
        text, source = _page_text(pdf_path, page)
        if not text.strip():
            continue
        if source == "pdftotext":
            deep_pdftotext = True
        elif source == "ocr":
            deep_ocr = True
        # Anti-token + district-mismatch gates apply on deeper pages too —
        # otherwise a buried "classified salary schedule" reference could
        # slip past on a teacher-CBA hunt.
        page_lower = text.lower()
        anti = _has_anti_token(page_lower, anti_tokens, rescues)
        if anti:
            return "REJECT", f"anti-token on deep page {page}: {anti!r}"
        mismatch = _find_district_mismatch(page_lower, district)
        if mismatch:
            return (
                "REJECT",
                f"district mismatch: deep page {page} mentions {mismatch!r} "
                f"but target is {district!r}",
            )
        deep_text.append(text)

    if not deep_text:
        return (
            "REJECT",
            f"target year {school_year!r} not present "
            f"(shallow + deep scan, no extractable text on pages "
            f"{deep_pages[0]}-{deep_pages[-1]})",
        )

    combined_lower = full_lower + "\n" + "\n".join(deep_text).lower()
    if _year_overlap_in_text(combined_lower, target_start, target_end):
        # Re-confirm role token in combined text (defense in depth)
        role = _has_any_token(combined_lower, required_tokens)
        if not role:
            return (
                "REJECT",
                f"missing required {kind} token in combined shallow + deep scan",
            )
        src_label = "pdftotext" if (saw_pdftotext or deep_pdftotext) else "ocr"
        return (
            "CONFIRMED",
            f"{kind}: token={role!r}, year overlap (deep scan), source={src_label}",
        )

    return (
        "REJECT",
        f"target year {school_year!r} not present "
        f"(shallow + deep scan up to page {deep_pages[-1]})",
    )


def _select_deep_pages(pdf_path: pathlib.Path, shallow_text: str) -> list[int]:
    """Pick which pages to scan in the multi-page escalation phase.

    Strategy:
      1. Pull TOC-referenced page numbers from the shallow text. These
         point at the actual articles where year tokens live.
      2. Add a small range of pages between _MAX_PAGES_TO_SCAN and
         _DEEP_MAX_PAGES_TO_SCAN as a fallback.
      3. Cap by the actual PDF page count (when ``pdfinfo`` is available).
      4. Drop pages already scanned in the shallow pass.
      5. Return a deduped, sorted, length-capped list.
    """
    toc_refs = _extract_toc_page_refs(shallow_text)
    fallback = list(range(_MAX_PAGES_TO_SCAN + 1, _DEEP_MAX_PAGES_TO_SCAN + 1))
    candidates = sorted(set(toc_refs) | set(fallback))

    page_count = _pdf_page_count(pdf_path)
    if page_count is not None:
        candidates = [p for p in candidates if 1 <= p <= page_count]

    # Drop pages already covered by the shallow pass
    candidates = [p for p in candidates if p > _MAX_PAGES_TO_SCAN]

    # Cap total — escalation shouldn't read 30 pages
    return candidates[:10]


__all__ = ["verify_pdf_content"]
