"""Wayback queue → wizard staging pipeline.

After the wayback worker fills wayback_queue.candidates_json with
high-confidence URL hits, this stager:
  1. Picks the next unstaged row with score ≥ MIN_DOWNLOAD_SCORE.
  2. Filters to CO districts (DE deferred until the wizard supports it).
  3. Downloads the PDF candidate from Wayback's id_-flagged URL.
  4. Runs multi-page content_verify (TOC-aware).
  5. Classifies kind (cba vs salary vs unknown).
  6. Submits to /api/admin/salary-wizard for Gemini extraction.
  7. Polls /api/admin/salary-wizard/job/{id} until done.
  8. POSTs result to /api/admin/salary-wizard/import as status='staged'.
  9. Marks the queue row staged_at=NOW().

Designed for slow APScheduler ticks (~2 PDFs per 15-min tick) so
Gemini doesn't bottleneck and Render's single thread can handle the
download + verify + extract concurrent with the queue drain.

The stager is idempotent at the row level — staged_at IS NOT NULL
short-circuits subsequent ticks. Failed rows record their reason in
staging_result so an admin can see why a candidate didn't make it.

Public entry: stage_next(db, max_pdfs=2, base_url=..., admin_key=...)
"""
from __future__ import annotations

import csv
import json
import logging
import os
import re
import time
import urllib.parse
from pathlib import Path
from typing import Any, Optional

import requests

logger = logging.getLogger("wayback_stager")

# Path to CO registry — districts in this CSV are eligible for staging
_CO_CSV = Path(__file__).resolve().parent.parent / "data" / "colorado_districts.csv"

# Score threshold — only stage candidates that scored at least this high
_MIN_STAGE_SCORE = 250

# Per-PDF timeouts
_DOWNLOAD_TIMEOUT_S = 60
_GEMINI_POLL_INTERVAL_S = 5
_GEMINI_POLL_MAX_S = 300


def _co_district_names() -> set[str]:
    """Return the set of CO district names from the registry — used to
    filter the queue to CO-only stagings."""
    out: set[str] = set()
    try:
        with _CO_CSV.open() as f:
            for row in csv.DictReader(f):
                name = (row.get("district") or "").strip()
                if name:
                    out.add(name)
    except FileNotFoundError:
        pass
    return out


def _classify_kind(url: str, title: str, snippet: str) -> str:
    """Best-effort classification: cba / salary / handbook / unknown."""
    text = f"{url} {title} {snippet}".lower()
    cba_kw = (
        "cba", "master agreement", "master_agreement", "negotiated agreement",
        "negotiated_agreement", "collective bargaining", "labor contract",
        "employment agreement",
    )
    handbook_kw = ("staff handbook", "employee handbook", "personnel handbook",
                   "staff_handbook", "employee_handbook", "personnel_handbook")
    salary_kw = (
        "salary schedule", "salary_schedule", "pay scale", "pay_scale",
        "salary grid", "compensation plan", "step and lane", "step_and_lane",
        "teacher pay", "teacher_pay", "certified salary",
    )
    if any(k in text for k in cba_kw):
        return "cba"
    if any(k in text for k in handbook_kw):
        return "handbook"
    if any(k in text for k in salary_kw):
        return "salary"
    return "unknown"


def _download_pdf(url: str, dest: Path) -> tuple[bool, str]:
    """Download `url` to `dest`. Returns (ok, reason)."""
    try:
        r = requests.get(url, timeout=_DOWNLOAD_TIMEOUT_S, stream=False, headers={
            "User-Agent": "OneBoard-K12-Stager/1.0",
        })
    except Exception as e:
        return False, f"download error: {type(e).__name__}: {str(e)[:80]}"
    if r.status_code != 200:
        return False, f"HTTP {r.status_code}"
    if not r.content.startswith(b"%PDF"):
        return False, "not a PDF (no %PDF header)"
    if len(r.content) < 5000:
        return False, f"too small ({len(r.content)} bytes)"
    if len(r.content) > 50_000_000:
        return False, f"too large ({len(r.content)} bytes)"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(r.content)
    return True, f"ok ({len(r.content)} bytes)"


