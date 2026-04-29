"""Gemini salary/CBA extraction — pure functions.

Extracted from web/app.py — no logic changes, just moved to its own module.

Functions:
  _pdf_table_hint          pdfplumber table dimension detection
  _sanitize_year_entry     strip unexpected keys from Gemini year entry
  _sanitize_gemini_response  strip unexpected keys from full response
  _close_truncated_json    repair truncated JSON output
  _parse_gemini_json       parse Gemini JSON with recovery
  _run_salary_gemini       upload PDF, extract salary grid via Gemini
  _annotate_salary_rows    attach per-row validation objects
  _audit_salary_rows       full schedule audit (issues, warnings, stats)
  _normalize_cba_result    coerce Gemini CBA output to correct types
  _run_cba_gemini          upload CBA PDF, extract rules via Gemini
  _format_cba_notes        turn CBA extraction into human-readable notes
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from fastapi import HTTPException

from utils.salary_utils import lane_sort_key as _lane_sort_key
from web.services.salary_validator import SALARY_MIN, SALARY_MAX

logger = logging.getLogger("school_jobs_direct")


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_SALARY_GEMINI_PROMPT = """Extract all teacher salary schedules from this PDF.

CRITICAL — if this document covers MULTIPLE school years (e.g. a multi-year CBA covering 2024-2025, 2025-2026, and 2026-2027), extract EACH year as a separate entry. If only one year is present, return a "years" array with exactly one element. Order entries chronologically.

Return a JSON object with EXACTLY this structure — no extra keys, no markdown, no explanation:
{
  "district_name": "Full official district name as shown in the document",
  "years": [
    {
      "school_year": "e.g. 2025-2026",
      "schedule": [
        [0, "BA", 55000],
        [0, "MA", 58000]
      ],
      "extraction_flags": {
        "salary_table_pages": [4, 5],
        "employee_classification": "Certified/Licensed Classroom Teacher",
        "document_status": "Adopted",
        "effective_date": "",
        "board_approval_date": "",
        "confidence": "high",
        "concerns": ""
      }
    }
  ]
}

Rules:
- schedule rows are compact 3-element arrays: [experience_years, "education_lane", salary_amount]
  e.g. [0,"BA",55000] — NOT objects. This compact format is REQUIRED to fit all rows in the output.
- experience_years: integer (start at 0 or 1 depending on the document — use whatever the table shows).
  If the table uses LETTER steps (A, B, C, ...) or ROMAN NUMERALS (I, II, III, ...) instead of numbers, convert them to sequential integers starting at 0. For example: Step A=0, Step B=1, Step C=2, ... Step Y=24. If there are "New Hire Placement" year-ranges in a side column (e.g. "0 Years", "1-3 Years", "4-6 Years"), those describe INITIAL PLACEMENT only — they do NOT mean the row should be skipped. Every lettered/numbered step row must be extracted as a sequential integer.
- education_lane: normalize to the canonical name where unambiguous. Supported canonical names: BA, BA+12, BA+15, BA+18, BA+24, BA+27, BA+30, BA+36, BA+45, BA+60, BA+90, MA, MA+15, MA+18, MA+24, MA+30, MA+45, MA+60, MA+90, PhD, EdD, DOC, EdS. Text aliases must be normalized: "Bachelors"/"Bachelor's"/"Bachelor of Arts" → "BA"; "Masters"/"Master's"/"Master of Education" → "MA"; "Doctorate"/"Doctor" → "DOC"; "Ph.D."/"Ph.D" → "PhD"; "Ed.D."/"Ed.D" → "EdD"; "Ed.S."/"Ed.S" → "EdS". Credit-hour lanes must use the canonical format "BA+N" or "MA+N" (e.g. "BA + 18 semester hours" → "BA+18", "Masters + 30 credits" → "MA+30", "Master's Degree w/ 60 Graduate Credits" → "MA+60", "Master's Degree w/ 75 Graduate Credits" → "MA+75", "Master's Degree w/ 90 Graduate Credits" → "MA+90"). For credit-hour lanes not in the supported set (e.g. "BA+75", "MA+75"), use the exact numeric label from the document in the same format — do not guess a mapping.
  IMPORTANT: If columns are labeled "Lane 1", "Lane 2", etc. with degree descriptions below, use the DEGREE DESCRIPTION to determine the lane name, not the lane number. "Lane 1 / Bachelor's Degree" → "BA", "Lane 3 / Master's Degree" → "MA".
- salary_amount: integer dollars only, no decimals or symbols
- CRITICAL: Extract EVERY row and EVERY column that actually appears in the table — do NOT stop early. If the table has 30 steps, return all 30. If it has a DOC/Doctorate/PhD column, that column MUST be included.
- CRITICAL: Do NOT hallucinate or extrapolate rows beyond what the table shows. If the table ends at step 24, do NOT create steps 25, 26, etc. Only extract data that is explicitly printed in the document.
- Shaded, greyed-out, or blocked cells in the table are INTENTIONALLY EMPTY — skip those cells (do not output a row for them). But DO extract all cells that have actual salary values, even if surrounding cells are empty.
- Combined lane headers like "MA+75 SH/DOC" or "BA+36/MA" should be split into the PRIMARY lane only (use the first/most specific one). Do not combine two lanes into one column name.
- CRITICAL: The rightmost columns (Doctorate/DOC/PhD/EdD) are often missed — always include them.
- Extract ALL rows from ALL lanes and ALL steps shown in each year's schedule
- SALARY FLOOR RULE: If the document mentions a "salary floor", "minimum salary", or "base guarantee" as a note or footnote (not as a numbered row in the grid), do NOT add it as a step-0 row. Record it in extraction_flags.concerns instead (e.g. "Salary floor: $62,500"). Only add step 0 if the table itself has an explicit row labelled "0" or "Year 0".
- salary_table_pages: list of 1-based PDF page numbers where the salary grid appears. If it spans two pages, return both (e.g. [4, 5]). Use [] only if you cannot determine the page numbers.
- employee_classification: "Certified/Licensed Classroom Teacher" for the standard teacher schedule, or the exact group name if it is another employee category.
- document_status: "Adopted" / "Approved" / "Ratified" / "Proposed" / "Unknown"
- effective_date: YYYY-MM-DD when this schedule took effect, or empty string
- board_approval_date: YYYY-MM-DD when the board approved it, or empty string
- confidence: "high" / "medium" / "low"
- concerns: one-sentence note about anything uncertain, or empty string
- CRITICAL: Return ONLY the JSON object above. No markdown fences, no commentary, no keys outside the structure shown.
- CRITICAL: Output COMPACT/MINIFIED JSON — no spaces after colons or commas, no indentation, no newlines between fields. Every byte saved means more rows fit within the output limit.
"""

_SALARY_GEMINI_DOC_PROMPT = """This salary schedule PDF has a Doctorate/DOC/PhD/EdD column that was missed in a previous extraction.

Find the rightmost education lane column in the salary table (it may be labelled DOC, Doctorate, Ph.D., EdD, or similar).

Return ONLY this compact JSON — no markdown, no explanation:
{"lane_name":"DOC","rows":[[0,71052],[1,72073],[2,73837]]}

