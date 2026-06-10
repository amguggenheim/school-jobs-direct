"""Artemis → wizard staging adapter.

After Artemis finishes its acquire/score/download phases, this module pushes
CONFIRMED salary/CBA PDFs to the OneBoard wizard import endpoints so they
land as `salary_rules.status='staged'` in the DB for human review.

Design rationale (see project_batch_extraction_to_staging.md):
  - Staging is HITL-safe — staged rows don't serve to the public calculator
    and surface in the admin review queue.
  - We never overwrite live data: pre_flight() refuses any (district, year)
    where status is already 'active' or 'archived'.
  - Re-staging an existing 'staged' row is fine — wizard import is UPSERT.

Endpoint sequence (proven by /tmp/upload_staged.py 2026-04-29):
  1. CBA   → POST /api/admin/cba-rules-extract     (synchronous)
  2. Salary → POST /api/admin/salary-wizard         (async; returns job_id)
              GET  /api/admin/salary-wizard/job/{job_id}  (poll until done)
  3. Import → POST /api/admin/salary-wizard/import  (with merged salary+CBA)

Critical quirks captured here:
  - The wizard's "Source Files" panel reads `salary_rules.source_url`, NOT
    `salary_history.pdf_key`. We MUST set source_url=/api/admin/salary-wizard/pdf/{key}
    in the import body.
  - CBA Gemini returns nested `{v, c}` dicts for typed columns
    (max_entry_experience). The salary import endpoint expects a flat int
    for those. We merge ONLY non-conflicting nested keys (longevity_notes,
    experience_to_step, etc.) into extra_rules — never overwrite the
    salary-extraction's flat top-level rule values with CBA nested dicts.
  - The salary wizard polling status is `"done"` (server-side); accept
    `"complete"` too for forward-compat.
  - Gemini AI rate limit is 10 req/min/IP. Sleep ~6s between extractions.
"""
from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Optional

import requests

from artemis.utils import pdf_validator

logger = logging.getLogger("artemis")


# Statuses that indicate live data we MUST NOT overwrite.
_PROTECTED_STATUSES = ("active", "archived")

# CBA-derived rule keys that go into extra_rules JSONB. None of these are
# typed columns on salary_rules, so they're safe to merge in even when CBA
# Gemini returns nested {v, c} citation dicts.
_CBA_EXTRA_RULE_KEYS = (
    "longevity_notes",
    "longevity_bonuses",
    "hard_to_fill_max_experience",
    "further_incentives_notes",
    "experience_to_step",
    "lane_advancement_note",
    "cola_applied",
    "placement_guarantee",
    "compensation_addons",
    "no_cba",
)

# Polite delay between Gemini calls so we don't trip the AI tier rate limit
# (10 req/min/IP). 6s gives ~10/min headroom for retries.
_GEMINI_PAUSE_S = 6.0

# Salary wizard polling — server target completion is ~30-90s for typical
# PDFs, so 240s with 2s polling = 120 attempts.
_POLL_INTERVAL_S = 2.0
_POLL_MAX_ATTEMPTS = 120


def pre_flight(db_url: str, district: str, school_year: str) -> bool:
    """Return True iff staging this (district, year) is safe.

    Refuses if `salary_rules.status` is already 'active' or 'archived' —
    those are live data we won't overwrite. Accepts: no row at all, or
    'staged'/'trashed' status (re-staging is idempotent via UPSERT).

    Connection-on-demand: opens + closes a psycopg2 connection per call so
    callers don't have to manage pooling. If `db_url` is empty, returns
    True (caller already opted out of pre-flight).
    """
    if not db_url:
        return True
    try:
        import psycopg2
    except ImportError:
        logger.warning("psycopg2 not available — cannot run pre-flight, refusing to stage")
        return False

    try:
        conn = psycopg2.connect(db_url)
    except Exception as exc:
        logger.warning("pre_flight: connect failed (%s) — refusing to stage", exc)
        return False

    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT status FROM salary_rules WHERE district_name=%s AND school_year=%s",
                (district, school_year),
            )
            row = cur.fetchone()
        if row and row[0] in _PROTECTED_STATUSES:
            logger.info(
                "[%s %s] pre_flight: existing status=%s — refusing to overwrite",
                district, school_year, row[0],
            )
            return False
        return True
    finally:
        conn.close()


