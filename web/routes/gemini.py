"""Gemini extraction API routes.

Extracted from web/app.py — no logic changes, just moved to its own module.

Endpoints:
  POST  /api/admin/salary-wizard
  GET   /api/admin/salary-wizard/job/{job_id}
  GET   /api/admin/salary-wizard/pdf/{pdf_key}
  GET   /api/admin/cba/pdf/{cba_pdf_key}
  POST  /api/admin/cba/store-pdf
  POST  /api/admin/salary-wizard/store-pdf
  POST  /api/admin/cba-rules-extract
  PATCH /api/admin/salary-wizard/district/{district_name}/source-url
"""
from __future__ import annotations

import hashlib
import logging
import os
import shutil
import uuid as _uuid

from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from utils.salary_utils import parse_filename_hint as _parse_filename_hint
from utils.tripwires import fire as tripwire_fire
from web.auth import require_admin
from web.routes.salary import CURRENT_SCHOOL_YEAR as _CURRENT_SCHOOL_YEAR
from web.services.gemini_extraction import (
    _audit_salary_rows,
    _build_rule_citations,
    _format_cba_notes,
    _run_cba_gemini,
    _run_salary_gemini,
)

logger = logging.getLogger("school_jobs_direct")

router = APIRouter()


def _get_app():
    """Late import to avoid circular dependency. Returns web.app module."""
    import web.app as _app
    return _app


# =============================================================================
# POST /api/admin/salary-wizard
# =============================================================================