Rules:
- lane_name: exact column header from the document (e.g. "DOC", "Doctorate", "PhD")
- rows: compact 2-element arrays [experience_years, salary_amount]
- salary_amount: integer dollars only
- Include ALL experience year rows shown in the column
- CRITICAL: Return ONLY the JSON object. No markdown fences, no extra keys.
- CRITICAL: Output COMPACT/MINIFIED JSON — no spaces after colons or commas.
"""

_DOC_LANE_MARKERS = {"doc", "phd", "edd", "doctorate", "dr."}

# Keys allowed in the Gemini response.
_GEMINI_TOP_KEYS = {"district_name", "years"}
_GEMINI_YEAR_KEYS = {"school_year", "schedule", "extraction_flags"}
_GEMINI_SCHEDULE_KEYS = {"experience_years", "education_lane", "salary_amount"}
_GEMINI_FLAGS_KEYS = {
    "salary_table_pages", "employee_classification", "document_status",
    "effective_date", "board_approval_date", "confidence", "concerns",
}

_CBA_RULES_GEMINI_PROMPT = """You are a JSON-only Labor Auditor specializing in K-12 Collective Bargaining Agreements.

CRITICAL RULES:
1. Extract ONLY values explicitly stated in the document.
2. If a value is not found, return null — never guess or infer.
3. For every non-null value, provide a "c" field — a SHORT citation: article/section + page number. FORMAT: "Art. X.Y, p. N" or "§X.Y (p. N)". Count page numbers from the PDF viewer. DO NOT quote the full sentence. Max 70 characters.
4. Do not calculate, estimate, or assume any values.
5. Return valid JSON only. No markdown, no commentary, no keys outside the schema below.
6. Output COMPACT/MINIFIED JSON — no spaces after colons or commas, no indentation.
7. Multi-year CBAs: if the agreement covers multiple years (e.g. 2023-24, 2024-25, 2025-26), extract values for the MOST RECENT year only. Note the year in extraction_confidence.concerns if ambiguous.

Return ONLY this JSON structure:
{"meta":{"district":"string","effective_years":"string","document_title":"string","bargaining_unit":"string"},"rules":{"max_entry_experience":{"v":null,"c":null},"hard_to_fill_max_experience":{"v":null,"roles":[],"c":null},"new_hire_placement":{"max_experience_credited":null,"out_of_field_credit_pct":null,"notes":"","c":null},"bilingual_stipend":{"v":null,"c":null},"masters_stipend":{"v":null,"c":null},"doctorate_stipend":{"v":null,"c":null},"hard_to_fill_stipend":{"v":null,"roles":[],"c":null},"longevity_bonuses":[],"other_direct_stipends":[],"hiring_bonus":{"v":null,"c":null},"further_incentives_notes":""},"extraction_confidence":{"overall":"high","fields_not_found":[],"concerns":null}}

Field definitions:
- max_entry_experience.v: integer — maximum years of prior teaching experience credited at hire for GENERAL roles (null if not stated OR if credit is granted "at the district's discretion" with no stated cap — discretionary/unlimited credit = null, not a large number)
- hard_to_fill_max_experience.v: integer — higher max years of experience CREDITED at hire for hard-to-fill/shortage roles (e.g. 17 for SpEd, Math, Science when the general max is 12); roles: JSON array of qualifying subjects/titles e.g. ["SpEd","Math","Science"]; null if the district does not offer elevated credit for specific roles. IMPORTANT: this field is strictly about years of experience credited — do NOT use it for placement flexibility rules (e.g. "may be placed above step 8 for hard-to-fill positions") — those go in new_hire_placement.notes instead.
- new_hire_placement: rules governing where new hires are placed on the salary schedule:
  - max_experience_credited: integer — same as max_entry_experience for general roles (repeat here for clarity)
  - out_of_field_credit_pct: number — if out-of-field experience is credited at a reduced rate, the percentage credited (e.g. 50 means 50% credit). null if not stated or if all experience is credited equally.
  - notes: free-text summary of any other placement rules (e.g. "new hires may negotiate placement above step 5 with approval", "military service counts as teaching experience", "experience from accredited private schools accepted", "outside experience credited at district's discretion — no stated maximum")
  - c: citation from the CBA
- bilingual_stipend.v: dollar amount for bilingual/EL/dual-language endorsement stipend (recurring annual)
- masters_stipend.v: flat dollar add-on for holding a Master's degree, paid on top of base salary regardless of lane placement (null if MA is only reflected as a salary grid lane column with no separate add-on)
- doctorate_stipend.v: flat dollar add-on for holding a Doctorate (PhD, EdD, or equivalent), paid on top of base salary regardless of lane placement. Look for footnotes on the salary schedule as well as in the CBA body — these are frequently listed as footnotes like "Doctorate: +$X,XXX". null if not stated or if doctoral pay is only reflected as a salary grid lane column with no separate add-on.
- hard_to_fill_stipend.v: dollar amount for hard-to-fill/shortage subject stipend; roles: JSON array of qualifying subjects/titles e.g. ["SpEd","Math","Science"] — MUST be an array, never a string
- longevity_bonuses: array of {"years_threshold":int,"amount":number,"type":"flat|percent","recurring":boolean,"c":"citation"}; years_threshold is YEARS OF SERVICE (not step number); recurring true = paid every year after threshold, false = one-time bonus. ALSO capture "maximum salary bonus" or "top-of-schedule bonus" — a bonus paid to teachers who have reached the maximum step or maximum lane — as a longevity entry with years_threshold set to the minimum years required (if stated) or 0 if paid to all max-step teachers. IMPORTANT: longevity_bonuses are ONLY for payments made to ACTIVELY EMPLOYED teachers. Do NOT include retirement payouts, resignation stipends, separation bonuses, or any payment that is contingent on the teacher LEAVING the district — those go in other_direct_stipends instead (with one_time:true and a descriptive name like "Retirement Separation Stipend").
- other_direct_stipends: catch-all for any other stipend or one-time payment that directly increases a classroom teacher's compensation — INCLUDING role-specific sign-on/recruitment bonuses, contract-year one-time payments (e.g. "1.2% one-time salary payment", "lump sum of $500"), AND retirement/resignation/separation payouts (e.g. a stipend paid to teachers who leave after 20+ years of service). Each: {"name":"string","v":number,"is_pct":boolean,"one_time":boolean,"c":"string"}. Set one_time true for non-recurring payments, false for recurring annual stipends. is_pct true if expressed as a percentage of base salary. For separation payouts, use a descriptive name like "Retirement Separation Stipend (pre-2007 hires, 20+ yrs)" and set one_time:true.
- hiring_bonus.v: one-time signing/recruitment bonus paid to ALL incoming teachers regardless of subject or credential (null if it only applies to specific positions — those go in other_direct_stipends instead)
- further_incentives_notes: free-text description of any school-type or location-based incentives — e.g. Title I school bonuses, high-needs school supplements, hard-to-staff building stipends, turnaround school pay. Include dollar amounts if stated. Empty string if none found.
- extraction_confidence.fields_not_found: list of field names where the document did not contain the information
- extraction_confidence.concerns: any ambiguity, contradictions, multi-year values used, or footnotes that affect interpretation

