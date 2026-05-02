"""Artemis admin API routes.

Endpoints:
  GET  /api/admin/artemis-log              (error log reader)
  POST /api/admin/artemis-calibrate        (tuner calibration)
  POST /api/admin/artemis-run              (single-district live search)
  GET  /api/admin/artemis-log/{job_id}     (poll running artemis job)
  POST /api/admin/bulk-dig                 (bulk historical dig)
  GET  /api/admin/bulk-dig/{job_id}        (poll bulk dig job)
  POST /api/admin/bulk-dig/{job_id}/resume (resume interrupted dig)
  GET  /api/admin/interrupted-digs         (list interrupted dig jobs)
  POST /api/admin/bulk-discover            (multi-district discovery — no downloads)
  GET  /api/admin/bulk-discover/{job_id}   (poll bulk discover job)
"""
from __future__ import annotations

import collections
import contextvars
import logging
import time as _time
import uuid as _uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from web.routes.salary import current_calendar_year

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from web.auth import require_admin
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from web.services import gemini_cache as _gemini_cache

logger = logging.getLogger("school_jobs_direct")

# Surface any extractions that were in flight when the prior process died.
# Daemon threads are killed instantly on Render redeploy; the disk cache is
# the only signal that work was ever in flight. Resume is a separate scope —
# here we only log so an admin can manually retrigger or delete.
try:
    _incomplete = _gemini_cache.list_incomplete()
    if _incomplete:
        _ids = ", ".join(c.get("job_id", "?") for c in _incomplete)
        logger.warning(
            "[gemini_cache] Found %d incomplete extraction(s) from prior session: %s",
            len(_incomplete), _ids,
        )
except Exception as _exc:  # never break import on a bad cache dir
    logger.warning("[gemini_cache] startup scan failed: %s", _exc)

router = APIRouter()


def _get_app():
    """Late import to avoid circular dependency. Returns web.app module."""
    import web.app as _app
    return _app


# ---------------------------------------------------------------------------
# Artemis Live Search — discovery + scoring via admin UI
# Runs all 7 scrapers (NCTQ first) for a single district, streams log lines
# and scored PDF results back to the frontend via polling.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Per-run log routing.
#
# Library code emits records on `logging.getLogger("artemis")` and its
# descendants (e.g. `artemis.scrapers.wayback`). Those records propagate
# UPWARD to root, never DOWNWARD into per-run child loggers — so the prior
# `artemis.run.{job_id}` child-logger pattern silently dropped all
# `artemis.scrapers.*` output from the admin UI deque.
#
# Fix: attach a single shared handler to the `artemis` logger at module
# import time. The handler reads a `contextvars.ContextVar` to decide which
# job's deque to append to. Background tasks set the contextvar at entry,
# so concurrent runs route cleanly without crosstalk (Python copies
# contextvars per-task).
# ---------------------------------------------------------------------------

_current_run_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "artemis_run_id", default=None
)
_run_deques: dict[str, deque] = {}  # run_id -> the job's log_lines deque


class _RoutingArtemisHandler(logging.Handler):
    """Route artemis log records to the deque belonging to the current run.

    Uses a contextvar so concurrent admin runs don't cross-contaminate.
    Attached once at module load to the 'artemis' logger; never removed.
    """

    def emit(self, record):
        run_id = _current_run_id.get()
        if run_id is None:
            return
        target = _run_deques.get(run_id)
        if target is None:
            return
        try:
            target.append(self.format(record))
        except Exception:  # never raise from a logging handler
            pass


# Attach once at module load.
_routing_handler = _RoutingArtemisHandler()
_routing_handler.setFormatter(
    logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", datefmt="%H:%M:%S")
)
art_logger = logging.getLogger("artemis")
art_logger.setLevel(logging.DEBUG)
if not any(isinstance(h, _RoutingArtemisHandler) for h in art_logger.handlers):
    art_logger.addHandler(_routing_handler)


# =============================================================================
# GET /api/admin/artemis-log  (error log reader)
# =============================================================================

@router.get("/api/admin/artemis-log")
async def artemis_error_log(request: Request, lines: int = 200, _: None = Depends(require_admin)):
    """Return recent entries from the Artemis error.log and in-memory dig logs."""
    _err_path = Path.home() / "Desktop" / "OneBoard_Vault" / "error.log"

    file_entries: list[dict] = []
    file_info: dict = {"exists": False, "size": 0, "last_modified": None, "total_lines": 0}
    summary: dict[str, int] = {}

    if _err_path.exists():
        stat = _err_path.stat()
        file_info["exists"] = True
        file_info["size"] = stat.st_size
        file_info["last_modified"] = datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat()

        with open(_err_path, encoding="utf-8", errors="replace") as fh:
            all_lines = fh.readlines()
        file_info["total_lines"] = len(all_lines)

        for raw in all_lines[-lines:]:
            raw = raw.strip()
            if not raw:
                continue
            parts = raw.split("\t")
            # log_error() format: timestamp  artemis  district  source  url  error
            if len(parts) >= 5:
                src = parts[3].lower() if len(parts) > 3 else "unknown"
                summary[src] = summary.get(src, 0) + 1
                file_entries.append({
                    "timestamp": parts[0],
                    "district":  parts[2] if len(parts) > 2 else "",
                    "source":    parts[3] if len(parts) > 3 else "",
                    "url":       parts[4] if len(parts) > 4 else "",
                    "error":     "\t".join(parts[5:]) if len(parts) > 5 else "",
                    "kind":      "error",
                })
            else:
                # Plain warning line
                file_entries.append({
                    "timestamp": parts[0] if parts else "",
                    "district":  "",
                    "source":    "",
                    "url":       "",
                    "error":     raw,
                    "kind":      "warning",
                })

    # Recent dig job logs (last 5 jobs, newest first)
    tracker = _get_app().job_tracker
    dig_entries = tracker.list_by_type("dig", limit=5)
    recent_digs = [
        {
            "job_id":           jid,
            "status":           job.get("status"),
            "districts_done":   job.get("districts_done", 0),
            "total_districts":  job.get("total_districts", 0),
            "log_tail":         job.get("log", [])[-100:],
        }
        for jid, job in dig_entries
    ]

    return JSONResponse({
        "file":        file_info,
        "entries":     file_entries,
        "summary":     summary,
        "recent_digs": recent_digs,
    })


