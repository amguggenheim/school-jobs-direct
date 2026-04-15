"""Analytics API routes.

Extracted from web/app.py — no logic changes, just moved to its own module.

Endpoints:
  GET   /api/admin/analytics
  GET   /api/analytics/jobs-by-district
  GET   /api/analytics/posting-trends
  GET   /api/analytics/top-titles
  GET   /api/analytics/top-categories
  GET   /api/analytics/district-history
  GET   /api/admin/subscribers
  GET   /api/analytics/subscriber-growth
  GET   /api/analytics/salary-comparison
  GET   /api/analytics/job-lifecycle
  POST  /api/analytics/ask
  GET   /api/analytics/starter-questions
  POST  /api/log-time
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from web.auth import require_admin

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Analytics"])


def _get_app():
    """Late import to avoid circular dependency. Returns web.app module."""
    import web.app as _app
    return _app


def _ip_hash(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    ip = forwarded.split(",")[0].strip() if forwarded else (
        request.client.host if request.client else "unknown"
    )
    return hashlib.sha256(ip.encode()).hexdigest()[:16]


@router.post("/api/log-time")
async def log_time(request: Request):
    """Record time-on-page sent by the frontend beacon. No auth required."""
    try:
        body = await request.json()
        path = str(body.get("path", "/"))[:200]
        seconds = int(body.get("seconds", 0))
        if seconds < 1 or seconds > 3600:
            return JSONResponse({"ok": False})
        ip_hash = _ip_hash(request)
        db = _get_app().db
        await run_in_threadpool(db.log_time_on_page, path, ip_hash, seconds)
        return JSONResponse({"ok": True})
    except Exception as exc:
        logger.debug("log_time: %s", exc)
        return JSONResponse({"ok": False})


@router.get("/api/admin/analytics")
async def admin_analytics(
    request: Request,
    days: int = Query(30, description="Number of days to analyze"),
    exclude_self: bool = Query(False, description="Exclude the requesting admin's own visits"),
    _: None = Depends(require_admin),
):
    """Admin-only endpoint to view site analytics."""
    db = _get_app().db
    exclude_ip = _ip_hash(request) if exclude_self else None
    try:
        stats = await run_in_threadpool(db.get_pageview_stats, days, exclude_ip)
        # Augment with subscriber + active-job counts for the header stat cards
        try:
            stats["total_subscribers"] = await run_in_threadpool(db.count_subscribers)
        except Exception:
            stats["total_subscribers"] = 0
        try:
            ninety_days_ago = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
            stats["active_jobs"] = await run_in_threadpool(db.count_jobs_since, ninety_days_ago)
        except Exception:
            stats["active_jobs"] = 0
        return JSONResponse(stats)
    except Exception as e:
        logger.error(f"Failed to get analytics: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/analytics/jobs-by-district")
async def analytics_jobs_by_district(
    request: Request,
    days: int = Query(90, ge=1, le=730),
    start_date: str = Query(None, description="YYYY-MM-DD, overrides days when paired with end_date"),
    end_date: str = Query(None, description="YYYY-MM-DD exclusive"),
    _: None = Depends(require_admin),
):
    """Posting counts per district. Pass start_date+end_date for school-year queries."""
    db = _get_app().db
    try:
        return JSONResponse(
            await run_in_threadpool(db.get_jobs_by_district, days, start_date, end_date)
        )
    except Exception as exc:
        logger.error("analytics_jobs_by_district: %s", exc)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/analytics/posting-trends")
async def analytics_posting_trends(
    request: Request,
    days: int = Query(90, ge=1, le=730),
    start_date: str = Query(None, description="YYYY-MM-DD, overrides days when paired with end_date"),
    end_date: str = Query(None, description="YYYY-MM-DD exclusive"),
    district: str = Query(None, description="Filter to a single district"),
    _: None = Depends(require_admin),
):
    """Daily new-job counts. Pass start_date+end_date for school-year queries."""
    db = _get_app().db
    try:
        return JSONResponse(
            await run_in_threadpool(db.get_posting_trends, days, start_date, end_date, district)
        )
    except Exception as exc:
        logger.error("analytics_posting_trends: %s", exc)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/analytics/top-titles")
async def analytics_top_titles(
    request: Request,
    days: int = Query(90, ge=1, le=730),
    limit: int = Query(20, ge=1, le=100),
    start_date: str = Query(None),
    end_date: str = Query(None),
    _: None = Depends(require_admin),
):
    """Most-posted job titles. Pass start_date+end_date for school-year queries."""
    db = _get_app().db
    try:
        return JSONResponse(
            await run_in_threadpool(db.get_top_job_titles, days, limit, start_date, end_date)
        )
    except Exception as exc:
        logger.error("analytics_top_titles: %s", exc)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/analytics/top-categories")
async def analytics_top_categories(
    request: Request,
    days: int = Query(90, ge=1, le=730),
    limit: int = Query(10, ge=1, le=50),
    start_date: str = Query(None),
    end_date: str = Query(None),
    _: None = Depends(require_admin),
):
    """Job counts by category. Pass start_date+end_date for school-year queries."""
    db = _get_app().db
    try:
        return JSONResponse(
            await run_in_threadpool(db.get_top_categories, days, limit, start_date, end_date)
        )
    except Exception as exc:
        logger.error("analytics_top_categories: %s", exc)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/analytics/district-history")
async def analytics_district_history(
    request: Request,
    district: str = Query(...),
    months: int = Query(12, ge=1, le=60),
    _: None = Depends(require_admin),
):
    """Monthly posting counts for a single district."""
    db = _get_app().db
    try:
        return JSONResponse(
            await run_in_threadpool(db.get_district_posting_history, district, months)
        )
    except Exception as exc:
        logger.error("analytics_district_history: %s", exc)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/admin/subscribers")
async def admin_list_subscribers(request: Request, _: None = Depends(require_admin)):
    """Return all active subscribers for admin view."""
    db = _get_app().db
    try:
        rows = await run_in_threadpool(db.get_all_subscribers)
        for row in rows:
            for k, v in row.items():
                if hasattr(v, "isoformat"):
                    row[k] = v.isoformat()
        return JSONResponse(rows)
    except Exception as exc:
        logger.error("admin_list_subscribers: %s", exc)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.delete("/api/admin/subscribers/{email}")
async def admin_unsubscribe(email: str, request: Request, _: None = Depends(require_admin)):
    """Admin-only: deactivate a subscriber by email."""
    db = _get_app().db
    try:
        success = await run_in_threadpool(db.admin_deactivate_subscriber, email)
        if not success:
            raise HTTPException(status_code=404, detail="Subscriber not found or already inactive")
        return JSONResponse({"ok": True})
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("admin_unsubscribe: %s", exc)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/analytics/subscriber-growth")
async def analytics_subscriber_growth(
    request: Request,
    days: int = Query(90, ge=1, le=730),
    _: None = Depends(require_admin),
):
    """Daily subscriber signups over the last N days."""
    db = _get_app().db
    try:
        return JSONResponse(await run_in_threadpool(db.get_subscriber_growth, days))
    except Exception as exc:
        logger.error("analytics_subscriber_growth: %s", exc)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/analytics/salary-comparison")
async def analytics_salary_comparison(
    request: Request,
    lane: str = Query("BA"),
    experience: int = Query(0, ge=0, le=35),
    _: None = Depends(require_admin),
):
    """Compare entry salaries across all districts for a given lane + experience step."""
    db = _get_app().db
    try:
        return JSONResponse(
            await run_in_threadpool(db.get_salary_comparison, lane, experience)
        )
    except Exception as exc:
        logger.error("analytics_salary_comparison: %s", exc)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/analytics/job-lifecycle")
async def analytics_job_lifecycle(
    request: Request,
    district: str = Query(None),
    _: None = Depends(require_admin),
):
    """Active/inactive job counts and average days-active (all districts or one)."""
    db = _get_app().db
    try:
        return JSONResponse(
            await run_in_threadpool(db.get_job_lifecycle_stats, district)
        )
    except Exception as exc:
        logger.error("analytics_job_lifecycle: %s", exc)
        raise HTTPException(status_code=500, detail="Internal server error")


# ---------------------------------------------------------------------------
# Gemini query-picker  POST /api/analytics/ask
# ---------------------------------------------------------------------------

# The 8 pre-built queries Gemini can route to. Each entry describes the query
# so Gemini understands what data it returns and what params it needs.
_ANALYTICS_QUERIES: dict = {
    "jobs_by_district": {
        "description": (
            "How many jobs were posted per district. "
            "Accepts: days (int, default 90), start_date (str YYYY-MM-DD), end_date (str YYYY-MM-DD). "
            "For a school year use start_date/end_date: school year 2024-2025 = start_date '2024-07-01', end_date '2025-07-01'."
        ),
        "params": {"days": int, "start_date": str, "end_date": str},
        "defaults": {"days": 90},
    },
    "posting_trends": {
        "description": (
            "Daily new job postings over time. "
            "Accepts: days (int, default 90), start_date (str YYYY-MM-DD), end_date (str YYYY-MM-DD). "
            "For a school year use start_date/end_date: school year 2024-2025 = start_date '2024-07-01', end_date '2025-07-01'."
        ),
        "params": {"days": int, "start_date": str, "end_date": str},
        "defaults": {"days": 90},
    },
    "top_titles": {
        "description": (
            "Most common job titles posted. "
            "Accepts: days (int, default 90), limit (int, default 20), "
            "start_date (str YYYY-MM-DD), end_date (str YYYY-MM-DD)."
        ),
        "params": {"days": int, "limit": int, "start_date": str, "end_date": str},
        "defaults": {"days": 90, "limit": 20},
    },
    "top_categories": {
        "description": (
            "Jobs grouped by category (teacher, admin, para, etc). "
            "Accepts: days (int, default 90), limit (int, default 10), "
            "start_date (str YYYY-MM-DD), end_date (str YYYY-MM-DD)."
        ),
        "params": {"days": int, "limit": int, "start_date": str, "end_date": str},
        "defaults": {"days": 90, "limit": 10},
    },
    "district_history": {
        "description": (
            "Monthly posting history for a single district. "
            "Accepts: district (str, partial name OK — e.g. 'Aurora' matches 'Aurora Public Schools'), "
            "months (int, default 12)."
        ),
        "params": {"district": str, "months": int},
        "defaults": {"months": 12},
    },
    "subscriber_growth": {
        "description": "Daily subscriber signups over time. Accepts: days (int, default 90).",
        "params": {"days": int},
        "defaults": {"days": 90},
    },
    "salary_comparison": {
        "description": (
            "Compare salary amounts across districts for a specific education lane, years of experience, "
            "and optionally a specific school year. "
            "Accepts: lane (str, e.g. BA, MA, MA+30, PhD), experience (int 0-35), "
            "school_year (str, e.g. '2024-2025' or '2025-2026'). Default: BA lane, 0 years, all years."
        ),
        "params": {"lane": str, "experience": int, "school_year": str},
        "defaults": {"lane": "BA", "experience": 0},
    },
    "salary_yoy": {
        "description": (
            "Side-by-side comparison of 2024-2025 vs 2025-2026 salaries per district for a specific "
            "education lane and years of experience. Shows dollar amounts for both years and % change. "
            "Accepts: lane (str, e.g. BA, MA, MA+30, PhD), experience (int 0-35). Default: BA, 0 years. "
            "Use this when the user asks to compare years, see raises, or year-over-year salary changes."
        ),
        "params": {"lane": str, "experience": int},
        "defaults": {"lane": "BA", "experience": 0},
    },
    "salary_lane_compare": {
        "description": (
            "Compare BA, MA, MA+30, and PhD salaries side by side across all districts at a specific "
            "years-of-experience step and school year. Great for showing how much a degree upgrade is worth. "
            "Accepts: experience (int 0-35), school_year (str, default '2025-2026'). "
            "Use this when the user asks to compare degrees/lanes against each other, asks how much a "
            "master's degree is worth, or wants to see all lanes at once for a given experience level."
        ),
        "params": {"experience": int, "school_year": str},
        "defaults": {"experience": 0, "school_year": "2025-2026"},
    },
    "job_lifecycle": {
        "description": (
            "Active vs inactive job counts and average days a posting stays active. "
            "Accepts: district (str, partial name OK — omit for all districts)."
        ),
        "params": {"district": str},
        "defaults": {},
    },
}

_ANALYTICS_QUERY_PICKER_PROMPT = """\
You are a query-routing assistant for a K-12 school district job board analytics platform.

