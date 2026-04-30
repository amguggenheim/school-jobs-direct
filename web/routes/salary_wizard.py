"""Salary Wizard admin API routes.

Extracted from web/app.py — no logic changes, just moved to its own module.

Endpoints:
  GET    /api/admin/salary-source-urls
  GET    /api/admin/proxy-pdf
  POST   /api/admin/salary-wizard/import
  GET    /api/admin/salary-wizard/district/{name}
  POST   .../clear-audit
  DELETE .../clear-audit
  DELETE /api/admin/salary-wizard/district/{name}
  PATCH  .../rules
  POST   /api/admin/salary-wizard/rename-district
  PATCH  .../rename-lane
  GET    /api/admin/salary-history/{name}
  DELETE /api/admin/salary-history/{id}
  POST   .../verify-override
  DELETE .../verify-override
  GET    /api/admin/salary-coverage
"""
from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from utils.salary_utils import lane_sort_key as _lane_sort_key
from web.auth import require_admin, require_admin_only
from web.services.gemini_extraction import _annotate_salary_rows, _audit_salary_rows
from web.utils.salary_names import _SALARY_NAME_ALIASES

logger = logging.getLogger("school_jobs_direct")

router = APIRouter()


def _get_app():
    """Late import to avoid circular dependency. Returns web.app module."""
    import web.app as _app
    return _app


# ── Alias CRUD endpoints ──────────────────────────────────────────────────


@router.get("/api/admin/salary-aliases")
async def get_salary_aliases(request: Request, _: None = Depends(require_admin)):
    """Return the current district name alias dict."""
    return JSONResponse({"aliases": dict(_SALARY_NAME_ALIASES)})


@router.post("/api/admin/salary-aliases")
async def add_salary_alias(request: Request, _: None = Depends(require_admin)):
    """Add a district name alias. Persists to salary_names.py on disk."""
    body = await request.json()
    alias = (body.get("alias") or "").strip().lower()
    canonical = (body.get("canonical") or "").strip()
    if not alias or not canonical:
        raise HTTPException(status_code=400, detail="Both alias and canonical are required.")
    _SALARY_NAME_ALIASES[alias] = canonical
    await run_in_threadpool(_persist_alias_to_db, alias, canonical)
    logger.info("Alias added: %r → %r", alias, canonical)
    return JSONResponse({"ok": True})


@router.delete("/api/admin/salary-aliases")
async def delete_salary_alias(request: Request, _: None = Depends(require_admin)):
    """Remove a district name alias. Removes from salary_names.py on disk."""
    body = await request.json()
    alias = (body.get("alias") or "").strip().lower()
    if not alias:
        raise HTTPException(status_code=400, detail="alias is required.")
    if alias not in _SALARY_NAME_ALIASES:
        raise HTTPException(status_code=404, detail=f"Alias '{alias}' not found.")
    del _SALARY_NAME_ALIASES[alias]
    await run_in_threadpool(_remove_alias_from_db, alias)
    logger.info("Alias removed: %r", alias)
    return JSONResponse({"ok": True})


def _persist_alias_to_db(alias: str, canonical: str):
    """Save alias to database so it survives deploys (Render ephemeral filesystem)."""
    try:
        db = _get_app().db
        with db._cursor() as cur:
            cur.execute(
                """INSERT INTO district_aliases (alias, canonical)
                   VALUES (%s, %s)
                   ON CONFLICT (alias) DO UPDATE SET canonical = EXCLUDED.canonical""",
                (alias, canonical),
            )
    except Exception as exc:
        logger.error("Failed to persist alias to DB: %s", exc)


def _remove_alias_from_db(alias: str):
    """Remove alias from database."""
    try:
        db = _get_app().db
        with db._cursor() as cur:
            cur.execute("DELETE FROM district_aliases WHERE alias = %s", (alias,))
    except Exception as exc:
        logger.error("Failed to remove alias from DB: %s", exc)


def _load_aliases_from_db():
    """Load all DB-stored aliases into the in-memory dict on startup."""
    try:
        db = _get_app().db
        with db._cursor() as cur:
            cur.execute("SELECT alias, canonical FROM district_aliases")
            rows = cur.fetchall()
        for alias, canonical in rows:
            if alias not in _SALARY_NAME_ALIASES:
                _SALARY_NAME_ALIASES[alias] = canonical
        if rows:
            logger.info("Loaded %d aliases from database", len(rows))
    except Exception as exc:
        logger.warning("Could not load aliases from DB (table may not exist yet): %s", exc)


# Keep backward compat names
def _persist_alias_to_file(alias: str, canonical: str):
    _persist_alias_to_db(alias, canonical)

def _remove_alias_from_file(alias: str):
    _remove_alias_from_db(alias)


@router.get("/api/admin/salary-source-urls")
async def salary_source_urls(request: Request, _: None = Depends(require_admin)):
    """Return all stored source URLs keyed by district_name → list of {school_year, source_url}."""
    try:
        rows = await run_in_threadpool(_get_app().db.get_source_urls)
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Internal server error.")
    # Group by district
    by_district: dict = {}
    for r in rows:
        by_district.setdefault(r["district_name"], []).append({
            "school_year": r["school_year"],
            "source_url": r["source_url"],
        })
    return JSONResponse({"source_urls": by_district})