SCOPE: Extract ONLY compensation for licensed classroom teachers (K-12 instructional staff). Do NOT extract stipends or bonuses specific to: Special Services Providers (SSPs), school psychologists, counselors, social workers, physical therapists, occupational therapists, speech-language pathologists, nurses, or other non-teaching licensed staff — even if they are in the same bargaining unit.
INCLUDE in other_direct_stipends: credential-based additions, role-specific recruitment/sign-on bonuses, and contract-year one-time salary payments that apply to classroom teachers.
EXCLUDE from all fields: coaching, athletic director, club advisor, department chair, extracurricular supplements, per-diem payments, vehicle/transportation certifications (e.g. MFSAB driver, CDL, bus certification), one-time NBCT certification reimbursements or test-fee payments (not ongoing stipends), SSP/support staff national certification stipends, and any pay for duties outside classroom instruction.
SCAN THE ENTIRE DOCUMENT including appendices, side letters, and memoranda of understanding — stipends and bonuses are often buried in appendices far from the main salary article.
"""


# ---------------------------------------------------------------------------
# Pure functions
# ---------------------------------------------------------------------------

def _pdf_table_hint(pdf_bytes: bytes) -> str:
    """Use pdfplumber to detect the salary table dimensions and return a hint string.

    Handles multi-page tables by merging consecutive pages that appear to be
    continuations of the same table (same column count, no re-appearing header).

    Returns a short string like:
      'HINT: The salary table has 30 rows (steps 1–30) with 13 education-lane columns: BA, BA20, …'

    Returns empty string if pdfplumber isn't available or extraction fails.
    """
    try:
        import io
        import pdfplumber  # type: ignore

        def _is_numeric(val) -> bool:
            try:
                int(str(val or "").strip().replace(",", ""))
                return True
            except (ValueError, TypeError):
                return False

        def _col_count(table) -> int:
            return len(table[0]) if table else 0

        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            # Collect all tables from all pages with their page index
            page_tables: list[tuple[int, list]] = []
            for page_idx, page in enumerate(pdf.pages):
                for tbl in (page.extract_tables() or []):
                    if tbl and len(tbl) >= 3:
                        page_tables.append((page_idx, tbl))

            if not page_tables:
                return ""

            # Find the "anchor" table — the one with the most numeric data cells
            def _numeric_density(tbl) -> float:
                flat = [c for row in tbl[1:] for c in row]
                if not flat:
                    return 0.0
                return sum(1 for c in flat if _is_numeric(c)) / len(flat)

            anchor_idx, anchor_tbl = max(page_tables, key=lambda pt: _numeric_density(pt[1]))
            anchor_cols = _col_count(anchor_tbl)
            headers = [str(h or "").strip() for h in anchor_tbl[0]]

            # Merge continuation pages: same column count, first row looks like
            # data (not a repeated header), and appears on the next page.
            merged_data_rows = list(anchor_tbl[1:])
            seen_page_idxs = {anchor_idx}

            for page_idx, tbl in sorted(page_tables, key=lambda pt: pt[0]):
                if page_idx in seen_page_idxs:
                    continue
                if _col_count(tbl) != anchor_cols:
                    continue
                # Skip if the first data row looks like a repeated header
                first_data = tbl[1] if len(tbl) > 1 else tbl[0]
                if not any(_is_numeric(c) for c in first_data):
                    continue
                # Only merge if adjacent page or immediately after anchor
                if abs(page_idx - anchor_idx) <= 2:
                    merged_data_rows.extend(tbl[1:])
                    seen_page_idxs.add(page_idx)

            # Extract step numbers from the first column
            steps = []
            for row in merged_data_rows:
                try:
                    steps.append(int(str(row[0] or "").strip().replace(",", "")))
                except (ValueError, TypeError):
                    pass

            if not steps:
                return ""

            step_min, step_max = min(steps), max(steps)
            lane_headers = [h for h in headers[1:] if h]
            n_pages = len(seen_page_idxs)
            page_note = f" (spanning {n_pages} PDF pages)" if n_pages > 1 else ""

            hint = (
                f"HINT: pdfplumber detected the salary table has {len(merged_data_rows)} rows "
                f"(steps {step_min}–{step_max}) with {len(lane_headers)} education-lane columns: "
                f"{', '.join(lane_headers[:16])}{'…' if len(lane_headers) > 16 else ''}{page_note}. "
                f"Extract ALL {len(merged_data_rows)} rows across ALL {len(lane_headers)} lanes — "
                f"do NOT stop before step {step_max}."
            )
            return hint
    except Exception:
        return ""


def _sanitize_year_entry(entry: dict) -> dict:
    cleaned = {k: v for k, v in entry.items() if k in _GEMINI_YEAR_KEYS}
    if "schedule" in cleaned and isinstance(cleaned["schedule"], list):
        sanitized = []
        for row in cleaned["schedule"]:
            if isinstance(row, list) and len(row) >= 3:
                sanitized.append(row)  # compact [y, lane, salary] array — pass through
            elif isinstance(row, dict):
                sanitized.append({k: v for k, v in row.items() if k in _GEMINI_SCHEDULE_KEYS})
        cleaned["schedule"] = sanitized
    if "extraction_flags" in cleaned and isinstance(cleaned["extraction_flags"], dict):
        cleaned["extraction_flags"] = {k: v for k, v in cleaned["extraction_flags"].items() if k in _GEMINI_FLAGS_KEYS}
    return cleaned


def _sanitize_gemini_response(raw: dict) -> dict:
    """Strip any keys Gemini added outside the expected schema.

    Handles both new multi-year format {years: [...]} and legacy {school_year: ...}.
    """
    # Legacy single-year format — wrap so the rest of the code only deals with years[]
    if "years" not in raw and "school_year" in raw:
        raw = {"district_name": raw.get("district_name", ""), "years": [raw]}

    cleaned = {k: v for k, v in raw.items() if k in _GEMINI_TOP_KEYS}

    if "years" in cleaned and isinstance(cleaned["years"], list):
        years_list = [_sanitize_year_entry(e) for e in cleaned["years"] if isinstance(e, dict)]
        # Dedup by school_year: if duplicates, merge schedules and keep first entry's metadata
        seen: dict[str, dict] = {}
        for year_entry in years_list:
            sy = year_entry.get("school_year", "")
            if sy in seen:
                # Merge schedules if both exist
                if "schedule" in year_entry and "schedule" in seen[sy]:
                    # Concat and deduplicate schedule rows (by [exp, lane])
                    existing_rows = seen[sy]["schedule"]
                    new_rows = year_entry["schedule"]
                    row_keys = {(r[0], r[1]): r for r in existing_rows}
                    for row in new_rows:
                        if (row[0], row[1]) not in row_keys:
                            existing_rows.append(row)
            else:
                seen[sy] = year_entry
        cleaned["years"] = list(seen.values())

    extra = set(raw.keys()) - _GEMINI_TOP_KEYS
    if extra:
        logger.warning("Gemini response contained unexpected keys (stripped): %s", extra)

    return cleaned


def _close_truncated_json(text: str) -> "str | None":
    """Try to close a truncated JSON string (e.g. Gemini hit its output token limit).

    Tracks bracket/brace depth and open strings, then appends the minimum
    closing characters needed to produce syntactically complete JSON.
    Returns the closed string, or None if the text already appears complete.
    """
    stack: list = []
    in_string = False
    escaped = False
    for ch in text:
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_string:
            escaped = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]" and stack:
            stack.pop()
    if not stack:
        return None  # already structurally complete
    body = text.rstrip()
    if in_string:
        body += '"'
        body = body.rstrip()
    if body.endswith(","):
        body = body[:-1].rstrip()
    return body + "".join(reversed(stack))


def _parse_gemini_json(text: str, sidecar_path: "Path | None" = None,
                       _truncated_out: "list | None" = None) -> dict:
    """Parse Gemini JSON output, recovering from common malformations.

    Cleanup steps applied before json.loads():
      1. Strip markdown fences (```json … ```)
      2. Remove trailing commas before ] or }
    If json.loads() still fails, retry up to 20 times by escaping the
    unescaped quote at the exact error position (json.JSONDecodeError.pos).
    On final failure: write a .raw.txt sidecar (if sidecar_path given) and
    raise ValueError with line/col context so we can see what Gemini returned.
    """
    import re as _re
    original = text
    text = text.strip()

    # 1. Strip markdown fences
    text = _re.sub(r"^```(?:json)?\s*\n?", "", text, flags=_re.IGNORECASE)
    text = _re.sub(r"\n?```\s*$", "", text)
    text = text.strip()

    # 2. Remove trailing commas before ] or }
    text = _re.sub(r",(\s*[}\]])", r"\1", text)

    # 3. Try to parse; on JSONDecodeError near an unescaped quote, escape it and retry.
    # Strategy: if the error is at a `"`, escape it directly. Otherwise, scan backwards
    # through any whitespace to find the nearest unescaped `"` — JSON parsers skip
    # whitespace before reporting "Expecting ',' delimiter", so the rogue quote may be
    # 1-N chars before exc.pos.
    attempt = text
    first_exc: "json.JSONDecodeError | None" = None
    for _ in range(21):  # 1 initial attempt + up to 20 quote-escape retries
        try:
            return json.loads(attempt)
        except json.JSONDecodeError as exc:
            if first_exc is None:
                first_exc = exc
            pos = exc.pos
            if pos < len(attempt) and attempt[pos] == '"' and (pos == 0 or attempt[pos - 1] != "\\"):
                # Error landed directly on the rogue quote
                attempt = attempt[:pos] + '\\"' + attempt[pos + 1:]
            else:
                # Scan backwards past whitespace for the nearest unescaped quote
                lb = pos - 1
                while lb > 0 and attempt[lb] in " \t\r\n":
                    lb -= 1
                if attempt[lb] == '"' and (lb == 0 or attempt[lb - 1] != "\\"):
                    attempt = attempt[:lb] + '\\"' + attempt[lb + 1:]
                else:
                    break  # no fixable quote found; stop retrying

    # ── Fix bracket mismatches (Gemini sometimes closes arrays with } instead of ]) ─
    # Handles: [1, "BA", 59000}, [2, ...] → [1, "BA", 59000], [2, ...]
    # Two cases: (a) } followed by , or [ (inside array); (b) }] (Gemini ended early)
    if "}" in attempt:
        import re as _regex
        fixed = attempt
        # Case (a): } followed by , or [ (mistaken brace in array context)
        fixed = _regex.sub(r"}\s*([,\[])", r"]\1", fixed)
        # Case (b): Remove trailing } before ] (}])
        fixed = _regex.sub(r"}\s*(\])", r"\1", fixed)
        if fixed != attempt:
            try:
                return json.loads(fixed)
            except json.JSONDecodeError:
                attempt = fixed  # keep the attempt even if it doesn't parse yet

    # ── Extra data / stray brackets after valid JSON (Gemini appended text) ─
    # raw_decode stops at the first complete JSON value and ignores trailing
    # garbage — handles both "extra data" and "Expecting ',' delimiter" when
    # Gemini appends extra }} or other tokens after the closing brace.
    if first_exc:
        try:
            result, _ = json.JSONDecoder().raw_decode(attempt)
            logger.warning("[Gemini] Trailing data after JSON ignored — extracted first valid object")
            return result
        except json.JSONDecodeError:
            pass

    # ── Last resort: close truncated JSON (Gemini hit output token limit) ─────
    closed = _close_truncated_json(attempt)
    if closed:
        try:
            result = json.loads(closed)
            logger.warning("[Gemini] Repaired truncated JSON response — some trailing data may be missing")
            if _truncated_out is not None:
                _truncated_out.append(True)
            return result
        except json.JSONDecodeError:
            # closed is still invalid (e.g. truncated after ':' → "salary_amount":})
            # Strip backward to the last ',' to drop the incomplete trailing entry
            for i in range(len(attempt) - 1, max(0, len(attempt) - 500), -1):
                if attempt[i] == ",":
                    reclosed = _close_truncated_json(attempt[:i])
                    if reclosed:
                        try:
                            result = json.loads(reclosed)
                            logger.warning("[Gemini] Repaired truncated JSON (stripped incomplete trailing entry)")
                            if _truncated_out is not None:
                                _truncated_out.append(True)
                            return result
                        except json.JSONDecodeError:
                            continue
            pass

    # ── All recovery attempts failed ─────────────────────────────────────────
    if sidecar_path is not None:
        try:
            Path(sidecar_path).write_text(original, encoding="utf-8", errors="replace")
            logger.error("[Gemini] Raw response saved to: %s", sidecar_path)
        except Exception as _se:
            logger.warning("[Gemini] Could not save raw response to %s: %s", sidecar_path, _se)

    exc = first_exc  # type: ignore[assignment]
    lines = text.splitlines()
    ctx: list[str] = []
    if exc.lineno and 1 <= exc.lineno <= len(lines):
        lo, hi = max(0, exc.lineno - 3), min(len(lines), exc.lineno + 2)
        for i in range(lo, hi):
            marker = ">>>" if i == exc.lineno - 1 else "   "
            ctx.append(f"  {marker} {i + 1}: {lines[i]}")
    # ── Last ditch: try to extract first year from malformed years array ─
    if '"years"' in attempt or "'years'" in attempt:
        try:
            # Find the first complete year object by looking for first { and matching }
            years_match = _re.search(r'"years"\s*:\s*\[', attempt, flags=_re.IGNORECASE)
            if years_match:
                start = years_match.end()
                depth = 0
                for i in range(start, len(attempt)):
                    if attempt[i] == '{':
                        depth += 1
                    elif attempt[i] == '}':
                        depth -= 1
                        if depth == 0:
                            # Found end of first year object, try to parse just that
                            first_year = attempt[start:i+1]
                            parsed_year = json.loads(first_year)
                            logger.warning("[Gemini] Extracted first valid year object from malformed response")
                            if _truncated_out is not None:
                                _truncated_out.append(True)
                            return {"years": [parsed_year]}
        except Exception:
            pass

    # ── Provide helpful error message ──
    hint = ""
    if "Expecting ',' delimiter" in str(exc.msg):
        hint = "\n\nNote: This error often occurs if the PDF has duplicate school years or malformed salary data. Try re-uploading the PDF or check that the PDF isn't corrupted."
    raise ValueError(
        f"Gemini JSON parse error at line {exc.lineno}, col {exc.colno}: {exc.msg}\n"
        + ("\n".join(ctx) + "\n" if ctx else "")
        + f"--- raw (first 400 chars) ---\n{original[:400]}"
        + hint
    ) from exc


def _run_salary_gemini(pdf_bytes: bytes, filename: str, sidecar_path: "Path | None" = None, progress_cb=None) -> dict:
    """Upload PDF bytes to Gemini, extract salary data, return raw parsed dict.

    Runs synchronously — call via run_in_threadpool from async context.
    """
    import tempfile
    import time

    try:
        from google import genai
        from google.genai import types
    except ImportError:
        raise HTTPException(status_code=503, detail="google-genai package not installed on server.")

    api_key = os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        raise HTTPException(status_code=503, detail="GOOGLE_API_KEY not configured.")

    client = genai.Client(api_key=api_key)

    # Write to temp file (Gemini SDK requires a file path)
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
        tmp.write(pdf_bytes)
        tmp_path = Path(tmp.name)

    try:
        uploaded = client.files.upload(
            file=str(tmp_path),
            config=types.UploadFileConfig(
                mime_type="application/pdf",
                display_name=filename,
            ),
        )

        def _state_name(f) -> str:
            """Return state as string regardless of whether it's an enum or str."""
            s = f.state
            return s.name if hasattr(s, "name") else str(s)

        max_wait = 120
        start = time.time()
        while _state_name(uploaded) == "PROCESSING":
            if time.time() - start > max_wait:
                raise RuntimeError("Gemini file processing timed out.")
            time.sleep(3)
            uploaded = client.files.get(name=uploaded.name)

        state = _state_name(uploaded)
        if state != "ACTIVE":
            raise RuntimeError(f"Gemini processing failed: {state}")

        if progress_cb:
            progress_cb("📊 Extracting salary grid…")

        def _call_gemini(prompt: str, max_tokens: int = 32768) -> str:
            """Call Gemini with retry on rate limits and transient errors. Returns response text."""
            from web.services import gemini_budget
            if not gemini_budget.allow():
                raise RuntimeError("Gemini monthly spend cap reached — extraction blocked")
            last_exc = None
            for attempt_num in range(4):
                if attempt_num > 0:
                    wait = 15 * (2 ** (attempt_num - 1))
                    err_type = "rate-limited" if "429" in str(last_exc) else "error"
                    logger.warning("[Gemini] %s — retrying in %ds (attempt %d/4)", err_type, wait, attempt_num + 1)
                    time.sleep(wait)
                try:
                    resp = client.models.generate_content(
                        model="gemini-2.5-flash",
                        contents=[uploaded, prompt],
                        config=types.GenerateContentConfig(
                            response_mime_type="application/json",
                            max_output_tokens=max_tokens,
                            # Disable thinking tokens — extraction tasks don't benefit
                            # from reasoning and thinking eats into the output budget.
                            thinking_config=types.ThinkingConfig(thinking_budget=0),
                        ),
                    )
                    gemini_budget.record(resp, model="gemini-2.5-flash")
                    return resp.text
                except Exception as exc:
                    last_exc = exc
                    # Retry on rate limits, resource exhaustion, and transient server errors
                    if any(s in str(exc) for s in ["429", "500", "RESOURCE_EXHAUSTED", "INTERNAL"]):
                        continue
                    raise
            err_msg = f"Gemini still rate-limited after 4 attempts: {last_exc}" if "429" in str(last_exc) else f"Gemini failed after 4 attempts: {last_exc}"
            raise RuntimeError(err_msg)

        # Pre-extract table dimensions with pdfplumber to anchor the prompt
        table_hint = _pdf_table_hint(pdf_bytes)
        if table_hint:
            logger.info("[Gemini] pdfplumber hint: %s", table_hint)

        main_prompt = _SALARY_GEMINI_PROMPT
        if table_hint:
            main_prompt = main_prompt.rstrip() + f"\n\n{table_hint}\n"

        try:
            # ── Main extraction pass ──────────────────────────────────────────
            _truncated = []  # set to [True] by _parse_gemini_json on truncation recovery
            result = _sanitize_gemini_response(
                _parse_gemini_json(_call_gemini(main_prompt), sidecar_path, _truncated_out=_truncated)
            )
            _was_truncated = bool(_truncated)

            if progress_cb:
                progress_cb("🔎 Checking for missing columns…")

            # ── Second pass: catch missing DOC/Doctorate column ───────────────
            for year_entry in (result.get("years") or []):
                schedule = year_entry.get("schedule") or []
                extracted_lanes = set()
                for row in schedule:
                    lane = row[1] if isinstance(row, list) else row.get("education_lane", "")
                    extracted_lanes.add(str(lane).lower())

                has_doc = any(
                    any(m in lane for m in _DOC_LANE_MARKERS)
                    for lane in extracted_lanes
                )
                if not has_doc:
                    logger.info("[Gemini] DOC column missing — running follow-up extraction pass")
                    try:
                        time.sleep(2)
                        doc_text = _call_gemini(_SALARY_GEMINI_DOC_PROMPT, max_tokens=4096)
                        doc_data = json.loads(doc_text)
                        lane_name = str(doc_data.get("lane_name") or "DOC").strip()
                        doc_rows = doc_data.get("rows") or []
                        if doc_rows:
                            for r in doc_rows:
                                if isinstance(r, list) and len(r) >= 2:
                                    salary = int(r[1])
                                    if salary < SALARY_MIN or salary > SALARY_MAX:
                                        logger.warning("[Gemini] DOC row rejected: salary %d outside bounds", salary)
                                        continue
                                    schedule.append([int(r[0]), lane_name, salary])
                            year_entry["schedule"] = schedule
                            logger.info("[Gemini] Added %d DOC rows (%s)", len(doc_rows), lane_name)
                    except Exception as exc:
                        logger.warning("[Gemini] DOC follow-up failed: %s", exc)

            if progress_cb:
                progress_cb("✅ Verifying row completeness…")

            # ── Third pass: catch missing bottom rows ─────────────────────────
            # If pdfplumber detected more steps than Gemini extracted, request the gap.
            if table_hint:
                import re as _re

                def _parse_gap_response(text: str) -> list:
                    """Parse the compact gap-row JSON, handling markdown fences and
                    multiple possible key names / full nested format."""
                    cleaned = text.strip()
                    for fence in ("```json", "```JSON", "```"):
                        if cleaned.startswith(fence):
                            cleaned = cleaned[len(fence):].lstrip()
                    if cleaned.endswith("```"):
                        cleaned = cleaned[:-3].rstrip()
                    data = json.loads(cleaned)
                    # Compact format: {"rows": [[step, lane, salary], ...]}
                    rows = data.get("rows") or data.get("schedule") or []
                    # Full nested format: {"years": [{"schedule": [...]}]}
                    if not rows and data.get("years"):
                        for ye in (data["years"] or []):
                            rows.extend(ye.get("schedule") or [])
                    return rows

                m = _re.search(r"steps (\d+)[–\-](\d+)", table_hint)
                if m:
                    expected_max = int(m.group(2))
                    for year_entry in (result.get("years") or []):
                        schedule = year_entry.get("schedule") or []
                        if not schedule:
                            continue

                        def _sched_max(sched):
                            def _step(r):
                                v = r[0] if isinstance(r, list) else r.get("experience_years", 0)
                                try:
                                    return int(v)
                                except (TypeError, ValueError):
                                    return 0
                            return max((_step(r) for r in sched), default=0)

                        extracted_max = _sched_max(schedule)
                        if extracted_max >= expected_max:
                            continue

                        # Collect context so the prompt is precise
                        extracted_steps = sorted(set(
                            (r[0] if isinstance(r, list) else r.get("experience_years", 0))
                            for r in schedule
                        ))
                        lane_names = sorted(set(
                            (str(r[1]) if isinstance(r, list) else str(r.get("education_lane", "")))
                            for r in schedule
                        ))

                        # If truncation recovery was used, back off by 1 —
                        # the last extracted row may be incomplete/wrong
                        missing_from = max(1, extracted_max - (1 if _was_truncated else 0))
                        logger.info(
                            "[Gemini] Missing rows detected: extracted up to step %d, expected %d — requesting steps %d–%d",
                            extracted_max, expected_max, missing_from, expected_max,
                        )

                        for gap_attempt in range(2):   # try up to twice
                            gap_prompt = (
                                f"This salary schedule PDF has already been partially extracted.\n"
                                f"Steps already captured: {extracted_steps}.\n"
                                f"Education lane names already identified: {lane_names}.\n\n"
                                f"The salary table CONTINUES past step {extracted_max} — it goes all the way to step {expected_max}.\n"
                                f"Extract ONLY the rows for steps {missing_from} through {expected_max}.\n"
                                f"Use EXACTLY these lane names (match spelling and capitalisation): {lane_names}\n\n"
                                f"Return ONLY this compact JSON — no markdown fences, no explanation:\n"
                                f'{{\"rows\":[[{missing_from},\"{lane_names[0] if lane_names else "BA"}\",62000]]}}\n\n'
                                f"Rules:\n"
                                f"- rows: compact 3-element arrays [experience_step, \"lane_name\", salary_amount]\n"
                                f"- Include ALL lanes for EVERY step from {missing_from} to {expected_max}\n"
                                f"- salary_amount: integer dollars, no commas\n"
                                f"- CRITICAL: Return ONLY the JSON object."
                            )
                            try:
                                time.sleep(2)
                                gap_text = _call_gemini(gap_prompt, max_tokens=8192)
                                gap_rows = _parse_gap_response(gap_text)
                                if gap_rows:
                                    added = 0
                                    for r in gap_rows:
                                        # Bounds-check salary before appending
                                        if isinstance(r, list) and len(r) >= 3:
                                            sal = int(r[2]) if len(r) > 2 else 0
                                            if sal < SALARY_MIN or sal > SALARY_MAX:
                                                logger.warning("[Gemini] Gap row rejected: salary %d outside bounds", sal)
                                                continue
                                            schedule.append(r)
                                            added += 1
                                        elif isinstance(r, dict) and "experience_years" in r:
                                            sal = int(r.get("salary_amount", 0))
                                            if sal < SALARY_MIN or sal > SALARY_MAX:
                                                logger.warning("[Gemini] Gap row rejected: salary %d outside bounds", sal)
                                                continue
                                            schedule.append(r)
                                            added += 1
                                    year_entry["schedule"] = schedule
                                    logger.info("[Gemini] Gap pass %d: added %d rows (steps %d–%d)",
                                                gap_attempt + 1, added, missing_from, expected_max)
                                    # Check if we still have a gap
                                    new_max = _sched_max(schedule)
                                    if new_max >= expected_max:
                                        break  # done
                                    # Still short — update missing_from and retry
                                    missing_from = max(1, new_max)
                                    logger.info("[Gemini] Still missing steps after gap pass %d (max=%d); retrying…",
                                                gap_attempt + 1, new_max)
                                else:
                                    logger.warning("[Gemini] Gap pass %d returned no rows", gap_attempt + 1)
                                    break
                            except Exception as exc:
                                logger.warning("[Gemini] Gap row pass %d failed: %s", gap_attempt + 1, exc)
                                break

            return result
        finally:
            try:
                client.files.delete(name=uploaded.name)
            except Exception:
                pass
    finally:
        tmp_path.unlink(missing_ok=True)