def _post_cba_extract(
    pdf_path: Path, base_url: str, headers: dict, timeout: int = 300
) -> Optional[dict]:
    """Run CBA PDF through Gemini extraction. Returns the raw JSON or None."""
    logger.info("[CBA] extracting %s via Gemini", pdf_path.name)
    try:
        with pdf_path.open("rb") as f:
            resp = requests.post(
                f"{base_url}/api/admin/cba-rules-extract",
                headers=headers,
                files={"file": (pdf_path.name, f, "application/pdf")},
                timeout=timeout,
            )
    except Exception as exc:
        logger.warning("[CBA] request failed: %s", exc)
        return None

    if resp.status_code != 200:
        logger.warning("[CBA] HTTP %s: %s", resp.status_code, resp.text[:200])
        return None

    data = resp.json()
    logger.info(
        "[CBA] cba_pdf_key=%s rules_keys=%s",
        (data.get("cba_pdf_key") or "")[:10],
        list((data.get("rules") or {}).keys())[:6],
    )
    return data


def _post_salary_extract(
    pdf_path: Path, base_url: str, headers: dict
) -> Optional[dict]:
    """Upload salary PDF, poll until extraction completes. Returns the result dict."""
    logger.info("[SAL] uploading %s for Gemini extraction", pdf_path.name)
    try:
        with pdf_path.open("rb") as f:
            resp = requests.post(
                f"{base_url}/api/admin/salary-wizard",
                headers=headers,
                files={"file": (pdf_path.name, f, "application/pdf")},
                timeout=120,
            )
    except Exception as exc:
        logger.warning("[SAL] request failed: %s", exc)
        return None

    if resp.status_code != 200:
        logger.warning("[SAL] HTTP %s: %s", resp.status_code, resp.text[:200])
        return None

    job_id = resp.json().get("job_id")
    if not job_id:
        logger.warning("[SAL] no job_id in response")
        return None

    logger.info("[SAL] job_id=%s, polling", job_id)
    for attempt in range(_POLL_MAX_ATTEMPTS):
        time.sleep(_POLL_INTERVAL_S)
        try:
            r = requests.get(
                f"{base_url}/api/admin/salary-wizard/job/{job_id}",
                headers=headers, timeout=30,
            )
        except Exception as exc:
            logger.debug("[SAL] poll attempt %d errored: %s", attempt, exc)
            continue
        if r.status_code != 200:
            continue
        j = r.json()
        status = j.get("status")
        # Server uses "done"; accept "complete" too for forward-compat.
        if status in ("done", "complete"):
            logger.info("[SAL] complete after %ds", attempt * int(_POLL_INTERVAL_S))
            return j.get("result")
        if status == "error":
            logger.warning("[SAL] job error: %s", str(j.get("error") or "")[:200])
            return None
    logger.warning("[SAL] timeout after %ds", int(_POLL_MAX_ATTEMPTS * _POLL_INTERVAL_S))
    return None