@router.get("/api/admin/proxy-pdf")
async def proxy_pdf(url: str, request: Request, _: None = Depends(require_admin)):
    """Fetch a remote PDF and stream it back as a download.

    Used by the admin hunt results UI so PDFs can be saved locally without
    the browser CORS-blocking cross-origin PDF fetches.
    Only PDFs are proxied (Content-Type or first bytes must be application/pdf).
    """

    import urllib.parse as _urlparse
    import socket
    from ipaddress import ip_address

    parsed = _urlparse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="Only http/https URLs are supported")

    # Block SSRF to private/internal networks
    hostname = parsed.hostname or ""
    try:
        resolved = socket.getaddrinfo(hostname, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
        for _, _, _, _, addr in resolved:
            ip = ip_address(addr[0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast:
                raise HTTPException(status_code=403, detail="Private/internal addresses are not allowed")
    except socket.gaierror:
        raise HTTPException(status_code=400, detail="Could not resolve hostname")

    import requests as _req
    try:
        resp = _req.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; OneBoard/1.0)"},
            timeout=30,
            stream=True,
        )
        resp.raise_for_status()
    except Exception as exc:
        logger.error("proxy_pdf fetch failed for %s: %s", url, exc, exc_info=True)
        raise HTTPException(status_code=502, detail="Failed to fetch URL")

    content_type = resp.headers.get("Content-Type", "").lower()
    raw = resp.content

    # Verify it's actually a PDF (Content-Type or magic bytes %PDF-)
    is_pdf_ct = "pdf" in content_type
    is_pdf_magic = raw[:4] == b"%PDF"
    if not (is_pdf_ct or is_pdf_magic):
        raise HTTPException(status_code=415, detail="Remote resource is not a PDF")

    # Derive a sensible filename from the URL path
    path_part = parsed.path.rstrip("/").split("/")[-1]
    import urllib.parse as _up
    filename = _up.unquote(path_part) or "document.pdf"
    if not filename.lower().endswith(".pdf"):
        filename += ".pdf"
    # Strip unsafe chars
    import re as _re
    filename = _re.sub(r'[^\w.\-]', '_', filename)[:120]

    from fastapi.responses import Response as _Resp
    return _Resp(
        content=raw,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/api/admin/salary-wizard/import")
async def salary_wizard_import(
    request: Request,
    _: None = Depends(require_admin),
):
    """Import extracted salary data into the database."""
    app = _get_app()
    db = app.db

    body = await request.json()
    # district_name_override is set by the editable name field in the admin UI;
    # fall back to the Gemini-extracted name, then normalize both against districts table.
    raw_name = (body.get("district_name_override") or body.get("district_name") or "").strip()
    # Reject placeholder names that aren't real districts
    if not raw_name or raw_name.upper() in ("N/A", "NA", "UNKNOWN", "TBD"):
        raise HTTPException(status_code=400, detail=f"Invalid district name: '{raw_name}'. Please set the district name before importing.")
    district_name, match_method = app._normalize_district_name_with_method(raw_name)
    district_name = district_name or raw_name
    if district_name != raw_name:
        logger.info("District name normalized: %r → %r (method=%s)", raw_name, district_name, match_method)
        # Auto-create alias ONLY for high-confidence matches (exact / substring).
        # Fuzzy matches have produced bad aliases like
        # "adams county school district 14" → "Douglas County School District".
        # Admin can still hand-curate aliases via /api/admin/salary-aliases.
        alias_key = raw_name.strip().lower()
        is_high_confidence = match_method in ("alias", "salary_db_exact", "districts_db_exact", "substring")
        if (is_high_confidence and alias_key not in _SALARY_NAME_ALIASES
                and len(alias_key) >= 8 and alias_key != district_name.lower()):
            _SALARY_NAME_ALIASES[alias_key] = district_name
            _persist_alias_to_file(alias_key, district_name)
            logger.info("Auto-created alias: %r → %r (method=%s)", alias_key, district_name, match_method)
        elif not is_high_confidence:
            logger.info(
                "Skipping auto-alias for low-confidence match (method=%s): %r → %r",
                match_method, alias_key, district_name,
            )
    school_year = body.get("school_year", "").strip()
    schedule = body.get("schedule", [])
    rules = body.get("rules") or {}
    source_file = (body.get("source_file") or rules.get("source_file") or "").strip()
    pdf_key = body.get("pdf_key", "").strip()
    extraction_flags = body.get("extraction_flags") or rules.get("extraction_flags") or {}
    effective_date = (extraction_flags.get("effective_date") or "").strip()
    pay_model = str(rules.get("pay_model") or "standard").strip().lower() or "standard"
    force_reason = body.get("force_reason", "").strip()
    extra_rules = {
        "longevity_notes": rules.get("longevity_notes") or "",
        "longevity_bonuses": rules.get("longevity_bonuses") or [],
        "lane_advancement_note": rules.get("lane_advancement_note") or "",
        "cola_applied": rules.get("cola_applied") or "",
        "placement_guarantee": rules.get("placement_guarantee") or "",
        "compensation_addons": rules.get("compensation_addons") or {},
        "cba_pdf_key": rules.get("cba_pdf_key") or "",
        "rule_citations": rules.get("rule_citations") or {},
        "hard_to_fill_max_experience": rules.get("hard_to_fill_max_experience"),
        "further_incentives_notes": rules.get("further_incentives_notes") or "",
        "experience_to_step": rules.get("experience_to_step") or [],
        "no_cba": bool(rules.get("no_cba", False)),
    }

    if not district_name or not schedule:
        raise HTTPException(status_code=400, detail="district_name and schedule are required.")

    # Ensure every schedule row carries the (possibly normalized) district name
    # and normalize lane names (e.g. "MA+0" → "MA", "Bachelors" → "BA")
    for row in schedule:
        row["district_name"] = district_name
        if row.get("education_lane"):
            row["education_lane"] = app._normalize_lane_name(row["education_lane"])

    # ── Live re-audit gate ────────────────────────────────────────────────────
    # Import the audit function fresh every request (script not loaded as module at startup)
    try:
        import sys as _sys
        from pathlib import Path as _Path
        _sys.path.insert(0, str(_Path(__file__).parent.parent.parent / "scripts"))
        from wizard import (
            audit_district as _audit_district,
            _outlier_check as _outlier_check_fn,
            _check_yoy as _check_yoy_fn,
        )
    except ImportError as _ie:
        logger.error("Could not import audit_district from wizard: %s", _ie)
        _audit_district = None  # type: ignore
        _outlier_check_fn = None  # type: ignore
        _check_yoy_fn = None  # type: ignore

    live_issues: list[str] = []
    if _audit_district:
        live_audit = _audit_district(schedule, rules, extraction_flags)
        live_issues = live_audit.get("issues", [])

        # Cross-district outlier check (BA + MA, IQR-based, returns list)
        if _outlier_check_fn:
            try:
                outlier_msgs = await run_in_threadpool(_outlier_check_fn, schedule, db)
                if outlier_msgs:
                    live_issues.extend(outlier_msgs)
            except Exception as exc:
                logger.warning("Outlier check failed for %s: %s", district_name, exc)

        # YoY continuity check
        if _check_yoy_fn:
            try:
                prior = await run_in_threadpool(
                    db.get_prior_year_entry_salary, district_name, school_year
                )
                if prior and schedule:
                    entry_step = min(r["experience_years"] for r in schedule)
                    curr_ba = next(
                        (r["salary_amount"] for r in schedule
                         if r["education_lane"].upper().startswith("BA")
                         and r["experience_years"] == entry_step),
                        None,
                    )
                    if curr_ba:
                        yoy_msg = _check_yoy_fn(curr_ba, prior)
                        if yoy_msg:
                            live_issues.append(yoy_msg)
            except Exception as exc:
                logger.warning("YoY check failed for %s: %s", district_name, exc)

        if live_issues:
            logger.warning(
                "Salary Wizard: importing %s with %d audit issue(s): %s",
                district_name, len(live_issues), "; ".join(live_issues)
            )

    # Save a versioned snapshot of the CURRENT data before overwriting it.
    # This preserves history for YoY salary trend analysis.
    try:
        existing_rows = await run_in_threadpool(
            db.get_salary_schedule, district_name
        )
        existing_rules_row = await run_in_threadpool(
            db.get_salary_rules, district_name
        )
        if existing_rows:
            await run_in_threadpool(
                db.save_salary_history_snapshot,
                district_name,
                existing_rules_row.get("school_year", school_year) if existing_rules_row else school_year,
                existing_rows,
                existing_rules_row or {},
                pdf_key,
            )
    except Exception as exc:
        logger.warning("Could not save salary history snapshot for %s: %s", district_name, exc)

    # Read existing status BEFORE any writes so we can preserve it
    pre_existing_status = None
    try:
        pre_existing = await run_in_threadpool(db.get_salary_rules, district_name, school_year)
        if pre_existing:
            pre_existing_status = pre_existing.get("status")
    except Exception:
        pass

    try:
        sched_count = await run_in_threadpool(
            db.replace_salary_schedule, district_name, school_year, schedule
        )
    except Exception as exc:
        logger.error("Failed to replace salary schedule for %s: %s", district_name, exc)
        raise HTTPException(status_code=500, detail="Failed to import salary schedule.")

    if rules:
        stipends = rules.get("stipends") or {}
        source_url = (rules.get("source_url") or "").strip()
        # pdf_key present → this is a PDF import; preserve existing manually-entered rules.
        # No pdf_key → this is a manual save from the detail view; write all fields.
        is_pdf_import = bool(body.get("pdf_key"))
        try:
            if is_pdf_import:
                existing_rules = await run_in_threadpool(
                    db.get_salary_rules, district_name, school_year
                )
            else:
                existing_rules = None

            if is_pdf_import and existing_rules:
                # Re-import of existing data: only update technical/extraction metadata,
                # leave manually-entered fields (notes, stipends, max_entry_experience,
                # pay_model, etc.) untouched.
                await run_in_threadpool(
                    db.update_salary_rules_technical,
                    district_name,
                    school_year,
                    source_file,
                    extraction_flags,
                    effective_date,
                )
            else:
                await run_in_threadpool(
                    db.upsert_salary_rules,
                    district_name,
                    school_year,
                    rules.get("max_entry_experience"),
                    rules.get("notes") or "",
                    stipends,
                    None,
                    source_file,
                    extraction_flags,
                    extra_rules,
                    force_reason,
                    effective_date,
                    pay_model,
                    source_url,
                    bool(rules.get("is_non_union", False)),
                )
        except Exception as exc:
            logger.error("Failed to upsert salary rules for %s: %s", district_name, exc)
            raise HTTPException(status_code=500, detail="Salary rules save failed.")

    # Prune overrides whose lane_step key no longer exists in the new schedule
    try:
        valid_keys = [
            f"{row['education_lane']}_{row['experience_years']}"
            for row in schedule
        ]
        pruned = await run_in_threadpool(db.prune_audit_overrides, district_name, valid_keys)
        if pruned:
            logger.info("Pruned %d orphaned audit overrides for %s", pruned, district_name)
    except Exception as exc:
        logger.warning("Could not prune audit overrides for %s: %s", district_name, exc)

    # Preserve existing status (read BEFORE writes above); only brand-new imports land in "staged".
    final_status = pre_existing_status if pre_existing_status and pre_existing_status != "trashed" else "staged"
    try:
        await run_in_threadpool(db.set_salary_status, district_name, school_year, final_status)
    except Exception as exc:
        logger.warning("Could not set %s status for %s: %s", final_status, district_name, exc)

    _coverage_cache["data"] = None  # invalidate coverage cache
    logger.info("Salary Wizard: imported %d rows for %s (%s) → %s", sched_count, district_name, school_year, final_status)
    return JSONResponse({
        "imported": sched_count,
        "district_name": district_name,
        "school_year": school_year,
        "audit_issues": live_issues,
        "status": final_status,
    })


@router.get("/api/admin/salary-wizard/district/{district_name}")
async def salary_wizard_get_district(
    district_name: str,
    request: Request,
    school_year: Optional[str] = Query(None),
    _: None = Depends(require_admin),
):
    """Return the full annotated salary grid for one district (for the visual auditor)."""
    app = _get_app()
    db = app.db
    original_name = district_name
    district_name = app._normalize_district_name(district_name) or district_name

    try:
        data = await run_in_threadpool(db.get_district_salary_full, district_name, school_year)
    except Exception as exc:
        logger.error("get_district_salary_full failed for %s: %s", district_name, exc)
        raise HTTPException(status_code=500, detail="Internal server error.")

    # If normalized name found nothing, try original name as fallback
    if not data["schedule"] and district_name != original_name:
        try:
            data = await run_in_threadpool(db.get_district_salary_full, original_name, school_year)
            if data["schedule"]:
                district_name = original_name
        except Exception:
            pass

    if not data["schedule"]:
        raise HTTPException(status_code=404, detail=f"No salary data found for '{district_name}'.")

    overrides = data["overrides"]
    annotated = _annotate_salary_rows(data["schedule"], overrides)

    lanes = sorted(set(r["education_lane"] for r in annotated), key=_lane_sort_key)
    experiences = sorted(set(r["experience_years"] for r in annotated))
    school_year = annotated[0]["school_year"] if annotated else ""

    error_count = sum(1 for r in annotated if r["validation"]["status"] == "error")
    warning_count = sum(1 for r in annotated if r["validation"]["status"] == "warning")
    verified_count = sum(1 for r in annotated if r["validation"]["status"] == "verified")

    return JSONResponse({
        "district_name": district_name,
        "school_year": school_year,
        "max_school_year": data.get("max_school_year", school_year),
        "schedule": annotated,
        "lanes": lanes,
        "experiences": experiences,
        "rules": data["rules"],
        "overrides": overrides,
        "audit_cleared_at": (overrides or {}).get("audit_cleared_at"),
        "audit_summary": {
            "status": "NEEDS_REVIEW" if error_count > 0 else "OK",
            "error_count": error_count,
            "warning_count": warning_count,
            "verified_count": verified_count,
        },
    })


@router.post("/api/admin/salary-wizard/district/{district_name}/clear-audit")
async def salary_wizard_clear_audit(
    district_name: str,
    request: Request,
    school_year: str = Query(...),
    _: None = Depends(require_admin),
):
    """Mark the audit as manually cleared for this district+year."""
    app = _get_app()
    district_name = app._normalize_district_name(district_name) or district_name
    try:
        await run_in_threadpool(app.db.set_audit_cleared, district_name, school_year, True)
        app._response_cache.pop("salary_districts", None)
        _coverage_cache["data"] = None
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Internal server error.")
    return JSONResponse({"ok": True})


@router.delete("/api/admin/salary-wizard/district/{district_name}/clear-audit")
async def salary_wizard_unset_audit_cleared(
    district_name: str,
    request: Request,
    school_year: str = Query(...),
    _: None = Depends(require_admin),
):
    """Remove the manual audit-cleared flag for this district+year."""
    app = _get_app()
    district_name = app._normalize_district_name(district_name) or district_name
    try:
        await run_in_threadpool(app.db.set_audit_cleared, district_name, school_year, False)
        app._response_cache.pop("salary_districts", None)
        _coverage_cache["data"] = None
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Internal server error.")
    return JSONResponse({"ok": True})


@router.delete("/api/admin/salary-wizard/district/{district_name}")
async def salary_wizard_delete_district(
    district_name: str,
    request: Request,
    school_year: Optional[str] = Query(None),
    permanent: bool = Query(False),
    _: None = Depends(require_admin_only),
):
    """Soft-delete (trash) salary data for a district, or permanently delete if permanent=true."""
    app = _get_app()
    db = app.db
    district_name = app._normalize_district_name(district_name) or district_name

    if permanent:
        try:
            if school_year:
                counts = await run_in_threadpool(db.wipe_district_year_salary_data, district_name, school_year)
            else:
                counts = await run_in_threadpool(db.wipe_district_salary_data, district_name)
        except Exception as exc:
            logger.error("wipe salary data failed for %s: %s", district_name, exc)
            raise HTTPException(status_code=500, detail="Internal server error.")
        logger.info("Permanently deleted salary data for %s %s: %s", district_name, school_year or "all years", counts)
        return JSONResponse({"ok": True, "deleted": counts, "district_name": district_name, "school_year": school_year})

    # Soft-delete: move to trash
    if not school_year:
        raise HTTPException(status_code=400, detail="school_year is required for soft-delete")
    try:
        await run_in_threadpool(db.set_salary_status, district_name, school_year, "trashed")
    except Exception as exc:
        logger.error("trash salary data failed for %s: %s", district_name, exc)
        raise HTTPException(status_code=500, detail="Internal server error.")
    logger.info("Trashed salary data for %s %s", district_name, school_year)
    return JSONResponse({"ok": True, "trashed": True, "district_name": district_name, "school_year": school_year})


@router.patch("/api/admin/salary-wizard/district/{district_name}/rules")
async def salary_wizard_patch_rules(district_name: str, request: Request, _: None = Depends(require_admin)):
    """Update salary rules for a district without touching the schedule rows."""
    app = _get_app()
    db = app.db
    body = await request.json()
    school_year = body.get("school_year", "").strip()

    def _pv(k, v):
        """Parse stipend value: float for _pct keys, int for flat amounts."""
        try:
            s = str(v).strip().replace(",", "")
            if not s:
                return None
            return float(s) if k.endswith("_pct") else int(s)
        except (ValueError, TypeError):
            return None

    # Normalize district name
    district_name = app._normalize_district_name(district_name) or district_name

    # Load existing rules so we only overwrite fields the UI actually manages
    existing = await run_in_threadpool(db.get_salary_rules, district_name, school_year) or {}

    rules = body.get("rules") or {}
    stipends = {k: _pv(k, v) for k, v in (rules.get("stipends") or {}).items() if _pv(k, v) is not None}
    extra_rules = {
        "longevity_notes": rules.get("longevity_notes") or "",
        "longevity_bonuses": rules.get("longevity_bonuses") or [],
        "lane_advancement_note": rules.get("lane_advancement_note") or "",
        "cola_applied": rules.get("cola_applied") or "",
        "placement_guarantee": rules.get("placement_guarantee") or "",
        "compensation_addons": rules.get("compensation_addons") or {},
        "cba_pdf_key": rules.get("cba_pdf_key") or "",
        "rule_citations": rules.get("rule_citations") or {},
        "hard_to_fill_max_experience": rules.get("hard_to_fill_max_experience"),
        "further_incentives_notes": rules.get("further_incentives_notes") or "",
        "experience_to_step": rules.get("experience_to_step") or [],
        "no_cba": bool(rules.get("no_cba", False)),
    }
    source_url = (rules.get("source_url") or "").strip()
    try:
        await run_in_threadpool(
            db.upsert_salary_rules,
            district_name,
            school_year,
            _pv("max_entry_experience", rules.get("max_entry_experience")),
            rules.get("notes") or "",
            stipends,
            existing.get("lane_definitions"),
            existing.get("source_file", ""),
            existing.get("extraction_flags", {}),
            extra_rules,
            existing.get("force_import_note", ""),
            existing.get("effective_date", ""),
            existing.get("pay_model", "standard"),
            source_url,
            bool(rules.get("is_non_union", False)),
        )
    except Exception as exc:
        logger.error("patch_rules failed for %s: %s", district_name, exc)
        raise HTTPException(status_code=500, detail="Internal server error.")

    logger.info("Rules patched for %s", district_name)
    return JSONResponse({"ok": True, "district_name": district_name})


@router.post("/api/admin/salary-wizard/rename-district")
async def salary_wizard_rename_district(request: Request, _: None = Depends(require_admin)):
    """Rename a district across all salary tables (schedules, rules, history)."""
    body = await request.json()
    old_name = (body.get("old_name") or "").strip()
    new_name = (body.get("new_name") or "").strip()
    if not old_name or not new_name:
        raise HTTPException(status_code=400, detail="old_name and new_name are required.")
    if old_name == new_name:
        raise HTTPException(status_code=400, detail="old_name and new_name are the same.")

    db = _get_app().db

    def _do_rename():
        with db.transaction() as cur:
            # Capture source status before any changes
            cur.execute(
                "SELECT status FROM salary_rules WHERE district_name = %s ORDER BY updated_at DESC LIMIT 1",
                (old_name,),
            )
            source_row = cur.fetchone()
            source_status = source_row[0] if source_row else "staged"

            # Merge schedules: move non-conflicting rows from source, keep target's existing data
            cur.execute(
                """UPDATE salary_schedules SET district_name = %s
                   WHERE district_name = %s
                   AND (experience_years, education_lane, school_year) NOT IN (
                       SELECT experience_years, education_lane, school_year
                       FROM salary_schedules WHERE district_name = %s
                   )""",
                (new_name, old_name, new_name),
            )
            sched = cur.rowcount
            cur.execute("DELETE FROM salary_schedules WHERE district_name = %s", (old_name,))

            # Merge rules: move non-conflicting years from source, keep target's existing rules
            cur.execute(
                """UPDATE salary_rules SET district_name = %s
                   WHERE district_name = %s
                   AND school_year NOT IN (
                       SELECT school_year FROM salary_rules WHERE district_name = %s
                   )""",
                (new_name, old_name, new_name),
            )
            rules = cur.rowcount
            cur.execute("DELETE FROM salary_rules WHERE district_name = %s", (old_name,))

            # If source had a meaningful status, apply it
            if source_status and source_status not in ("trashed",):
                cur.execute("UPDATE salary_rules SET status = %s WHERE district_name = %s", (source_status, new_name))

            # Move all history
            cur.execute("UPDATE salary_history SET district_name = %s WHERE district_name = %s", (new_name, old_name))
            hist = cur.rowcount

            # Districts table — keep target if it exists
            cur.execute("DELETE FROM districts WHERE name = %s", (old_name,))
            dists = cur.rowcount

            # Merge jobs
            cur.execute("UPDATE jobs SET district = %s WHERE district = %s", (new_name, old_name))
            jobs = cur.rowcount
        return {"schedules_merged": sched, "rules_merged": rules, "history_moved": hist, "districts": dists, "jobs": jobs}

    try:
        counts = await run_in_threadpool(_do_rename)
    except Exception as exc:
        logger.error("rename_district failed %r → %r: %s", old_name, new_name, exc)
        raise HTTPException(status_code=500, detail="Internal server error.")

    logger.info("District renamed: %r → %r  (%s)", old_name, new_name, counts)
    return JSONResponse({"ok": True, "old_name": old_name, "new_name": new_name, "updated": counts})


@router.patch("/api/admin/salary-wizard/district/{district_name}/rename-lane")
async def salary_wizard_rename_lane(district_name: str, request: Request, _: None = Depends(require_admin)):
    """Rename an education lane for a specific district+year."""
    district_name = _get_app()._normalize_district_name(district_name) or district_name
    body = await request.json()
    school_year = (body.get("school_year") or "").strip()
    old_lane = (body.get("old_lane") or "").strip()
    new_lane = (body.get("new_lane") or "").strip()

    if not old_lane or not new_lane:
        raise HTTPException(status_code=400, detail="old_lane and new_lane are required.")
    if old_lane == new_lane:
        raise HTTPException(status_code=400, detail="old_lane and new_lane are the same.")

    try:
        rows = await run_in_threadpool(
            _get_app().db.rename_salary_lane, district_name, school_year, old_lane, new_lane
        )
    except Exception as exc:
        logger.error("rename_lane failed %r → %r for %s: %s", old_lane, new_lane, district_name, exc)
        raise HTTPException(status_code=500, detail="Internal server error.")

    logger.info("Lane renamed: %s %s  %r → %r  (%d rows)", district_name, school_year, old_lane, new_lane, rows)
    return JSONResponse({"ok": True, "rows_updated": rows, "old_lane": old_lane, "new_lane": new_lane})


@router.patch("/api/admin/salary-wizard/district/{district_name}/change-year")
async def salary_wizard_change_year(district_name: str, request: Request, _: None = Depends(require_admin)):
    """Rename the school year of a salary schedule (move to new year, delete old)."""
    district_name = _get_app()._normalize_district_name(district_name) or district_name
    body = await request.json()
    old_school_year = (body.get("old_school_year") or "").strip()
    new_school_year = (body.get("new_school_year") or "").strip()

    if not old_school_year or not new_school_year:
        raise HTTPException(status_code=400, detail="old_school_year and new_school_year are required.")
    if old_school_year == new_school_year:
        raise HTTPException(status_code=400, detail="Years are the same.")

    try:
        # Copy schedule to new year (same rows, different school_year)
        rows = await run_in_threadpool(
            _get_app().db.copy_salary_schedule, district_name, old_school_year, new_school_year
        )
    except Exception as exc:
        logger.error("change_year failed %s: %s → %s: %s", district_name, old_school_year, new_school_year, exc)
        raise HTTPException(status_code=500, detail="Internal server error.")

    logger.info("Year changed: %s  %r → %r  (%d rows copied)", district_name, old_school_year, new_school_year, rows)
    return JSONResponse({"ok": True, "rows_copied": rows, "old_school_year": old_school_year, "new_school_year": new_school_year})


@router.get("/api/admin/salary-history/{district_name}")
async def salary_history_list(
    district_name: str,
    request: Request,
    _: None = Depends(require_admin),
    school_year: Optional[str] = None,
):
    """List version snapshots for a district, optionally filtered by school_year."""

    try:
        snapshots = await run_in_threadpool(_get_app().db.get_salary_history_snapshots, district_name, school_year)
    except Exception as exc:
        logger.error("get_salary_history_snapshots failed for %s: %s", district_name, exc)
        raise HTTPException(status_code=500, detail="Internal server error.")

    return JSONResponse({"district_name": district_name, "snapshots": snapshots})


@router.delete("/api/admin/salary-history/{snapshot_id}")
async def salary_history_delete(
    snapshot_id: int,
    request: Request,
    _: None = Depends(require_admin),
):
    """Delete one version snapshot from salary_history by id."""

    try:
        deleted = await run_in_threadpool(_get_app().db.delete_salary_history_snapshot, snapshot_id)
    except Exception as exc:
        logger.error("delete_salary_history_snapshot failed for id %s: %s", snapshot_id, exc)
        raise HTTPException(status_code=500, detail="Internal server error.")

    if not deleted:
        raise HTTPException(status_code=404, detail=f"Snapshot {snapshot_id} not found.")

    logger.info("Deleted salary history snapshot id=%s", snapshot_id)
    return JSONResponse({"ok": True, "snapshot_id": snapshot_id})


@router.post("/api/admin/salary-history/{snapshot_id}/restore")
async def salary_history_restore(
    snapshot_id: int,
    request: Request,
    _: None = Depends(require_admin),
):
    """Restore a district's salary data from a history snapshot."""
    db = _get_app().db

    snapshot = await run_in_threadpool(db.get_salary_history_snapshot, snapshot_id)
    if not snapshot:
        raise HTTPException(status_code=404, detail=f"Snapshot {snapshot_id} not found.")

    district_name = snapshot["district_name"]
    school_year = snapshot["school_year"]
    schedule = snapshot["schedule"]
    rules = snapshot["rules"]

    if not schedule:
        raise HTTPException(status_code=400, detail="Snapshot contains no schedule data.")

    # Save current data as a snapshot before overwriting (same as import does)
    try:
        existing_rows = await run_in_threadpool(db.get_salary_schedule, district_name)
        if existing_rows:
            existing_rules_row = await run_in_threadpool(db.get_salary_rules, district_name)
            await run_in_threadpool(
                db.save_salary_history_snapshot,
                district_name,
                school_year,
                existing_rows,
                existing_rules_row or {},
                "",
            )
    except Exception as exc:
        logger.warning("Could not save pre-restore snapshot for %s: %s", district_name, exc)

    try:
        sched_count = await run_in_threadpool(
            db.replace_salary_schedule, district_name, school_year, schedule
        )
    except Exception as exc:
        logger.error("Failed to restore salary schedule for %s from snapshot %s: %s", district_name, snapshot_id, exc)
        raise HTTPException(status_code=500, detail="Failed to restore snapshot.")

    # Restore rules if present
    if rules:
        try:
            await run_in_threadpool(
                db.upsert_salary_rules,
                district_name,
                school_year,
                max_entry_experience=rules.get("max_entry_experience"),
                notes=rules.get("notes", ""),
                stipends=rules.get("stipends"),
                lane_definitions=rules.get("lane_definitions"),
                source_file=rules.get("source_file", ""),
                extraction_flags=rules.get("extraction_flags"),
                extra_rules={k: rules[k] for k in (
                    "longevity_notes", "longevity_bonuses", "lane_advancement_note",
                    "cola_applied", "placement_guarantee", "compensation_addons",
                    "cba_pdf_key", "rule_citations", "hard_to_fill_max_experience",
                    "further_incentives_notes", "experience_to_step",
                ) if k in rules},
                effective_date=rules.get("effective_date", ""),
                pay_model=rules.get("pay_model", "standard"),
                source_url=rules.get("source_url", ""),
                is_non_union=rules.get("is_non_union", False),
            )
        except Exception as exc:
            logger.warning("Could not restore rules for %s: %s", district_name, exc)

    logger.info("Restored salary schedule for %s from snapshot %s (%d rows)", district_name, snapshot_id, sched_count)
    return JSONResponse({"ok": True, "district_name": district_name, "school_year": school_year, "rows_restored": sched_count})


@router.post("/api/admin/salary-wizard/verify-override")
async def salary_wizard_set_override(
    request: Request,
    _: None = Depends(require_admin),
):
    """Mark a specific lane+step cell as manually verified, silencing audit flags for it."""
    app = _get_app()
    body = await request.json()
    district_name = (body.get("district_name", "").strip())
    district_name = app._normalize_district_name(district_name) or district_name
    lane = body.get("lane", "").strip()
    step = body.get("step")
    note = body.get("note", "").strip()

    if not district_name or not lane or step is None:
        raise HTTPException(status_code=400, detail="district_name, lane, and step are required.")

    try:
        step_int = int(step)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="step must be an integer.")

    try:
        await run_in_threadpool(app.db.set_audit_override, district_name, lane, step_int, note)
    except Exception as exc:
        logger.error("Failed to set audit override for %s %s_%s: %s", district_name, lane, step_int, exc)
        raise HTTPException(status_code=500, detail="Failed to set override.")

    logger.info("Audit override SET: %s %s_%s — %s", district_name, lane, step_int, note or "(no note)")
    return JSONResponse({"ok": True, "key": f"{lane}_{step_int}"})


@router.delete("/api/admin/salary-wizard/verify-override")
async def salary_wizard_delete_override(
    request: Request,
    district_name: str = Query(...),
    lane: str = Query(...),
    step: int = Query(...),
    _: None = Depends(require_admin),
):
    """Remove a manually verified override, re-enabling audit checks for that cell."""
    district_name = _get_app()._normalize_district_name(district_name) or district_name
    try:
        await run_in_threadpool(_get_app().db.delete_audit_override, district_name, lane, step)
    except Exception as exc:
        logger.error("Failed to delete audit override for %s %s_%s: %s", district_name, lane, step, exc)
        raise HTTPException(status_code=500, detail="Failed to delete override.")

    logger.info("Audit override DELETED: %s %s_%s", district_name, lane, step)
    return JSONResponse({"ok": True, "key": f"{lane}_{step}"})


@router.patch("/api/admin/salary-wizard/district/{district_name}/status")
async def salary_set_status(
    district_name: str,
    request: Request,
    _: None = Depends(require_admin_only),
):
    """Move a district+year between staged / active / archived. Admin only."""
    app = _get_app()
    db = app.db
    district_name = app._normalize_district_name(district_name) or district_name
    body = await request.json()
    status = body.get("status", "").strip()
    school_year = body.get("school_year", "").strip()
    archive_folder = body.get("archive_folder", "").strip()

    if status not in ("staged", "active", "archived", "trashed"):
        raise HTTPException(status_code=400, detail="status must be staged, active, archived, or trashed")
    if not school_year:
        raise HTTPException(status_code=400, detail="school_year is required")

    try:
        await run_in_threadpool(db.set_salary_status, district_name, school_year, status, archive_folder)
    except Exception as exc:
        logger.error("set_salary_status failed for %s/%s: %s", district_name, school_year, exc)
        raise HTTPException(status_code=500, detail="Internal server error.")

    # Invalidate salary_districts cache so the public calculator picks up the change
    from web.cache import _response_cache
    _response_cache.pop("salary_districts", None)

    logger.info("Salary status changed: %s/%s → %s (folder=%s)", district_name, school_year, status, archive_folder)
    return JSONResponse({"ok": True, "district_name": district_name, "status": status})


@router.post("/api/admin/salary-debug/fix-rules")
async def admin_fix_rules(request: Request, _: None = Depends(require_admin)):
    """Temp: batch-fix salary_rules fields."""
    body = await request.json()
    district = body.get("district_name", "")
    db = _get_app().db
    results = {}
    def _fix():
        with db._cursor() as cur:
            # Fix archive_folder
            folder = body.get("archive_folder")
            if folder is not None:
                cur.execute(
                    "UPDATE salary_rules SET archive_folder = %s WHERE district_name = %s AND (archive_folder IS NULL OR archive_folder = '')",
                    (folder, district),
                )
                results["archive_folder"] = cur.rowcount
            # Fix is_non_union (with optional year filter)
            if "is_non_union" in body:
                val = body["is_non_union"]
                min_year = body.get("min_year", "")
                max_year = body.get("max_year", "")
                if min_year and max_year:
                    cur.execute(
                        "UPDATE salary_rules SET is_non_union = %s WHERE district_name = %s AND school_year >= %s AND school_year <= %s",
                        (val, district, min_year, max_year),
                    )
                elif min_year:
                    cur.execute(
                        "UPDATE salary_rules SET is_non_union = %s WHERE district_name = %s AND school_year >= %s",
                        (val, district, min_year),
                    )
                else:
                    cur.execute(
                        "UPDATE salary_rules SET is_non_union = %s WHERE district_name = %s",
                        (val, district),
                    )
                results["is_non_union"] = cur.rowcount
            # Fix status (with optional year filter)
            if "status" in body:
                status_val = body["status"]
                folder_val = body.get("set_folder", "")
                exclude_year = body.get("exclude_year", "")
                only_year = body.get("only_year", "")
                # Also reset hidden_from_calc when setting to active
                hidden_reset = ", hidden_from_calc = FALSE" if status_val == "active" else ""
                if only_year:
                    cur.execute(
                        f"UPDATE salary_rules SET status = %s, archive_folder = %s{hidden_reset} WHERE district_name = %s AND school_year = %s",
                        (status_val, folder_val, district, only_year),
                    )
                elif exclude_year:
                    cur.execute(
                        f"UPDATE salary_rules SET status = %s, archive_folder = %s{hidden_reset} WHERE district_name = %s AND school_year != %s",
                        (status_val, folder_val, district, exclude_year),
                    )
                else:
                    cur.execute(
                        f"UPDATE salary_rules SET status = %s, archive_folder = %s{hidden_reset} WHERE district_name = %s",
                        (status_val, folder_val, district),
                    )
                results["status"] = cur.rowcount
    await run_in_threadpool(_fix)
    return JSONResponse({"ok": True, "results": results})


@router.get("/api/admin/salary-debug/{search}")
async def admin_salary_debug(search: str, request: Request, _: None = Depends(require_admin)):
    """Temporary debug endpoint to inspect salary data for a district."""
    db = _get_app().db
    pattern = f"%{search}%"
    results = {}
    def _query(sql, params):
        with db._cursor() as cur:
            cur.execute(sql, params)
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]
    try:
        results["rules"] = await run_in_threadpool(
            _query, "SELECT district_name, school_year, status, archive_folder, is_non_union, extra_rules->>'no_cba' as no_cba FROM salary_rules WHERE district_name ILIKE %s", (pattern,))
    except Exception as e:
        results["rules_error"] = str(e)
    try:
        results["schedules"] = await run_in_threadpool(
            _query, "SELECT district_name, school_year, count(*) as rows FROM salary_schedules WHERE district_name ILIKE %s GROUP BY 1,2", (pattern,))
    except Exception as e:
        results["schedules_error"] = str(e)
    try:
        results["history"] = await run_in_threadpool(
            _query, "SELECT id, district_name, school_year, imported_at::text FROM salary_history WHERE district_name ILIKE %s ORDER BY imported_at DESC", (pattern,))
    except Exception as e:
        results["history_error"] = str(e)
    return JSONResponse(results)