@router.post("/api/admin/salary-wizard")
async def salary_wizard_extract(
    request: Request,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    _: None = Depends(require_admin),
):
    """Upload a salary schedule PDF, start async Gemini extraction, return {job_id}."""
    if not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported.")

    pdf_bytes = await file.read()
    if len(pdf_bytes) > 20 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="PDF must be under 20 MB.")

    # Reject oversized PDFs to prevent unbounded Gemini API costs
    try:
        from pypdf import PdfReader
        import io
        page_count = len(PdfReader(io.BytesIO(pdf_bytes)).pages)
        if page_count > 200:
            raise HTTPException(status_code=413, detail=f"PDF has {page_count} pages (max 200). Upload the salary schedule only, not the full handbook.")
    except HTTPException:
        raise
    except Exception:
        pass  # If page count fails, allow upload — Gemini handles it

    # Persist the PDF so the audit UI can link directly to pay-relevant pages.
    pdf_key = hashlib.md5(pdf_bytes).hexdigest()
    pdf_storage_path = _get_app()._WIZARD_PDF_DIR / f"{pdf_key}.pdf"
    if not pdf_storage_path.exists():
        free = shutil.disk_usage(pdf_storage_path.parent).free
        if free < len(pdf_bytes) + 200 * 1024 * 1024:  # keep 200MB buffer
            raise HTTPException(status_code=507, detail="Server storage is nearly full.")
        pdf_storage_path.write_bytes(pdf_bytes)
    sidecar_path = _get_app()._WIZARD_PDF_DIR / f"{pdf_key}.raw.txt"

    filename = file.filename
    await run_in_threadpool(_get_app().db.store_salary_pdf, pdf_key, pdf_bytes, filename)
    job_id = _uuid.uuid4().hex[:10]
    tracker = _get_app().job_tracker
    tracker.create(job_id, "extract", {"status": "running", "progress": "\U0001f4e4 Uploading to Gemini\u2026", "result": None, "error": None})

    async def _run():
        try:
            job = tracker.get_ref(job_id)

            def _cb(msg: str):
                job["progress"] = msg

            raw = await run_in_threadpool(_run_salary_gemini, pdf_bytes, filename, sidecar_path, _cb)

            job["progress"] = "\U0001f3c1 Wrapping up\u2026"

            district_name = raw.get("district_name", "").strip()
            year_entries = raw.get("years") or []
            all_years = [e.get("school_year", "") for e in year_entries if e.get("school_year")]

            fn_district, fn_year = _parse_filename_hint(filename)
            fn_match_method = "none"
            if fn_district:
                normalized, fn_match_method = _get_app()._normalize_district_name_with_method(fn_district)
                district_name = normalized or fn_district
                logger.info(
                    "Filename hint: district=%r → normalized=%r (method=%s), year=%r",
                    fn_district, district_name, fn_match_method, fn_year,
                )

            # Auto-alias: only for high-confidence matches. Fuzzy matches have
            # caused alias pollution (e.g. "Adams County School District 14"
            # fuzzy-matching "Douglas County School District" via shared
            # stop-words). Admin can hand-curate via /api/admin/salary-aliases.
            gemini_name = raw.get("district_name", "").strip()
            if (gemini_name and district_name and gemini_name.lower() != district_name.lower()
                    and fn_match_method in ("alias", "salary_db_exact", "districts_db_exact", "substring")):
                from web.utils.salary_names import _SALARY_NAME_ALIASES
                alias_key = gemini_name.strip().lower()
                if alias_key not in _SALARY_NAME_ALIASES:
                    from web.routes.salary_wizard import _persist_alias_to_file
                    _SALARY_NAME_ALIASES[alias_key] = district_name
                    _persist_alias_to_file(alias_key, district_name)
                    logger.info(
                        "Auto-created alias from Gemini extraction: %r → %r (method=%s)",
                        alias_key, district_name, fn_match_method,
                    )

            region = ""
            try:
                with _get_app().db._cursor() as _cur:
                    _cur.execute("SELECT region FROM districts WHERE LOWER(name) = LOWER(%s)", (district_name,))
                    _row = _cur.fetchone()
                    if _row:
                        region = _row[0] or ""
            except Exception as exc:
                # Non-fatal: region defaults to "" but salary audit rules may be wrong
                logger.warning("Failed to load district region for %s: %s", district_name, exc)

            overrides = {}
            if district_name:
                try:
                    overrides = await run_in_threadpool(_get_app().db.get_audit_overrides, district_name)
                except Exception as exc:
                    # Non-fatal: overrides default to {} but salary adjustments will be skipped
                    logger.warning("Failed to load audit overrides for %s: %s", district_name, exc)

            def _build_year(entry: dict) -> dict:
                sy = entry.get("school_year", "")
                rows: list[dict] = []
                for item in (entry.get("schedule") or []):
                    try:
                        if isinstance(item, list) and len(item) >= 3:
                            exp_yr, edu_lane, sal_amt = item[0], item[1], item[2]
                        elif isinstance(item, dict):
                            exp_yr = item["experience_years"]
                            edu_lane = item["education_lane"]
                            sal_amt = item["salary_amount"]
                        else:
                            continue
                        rows.append({
                            "district_name": district_name,
                            "school_year": sy,
                            "experience_years": int(exp_yr),
                            "education_lane": _get_app()._normalize_lane_name(str(edu_lane)),
                            "salary_amount": int(sal_amt),
                        })
                    except (KeyError, ValueError, TypeError, IndexError):
                        pass
                rules = {"max_entry_experience": None, "stipends": {}, "notes": ""}
                raw_flags = entry.get("extraction_flags") or {}
                extraction_flags = {
                    "salary_table_pages": [int(p) for p in (raw_flags.get("salary_table_pages") or []) if str(p).isdigit()],
                    "employee_classification": str(raw_flags.get("employee_classification") or "").strip(),
                    "document_status": str(raw_flags.get("document_status") or "Unknown").strip(),
                    "effective_date": str(raw_flags.get("effective_date") or "").strip(),
                    "board_approval_date": str(raw_flags.get("board_approval_date") or "").strip(),
                    "confidence": str(raw_flags.get("confidence") or "high").strip(),
                    "concerns": str(raw_flags.get("concerns") or "").strip(),
                }
                return {
                    "school_year": sy,
                    "schedule": rows,
                    "rules": rules,
                    "audit": _audit_salary_rows(rows, region=region, overrides=overrides),
                    "extraction_flags": extraction_flags,
                }

            year_schedules = [_build_year(e) for e in year_entries]

            total_rows = sum(len(y.get("schedule") or []) for y in year_schedules)
            if total_rows == 0:
                tripwire_fire(
                    "pdf_extraction_empty",
                    f"Gemini PDF extraction returned 0 rows for {filename!r} (district: {district_name or 'unknown'})",
                    min_interval_s=3600,
                )

            primary = None
            if fn_year:
                primary = next((y for y in year_schedules if y["school_year"] == fn_year), None)
                if primary is None and year_schedules:
                    stub = dict(year_schedules[-1]) if year_schedules else {"schedule": [], "rules": {}, "audit": {}, "extraction_flags": {}}
                    stub["school_year"] = fn_year
                    year_schedules.append(stub)
                    primary = stub
            if primary is None:
                primary = next((y for y in year_schedules if y["school_year"] == _CURRENT_SCHOOL_YEAR), None)
            if primary is None and year_schedules:
                primary = year_schedules[-1]
            primary = primary or {"school_year": "", "schedule": [], "rules": {}, "audit": {}, "extraction_flags": {}}

            job["status"] = "done"
            job["result"] = {
                "district_name": district_name,
                "school_year": primary["school_year"],
                "all_years": all_years,
                "schedule": primary["schedule"],
                "rules": primary["rules"],
                "extraction_flags": primary["extraction_flags"],
                "pdf_key": pdf_key,
                "source_file": filename,
                "audit": primary["audit"],
                "year_schedules": year_schedules,
            }
            tracker.flush(job_id)
        except Exception as exc:
            logger.error("Gemini salary extraction failed: %s", exc)
            job["status"] = "error"
            job["error"] = str(exc)
            tracker.flush(job_id)

    background_tasks.add_task(_run)
    return JSONResponse({"job_id": job_id})