Available pre-built queries:
{query_catalog}

User question: {question}

Rules:
1. Pick the single best query_id from the list above.
2. Extract any parameters mentioned (district name, days, lane, experience, school year).
3. For school year references like "2024-2025 school year", set:
   start_date = "2024-07-01", end_date = "2025-07-01"
4. For district params, use the EXACT name fragment the user gave — the system
   will fuzzy-match it to the real district name. Do NOT guess the full name.
5. Use defaults for any parameters not mentioned.
6. Lane (education_lane) translation — always output the canonical form:
   bachelor | bachelor's | BA | "4-year degree" | "undergrad" → "BA"
   master | master's | MA | "graduate degree" → "MA"
   "master's +30" | "MA+30" | "master plus 30" | "master's 30" → "MA+30"
   PhD | doctorate | EdD | "doctoral" → "PhD"
7. Experience (years) translation:
   "entry" | "starting" | "year 0" | "0 years" → 0
   "5 years" | "step 5" | "year 5" → 5
   "10 years" | "step 10" | "10th year" → 10
   etc.
8. When the user wants to compare MULTIPLE lanes/degrees at one experience level,
   use salary_lane_compare (not salary_comparison).
9. When the user asks about year-over-year raises or compares 2024-2025 to 2025-2026,
   use salary_yoy.

