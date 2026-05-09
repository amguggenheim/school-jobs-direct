"""Scrape audit admin API routes.

Extracted from web/app.py — no logic changes, just moved to its own module.

Endpoints:
  GET    /api/admin/scrape-health     — lightweight health badge
  GET    /api/admin/scrape-audit      — full audit dashboard data
  GET    /api/admin/scrape-status     — is a scrape running?
  POST   /api/admin/trigger-scrape    — trigger manual scrape
  POST   /api/admin/rescrape          — re-scrape single district
  POST   /api/admin/dismiss-stale     — dismiss stale alert
  POST   /api/admin/enable-district   — re-enable disabled district
  POST   /api/admin/clear-repair     — reset circuit breaker for a district
  GET    /api/admin/scraper-health   — health dashboard (slowest, repair, stale, volume)
"""
from __future__ import annotations

import logging
import uuid as _uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from web.auth import require_admin

logger = logging.getLogger("school_jobs_direct")

router = APIRouter()

def _get_app():
    """Late import to avoid circular dependency. Returns web.app module."""
    import web.app as _app
    return _app


@router.get("/api/admin/scrape-health")
async def admin_scrape_health(request: Request, _: None = Depends(require_admin)):
    """Lightweight health status for the last scrape run (used by admin dashboard badge)."""
    app = _get_app()
    if app._last_scrape_result is None:
        return JSONResponse({"status": "no_data", "timestamp": None})
    r = app._last_scrape_result
    has_critical = len(r.auto_disabled_districts) > 0
    has_issues = (
        len(r.stale_districts)
        + len(r.zero_job_districts)
        + len(getattr(r, "silent_exclusion_districts", []))
        + len(getattr(r, "missing_location_districts", []))
    ) > 0
    status = "critical" if has_critical else ("issues" if has_issues else "healthy")
    return JSONResponse({
        "status": status,
        "timestamp": app._last_scrape_timestamp,
        "counts": {
            "auto_disabled": len(r.auto_disabled_districts),
            "stale": len(r.stale_districts),
            "zero": len(r.zero_job_districts),
        },
    })


@router.get("/api/admin/scrape-audit")
async def admin_scrape_audit(
    request: Request,
    _: None = Depends(require_admin),
):
    """Admin-only endpoint to view last scrape audit data."""
    app = _get_app()

    if app._last_scrape_result is None:
        return JSONResponse({
            "status": "no_data",
            "message": "No scrape has run since server start. Trigger one via /api/admin/trigger-scrape.",
        })

    result = app._last_scrape_result

    try:
        total_subscribers = await run_in_threadpool(app.db.count_subscribers)
        ninety_days_ago = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
        total_active_jobs = await run_in_threadpool(app.db.count_jobs_since, ninety_days_ago)
        last_scrape_db = await run_in_threadpool(app.db.get_last_scrape_time)
        last_scrape_db_str = last_scrape_db.isoformat() if last_scrape_db else None
    except Exception as exc:
        logger.error("Failed to query DB for scrape audit: %s", exc)
        total_subscribers = 0
        total_active_jobs = 0
        last_scrape_db_str = None

    # Maintenance intelligence (silent failures, last new job, 24h delta)
    try:
        intelligence = await run_in_threadpool(app.db.get_district_intelligence)
    except Exception as exc:
        logger.warning("Failed to get district intelligence: %s", exc)
        intelligence = {}

    def _severity(d: dict) -> int:
        """Sort key: errors first, then silent failures, then stale/zero, then OK."""
        if d["error"]:         return 0
        if d["silent_failure"]: return 1
        if d["disabled"]:      return 2
        if d["stale"]:         return 3
        if d["zero"]:          return 4
        return 5

    # Build district health table — include successful scrapers, errored ones, AND
    # circuit-breaker-skipped districts (needs_repair=TRUE), all of which are otherwise invisible.
    # Build name→region lookup for the health table
    try:
        _all_dists = await run_in_threadpool(app.db.get_districts, False)
        _region_map = {d["name"]: d.get("region", "") for d in _all_dists}
        # Authoritative active-state map. Drives the OFF/ON toggle below —
        # reading from result.auto_disabled_districts (in-memory) goes
        # stale the moment an admin re-enables via the toggle UI, since
        # the toggle flips districts.active in the DB but doesn't prune
        # the in-memory list. DB is the source of truth.
        _active_map = {d["name"]: bool(d.get("active", True)) for d in _all_dists}
    except Exception:
        _region_map = {}
        _active_map = {}

    # PDF auto-recovery map (district → list of recovered PDFs awaiting clearance)
    try:
        _pdf_recovery_map = await run_in_threadpool(app.db.get_active_pdf_recoveries)
        if not isinstance(_pdf_recovery_map, dict):
            _pdf_recovery_map = {}
    except Exception as exc:
        logger.warning("Failed to load active pdf recoveries: %s", exc)
        _pdf_recovery_map = {}

    district_errors = getattr(result, "district_errors", {})
    skipped = set(getattr(result, "skipped_districts", []))
    all_district_names = sorted(
        set(result.district_job_counts)
        | {k for k in district_errors if not k.startswith("__")}
        | skipped
    )

    district_health = []
    for name in all_district_names:
        curr = result.district_job_counts.get(name, 0)
        prev = result.prev_counts.get(name, 0)
        change = curr - prev
        pct_change = round((change / prev * 100) if prev else 0, 1)
        stale = any(s[0] == name for s in result.stale_districts)
        # Read from DB (`districts.active`) rather than the in-memory
        # auto_disabled list — the latter survives across deploys and
        # doesn't get pruned when an admin toggles a district back on.
        disabled = not _active_map.get(name, True)
        intel = intelligence.get(name, {})
        last_new_job = intel.get("last_new_job_found")
        last_error_at = intel.get("last_error_at")
        last_clean_at = intel.get("last_clean_at")
        first_run_at = intel.get("first_run_at")
        current_error = district_errors.get(name, "")
        current_skipped = name in skipped

        def _days_since(dt):
            if dt is None:
                return None
            tz = timezone.utc
            return (datetime.now(tz) - dt.replace(tzinfo=tz if dt.tzinfo is None else dt.tzinfo)).days

        if current_error or current_skipped:
            uptime_days = 0
        elif last_error_at:
            # Time since last error (how long it's been stable)
            uptime_days = _days_since(last_error_at)
        else:
            # Never had an error — uptime = days since first run
            uptime_days = _days_since(first_run_at)
        # First-scrape sanity flag: peak tracker has never been stamped AND
        # we've recorded at least one scrape run. Surfaces a "verify count"
        # nudge in the admin UI before the first scrape result bakes in as
        # the new normal.
        first_scrape = bool(
            intel.get("peak_jobs_at") is None
            and intel.get("first_run_at") is not None
        )
        district_health.append({
            "name": name,
            "region": _region_map.get(name, ""),
            "jobs": curr,
            "previous": prev,
            "change": change,
            "pct_change": pct_change,
            "scraper": result.district_scrapers.get(name, ""),
            "stale": stale,
            "disabled": disabled,
            "zero": curr == 0,
            "error": district_errors.get(name, ""),
            "skipped": name in skipped,
            "silent_failure": bool(intel.get("silent_failure", False)),
            "first_scrape": first_scrape,
            "last_new_job": last_new_job.isoformat() if last_new_job else None,
            "new_24h": int(intel.get("new_24h", 0)),
            "new_prev_24h": int(intel.get("new_prev_24h", 0)),
            "uptime_days": uptime_days,
            "diagnosis": intel.get("diagnosis", ""),
            "diagnosed_at": intel.get("diagnosed_at").isoformat() if intel.get("diagnosed_at") else None,
            "pdf_recoveries": _pdf_recovery_map.get(name, []),
        })

    district_health.sort(key=_severity)

    # Filter out dismissed missing-location entries
    try:
        dismissed = await run_in_threadpool(app.db.get_dismissed_missing_locations)
    except Exception:
        dismissed = set()
    _active_missing = [
        (t, d) for t, d in result.missing_location_jobs
        if (d, t.lower()) not in dismissed
    ]

    # Excluded Jobs audit panel — sourced from title_categorizations cache,
    # filtered to last 7 days. This is durable across scrape runs (the
    # in-memory result.excluded_jobs only holds the latest pass; the cache
    # accumulates every excluded title with seen_count + last_seen_at).
    # Each row is one distinct title; admin_core.js rollups still apply.
    try:
        excluded_titles = await run_in_threadpool(
            app.db.get_excluded_titles_recent, 7,
        )
    except Exception as exc:
        logger.warning("excluded_titles cache fetch failed: %s", exc)
        excluded_titles = []

    return JSONResponse({
        "status": "ok",
        "timestamp": app._last_scrape_timestamp,
        "summary": {
            "new_jobs": result.total_new_jobs,
            "excluded_count": len(excluded_titles),  # cache-backed: distinct titles in last 7d
            "missing_location_count": len(_active_missing),
            "zero_district_count": len(result.zero_job_districts),
            "stale_district_count": len(result.stale_districts),
            "auto_disabled_count": len(result.auto_disabled_districts),
            "url_updates_count": len(result.url_updated_districts),
            "silent_exclusion_count": len(getattr(result, "silent_exclusion_districts", [])),
            "missing_location_alert_count": len(getattr(result, "missing_location_districts", [])),
        },
        "excluded_jobs": [
            {
                "title": e["title"],
                "district": "",            # cache is not district-scoped
                "region": e.get("region", ""),  # representative region from most-recent active title match
                "reason": e["matched_pattern"] or "(unrecorded)",
                "seen_count": e["seen_count"],
                "last_seen_at": e["last_seen_at"],
            }
            for e in excluded_titles
        ],
        "missing_location_jobs": [
            {"title": t, "district": d}
            for t, d in _active_missing
        ],
        "zero_job_districts": result.zero_job_districts,
        "silent_exclusion_districts": [
            {"name": n, "uncategorized": u, "total": t}
            for n, u, t in getattr(result, "silent_exclusion_districts", [])
        ],
        "missing_location_alert_districts": [
            {"name": n, "missing": m, "total": t}
            for n, m, t in getattr(result, "missing_location_districts", [])
        ],
        "stale_districts": [
            {"name": n, "previous": p, "current": c}
            for n, p, c in result.stale_districts
        ],
        "auto_disabled_districts": result.auto_disabled_districts,
        "url_updated_districts": [
            {"name": n, "old_url": o, "new_url": nw}
            for n, o, nw in result.url_updated_districts
        ],
        "district_health": district_health,
        "db": {
            "total_subscribers": total_subscribers,
            "total_active_jobs": total_active_jobs,
            "last_scrape_time": last_scrape_db_str,
        },
    })