def _find_year_entry(salary_result: dict, target_year: str) -> Optional[dict]:
    """Find the year_schedules entry that matches target_year.

    Falls back to the flattened primary year (top-level fields) if there's
    no exact match, or if the result has only one year. Returns None when
    no schedule data was extracted.
    """
    year_schedules = salary_result.get("year_schedules") or []
    for e in year_schedules:
        if e.get("school_year") == target_year:
            return e
    if salary_result.get("school_year") == target_year:
        return {
            "school_year": target_year,
            "schedule": salary_result.get("schedule") or [],
            "rules": salary_result.get("rules") or {},
            "extraction_flags": salary_result.get("extraction_flags") or {},
        }
    if len(year_schedules) == 1:
        return year_schedules[0]
    if year_schedules:
        logger.warning(
            "no exact year match for %s; have %s — using first",
            target_year, [e.get("school_year") for e in year_schedules],
        )
        return year_schedules[0]
    if salary_result.get("schedule"):
        return {
            "school_year": salary_result.get("school_year") or target_year,
            "schedule": salary_result.get("schedule"),
            "rules": salary_result.get("rules") or {},
            "extraction_flags": salary_result.get("extraction_flags") or {},
        }
    return None


def _build_import_body(
    district: str,
    school_year: str,
    salary_result: dict,
    cba_data: Optional[dict],
    salary_filename: str,
) -> Optional[dict]:
    """Construct the request body for /api/admin/salary-wizard/import.

    Merges CBA rules into extra_rules (NOT top-level rules, where typed
    columns would break on nested {v, c} citations) and sets source_url
    so the wizard's "Source Files" panel can render the View PDF link.
    Returns None if the salary extraction has no usable schedule rows.
    """
    entry = _find_year_entry(salary_result, school_year)
    if not entry:
        return None

    schedule = entry.get("schedule") or []
    if not schedule:
        return None

    rules_in = entry.get("rules") or {}
    extraction_flags = entry.get("extraction_flags") or {}
    pdf_key = salary_result.get("pdf_key", "")

    merged_rules = dict(rules_in)
    if cba_data:
        merged_rules["cba_pdf_key"] = cba_data.get("cba_pdf_key", "")
        merged_rules["rule_citations"] = cba_data.get("rule_citations") or {}
        cba_rules = cba_data.get("rules") or {}
        for k in _CBA_EXTRA_RULE_KEYS:
            if k in cba_rules and cba_rules[k] is not None and k not in merged_rules:
                merged_rules[k] = cba_rules[k]

    if pdf_key:
        merged_rules["source_url"] = f"/api/admin/salary-wizard/pdf/{pdf_key}"

    return {
        "district_name": district,
        "district_name_override": district,
        "school_year": school_year,
        "schedule": schedule,
        "rules": merged_rules,
        "pdf_key": pdf_key,
        "source_file": salary_filename,
        "extraction_flags": extraction_flags,
        "force_reason": "",
    }


def _post_import(body: dict, base_url: str, headers: dict) -> Optional[dict]:
    """POST the merged extraction to the wizard import endpoint.

    Returns the response JSON on success, None on failure.
    """
    h = dict(headers)
    h["Content-Type"] = "application/json"
    try:
        resp = requests.post(
            f"{base_url}/api/admin/salary-wizard/import",
            headers=h, json=body, timeout=120,
        )
    except Exception as exc:
        logger.warning("[IMP] request failed: %s", exc)
        return None
    if resp.status_code not in (200, 201):
        logger.warning("[IMP] HTTP %s: %s", resp.status_code, resp.text[:300])
        return None
    return resp.json()