def _post_pdf_to_wizard(
    pdf_path: Path,
    base_url: str,
    admin_key: str,
    *,
    kind: str,
) -> Optional[dict]:
    """Upload PDF to the wizard's salary-extract endpoint and poll until
    extraction completes. Returns the extraction result dict, or None
    on failure."""
    headers = {"X-Admin-Key": admin_key}
    endpoint = f"{base_url}/api/admin/salary-wizard"
    try:
        with pdf_path.open("rb") as f:
            r = requests.post(
                endpoint,
                headers=headers,
                files={"file": (pdf_path.name, f, "application/pdf")},
                timeout=120,
            )
    except Exception as e:
        logger.warning("wizard upload failed: %s", e)
        return None
    if r.status_code != 200:
        logger.warning("wizard upload returned %s: %s", r.status_code, r.text[:200])
        return None
    job_id = r.json().get("job_id", "")
    if not job_id:
        return None

    # Poll
    deadline = time.time() + _GEMINI_POLL_MAX_S
    while time.time() < deadline:
        time.sleep(_GEMINI_POLL_INTERVAL_S)
        try:
            j = requests.get(
                f"{endpoint}/job/{job_id}", headers=headers, timeout=20,
            )
        except Exception:
            continue
        if j.status_code != 200:
            continue
        data = j.json()
        status = data.get("status")
        if status in ("done", "complete"):
            return data.get("result")
        if status == "error":
            logger.warning("wizard extraction errored: %s", data.get("error", "")[:200])
            return None
    logger.warning("wizard extraction timed out after %ds", _GEMINI_POLL_MAX_S)
    return None


def _post_to_import(
    extraction_result: dict,
    district: str,
    school_year: str,
    base_url: str,
    admin_key: str,
    source_filename: str,
) -> tuple[bool, str]:
    """POST extracted result to /api/admin/salary-wizard/import as
    status='staged'. The wizard's normalization handles the school-year
    selection from year_schedules. Returns (ok, reason)."""
    schedule = extraction_result.get("schedule") or []
    rules = extraction_result.get("rules") or {}
    pdf_key = extraction_result.get("pdf_key", "")
    extraction_flags = extraction_result.get("extraction_flags") or {}

    # If multi-year, pick the entry matching school_year; else fall back
    year_schedules = extraction_result.get("year_schedules") or []
    for e in year_schedules:
        if e.get("school_year") == school_year:
            schedule = e.get("schedule") or schedule
            rules = e.get("rules") or rules
            extraction_flags = e.get("extraction_flags") or extraction_flags
            break

    if not schedule:
        return False, "no schedule in extraction result"

    # Inject pdf_key + source_url into rules so the import endpoint
    # persists them — pdf_key only at top-level was getting dropped on the
    # floor, leaving the wizard UI with no PDF to show. (Backfill 2026-05-02)
    rules = dict(rules or {})
    if pdf_key and not rules.get("cba_pdf_key"):
        rules["cba_pdf_key"] = pdf_key
    src_url = extraction_result.get("source_url") or ""
    if src_url and not rules.get("source_url"):
        rules["source_url"] = src_url

    body = {
        "district_name": district,
        "district_name_override": district,
        "school_year": school_year,
        "schedule": schedule,
        "rules": rules,
        "pdf_key": pdf_key,
        "source_file": source_filename,
        "extraction_flags": extraction_flags,
        "force_reason": "auto-staged from wayback queue",
    }
    try:
        r = requests.post(
            f"{base_url}/api/admin/salary-wizard/import",
            headers={"X-Admin-Key": admin_key, "Content-Type": "application/json"},
            json=body,
            timeout=120,
        )
    except Exception as e:
        return False, f"import POST error: {type(e).__name__}"
    if r.status_code not in (200, 201):
        return False, f"import returned {r.status_code}: {r.text[:200]}"
    return True, "imported as staged"


def _match_co_district(name: str, co_set: set[str]) -> Optional[str]:
    """Return the matching CO registry name, trying common variants.

    The wayback queue stores the name as it appeared in the registry,
    but some districts have drift (e.g. "Boulder Valley SD" in queue,
    "Boulder Valley School District" in salary_rules). Use the same
    variant logic as coverage_metric._name_variants.
    """
    if name in co_set:
        return name
    # Try common transformations
    for a, b in [
        (" School District", " SD"),
        (" School District", " Schools"),
        (" Schools", " School District"),
        (" SD", " School District"),
        (" SD", " Schools"),
        (" District", " School District"),
    ]:
        if a in name:
            v = name.replace(a, b)
            if v in co_set:
                return v
    return None


def _claim_next_row(db) -> Optional[dict]:
    """Atomically pick the next unstaged row with high-score CO candidates.

    Uses the same FOR UPDATE SKIP LOCKED pattern as the queue worker
    so concurrent stager ticks don't both pick the same row.
    """
    co_set = _co_district_names()
    if not co_set:
        return None

    sql = """
        WITH eligible AS (
            SELECT id, district, target_year, candidates_json
              FROM wayback_queue
             WHERE status = 'done'
               AND staged_at IS NULL
               AND candidate_count > 0
               AND candidates_json IS NOT NULL
             ORDER BY enqueued_at
             LIMIT 50
             FOR UPDATE SKIP LOCKED
        )
        SELECT id, district, target_year, candidates_json FROM eligible;
    """
    with db._cursor() as cur:
        cur.execute(sql)
        rows = cur.fetchall()

    for r in rows:
        district = r[1]
        co_match = _match_co_district(district, co_set)
        if not co_match:
            continue
        cands = r[3] or []
        if not isinstance(cands, list):
            continue
        top = sorted(
            (c for c in cands if isinstance(c, dict)),
            key=lambda c: int(c.get("score", 0) or 0),
            reverse=True,
        )
        top_passing = [c for c in top if int(c.get("score", 0) or 0) >= _MIN_STAGE_SCORE]
        if not top_passing:
            # Skip this row — no high-score candidate. Mark staged_at to
            # not re-pick it forever.
            with db._cursor() as cur2:
                cur2.execute(
                    """UPDATE wayback_queue SET staged_at = NOW(),
                              staging_result = 'skipped: no candidate >= MIN_STAGE_SCORE'
                       WHERE id = %s""",
                    (r[0],),
                )
            continue
        return {
            "id":           r[0],
            "district":     district,
            "co_match":     co_match,
            "target_year":  r[2],
            "top_candidate": top_passing[0],
        }

    return None