@router.post("/api/admin/salary-debug/merge")
async def admin_salary_merge(request: Request, _: None = Depends(require_admin)):
    """Merge salary data from variant district names into the canonical name."""
    db = _get_app().db
    body = await request.json()
    canonical = body.get("canonical", "").strip()
    variants = body.get("variants", [])
    status = body.get("status", "archived")

    if not canonical or not variants:
        raise HTTPException(status_code=400, detail="canonical and variants are required")

    results = {}
    def _merge():
        with db.transaction() as cur:
            for variant in variants:
                if variant == canonical:
                    continue
                # Move schedules
                cur.execute(
                    """UPDATE salary_schedules SET district_name = %s
                       WHERE district_name = %s
                       AND (experience_years, education_lane, school_year) NOT IN (
                           SELECT experience_years, education_lane, school_year
                           FROM salary_schedules WHERE district_name = %s
                       )""",
                    (canonical, variant, canonical),
                )
                results[f"schedules_moved_{variant}"] = cur.rowcount
                cur.execute("DELETE FROM salary_schedules WHERE district_name = %s", (variant,))
                results[f"schedules_deduped_{variant}"] = cur.rowcount

                # Move rules
                cur.execute(
                    """UPDATE salary_rules SET district_name = %s
                       WHERE district_name = %s
                       AND school_year NOT IN (
                           SELECT school_year FROM salary_rules WHERE district_name = %s
                       )""",
                    (canonical, variant, canonical),
                )
                results[f"rules_moved_{variant}"] = cur.rowcount
                cur.execute("DELETE FROM salary_rules WHERE district_name = %s", (variant,))
                results[f"rules_deduped_{variant}"] = cur.rowcount

                # Move history
                cur.execute(
                    "UPDATE salary_history SET district_name = %s WHERE district_name = %s",
                    (canonical, variant),
                )
                results[f"history_moved_{variant}"] = cur.rowcount

            # Set final status
            cur.execute(
                "UPDATE salary_rules SET status = %s WHERE district_name = %s",
                (status, canonical),
            )
            results["final_status"] = status

    await run_in_threadpool(_merge)
    results["canonical"] = canonical
    return JSONResponse(results)