@router.post("/api/admin/suggest-patterns")
async def suggest_patterns(request: Request, _: None = Depends(require_admin)):
    """Ask Gemini to suggest category patterns for the uncategorized job titles.

    Reads the current run's 'no category match' exclusions, groups by district,
    and asks Gemini to propose additions to config/job_titles.txt. Returns the
    raw suggestion text for the admin to review and apply manually.
    """
    app = _get_app()
    if app._last_scrape_result is None:
        return JSONResponse({"error": "No scrape data available. Trigger a scrape first."}, status_code=400)

    uncat = [
        {"title": t, "district": d}
        for t, d, r in app._last_scrape_result.excluded_jobs
        if r == "no category match"
    ]
    if not uncat:
        return JSONResponse({"message": "No uncategorized jobs this run — nothing to suggest.", "suggestions": ""})

    # Cap sample size to keep the prompt reasonable
    sample = uncat[:200]
    title_list = "\n".join(f"- {j['title']}  [{j['district']}]" for j in sample)

    prompt = (
        "You are helping maintain a K-12 job categorization system. The available "
        "categories are:\n"
        "- elementary (K-5 classroom teachers)\n"
        "- secondary (middle/high teachers, all subjects including CTE, arts)\n"
        "- early_childhood (preschool, pre-k)\n"
        "- sped/interventionist (special ed, gifted, vision teachers, learning specialists)\n"
        "- student_support (counselors, SLPs, psychologists, social workers, liaisons)\n"
        "- instructional_coach (coaches, TOSA, instructional guides)\n"
        "- school_admin (principals, deans, assistant principals)\n"
        "- senior_admin (district-level directors, coordinators, curriculum specialists)\n"
        "- executive (superintendent, chief officers)\n"
        "- EXCLUDE (aides, paras, substitutes, facilities, food service, IT, finance, "
        "security, athletics coaches, clerical — NOT teaching roles)\n\n"
        "Below are job titles that failed to match any category pattern. For each, "
        "suggest either a short substring pattern that should be ADDED to the category, "
        "or mark it for exclusion. Group by category. Be concise.\n\n"
        f"{title_list}\n\n"
        "Output format:\n"
        "## secondary\n"
        "- pattern_to_add_1\n"
        "- pattern_to_add_2\n\n"
        "## EXCLUDE\n"
        "- pattern_to_exclude_1\n\n"
        "Rules:\n"
        "- Use lowercase.\n"
        "- Patterns are substring-matched case-insensitive, so 'math teacher' matches "
        "'MATH TEACHER - 6TH GRADE'.\n"
        "- Favor specific phrases over one-word patterns to avoid false positives.\n"
        "- Don't suggest patterns that are already obvious — only for titles that "
        "seem miscategorized."
    )

    try:
        import os
        key = os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY")
        if not key:
            return JSONResponse({"error": "GOOGLE_API_KEY not configured"}, status_code=500)
        from web.services import gemini_budget
        if not gemini_budget.allow():
            return JSONResponse({"error": "Gemini monthly cap reached"}, status_code=503)
        from google import genai
        client = genai.Client(api_key=key)
        resp = await run_in_threadpool(
            lambda: client.models.generate_content(
                model="gemini-2.5-flash",
                contents=prompt,
            )
        )
        gemini_budget.record(resp, model="gemini-2.5-flash")
        suggestions = getattr(resp, "text", "") or ""
    except Exception as exc:
        logger.error("Gemini pattern suggestion failed: %s", exc)
        return JSONResponse({"error": f"Gemini call failed: {exc}"}, status_code=500)

    return JSONResponse({
        "uncategorized_count": len(uncat),
        "sample_size": len(sample),
        "suggestions": suggestions,
    })