# =============================================================================
# POST /api/admin/artemis-calibrate
# =============================================================================

@router.post("/api/admin/artemis-calibrate")
async def artemis_calibrate(request: Request, _: None = Depends(require_admin)):
    """Run the Artemis Tuner calibration over all available log data.

    Combines artemis.log (CLI runs) and in-memory _dig_jobs logs (web runs).
    Returns the full calibration report including paste-ready JSON.
    """
    _artemis_log = Path.home() / "Desktop" / "OneBoard_Vault" / "artemis.log"
    _error_log   = Path.home() / "Desktop" / "OneBoard_Vault" / "error.log"
    disk_lines: list[str] = []
    for p in (_artemis_log, _error_log):
        if p.exists():
            with open(p, encoding="utf-8", errors="replace") as fh:
                disk_lines.extend(fh.readlines())

    # Collect log lines from tracked dig jobs
    tracker = _get_app().job_tracker
    mem_lines: list[str] = []
    for _jid, job in tracker.list_by_type("dig", limit=50):
        mem_lines.extend(job.get("log", []))

    all_lines = disk_lines + mem_lines

    if not all_lines:
        return JSONResponse({
            "summary": {
                "total_discarded_noise": 0,
                "near_misses_300_399": 0,
                "kill_switch_false_negatives": 0,
            },
            "near_miss_details": [],
            "false_negative_details": [],
            "kill_switch_review": [],
            "all_candidate_words": [],
            "calibration_json": {"new_keywords": {}, "adjustments": {}},
            "_note": (
                "No log data found. Run a Big Dig first to generate DISCARDED_NOISE entries, "
                "then re-run calibration."
            ),
        })

    try:
        from artemis.tuner import calibrate as _calibrate
        report = await run_in_threadpool(_calibrate, all_lines)
        report["_sources"] = {
            "disk_lines":   len(disk_lines),
            "memory_lines": len(mem_lines),
        }
        return JSONResponse(report)
    except Exception as exc:
        logger.error("Artemis calibration failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Calibration failed.")


# =============================================================================
# POST /api/admin/artemis-run  (single-district live search)
# =============================================================================

@router.post("/api/admin/artemis-run")
async def artemis_run_start(request: Request, background_tasks: BackgroundTasks, _: None = Depends(require_admin)):
    """Start an Artemis live search for a single district. Returns {job_id}."""
    body = await request.json()
    district = str(body.get("district", "")).strip()
    years_back = int(body.get("years_back", 3))

    if not district:
        raise HTTPException(status_code=422, detail="district is required")
    if years_back < 1 or years_back > 7:
        years_back = 3

    job_id = _uuid.uuid4().hex[:10]
    tracker = _get_app().job_tracker
    tracker.create(job_id, "artemis", {
        "status": "running",
        "progress": "Starting Artemis...",
        "log_lines": collections.deque(maxlen=500),
        "results": [],
        "error": None,
        "district": district,
        "started_at": _time.time(),
    })

    def _run():
        import sys as _sys
        _sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
        from artemis.main import load_districts, run_district_for_web

        job = tracker.get_ref(job_id)

        # Register this run's deque with the routing handler. The shared
        # handler on `artemis` reads `_current_run_id` (set below) per task
        # and dispatches records to the correct deque. No per-run handler
        # to add/remove — the routing handler stays attached forever.
        _current_run_id.set(job_id)
        _run_deques[job_id] = job["log_lines"]

        try:
            # Load district from unified DB table (SSoT)
            app = _get_app()
            db_rows = app.db.get_districts_for_artemis(name=None)
            # Fuzzy match against DB names
            matched_row = None
            dist_lower = district.lower().strip()
            for r in db_rows:
                if r["name"].lower() == dist_lower:
                    matched_row = r
                    break
            if not matched_row:
                for r in db_rows:
                    if dist_lower in r["name"].lower() or r["name"].lower() in dist_lower:
                        matched_row = r
                        break
            # Fall back to CSV if DB has no portal data yet
            if not matched_row:
                row = _match_district_row(district)
                if row:
                    matched_row = {
                        "name": row["district"],
                        "domain": row.get("domain", ""),
                        "boarddocs_url": row.get("boarddocs_url", ""),
                        "diligent_url": row.get("diligent_url", ""),
                        "boardbook_url": row.get("boardbook_url", ""),
                        "website_url": row.get("website_url", ""),
                        "portal_type": "",
                    }

            if not matched_row:
                job["status"] = "error"
                job["error"] = f"District '{district}' not found in registry"
                return

            matched_name = matched_row["name"]
            job["progress"] = f"Matched: {matched_name}"
            job["log_lines"].append(f"District: {matched_name}")

            # Build Artemis district dict from DB row
            d = {
                "name": matched_name,
                "domain": matched_row.get("domain", ""),
                "boarddocs_url": matched_row.get("boarddocs_url", ""),
                "diligent_url": matched_row.get("diligent_url", ""),
                "boardbook_url": matched_row.get("boardbook_url", ""),
                "website_url": matched_row.get("website_url", ""),
                "portal_type": matched_row.get("portal_type", ""),
            }
            # Infer portal type if not stored
            if not d["portal_type"]:
                if d["boarddocs_url"]:
                    d["portal_type"] = "boarddocs"
                elif d["diligent_url"]:
                    d["portal_type"] = "diligent"
                elif d["boardbook_url"]:
                    d["portal_type"] = "boardbook"

            portal = d.get("portal_type") or "web-only"
            job["log_lines"].append(f"Portal type: {portal}")

            # Build target years from years_back
            current_year = current_calendar_year()
            target_years = list(range(current_year - years_back, current_year + 1))
            job["log_lines"].append(f"Target years: {target_years}")

            all_scrapers = ["nctq", "boarddocs", "diligent", "boardbook", "wayback", "ddg", "direct"]

            def _progress(msg):
                job["progress"] = msg

            def _result(cand):
                job["results"].append(cand)

            result = run_district_for_web(
                d,
                scrapers=all_scrapers,
                target_years=target_years,
                progress_cb=_progress,
                result_cb=_result,
            )

            elapsed = _time.time() - job["started_at"]
            m, s = divmod(int(elapsed), 60)
            job["log_lines"].append(f"")
            job["log_lines"].append(f"{'='*50}")
            job["log_lines"].append(f"ARTEMIS COMPLETE — {m:02d}:{s:02d} elapsed")
            job["log_lines"].append(f"Total candidates: {result['total_candidates']}")
            job["log_lines"].append(f"Scored above threshold: {result['scored_candidates']}")
            job["log_lines"].append(f"Best score: {result['best_score']}")
            job["status"] = "done"
            job["progress"] = f"Done — {result['scored_candidates']} PDFs found in {m:02d}:{s:02d}"
            tracker.flush(job_id)

        except Exception as exc:
            logger.error("Artemis run failed for %s: %s", district, exc)
            job["status"] = "error"
            job["error"] = str(exc)
            tracker.flush(job_id)
        finally:
            _run_deques.pop(job_id, None)

    background_tasks.add_task(_run)
    return JSONResponse({"job_id": job_id})