_coverage_cache: dict = {"data": None, "ts": 0}
_COVERAGE_TTL = 60  # seconds — audit query is heavy (~25K rows)
_db_aliases_loaded = False

@router.get("/api/admin/salary-coverage")
async def admin_salary_coverage(request: Request, _: None = Depends(require_admin)):
    """Return salary schedule coverage + per-district audit status from the DB."""
    import time as _time
    # Load DB aliases on first request (survives Render deploys)
    global _db_aliases_loaded
    if not _db_aliases_loaded:
        _load_aliases_from_db()
        _db_aliases_loaded = True
    # Short TTL cache — avoids re-running the heavy audit query on rapid page switches
    if _coverage_cache["data"] and (_time.time() - _coverage_cache["ts"]) < _COVERAGE_TTL:
        return JSONResponse(_coverage_cache["data"])

    db = _get_app().db

    try:
        summary_rows = await run_in_threadpool(db.get_salary_coverage)
        all_schedule_rows = await run_in_threadpool(db.get_all_salary_schedules)
        district_count = await run_in_threadpool(db.count_salary_districts)
    except Exception as exc:
        logger.error("Failed to fetch salary coverage: %s", exc)
        raise HTTPException(status_code=500, detail="Could not retrieve salary coverage.")

    # Group schedule rows by district for audit
    from collections import defaultdict
    by_district: dict = defaultdict(list)
    for r in all_schedule_rows:
        by_district[r["district_name"]].append(r)

    # Load regions for anchor-range validation in auditor
    district_regions: dict = {}
    try:
        with db._cursor() as _cur:
            _cur.execute("SELECT name, region FROM districts")
            for _drow in _cur.fetchall():
                district_regions[_drow[0]] = _drow[1] or ""
    except Exception as exc:
        # Non-fatal: coverage view will show empty regions, audit flags may be wrong
        logger.warning("Failed to load district regions for coverage view: %s", exc)

    # Load all audit overrides in one query
    all_overrides: dict = {}
    try:
        all_overrides = await run_in_threadpool(db.get_all_audit_overrides)
    except Exception as exc:
        # Non-fatal: salary audit overrides will be skipped for all districts
        logger.warning("Failed to load audit overrides for coverage view: %s", exc)

    result = []
    for r in summary_rows:
        name = r["district_name"]
        # Skip full audit for districts with audit_cleared_at — they've been signed off
        cleared_at = (r.get("audit_overrides") or {}).get("audit_cleared_at")
        if cleared_at:
            audit = {"status": "CLEAN", "issues": [], "issue_objects": [], "warnings": []}
        else:
            district_rows = by_district.get(name, [])
            audit = _audit_salary_rows(
                district_rows,
                region=district_regions.get(name, ""),
                overrides=all_overrides.get(name, {}),
            )
        updated_at = r.get("updated_at")
        if updated_at:
            from zoneinfo import ZoneInfo
            mt = ZoneInfo("America/Denver")
            if updated_at.tzinfo is None:
                from datetime import timezone as _tz
                updated_at = updated_at.replace(tzinfo=_tz.utc)
            updated_at_local = updated_at.astimezone(mt)
            updated_at_str = updated_at_local.strftime("%b %-d, %Y %-I:%M %p MT")
        else:
            updated_at_str = ""
        result.append({
            "district_name": name,
            "school_year": r["school_year"],
            "row_count": r["row_count"],
            "lane_count": r["lane_count"],
            "max_experience": r["max_experience"],
            "min_salary": r["min_salary"],
            "max_salary": r["max_salary"],
            "has_rules": bool(r["has_rules"]),
            "max_entry_experience": r.get("max_entry_experience"),
            "notes": r.get("notes") or "",
            "updated_at": updated_at_str,
            "audit_status": audit["status"],
            "audit_issues": audit["issues"],
            "audit_issue_objects": audit.get("issue_objects", []),
            "audit_warnings": audit.get("warnings", []),
            "audit_cleared_at": (r.get("audit_overrides") or {}).get("audit_cleared_at"),
            "status": r.get("status") or "active",
            "archive_folder": r.get("archive_folder") or "",
            "is_non_union": bool(r.get("is_non_union", False)),
            "no_cba": bool(r.get("no_cba", False)),
        })

    try:
        archive_folders = await run_in_threadpool(db.get_archive_folders)
    except Exception:
        archive_folders = []
    response_data = {"district_count": district_count, "districts": result, "archive_folders": archive_folders}
    _coverage_cache["data"] = response_data
    _coverage_cache["ts"] = _time.time()
    return JSONResponse(response_data)