@router.get("/api/admin/manual-exclusions")
async def manual_exclusions(
    request: Request,
    days: int = 90,
    _: None = Depends(require_admin),
):
    """Return all admin-marked-wrong titles from Recent Wins.

    These are titles the admin clicked ✗ on — currently stored as
    source='manual', category='__EXCLUDED__', matched_pattern='manual:marked-wrong'.

    Useful for periodically converting these one-off marks into proper
    `!pattern` lines in config/job_titles.txt — admin reviews this list,
    spots common shapes, adds the right exclusion patterns, and the
    individual cache rows become redundant (but harmless to leave).
    """
    app = _get_app()

    def _query():
        with app.db._cursor() as cur:
            cur.execute(
                """
                SELECT title_lower, last_seen_at, category_decided_at, seen_count
                  FROM title_categorizations
                 WHERE source = 'manual'
                   AND category = '__EXCLUDED__'
                   AND COALESCE(category_decided_at, last_seen_at) > NOW() - INTERVAL '%s days'
              ORDER BY COALESCE(category_decided_at, last_seen_at) DESC
                """,
                (int(days),),
            )
            return [
                {
                    "title": r[0],
                    "last_seen_at": r[1].isoformat() if r[1] else None,
                    "marked_at": r[2].isoformat() if r[2] else None,
                    "seen_count": r[3],
                }
                for r in cur.fetchall()
            ]

    try:
        rows = await run_in_threadpool(_query)
        return JSONResponse({"total": len(rows), "days": days, "items": rows})
    except Exception as exc:
        logger.exception("manual_exclusions failed: %s", exc)
        return JSONResponse({"error": str(exc)}, status_code=500)


@router.post("/api/admin/review-queue/mark-reviewed")
async def review_queue_mark_reviewed(request: Request, _: None = Depends(require_admin)):
    """Clear the reviewed=FALSE flag for a title without changing its
    category — used by the Review Queue's "Looks right" button.

    Body: {"title_lower": "..."}

    POST-with-body avoids the URL-encoding fragility of the older
    /api/admin/review-queue/{title}/set-category endpoint when the
    title contains parens, slashes, or other reserved chars.
    """
    app = _get_app()
    try:
        body = await request.json()
    except Exception:
        body = {}
    title_lower = (body.get("title_lower") or "").strip().lower()
    if not title_lower:
        return JSONResponse({"error": "title_lower required"}, status_code=400)

    def _do():
        with app.db._cursor() as cur:
            # Promote to source='manual' so the verdict locks against future
            # LLM monitor / sweeper re-flags. Otherwise "Looks right" only
            # flips the reviewed bit and the next weekly Gemini pass that
            # disagrees would un-flip it, making the queue feel like
            # whack-a-mole. Manual is the highest-priority source in the
            # upsert precedence rules, so the cached category sticks.
            cur.execute(
                """
                UPDATE title_categorizations
                   SET reviewed = TRUE,
                       source = 'manual',
                       matched_pattern = COALESCE(matched_pattern, '') || ' (admin-confirmed)'
                 WHERE title_lower = %s
                """,
                (title_lower,),
            )
            return cur.rowcount

    try:
        rows = await run_in_threadpool(_do)
        return JSONResponse({"ok": True, "rows_updated": rows})
    except Exception as exc:
        logger.exception("review-queue mark-reviewed failed: %s", exc)
        return JSONResponse({"error": str(exc)}, status_code=500)


@router.post("/api/admin/recent-categorizations/recategorize")
async def recategorize_title(request: Request, _: None = Depends(require_admin)):
    """Move a title from one category to another.

    Body: {"title_lower": "...", "new_category": "..."}

    Sets cache row to source='manual' so the verdict sticks across all
    future scrapes. Also updates jobs.category for active rows so the
    board reflects the new category immediately.
    """
    app = _get_app()
    try:
        body = await request.json()
    except Exception:
        body = {}
    title_lower = (body.get("title_lower") or "").strip().lower()
    new_category = (body.get("new_category") or "").strip()
    if not title_lower or not new_category:
        return JSONResponse({"error": "title_lower and new_category required"}, status_code=400)

    valid_categories = {
        "executive", "senior_admin", "school_admin", "instructional_coach",
        "summer_school", "student_support", "early_childhood",
        "sped/interventionist", "elementary", "secondary",
    }
    if new_category not in valid_categories:
        return JSONResponse(
            {"error": f"invalid category {new_category!r}", "valid": sorted(valid_categories)},
            status_code=400,
        )

    def _do():
        with app.db._cursor() as cur:
            cur.execute(
                """
                UPDATE title_categorizations
                   SET category = %s,
                       source = 'manual',
                       confidence = 1.0,
                       matched_pattern = 'manual:recategorized',
                       category_decided_at = NOW(),
                       reviewed = FALSE
                 WHERE title_lower = %s
                """,
                (new_category, title_lower),
            )
            cur.execute(
                "UPDATE jobs SET category = %s "
                "WHERE LOWER(title) = %s AND is_active = TRUE",
                (new_category, title_lower),
            )
            return cur.rowcount

    try:
        moved = await run_in_threadpool(_do)
        return JSONResponse({"ok": True, "moved_jobs": moved})
    except Exception as exc:
        logger.exception("recategorize_title failed: %s", exc)
        return JSONResponse({"error": str(exc)}, status_code=500)


