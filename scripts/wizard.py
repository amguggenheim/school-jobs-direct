#!/usr/bin/env python3
"""
OneBoard Salary Wizard — audit salary schedules and export JSON files for review.

Two input paths:
  CSV (existing data)  →  python scripts/wizard.py --all
  PDF (new district)   →  python scripts/wizard.py --pdf data/district.pdf

Full workflow:
  1. python scripts/wizard.py --list
  2. python scripts/wizard.py --all              # audit existing CSVs
     python scripts/wizard.py --pdf FILE.pdf     # extract new district from PDF
  3. Review files in data/salaries/*/salary_final.json
  4. python scripts/wizard.py --import           # import OK files to DB
     python scripts/wizard.py --import-force     # import everything

Requires GOOGLE_API_KEY env var for --pdf mode.
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ── Path setup ───────────────────────────────────────────────────────────────
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("salary_wizard")

DATA_DIR = _PROJECT_ROOT / "data"
OUTPUT_DIR = DATA_DIR / "salaries"

# ── Audit thresholds ─────────────────────────────────────────────────────────
SALARY_MIN = 35_000        # flag salaries below this
SALARY_MAX = 160_000       # flag salaries above this
MAX_STEP_GAP_PCT = 0.20    # flag >20% jump between consecutive steps in a lane
MIN_COMPLETENESS = 0.80    # flag if <80% of expected grid cells are present


# ─────────────────────────────────────────────────────────────────────────────
# Data loading
# ─────────────────────────────────────────────────────────────────────────────

def _load_schedule_csv(path: Path) -> list[dict[str, Any]]:
    """Return rows from a salary schedule CSV as a list of dicts."""
    rows: list[dict[str, Any]] = []
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            try:
                rows.append({
                    "district_name": row["district_name"].strip(),
                    "school_year": row["school_year"].strip(),
                    "experience_years": int(row["experience_years"]),
                    "education_lane": row["education_lane"].strip(),
                    "salary_amount": int(row["salary_amount"]),
                })
            except (KeyError, ValueError) as exc:
                logger.warning("Skipping malformed row in %s: %s — %s", path.name, row, exc)
    return rows


def _parse_int(val: str | None) -> int | None:
    if not val or not str(val).strip():
        return None
    try:
        return int(str(val).strip().replace(",", ""))
    except ValueError:
        return None


def _load_all_rules() -> dict[str, dict[str, Any]]:
    """Load all *_salary_rules.csv and salary_rules.csv files.

    Returns a dict keyed by district_name.
    """
    rules: dict[str, dict[str, Any]] = {}
    # Collect all rules files (generic + per-region)
    rule_files: list[Path] = []
    if (DATA_DIR / "salary_rules.csv").exists():
        rule_files.append(DATA_DIR / "salary_rules.csv")
    rule_files.extend(p for p in DATA_DIR.glob("*_salary_rules.csv"))

    for path in rule_files:
        with open(path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                name = row.get("district_name", "").strip()
                if not name:
                    continue
                stipends: dict[str, Any] = {}
                nbct = _parse_int(row.get("nbct_stipend"))
                if nbct:
                    stipends["nbct"] = nbct
                rules[name] = {
                    "school_year": row.get("school_year", "").strip(),
                    "max_entry_experience": _parse_int(row.get("max_entry_experience")),
                    "stipends": stipends,
                    "notes": row.get("notes", "").strip(),
                }
    return rules


def _discover_districts() -> dict[str, Path]:
    """Find all *_salary_schedule.csv files; return {district_name: path}."""
    result: dict[str, Path] = {}
    for path in sorted(DATA_DIR.glob("*_salary_schedule.csv")):
        try:
            rows = _load_schedule_csv(path)
            if rows:
                name = rows[0]["district_name"]
                if name in result:
                    logger.warning("Duplicate district '%s' in %s (already from %s) — skipping",
                                   name, path.name, result[name].name)
                else:
                    result[name] = path
        except Exception as exc:
            logger.warning("Could not read %s: %s", path.name, exc)
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Auditor
# ─────────────────────────────────────────────────────────────────────────────

def audit_district(
    rows: list[dict[str, Any]],
    rules: dict[str, Any] | None,
    extraction_flags: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run pure-Python audit checks on a district's salary schedule.

    Returns an audit dict with keys: status, issues, stats.
    """
    issues: list[str] = []

    # ── 0. Extraction quality flags (from Gemini) ──────────────────────
    if extraction_flags:
        doc_status = extraction_flags.get("document_status", "")
        if doc_status in ("Proposed", "Draft", "Tentative", "Pending Ratification"):
            issues.append(
                f"Document status is '{doc_status}' — this schedule may not be finalized; "
                "verify against the adopted CBA before relying on these figures"
            )

        if extraction_flags.get("multiple_tables_detected"):
            others = extraction_flags.get("other_tables_seen") or []
            others_str = ", ".join(f'"{t}"' for t in others[:3]) if others else "unknown"
            issues.append(
                f"PDF contains multiple salary tables ({others_str}); "
                "confirm the correct table was extracted — check the 'table_used' field"
            )

        confidence = extraction_flags.get("confidence", "high")
        if confidence == "low":
            concerns = extraction_flags.get("concerns", "")
            detail = f": {concerns}" if concerns else ""
            issues.append(
                f"Gemini extraction confidence is LOW{detail} — "
                "manually cross-check every value against the source PDF"
            )
        elif confidence == "medium":
            concerns = extraction_flags.get("concerns", "")
            if concerns:
                issues.append(f"Extraction note: {concerns}")

        footnotes = extraction_flags.get("footnote_adjustments") or []
        if footnotes:
            sample = "; ".join(footnotes[:2])
            if len(footnotes) > 2:
                sample += f"... (+{len(footnotes) - 2} more)"
            issues.append(
                f"{len(footnotes)} conditional footnote adjustment(s) not reflected in the grid: {sample}"
            )

    if not rows:
        return {
            "status": "NEEDS_REVIEW",
            "issues": issues + ["No salary data found"],
            "stats": {},
        }

    # Collect metadata
    lanes = sorted(set(r["education_lane"] for r in rows))
    experiences = sorted(set(r["experience_years"] for r in rows))
    salaries = [r["salary_amount"] for r in rows]
    min_sal = min(salaries)
    max_sal = max(salaries)

    # ── 1. Salary range check ──────────────────────────────────────────────
    out_of_range = [
        r for r in rows
        if r["salary_amount"] < SALARY_MIN or r["salary_amount"] > SALARY_MAX
    ]
    if out_of_range:
        examples = ", ".join(
            f"{r['education_lane']} step {r['experience_years']} = ${r['salary_amount']:,}"
            for r in out_of_range[:3]
        )
        if len(out_of_range) > 3:
            examples += f"... (+{len(out_of_range) - 3} more)"
        issues.append(
            f"{len(out_of_range)} salary value(s) outside expected range "
            f"(${SALARY_MIN:,}–${SALARY_MAX:,}): {examples}"
        )

    # ── 2. Completeness check ──────────────────────────────────────────────
    expected_cells = len(lanes) * len(experiences)
    actual_cells = len(rows)
    completeness = actual_cells / expected_cells if expected_cells > 0 else 1.0
    if completeness < MIN_COMPLETENESS:
        issues.append(
            f"Schedule is {completeness:.0%} complete "
            f"({actual_cells} of {expected_cells} expected cells) — "
            "some lane/step combinations may be missing"
        )

    # ── 3. Within-lane monotonicity & gap checks ───────────────────────────
    by_lane: dict[str, list[tuple[int, int]]] = {}
    for r in rows:
        by_lane.setdefault(r["education_lane"], []).append(
            (r["experience_years"], r["salary_amount"])
        )

    decreases: list[str] = []
    large_gaps: list[str] = []

    for lane, steps in by_lane.items():
        steps_sorted = sorted(steps)  # sort by experience
        for i in range(1, len(steps_sorted)):
            prev_exp, prev_sal = steps_sorted[i - 1]
            curr_exp, curr_sal = steps_sorted[i]
            if curr_sal < prev_sal:
                decreases.append(
                    f"{lane} step {curr_exp} (${curr_sal:,} < ${prev_sal:,})"
                )
            if prev_sal > 0:
                pct_change = (curr_sal - prev_sal) / prev_sal
                if pct_change > MAX_STEP_GAP_PCT:
                    large_gaps.append(
                        f"{lane} step {prev_exp}→{curr_exp}: +{pct_change:.0%}"
                    )

    if decreases:
        examples = ", ".join(decreases[:5])
        if len(decreases) > 5:
            examples += f"... (+{len(decreases) - 5} more)"
        issues.append(
            f"Salary decreases with experience in {len(decreases)} cell(s): {examples}"
        )
    if large_gaps:
        examples = ", ".join(large_gaps[:5])
        if len(large_gaps) > 5:
            examples += f"... (+{len(large_gaps) - 5} more)"
        issues.append(
            f"Unusually large salary jump (>{MAX_STEP_GAP_PCT:.0%}) "
            f"in {len(large_gaps)} step(s): {examples}"
        )

    # ── 4. Cross-lane ordering at entry level ──────────────────────────────
    if "BA" in lanes and "MA" in lanes and experiences:
        entry_exp = experiences[0]
        ba_entry = next(
            (r["salary_amount"] for r in rows
             if r["education_lane"] == "BA" and r["experience_years"] == entry_exp),
            None,
        )
        ma_entry = next(
            (r["salary_amount"] for r in rows
             if r["education_lane"] == "MA" and r["experience_years"] == entry_exp),
            None,
        )
        if ba_entry and ma_entry and ma_entry < ba_entry:
            issues.append(
                f"MA entry salary (${ma_entry:,}) is less than "
                f"BA entry salary (${ba_entry:,}) — check lane definitions"
            )

    return {
        "status": "NEEDS_REVIEW" if issues else "OK",
        "issues": issues,
        "stats": {
            "total_rows": len(rows),
            "lanes": lanes,
            "max_experience": max(experiences) if experiences else 0,
            "min_salary": min_sal,
            "max_salary": max_sal,
            "completeness_pct": round(completeness * 100, 1),
        },
    }