# =============================================================================
# GET /api/admin/artemis-log/{job_id}  (poll running job)
# =============================================================================

@router.get("/api/admin/artemis-log/{job_id}")
async def artemis_log_poll(job_id: str, request: Request, _: None = Depends(require_admin)):
    """Poll status, log lines, and results for a running Artemis job."""
    tracker = _get_app().job_tracker
    job = tracker.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Artemis job not found")

    elapsed = _time.time() - job.get("started_at", _time.time())
    m, s = divmod(int(elapsed), 60)

    # Sort by score descending — show all results so user can scroll
    sorted_results = sorted(job.get("results", []), key=lambda r: r.get("score", 0), reverse=True)

    tracker.flush(job_id)

    raw_lines = job.get("log_lines", [])
    if isinstance(raw_lines, str):
        raw_lines = raw_lines.splitlines()
    log_lines = list(raw_lines) if not isinstance(raw_lines, list) else raw_lines

    return JSONResponse({
        "status": job["status"],
        "progress": job["progress"],
        "log_lines": log_lines,
        "results": sorted_results,
        "error": job.get("error"),
        "elapsed": f"{m:02d}:{s:02d}",
    })


# ---------------------------------------------------------------------------
# Historical Dig  —  bulk vault harvester (Wayback + BoardDocs)
# Wires the CLI scripts into the admin UI as a background job.
# ---------------------------------------------------------------------------

from artemis.config import (
    VAULT_ROOT as _DIG_VAULT_DIR,
    MIN_DOWNLOAD_SCORE as _CLI_MIN_SCORE,
    WEB_DISCOVER_MIN_SCORE as _WEB_MIN_SCORE,
)
# NOTE: thresholds intentionally diverge — see artemis/config.py for rationale.
# CLI gate (250) optimizes for unattended precision; web gate (100) surfaces
# more borderline candidates because a human is reviewing in real time. Both
# values live in artemis.config so they're version-controlled in one place.
_DIG_VAULT_DIR.mkdir(parents=True, exist_ok=True)


# =============================================================================
# POST /api/admin/districts/{name}/disabled-scrapers
# =============================================================================

@router.post("/api/admin/districts/{district_name}/disabled-scrapers")
async def set_district_disabled_scrapers(
    district_name: str, request: Request, _: None = Depends(require_admin)
):
    """Save the admin-selected list of scrapers to skip for this district."""
    body = await request.json()
    raw = body.get("scrapers", [])
    if not isinstance(raw, list):
        raise HTTPException(status_code=422, detail="scrapers must be a list")
    cleaned = [str(s).strip().lower() for s in raw if str(s).strip()]
    db = _get_app().db
    ok = db.set_disabled_scrapers(district_name, cleaned)
    if not ok:
        raise HTTPException(status_code=404, detail=f"District '{district_name}' not found")
    return JSONResponse({"district": district_name, "disabled_scrapers": cleaned})


# =============================================================================
# GET /api/admin/artemis-source-stats
# =============================================================================

@router.get("/api/admin/artemis-source-stats")
async def artemis_source_stats(
    request: Request,
    district: str | None = None,
    days: int = 30,
    _: None = Depends(require_admin),
):
    """Per-(district, scraper) success-rate aggregates for the last N days."""
    if days < 1 or days > 365:
        days = 30
    db = _get_app().db
    try:
        rows = db.get_artemis_source_stats(district_name=district, days=days)
    except Exception as exc:
        logger.error("artemis_source_stats query failed: %s", exc)
        raise HTTPException(status_code=500, detail="stats query failed")
    # Latest error per scraper for the "why zero?" tooltip when a district is given
    latest_errors: list[dict] = []
    if district:
        try:
            latest_errors = db.get_latest_source_errors(district)
        except Exception as exc:
            logger.warning("latest_source_errors query failed: %s", exc)
    return JSONResponse({
        "district": district,
        "days": days,
        "stats": rows,
        "latest_errors": latest_errors,
    })