# =============================================================================
# GET /api/admin/salary-wizard/job/{job_id}
# =============================================================================

@router.get("/api/admin/salary-wizard/job/{job_id}")
async def salary_wizard_job_status(job_id: str, request: Request, _: None = Depends(require_admin)):
    """Poll the status of an async salary extraction job."""
    tracker = _get_app().job_tracker
    job = tracker.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    tracker.flush(job_id)
    return JSONResponse(job)


# =============================================================================
# GET /api/admin/salary-wizard/pdf/{pdf_key}
# =============================================================================

@router.get("/api/admin/salary-wizard/pdf/{pdf_key}")
async def salary_wizard_serve_pdf(
    pdf_key: str,
    request: Request,
    key: str = Query(None),
):
    """Serve a previously-uploaded salary schedule PDF by its MD5 key.

    Accepts the admin key from either the X-Admin-Key header (preferred) or
    the ?key= query parameter (needed for browser <a href> links that open
    PDFs in a new tab — browsers cannot set custom headers on anchor navigation).
    """
    import secrets as _secrets
    provided_key = request.headers.get("x-admin-key", "") or (key or "")
    admin_api_key = os.environ.get("ADMIN_API_KEY", "")
    if not admin_api_key or not _secrets.compare_digest(provided_key, admin_api_key):
        raise HTTPException(status_code=403, detail="Invalid admin key.")

    # Sanitise key — only hex chars allowed
    if not all(c in "0123456789abcdef" for c in pdf_key.lower()) or len(pdf_key) != 32:
        raise HTTPException(status_code=400, detail="Invalid PDF key.")

    import io
    pdf_path = _get_app()._WIZARD_PDF_DIR / f"{pdf_key}.pdf"
    pdf_bytes: bytes | None = None
    if pdf_path.exists():
        try:
            pdf_bytes = pdf_path.read_bytes()
        except OSError as exc:
            logger.warning("Disk read failed for %s, falling back to DB: %s", pdf_path, exc)
    if pdf_bytes is None:
        row = await run_in_threadpool(_get_app().db.get_salary_pdf, pdf_key)
        if not row:
            raise HTTPException(status_code=404, detail="PDF not found. Re-upload the file.")
        pdf_bytes = row[0]
        try:
            pdf_path.write_bytes(pdf_bytes)
        except OSError as exc:
            logger.warning("Disk cache write failed for %s, serving from memory: %s", pdf_path, exc)

    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f"inline; filename={pdf_key}.pdf",
            "Content-Length": str(len(pdf_bytes)),
        },
    )


