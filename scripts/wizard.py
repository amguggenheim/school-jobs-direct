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
import re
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
from web.routes.salary import current_school_year as _current_school_year
CURRENT_SCHOOL_YEAR = _current_school_year()

# ── Audit thresholds ─────────────────────────────────────────────────────────
SALARY_MIN = 35_000        # flag salaries below this
SALARY_MAX = 160_000       # flag salaries above this
MAX_STEP_GAP_PCT = 0.20    # flag >20% jump between consecutive steps in a lane
MIN_COMPLETENESS = 0.80    # flag if <80% of expected grid cells are present
SALARY_SCALE_HOURLY = 1_000    # median below this → probably hourly, not annual
SALARY_SCALE_MONTHLY = 10_000  # median below this → probably monthly, not annual
MIN_STEPS_WARN = 3         # fewer steps than this is suspicious
MAX_STEPS_WARN = 45        # more steps than this is suspicious
MIN_LANES_WARN = 2         # fewer lanes than this is suspicious
MAX_LANES_WARN = 12        # more lanes than this is suspicious
MAX_STEP_STRIDE = 3        # step gap within a lane larger than this suggests missing rows
STEP_INC_ANOMALY_MULT = 3  # flag increment > Nx the lane's median increment
ANCHOR_MISMATCH_THRESHOLD = 500  # flag anchor cell diff > $500