def _mark_done(db, row_id: int, result: str) -> None:
    with db._cursor() as cur:
        cur.execute(
            "UPDATE wayback_queue SET staged_at = NOW(), staging_result = %s WHERE id = %s",
            (result[:500], int(row_id)),
        )


def stage_one(
    db,
    *,
    base_url: str,
    admin_key: str,
    download_dir: Path,
) -> Optional[str]:
    """Stage the next eligible row. Returns a result string or None when
    nothing eligible was found."""
    row = _claim_next_row(db)
    if not row:
        return None

    district = row["co_match"]
    target_year = int(row["target_year"])
    school_year = f"{target_year}-{target_year + 1}"
    cand = row["top_candidate"]
    url = cand.get("url", "")
    title = cand.get("title", "")
    snippet = cand.get("snippet", "")
    score = int(cand.get("score", 0) or 0)
    kind = _classify_kind(url, title, snippet)

    logger.info(
        "[stager] %s/%s — score=%d kind=%s url=%s",
        district, school_year, score, kind, url[:80],
    )

    # Download
    safe_name = re.sub(r"[^\w-]+", "_", f"{district}_{school_year}")[:60]
    dest = download_dir / f"{safe_name}_{score}.pdf"
    ok, dl_reason = _download_pdf(url, dest)
    if not ok:
        result = f"download failed: {dl_reason}"
        _mark_done(db, row["id"], result)
        return result

    # Content-verify
    try:
        from artemis.utils.content_verify import verify_pdf_content
        # Map our kind to the verifier's two-class taxonomy
        verify_kind = "cba" if kind == "cba" else "salary"
        verdict, vreason = verify_pdf_content(dest, district, school_year, kind=verify_kind)
    except Exception as e:
        verdict = "UNCERTAIN"
        vreason = f"verify error: {e}"
    if verdict == "REJECT":
        result = f"verify REJECT: {vreason}"
        _mark_done(db, row["id"], result)
        try:
            dest.unlink()
        except OSError:
            pass
        return result

    # Wizard upload + Gemini extraction
    extraction = _post_pdf_to_wizard(dest, base_url, admin_key, kind=kind)
    if not extraction:
        result = f"wizard extraction failed for {kind}"
        _mark_done(db, row["id"], result)
        return result

    # Stash the Wayback URL on the extraction so _post_to_import can
    # forward it as rules.source_url. The wizard upload doesn't know
    # where the PDF came from on its own.
    extraction["source_url"] = url

    # Import as staged
    ok, imp_reason = _post_to_import(
        extraction, district, school_year, base_url, admin_key,
        source_filename=dest.name,
    )
    if not ok:
        result = f"import failed: {imp_reason}"
        _mark_done(db, row["id"], result)
        return result

    result = f"staged: kind={kind} verify={verdict} score={score}"
    _mark_done(db, row["id"], result)
    logger.info("[stager] DONE %s/%s — %s", district, school_year, result)
    return result


def stage_next(
    db,
    *,
    max_pdfs: int = 2,
    base_url: Optional[str] = None,
    admin_key: Optional[str] = None,
    download_dir: Optional[Path] = None,
) -> list[str]:
    """Process up to `max_pdfs` eligible rows. Returns per-row result strings.

    Designed to be called from APScheduler every ~15 min — caps Gemini
    invocations per tick so a slow run doesn't starve other scheduler jobs.
    """
    if base_url is None:
        base_url = os.environ.get("BASE_URL", "https://oneboardk12.com").rstrip("/")
    if admin_key is None:
        admin_key = os.environ.get("ADMIN_API_KEY", "")
    if not admin_key:
        return ["no ADMIN_API_KEY configured — staging disabled"]
    if download_dir is None:
        download_dir = Path("/tmp") / "wayback_stager"

    results: list[str] = []
    for _ in range(max(1, int(max_pdfs))):
        r = stage_one(db, base_url=base_url, admin_key=admin_key,
                      download_dir=download_dir)
        if r is None:
            break
        results.append(r)
    return results