# ─────────────────────────────────────────────────────────────────────────────
# Output
# ─────────────────────────────────────────────────────────────────────────────

def _district_slug(name: str) -> str:
    """Convert a district name to a filesystem-safe slug."""
    slug = name.lower()
    for ch in " .,/()[]":
        slug = slug.replace(ch, "_")
    while "__" in slug:
        slug = slug.replace("__", "_")
    return slug.strip("_")


def export_district(
    district_name: str,
    source_path: Path,
    rows: list[dict[str, Any]],
    rules: dict[str, Any] | None,
    audit: dict[str, Any],
    extraction_flags: dict[str, Any] | None = None,
) -> Path:
    """Write salary_final.json to data/salaries/{slug}/ and return the path."""
    slug = _district_slug(district_name)
    out_dir = OUTPUT_DIR / slug
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "salary_final.json"

    school_year = rows[0]["school_year"] if rows else ""

    payload: dict[str, Any] = {
        "district_name": district_name,
        "school_year": school_year,
        "source_file": str(source_path.relative_to(_PROJECT_ROOT)),
        "rules": rules or {},
        "extraction_flags": extraction_flags or {},
        "schedule": rows,
        "audit": audit,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "imported": False,
    }

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)

    return out_path


# ─────────────────────────────────────────────────────────────────────────────
# DB Import helpers
# ─────────────────────────────────────────────────────────────────────────────