def _annotate_salary_rows(rows: list, overrides: dict = None) -> list:
    """Attach a per-row validation object to every row in the grid.

    Returns a new list of dicts with a 'validation' key added to each row:
      {"status": "ok"|"error"|"warning"|"verified", "type": str|None, "msg": str|None}

    Priority order: verified > monotonic error > range error/warning > ok
    """
    if overrides is None:
        overrides = {}

    # Pre-build per-lane sorted step list for monotonicity lookups
    by_lane: dict = {}
    for r in rows:
        by_lane.setdefault(r["education_lane"], []).append(
            (r["experience_years"], r["salary_amount"])
        )
    for lane in by_lane:
        by_lane[lane].sort()

    # (lane, exp) → (prev_exp, prev_salary)
    prev_map: dict = {}
    for lane, steps in by_lane.items():
        for i in range(1, len(steps)):
            exp, _ = steps[i]
            prev_exp, prev_sal = steps[i - 1]
            prev_map[(lane, exp)] = (prev_exp, prev_sal)

    annotated = []
    for r in rows:
        lane = r["education_lane"]
        step = r["experience_years"]
        amt = r["salary_amount"]
        key = f"{lane}_{step}"

        if key in overrides:
            note = overrides[key].get("note", "") or ""
            validation = {
                "status": "verified",
                "type": "override",
                "msg": f"Manually verified.{(' ' + note) if note else ''}",
            }
        elif (lane, step) in prev_map:
            prev_exp, prev_sal = prev_map[(lane, step)]
            if amt < prev_sal:
                validation = {
                    "status": "error",
                    "type": "monotonic",
                    "msg": f"Step {step} (${amt:,}) < Step {prev_exp} (${prev_sal:,}) — salary decreased",
                }
            else:
                ceiling = SALARY_MAX
                floor = SALARY_MIN
                if amt > ceiling:
                    validation = {
                        "status": "error",
                        "type": "range",
                        "msg": f"${amt:,} exceeds ceiling ${ceiling:,} for {lane} step {step}",
                    }
                elif amt < floor:
                    validation = {
                        "status": "error",
                        "type": "range",
                        "msg": f"${amt:,} below floor ${floor:,} for {lane} step {step}",
                    }
                else:
                    validation = {"status": "ok", "type": None, "msg": None}
        else:
            ceiling = SALARY_MAX
            floor = SALARY_MIN
            if amt > ceiling:
                validation = {
                    "status": "error",
                    "type": "range",
                    "msg": f"${amt:,} exceeds ceiling ${ceiling:,} for {lane} step {step}",
                }
            elif amt < floor:
                validation = {
                    "status": "error",
                    "type": "range",
                    "msg": f"${amt:,} below floor ${floor:,} for {lane} step {step}",
                }
            else:
                validation = {"status": "ok", "type": None, "msg": None}

        annotated.append({**r, "validation": validation})

    return annotated