# =============================================================================
# GET /api/admin/cba/pdf/{cba_pdf_key}
# =============================================================================

@router.get("/api/admin/cba/pdf/{cba_pdf_key}")
async def cba_serve_pdf(
    cba_pdf_key: str,
    request: Request,
    key: str = Query(None),
):
    """Serve a stored CBA PDF by its MD5 key."""
    import secrets as _secrets
    provided_key = request.headers.get("x-admin-key", "") or (key or "")
    admin_api_key = os.environ.get("ADMIN_API_KEY", "")
    if not admin_api_key or not _secrets.compare_digest(provided_key, admin_api_key):
        raise HTTPException(status_code=403, detail="Invalid admin key.")
    if not all(c in "0123456789abcdef" for c in cba_pdf_key.lower()) or len(cba_pdf_key) != 32:
        raise HTTPException(status_code=400, detail="Invalid PDF key.")
    import io
    pdf_path = _get_app()._WIZARD_PDF_DIR / f"cba_{cba_pdf_key}.pdf"
    pdf_bytes: bytes | None = None
    if pdf_path.exists():
        try:
            pdf_bytes = pdf_path.read_bytes()
        except OSError as exc:
            logger.warning("Disk read failed for %s, falling back to DB: %s", pdf_path, exc)
    if pdf_bytes is None:
        row = await run_in_threadpool(_get_app().db.get_cba_pdf, cba_pdf_key)
        if not row:
            raise HTTPException(status_code=404, detail="CBA PDF not found. Re-upload the file.")
        pdf_bytes = row[0]
        try:
            pdf_path.write_bytes(pdf_bytes)
        except OSError as exc:
            logger.warning("Disk cache write failed for %s, serving from memory: %s", pdf_path, exc)

    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f"inline; filename=cba_{cba_pdf_key}.pdf",
            "Content-Length": str(len(pdf_bytes)),
        },
    )


# =============================================================================
# POST /api/admin/cba/store-pdf
# =============================================================================

@router.post("/api/admin/cba/store-pdf")
async def cba_store_pdf(
    request: Request,
    file: UploadFile = File(...),
    _: None = Depends(require_admin),
):
    """Store a CBA PDF for later reference without running Gemini extraction.

    Returns the cba_pdf_key which can be used to view:
      /api/admin/cba/pdf/{cba_pdf_key}
    """
    if not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported.")
    pdf_bytes = await file.read()
    if len(pdf_bytes) > 50 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="PDF must be under 50 MB.")
    cba_pdf_key = hashlib.md5(pdf_bytes).hexdigest()
    pdf_path = _get_app()._WIZARD_PDF_DIR / f"cba_{cba_pdf_key}.pdf"
    if not pdf_path.exists():
        pdf_path.write_bytes(pdf_bytes)
    await run_in_threadpool(_get_app().db.store_cba_pdf, cba_pdf_key, pdf_bytes, file.filename)
    logger.info("Stored CBA PDF %s (%d bytes) as key %s", file.filename, len(pdf_bytes), cba_pdf_key)
    return JSONResponse({
        "cba_pdf_key": cba_pdf_key,
        "url": f"/api/admin/cba/pdf/{cba_pdf_key}",
        "filename": file.filename,
    })


# =============================================================================
# POST /api/admin/salary-wizard/store-pdf
# =============================================================================