def import_to_db(json_path: Path, db) -> tuple[int, int]:
    """Import a salary_final.json file to the database.

    Returns (schedule_rows_upserted, rules_upserted).
    """
    with open(json_path, encoding="utf-8") as f:
        data = json.load(f)

    district_name = data["district_name"]
    school_year = data["school_year"]
    schedule = data["schedule"]
    rules = data.get("rules") or {}
    source_file = data.get("source_file", "")
    extraction_flags = data.get("extraction_flags") or {}

    # Upsert all schedule rows
    sched_count = 0
    for row in schedule:
        db.upsert_salary_schedule(
            district_name=row["district_name"],
            school_year=row["school_year"],
            experience_years=row["experience_years"],
            education_lane=row["education_lane"],
            salary_amount=row["salary_amount"],
        )
        sched_count += 1

    # Upsert rules if present
    rules_count = 0
    if rules:
        db.upsert_salary_rules(
            district_name=district_name,
            school_year=school_year,
            max_entry_experience=rules.get("max_entry_experience"),
            notes=rules.get("notes") or "",
            stipends=rules.get("stipends") or {},
            source_file=source_file,
            extraction_flags=extraction_flags,
        )
        rules_count = 1

    # Mark as imported
    data["imported"] = True
    data["imported_at"] = datetime.now(timezone.utc).isoformat()
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    return sched_count, rules_count