@router.post("/api/admin/recent-categorizations/mark-wrong")
async def mark_recent_wrong(request: Request, _: None = Depends(require_admin)):
    """Mark a recently-included title as wrong — kicks it off the board.

    Body: {"title_lower": "...", "note": "optional"}

    Sets category to __EXCLUDED__ with source='manual' so the precedence
    rules in upsert_categorization keep it that way across future scrapes.
    Also flips reviewed=FALSE so it lands in /admin/review-queue for any
    follow-up triage.

    This is the audit surface for "did we accidentally include something?"
    — admin scans Recent Wins, hits this on anything that shouldn't be on
    the board, and the title vanishes on next scrape.
    """
    app = _get_app()
    try:
        body = await request.json()
    except Exception:
        body = {}
    title_lower = (body.get("title_lower") or "").strip().lower()
    if not title_lower:
        return JSONResponse({"error": "title_lower required"}, status_code=400)

    def _do():
        with app.db._cursor() as cur:
            cur.execute(
                """
                UPDATE title_categorizations
                   SET category = '__EXCLUDED__',
                       source = 'manual',
                       confidence = 1.0,
                       matched_pattern = 'manual:marked-wrong',
                       category_decided_at = NOW(),
                       reviewed = FALSE
                 WHERE title_lower = %s
                """,
                (title_lower,),
            )
            # Also deactivate any existing job rows with this title so the
            # board updates immediately without waiting for next scrape.
            cur.execute(
                "UPDATE jobs SET is_active = FALSE WHERE LOWER(title) = %s AND is_active = TRUE",
                (title_lower,),
            )
            return cur.rowcount

    try:
        deactivated = await run_in_threadpool(_do)
        return JSONResponse({"ok": True, "deactivated_jobs": deactivated})
    except Exception as exc:
        logger.exception("mark_recent_wrong failed: %s", exc)
        return JSONResponse({"error": str(exc)}, status_code=500)


@router.post("/api/admin/run-llm-monitor")
async def run_llm_monitor(request: Request, _: None = Depends(require_admin)):
    """Manually trigger the LLM categorization monitor.

    Same code as the weekly cron — useful when you've just shipped a
    pattern change and want immediate confirmation that Gemini agrees,
    rather than waiting until next Monday 06:00 UTC.
    """
    app = _get_app()
    try:
        from scripts.llm_categorization_monitor import run_monitor
        summary = await run_in_threadpool(run_monitor, app.db)
        return JSONResponse(summary)
    except Exception as exc:
        logger.exception("Manual LLM monitor failed: %s", exc)
        return JSONResponse({"error": str(exc)}, status_code=500)


@router.post("/api/admin/run-board-sweeper")
async def run_board_sweeper(request: Request, _: None = Depends(require_admin)):
    """Manually trigger the active board sweeper.

    Walks every active job on the public board and asks Gemini whether
    it's correctly categorized. Mismatches flow to /admin/review-queue.
    Same code as the weekly Wednesday cron — useful for a fresh audit
    after big rule changes without waiting for the next run.
    """
    app = _get_app()
    try:
        from scripts.active_board_sweeper import run_sweeper
        summary = await run_in_threadpool(run_sweeper, app.db)
        return JSONResponse(summary)
    except Exception as exc:
        logger.exception("Manual board sweeper failed: %s", exc)
        return JSONResponse({"error": str(exc)}, status_code=500)


@router.post("/api/admin/run-cluster-flagger")
async def run_cluster_flagger(request: Request, _: None = Depends(require_admin)):
    """Manually trigger the uncertainty cluster flagger.

    Returns the structured report directly so admin can review flagged
    clusters in the response without waiting for the Slack alert.
    """
    app = _get_app()
    try:
        from scripts.uncertainty_cluster_flagger import run_flagger
        summary = await run_in_threadpool(run_flagger, app.db)
        return JSONResponse(summary)
    except Exception as exc:
        logger.exception("Manual cluster flagger failed: %s", exc)
        return JSONResponse({"error": str(exc)}, status_code=500)


@router.get("/api/admin/active-jobs-by-category")
async def active_jobs_by_category(
    request: Request,
    category: str = "",
    limit: int = 1000,
    _: None = Depends(require_admin),
):
    """Every active job currently on the board, grouped by category.

    Used by the admin "Audit Active Board" panel — the full audit surface
    for "is anything wrong-categorized that's been on the board for a
    while?" Recent Wins only covers recent additions; this covers the
    long tail of jobs that have been around but might be miscategorized.

    Rows include title + district so you can disambiguate identically-
    titled jobs across districts. Same ✗/↻ actions wired to the existing
    mark-wrong / recategorize endpoints.
    """
    app = _get_app()
    cat_filter = category.strip()

    # Audit view skips out-of-state regions (Boston Metro, Chicago Suburbs)
    # — those districts are scraped but rarely audited from this dashboard
    # because the focus is Colorado coverage. They still appear on the
    # public board; this filter is admin-UX only.
    _AUDIT_EXCLUDED_REGIONS = ("Boston Metro", "Chicago Suburbs")

    def _query():
        with app.db._cursor() as cur:
            base_sql = """
                SELECT j.title, j.district, j.category, j.first_seen
                  FROM jobs j
                  LEFT JOIN districts d ON d.name = j.district
                 WHERE j.is_active = TRUE
                   AND COALESCE(d.region, '') NOT IN %s
            """
            params: list = [tuple(_AUDIT_EXCLUDED_REGIONS)]
            if cat_filter:
                base_sql += " AND j.category = %s"
                params.append(cat_filter)
            base_sql += " ORDER BY j.category, j.first_seen DESC LIMIT %s"
            params.append(int(limit))
            cur.execute(base_sql, tuple(params))
            return [
                {
                    "title": r[0],
                    "district": r[1],
                    "category": r[2],
                    "first_seen": r[3].isoformat() if r[3] else None,
                }
                for r in cur.fetchall()
            ]

    try:
        rows = await run_in_threadpool(_query)
    except Exception as exc:
        logger.exception("active-jobs-by-category failed: %s", exc)
        return JSONResponse({"error": str(exc)}, status_code=500)

    grouped: dict[str, list[dict]] = {}
    for r in rows:
        grouped.setdefault(r["category"] or "(none)", []).append(r)

    return JSONResponse({
        "total": len(rows),
        "filter": cat_filter or None,
        "categories": [
            {"category": cat, "count": len(items), "jobs": items}
            for cat, items in sorted(grouped.items(), key=lambda x: -len(x[1]))
        ],
    })