@router.post("/api/admin/salary-wizard/store-pdf")
async def salary_wizard_store_pdf(
    request: Request,
    file: UploadFile = File(...),
    _: None = Depends(require_admin),
):
    """Store a PDF for later reference without running Gemini extraction.

    Returns the pdf_key which can be used to build a source_url:
      /api/admin/salary-wizard/pdf/{pdf_key}
    """
    if not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported.")
    pdf_bytes = await file.read()
    if len(pdf_bytes) > 50 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="PDF must be under 50 MB.")
    pdf_key = hashlib.md5(pdf_bytes).hexdigest()
    pdf_path = _get_app()._WIZARD_PDF_DIR / f"{pdf_key}.pdf"
    if not pdf_path.exists():
        pdf_path.write_bytes(pdf_bytes)
    await run_in_threadpool(_get_app().db.store_salary_pdf, pdf_key, pdf_bytes, file.filename)
    logger.info("Stored PDF %s (%d bytes) as key %s", file.filename, len(pdf_bytes), pdf_key)
    return JSONResponse({
        "pdf_key": pdf_key,
        "url": f"/api/admin/salary-wizard/pdf/{pdf_key}",
        "filename": file.filename,
    })


# =============================================================================
# POST /api/admin/cba-rules-extract
# =============================================================================

@router.post("/api/admin/cba-rules-extract")
async def cba_rules_extract(
    request: Request,
    file: UploadFile = File(...),
    _: None = Depends(require_admin),
):
    """Upload a CBA PDF, extract rules with citations via Gemini."""
    if not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported.")

    pdf_bytes = await file.read()
    if len(pdf_bytes) > 50 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="PDF must be under 50 MB.")

    # Persist the CBA PDF to disk (same bucket as salary PDFs)
    cba_pdf_key = hashlib.md5(pdf_bytes).hexdigest()
    cba_pdf_path = _get_app()._WIZARD_PDF_DIR / f"cba_{cba_pdf_key}.pdf"
    if not cba_pdf_path.exists():
        cba_pdf_path.write_bytes(pdf_bytes)
    await run_in_threadpool(_get_app().db.store_cba_pdf, cba_pdf_key, pdf_bytes, file.filename)

    try:
        raw = await run_in_threadpool(_run_cba_gemini, pdf_bytes, file.filename)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("CBA Gemini extraction failed: %s", exc)
        raise HTTPException(status_code=500, detail="CBA extraction failed.")

    formatted_notes = _format_cba_notes(raw)
    rule_citations = _build_rule_citations(raw.get("rules") or {})

    if not (raw.get("rules") or {}) or not rule_citations:
        tripwire_fire(
            "cba_extraction_empty",
            f"Gemini CBA extraction returned no rules/citations for {file.filename!r}",
            min_interval_s=3600,
        )

    return JSONResponse({
        "meta": raw.get("meta") or {},
        "rules": raw.get("rules") or {},
        "extraction_confidence": raw.get("extraction_confidence") or {},
        "formatted_notes": formatted_notes,
        "cba_pdf_key": cba_pdf_key,
        "rule_citations": rule_citations,
    })


# =============================================================================
# PATCH /api/admin/salary-wizard/district/{district_name}/source-url
# =============================================================================

@router.patch("/api/admin/salary-wizard/district/{district_name}/source-url")
async def salary_wizard_patch_source_url(district_name: str, request: Request, _: None = Depends(require_admin)):
    """Update only the source_url for a district+year without touching other rules fields."""
    district_name = _get_app()._normalize_district_name(district_name) or district_name
    body = await request.json()
    school_year = (body.get("school_year") or "").strip()
    source_url = (body.get("source_url") or "").strip()
    if not school_year:
        raise HTTPException(status_code=400, detail="school_year is required.")
    try:
        await run_in_threadpool(_get_app().db.update_source_url, district_name, school_year, source_url)
    except Exception as exc:
        logger.error("patch_source_url failed for %s %s: %s", district_name, school_year, exc)
        raise HTTPException(status_code=500, detail="Failed to update source URL.")
    logger.info("Source URL patched for %s %s", district_name, school_year)
    return JSONResponse({"ok": True, "district_name": district_name, "school_year": school_year})