def _audit_salary_rows(rows: list, region: str = "", overrides: dict = None) -> dict:
    """Auditor — returns {status, issues, warnings, stats}.

    *issues*   → hard blocks (import disabled until resolved)
    *warnings* → soft flags (import allowed, human should review)
    *overrides*→ dict of {lane_step: {verified, note}} that silence specific flags.
                 E.g. {"PhD_35": {"verified": True, "note": "Confirmed pg.12"}}
    """
    if overrides is None:
        overrides = {}

    if not rows:
        return {"status": "NEEDS_REVIEW", "issues": ["No rows extracted"], "warnings": [], "stats": {}}

    salaries = [r["salary_amount"] for r in rows]
    lanes = sorted(set(r["education_lane"] for r in rows), key=_lane_sort_key)
    experiences = sorted(set(r["experience_years"] for r in rows))
    issues = []
    warnings = []

    # Hard check: values outside context-aware bounds
    for r in rows:
        override_key = f"{r['education_lane']}_{r['experience_years']}"
        if override_key in overrides:
            continue  # Manually verified — skip
        ceiling = SALARY_MAX
        floor = SALARY_MIN
        amt = r["salary_amount"]
        if amt < floor or amt > ceiling:
            issues.append({
                "key": override_key,
                "lane": r["education_lane"],
                "step": r["experience_years"],
                "message": (
                    f"Out of bounds: {r['education_lane']} step {r['experience_years']} "
                    f"= ${amt:,} (expected ${floor:,}–${ceiling:,})"
                ),
            })

    # Hard check: monotonicity — each step must be >= previous step in same lane
    by_lane: dict = {}
    for r in rows:
        by_lane.setdefault(r["education_lane"], []).append((r["experience_years"], r["salary_amount"]))

    for lane, steps in by_lane.items():
        sorted_steps = sorted(steps)

        # Detect salary-floor pattern: step 0 is higher than steps 1–3, but
        # steps 1–N are themselves monotonically increasing. This is a real
        # district policy (e.g. Adams 12 $60,320 floor) — not an extraction error.
        # Suppress non-monotonic flags that are solely caused by the floor step.
        floor_step_val = None
        if len(sorted_steps) >= 3:
            s0_exp, s0_sal = sorted_steps[0]
            s1_exp, s1_sal = sorted_steps[1]
            s2_exp, s2_sal = sorted_steps[2]
            rest_monotonic = all(
                sorted_steps[i][1] <= sorted_steps[i + 1][1]
                for i in range(1, len(sorted_steps) - 1)
            )
            if s0_sal > s1_sal and s1_sal <= s2_sal and rest_monotonic:
                floor_step_val = s0_exp  # mark this step as a salary-floor anchor

        for a, b in zip(sorted_steps, sorted_steps[1:]):
            override_key = f"{lane}_{b[0]}"
            if override_key in overrides:
                continue
            if b[1] < a[1]:
                # Suppress if the only reason is the salary-floor step
                if floor_step_val is not None and a[0] == floor_step_val:
                    continue
                issues.append({
                    "key": override_key,
                    "lane": lane,
                    "step": b[0],
                    "message": (
                        f"Non-monotonic: {lane} step {b[0]} (${b[1]:,}) < step {a[0]} (${a[1]:,})"
                    ),
                })

    # Hard check: completeness (schedule-level — no per-cell key)
    expected = len(lanes) * len(experiences)
    completeness = len(rows) / expected if expected else 1.0
    if completeness < 0.80:
        issues.append({
            "key": None,
            "lane": None,
            "step": None,
            "message": f"Only {completeness:.0%} complete ({len(rows)}/{expected} expected cells)",
        })

    # Soft check: anchor range for Year-0 BA salary by region
    _ANCHOR_RANGES = {
        "Denver Metro":    (40_000, 65_000),
        "Chicago Suburbs": (44_000, 75_000),
        "Boston Metro":    (48_000, 78_000),
    }
    anchor_range = _ANCHOR_RANGES.get(region)
    if anchor_range:
        ba_step0 = next(
            (r["salary_amount"] for r in rows
             if r["education_lane"].upper() in ("BA", "BACHELOR'S", "BA/BS")
             and r["experience_years"] == 0),
            None,
        )
        if ba_step0 is not None:
            lo, hi = anchor_range
            if not (lo <= ba_step0 <= hi):
                warnings.append(
                    f"BA step 0 (${ba_step0:,}) outside expected {region} range "
                    f"(${lo:,}–${hi:,}). Verify against PDF."
                )

    # Also return flat message strings for backward compatibility
    issue_messages = [i["message"] for i in issues]

    return {
        "status": "NEEDS_REVIEW" if issues else "OK",
        "issues": issue_messages,
        "issue_objects": issues,
        "warnings": warnings,
        "stats": {
            "total_rows": len(rows),
            "lanes": lanes,
            "max_experience": max(experiences) if experiences else 0,
            "min_salary": min(salaries),
            "max_salary": max(salaries),
            "completeness_pct": round(completeness * 100, 1),
        },
    }