@router.post("/api/admin/bulk-dig")
async def bulk_dig_start(request: Request, background_tasks: BackgroundTasks, _: None = Depends(require_admin)):
    """Start a historical salary vault dig (Wayback + BoardDocs bulk harvest)."""
    body = await request.json()
    districts = body.get("districts", [])      # list of {district, domain, boarddocs_url}
    years = [int(y) for y in body.get("years", list(range(2020, 2027)))]
    source = body.get("source", "both")        # "both" | "wayback" | "boarddocs"
    auto_submit = bool(body.get("auto_submit", False))

    if not districts:
        raise HTTPException(status_code=400, detail="No districts specified")

    job_id = _uuid.uuid4().hex[:10]
    tracker = _get_app().job_tracker
    tracker.create(job_id, "dig", {
        "status": "running",
        "log": [],
        "summary": {},
        "error": None,
        "current_district": None,
        "districts": districts,
        "auto_submit": auto_submit,
        "districts_done": 0,
        "districts_total": len(districts),
        "districts_completed": [],
        "started_at": _time.time(),
    })

    def _run():
        import sys as _sys
        import threading as _threading
        _sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
        from artemis.main import load_districts, run_district as _art_run_district
        from artemis.utils.manifest import Manifest as _ArtManifest
        from artemis.utils import safe_slug as _safe_slug

        # NCTQ is your second-largest source by file count (285 lifetime); was
        # missing from bulk_dig but present in single-district + bulk-discover.
        _ALL_SCRAPERS = ["nctq", "boarddocs", "diligent", "boardbook", "wayback", "ddg", "direct"]

        dig_job = tracker.get_ref(job_id)

        def _log(msg: str):
            logger.info("[BulkDig:%s] %s", job_id, msg)
            dig_job["log"].append(msg)

        art_manifest = _ArtManifest(_DIG_VAULT_DIR / "manifest.csv")
        summary = {}
        try:
            for row in districts:
                name = row["district"]
                summary[name] = {"total": 0, "queued": 0}
                dig_job["current_district"] = name

                # Load full district profile from Artemis CSV —
                # this has the correct portal URLs (Diligent / BoardDocs / BoardBook)
                # and runs _dna_check() to set portal_type so the right scraper fires.
                loaded = load_districts(only=name)
                if not loaded:
                    _log(f"[{name}] Not found in Artemis district CSV — skipping")
                    dig_job["districts_done"] += 1
                    dig_job["summary"] = dict(summary)
                    continue

                d = loaded[0]
                portal = d.get("portal_type") or "web-only"
                _log(f"[{name}] Portal: {portal} — running all scrapers…")

                try:
                    result = _art_run_district(
                        d, art_manifest, _ALL_SCRAPERS,
                        dry_run=False, vault_root=_DIG_VAULT_DIR,
                    )
                    n = sum(c.get("downloaded", 0) for c in result.values())
                    summary[name]["total"] = n
                    detail = " · ".join(
                        f"{src}:{c['downloaded']}"
                        for src, c in result.items() if c.get("downloaded", 0) > 0
                    )
                    _log(f"[{name}] {n} PDFs downloaded" + (f" ({detail})" if detail else ""))
                except Exception as exc:
                    _log(f"[{name}] Error: {exc}")

                # Auto-submit to wizard extraction queue
                if auto_submit:
                    _app = _get_app()
                    _log(f"[{name}] Queuing PDFs for Gemini extraction…")
                    queued = 0
                    district_dir = _DIG_VAULT_DIR / _safe_slug(name)
                    if district_dir.exists():
                        for pdf_path in sorted(district_dir.rglob("*.pdf")):
                            try:
                                pdf_bytes = pdf_path.read_bytes()
                                wiz_job_id = _uuid.uuid4().hex[:10]
                                tracker.create(wiz_job_id, "extract", {
                                    "status": "running",
                                    "progress": "Queued from historical dig…",
                                    "result": None,
                                    "error": None,
                                })

                                def _extract(wjid=wiz_job_id, pb=pdf_bytes, fn=pdf_path.name, dn=name):
                                    wiz_ref = tracker.get_ref(wjid)
                                    def _upd(msg):
                                        wiz_ref["progress"] = msg
                                        # Mirror progress to disk cache so a redeploy
                                        # leaves a breadcrumb. Each progress message
                                        # represents a step the worker completed.
                                        _gemini_cache.write_cache(
                                            wjid, status="running", current_step=msg,
                                        )
                                        _gemini_cache.append_completed_step(wjid, msg)
                                    _gemini_cache.write_cache(
                                        wjid,
                                        kind="extraction",
                                        status="running",
                                        current_step="started",
                                        completed_steps=[],
                                        result=None,
                                        error=None,
                                        metadata={"pdf_filename": fn, "district": dn},
                                    )
                                    try:
                                        res = _app._run_salary_gemini(pb, fn, progress_cb=_upd)
                                        wiz_ref["status"] = "done"
                                        wiz_ref["result"] = res
                                        tracker.flush(wjid)
                                        _gemini_cache.write_cache(
                                            wjid, status="completed",
                                            current_step="done", result=res,
                                        )
                                    except Exception as exc:
                                        wiz_ref["status"] = "error"
                                        wiz_ref["error"] = str(exc)
                                        tracker.flush(wjid)
                                        _gemini_cache.write_cache(
                                            wjid, status="errored",
                                            current_step="errored", error=str(exc),
                                        )

                                _threading.Thread(target=_extract, daemon=True).start()
                                queued += 1
                            except Exception as exc:
                                _log(f"[{name}] Queue error for {pdf_path.name}: {exc}")

                    summary[name]["queued"] = queued
                    _log(f"[{name}] {queued} PDFs queued for wizard extraction")

                # Write partial progress after each district
                dig_job["districts_done"] += 1
                dig_job["summary"] = dict(summary)
                completed = dig_job.get("districts_completed", [])
                if name not in completed:
                    completed.append(name)
                    dig_job["districts_completed"] = completed
                tracker.flush(job_id)

            dig_job["current_district"] = None
            dig_job["status"] = "done"
            dig_job["summary"] = summary
            total = sum(v["total"] for v in summary.values())
            _log(f"Dig complete — {total} total PDFs harvested across {len(districts)} districts")
            tracker.flush(job_id)

        except Exception as exc:
            logger.error("Bulk dig job %s failed: %s", job_id, exc, exc_info=True)
            dig_job["status"] = "error"
            dig_job["error"] = str(exc)
            tracker.flush(job_id)

    background_tasks.add_task(_run)
    return JSONResponse({"job_id": job_id})


# =============================================================================
# GET /api/admin/bulk-dig/{job_id}  (poll dig job)
# =============================================================================