def _get_db():
    """Create and return a PostgresDB instance, or exit with an error."""
    database_url = os.environ.get("DATABASE_URL", "")
    if not database_url:
        print("ERROR: DATABASE_URL environment variable not set.")
        sys.exit(1)
    from storage.postgres_db import PostgresDB
    return PostgresDB(database_url)


# ─────────────────────────────────────────────────────────────────────────────
# Gemini PDF extraction
# ─────────────────────────────────────────────────────────────────────────────

_GEMINI_PROMPT = """Extract the complete teacher salary schedule from this PDF.

Return a JSON object with EXACTLY this structure — no extra keys, no markdown:
{
  "district_name": "Full official district name as shown in the document",
  "school_year": "e.g. 2025-2026",
  "schedule": [
    {
      "experience_years": 0,
      "education_lane": "BA",
      "salary_amount": 55000
    }
  ],
  "rules": {
    "max_entry_experience": 10,
    "stipends": {
      "nbct": 2000,
      "phd": 1500,
      "bilingual": 1200
    },
    "notes": "Key placement rules (one sentence)"
  },
  "extraction_flags": {
    "document_status": "Adopted",
    "table_used": "Licensed/Certified Teacher Salary Schedule",
    "multiple_tables_detected": false,
    "other_tables_seen": [],
    "footnote_adjustments": [],
    "confidence": "high",
    "concerns": ""
  }
}

Extraction rules:
- experience_years: integer. If the schedule starts at step 1, use 1 (not 0).
- education_lane: exact lane name from document (e.g. "BA", "BA+15", "BA+30", "MA", "MA+30", "PhD").
- salary_amount: integer dollars only — no decimals, no dollar signs, no commas.
- Extract ALL rows from ALL lanes and ALL experience/step levels shown in the document.
- max_entry_experience: integer max years of outside experience credited for new hires (null if not stated).
- stipends: object containing ALL stipends mentioned in the document as key/value pairs with integer dollar amounts. Use short lowercase keys such as "nbct", "phd", "bilingual", "longevity", "hard_to_fill", "doctorate", "national_board". Use {} if no stipends are mentioned.
- notes: one concise sentence summarising the most important placement rule, or empty string.
- If no rules section exists in the document, use {"max_entry_experience": null, "stipends": {}, "notes": ""}.

CRITICAL — extraction_flags rules:
- document_status: Set to "Adopted", "Approved", "Negotiated Agreement", or "Ratified" if the document header/title/footer explicitly uses one of those words. Set to "Proposed" if the document says "Proposed", "Draft", "Tentative", or "Pending Ratification". Set to "Unknown" if no status indicator is found.
- table_used: The exact header or title of the salary table you extracted from (e.g. "Licensed Teacher Schedule", "Certified Staff Salary Schedule"). Copy it verbatim.
- multiple_tables_detected: Set true if the PDF contains more than one salary grid — for example a "Grandfathered", "Reserve", "Retired", "Pre-2010", or "Substitute" schedule alongside the main one.
- other_tables_seen: If multiple_tables_detected is true, list the headers/titles of the OTHER tables you did NOT extract from. Use [] if only one table exists.
- footnote_adjustments: List every footnote, asterisk, or sidebar note that describes a dollar amount added to or subtracted from the schedule values — for example "All teachers hired before 2018 receive an additional $2,500 retention bonus" or "$3,000 COLA applied to all steps effective January 1". Use [] if none found. These are separate from stipends — stipends are universal; footnote_adjustments are conditional or one-time.
- confidence: "high" if the table was clearly structured and complete. "medium" if some rows were ambiguous, the table had merged cells, or footnotes were complex. "low" if the document was scanned poorly, the table structure was unclear, or you had to make significant assumptions.
- concerns: A single plain-English sentence describing anything that made you uncertain, or empty string if none.
"""