# ── Data export / backup ─────────────────────────────────────────────────


@router.get("/api/admin/salary-export")
async def admin_salary_export(
    request: Request,
    fmt: str = Query("csv"),
    _: None = Depends(require_admin),
):
    """Export all salary data (schedules + rules) as CSV or JSON.

    ?fmt=csv  → ZIP with salary_schedules.csv + salary_rules.csv
    ?fmt=json → single JSON file with both tables
    """
    import csv
    import io
    import json as _json
    import zipfile

    app = _get_app()
    db = app.db

    def _export():
        # ── Schedules
        with db._cursor() as cur:
            cur.execute(
                "SELECT district_name, school_year, experience_years, education_lane, salary_amount "
                "FROM salary_schedules ORDER BY district_name, school_year, education_lane, experience_years"
            )
            sched_cols = [d[0] for d in cur.description]
            sched_rows = cur.fetchall()

        # ── Rules
        with db._cursor() as cur:
            cur.execute(
                "SELECT district_name, school_year, status, archive_folder, max_entry_experience, "
                "source_file, is_non_union, hidden_from_calc, stipends, extra_rules, notes, updated_at "
                "FROM salary_rules ORDER BY district_name, school_year"
            )
            rules_cols = [d[0] for d in cur.description]
            rules_rows = cur.fetchall()

        # ── Aliases (table may not exist on older deployments)
        try:
            with db._cursor() as cur:
                cur.execute("SELECT alias_name, canonical_name FROM district_aliases ORDER BY canonical_name, alias_name")
                alias_cols = [d[0] for d in cur.description]
                alias_rows = cur.fetchall()
        except Exception:
            alias_cols = ["alias_name", "canonical_name"]
            alias_rows = []

        return sched_cols, sched_rows, rules_cols, rules_rows, alias_cols, alias_rows

    try:
        sched_cols, sched_rows, rules_cols, rules_rows, alias_cols, alias_rows = await run_in_threadpool(_export)
    except Exception as exc:
        logger.error("salary-export query failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error.")

    if fmt == "json":
        data = {
            "exported_at": __import__("datetime").datetime.now().isoformat(),
            "salary_schedules": [dict(zip(sched_cols, row)) for row in sched_rows],
            "salary_rules": [dict(zip(rules_cols, row)) for row in rules_rows],
            "district_aliases": [dict(zip(alias_cols, row)) for row in alias_rows],
        }
        content = _json.dumps(data, indent=2, default=str)
        from starlette.responses import StreamingResponse as _SR
        return _SR(
            iter([content.encode()]),
            media_type="application/json",
            headers={"Content-Disposition": "attachment; filename=oneboard-salary-export.json"},
        )

    # CSV → ZIP with 3 files
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        # schedules
        sio = io.StringIO()
        w = csv.writer(sio)
        w.writerow(sched_cols)
        w.writerows(sched_rows)
        zf.writestr("salary_schedules.csv", sio.getvalue())

        # rules
        sio = io.StringIO()
        w = csv.writer(sio)
        w.writerow(rules_cols)
        for row in rules_rows:
            w.writerow([str(v) if v is not None else "" for v in row])
        zf.writestr("salary_rules.csv", sio.getvalue())

        # aliases
        sio = io.StringIO()
        w = csv.writer(sio)
        w.writerow(alias_cols)
        w.writerows(alias_rows)
        zf.writestr("district_aliases.csv", sio.getvalue())

    buf.seek(0)
    from starlette.responses import StreamingResponse as _SR
    return _SR(
        iter([buf.getvalue()]),
        media_type="application/zip",
        headers={"Content-Disposition": "attachment; filename=oneboard-salary-export.zip"},
    )