@router.get("/api/admin/bulk-dig/{job_id}")
async def bulk_dig_poll(job_id: str, request: Request, _: None = Depends(require_admin)):
    """Poll status and live log for a running or completed dig job."""
    tracker = _get_app().job_tracker
    job = tracker.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Dig job not found")
    tracker.flush(job_id)

    # Safely extract log — must always be a list of strings
    raw_log = job.get("log", [])
    if isinstance(raw_log, str):
        raw_log = raw_log.splitlines()
    log = list(raw_log) if not isinstance(raw_log, list) else raw_log

    return JSONResponse({
        "status": job.get("status"),
        "log": log,
        "summary": job.get("summary", {}),
        "error": job.get("error"),
        "current_district": job.get("current_district"),
        "districts": job.get("districts", []),
        "auto_submit": job.get("auto_submit", False),
        "districts_done": job.get("districts_done", 0),
        "districts_total": job.get("districts_total", 0),
        "districts_completed": list(job.get("districts_completed", [])),
        "started_at": job.get("started_at"),
    })


# =============================================================================
# POST /api/admin/bulk-dig/{job_id}/resume  (resume interrupted dig)
# =============================================================================

@router.post("/api/admin/bulk-dig/{job_id}/resume")
async def bulk_dig_resume(job_id: str, request: Request, background_tasks: BackgroundTasks, _: None = Depends(require_admin)):
    """Resume an interrupted bulk dig from where it left off."""
    tracker = _get_app().job_tracker
    old_job = tracker.get(job_id)
    if not old_job:
        raise HTTPException(status_code=404, detail="Dig job not found")
    if old_job.get("status") not in ("interrupted", "error"):
        raise HTTPException(status_code=400, detail=f"Job status is '{old_job.get('status')}', can only resume interrupted or errored jobs")

    # Figure out which districts are remaining
    all_districts = old_job.get("districts", [])
    completed_names = set(old_job.get("districts_completed", []))
    # Also count districts present in summary as completed (backward compat)
    for name in old_job.get("summary", {}):
        completed_names.add(name)
    remaining = [d for d in all_districts if d.get("district", d) not in completed_names]

    if not remaining:
        raise HTTPException(status_code=400, detail="All districts were already completed")

    auto_submit = old_job.get("auto_submit", False)

    # Create a new job that carries forward the old summary
    new_job_id = _uuid.uuid4().hex[:10]
    tracker.create(new_job_id, "dig", {
        "status": "running",
        "log": [f"Resuming dig {job_id} — {len(completed_names)} done, {len(remaining)} remaining"],
        "summary": dict(old_job.get("summary", {})),
        "error": None,
        "current_district": None,
        "districts": all_districts,
        "auto_submit": auto_submit,
        "districts_done": len(completed_names),
        "districts_total": len(all_districts),
        "districts_completed": list(completed_names),
        "resumed_from": job_id,
        "started_at": _time.time(),
    })

    def _run():
        import sys as _sys
        import threading as _threading
        _sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
        from artemis.main import load_districts, run_district as _art_run_district
        from artemis.utils.manifest import Manifest as _ArtManifest
        from artemis.utils import safe_slug as _safe_slug

        # NCTQ is your second-largest source by file count (285 lifetime); was
        # missing from bulk_dig but present in single-district + bulk-discover.
        _ALL_SCRAPERS = ["nctq", "boarddocs", "diligent", "boardbook", "wayback", "ddg", "direct"]

        dig_job = tracker.get_ref(new_job_id)

        def _log(msg: str):
            logger.info("[BulkDig:%s] %s", new_job_id, msg)
            dig_job["log"].append(msg)

        art_manifest = _ArtManifest(_DIG_VAULT_DIR / "manifest.csv")
        summary = dict(dig_job.get("summary", {}))
        try:
            for row in remaining:
                name = row["district"] if isinstance(row, dict) else str(row)
                summary[name] = {"total": 0, "queued": 0}
                dig_job["current_district"] = name

                loaded = load_districts(only=name)
                if not loaded:
                    _log(f"[{name}] Not found in Artemis district CSV — skipping")
                    dig_job["districts_done"] += 1
                    dig_job["summary"] = dict(summary)
                    completed = dig_job.get("districts_completed", [])
                    if name not in completed:
                        completed.append(name)
                        dig_job["districts_completed"] = completed
                    tracker.flush(new_job_id)
                    continue

                d = loaded[0]
                portal = d.get("portal_type") or "web-only"
                _log(f"[{name}] Portal: {portal} — running all scrapers…")

                try:
                    result = _art_run_district(
                        d, art_manifest, _ALL_SCRAPERS,
                        dry_run=False, vault_root=_DIG_VAULT_DIR,
                    )
                    n = sum(c.get("downloaded", 0) for c in result.values())
                    summary[name]["total"] = n
                    detail = " · ".join(
                        f"{src}:{c['downloaded']}"
                        for src, c in result.items() if c.get("downloaded", 0) > 0
                    )
                    _log(f"[{name}] {n} PDFs downloaded" + (f" ({detail})" if detail else ""))
                except Exception as exc:
                    _log(f"[{name}] Error: {exc}")

                if auto_submit:
                    _app = _get_app()
                    _log(f"[{name}] Queuing PDFs for Gemini extraction…")
                    queued = 0
                    district_dir = _DIG_VAULT_DIR / _safe_slug(name)
                    if district_dir.exists():
                        for pdf_path in sorted(district_dir.rglob("*.pdf")):
                            try:
                                pdf_bytes = pdf_path.read_bytes()
                                wiz_job_id = _uuid.uuid4().hex[:10]
                                tracker.create(wiz_job_id, "extract", {
                                    "status": "running",
                                    "progress": "Queued from historical dig…",
                                    "result": None,
                                    "error": None,
                                })

                                def _extract(wjid=wiz_job_id, pb=pdf_bytes, fn=pdf_path.name, dn=name):
                                    wiz_ref = tracker.get_ref(wjid)
                                    def _upd(msg):
                                        wiz_ref["progress"] = msg
                                        _gemini_cache.write_cache(
                                            wjid, status="running", current_step=msg,
                                        )
                                        _gemini_cache.append_completed_step(wjid, msg)
                                    _gemini_cache.write_cache(
                                        wjid,
                                        kind="extraction",
                                        status="running",
                                        current_step="started",
                                        completed_steps=[],
                                        result=None,
                                        error=None,
                                        metadata={"pdf_filename": fn, "district": dn, "resumed": True},
                                    )
                                    try:
                                        res = _app._run_salary_gemini(pb, fn, progress_cb=_upd)
                                        wiz_ref["status"] = "done"
                                        wiz_ref["result"] = res
                                        tracker.flush(wjid)
                                        _gemini_cache.write_cache(
                                            wjid, status="completed",
                                            current_step="done", result=res,
                                        )
                                    except Exception as exc:
                                        wiz_ref["status"] = "error"
                                        wiz_ref["error"] = str(exc)
                                        tracker.flush(wjid)
                                        _gemini_cache.write_cache(
                                            wjid, status="errored",
                                            current_step="errored", error=str(exc),
                                        )

                                _threading.Thread(target=_extract, daemon=True).start()
                                queued += 1
                            except Exception as exc:
                                _log(f"[{name}] Queue error for {pdf_path.name}: {exc}")

                    summary[name]["queued"] = queued
                    _log(f"[{name}] {queued} PDFs queued for wizard extraction")

                dig_job["districts_done"] += 1
                dig_job["summary"] = dict(summary)
                completed = dig_job.get("districts_completed", [])
                if name not in completed:
                    completed.append(name)
                    dig_job["districts_completed"] = completed
                tracker.flush(new_job_id)

            dig_job["current_district"] = None
            dig_job["status"] = "done"
            dig_job["summary"] = summary
            total = sum(v["total"] for v in summary.values())
            _log(f"Resumed dig complete — {total} total PDFs harvested")
            tracker.flush(new_job_id)

        except Exception as exc:
            logger.error("Resumed dig job %s failed: %s", new_job_id, exc, exc_info=True)
            dig_job["status"] = "error"
            dig_job["error"] = str(exc)
            tracker.flush(new_job_id)

    background_tasks.add_task(_run)
    return JSONResponse({"job_id": new_job_id, "resumed_from": job_id, "remaining": len(remaining)})