def _extract_with_gemini(pdf_path: Path) -> dict:
    """Upload PDF to Gemini Files API, extract salary schedule, delete file.

    Returns the raw dict from Gemini: {district_name, school_year, schedule, rules}.
    Raises RuntimeError on any failure.
    Requires GOOGLE_API_KEY env var and google-genai package.
    """
    try:
        from google import genai
        from google.genai.types import UploadFileConfig, GenerateContentConfig
    except ImportError:
        raise RuntimeError(
            "google-genai is not installed. Run: pip install google-genai"
        )

    api_key = os.getenv("GOOGLE_API_KEY")
    if not api_key:
        raise RuntimeError("GOOGLE_API_KEY environment variable not set.")

    client = genai.Client(api_key=api_key)

    # ── 1. Upload ─────────────────────────────────────────────────────────────
    logger.info("[Gemini] Uploading %s...", pdf_path.name)
    uploaded = client.files.upload(
        file=str(pdf_path),
        config=UploadFileConfig(
            mime_type="application/pdf",
            display_name=pdf_path.name,
        ),
    )

    def _state_name(f) -> str:
        s = f.state
        return s.name if hasattr(s, "name") else str(s)

    # ── 2. Poll until ACTIVE ──────────────────────────────────────────────────
    import time
    max_wait = 120
    start = time.time()
    while _state_name(uploaded) == "PROCESSING":
        if time.time() - start > max_wait:
            raise RuntimeError(f"File processing timed out after {max_wait}s")
        time.sleep(3)
        uploaded = client.files.get(name=uploaded.name)

    if _state_name(uploaded) != "ACTIVE":
        raise RuntimeError(f"File processing failed: state={_state_name(uploaded)}")

    logger.info("[Gemini] File active. Extracting salary grid...")

    # ── 3. Extract ────────────────────────────────────────────────────────────
    try:
        response = client.models.generate_content(
            model="gemini-2.0-flash",
            contents=[uploaded, _GEMINI_PROMPT],
            config=GenerateContentConfig(
                response_mime_type="application/json",
            ),
        )
        result = json.loads(response.text)
    finally:
        # ── 4. Always delete the uploaded file ────────────────────────────────
        try:
            client.files.delete(name=uploaded.name)
            logger.info("[Gemini] Deleted uploaded file %s.", uploaded.name)
        except Exception as exc:
            logger.warning("[Gemini] Could not delete file %s: %s", uploaded.name, exc)

    return result