@router.get("/api/admin/recent-categorizations")
async def recent_categorizations(
    request: Request,
    days: int = 7,
    limit: int = 200,
    _: None = Depends(require_admin),
):
    """Return titles *newly included* on the board in the last `days`.

    "Newly included" = the row's *category* was decided/changed inside the
    window. This catches:
      - first-time-cached titles (category_decided_at = created_at = recent)
      - titles previously cached as __UNKNOWN__ that just got promoted to
        a real category via the regex retry on cache hit
      - admin manual overrides that landed on a real category
      - titles whose stale __EXCLUDED__ rows got flushed by section-hash
        invalidation and then re-categorized fresh

    We deliberately don't filter on last_seen_at — that gets bumped on
    every scrape and would surface titles that have been around forever.

    Falls back to created_at for legacy rows where category_decided_at
    hasn't been populated yet.
    """
    app = _get_app()

    def _query():
        with app.db._cursor() as cur:
            # JOIN with most-recent active job per title to attach a region
            # (used for the admin region filter). Many titles match multiple
            # districts; we pick one representative district via DISTINCT ON.
            cur.execute(
                """
                WITH rep AS (
                  SELECT DISTINCT ON (LOWER(title)) LOWER(title) AS tl, district
                    FROM jobs
                   WHERE is_active = TRUE
                ORDER BY LOWER(title), first_seen DESC
                )
                SELECT tc.title_lower, tc.category, tc.source, tc.matched_pattern,
                       tc.decided_by_section,
                       COALESCE(tc.category_decided_at, tc.created_at) AS decided_at,
                       tc.seen_count,
                       d.region AS region
                  FROM title_categorizations tc
                  LEFT JOIN rep ON rep.tl = tc.title_lower
                  LEFT JOIN districts d ON d.name = rep.district
                 WHERE tc.category NOT IN ('__EXCLUDED__', '__UNKNOWN__')
                   AND COALESCE(tc.category_decided_at, tc.created_at) > NOW() - INTERVAL '%s days'
              ORDER BY decided_at DESC
                 LIMIT %s
                """,
                (int(days), int(limit)),
            )
            return [
                {
                    "title": r[0],
                    "category": r[1],
                    "source": r[2],
                    "matched_pattern": r[3],
                    "decided_by_section": r[4],
                    "decided_at": r[5].isoformat() if r[5] else None,
                    "seen_count": r[6],
                    "region": r[7] or "",
                }
                for r in cur.fetchall()
            ]

    try:
        rows = await run_in_threadpool(_query)
    except Exception as exc:
        logger.error("recent-categorizations failed: %s", exc)
        return JSONResponse({"error": str(exc)}, status_code=500)

    # Group by category
    grouped: dict[str, list[dict]] = {}
    for r in rows:
        grouped.setdefault(r["category"], []).append(r)

    return JSONResponse({
        "total": len(rows),
        "days": days,
        "categories": [
            {"category": cat, "count": len(items), "titles": items}
            for cat, items in sorted(grouped.items(), key=lambda x: -len(x[1]))
        ],
    })


@router.get("/api/admin/review-queue")
async def review_queue(
    request: Request,
    max_confidence: float = 0.80,
    limit: int = 100,
    _: None = Depends(require_admin),
):
    """Return low-confidence LLM categorizations awaiting human review."""
    app = _get_app()
    try:
        rows = await run_in_threadpool(
            app.db.get_review_queue, max_confidence, limit
        )
    except Exception as exc:
        logger.error("Review queue query failed: %s", exc)
        return JSONResponse({"error": str(exc)}, status_code=500)
    return JSONResponse({"items": rows})


@router.post("/api/admin/review-queue/{title}/set-category")
async def set_manual_category(
    title: str,
    request: Request,
    _: None = Depends(require_admin),
):
    """Admin override for a cached categorization.

    Body: {"category": "secondary"}  (or "__EXCLUDED__" to mark as exclusion)
          {"mark_reviewed_only": true}  to clear the review flag without
                                         changing the category — used by the
                                         review queue's "Looks right" action.
    """
    import urllib.parse
    title_lower = urllib.parse.unquote(title).lower()
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body or {}
    app = _get_app()

    if body.get("mark_reviewed_only"):
        def _do():
            with app.db._cursor() as cur:
                cur.execute(
                    "UPDATE title_categorizations SET reviewed = TRUE WHERE title_lower = %s",
                    (title_lower,),
                )
        try:
            await run_in_threadpool(_do)
            return JSONResponse({"ok": True, "title": title_lower, "marked_reviewed": True})
        except Exception as exc:
            logger.error("Mark-reviewed update failed: %s", exc)
            return JSONResponse({"error": str(exc)}, status_code=500)

    category = body.get("category", "").strip()
    if not category:
        return JSONResponse({"error": "category required"}, status_code=400)
    try:
        await run_in_threadpool(
            app.db.set_manual_categorization, title_lower, category
        )
    except Exception as exc:
        logger.error("Manual categorization update failed: %s", exc)
        return JSONResponse({"error": str(exc)}, status_code=500)
    return JSONResponse({"ok": True, "title": title_lower, "category": category})


@router.get("/api/admin/version")
async def admin_version(request: Request, _: None = Depends(require_admin)):
    """Return the deployed commit SHA so you can verify what code is live."""
    import subprocess
    try:
        sha = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], stderr=subprocess.DEVNULL, timeout=2
        ).decode().strip()
    except Exception:
        sha = "unknown"
    try:
        msg = subprocess.check_output(
            ["git", "log", "-1", "--format=%s"], stderr=subprocess.DEVNULL, timeout=2
        ).decode().strip()
    except Exception:
        msg = ""
    try:
        ts = subprocess.check_output(
            ["git", "log", "-1", "--format=%cI"], stderr=subprocess.DEVNULL, timeout=2
        ).decode().strip()
    except Exception:
        ts = ""
    return JSONResponse({"commit": sha, "message": msg, "committed_at": ts})


@router.get("/api/admin/scrape-status")
async def admin_scrape_status(request: Request, _: None = Depends(require_admin)):
    """Return whether a scrape is currently running."""
    app = _get_app()
    return JSONResponse({"running": app._scrape_running})


@router.post("/api/admin/trigger-scrape")
async def trigger_scrape(
    request: Request,
    background_tasks: BackgroundTasks,
    _: None = Depends(require_admin),
):
    """Admin-only endpoint to manually trigger a full scrape run."""
    app = _get_app()

    if app._scrape_running:
        return {"message": "Scrape already in progress. Please wait for it to complete."}

    # run_scrape is synchronous/blocking — must run in a thread to avoid blocking the event loop
    async def _run_scrape_in_thread():
        await run_in_threadpool(app.run_scrape)

    background_tasks.add_task(_run_scrape_in_thread)
    return {"message": "Scrape triggered successfully. This will take several minutes to complete."}


