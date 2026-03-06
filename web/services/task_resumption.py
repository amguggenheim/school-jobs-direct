"""Task resumption worker — re-queues interrupted background jobs after a deploy.

On every Render deploy, the server restarts. JobTracker.mark_interrupted_jobs()
marks any running jobs as 'interrupted'. This module checks for those interrupted
jobs on startup and re-dispatches the resumable ones.

Resumable task types:
  - "extract": Gemini salary extraction (re-runs from the stored PDF)
  - "artemis": Single-district Artemis search (re-runs from scratch)
  - "dig": Bulk vault harvest (re-runs remaining districts)
  - "bulk-discover": Multi-district discovery (re-runs remaining districts)

Non-resumable tasks (already done or errored) are skipped.
"""
from __future__ import annotations

import collections
import logging
import time as _time
from pathlib import Path
from typing import Any

logger = logging.getLogger("school_jobs_direct")

# Maximum age (hours) for an interrupted job to be considered resumable.
# Jobs older than this are treated as stale and left as 'interrupted'.
MAX_RESUME_AGE_HOURS = 6


def resume_interrupted_tasks(app_module: Any) -> int:
    """Check for interrupted jobs and re-dispatch resumable ones.

    Called once during app startup (after all routes are mounted).
    Returns the number of jobs re-queued.

    Args:
        app_module: The web.app module (for db, job_tracker, background task access).
    """
    db = app_module.db
    tracker = app_module.job_tracker

    try:
        interrupted = db.get_interrupted_jobs(max_age_hours=MAX_RESUME_AGE_HOURS)
    except Exception as exc:
        logger.warning("task_resumption: failed to query interrupted jobs: %s", exc)
        return 0

    if not interrupted:
        return 0

    logger.info("task_resumption: found %d interrupted jobs to evaluate.", len(interrupted))

    resumed = 0
    for row in interrupted:
        job_id = row["job_id"]
        job_type = row["job_type"]
        payload = row["payload"]

        try:
            if job_type == "extract":
                _resume_extract(app_module, tracker, job_id, payload)
                resumed += 1
            elif job_type == "artemis":
                _resume_artemis(app_module, tracker, job_id, payload)
                resumed += 1
            elif job_type == "dig":
                if payload.get("districts"):
                    _resume_bulk_dig(app_module, tracker, job_id, payload)
                    resumed += 1
                else:
                    _mark_not_resumable(tracker, job_id, payload, "Bulk dig interrupted — no district list in payload, please re-trigger manually")
            elif job_type == "bulk-discover":
                if payload.get("districts"):
                    _resume_bulk_discover(app_module, tracker, job_id, payload)
                    resumed += 1
                else:
                    _mark_not_resumable(tracker, job_id, payload, "Bulk discover interrupted — no district list in payload, please re-trigger manually")
            else:
                logger.info("task_resumption: unknown job type '%s' for job %s, skipping.", job_type, job_id)
        except Exception as exc:
            logger.error("task_resumption: failed to resume job %s (%s): %s", job_id, job_type, exc)
            _mark_not_resumable(tracker, job_id, payload, f"Resume failed: {exc}")

    if resumed:
        logger.info("task_resumption: re-queued %d jobs.", resumed)
    return resumed


def _mark_not_resumable(tracker: Any, job_id: str, payload: dict, reason: str) -> None:
    """Mark a job as failed (not resumable) with a reason."""
    payload["status"] = "error"
    payload["error"] = reason
    tracker.update(job_id, status="error", error=reason)
    tracker.flush(job_id)


def _resume_extract(app_module: Any, tracker: Any, job_id: str, payload: dict) -> None:
    """Resume an interrupted Gemini extraction.

    If the PDF is still on disk (wizard_pdfs/), re-submit it to Gemini.
    Otherwise mark as failed.
    """
    import threading

    source_file = payload.get("source_file", "")
    pdf_key = payload.get("pdf_key", "")

    # Check if the source PDF still exists
    project_root = Path(__file__).resolve().parent.parent.parent
    pdf_dir = project_root / "data" / "wizard_pdfs"
    pdf_path = None

    if source_file:
        candidate = pdf_dir / source_file
        if candidate.exists():
            pdf_path = candidate

    if not pdf_path and pdf_key:
        # Try to find by pdf_key in filename
        for f in pdf_dir.iterdir():
            if pdf_key in f.name and f.suffix == ".pdf":
                pdf_path = f
                break

    if not pdf_path:
        _mark_not_resumable(tracker, job_id, payload, "Source PDF no longer on disk — cannot resume extraction")
        return

    # Reset job state for re-run
    payload["status"] = "running"
    payload["progress"] = "Resuming after deploy..."
    payload["error"] = None
    tracker.update(job_id, status="running", progress="Resuming after deploy...", error=None)
    tracker.flush(job_id)

    # Re-run extraction in background thread
    def _run():
        try:
            from web.services.gemini_extraction import _run_salary_gemini as run_salary_gemini
            with open(pdf_path, "rb") as f:
                pdf_bytes = f.read()

            def _progress(msg):
                job = tracker.get_ref(job_id)
                if job:
                    job["progress"] = msg

            result = run_salary_gemini(
                pdf_bytes,
                filename=pdf_path.name,
                progress_cb=_progress,
            )

            job = tracker.get_ref(job_id)
            if job:
                job["status"] = "done"
                job["result"] = result
                job["progress"] = "Extraction complete (resumed after deploy)"
                tracker.flush(job_id)

        except Exception as exc:
            logger.error("task_resumption: extract re-run failed for %s: %s", job_id, exc)
            job = tracker.get_ref(job_id)
            if job:
                job["status"] = "error"
                job["error"] = f"Resume failed: {exc}"
                tracker.flush(job_id)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    logger.info("task_resumption: resumed extract job %s (PDF: %s)", job_id, pdf_path.name)


def _resume_artemis(app_module: Any, tracker: Any, job_id: str, payload: dict) -> None:
    """Resume an interrupted Artemis search by re-running it from scratch."""
    import threading

    district = payload.get("district", "")
    if not district:
        _mark_not_resumable(tracker, job_id, payload, "No district in payload — cannot resume")
        return

    # Reset job state
    payload["status"] = "running"
    payload["progress"] = "Resuming after deploy..."
    payload["error"] = None
    payload["results"] = []
    payload["log_lines"] = collections.deque(maxlen=500)
    payload["log_lines"].append("--- Resumed after server deploy ---")
    payload["started_at"] = _time.time()
    tracker.update(job_id, status="running", progress="Resuming after deploy...")
    tracker.flush(job_id)

    def _run():
        import sys as _sys
        _sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
        from artemis.main import load_districts, run_district_for_web

        job = tracker.get_ref(job_id)

        try:
            loaded = load_districts(only=district)
            if not loaded:
                job["status"] = "error"
                job["error"] = f"District '{district}' not found"
                tracker.flush(job_id)
                return

            d = loaded[0]
            job["log_lines"].append(f"District: {d['name']} (portal: {d.get('portal_type', 'web-only')})")

            from web.routes.salary import current_calendar_year
            current_year = current_calendar_year()
            target_years = list(range(current_year - 3, current_year + 1))

            def _progress(msg):
                job["progress"] = msg

            def _result(cand):
                job["results"].append(cand)

            result = run_district_for_web(
                d,
                scrapers=["nctq", "boarddocs", "diligent", "boardbook", "wayback", "ddg", "direct"],
                target_years=target_years,
                progress_cb=_progress,
                result_cb=_result,
            )

            elapsed = _time.time() - job["started_at"]
            m, s = divmod(int(elapsed), 60)
            job["status"] = "done"
            job["progress"] = f"Done (resumed) — {result['scored_candidates']} PDFs in {m:02d}:{s:02d}"
            tracker.flush(job_id)

        except Exception as exc:
            logger.error("task_resumption: artemis re-run failed for %s: %s", job_id, exc)
            job["status"] = "error"
            job["error"] = f"Resume failed: {exc}"
            tracker.flush(job_id)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    logger.info("task_resumption: resumed artemis job %s (district: %s)", job_id, district)


def _resume_bulk_discover(app_module: Any, tracker: Any, job_id: str, payload: dict) -> None:
    """Resume an interrupted bulk-discover by re-running remaining districts."""
    import threading

    districts = payload.get("districts", [])
    done_names = set(payload.get("results_by_district", {}).keys())
    remaining = [d for d in districts if str(d).strip() not in done_names]

    if not remaining:
        payload["status"] = "done"
        payload["current_district"] = None
        tracker.flush(job_id)
        return

    payload["status"] = "running"
    payload["current_district"] = "Resuming after deploy..."
    payload["error"] = None
    if "log_lines" not in payload or not hasattr(payload.get("log_lines"), "append"):
        payload["log_lines"] = collections.deque(maxlen=500)
    payload["log_lines"].append("--- Resumed after server deploy ---")
    payload["log_lines"].append(f"Skipping {len(done_names)} already-completed districts, {len(remaining)} remaining")
    tracker.flush(job_id)

    def _run():
        import sys as _sys
        _sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
        from artemis.main import load_districts, run_district_for_web
        from web.routes.salary import current_calendar_year

        job = tracker.get_ref(job_id)
        years_back = payload.get("years_back", 3)
        current_year = current_calendar_year()
        target_years = list(range(current_year - years_back, current_year + 1))
        all_scrapers = ["nctq", "boarddocs", "diligent", "boardbook", "wayback", "ddg", "direct"]

        try:
            for district_name in remaining:
                district_name = str(district_name).strip()
                if not district_name:
                    continue

                job["current_district"] = district_name
                job["log_lines"].append(f"")
                job["log_lines"].append(f"District: {district_name}")

                loaded = load_districts(only=district_name)
                if not loaded:
                    job["log_lines"].append(f"  Not found in registry — skipping")
                    job["results_by_district"][district_name] = []
                    job["districts_done"] += 1
                    continue

                d = loaded[0]
                district_results = []

                def _result(cand, _dr=district_results):
                    _dr.append(cand)

                def _progress(msg):
                    job["current_district"] = msg

                result = run_district_for_web(
                    d, scrapers=all_scrapers,
                    target_years=target_years,
                    progress_cb=_progress, result_cb=_result,
                )

                district_results.sort(key=lambda r: r.get("score", 0), reverse=True)
                job["results_by_district"][district_name] = district_results
                job["districts_done"] += 1
                job["log_lines"].append(
                    f"  {result['scored_candidates']} results (best score: {result['best_score']})"
                )

            job["current_district"] = None
            job["status"] = "done"
            elapsed = _time.time() - job["started_at"]
            m, s = divmod(int(elapsed), 60)
            total_results = sum(len(v) for v in job["results_by_district"].values())
            job["log_lines"].append(f"BULK DISCOVER COMPLETE (resumed) — {m:02d}:{s:02d}")
            job["log_lines"].append(f"Total: {total_results} across {len(districts)} districts")
            tracker.flush(job_id)

        except Exception as exc:
            logger.error("task_resumption: bulk-discover re-run failed for %s: %s", job_id, exc)
            job["status"] = "error"
            job["error"] = f"Resume failed: {exc}"
            tracker.flush(job_id)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    logger.info("task_resumption: resumed bulk-discover job %s (%d remaining)", job_id, len(remaining))


def _resume_bulk_dig(app_module: Any, tracker: Any, job_id: str, payload: dict) -> None:
    """Resume an interrupted bulk-dig by re-running remaining districts."""
    import threading

    districts = payload.get("districts", [])
    done_names = set(payload.get("summary", {}).keys())
    remaining = [d for d in districts if d.get("district", "") not in done_names]

    if not remaining:
        payload["status"] = "done"
        payload["current_district"] = None
        tracker.flush(job_id)
        return

    payload["status"] = "running"
    payload["current_district"] = "Resuming after deploy..."
    payload["error"] = None
    payload["log"].append("--- Resumed after server deploy ---")
    payload["log"].append(f"Skipping {len(done_names)} done, {len(remaining)} remaining")
    tracker.flush(job_id)

    def _run():
        import sys as _sys
        _sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
        from artemis.main import load_districts, run_district as _art_run_district
        from artemis.utils.manifest import Manifest as _ArtManifest
        from artemis.utils import safe_slug as _safe_slug
        from artemis.config import VAULT_ROOT

        job = tracker.get_ref(job_id)
        summary = job.get("summary", {})
        auto_submit = payload.get("auto_submit", False)
        vault_dir = VAULT_ROOT
        vault_dir.mkdir(parents=True, exist_ok=True)
        art_manifest = _ArtManifest(vault_dir / "manifest.csv")
        all_scrapers = ["boarddocs", "diligent", "boardbook", "wayback", "ddg", "direct"]

        def _log(msg):
            logger.info("[BulkDig:%s] %s", job_id, msg)
            job["log"].append(msg)

        try:
            for row in remaining:
                name = row["district"]
                summary[name] = {"total": 0, "queued": 0}
                job["current_district"] = name

                loaded = load_districts(only=name)
                if not loaded:
                    _log(f"[{name}] Not found — skipping")
                    job["districts_done"] += 1
                    job["summary"] = dict(summary)
                    continue

                d = loaded[0]
                _log(f"[{name}] Resuming dig…")

                try:
                    result = _art_run_district(
                        d, art_manifest, all_scrapers,
                        dry_run=False, vault_root=vault_dir,
                    )
                    n = sum(c.get("downloaded", 0) for c in result.values())
                    summary[name]["total"] = n
                    _log(f"[{name}] {n} PDFs downloaded")
                except Exception as exc:
                    _log(f"[{name}] Error: {exc}")

                job["districts_done"] += 1
                job["summary"] = dict(summary)

            job["current_district"] = None
            job["status"] = "done"
            total = sum(v["total"] for v in summary.values())
            _log(f"Dig complete (resumed) — {total} PDFs across {len(districts)} districts")
            tracker.flush(job_id)

        except Exception as exc:
            logger.error("task_resumption: bulk-dig re-run failed for %s: %s", job_id, exc)
            job["status"] = "error"
            job["error"] = f"Resume failed: {exc}"
            tracker.flush(job_id)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    logger.info("task_resumption: resumed bulk-dig job %s (%d remaining)", job_id, len(remaining))