def stage_pdf(
    salary_pdf_path: Optional[Path],
    cba_pdf_path: Optional[Path],
    district: str,
    school_year: str,
    base_url: str,
    admin_key: str,
    db_url: Optional[str] = None,
) -> dict:
    """Stage one (district, year) combo to the wizard.

    Pairs salary + CBA when both are present for the same combo. The salary
    PDF is the driver — without one we can't run the import (it requires
    a schedule). A CBA-only combo is recorded as 'skipped' for now since
    the wizard import endpoint requires schedule rows; the user can store
    the CBA via /api/admin/cba/store-pdf separately.

    Args:
        salary_pdf_path: path to salary schedule PDF, or None.
        cba_pdf_path: path to CBA PDF, or None.
        district: canonical district name.
        school_year: e.g. "2024-2025".
        base_url: e.g. "https://oneboardk12.com".
        admin_key: admin API key for the wizard endpoints.
        db_url: optional Postgres connection string for pre-flight. When
            provided, refuses to stage if status is active/archived. Pass
            empty/None to skip pre-flight (e.g. tests).

    Returns:
        {"status": "staged"|"skipped"|"failed", "reason": str, "row_id": int|None}
        row_id is reserved for future use; currently always None.
    """
    if not salary_pdf_path and not cba_pdf_path:
        return {"status": "skipped", "reason": "no PDFs supplied", "row_id": None}

    if db_url and not pre_flight(db_url, district, school_year):
        return {
            "status": "skipped",
            "reason": "status=active|archived (refuses to overwrite live data)",
            "row_id": None,
        }

    if not salary_pdf_path:
        # CBA-only: wizard import requires a schedule, so we just store the
        # blob via the dedicated endpoint and let the user pair it manually.
        if not cba_pdf_path or not cba_pdf_path.exists():
            return {"status": "skipped", "reason": "CBA file missing", "row_id": None}
        logger.info("[%s %s] CBA-only — storing blob (no salary to pair with)",
                    district, school_year)
        headers = {"X-Admin-Key": admin_key}
        try:
            with cba_pdf_path.open("rb") as f:
                resp = requests.post(
                    f"{base_url}/api/admin/cba/store-pdf",
                    headers=headers,
                    files={"file": (cba_pdf_path.name, f, "application/pdf")},
                    timeout=120,
                )
        except Exception as exc:
            return {"status": "failed", "reason": f"CBA store request: {exc}", "row_id": None}
        if resp.status_code != 200:
            return {
                "status": "failed",
                "reason": f"CBA store HTTP {resp.status_code}",
                "row_id": None,
            }
        return {
            "status": "skipped",
            "reason": "cba-only stored (no salary schedule to import)",
            "row_id": None,
        }

    if not salary_pdf_path.exists():
        return {"status": "skipped", "reason": "salary file missing", "row_id": None}

    headers = {"X-Admin-Key": admin_key}

    cba_data = None
    if cba_pdf_path and cba_pdf_path.exists():
        cba_data = _post_cba_extract(cba_pdf_path, base_url, headers)
        # CBA failure is non-fatal — we still try the salary import without
        # the CBA-derived rules. Pause to respect Gemini rate limit either way.
        time.sleep(_GEMINI_PAUSE_S)

    salary_result = _post_salary_extract(salary_pdf_path, base_url, headers)
    if not salary_result:
        return {"status": "failed", "reason": "salary extraction failed", "row_id": None}

    body = _build_import_body(
        district, school_year, salary_result, cba_data, salary_pdf_path.name,
    )
    if not body:
        return {
            "status": "failed",
            "reason": "no schedule rows extracted",
            "row_id": None,
        }

    # Post-import validation: check for common extraction errors
    validation_errors = pdf_validator.validate_salary_schedule(
        body.get("schedule") or [],
        district=district,
    )
    if validation_errors:
        pdf_validator.log_validation_result(
            district, salary_pdf_path.name, validation_errors, status="validation_failed"
        )
        return {
            "status": "failed",
            "reason": f"validation failed: {validation_errors[0]} (and {len(validation_errors)-1} more)"
            if len(validation_errors) > 1
            else f"validation failed: {validation_errors[0]}",
            "row_id": None,
        }

    pdf_validator.log_validation_result(
        district, salary_pdf_path.name, [], status="validation_passed"
    )

    result = _post_import(body, base_url, headers)
    if not result:
        return {"status": "failed", "reason": "wizard import failed", "row_id": None}

    final_status = result.get("status") or "staged"
    return {
        "status": "staged" if final_status in ("staged", "active", "archived") else "failed",
        "reason": f"imported as {final_status} ({result.get('imported', 0)} rows)",
        "row_id": None,
    }


# ---------------------------------------------------------------------------
# Manifest grouping — find what artemis just downloaded for staging
# ---------------------------------------------------------------------------