Respond ONLY with a JSON object in this exact structure:
{{
  "query_id": "<one of the query_ids above>",
  "params": {{}},
  "explanation": "<one sentence describing what data this returns>"
}}

No markdown fences, no extra keys, no commentary outside the JSON.
"""

# Pre-built "starter questions" shown on the frontend to guide users
ANALYTICS_STARTER_QUESTIONS = [
    "Compare BA, MA, and MA+30 entry salaries across districts in 2025-2026",
    "Compare BA, MA, and MA+30 salaries at 10 years experience in 2025-2026",
    "Compare 2024-2025 vs 2025-2026 BA entry salaries — who gave the biggest raises?",
    "Which districts pay the most for a master's degree teacher at year 5?",
    "Compare MA+30 salary at step 15 across all districts in 2025-2026",
    "Which districts posted the most jobs in the last 90 days?",
    "Show Cherry Creek's monthly posting history for the past year",
    "What are the most common job titles posted this year?",
]

_ANALYTICS_QUERY_HANDLERS = {
    "jobs_by_district": lambda db, p: db.get_jobs_by_district(
        p.get("days", 90), p.get("start_date"), p.get("end_date")
    ),
    "posting_trends": lambda db, p: db.get_posting_trends(
        p.get("days", 90), p.get("start_date"), p.get("end_date")
    ),
    "top_titles": lambda db, p: db.get_top_job_titles(
        p.get("days", 90), p.get("limit", 20), p.get("start_date"), p.get("end_date")
    ),
    "top_categories": lambda db, p: db.get_top_categories(
        p.get("days", 90), p.get("limit", 10), p.get("start_date"), p.get("end_date")
    ),
    "district_history": lambda db, p: db.get_district_posting_history(
        p.get("district", ""), p.get("months", 12)
    ),
    "subscriber_growth": lambda db, p: db.get_subscriber_growth(p.get("days", 90)),
    "salary_comparison": lambda db, p: db.get_salary_comparison(
        p.get("lane", "BA"), p.get("experience", 0), p.get("school_year")
    ),
    "salary_yoy": lambda db, p: db.get_salary_yoy(
        p.get("lane", "BA"), p.get("experience", 0)
    ),
    "salary_lane_compare": lambda db, p: db.get_salary_lane_compare(
        p.get("experience", 0), p.get("school_year", "2025-2026")
    ),
    "job_lifecycle": lambda db, p: db.get_job_lifecycle_stats(p.get("district")),
}


def _run_query_picker(question: str) -> dict:
    """Call Gemini to map a natural-language question to a pre-built query. Synchronous."""
    try:
        from google import genai  # type: ignore
    except ImportError:
        raise HTTPException(status_code=503, detail="google-genai package not installed on server.")

    api_key = os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        raise HTTPException(status_code=503, detail="GOOGLE_API_KEY not configured.")

    catalog_lines = []
    for qid, meta in _ANALYTICS_QUERIES.items():
        catalog_lines.append(f'  "{qid}": {meta["description"]}')
    catalog_text = "\n".join(catalog_lines)

    prompt = _ANALYTICS_QUERY_PICKER_PROMPT.format(
        query_catalog=catalog_text,
        question=question,
    )

    from web.services import gemini_budget
    if not gemini_budget.allow():
        raise HTTPException(status_code=503, detail="Analytics AI is paused — monthly Gemini cap reached.")

    client = genai.Client(api_key=api_key)
    try:
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=[prompt],
        )
        gemini_budget.record(response, model="gemini-2.5-flash")
        raw_text = response.text.strip()
    except Exception as exc:
        # Gemini API failure (rate limit, network, quota) — surface as 502 not 500
        logger.error("Gemini query picker API call failed: %s", exc)
        raise HTTPException(status_code=502, detail="Analytics query service unavailable. Please try again.")

    # Strip markdown fences if present
    if raw_text.startswith("```"):
        raw_text = raw_text.split("```")[1]
        if raw_text.startswith("json"):
            raw_text = raw_text[4:]
        raw_text = raw_text.strip()

    try:
        result = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Gemini returned unparseable response: {raw_text[:200]}"
        ) from exc

    allowed_keys = {"query_id", "params", "explanation"}
    return {k: v for k, v in result.items() if k in allowed_keys}


@router.post("/api/analytics/ask")
async def analytics_ask(
    request: Request,
    _: None = Depends(require_admin),
):
    """Natural-language analytics question → Gemini picks a query → returns data.

    Body: {"question": "How many jobs did Cherry Creek post this year?"}
    Response: {"query_id", "params", "explanation", "data", "starter_questions"}
    """
    db = _get_app().db

    body = await request.json()
    question = str(body.get("question", "")).strip()
    if not question:
        raise HTTPException(status_code=400, detail="question is required.")
    if len(question) > 500:
        raise HTTPException(status_code=400, detail="question must be under 500 characters.")

    # Step 1: Gemini picks the query
    try:
        picked = await run_in_threadpool(_run_query_picker, question)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Query picker failed: %s", exc)
        raise HTTPException(status_code=500, detail="Query picker failed")

    query_id = picked.get("query_id", "")
    params = picked.get("params") or {}
    explanation = picked.get("explanation", "")

    handler = _ANALYTICS_QUERY_HANDLERS.get(query_id)
    if not handler:
        raise HTTPException(
            status_code=422,
            detail=f"Gemini returned unknown query_id: {query_id!r}. Valid: {list(_ANALYTICS_QUERY_HANDLERS)}",
        )

    # Coerce params to expected types
    meta_params = _ANALYTICS_QUERIES.get(query_id, {}).get("params", {})
    coerced: dict = {}
    for k, v in params.items():
        if k in meta_params:
            try:
                coerced[k] = meta_params[k](v)
            except (ValueError, TypeError):
                coerced[k] = v
        else:
            coerced[k] = v

    # Step 2: Fuzzy-match any district parameter to actual DB names
    # Gemini returns whatever fragment the user said — resolve it before the query runs.
    district_raw = coerced.get("district")
    if district_raw:
        try:
            matches = await run_in_threadpool(db.fuzzy_match_district, str(district_raw))
        except Exception:
            matches = []

        if len(matches) == 1:
            # Unambiguous — rewrite the param silently
            coerced["district"] = matches[0]
        elif len(matches) > 1:
            # Ambiguous — return disambiguation, skip the DB query
            return JSONResponse({
                "query_id": query_id,
                "params": coerced,
                "explanation": None,
                "data": None,
                "disambiguation": {
                    "field": "district",
                    "input": district_raw,
                    "matches": matches,
                    "message": f"'{district_raw}' matches {len(matches)} districts. Which did you mean?",
                },
                "starter_questions": ANALYTICS_STARTER_QUESTIONS,
            })
        else:
            # No match — return a helpful error without crashing
            return JSONResponse({
                "query_id": query_id,
                "params": coerced,
                "explanation": None,
                "data": None,
                "error": f"No district found matching '{district_raw}'. Try a shorter name fragment.",
                "starter_questions": ANALYTICS_STARTER_QUESTIONS,
            })

    # Step 3: Run the pre-built query
    try:
        data = await run_in_threadpool(handler, db, coerced)
    except Exception as exc:
        logger.error("Analytics query %s failed: %s", query_id, exc)
        raise HTTPException(status_code=500, detail="Query execution failed")

    return JSONResponse({
        "query_id": query_id,
        "params": coerced,
        "explanation": explanation,
        "data": data,
        "starter_questions": ANALYTICS_STARTER_QUESTIONS,
    })


@router.get("/api/analytics/starter-questions")
async def analytics_starter_questions(request: Request, _: None = Depends(require_admin)):
    """Return the pre-built starter questions for the analytics chatbot UI."""
    return JSONResponse({"questions": ANALYTICS_STARTER_QUESTIONS})


# ── Trends endpoints ──────────────────────────────────────────────────────


@router.get("/api/admin/trends/progression")
async def trends_progression(
    request: Request,
    district: str = Query(..., description="District name"),
    lane: str = Query("MA", description="Education lane"),
    school_year: str = Query("2025-2026", description="School year"),
    _: None = Depends(require_admin),
):
    """Return salary at every experience step for a district/lane/year."""
    db = _get_app().db
    data = await run_in_threadpool(db.get_salary_progression, district, lane, school_year)
    return JSONResponse({"district": district, "lane": lane, "school_year": school_year, "steps": data})


@router.get("/api/admin/trends/anomalies")
async def trends_anomalies(request: Request, _: None = Depends(require_admin)):
    """Return salary anomalies between the two most recent school years."""
    db = _get_app().db
    alerts = await run_in_threadpool(db.get_salary_anomalies)
    return JSONResponse({"alerts": alerts})


@router.get("/api/admin/trends/salary-distribution")
async def trends_salary_distribution(
    request: Request,
    lane: str = Query("ba", description="Lane prefix: ba, ma, phd"),
    _: None = Depends(require_admin),
):
    """Entry salary distribution histogram across all districts."""
    db = _get_app().db
    data = await run_in_threadpool(db.get_entry_salary_distribution, lane)
    return JSONResponse(data)


@router.get("/api/admin/trends/posting-duration")
async def trends_posting_duration(
    request: Request,
    district: str = Query(None, description="Filter to a single district"),
    _: None = Depends(require_admin),
):
    """Average posting duration by category and district."""
    db = _get_app().db
    data = await run_in_threadpool(db.get_posting_duration_stats, district)
    return JSONResponse(data)


@router.get("/api/admin/trends/hot-roles")
async def trends_hot_roles(
    request: Request,
    days: int = Query(30, ge=7, le=365),
    district: str = Query(None, description="Filter to a single district"),
    _: None = Depends(require_admin),
):
    """Roles posted by 3+ districts in the last N days, or all roles for a single district."""
    db = _get_app().db
    data = await run_in_threadpool(db.get_hot_roles, days, district)
    return JSONResponse({"roles": data, "days": days})


@router.get("/api/admin/trends/seasonality")
async def trends_seasonality(
    request: Request,
    district: str = Query(None, description="Filter to a single district"),
    _: None = Depends(require_admin),
):
    """Weekly posting volume for seasonality analysis."""
    db = _get_app().db
    data = await run_in_threadpool(db.get_weekly_posting_volume, district)
    return JSONResponse({"weeks": data})