@router.post("/api/admin/rescrape")
async def admin_rescrape_district(
    request: Request,
    background_tasks: BackgroundTasks,
    district: str = Query(..., description="District name"),
    _: None = Depends(require_admin),
):
    """Launch async re-scrape of a single district, return job_id for polling."""
    app = _get_app()

    job_id = _uuid.uuid4().hex[:10]
    tracker = app.job_tracker
    tracker.create(job_id, "rescrape", {
        "status": "running",
        "progress": "Starting\u2026",
        "result": None,
        "error": None,
    })

    async def _run():
        try:
            job = tracker.get_ref(job_id)

            def _cb(msg: str):
                job["progress"] = msg

            result = await run_in_threadpool(
                app._scrape_orchestrator.scrape_single, district, _cb
            )

            job["progress"] = "Finishing up\u2026"

            # Partially update the in-memory last scrape result (thread-safe)
            sr = app._last_scrape_result
            if sr is not None:
                with sr._lock:
                    sr.district_job_counts[district] = result.district_job_counts.get(district, 0)
                    if district in result.district_scrapers:
                        sr.district_scrapers[district] = result.district_scrapers[district]
                    # Remove from skipped now that it scraped successfully
                    sr.skipped_districts = [
                        d for d in getattr(sr, "skipped_districts", []) if d != district
                    ]
                    errors = getattr(sr, "district_errors", {})
                    if district in result.district_errors:
                        errors[district] = result.district_errors[district]
                    else:
                        errors.pop(district, None)
                    sr.district_errors = errors
                    if district in result.zero_job_districts:
                        if district not in sr.zero_job_districts:
                            sr.zero_job_districts.append(district)
                    else:
                        sr.zero_job_districts = [
                            d for d in sr.zero_job_districts if d != district
                        ]
                    sr.stale_districts = [
                        s for s in sr.stale_districts if s[0] != district
                    ]
                    sr.stale_districts.extend(
                        s for s in result.stale_districts if s[0] == district
                    )

            # Persist the updated in-memory result so it survives the next restart
            if app._last_scrape_result is not None:
                try:
                    from web.app import _scrape_result_to_dict
                    app.db.save_scrape_summary(
                        _scrape_result_to_dict(app._last_scrape_result, app._last_scrape_timestamp)
                    )
                except Exception as exc:
                    logger.warning("Failed to persist scrape summary after rescrape: %s", exc)

            jobs = result.district_job_counts.get(district, 0)
            prev = result.prev_counts.get(district, 0)

            # Fetch updated intelligence for the re-scraped district
            try:
                intel = await run_in_threadpool(app.db.get_district_intelligence)
                d_intel = intel.get(district, {})
            except Exception:
                d_intel = {}

            last_new_job = d_intel.get("last_new_job_found")
            job["status"] = "done"
            job["result"] = {
                "district": district,
                "jobs": jobs,
                "previous": prev,
                "change": jobs - prev,
                "scraper": result.district_scrapers.get(district, ""),
                "error": result.district_errors.get(district, ""),
                "stale": any(s[0] == district for s in result.stale_districts),
                "zero": jobs == 0,
                "disabled": district in result.auto_disabled_districts,
                "silent_failure": bool(d_intel.get("silent_failure", False)),
                "last_new_job": last_new_job.isoformat() if last_new_job else None,
                "new_24h": int(d_intel.get("new_24h", 0)),
                "new_prev_24h": int(d_intel.get("new_prev_24h", 0)),
            }
            tracker.flush(job_id)
        except ValueError as exc:
            job["status"] = "error"
            job["error"] = str(exc)
            tracker.flush(job_id)
        except Exception as exc:
            logger.error("Rescrape failed for %s: %s", district, exc)
            job["status"] = "error"
            job["error"] = str(exc)
            tracker.flush(job_id)

    background_tasks.add_task(_run)
    return JSONResponse({"job_id": job_id})


@router.get("/api/admin/rescrape/{job_id}")
async def admin_rescrape_status(job_id: str, request: Request, _: None = Depends(require_admin)):
    """Poll the status of an async rescrape job."""
    tracker = _get_app().job_tracker
    job = tracker.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    tracker.flush(job_id)
    return JSONResponse(job)


@router.post("/api/admin/dismiss-stale")
async def admin_dismiss_stale(request: Request, _: None = Depends(require_admin)):
    """Remove a district from the in-memory stale list without re-scraping."""
    app = _get_app()
    body = await request.json()
    district = (body.get("district") or "").strip()
    if not district:
        raise HTTPException(status_code=400, detail="district required")
    if app._last_scrape_result is not None:
        app._last_scrape_result.stale_districts = [
            s for s in app._last_scrape_result.stale_districts if s[0] != district
        ]
    logger.info("Admin dismissed stale alert for: %s", district)
    return JSONResponse({"ok": True, "district": district})


@router.post("/api/admin/dismiss-zero")
async def admin_dismiss_zero(request: Request, _: None = Depends(require_admin)):
    """Mark a zero-job district as acknowledged (removes from zero list until next scrape)."""
    app = _get_app()
    body = await request.json()
    district = (body.get("district") or "").strip()
    if not district:
        raise HTTPException(status_code=400, detail="district required")
    if app._last_scrape_result is not None:
        app._last_scrape_result.zero_job_districts = [
            d for d in app._last_scrape_result.zero_job_districts if d != district
        ]
    logger.info("Admin dismissed zero-job alert for: %s", district)
    return JSONResponse({"ok": True, "district": district})


@router.post("/api/admin/dismiss-missing-location")
async def admin_dismiss_missing_location(request: Request, _: None = Depends(require_admin)):
    """Dismiss a missing-location entry so it stops counting in the badge."""
    app = _get_app()
    body = await request.json()
    district = (body.get("district") or "").strip()
    title = (body.get("title") or "").strip()
    if not district or not title:
        raise HTTPException(status_code=400, detail="district and title required")
    await run_in_threadpool(app.db.dismiss_missing_location, district, title)
    logger.info("Admin dismissed missing-location: %s @ %s", title, district)
    return JSONResponse({"ok": True, "district": district, "title": title})