def _classify_kind(filename: str) -> str:
    """Return 'cba' or 'salary' based on filename (built by build_filename())."""
    f = filename.lower()
    if f.startswith("cba ") or " cba " in f or "cba_" in f.split("_", 1)[0]:
        return "cba"
    if "negotiated" in f or "agreement" in f or "bargaining" in f or "contract" in f:
        return "cba"
    return "salary"


def group_downloads_for_staging(
    manifest_path: Path,
    vault_root: Path,
    district_filter: Optional[str] = None,
) -> list[dict]:
    """Read the manifest CSV and group recent downloads by (district, school_year).

    Pairs salary + CBA PDFs that share a (district, year). Filters to today's
    download_date so we don't re-stage every PDF in the vault on every run.

    Returns a list of dicts:
      [{"district": str, "school_year": str,
        "salary_path": Path|None, "cba_path": Path|None}, ...]
    """
    import csv
    from collections import defaultdict
    from datetime import date

    if not manifest_path.exists():
        return []

    today = date.today().isoformat()
    by_combo: dict[tuple, dict] = defaultdict(
        lambda: {"salary_path": None, "cba_path": None}
    )

    from artemis.utils import safe_slug
    with open(manifest_path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if row.get("download_date") != today:
                continue
            district = (row.get("district") or "").strip()
            if not district:
                continue
            if district_filter and district != district_filter:
                continue
            filename = (row.get("filename") or "").strip()
            if not filename:
                continue
            source = (row.get("source") or "").strip()
            pdf_path = vault_root / safe_slug(district) / source / filename
            if not pdf_path.exists():
                continue
            year = _extract_year_from_filename(filename)
            if not year:
                continue
            kind = _classify_kind(filename)
            key = (district, year)
            slot = by_combo[key]
            # First-write-wins per slot (manifest order = download order).
            if kind == "salary" and slot["salary_path"] is None:
                slot["salary_path"] = pdf_path
            elif kind == "cba" and slot["cba_path"] is None:
                slot["cba_path"] = pdf_path

    return [
        {"district": d, "school_year": y, **paths}
        for (d, y), paths in by_combo.items()
    ]


def _extract_year_from_filename(filename: str) -> str:
    """Pull a 'YYYY-YYYY' or single 'YYYY' year from a filename. Returns ''."""
    import re
    m = re.search(r"(20\d\d)[\-_](20\d\d)", filename)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    m = re.search(r"(20\d\d)\b", filename)
    if m:
        y = int(m.group(1))
        return f"{y}-{y + 1}"
    return ""


def stage_downloads(
    manifest_path: Path,
    vault_root: Path,
    base_url: str,
    admin_key: str,
    db_url: Optional[str] = None,
    district_filter: Optional[str] = None,
) -> list[dict]:
    """Top-level: group today's downloads and stage each combo.

    Returns a list of per-combo verdicts:
      [{"district": str, "school_year": str, "status": str, "reason": str}, ...]
    """
    combos = group_downloads_for_staging(manifest_path, vault_root, district_filter)
    if not combos:
        logger.info("Stage phase: no combos to stage from today's downloads")
        return []

    logger.info("Stage phase: %d (district, year) combos to process", len(combos))
    verdicts: list[dict] = []
    for c in combos:
        district = c["district"]
        year = c["school_year"]
        logger.info("=== Staging %s %s ===", district, year)
        verdict = stage_pdf(
            c["salary_path"], c["cba_path"],
            district, year, base_url, admin_key, db_url=db_url,
        )
        verdicts.append({
            "district": district,
            "school_year": year,
            **verdict,
        })
        logger.info(
            "[%s %s] verdict=%s — %s",
            district, year, verdict["status"], verdict["reason"],
        )
        # Pause between combos so we stay under the Gemini rate limit
        # even if the previous combo went very fast.
        time.sleep(_GEMINI_PAUSE_S)
    return verdicts