# =============================================================================
# GET /api/admin/interrupted-digs  (list interrupted dig jobs)
# =============================================================================

@router.get("/api/admin/interrupted-digs")
async def list_interrupted_digs(request: Request, _: None = Depends(require_admin)):
    """Return dig jobs that were interrupted (e.g. by a redeploy)."""
    tracker = _get_app().job_tracker
    all_digs = tracker.list_by_type("dig", limit=20)
    interrupted = []
    for jid, job in all_digs:
        if job.get("status") in ("interrupted", "error"):
            completed = set(job.get("districts_completed", []))
            # backward compat: count summary keys as completed
            for name in job.get("summary", {}):
                completed.add(name)
            all_districts = job.get("districts", [])
            total = len(all_districts)
            done = len(completed)
            remaining = total - done
            if remaining > 0:
                interrupted.append({
                    "job_id": jid,
                    "status": job.get("status"),
                    "districts_done": done,
                    "districts_total": total,
                    "districts_remaining": remaining,
                    "started_at": job.get("started_at"),
                    "auto_submit": job.get("auto_submit", False),
                })
    return JSONResponse({"interrupted": interrupted})


# =============================================================================
# POST /api/admin/bulk-discover  (multi-district discovery — no downloads)
# =============================================================================

@router.post("/api/admin/bulk-discover")
async def bulk_discover_start(request: Request, background_tasks: BackgroundTasks, _: None = Depends(require_admin)):
    """Start a multi-district discovery audit. Runs all scrapers for each district
    but does NOT download any PDFs — returns scored candidates with clickable links."""
    body = await request.json()
    districts = body.get("districts", [])
    years_back = int(body.get("years_back", 3))

    if not districts:
        raise HTTPException(status_code=400, detail="No districts specified")
    if years_back < 1 or years_back > 7:
        years_back = 3

    job_id = _uuid.uuid4().hex[:10]
    tracker = _get_app().job_tracker
    tracker.create(job_id, "bulk-discover", {
        "status": "running",
        "log_lines": collections.deque(maxlen=500),
        "results_by_district": {},
        "current_district": None,
        "districts": districts,
        "years_back": years_back,
        "districts_done": 0,
        "districts_total": len(districts),
        "started_at": _time.time(),
        "error": None,
    })

    def _run():
        import sys as _sys
        _sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
        from artemis.main import load_districts, run_district_for_web

        job = tracker.get_ref(job_id)

        # Register this run's deque with the shared routing handler — see
        # _RoutingArtemisHandler at module top for the full rationale.
        _current_run_id.set(job_id)
        _run_deques[job_id] = job["log_lines"]

        current_year = current_calendar_year()
        target_years = list(range(current_year - years_back, current_year + 1))
        all_scrapers = ["nctq", "boarddocs", "diligent", "boardbook", "wayback", "ddg", "direct"]

        try:
            for district_name in districts:
                district_name = str(district_name).strip()
                if not district_name:
                    continue

                job["current_district"] = district_name

                # Fuzzy match
                row = _match_district_row(district_name)
                matched_name = row["district"] if row else district_name

                job["log_lines"].append(f"")
                job["log_lines"].append(f"{'─'*50}")
                job["log_lines"].append(f"District: {matched_name}")

                loaded = load_districts(only=matched_name)
                if not loaded:
                    job["log_lines"].append(f"  Not found in registry — skipping")
                    job["results_by_district"][district_name] = []
                    job["districts_done"] += 1
                    continue

                d = loaded[0]
                portal = d.get("portal_type") or "web-only"
                job["log_lines"].append(f"  Portal: {portal} — target years: {target_years}")

                district_results = []

                def _result(cand, _dr=district_results):
                    _dr.append(cand)

                def _progress(msg):
                    job["current_district"] = msg

                result = run_district_for_web(
                    d,
                    scrapers=all_scrapers,
                    target_years=target_years,
                    progress_cb=_progress,
                    result_cb=_result,
                )

                # Sort by score descending
                district_results.sort(key=lambda r: r.get("score", 0), reverse=True)
                job["results_by_district"][matched_name] = district_results
                job["districts_done"] += 1
                job["log_lines"].append(
                    f"  {result['scored_candidates']} results "
                    f"(best score: {result['best_score']})"
                )

            job["current_district"] = None
            job["status"] = "done"
            elapsed = _time.time() - job["started_at"]
            m, s = divmod(int(elapsed), 60)
            total_results = sum(len(v) for v in job["results_by_district"].values())
            job["log_lines"].append(f"")
            job["log_lines"].append(f"{'='*50}")
            job["log_lines"].append(f"BULK DISCOVER COMPLETE — {m:02d}:{s:02d} elapsed")
            job["log_lines"].append(f"Total results: {total_results} across {len(districts)} districts")
            tracker.flush(job_id)

        except Exception as exc:
            logger.error("Bulk discover job %s failed: %s", job_id, exc, exc_info=True)
            job["status"] = "error"
            job["error"] = str(exc)
            tracker.flush(job_id)
        finally:
            _run_deques.pop(job_id, None)

    background_tasks.add_task(_run)
    return JSONResponse({"job_id": job_id})