@router.post("/api/admin/dismiss-missing-location-alert")
async def admin_dismiss_missing_location_alert(
    request: Request, _: None = Depends(require_admin)
):
    """Dismiss the district-level missing-location anomaly banner.

    Removes the district from the red alert list AND auto-dismisses every
    missing-location entry currently attributed to that district, so the
    badge count drops to reflect the ack.
    """
    app = _get_app()
    body = await request.json()
    district = (body.get("district") or "").strip()
    if not district:
        raise HTTPException(status_code=400, detail="district required")

    if app._last_scrape_result is not None:
        app._last_scrape_result.missing_location_districts = [
            m for m in app._last_scrape_result.missing_location_districts
            if m[0] != district
        ]
        titles = [
            t for t, d in app._last_scrape_result.missing_location_jobs
            if d == district
        ]
        for title in titles:
            try:
                await run_in_threadpool(
                    app.db.dismiss_missing_location, district, title
                )
            except Exception as exc:
                logger.warning(
                    "Dismiss missing-location row failed for %s @ %s: %s",
                    title, district, exc,
                )

    logger.info("Admin dismissed missing-location alert for: %s", district)
    return JSONResponse({"ok": True, "district": district})


@router.post("/api/admin/dismiss-excluded")
async def admin_dismiss_excluded(
    request: Request, _: None = Depends(require_admin)
):
    """Dismiss entries from the Excluded Jobs admin list.

    Body fields (any combination):
      - ``district`` + ``title``: remove one entry
      - ``reason``:   remove every entry matching this exclusion reason
                      (e.g. ``"no category match"``)
      - ``all``:      if truthy, remove the entire list

    Returns the count of entries removed from ``_last_scrape_result``.
    """
    app = _get_app()
    body = await request.json()
    district = (body.get("district") or "").strip()
    title = (body.get("title") or "").strip()
    reason = (body.get("reason") or "").strip()
    clear_all = bool(body.get("all"))

    if not (clear_all or reason or (district and title)):
        raise HTTPException(
            status_code=400,
            detail="provide (district+title), reason, or all=true",
        )

    if app._last_scrape_result is None:
        return JSONResponse({"ok": True, "removed": 0})

    before = len(app._last_scrape_result.excluded_jobs)
    if clear_all:
        app._last_scrape_result.excluded_jobs = []
    elif reason:
        app._last_scrape_result.excluded_jobs = [
            (t, d, r) for t, d, r in app._last_scrape_result.excluded_jobs
            if r != reason
        ]
    else:
        tl = title.lower()
        app._last_scrape_result.excluded_jobs = [
            (t, d, r) for t, d, r in app._last_scrape_result.excluded_jobs
            if not (d == district and t.lower() == tl)
        ]
    removed = before - len(app._last_scrape_result.excluded_jobs)
    logger.info(
        "Admin dismissed excluded jobs: removed=%d reason=%r all=%s district=%r title=%r",
        removed, reason, clear_all, district, title,
    )
    return JSONResponse({"ok": True, "removed": removed})


@router.post("/api/admin/enable-district")
async def admin_enable_district(
    request: Request,
    district: str = Query(..., description="District name to re-enable"),
    _: None = Depends(require_admin),
):
    """Re-enable a district that was auto-disabled after consecutive zero-job runs."""
    app = _get_app()

    try:
        await run_in_threadpool(app.db.set_district_active, district, True)
        logger.info("Admin re-enabled district: %s", district)
        return JSONResponse({"success": True, "district": district, "message": f"{district} re-enabled."})
    except Exception as exc:
        logger.error("Failed to re-enable district %s: %s", district, exc)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/api/admin/delete-district")
async def admin_delete_district(
    request: Request,
    name: str = Query(..., description="District name to delete (exact match)"),
    _: None = Depends(require_admin),
):
    """Drop a district row from the DB and deactivate any of its jobs.

    Built for orphan cleanup — districts that exist in `districts` but
    are no longer in `config/district_registry.yaml` (the YAML→DB sync
    is insert-only, never deletes). Without this endpoint there's no
    in-app way to remove them.

    Marks all of the district's jobs `is_active = FALSE` rather than
    DELETEing — preserves historical posting data for analytics.
    """
    app = _get_app()
    try:
        def _drop():
            with app.db._cursor() as cur:
                cur.execute(
                    "UPDATE jobs SET is_active = FALSE WHERE district = %s "
                    "AND is_active = TRUE",
                    (name,),
                )
                jobs_deactivated = cur.rowcount
                cur.execute(
                    "DELETE FROM districts WHERE name = %s RETURNING name",
                    (name,),
                )
                deleted = cur.fetchone() is not None
            return deleted, jobs_deactivated
        deleted, jobs_deactivated = await run_in_threadpool(_drop)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"District {name!r} not found")
        # Prune from the in-memory scrape result so the dashboard stops
        # rendering it after the next reload.
        if app._last_scrape_result is not None:
            r = app._last_scrape_result
            r.district_job_counts = {k: v for k, v in r.district_job_counts.items() if k != name}
            r.prev_counts = {k: v for k, v in r.prev_counts.items() if k != name}
            r.district_scrapers = {k: v for k, v in r.district_scrapers.items() if k != name}
            r.auto_disabled_districts = [d for d in r.auto_disabled_districts if d != name]
            r.skipped_districts = [d for d in r.skipped_districts if d != name]
        logger.info("Admin deleted district %r (deactivated %d jobs)", name, jobs_deactivated)
        return JSONResponse({
            "success": True, "name": name, "jobs_deactivated": jobs_deactivated,
        })
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Failed to delete district %s: %s", name, exc)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/api/admin/enable-all-disabled")
async def admin_enable_all_disabled(
    request: Request,
    _: None = Depends(require_admin),
):
    """Bulk re-enable every currently-inactive district in one DB pass.

    Built for end-of-school-year cleanup when the auto-disable circuit
    breaker has flagged a wave of districts that legitimately just have
    no postings (May–July). Single UPDATE — no scraping is triggered, so
    this can't OOM the worker the way firing N parallel rescrapes can.
    Next scheduled scrape (04:00/20:00 UTC) will pick them up.
    """
    app = _get_app()
    try:
        def _flip():
            # `districts` table uses `active`, not `is_active` — that's a
            # `jobs` table column. Earlier version had this wrong and
            # silently 500'd; verified against postgres_db._create_tables.
            with app.db._cursor() as cur:
                cur.execute(
                    "UPDATE districts SET active = TRUE "
                    "WHERE active = FALSE RETURNING name"
                )
                return [row[0] for row in cur.fetchall()]
        names = await run_in_threadpool(_flip)
        # Also prune the in-memory auto_disabled_districts list so the
        # admin dashboard reflects the change immediately on next load.
        if app._last_scrape_result is not None and names:
            cleared = set(names)
            app._last_scrape_result.auto_disabled_districts = [
                d for d in app._last_scrape_result.auto_disabled_districts
                if d not in cleared
            ]
        logger.info("Bulk-enabled %d districts: %s", len(names), names)
        return JSONResponse({"success": True, "count": len(names), "districts": names})
    except Exception as exc:
        logger.error("Bulk re-enable failed: %s", exc)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/admin/districts")