def _normalize_cba_result(data: dict) -> dict:
    """Coerce Gemini CBA output to correct types so downstream code never silently fails."""
    rules = data.get("rules") or {}

    def _to_num(v):
        """Coerce string numbers like '$5,000' or '5000' to float."""
        if v is None:
            return None
        if isinstance(v, (int, float)):
            return v
        try:
            return float(str(v).replace("$", "").replace(",", "").strip())
        except (ValueError, TypeError):
            return None

    # Scalar stipend fields
    for field in ("bilingual_stipend", "masters_stipend", "doctorate_stipend", "hiring_bonus"):
        r = rules.get(field)
        if isinstance(r, dict):
            r["v"] = _to_num(r.get("v"))
        elif r is not None:
            rules[field] = {"v": _to_num(r), "c": None}

    # hard_to_fill_max_experience normalization
    htfme = rules.get("hard_to_fill_max_experience")
    if isinstance(htfme, dict):
        if htfme.get("v") is not None:
            try:
                htfme["v"] = int(htfme["v"])
            except (ValueError, TypeError):
                htfme["v"] = None
        roles = htfme.get("roles")
        if isinstance(roles, str):
            htfme["roles"] = [r.strip() for r in roles.split(",") if r.strip()]
        elif roles is None:
            htfme["roles"] = []
    elif htfme is not None:
        rules["hard_to_fill_max_experience"] = {"v": None, "roles": [], "c": None}

    # new_hire_placement numeric fields
    nhp = rules.get("new_hire_placement")
    if isinstance(nhp, dict):
        if nhp.get("max_experience_credited") is not None:
            try:
                nhp["max_experience_credited"] = int(nhp["max_experience_credited"])
            except (ValueError, TypeError):
                nhp["max_experience_credited"] = None
        if nhp.get("out_of_field_credit_pct") is not None:
            nhp["out_of_field_credit_pct"] = _to_num(nhp.get("out_of_field_credit_pct"))

    # hard_to_fill roles must be an array
    htf = rules.get("hard_to_fill_stipend")
    if isinstance(htf, dict):
        htf["v"] = _to_num(htf.get("v"))
        roles = htf.get("roles")
        if isinstance(roles, str):
            htf["roles"] = [r.strip() for r in roles.split(",") if r.strip()]
        elif roles is None:
            htf["roles"] = []

    # longevity_bonuses — ensure array of proper dicts
    lon = rules.get("longevity_bonuses")
    if not isinstance(lon, list):
        rules["longevity_bonuses"] = []
    else:
        clean = []
        for b in lon:
            if not isinstance(b, dict):
                continue
            yrs = b.get("years_threshold") or b.get("step")
            amt = _to_num(b.get("amount"))
            if yrs is None or amt is None:
                continue
            try:
                yrs = int(yrs)
            except (ValueError, TypeError):
                continue
            clean.append({
                "years_threshold": yrs,
                "amount": amt,
                "type": b.get("type", "flat") if b.get("type") in ("flat", "percent") else "flat",
                "recurring": b.get("recurring", True) if isinstance(b.get("recurring"), bool) else True,
                "c": b.get("c"),
            })
        rules["longevity_bonuses"] = clean

    # other_direct_stipends — ensure array of proper dicts
    ods = rules.get("other_direct_stipends")
    if not isinstance(ods, list):
        rules["other_direct_stipends"] = []
    else:
        clean = []
        for s in ods:
            if not isinstance(s, dict):
                continue
            v = _to_num(s.get("v"))
            if not s.get("name") or v is None:
                continue
            clean.append({
                "name": str(s["name"]),
                "v": v,
                "is_pct": bool(s.get("is_pct", False)),
                "one_time": bool(s.get("one_time", False)),
                "c": s.get("c"),
            })
        rules["other_direct_stipends"] = clean

    data["rules"] = rules
    return data


def _build_rule_citations(raw_rules: dict) -> dict:
    """Flatten CBA Gemini rule citations into {field_name: citation_string} dict.

    These map to the inline [Art. X.Y, p. N] citations already embedded in
    formatted_notes — stored separately so the frontend can look them up by key.
    """
    citations: dict = {}
    for field in (
        "max_entry_experience", "bilingual_stipend", "masters_stipend",
        "doctorate_stipend", "hard_to_fill_stipend", "hard_to_fill_max_experience",
        "hiring_bonus",
    ):
        r = raw_rules.get(field) or {}
        if isinstance(r, dict) and r.get("c"):
            citations[field] = r["c"]
    nhp = raw_rules.get("new_hire_placement") or {}
    if nhp.get("c"):
        citations["new_hire_placement"] = nhp["c"]
    for bonus in (raw_rules.get("longevity_bonuses") or []):
        if bonus.get("c") and bonus.get("years_threshold") is not None:
            citations[f"longevity_{bonus['years_threshold']}"] = bonus["c"]
    for s in (raw_rules.get("other_direct_stipends") or []):
        if s.get("c") and s.get("name"):
            citations[s["name"]] = s["c"]
    return citations


def _run_cba_gemini(pdf_bytes: bytes, filename: str) -> dict:
    """Upload CBA PDF to Gemini, extract rules with citations. Synchronous."""
    import tempfile
    import time

    try:
        from google import genai
        from google.genai import types
    except ImportError:
        raise HTTPException(status_code=503, detail="google-genai package not installed.")

    api_key = os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        raise HTTPException(status_code=503, detail="GOOGLE_API_KEY not configured.")

    client = genai.Client(api_key=api_key)

    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
        tmp.write(pdf_bytes)
        tmp_path = Path(tmp.name)

    try:
        uploaded = client.files.upload(
            file=str(tmp_path),
            config=types.UploadFileConfig(mime_type="application/pdf", display_name=filename),
        )

        def _state(f):
            s = f.state
            return s.name if hasattr(s, "name") else str(s)

        start = time.time()
        while _state(uploaded) == "PROCESSING":
            if time.time() - start > 120:
                raise RuntimeError("Gemini file processing timed out.")
            time.sleep(3)
            uploaded = client.files.get(name=uploaded.name)

        if _state(uploaded) != "ACTIVE":
            raise RuntimeError(f"Gemini processing failed: {_state(uploaded)}")

        from web.services import gemini_budget
        if not gemini_budget.allow():
            raise RuntimeError("Gemini monthly spend cap reached — CBA extraction blocked")
        last_exc = None
        for attempt in range(4):
            if attempt > 0:
                wait = 15 * (2 ** (attempt - 1))
                time.sleep(wait)
            try:
                resp = client.models.generate_content(
                    model="gemini-2.5-flash",
                    contents=[uploaded, _CBA_RULES_GEMINI_PROMPT],
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        max_output_tokens=16384,
                        thinking_config=types.ThinkingConfig(thinking_budget=1024),
                    ),
                )
                gemini_budget.record(resp, model="gemini-2.5-flash")
                # Reject truncated CBA extractions — silently closing a
                # half-parsed JSON can drop stipend tiers or longevity steps
                # without the admin noticing. Better to fail loudly and retry.
                _truncated: list = []
                parsed = _parse_gemini_json(resp.text, _truncated_out=_truncated)
                if _truncated:
                    raise RuntimeError(
                        "Gemini CBA extraction truncated — increase max_output_tokens "
                        "or re-extract a smaller PDF section."
                    )
                return _normalize_cba_result(parsed)
            except Exception as exc:
                last_exc = exc
                # Retry on rate limits, resource exhaustion, and transient server errors
                if any(s in str(exc) for s in ["429", "500", "RESOURCE_EXHAUSTED", "INTERNAL"]):
                    continue
                raise
        raise RuntimeError(f"Gemini rate-limited after 4 attempts: {last_exc}")
    finally:
        try:
            client.files.delete(name=uploaded.name)
        except Exception:
            pass
        tmp_path.unlink(missing_ok=True)