# =============================================================================
# GET /api/admin/bulk-discover/{job_id}  (poll bulk discover job)
# =============================================================================

@router.get("/api/admin/bulk-discover/{job_id}")
async def bulk_discover_poll(job_id: str, request: Request, _: None = Depends(require_admin)):
    """Poll status, progress, and results for a running bulk discover job."""
    tracker = _get_app().job_tracker
    job = tracker.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Bulk discover job not found")

    elapsed = _time.time() - job.get("started_at", _time.time())
    m, s = divmod(int(elapsed), 60)

    tracker.flush(job_id)

    # Safely extract log_lines — must always be a list of strings
    raw_lines = job.get("log_lines", [])
    if isinstance(raw_lines, str):
        raw_lines = raw_lines.splitlines()
    log_lines = list(raw_lines) if not isinstance(raw_lines, list) else raw_lines

    return JSONResponse({
        "status": job["status"],
        "current_district": job.get("current_district"),
        "districts_done": job.get("districts_done", 0),
        "districts_total": job.get("districts_total", 0),
        "results_by_district": job.get("results_by_district", {}),
        "log_lines": log_lines,
        "error": job.get("error"),
        "elapsed": f"{m:02d}:{s:02d}",
    })


# ---------------------------------------------------------------------------
# District registry helpers — fuzzy match typed district names against CSV.
# Used by artemis_run_start() to resolve user input to a known district.
# ---------------------------------------------------------------------------

_DISTRICT_REGISTRY: list | None = None
_DISTRICT_REGISTRY_CSV = Path(__file__).resolve().parent.parent.parent / "data" / "colorado_districts.csv"
_HUNT_SKIP_WORDS = {"school", "district", "public", "schools", "unified", "county", "the", "of", "city"}


def _load_district_registry() -> list:
    global _DISTRICT_REGISTRY
    if _DISTRICT_REGISTRY is not None:
        return _DISTRICT_REGISTRY
    try:
        import csv as _c
        with open(_DISTRICT_REGISTRY_CSV, newline="", encoding="utf-8") as f:
            _DISTRICT_REGISTRY = list(_c.DictReader(f))
    except Exception:
        _DISTRICT_REGISTRY = []
    return _DISTRICT_REGISTRY


def _match_district_row(name: str) -> dict | None:
    """Fuzzy-match a typed district name against the CSV registry. Returns the row or None."""
    rows = _load_district_registry()
    name_lower = name.lower().strip()
    # Exact match first
    for row in rows:
        if row["district"].lower() == name_lower:
            return row
    # Fuzzy: any meaningful word from input appears in the known name
    words = [w for w in name_lower.split() if len(w) > 3 and w not in _HUNT_SKIP_WORDS]
    if not words:
        return None
    for row in rows:
        known = row["district"].lower()
        if any(word in known for word in words):
            return row
    return None




# =============================================================================
# GET /api/admin/gemini/incomplete  (list stuck Gemini extractions)
# =============================================================================

@router.get("/api/admin/gemini/incomplete")
async def gemini_incomplete(_: None = Depends(require_admin)):
    """Return Gemini extraction caches whose status is not terminal.

    Surfaced so the admin UI can warn about jobs that were in flight when a
    redeploy killed their daemon thread.
    """
    return JSONResponse({"incomplete": _gemini_cache.list_incomplete()})


# =============================================================================
# Coverage metric — L0-L5 tiers per district + per-state summary
# =============================================================================

@router.get("/api/admin/coverage-metric")
async def coverage_metric(
    request: Request,
    state: str = "",
    _: None = Depends(require_admin),
):
    """Return L0-L5 coverage breakdown.

    Query params:
      state — optional filter (Colorado / Massachusetts / Illinois / Delaware
              etc.). Empty returns all active districts.

    Response shape:
      {
        "state": str,
        "districts": [{name, region, state, tier, blockers, ...}],
        "summary": {
          "total": int,
          "median_tier": str,
          "pct_calc_works": float,    # share that hit L3+
          "pct_historical": float,    # share that hit L4+
          "count_L0_registry": int, ..., "count_L5_multi_unit": int,
          "at_or_above_L0_registry": int, ..., "at_or_above_L5_multi_unit": int,
        }
      }

    Doc'd in the LLM-review-synthesis-v2 (2026-05-01): L3 is the headline
    metric ("calculator works"), L4 is the moat ("3+ years historical").
    """
    app = _get_app()
    try:
        from fastapi.concurrency import run_in_threadpool
        from web.services.coverage_metric import compute_state_coverage
        result = await run_in_threadpool(compute_state_coverage, app.db, state=state)
    except Exception as exc:
        logger.exception("coverage_metric failed: %s", exc)
        return JSONResponse({"error": str(exc)}, status_code=500)
    return JSONResponse(result)


# =============================================================================
# Distributed Wayback queue — admin endpoints
# =============================================================================
# Tier 2 (2026-05-01): Render's egress IP is different from a developer's
# residential IP, so when Wayback throttles the local Mac these endpoints
# let us drain the queue from Render's IP instead. Same pattern works for
# GH Actions runners (different Azure IPs per job).

@router.get("/api/admin/wayback-queue/status")
async def wayback_queue_status(_: None = Depends(require_admin)):
    """Return {status: count} for the wayback_queue table."""
    app = _get_app()
    try:
        from fastapi.concurrency import run_in_threadpool
        status = await run_in_threadpool(app.db.wayback_queue_status)
    except Exception as exc:
        logger.exception("wayback_queue_status failed: %s", exc)
        return JSONResponse({"error": str(exc)}, status_code=500)
    return JSONResponse({"status": status})


@router.post("/api/admin/wayback-queue/enqueue")
async def wayback_queue_enqueue(request: Request, _: None = Depends(require_admin)):
    """Bulk-enqueue (district, target_year, domain) jobs for a state.

    Body: {"districts": [{"name": "...", "domain": "...", "years": [2019, 2020]}]}
    or:   {"state": "DE", "years": [2019, 2020, 2021]}  — pulls from
                                                          data/{state}_districts.csv

    Returns {"enqueued": N, "skipped_duplicate": M}.
    """
    app = _get_app()
    try:
        body = await request.json()
    except Exception:
        body = {}

    jobs: list[tuple[str, int, str]] = []

    # Form 1: explicit districts list
    if isinstance(body.get("districts"), list):
        for entry in body["districts"]:
            name = (entry.get("name") or "").strip()
            domain = (entry.get("domain") or "").strip()
            years = entry.get("years") or []
            if not (name and domain and years):
                continue
            for y in years:
                try:
                    jobs.append((name, int(y), domain))
                except (TypeError, ValueError):
                    continue

    # Form 2: state shorthand — read per-state CSV
    elif body.get("state"):
        state = body["state"].lower().strip()
        years = body.get("years") or []
        if not years:
            return JSONResponse(
                {"error": "state form requires 'years' list"},
                status_code=400,
            )
        csv_path = Path(__file__).resolve().parent.parent.parent / "data" / f"{state}_districts.csv"
        if not csv_path.exists():
            return JSONResponse(
                {"error": f"data/{state}_districts.csv not found"},
                status_code=404,
            )
        import csv as _csv
        with csv_path.open(newline="") as f:
            for row in _csv.DictReader(f):
                name = (row.get("district") or "").strip()
                domain = (row.get("domain") or "").strip()
                if not (name and domain):
                    continue
                for y in years:
                    try:
                        jobs.append((name, int(y), domain))
                    except (TypeError, ValueError):
                        continue

    else:
        return JSONResponse(
            {"error": "body must include 'districts' or 'state'"},
            status_code=400,
        )

    if not jobs:
        return JSONResponse({"enqueued": 0, "skipped_duplicate": 0})

    # Enqueue — count enqueued vs skipped via per-call return
    from fastapi.concurrency import run_in_threadpool

    def _bulk_enqueue() -> tuple[int, int]:
        enq, dup = 0, 0
        for d, y, dom in jobs:
            if app.db.enqueue_wayback_job(d, y, dom):
                enq += 1
            else:
                dup += 1
        return enq, dup

    enq, dup = await run_in_threadpool(_bulk_enqueue)
    logger.info("wayback queue: enqueued %d new jobs, skipped %d duplicates",
                enq, dup)
    return JSONResponse({"enqueued": enq, "skipped_duplicate": dup})


# Module-level lock so a flurry of /drain calls don't fan out into N
# overlapping workers competing for the same jobs in one process.
_DRAIN_LOCK = None


@router.get("/api/admin/wayback-queue/candidates")
async def wayback_queue_candidates(
    request: Request,
    min_score: int = 250,
    limit: int = 200,
    district: str = "",
    _: None = Depends(require_admin),
):
    """Return wayback queue rows with their stored candidate URLs.

    Filters: min_score (default 250 = MIN_DOWNLOAD_SCORE), limit (200),
    optional district filter. Returns rows where candidates_json contains
    at least one PDF scoring ≥ min_score.

    Use this after a queue drain to see which districts actually got
    high-confidence hits — feeds into a download/verify/stage pipeline.
    """
    app = _get_app()
    try:
        from fastapi.concurrency import run_in_threadpool
        rows = await run_in_threadpool(
            app.db.get_wayback_candidates,
            min_score=int(min_score),
            limit=int(limit),
            district=district or None,
        )
    except Exception as exc:
        logger.exception("wayback_queue_candidates failed: %s", exc)
        return JSONResponse({"error": str(exc)}, status_code=500)
    return JSONResponse({"min_score": int(min_score), "rows": rows})


@router.post("/api/admin/wayback-queue/drain")
async def wayback_queue_drain(
    request: Request,
    background_tasks: BackgroundTasks,
    _: None = Depends(require_admin),
):
    """Trigger the wayback worker on this server (typically Render).

    Body (optional): {"max_jobs": 20}
    Default max_jobs=10. Runs synchronously in the request thread by
    default — caller blocks until that batch completes. Set
    `"async": true` to fire-and-forget via BackgroundTasks; the caller
    gets an immediate ack and polls `/wayback-queue/status` to see
    drain progress.
    """
    app = _get_app()
    try:
        body = await request.json()
    except Exception:
        body = {}
    max_jobs = int(body.get("max_jobs", 10))
    is_async = bool(body.get("async", False))

    def _run():
        # Late import — keeps the worker out of the route's import graph
        from scripts.wayback_worker import run as _worker_run
        try:
            _worker_run(max_jobs=max_jobs, continuous=False)
        except Exception as exc:
            logger.exception("wayback worker drain failed: %s", exc)

    if is_async:
        background_tasks.add_task(_run)
        return JSONResponse({
            "ok": True,
            "started": True,
            "mode": "async",
            "max_jobs": max_jobs,
        })

    # Synchronous mode — caller waits for the batch to finish. Use
    # threadpool so we don't block the asyncio event loop.
    from fastapi.concurrency import run_in_threadpool
    await run_in_threadpool(_run)

    # Return final queue status so the caller can summarize
    try:
        status = await run_in_threadpool(app.db.wayback_queue_status)
    except Exception:
        status = {}
    return JSONResponse({
        "ok": True,
        "mode": "sync",
        "max_jobs": max_jobs,
        "status": status,
    })