async def admin_list_districts(request: Request, _: None = Depends(require_admin)):
    """List all districts with their active status."""
    app = _get_app()
    try:
        districts = await run_in_threadpool(app.db.get_districts, False)
        return JSONResponse([
            {"name": d["name"], "active": d.get("active", True), "scraper": d.get("scraper", "")}
            for d in districts
        ])
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/api/admin/add-district")
async def admin_add_district(
    request: Request,
    _: None = Depends(require_admin),
):
    """Add a new district to the database."""
    app = _get_app()
    body = await request.json()
    try:
        name = body.get("name", "").strip()
        region = body.get("region", "").strip()
        city_state = body.get("city_state", "").strip()
        url = body.get("url", "").strip()
        scraper = body.get("scraper", "generic_html").strip()
        notes = body.get("notes", "").strip()

        if not name or not url:
            raise HTTPException(status_code=422, detail="name and url are required")

        await run_in_threadpool(
            app.db.add_district, name, region, url, scraper=scraper, notes=notes, city_state=city_state
        )
        logger.info("Admin added district: %s", name)
        return JSONResponse({"success": True, "district": name})
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/api/admin/toggle-district")
async def admin_toggle_district(
    request: Request,
    district: str = Query(..., description="District name"),
    active: bool = Query(..., description="Set active status"),
    _: None = Depends(require_admin),
):
    """Toggle a district's active status."""
    app = _get_app()
    try:
        await run_in_threadpool(app.db.set_district_active, district, active)
        status = "enabled" if active else "disabled"
        logger.info("Admin %s district: %s", status, district)
        return JSONResponse({"success": True, "district": district, "active": active})
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/api/admin/districts/{name}/clear-pdf-recoveries")
async def admin_clear_pdf_recoveries(
    name: str, request: Request, _: None = Depends(require_admin)
):
    """Clear (mark cleared_at) all active pdf_recovery_log rows for a district.

    Called from the admin District Health row's "Clear audit" button after the
    user has visually confirmed the auto-recovered PDFs render correctly.
    """
    app = _get_app()
    district = (name or "").strip()
    if not district:
        raise HTTPException(status_code=422, detail="district is required")
    try:
        cleared = await run_in_threadpool(app.db.clear_pdf_recoveries, district)
        return JSONResponse({"success": True, "district": district, "cleared": cleared})
    except Exception:
        logger.exception("clear_pdf_recoveries failed for %r", district)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/api/admin/clear-repair")
async def admin_clear_repair(request: Request, _: None = Depends(require_admin)):
    """Toggle the needs_repair flag for a district (circuit breaker on/off)."""
    app = _get_app()
    body = await request.json()
    district = str(body.get("district", "")).strip()
    if not district:
        raise HTTPException(status_code=422, detail="district is required")
    set_repair = body.get("set_repair", False)
    try:
        await run_in_threadpool(app.db.set_district_needs_repair, district, set_repair)
        result = getattr(app, "_last_scrape_result", None)
        if set_repair:
            # Taking offline — add to skipped set
            if result is not None:
                skipped = getattr(result, "skipped_districts", [])
                if district not in skipped:
                    skipped.append(district)
            return JSONResponse({"success": True, "message": f"{district} taken offline."})
        else:
            # Bringing online — log clean run + remove from skipped
            await run_in_threadpool(
                app.db.log_scrape_run, district, 0, 0, 0,
                "", 0.0, "reset",
            )
            if result is not None:
                skipped = getattr(result, "skipped_districts", [])
                if district in skipped:
                    skipped.remove(district)
            return JSONResponse({"success": True, "message": f"{district} cleared for scraping."})
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/admin/scraper-health")
async def admin_scraper_health(request: Request, _: None = Depends(require_admin)):
    """Admin health dashboard: slowest scrapers, repair status, job volume delta.

    Returns:
        - slowest_scrapers: top 3 slowest by avg duration
        - needs_repair: districts currently in NEEDS_REPAIR
        - stale_districts: districts with no new job in 7+ days
        - job_volume: total jobs found in last 24h vs prior 24h
    """
    app = _get_app()

    db = app.db

    # Top 3 slowest scrapers (by avg duration over last 7 days)
    try:
        with db._cursor() as cur:
            cur.execute("""
                SELECT district, AVG(duration_seconds) AS avg_duration,
                       COUNT(*) AS runs
                FROM scrape_runs
                WHERE run_time >= NOW() - INTERVAL '7 days'
                  AND (errors = '' OR errors IS NULL)
                GROUP BY district
                HAVING COUNT(*) >= 2
                ORDER BY avg_duration DESC
                LIMIT 3;
            """)
            slowest = [
                {"district": r[0], "avg_seconds": round(r[1], 1), "runs": r[2]}
                for r in cur.fetchall()
            ]
    except Exception:
        slowest = []

    # Districts needing repair
    try:
        repair_list = db.get_districts_needing_repair()
    except Exception:
        repair_list = []

    # Stale districts: no new job in 7+ days
    try:
        with db._cursor() as cur:
            cur.execute("""
                SELECT d.name, MAX(j.first_seen) AS last_new_job
                FROM districts d
                LEFT JOIN jobs j ON j.district = d.name AND j.is_active = TRUE
                WHERE d.active = TRUE
                GROUP BY d.name
                HAVING MAX(j.first_seen) IS NULL
                    OR MAX(j.first_seen) < NOW() - INTERVAL '7 days'
                ORDER BY last_new_job ASC NULLS FIRST;
            """)
            stale = [
                {"district": r[0], "last_new_job": r[1].isoformat() if r[1] else None}
                for r in cur.fetchall()
            ]
    except Exception:
        stale = []

    # Job volume: last 24h vs prior 24h
    try:
        with db._cursor() as cur:
            cur.execute("""
                SELECT
                    COALESCE(SUM(new_jobs) FILTER (
                        WHERE run_time >= NOW() - INTERVAL '24 hours'
                    ), 0) AS last_24h,
                    COALESCE(SUM(new_jobs) FILTER (
                        WHERE run_time >= NOW() - INTERVAL '48 hours'
                          AND run_time < NOW() - INTERVAL '24 hours'
                    ), 0) AS prev_24h
                FROM scrape_runs;
            """)
            row = cur.fetchone()
            volume = {"last_24h": row[0], "prev_24h": row[1], "delta": row[0] - row[1]}
    except Exception:
        volume = {"last_24h": 0, "prev_24h": 0, "delta": 0}

    return JSONResponse({
        "slowest_scrapers": slowest,
        "needs_repair": repair_list,
        "stale_districts": stale,
        "job_volume": volume,
    })