# Canonical lane ordering for cross-lane comparison (lowercase prefix match)
_LANE_ORDER = ["ba", "ba+15", "ba+30", "ba+45", "ma", "ma+15", "ma+30", "ma+45", "phd", "edd", "doctorate"]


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

    # Helper used across several checks below — must be defined before first use.
    def _lane_rank(name: str) -> int:
        nl = name.lower()
        for i, prefix in enumerate(_LANE_ORDER):
            if nl == prefix or nl.startswith(prefix + "+") or nl == prefix.replace("+", " "):
                return i
        return 999  # unknown lanes sort last

    # ── 0. Extraction quality flags (from Gemini) ──────────────────────
    if extraction_flags:
        # Employee classification — the single most dangerous wrong-table error
        classification = (extraction_flags.get("employee_classification") or "").strip()
        if not classification:
            issues.append(
                "employee_classification not returned by Gemini — cannot confirm this is "
                "a certified/licensed classroom teacher schedule; verify manually"
            )
        else:
            cl_lower = classification.lower()
            teacher_terms = ("certified", "licensed", "classroom teacher", "instructional staff")
            if not any(t in cl_lower for t in teacher_terms):
                issues.append(
                    f"Gemini classified this schedule as '{classification}' — "
                    "expected certified/licensed classroom teachers; "
                    "verify you extracted the correct table and not classified staff or admin"
                )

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

        # Board approval date vs school year cross-check
        board_date = (extraction_flags.get("board_approval_date") or "").strip()
        sch_yr = ((rules or {}).get("school_year") or "").strip() if rules else ""
        if board_date and sch_yr and len(board_date) >= 4:
            try:
                approval_yr = int(board_date[:4])
                parts = sch_yr.replace("-", " ").split()
                if len(parts) >= 2:
                    start_yr = int(parts[0]) if len(parts[0]) == 4 else None
                    last = parts[-1]
                    end_yr = (
                        int("20" + last) if len(last) == 2
                        else int(last) if len(last) == 4
                        else None
                    )
                    if start_yr and end_yr:
                        # Approval should be in the year before or during school year start
                        if approval_yr < start_yr - 1 or approval_yr > end_yr:
                            issues.append(
                                f"Board approval date ({board_date}) doesn't align with "
                                f"school year {sch_yr} — verify the correct year was extracted"
                            )
            except (ValueError, IndexError):
                pass

        # Effective date plausibility + mid-year amendment detection
        eff_date_str = (extraction_flags.get("effective_date") or "").strip()
        if eff_date_str:
            try:
                from datetime import date as _date
                eff_date = _date.fromisoformat(eff_date_str)
                parts = sch_yr.replace("-", " ").split() if sch_yr else []
                if len(parts) >= 2:
                    try:
                        _sy_start_yr = int(parts[0]) if len(parts[0]) == 4 else None
                        _last = parts[-1]
                        _sy_end_yr = (
                            int("20" + _last) if len(_last) == 2
                            else int(_last) if len(_last) == 4
                            else None
                        )
                        if _sy_start_yr and _sy_end_yr:
                            sy_start = _date(_sy_start_yr, 7, 1)
                            sy_end = _date(_sy_end_yr, 6, 30)
                            if not (_date(_sy_start_yr - 1, 1, 1) <= eff_date <= _date(_sy_end_yr, 12, 31)):
                                issues.append(
                                    f"Effective date {eff_date_str} is outside the expected "
                                    f"range for school year {sch_yr} — verify this is the correct document"
                                )
                            elif sy_start < eff_date <= sy_end:
                                issues.append(
                                    f"Mid-year effective date detected ({eff_date_str}) — "
                                    f"this appears to be an amendment to the {sch_yr} schedule; "
                                    "confirm the original schedule is archived in salary_history"
                                )
                    except (ValueError, TypeError):
                        pass
            except ValueError:
                issues.append(
                    f"effective_date '{eff_date_str}' could not be parsed as YYYY-MM-DD"
                )

    # ── 0c. Non-standard pay model detection ────────────────────────────────
    pay_model = str((rules or {}).get("pay_model") or "standard").strip().lower()
    if pay_model != "standard":
        addons = (rules or {}).get("compensation_addons") or {}
        total_max = addons.get("total_max_addon", 0)
        model_name = addons.get("model_name", "") or pay_model.upper()
        note = addons.get("note", "")
        addon_detail = (
            f"max add-on: ${total_max:,}" if total_max else "add-on range unknown"
        )
        issues.append(
            f"[ProComp] Pay model is '{pay_model}' ({model_name}) — the salary grid "
            f"reflects BASE salary only; actual teacher compensation is higher ({addon_detail}). "
            f"{note} Cross-district comparisons should account for add-ons."
        )

    if not rows:
        return {
            "status": "NEEDS_REVIEW",
            "issues": issues + ["No salary data found"],
            "stats": {},
        }

    # ── Collect metadata ───────────────────────────────────────────────────
    lanes = sorted(set(r["education_lane"] for r in rows))
    experiences = sorted(set(r["experience_years"] for r in rows))
    salaries = [r["salary_amount"] for r in rows]
    min_sal = min(salaries)
    max_sal = max(salaries)
    median_sal = sorted(salaries)[len(salaries) // 2]

    # Build per-lane step list (sorted by experience)
    by_lane: dict[str, list[tuple[int, int]]] = {}
    for r in rows:
        by_lane.setdefault(r["education_lane"], []).append(
            (r["experience_years"], r["salary_amount"])
        )
    for lane in by_lane:
        by_lane[lane].sort()

    # ── 1. Duplicate cells (same lane + step) ─────────────────────────────
    seen_cells: set[tuple[str, int]] = set()
    dupes: list[str] = []
    for r in rows:
        key = (r["education_lane"], r["experience_years"])
        if key in seen_cells:
            dupes.append(f"{r['education_lane']} step {r['experience_years']}")
        seen_cells.add(key)
    if dupes:
        examples = ", ".join(dupes[:5])
        if len(dupes) > 5:
            examples += f"... (+{len(dupes) - 5} more)"
        issues.append(
            f"{len(dupes)} duplicate cell(s) — same lane+step appears more than once: {examples}"
        )

    # ── 2. Zero / negative salaries ───────────────────────────────────────
    bad_values = [r for r in rows if r["salary_amount"] <= 0]
    if bad_values:
        examples = ", ".join(
            f"{r['education_lane']} step {r['experience_years']} = {r['salary_amount']}"
            for r in bad_values[:3]
        )
        issues.append(f"{len(bad_values)} salary value(s) are zero or negative: {examples}")

    # ── 3. Salary scale sanity (hourly/monthly vs annual) ─────────────────
    if median_sal < SALARY_SCALE_HOURLY:
        issues.append(
            f"Median salary is ${median_sal:,} — looks like an hourly rate, not annual; "
            "check that Gemini extracted the correct unit"
        )
    elif median_sal < SALARY_SCALE_MONTHLY:
        issues.append(
            f"Median salary is ${median_sal:,} — looks like a monthly rate, not annual; "
            "check that Gemini extracted the correct unit"
        )

    # ── 4. Salary range check (plausible annual range) ────────────────────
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
            f"{len(out_of_range)} salary value(s) outside expected annual range "
            f"(${SALARY_MIN:,}–${SALARY_MAX:,}): {examples}"
        )

    # ── 5. Lane count sanity ──────────────────────────────────────────────
    if len(lanes) < MIN_LANES_WARN:
        issues.append(
            f"Only {len(lanes)} lane found — expected ≥{MIN_LANES_WARN}; "
            "schedule may be incomplete or Gemini may have merged lanes"
        )
    elif len(lanes) > MAX_LANES_WARN:
        issues.append(
            f"{len(lanes)} lanes found — unusually many (expected ≤{MAX_LANES_WARN}); "
            "check for OCR splitting a single lane into multiple variants"
        )

    # ── 6. Missing expected lanes ─────────────────────────────────────────
    lane_lower = {l.lower() for l in lanes}
    missing_expected = []
    for expected in ("ba", "ma"):
        if not any(l.startswith(expected) for l in lane_lower):
            missing_expected.append(expected.upper())
    if missing_expected:
        issues.append(
            f"Common lane(s) not found: {', '.join(missing_expected)} — "
            "verify document uses different lane labels or extraction missed columns"
        )

    # ── 7. Step count sanity ──────────────────────────────────────────────
    max_steps_count = max(len(v) for v in by_lane.values())
    min_steps_count = min(len(v) for v in by_lane.values())
    if max_steps_count < MIN_STEPS_WARN:
        issues.append(
            f"Longest lane has only {max_steps_count} step(s) — "
            "schedule may be truncated or Gemini extracted a summary table"
        )
    elif max_steps_count > MAX_STEPS_WARN:
        issues.append(
            f"Longest lane has {max_steps_count} steps — "
            f"unusually many (>{MAX_STEPS_WARN}); check for row duplication"
        )
    if min_steps_count < MIN_STEPS_WARN and max_steps_count >= MIN_STEPS_WARN:
        thin_lanes = [l for l, v in by_lane.items() if len(v) < MIN_STEPS_WARN]
        issues.append(
            f"Lane(s) with very few steps (<{MIN_STEPS_WARN}): "
            f"{', '.join(thin_lanes[:4])} — possible truncation"
        )

    # ── 8. Step continuity gaps (within lane) ─────────────────────────────
    stride_gaps: list[str] = []
    for lane, steps in by_lane.items():
        exps = [s[0] for s in steps]
        for i in range(1, len(exps)):
            stride = exps[i] - exps[i - 1]
            if stride > MAX_STEP_STRIDE:
                stride_gaps.append(
                    f"{lane} step {exps[i-1]}→{exps[i]} (gap of {stride})"
                )
    if stride_gaps:
        examples = ", ".join(stride_gaps[:4])
        if len(stride_gaps) > 4:
            examples += f"... (+{len(stride_gaps) - 4} more)"
        issues.append(
            f"Step continuity gap(s) >{MAX_STEP_STRIDE} years within a lane — "
            f"Gemini may have skipped rows: {examples}"
        )

    # ── 9. Identical adjacent steps (OCR fill artifact) ───────────────────
    identical_pairs: list[str] = []
    for lane, steps in by_lane.items():
        for i in range(1, len(steps)):
            if steps[i][1] == steps[i - 1][1] and steps[i][1] > 0:
                identical_pairs.append(
                    f"{lane} steps {steps[i-1][0]}–{steps[i][0]} "
                    f"(both ${steps[i][1]:,})"
                )
    if identical_pairs:
        examples = ", ".join(identical_pairs[:4])
        if len(identical_pairs) > 4:
            examples += f"... (+{len(identical_pairs) - 4} more)"
        issues.append(
            f"{len(identical_pairs)} adjacent step pair(s) have identical salaries — "
            f"possible OCR fill artifact or intentional flat band: {examples}"
        )

    # ── 10. Completeness check ────────────────────────────────────────────
    expected_cells = len(lanes) * len(experiences)
    actual_cells = len(rows)
    completeness = actual_cells / expected_cells if expected_cells > 0 else 1.0
    if completeness < MIN_COMPLETENESS:
        issues.append(
            f"Schedule is {completeness:.0%} complete "
            f"({actual_cells} of {expected_cells} expected cells) — "
            "some lane/step combinations may be missing"
        )

    # ── 11. Within-lane monotonicity & large step jumps ───────────────────
    decreases: list[str] = []
    large_gaps: list[str] = []

    for lane, steps in by_lane.items():
        for i in range(1, len(steps)):
            prev_exp, prev_sal = steps[i - 1]
            curr_exp, curr_sal = steps[i]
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

    # ── 12a. Step increment consistency within each lane ──────────────────
    # Flag any step increment more than STEP_INC_ANOMALY_MULT× the lane's median increment.
    # Catches merged-row artifacts and Gemini hallucinations mid-lane.
    increment_anomalies: list[str] = []
    for lane, steps in by_lane.items():
        if len(steps) < 3:
            continue
        increments = [steps[i][1] - steps[i - 1][1] for i in range(1, len(steps))]
        positive_incs = sorted([x for x in increments if x > 0])
        if not positive_incs:
            continue
        median_inc = positive_incs[len(positive_incs) // 2]
        if median_inc <= 0:
            continue
        for i, inc in enumerate(increments):
            if inc > STEP_INC_ANOMALY_MULT * median_inc and inc > 1500:
                prev_exp, _ = steps[i]
                curr_exp, _ = steps[i + 1]
                increment_anomalies.append(
                    f"{lane} step {prev_exp}→{curr_exp}: +${inc:,} "
                    f"(lane median is +${median_inc:,})"
                )
    if increment_anomalies:
        examples = ", ".join(increment_anomalies[:3])
        if len(increment_anomalies) > 3:
            examples += f"... (+{len(increment_anomalies) - 3} more)"
        issues.append(
            f"Abnormal step increment(s) — more than {STEP_INC_ANOMALY_MULT}× lane median, "
            f"likely a merged-row or hallucination artifact: {examples}"
        )

    # ── 12b. Grid symmetry — lane length variance ─────────────────────────
    lane_lengths = {lane: len(steps) for lane, steps in by_lane.items()}
    max_lane_len = max(lane_lengths.values())
    if max_lane_len > 4:
        short_lanes = [l for l, n in lane_lengths.items() if n < max_lane_len * 0.5]
        if short_lanes and len(short_lanes) < len(lanes):
            issues.append(
                f"Lane length asymmetry: {', '.join(short_lanes[:3])} have fewer than half "
                f"the steps of the longest lane ({max_lane_len}) — "
                "possible extraction truncation or merged table artifact"
            )

    # ── 12c. BA-to-MA differential consistency ─────────────────────────────
    ba_key = next((l for l in by_lane if l.upper() == "BA"), None)
    ma_key = next((l for l in by_lane if l.upper() == "MA"), None)
    if ba_key and ma_key:
        ba_dict = dict(by_lane[ba_key])
        ma_dict = dict(by_lane[ma_key])
        shared_steps = sorted(set(ba_dict) & set(ma_dict))
        if len(shared_steps) >= 4:
            diffs = [ma_dict[s] - ba_dict[s] for s in shared_steps]
            positive_diffs = sorted([d for d in diffs if d > 0])
            if positive_diffs:
                median_diff = positive_diffs[len(positive_diffs) // 2]
                wild = [
                    f"step {s} (diff ${ma_dict[s] - ba_dict[s]:,})"
                    for s, d in zip(shared_steps, diffs)
                    if abs(d - median_diff) > max(median_diff * 0.5, 2500)
                ]
                if len(wild) >= 3:  # only flag if consistently off, not a single outlier
                    issues.append(
                        f"BA→MA salary differential is inconsistent across {len(wild)} steps "
                        f"(median ${median_diff:,}): {', '.join(wild[:3])} — "
                        "possible column misalignment or merged table artifact"
                    )

    # ── 12d. Salary ceiling sanity ─────────────────────────────────────────
    # The global maximum should live at the highest canonical lane, highest step.
    if experiences and lanes:
        global_max_sal = max(salaries)
        highest_exp_val = max(experiences)
        known_ranked = [(l, _lane_rank(l)) for l in lanes if _lane_rank(l) < 999]
        if known_ranked:
            highest_lane_name = max(known_ranked, key=lambda x: x[1])[0]
            ceiling_cell = next(
                (r["salary_amount"] for r in rows
                 if r["education_lane"] == highest_lane_name
                 and r["experience_years"] == highest_exp_val),
                None,
            )
            if ceiling_cell is not None and global_max_sal > ceiling_cell + 100:
                locations = [
                    f"{r['education_lane']} step {r['experience_years']}"
                    for r in rows if r["salary_amount"] == global_max_sal
                ]
                issues.append(
                    f"Global maximum salary (${global_max_sal:,}) is not at the expected ceiling "
                    f"({highest_lane_name} step {highest_exp_val} = ${ceiling_cell:,}); "
                    f"found at {', '.join(locations[:2])} — "
                    "possible column swap or wrong table merged"
                )

    # ── 12e. Table dimensions cross-check (Gemini stated vs extracted) ─────
    if extraction_flags:
        dims = extraction_flags.get("table_dimensions") or {}
        if dims:
            stated_rows = int(dims.get("rows") or 0)
            stated_cols = int(dims.get("columns") or 0)
            actual_steps_max = max(len(v) for v in by_lane.values()) if by_lane else 0
            actual_lanes_count = len(by_lane)
            if stated_rows and actual_steps_max and abs(stated_rows - actual_steps_max) > 2:
                issues.append(
                    f"Table dimension mismatch: Gemini reported {stated_rows} rows but "
                    f"{actual_steps_max} steps extracted — "
                    f"{abs(stated_rows - actual_steps_max)} step(s) may be missing"
                )
            if stated_cols and actual_lanes_count and abs(stated_cols - actual_lanes_count) > 1:
                issues.append(
                    f"Table dimension mismatch: Gemini reported {stated_cols} columns but "
                    f"{actual_lanes_count} lane(s) extracted — "
                    f"{abs(stated_cols - actual_lanes_count)} lane(s) may be missing"
                )

    # ── 12f. Anchor cell cross-check ──────────────────────────────────────
    # Anchor values come from a second independent Gemini call verifying specific cells.
    if extraction_flags:
        anchor = extraction_flags.get("anchor_check") or {}
        if anchor and not anchor.get("error"):
            entry_exp_val = experiences[0] if experiences else None
            max_exp_val = max(experiences) if experiences else None
            anchor_checks = [
                ("ba_entry", "BA", entry_exp_val),
                ("ma_entry", "MA", entry_exp_val),
                ("ba_max",   "BA", max_exp_val),
                ("ma_max",   "MA", max_exp_val),
            ]
            anchor_mismatches: list[str] = []
            for key, lane_prefix, exp in anchor_checks:
                stated_val = anchor.get(key)
                if stated_val is None or exp is None:
                    continue
                try:
                    stated_int = int(stated_val)
                except (TypeError, ValueError):
                    continue
                actual_val = next(
                    (r["salary_amount"] for r in rows
                     if r["education_lane"].upper().startswith(lane_prefix)
                     and r["experience_years"] == exp),
                    None,
                )
                if actual_val is not None and abs(stated_int - actual_val) > ANCHOR_MISMATCH_THRESHOLD:
                    anchor_mismatches.append(
                        f"{key}: anchor=${stated_int:,} vs extracted=${actual_val:,}"
                    )
            grid_max_stated = anchor.get("grid_max")
            if grid_max_stated is not None:
                try:
                    gm_int = int(grid_max_stated)
                    actual_gmax = max(r["salary_amount"] for r in rows)
                    if abs(gm_int - actual_gmax) > ANCHOR_MISMATCH_THRESHOLD:
                        anchor_mismatches.append(
                            f"grid_max: anchor=${gm_int:,} vs extracted=${actual_gmax:,}"
                        )
                except (TypeError, ValueError):
                    pass
            if anchor_mismatches:
                issues.append(
                    f"ANCHOR MISMATCH — independent second Gemini verification disagrees: "
                    f"{'; '.join(anchor_mismatches)} — "
                    "strong signal of hallucination; manually verify every cell against the PDF"
                )

    # ── 12. Cross-lane ordering — entry step + all steps ─────────────────
    # At every step, each lane should pay ≥ the previous lane in canonical order.
    # Group violations by lane pair so the report isn't verbose.
    if experiences:
        entry_exp = experiences[0]
        # Entry-step violations (reported individually — most important)
        entry_by_lane = {
            r["education_lane"]: r["salary_amount"]
            for r in rows if r["experience_years"] == entry_exp
        }
        ordered_entry = sorted(entry_by_lane.keys(), key=_lane_rank)
        cross_entry_issues: list[str] = []
        for i in range(1, len(ordered_entry)):
            prev_lane = ordered_entry[i - 1]
            curr_lane = ordered_entry[i]
            if (curr_lane in entry_by_lane and prev_lane in entry_by_lane
                    and entry_by_lane[curr_lane] < entry_by_lane[prev_lane]
                    and _lane_rank(curr_lane) < 999 and _lane_rank(prev_lane) < 999):
                cross_entry_issues.append(
                    f"{curr_lane} entry (${entry_by_lane[curr_lane]:,}) "
                    f"< {prev_lane} entry (${entry_by_lane[prev_lane]:,})"
                )
        if cross_entry_issues:
            examples = ", ".join(cross_entry_issues[:3])
            if len(cross_entry_issues) > 3:
                examples += f"... (+{len(cross_entry_issues) - 3} more)"
            issues.append(
                f"Cross-lane ordering violation at entry step: {examples}"
            )

        # Non-entry steps — count violations per lane pair
        cross_violations: dict[str, int] = {}
        for exp in experiences[1:]:
            exp_sals = {r["education_lane"]: r["salary_amount"] for r in rows if r["experience_years"] == exp}
            ordered_exp = sorted(exp_sals.keys(), key=_lane_rank)
            for i in range(1, len(ordered_exp)):
                prev_l = ordered_exp[i - 1]
                curr_l = ordered_exp[i]
                if (curr_l in exp_sals and prev_l in exp_sals
                        and exp_sals[curr_l] < exp_sals[prev_l]
                        and _lane_rank(curr_l) < 999 and _lane_rank(prev_l) < 999):
                    pair = f"{curr_l} < {prev_l}"
                    cross_violations[pair] = cross_violations.get(pair, 0) + 1
        if cross_violations:
            pairs = sorted(cross_violations.items(), key=lambda x: -x[1])
            pair_str = ", ".join(f"{p} ({n} steps)" for p, n in pairs[:3])
            issues.append(
                f"Cross-lane ordering violations across non-entry steps: {pair_str} — "
                "possible column misalignment or merged table artifact"
            )

    # ── 13. Rules completeness check ─────────────────────────────────────
    if rules is not None:
        if rules.get("max_entry_experience") is None:
            issues.append(
                "max_entry_experience is null — most CBAs state an experience cap "
                "for initial placement; verify whether the document includes one"
            )
        stipends = rules.get("stipends") or {}
        if not stipends:
            issues.append(
                "No stipends extracted — most Colorado CBAs include at least one "
                "(NBCT, bilingual, hard-to-fill, or doctorate); verify the document"
            )
        longevity = rules.get("longevity_bonuses") or []
        if longevity:
            sample = ", ".join(f"step {b.get('step','?')}=${b.get('amount',0):,}" for b in longevity[:3])
            issues.append(
                f"Longevity bonus(es) found that are NOT in the salary grid: {sample} — "
                "these should be noted separately"
            )
        if rules.get("cola_applied"):
            issues.append(
                f"COLA already applied to this schedule: {rules.get('cola_applied')} — "
                "confirm effective date and that prior-year values are archived separately"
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
            "median_salary": median_sal,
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


# Known alternate/legal names → canonical district names (mirrors app.py)
_SALARY_NAME_ALIASES: dict[str, str] = {
    "school district no. 1 in the city and county of denver, state of colorado": "Denver Public Schools",
    "school district no. 1, city and county of denver": "Denver Public Schools",
    "denver public schools district no. 1": "Denver Public Schools",
}


def _normalize_district_name_db(district_name: str, db) -> str:
    """Match an extracted district name against the canonical districts table.

    Tries in order:
      1. Hard-coded alias dict (_SALARY_NAME_ALIASES)
      2. Exact case-insensitive match
      3. Canonical name contains the extracted name (substring)
      4. Extracted name contains the canonical name (substring)

    Returns the canonical name on a unique match, otherwise the original.
    """
    if not district_name:
        return district_name
    name_lower = district_name.strip().lower()

    # 1. Alias lookup
    if name_lower in _SALARY_NAME_ALIASES:
        return _SALARY_NAME_ALIASES[name_lower]

    try:
        with db._cursor() as cur:
            # 2. Exact case-insensitive
            cur.execute("SELECT name FROM districts WHERE LOWER(name) = %s", (name_lower,))
            row = cur.fetchone()
            if row:
                return row[0]
            # 3 & 4. Substring in either direction
            cur.execute(
                "SELECT name FROM districts "
                "WHERE LOWER(name) ILIKE %s OR %s ILIKE CONCAT('%%', LOWER(name), '%%')",
                (f"%{name_lower}%", name_lower),
            )
            rows = cur.fetchall()
            if len(rows) == 1:
                return rows[0][0]
    except Exception:
        pass
    return district_name


def export_district(
    district_name: str,
    source_path: Path,
    rows: list[dict[str, Any]],
    rules: dict[str, Any] | None,
    audit: dict[str, Any],
    extraction_flags: dict[str, Any] | None = None,
) -> Path:
    """Write salary_{year}.json to data/salaries/{slug}/ and return the path.

    Also writes salary_final.json for CURRENT_SCHOOL_YEAR (used by the salary
    calculator and import command). Returns the salary_final.json path for the
    current year, or the year-specific path otherwise.
    """
    slug = _district_slug(district_name)
    out_dir = OUTPUT_DIR / slug
    out_dir.mkdir(parents=True, exist_ok=True)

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

    # Always write a year-specific file (e.g. salary_2025-2026.json)
    year_slug = school_year.replace("/", "-") if school_year else "unknown"
    year_path = out_dir / f"salary_{year_slug}.json"
    with open(year_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)

    # For the current school year also write salary_final.json (salary calculator + import)
    if school_year == CURRENT_SCHOOL_YEAR:
        final_path = out_dir / "salary_final.json"
        with open(final_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        return final_path

    return year_path


# ─────────────────────────────────────────────────────────────────────────────
# DB Import helpers
# ─────────────────────────────────────────────────────────────────────────────

def import_to_db(json_path: Path, db, force_reason: str = "") -> tuple[int, int]:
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
    effective_date = extraction_flags.get("effective_date", "")
    pay_model = str(rules.get("pay_model") or "standard").strip().lower() or "standard"
    extra_rules = {
        "longevity_bonuses": rules.get("longevity_bonuses") or [],
        "lane_advancement_note": rules.get("lane_advancement_note") or "",
        "cola_applied": rules.get("cola_applied") or "",
        "placement_guarantee": rules.get("placement_guarantee") or "",
        "compensation_addons": rules.get("compensation_addons") or {},
    }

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
            extra_rules=extra_rules,
            force_import_note=force_reason,
            effective_date=effective_date,
            pay_model=pay_model,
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

_GEMINI_PROMPT = """Extract all teacher salary schedules from this PDF.

CRITICAL — if this document contains salary schedules for MULTIPLE school years (e.g. a multi-year CBA covering 2024-2025, 2025-2026, and 2026-2027), extract EACH year as a separate entry in the "years" array. If only one year is present, return a "years" array with exactly one element. Order entries chronologically (earliest year first).

Return a JSON object with EXACTLY this structure — no extra keys, no markdown:
{
  "district_name": "Full official district name as shown in the document",
  "years": [
    {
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
        "longevity_bonuses": [
          {"step": 15, "amount": 1500, "note": "One-time longevity bonus at step 15"}
        ],
        "lane_advancement_note": "Teachers may advance one lane per year with 15 credits",
        "cola_applied": "",
        "placement_guarantee": "",
        "pay_model": "standard",
        "compensation_addons": {
          "model_name": "",
          "add_ons": [
            {"name": "Student Growth Incentive", "min": 2000, "max": 7000, "criteria": "Based on student growth ratings"}
          ],
          "total_min_addon": 0,
          "total_max_addon": 7000,
          "note": "Base salary grid reflects starting compensation only."
        },
        "notes": "Key placement rules (one sentence)"
      },
      "extraction_flags": {
        "document_status": "Adopted",
        "table_used": "Licensed/Certified Teacher Salary Schedule",
        "employee_classification": "Certified/Licensed Classroom Teacher",
        "board_approval_date": "2024-06-15",
        "effective_date": "2024-07-01",
        "table_dimensions": {"rows": 25, "columns": 6},
        "multiple_tables_detected": false,
        "other_tables_seen": [],
        "footnote_adjustments": [],
        "salary_table_pages": [4, 5],
        "confidence": "high",
        "concerns": ""
      }
    }
  ]
}

Extraction rules:
- experience_years: integer. If the schedule starts at step 1, use 1 (not 0).
- education_lane: exact lane name from document (e.g. "BA", "BA+15", "BA+30", "MA", "MA+30", "PhD").
- salary_amount: integer dollars only — no decimals, no dollar signs, no commas.
- Extract ALL rows from ALL lanes and ALL experience/step levels shown in the document.
- max_entry_experience: integer max years of outside experience credited for new hires (null if not stated).
- stipends: object containing ALL stipends mentioned in the document as key/value pairs with integer dollar amounts. Use short lowercase keys such as "nbct", "phd", "bilingual", "longevity", "hard_to_fill", "doctorate", "national_board". Use {} if no stipends are mentioned.
- notes: one concise sentence summarising the most important placement rule, or empty string.
- If no rules section exists in the document, use {"max_entry_experience": null, "stipends": {}, "longevity_bonuses": [], "lane_advancement_note": "", "cola_applied": "", "placement_guarantee": "", "notes": ""}.
- longevity_bonuses: List every one-time or recurring bonus paid at a specific step or year-of-service milestone that is NOT already baked into the salary grid (e.g. "All teachers at step 15 receive a $1,500 one-time bonus"). Each entry: {"step": <integer>, "amount": <integer dollars>, "note": "<verbatim text>"}. Use [] if none found.
- lane_advancement_note: If the document describes when or how teachers may move to a higher education lane (e.g. credit hours required, timing restrictions), copy the most important rule here as a single sentence. Empty string if not stated.
- cola_applied: If the document states that a Cost of Living Adjustment (COLA) has already been applied to the values in this schedule (e.g. "Includes 3.5% COLA effective July 1"), state that percentage and effective date here (e.g. "3.5% effective 2025-07-01"). Empty string if not stated or if COLA is a future raise, not yet applied.
- placement_guarantee: If the document states a minimum initial placement guarantee for experienced new hires (e.g. "New hires with 5+ years placed at minimum step 3"), state it here in one sentence. Empty string if not stated.
- pay_model: Set to "standard" for traditional lane×step salary grids where every teacher at the same lane and step earns the same base salary. Set to "procomp" if the district uses a performance-based or professional compensation system where individual teachers earn different amounts based on ratings, school assignment, or incentive elections (e.g. Denver Public Schools ProComp). Set to "index" if salary is calculated by multiplying a base index by a district-defined coefficient. Set to "other" if the structure does not fit any of the above. Default to "standard" when uncertain.
- compensation_addons: Required when pay_model is NOT "standard". List every incentive component, performance bonus, market adjustment, or variable add-on beyond the base salary grid. For each entry: "name" (string), "min" (integer dollars — use 0 if the minimum is $0 or not stated), "max" (integer dollars), "criteria" (one sentence describing when/how it is earned). Set total_min_addon and total_max_addon to the sum of the minimum and maximum possible add-ons across all components. Set model_name to the formal name of the pay system (e.g. "ProComp"). Set note to one sentence describing that the base grid alone does not reflect actual compensation. Use {} when pay_model is "standard".

CRITICAL — extraction_flags rules:
- board_approval_date: The date the board approved or ratified this agreement, as YYYY-MM-DD. Empty string if not found.
- effective_date: The date this specific salary schedule took effect — distinct from the board approval date. A board may approve on June 15 a schedule effective July 1. For mid-year amendments, the effective_date will fall during the school year (e.g. "2025-01-01"). Extract as YYYY-MM-DD. If the document does not explicitly state an effective date but the school year is clear, use July 1 of the school year start year (e.g. "2024-07-01"). Empty string only if completely absent and school year is also unknown.
- table_dimensions: BEFORE reading any values, count the rows (experience steps) and columns (education lanes) in the salary table. Return {"rows": N, "columns": M}. If irregular, use the largest span.
- employee_classification: State EXACTLY which employee group this salary schedule covers. Use "Certified/Licensed Classroom Teacher" if it is the standard teacher schedule. If you extracted a schedule for classified staff (paraprofessionals, custodians, secretaries, bus drivers), administrators, substitutes, coaches, or any other non-classroom-teacher group, state that explicitly (e.g. "Classified Staff", "Administrators", "Substitute Teachers"). This is critical — extracting the wrong employee group is the single most dangerous error.
- document_status: Set to "Adopted", "Approved", "Negotiated Agreement", or "Ratified" if the document header/title/footer explicitly uses one of those words. Set to "Proposed" if the document says "Proposed", "Draft", "Tentative", or "Pending Ratification". Set to "Unknown" if no status indicator is found.
- table_used: The exact header or title of the salary table you extracted from (e.g. "Licensed Teacher Schedule", "Certified Staff Salary Schedule"). Copy it verbatim.
- multiple_tables_detected: Set true if the PDF contains more than one salary grid — for example a "Grandfathered", "Reserve", "Retired", "Pre-2010", or "Substitute" schedule alongside the main one.
- other_tables_seen: If multiple_tables_detected is true, list the headers/titles of the OTHER tables you did NOT extract from. Use [] if only one table exists.
- footnote_adjustments: List every footnote, asterisk, or sidebar note that describes a dollar amount added to or subtracted from the schedule values — for example "All teachers hired before 2018 receive an additional $2,500 retention bonus" or "$3,000 COLA applied to all steps effective January 1". Use [] if none found. These are separate from stipends — stipends are universal; footnote_adjustments are conditional or one-time.
- salary_table_pages: A list of 1-based PDF page numbers (integers) where the salary table you extracted from appears. For example, if the table spans pages 4 and 5, return [4, 5]. If you found the table on a single page, return [N]. If the document has a table of contents pointing to the salary schedule, include those destination pages. Use [] only if you could not determine the page numbers.
- confidence: "high" if the table was clearly structured and complete. "medium" if some rows were ambiguous, the table had merged cells, or footnotes were complex. "low" if the document was scanned poorly, the table structure was unclear, or you had to make significant assumptions.
- concerns: A single plain-English sentence describing anything that made you uncertain, or empty string if none.
"""


def _close_truncated_json(text: str) -> str | None:
    """Try to close a truncated JSON string (e.g. Gemini hit its output token limit).

    Tracks bracket/brace depth and open strings, then appends the minimum
    closing characters needed to produce syntactically complete JSON.
    Returns the closed string, or None if the text already appears complete.
    """
    stack: list[str] = []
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
        body += '"'  # close the dangling string value
        body = body.rstrip()
    if body.endswith(","):
        body = body[:-1].rstrip()  # strip trailing comma before closures
    return body + "".join(reversed(stack))


def _parse_gemini_json(text: str, sidecar_path: Path | None = None) -> dict:
    """Parse Gemini JSON output, recovering from common malformations.

    Cleanup steps applied before json.loads():
      1. Strip markdown fences (```json … ```)
      2. Remove trailing commas before ] or }
    If json.loads() still fails, retry up to 20 times by escaping the
    unescaped quote at the exact error position (json.JSONDecodeError.pos).
    On final failure: write a .raw.txt sidecar (if sidecar_path given) and
    raise ValueError with line/col context so we can see what Gemini returned.
    """
    original = text
    text = text.strip()

    # 1. Strip markdown fences
    text = re.sub(r"^```(?:json)?\s*\n?", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\n?```\s*$", "", text)
    text = text.strip()

    # 2. Remove trailing commas before ] or }
    text = re.sub(r",(\s*[}\]])", r"\1", text)

    # 3. Try to parse; on JSONDecodeError near an unescaped quote, escape it and retry.
    # Strategy: if the error is at a `"`, escape it directly. Otherwise, scan backwards
    # through any whitespace to find the nearest unescaped `"` — JSON parsers skip
    # whitespace before reporting "Expecting ',' delimiter", so the rogue quote may be
    # 1-N chars before exc.pos.
    attempt = text
    first_exc: json.JSONDecodeError | None = None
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

    # ── Last resort: close truncated JSON (Gemini hit output token limit) ───
    closed = _close_truncated_json(text)
    if closed:
        try:
            result = json.loads(closed)
            logger.warning(
                "[Gemini] Repaired truncated JSON response — some trailing data may be missing"
            )
            return result
        except json.JSONDecodeError:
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
    raise ValueError(
        f"Gemini JSON parse error at line {exc.lineno}, col {exc.colno}: {exc.msg}\n"
        + ("\n".join(ctx) + "\n" if ctx else "")
        + f"--- raw (first 400 chars) ---\n{original[:400]}"
    ) from exc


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
        result = _parse_gemini_json(
            response.text,
            sidecar_path=pdf_path.with_suffix(".raw.txt"),
        )
    finally:
        # ── 4. Always delete the uploaded file ────────────────────────────────
        try:
            client.files.delete(name=uploaded.name)
            logger.info("[Gemini] Deleted uploaded file %s.", uploaded.name)
        except Exception as exc:
            logger.warning("[Gemini] Could not delete file %s: %s", uploaded.name, exc)

    return result


def _compute_pdf_hash(pdf_path: Path) -> str:
    """Return SHA-256 hex digest of a PDF file for provenance tracking."""
    import hashlib
    sha = hashlib.sha256()
    with open(pdf_path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            sha.update(chunk)
    return sha.hexdigest()


_ANCHOR_PROMPT = """You are verifying specific salary values from this PDF.
Do NOT use any prior knowledge. Read the actual printed numbers only.

Find and return EXACTLY these values from the certified/licensed teacher salary schedule:
1. ba_entry: salary at the BA (Bachelor's degree) lane, LOWEST experience step
2. ma_entry: salary at the MA (Master's degree) lane, LOWEST experience step
3. ba_max: salary at the BA lane, HIGHEST experience step
4. ma_max: salary at the MA lane, HIGHEST experience step
5. grid_max: the single highest salary anywhere in the entire grid

If a lane is labeled differently (B.A., Bachelor, BA+0) use the nearest equivalent.
If you cannot find a value, use null.

Return JSON only:
{"ba_entry": 45000, "ma_entry": 47500, "ba_max": 76000, "ma_max": 84000, "grid_max": 95000, "note": "uncertainty or empty string"}
"""


def _anchor_verify_gemini(pdf_path: Path) -> dict[str, Any]:
    """Make a second independent Gemini call to verify anchor cells.

    Uploads the PDF fresh (separate from the main extraction) to guarantee
    the two calls are truly independent — different context, different session.
    Returns dict with keys: ba_entry, ma_entry, ba_max, ma_max, grid_max, note, error.
    """
    try:
        from google import genai
        from google.genai.types import GenerateContentConfig, UploadFileConfig
    except ImportError:
        return {"error": "google-genai not installed"}

    api_key = os.getenv("GOOGLE_API_KEY")
    if not api_key:
        return {"error": "GOOGLE_API_KEY not set"}

    client = genai.Client(api_key=api_key)

    logger.info("[Gemini] Uploading PDF for anchor verification...")
    try:
        uploaded = client.files.upload(
            file=str(pdf_path),
            config=UploadFileConfig(mime_type="application/pdf", display_name=pdf_path.name + "_anchor"),
        )

        import time as _time
        start = _time.time()
        def _state(f) -> str:
            s = f.state
            return s.name if hasattr(s, "name") else str(s)
        while _state(uploaded) == "PROCESSING":
            if _time.time() - start > 90:
                raise RuntimeError("Anchor upload timed out")
            _time.sleep(3)
            uploaded = client.files.get(name=uploaded.name)

        if _state(uploaded) != "ACTIVE":
            raise RuntimeError(f"Anchor upload state: {_state(uploaded)}")

        logger.info("[Gemini] Running anchor cell verification...")
        response = client.models.generate_content(
            model="gemini-2.0-flash",
            contents=[uploaded, _ANCHOR_PROMPT],
            config=GenerateContentConfig(response_mime_type="application/json"),
        )
        result = _parse_gemini_json(response.text)
        logger.info("[Gemini] Anchor check complete.")
        return result
    except Exception as exc:
        logger.warning("[Gemini] Anchor verification failed: %s", exc)
        return {"error": str(exc)}
    finally:
        try:
            client.files.delete(name=uploaded.name)
        except Exception:
            pass


def _check_yoy(curr_entry_sal: int, prior: dict[str, Any]) -> str | None:
    """Return an issue string if the YoY change in entry-BA salary is suspicious, else None."""
    prior_sal = prior["entry_ba_salary"]
    if prior_sal <= 0:
        return None
    pct = (curr_entry_sal - prior_sal) / prior_sal
    if curr_entry_sal == prior_sal:
        return (
            f"Entry BA salary is identical to {prior['school_year']} (${curr_entry_sal:,}) — "
            "likely the same document re-extracted; verify school_year is correct"
        )
    if pct < 0:
        return (
            f"Entry BA salary decreased {abs(pct):.1%} from {prior['school_year']} "
            f"(${prior_sal:,} → ${curr_entry_sal:,}) — "
            "salary regression is extremely unusual; verify this is a different year"
        )
    if pct > 0.10:
        return (
            f"Entry BA salary jumped {pct:.1%} from {prior['school_year']} "
            f"(${prior_sal:,} → ${curr_entry_sal:,}) — "
            ">10% increase is unusually large; verify correct school year was extracted"
        )
    return None


def _gemini_result_to_rows(
    result: dict,
    district_name_override: str | None = None,
) -> list[tuple[str, str, list[dict[str, Any]], dict[str, Any], dict[str, Any]]]:
    """Parse a Gemini extraction result into a list of (district_name, school_year, rows, rules, extraction_flags).

    Returns one tuple per school year found in the document. Handles both the new
    multi-year format {years: [...]} and the legacy single-year format {school_year: ...}.
    """
    district_name = district_name_override or result.get("district_name", "").strip()
    if not district_name:
        raise ValueError("Gemini did not return a district_name. Use --name to supply one.")

    # Support new multi-year format {years: [...]} and legacy single-year format {school_year: ...}
    if "years" in result and isinstance(result["years"], list) and result["years"]:
        year_entries = result["years"]
    else:
        year_entries = [result]

    output: list[tuple[str, str, list[dict[str, Any]], dict[str, Any], dict[str, Any]]] = []

    for entry in year_entries:
        school_year = entry.get("school_year", "").strip()
        raw_schedule = entry.get("schedule", [])
        raw_rules = entry.get("rules") or {}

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

        # Normalise longevity_bonuses — list of {step, amount, note}
        raw_longevity = raw_rules.get("longevity_bonuses") or []
        longevity_bonuses: list[dict[str, Any]] = []
        for item in raw_longevity:
            if not isinstance(item, dict):
                continue
            step = _parse_int(str(item.get("step", "") or ""))
            amount = _parse_int(str(item.get("amount", "") or ""))
            if step is not None and amount is not None and amount > 0:
                longevity_bonuses.append({
                    "step": step,
                    "amount": amount,
                    "note": str(item.get("note", "") or "").strip(),
                })

        # Normalise compensation_addons — list of {name, min, max, criteria}
        raw_addons = (raw_rules.get("compensation_addons") or {})
        compensation_addons: dict[str, Any] = {}
        if raw_addons and isinstance(raw_addons, dict):
            add_on_list: list[dict[str, Any]] = []
            for item in (raw_addons.get("add_ons") or []):
                if not isinstance(item, dict):
                    continue
                add_on_list.append({
                    "name": str(item.get("name", "") or "").strip(),
                    "min": int(item.get("min") or 0),
                    "max": int(item.get("max") or 0),
                    "criteria": str(item.get("criteria", "") or "").strip(),
                })
            compensation_addons = {
                "model_name": str(raw_addons.get("model_name", "") or "").strip(),
                "add_ons": add_on_list,
                "total_min_addon": int(raw_addons.get("total_min_addon") or 0),
                "total_max_addon": int(raw_addons.get("total_max_addon") or 0),
                "note": str(raw_addons.get("note", "") or "").strip(),
            }

        rules: dict[str, Any] = {
            "school_year": school_year,
            "max_entry_experience": _parse_int(str(raw_rules.get("max_entry_experience", "") or "")),
            "stipends": stipends,
            "longevity_bonuses": longevity_bonuses,
            "lane_advancement_note": str(raw_rules.get("lane_advancement_note", "") or "").strip(),
            "cola_applied": str(raw_rules.get("cola_applied", "") or "").strip(),
            "placement_guarantee": str(raw_rules.get("placement_guarantee", "") or "").strip(),
            "pay_model": str(raw_rules.get("pay_model", "") or "standard").strip().lower() or "standard",
            "compensation_addons": compensation_addons,
            "notes": str(raw_rules.get("notes", "") or "").strip(),
        }

        # Normalise extraction_flags — guarantee expected keys exist
        raw_flags = entry.get("extraction_flags") or {}
        raw_dims = raw_flags.get("table_dimensions") or {}
        extraction_flags: dict[str, Any] = {
            "document_status": str(raw_flags.get("document_status") or "Unknown").strip(),
            "table_used": str(raw_flags.get("table_used") or "").strip(),
            "employee_classification": str(raw_flags.get("employee_classification") or "").strip(),
            "board_approval_date": str(raw_flags.get("board_approval_date") or "").strip(),
            "effective_date": str(raw_flags.get("effective_date") or "").strip(),
            "table_dimensions": {
                "rows": int(raw_dims.get("rows") or 0),
                "columns": int(raw_dims.get("columns") or 0),
            },
            "multiple_tables_detected": bool(raw_flags.get("multiple_tables_detected", False)),
            "other_tables_seen": list(raw_flags.get("other_tables_seen") or []),
            "footnote_adjustments": list(raw_flags.get("footnote_adjustments") or []),
            "confidence": str(raw_flags.get("confidence") or "high").strip(),
            "concerns": str(raw_flags.get("concerns") or "").strip(),
            "salary_table_pages": [int(p) for p in (raw_flags.get("salary_table_pages") or []) if str(p).isdigit()],
            # anchor_check is populated by a separate Gemini call in cmd_pdf(), not here
        }

        output.append((district_name, school_year, rows, rules, extraction_flags))

    return output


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
        year_list = _gemini_result_to_rows(result, district_name_override)
    except ValueError as exc:
        print(f"ERROR: {exc}")
        print("Raw Gemini output:")
        print(json.dumps(result, indent=2))
        return

    if not year_list or all(not rows for _, _, rows, _, _ in year_list):
        print("ERROR: Gemini returned 0 salary rows. Check the PDF and try again.")
        print("Raw Gemini output:")
        print(json.dumps(result, indent=2))
        return

    if len(year_list) > 1:
        years_str = ", ".join(sy for _, sy, _, _, _ in year_list)
        print(f"   Found {len(year_list)} school years: {years_str}")

    # ── Hash the source PDF for provenance (once, shared across years) ────
    pdf_hash = None
    try:
        pdf_hash = _compute_pdf_hash(pdf_path)
        logger.info("[PDF] SHA-256 hash computed for %s", pdf_path.name)
    except Exception as exc:
        logger.warning("[PDF] Could not hash %s: %s", pdf_path.name, exc)

    # ── Anchor cell verification — run once, attach to the current year ───
    anchor_target_idx = next(
        (i for i, (_, sy, _, _, _) in enumerate(year_list) if sy == CURRENT_SCHOOL_YEAR),
        0,
    )
    print(f"   Running anchor cell verification (second Gemini call)...")
    anchor = _anchor_verify_gemini(pdf_path)
    if anchor.get("error"):
        print(f"   ⚠ Anchor verification failed: {anchor['error']}")
    else:
        print(f"   Anchor: ba_entry=${anchor.get('ba_entry'):,}  ma_entry=${anchor.get('ma_entry'):,}  grid_max=${anchor.get('grid_max'):,}" if all(anchor.get(k) for k in ("ba_entry", "ma_entry", "grid_max")) else "   Anchor returned partial values")

    last_audit = None
    last_district_name = ""
    for i, (district_name, school_year, rows, rules, extraction_flags) in enumerate(year_list):
        if not rows:
            print(f"\n✗  {district_name} ({school_year}) — 0 rows, skipping")
            continue

        if pdf_hash:
            extraction_flags["source_pdf_sha256"] = pdf_hash
        if i == anchor_target_idx:
            extraction_flags["anchor_check"] = anchor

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

        if school_year == CURRENT_SCHOOL_YEAR:
            last_audit = audit
            last_district_name = district_name

    # Import hint — based on the current year entry if present
    print()
    if last_audit is None:
        # No current-year entry — note that salary_final.json was not written
        print(f"Note: no {CURRENT_SCHOOL_YEAR} schedule found — salary_final.json not written.")
        print("      Year-specific files were saved. Import is not available until a current-year schedule is present.")
    elif last_audit["status"] == "OK":
        print("Next step: python scripts/wizard.py --import")
    else:
        print("Review the JSON file, fix any issues, then:")
        print("  python scripts/wizard.py --import-force --district " + f'"{last_district_name}"')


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


def _iqr_outlier(salary: int, distribution: dict[str, Any], label: str) -> str | None:
    """Return issue string if salary is an IQR outlier vs the distribution, else None."""
    salaries = distribution.get("salaries") or []
    count = len(salaries)
    if count < 4:
        # Fall back to simple ±30% threshold for small samples
        if count >= 3:
            median = distribution["median"]
            pct = abs(salary - median) / median
            if pct > 0.30:
                direction = "above" if salary > median else "below"
                return (
                    f"{label} (${salary:,}) is {pct:.0%} {direction} the median of "
                    f"{count} known districts (${median:,}) — possible scale error or wrong table"
                )
        return None
    # IQR method
    q1 = salaries[count // 4]
    q3 = salaries[(3 * count) // 4]
    iqr = q3 - q1
    lower = q1 - 1.5 * iqr
    upper = q3 + 1.5 * iqr
    if salary < lower or salary > upper:
        direction = "above" if salary > upper else "below"
        fence = upper if salary > upper else lower
        return (
            f"{label} (${salary:,}) is an IQR outlier {direction} the distribution of "
            f"{count} known districts (Q1=${q1:,}, Q3=${q3:,}, fence=${fence:,.0f}) — "
            "possible scale error or wrong table extracted"
        )
    return None


def _outlier_check(
    schedule: list[dict[str, Any]],
    db,
) -> list[str]:
    """Return a list of issue strings for entry BA and MA salary outliers vs known districts.

    Uses IQR-based detection when ≥4 data points exist; falls back to ±30% for 3 points.
    Checks both BA and MA entry salaries (lane-stratified).
    """
    issues: list[str] = []
    if not schedule:
        return issues
    entry_exp = min(r["experience_years"] for r in schedule)
    for lane_prefix in ("BA", "MA"):
        entries = [
            r["salary_amount"] for r in schedule
            if r["education_lane"].upper().startswith(lane_prefix)
            and r["experience_years"] == entry_exp
        ]
        if not entries:
            continue
        entry_sal = entries[0]
        dist = db.get_entry_salary_distribution(lane_prefix)
        if dist["count"] < 3:
            continue
        msg = _iqr_outlier(entry_sal, dist, f"Entry {lane_prefix} salary")
        if msg:
            issues.append(msg)
    return issues


def cmd_import(
    force: bool = False,
    district_filter: str | None = None,
    reason: str = "",
) -> None:
    """Import salary_final.json files to the database.

    Every import runs a live re-audit of the actual data.
    --import-force requires --reason documenting why issues are overridden.
    """
    if force and not reason.strip():
        print("ERROR: --import-force requires --reason explaining the override.")
        print("  Example: --import-force --reason \"Confirmed BA lane only; district uses no MA\"")
        sys.exit(1)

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

        raw_name = data.get("district_name", json_path.parent.name)
        name = _normalize_district_name_db(raw_name, db)
        if name != raw_name:
            print(f"  note  District name normalized: {raw_name!r} → {name!r}")
        stored_audit_status = data.get("audit", {}).get("status", "UNKNOWN")
        already_imported = data.get("imported", False)
        data_year = data.get("school_year", "")

        if data_year != CURRENT_SCHOOL_YEAR:
            print(f"  skip  {name}: school_year={data_year!r} — only {CURRENT_SCHOOL_YEAR} data is imported into the salary calculator")
            skipped += 1
            continue

        if already_imported and not force:
            print(f"  skip  {name} (already imported — use --import-force --reason '...' to re-import)")
            skipped += 1
            continue

        # ── Gate 1: Live re-audit ─────────────────────────────────────────────
        schedule = data.get("schedule", [])
        rules = data.get("rules") or {}
        extraction_flags = data.get("extraction_flags") or {}
        live_audit = audit_district(schedule, rules, extraction_flags)

        # ── Gate 2a: Cross-district outlier check (IQR, BA + MA) ─────────────
        outlier_msgs = _outlier_check(schedule, db)
        if outlier_msgs:
            live_audit["issues"].extend(outlier_msgs)
            live_audit["status"] = "NEEDS_REVIEW"

        # ── Gate 2b: YoY continuity check ────────────────────────────────────
        school_year = data.get("school_year", "")
        prior = db.get_prior_year_entry_salary(name, school_year)
        if prior:
            entry_exp_yoy = min(r["experience_years"] for r in schedule) if schedule else None
            if entry_exp_yoy is not None:
                curr_ba = next(
                    (r["salary_amount"] for r in schedule
                     if r["education_lane"].upper().startswith("BA")
                     and r["experience_years"] == entry_exp_yoy),
                    None
                )
                if curr_ba:
                    yoy_msg = _check_yoy(curr_ba, prior)
                    if yoy_msg:
                        live_audit["issues"].append(yoy_msg)
                        live_audit["status"] = "NEEDS_REVIEW"

        # ── Gate 2c: PDF hash provenance check ────────────────────────────────
        source_file = data.get("source_file", "")
        stored_hash = extraction_flags.get("source_pdf_sha256", "")
        if source_file and stored_hash:
            full_pdf_path = _PROJECT_ROOT / source_file
            if full_pdf_path.exists():
                try:
                    current_hash = _compute_pdf_hash(full_pdf_path)
                    if current_hash != stored_hash:
                        live_audit["issues"].insert(0,
                            f"PDF file hash mismatch — '{full_pdf_path.name}' was modified "
                            "after extraction; re-run --pdf before importing"
                        )
                        live_audit["status"] = "NEEDS_REVIEW"
                except Exception as exc:
                    logger.warning("Could not verify PDF hash for %s: %s", name, exc)

        # ── Gate 3: Stored vs live mismatch ──────────────────────────────────
        if stored_audit_status == "OK" and live_audit["status"] == "NEEDS_REVIEW":
            print(f"\n  ⛔  AUDIT MISMATCH — {name}")
            print(f"     Stored audit says OK, but live re-audit found {len(live_audit['issues'])} issue(s).")
            print("     The JSON may have been manually edited after auditing.")
            for issue in live_audit["issues"]:
                print(f"     • {issue}")
            if not force:
                print(f"  skip  {name} (use --import-force --reason 'explanation')")
                skipped += 1
                continue

        if live_audit["status"] == "NEEDS_REVIEW" and not force:
            print(f"\n  ⛔  {name}  [{len(live_audit['issues'])} issue(s)]")
            for issue in live_audit["issues"]:
                print(f"     • {issue}")
            print(f"  skip  Fix issues first, or: --import-force --reason 'explanation'")
            skipped += 1
            continue

        if live_audit["status"] == "NEEDS_REVIEW" and force:
            print(f"\n  ⚠   FORCE importing {name} despite {len(live_audit['issues'])} issue(s):")
            for issue in live_audit["issues"]:
                print(f"     • {issue}")
            print(f"     Reason: {reason}")

        try:
            sched_rows, _ = import_to_db(json_path, db, force_reason=reason if live_audit["status"] == "NEEDS_REVIEW" else "")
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
                        help="Import approved JSON files to DB (blocks if NEEDS_REVIEW)")
    parser.add_argument("--import-force", dest="do_import_force", action="store_true",
                        help="Force import despite audit issues — requires --reason")
    parser.add_argument("--reason", metavar="TEXT",
                        help="Required with --import-force: explain why audit issues are acceptable")

    args = parser.parse_args()

    if args.list:
        cmd_list()
    elif args.status:
        cmd_status()
    elif args.pdf:
        cmd_pdf(Path(args.pdf), district_name_override=args.name)
    elif args.do_import_force:
        cmd_import(force=True, district_filter=args.district, reason=args.reason or "")
    elif args.do_import:
        cmd_import(force=False, district_filter=args.district)
    elif args.all or args.district:
        cmd_process(args.district if args.district else None)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