def _format_cba_notes(data: dict) -> str:
    """Turn Gemini CBA extraction into a compact human-readable notes block."""
    rules = data.get("rules") or {}
    lines = []

    def _c(c):
        return f" [{c}]" if c else ""

    r = rules.get("max_entry_experience") or {}
    if r.get("v") is not None:
        lines.append(f"• Max entry: {r['v']} yrs{_c(r.get('c'))}")

    r = rules.get("hard_to_fill_max_experience") or {}
    if r.get("v") is not None:
        roles_str = f" ({', '.join(r['roles'])})" if r.get("roles") else ""
        lines.append(f"• HTF max entry{roles_str}: {r['v']} yrs{_c(r.get('c'))}")

    nhp = rules.get("new_hire_placement") or {}
    if nhp.get("out_of_field_credit_pct") is not None:
        lines.append(f"• Out-of-field credit: {nhp['out_of_field_credit_pct']}%{_c(nhp.get('c'))}")
    if nhp.get("notes"):
        lines.append(f"• Placement: {nhp['notes']}{_c(nhp.get('c'))}")

    r = rules.get("bilingual_stipend") or {}
    if r.get("v") is not None:
        lines.append(f"• Bilingual/EL: +${int(r['v']):,}/yr{_c(r.get('c'))}")

    r = rules.get("masters_stipend") or {}
    if r.get("v") is not None:
        lines.append(f"• MA add-on: +${int(r['v']):,}/yr{_c(r.get('c'))}")

    r = rules.get("doctorate_stipend") or {}
    if r.get("v") is not None:
        lines.append(f"• Doctorate add-on: +${int(r['v']):,}/yr{_c(r.get('c'))}")

    r = rules.get("hard_to_fill_stipend") or {}
    if r.get("v") is not None:
        roles_str = f" ({', '.join(r['roles'])})" if r.get("roles") else ""
        lines.append(f"• HTF stipend{roles_str}: +${int(r['v']):,}/yr{_c(r.get('c'))}")

    r = rules.get("hiring_bonus") or {}
    if r.get("v") is not None:
        lines.append(f"• Signing bonus: ${int(r['v']):,}{_c(r.get('c'))}")

    for bonus in (rules.get("longevity_bonuses") or []):
        try:
            recur = "" if bonus.get("recurring") else " (one-time)"
            typ = f"{bonus['amount']}%" if bonus.get("type") == "percent" else f"${int(bonus['amount']):,}"
            lines.append(f"• Longevity @{bonus['years_threshold']} yrs: +{typ}/yr{recur}{_c(bonus.get('c'))}")
        except (KeyError, TypeError, ValueError):
            pass

    for s in (rules.get("other_direct_stipends") or []):
        try:
            val = f"{s['v']}% of base" if s.get("is_pct") else f"${int(s['v']):,}"
            tag = "" if s.get("one_time") else "/yr"
            lines.append(f"• {s['name']}: +{val}{tag}{_c(s.get('c'))}")
        except (KeyError, TypeError, ValueError):
            pass

    fi = rules.get("further_incentives_notes") or ""
    if fi.strip():
        lines.append(f"• Location incentives: {fi.strip()}")

    conf = data.get("extraction_confidence") or {}
    if conf.get("concerns"):
        lines.append(f"\nNote: {conf['concerns']}")

    return "\n".join(lines)