def _gemini_result_to_rows(
    result: dict,
    district_name_override: str | None = None,
) -> tuple[str, str, list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """Parse a Gemini extraction result into (district_name, school_year, rows, rules, extraction_flags)."""
    district_name = district_name_override or result.get("district_name", "").strip()
    if not district_name:
        raise ValueError("Gemini did not return a district_name. Use --name to supply one.")

    school_year = result.get("school_year", "").strip()
    raw_schedule = result.get("schedule", [])
    raw_rules = result.get("rules", {})

    rows: list[dict[str, Any]] = []
    for item in raw_schedule:
        try:
            rows.append({
                "district_name": district_name,
                "school_year": school_year,
                "experience_years": int(item["experience_years"]),
                "education_lane": str(item["education_lane"]).strip(),
                "salary_amount": int(item["salary_amount"]),
            })
        except (KeyError, ValueError, TypeError) as exc:
            logger.warning("[Gemini] Skipping malformed schedule row %s: %s", item, exc)

    raw_stipends = raw_rules.get("stipends") or {}
    stipends = {k: _parse_int(str(v)) for k, v in raw_stipends.items() if _parse_int(str(v)) is not None}

    rules: dict[str, Any] = {
        "school_year": school_year,
        "max_entry_experience": _parse_int(str(raw_rules.get("max_entry_experience", "") or "")),
        "stipends": stipends,
        "notes": str(raw_rules.get("notes", "") or "").strip(),
    }

    # Normalise extraction_flags — guarantee expected keys exist
    raw_flags = result.get("extraction_flags") or {}
    extraction_flags: dict[str, Any] = {
        "document_status": str(raw_flags.get("document_status") or "Unknown").strip(),
        "table_used": str(raw_flags.get("table_used") or "").strip(),
        "multiple_tables_detected": bool(raw_flags.get("multiple_tables_detected", False)),
        "other_tables_seen": list(raw_flags.get("other_tables_seen") or []),
        "footnote_adjustments": list(raw_flags.get("footnote_adjustments") or []),
        "confidence": str(raw_flags.get("confidence") or "high").strip(),
        "concerns": str(raw_flags.get("concerns") or "").strip(),
    }

    return district_name, school_year, rows, rules, extraction_flags


# ─────────────────────────────────────────────────────────────────────────────
# CLI commands
# ─────────────────────────────────────────────────────────────────────────────

def cmd_pdf(pdf_path: Path, district_name_override: str | None = None) -> None:
    """Extract a salary schedule from a PDF using Gemini, audit it, and write JSON."""
    if not pdf_path.exists():
        print(f"ERROR: File not found: {pdf_path}")
        return

    print(f"Extracting salary schedule from: {pdf_path.name}")
    if district_name_override:
        print(f"District name override: {district_name_override}")

    try:
        result = _extract_with_gemini(pdf_path)
    except RuntimeError as exc:
        print(f"ERROR: {exc}")
        return

    try:
        district_name, school_year, rows, rules, extraction_flags = _gemini_result_to_rows(result, district_name_override)
    except ValueError as exc:
        print(f"ERROR: {exc}")
        print("Raw Gemini output:")
        print(json.dumps(result, indent=2))
        return

    if not rows:
        print("ERROR: Gemini returned 0 salary rows. Check the PDF and try again.")
        print("Raw Gemini output:")
        print(json.dumps(result, indent=2))
        return

    audit = audit_district(rows, rules, extraction_flags)
    out_path = export_district(district_name, pdf_path, rows, rules, audit, extraction_flags)

    icon = "✓" if audit["status"] == "OK" else "⚠"
    print(f"\n{icon}  {district_name} ({school_year})")
    print(f"   → {out_path.relative_to(_PROJECT_ROOT)}")

    stats = audit["stats"]
    print(
        f"   {stats.get('total_rows', 0)} rows | "
        f"{len(stats.get('lanes', []))} lanes | "
        f"exp 0–{stats.get('max_experience', '?')} | "
        f"${stats.get('min_salary', 0):,}–${stats.get('max_salary', 0):,} | "
        f"{stats.get('completeness_pct', 100):.0f}% complete"
    )

    if audit["issues"]:
        for issue in audit["issues"]:
            print(f"   ⚠ {issue}")

    # Print extraction quality summary
    conf = extraction_flags.get("confidence", "high")
    doc_status = extraction_flags.get("document_status", "Unknown")
    table_used = extraction_flags.get("table_used", "")
    conf_icon = "✓" if conf == "high" else ("~" if conf == "medium" else "✗")
    print(f"\n   Extraction: {conf_icon} confidence={conf} | status={doc_status}")
    if table_used:
        print(f"   Table: {table_used}")
    if extraction_flags.get("multiple_tables_detected"):
        others = extraction_flags.get("other_tables_seen") or []
        print(f"   ⚠ Multiple tables detected! Others: {', '.join(others) or 'unknown'}")

    print()
    if audit["status"] == "OK":
        print("Next step: python scripts/wizard.py --import")
    else:
        print("Review the JSON file, fix any issues, then:")
        print("  python scripts/wizard.py --import-force --district " + f'"{district_name}"')


def cmd_list() -> None:
    """List all districts with CSV data."""
    districts = _discover_districts()
    if not districts:
        print("No salary schedule CSV files found in data/")
        return
    rules = _load_all_rules()

    print(f"\n{'District':<52} {'Year':<12} {'Rules':<7} {'JSON'}")
    print("─" * 80)
    for name, path in districts.items():
        rows = _load_schedule_csv(path)
        year = rows[0]["school_year"] if rows else "?"
        has_rules = "✓" if name in rules else "–"
        # Check if JSON already exists
        slug = _district_slug(name)
        json_path = OUTPUT_DIR / slug / "salary_final.json"
        if json_path.exists():
            with open(json_path) as f:
                jdata = json.load(f)
            json_status = "imported" if jdata.get("imported") else jdata.get("audit", {}).get("status", "?")
        else:
            json_status = "–"
        print(f"{name:<52} {year:<12} {has_rules:<7} {json_status}")
    print(f"\n{len(districts)} district(s) found.\n")


def cmd_process(district_filter: str | None = None) -> None:
    """Audit all (or one) district and write salary_final.json."""
    districts = _discover_districts()
    rules_all = _load_all_rules()

    if district_filter:
        matches = {n: p for n, p in districts.items() if district_filter.lower() in n.lower()}
        if not matches:
            print(f"No district matching '{district_filter}'.")
            print("Use --list to see available districts.")
            return
        districts = matches

    ok_count = 0
    review_count = 0

    for name, path in districts.items():
        rows = _load_schedule_csv(path)
        rules = rules_all.get(name)
        audit = audit_district(rows, rules)
        out_path = export_district(name, path, rows, rules, audit)

        icon = "✓" if audit["status"] == "OK" else "⚠"
        print(f"{icon}  {name}")
        print(f"   → {out_path.relative_to(_PROJECT_ROOT)}")

        stats = audit["stats"]
        print(
            f"   {stats.get('total_rows', 0)} rows | "
            f"{len(stats.get('lanes', []))} lanes | "
            f"exp 0–{stats.get('max_experience', '?')} | "
            f"${stats.get('min_salary', 0):,}–${stats.get('max_salary', 0):,} | "
            f"{stats.get('completeness_pct', 100):.0f}% complete"
        )

        if audit["issues"]:
            for issue in audit["issues"]:
                print(f"   ⚠ {issue}")

        print()

        if audit["status"] == "OK":
            ok_count += 1
        else:
            review_count += 1

    print(f"Done. {ok_count} OK, {review_count} NEEDS REVIEW.")
    if review_count:
        print("Fix flagged issues (or use --import-force) before importing.")
    print(f"Output: {OUTPUT_DIR}/")
    print("Next step: python scripts/wizard.py --import")


def cmd_import(force: bool = False, district_filter: str | None = None) -> None:
    """Import salary_final.json files to the database."""
    db = _get_db()

    json_files = sorted(OUTPUT_DIR.glob("*/salary_final.json"))
    if district_filter:
        json_files = [p for p in json_files if district_filter.lower() in str(p.parent.name).lower()]

    if not json_files:
        print(f"No salary_final.json files found in {OUTPUT_DIR}/")
        print("Run first: python scripts/wizard.py --all")
        db.close()
        return

    total_sched = 0
    total_districts = 0
    skipped = 0

    for json_path in json_files:
        with open(json_path, encoding="utf-8") as f:
            data = json.load(f)

        name = data.get("district_name", json_path.parent.name)
        audit_status = data.get("audit", {}).get("status", "UNKNOWN")
        already_imported = data.get("imported", False)

        if already_imported and not force:
            print(f"  skip  {name} (already imported — use --import-force to re-import)")
            skipped += 1
            continue

        if audit_status == "NEEDS_REVIEW" and not force:
            print(f"  skip  {name} (NEEDS_REVIEW — fix issues first, or use --import-force)")
            skipped += 1
            continue

        try:
            sched_rows, _ = import_to_db(json_path, db)
            marker = "re-import" if already_imported else "imported"
            print(f"  ✓  {name}: {sched_rows} rows {marker}")
            total_sched += sched_rows
            total_districts += 1
        except Exception as exc:
            print(f"  ✗  {name}: FAILED — {exc}")

    print()
    print(f"Imported {total_sched} salary rows across {total_districts} district(s). {skipped} skipped.")
    db.close()


def cmd_status() -> None:
    """Show import status of all JSON output files."""
    json_files = sorted(OUTPUT_DIR.glob("*/salary_final.json"))
    if not json_files:
        print(f"No salary_final.json files found in {OUTPUT_DIR}/")
        return

    print(f"\n{'District':<52} {'Year':<12} {'Audit':<14} {'Status'}")
    print("─" * 90)
    for json_path in json_files:
        with open(json_path, encoding="utf-8") as f:
            data = json.load(f)
        name = data.get("district_name", "?")
        year = data.get("school_year", "?")
        audit_status = data.get("audit", {}).get("status", "?")
        imported = data.get("imported", False)
        status = "imported" if imported else "ready" if audit_status == "OK" else "needs review"
        print(f"{name:<52} {year:<12} {audit_status:<14} {status}")
    print()


# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="OneBoard Salary Wizard — extract, audit, and import teacher salary schedules",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Workflow:
  1. python scripts/wizard.py --list
  2. python scripts/wizard.py --all                       # audit existing CSVs
     python scripts/wizard.py --pdf data/district.pdf    # extract new district from PDF
  3. Review data/salaries/*/salary_final.json
  4. python scripts/wizard.py --import                    # import OK files to DB
     python scripts/wizard.py --import-force              # import everything

Requires GOOGLE_API_KEY for --pdf mode.

Examples:
  python scripts/wizard.py --pdf data/aurora_salary_2025-26.pdf
  python scripts/wizard.py --pdf data/mystery.pdf --name "Some School District"
  python scripts/wizard.py --district "Cherry Creek"
  python scripts/wizard.py --import-force --district "Denver Public Schools"
  python scripts/wizard.py --status
""",
    )
    parser.add_argument("--all", action="store_true", help="Process all districts with CSV data")
    parser.add_argument("--district", metavar="NAME", help="District name filter (partial match)")
    parser.add_argument("--list", action="store_true", help="List available districts")
    parser.add_argument("--status", action="store_true", help="Show import status of JSON files")
    parser.add_argument("--pdf", metavar="FILE", help="Extract salary schedule from a PDF via Gemini")
    parser.add_argument("--name", metavar="NAME", help="Override district name when using --pdf")
    parser.add_argument("--import", dest="do_import", action="store_true",
                        help="Import approved JSON files to DB (skips NEEDS_REVIEW)")
    parser.add_argument("--import-force", dest="do_import_force", action="store_true",
                        help="Import all JSON files to DB (including NEEDS_REVIEW)")

    args = parser.parse_args()

    if args.list:
        cmd_list()
    elif args.status:
        cmd_status()
    elif args.pdf:
        cmd_pdf(Path(args.pdf), district_name_override=args.name)
    elif args.do_import_force:
        cmd_import(force=True, district_filter=args.district)
    elif args.do_import:
        cmd_import(force=False, district_filter=args.district)
    elif args.all or args.district:
        cmd_process(args.district if args.district else None)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