@router.get("/api/admin/salary-export-pdfs")
async def admin_salary_export_pdfs(
    request: Request,
    table: str = Query("salary"),
    _: None = Depends(require_admin),
):
    """Export salary schedule or CBA PDFs as a ZIP.

    ?table=salary → salary schedule PDFs
    ?table=cba    → CBA PDFs
    """
    import io
    import zipfile

    db = _get_app().db
    page = int(request.query_params.get("page", "1"))
    page_size = 10
    sql_table = "salary_pdfs" if table == "salary" else "cba_pdfs"
    prefix = "salary_schedules" if table == "salary" else "cbas"
    offset = (page - 1) * page_size
    filename = f"oneboard-{table}-pdfs-part{page}.zip"

    def _build_zip() -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
            with db._cursor() as cur:
                # Fetch only keys and filenames first (no binary data)
                cur.execute(
                    f"SELECT pdf_key, filename FROM {sql_table} "
                    f"ORDER BY pdf_key LIMIT %s OFFSET %s",
                    (page_size, offset),
                )
                keys = cur.fetchall()
            # Fetch each PDF individually to avoid holding all in memory
            for key, fname in keys:
                with db._cursor() as cur:
                    cur.execute(
                        f"SELECT pdf_data FROM {sql_table} WHERE pdf_key = %s",
                        (key,),
                    )
                    row = cur.fetchone()
                    if row:
                        name = fname if fname else f"{key}.pdf"
                        zf.writestr(f"{prefix}/{name}", bytes(row[0]))
                        del row  # free memory immediately
        return buf.getvalue()

    try:
        zip_bytes = await run_in_threadpool(_build_zip)
    except Exception as exc:
        logger.error("PDF export failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error.")

    from starlette.responses import StreamingResponse as _SR
    return _SR(
        iter([zip_bytes]),
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )
