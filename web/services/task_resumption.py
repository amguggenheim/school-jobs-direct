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
                # Bulk digs are complex multi-district operations.
                # Mark as failed with a clear message rather than risk partial re-runs.
                _mark_not_resumable(tracker, job_id, payload, "Bulk dig interrupted by deploy — please re-trigger manually")
            elif job_type == "bulk-discover":
                _mark_not_resumable(tracker, job_id, payload, "Bulk discover interrupted by deploy — please re-trigger manually")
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
