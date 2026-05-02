"""OneBoard - FastAPI web application for K-12 school district job board."""
from __future__ import annotations

import logging
import os
import sys
import time as _time
from pathlib import Path

# Ensure project root is on sys.path so we can import sibling packages.
_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from storage.postgres_db import PostgresDB
from utils.tripwires import fire as _fire_tripwire

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("school_jobs_direct")

# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
DATABASE_URL = os.environ.get("DATABASE_URL", "")
try:
    db = PostgresDB(DATABASE_URL)
except Exception as exc:
    # Short throttle: startup failures should ping loudly on each redeploy
    # attempt, not wait a full hour.
    _fire_tripwire("db_startup_failure", f"DB startup failed: {exc}", min_interval_s=300)
    raise

# Wire the shared Gemini monthly spend meter. All Gemini callers check this
# before making API calls and record() after — trips at $25/month (override
# via GEMINI_MONTHLY_USD_CAP) and emails ADMIN_EMAIL once.
from web.services import gemini_budget
gemini_budget.set_db(db)

# Per-section cache invalidation: drop title_categorizations rows whose
# section's content has changed since they were decided. Manual overrides
# (source='manual') and Gemini decisions (no section hash) are preserved.
try:
    from utils.config_loader import hash_categories_by_section, load_job_titles
    _job_titles_path = str(Path(_PROJECT_ROOT) / "config" / "job_titles.txt")
    _section_hashes = hash_categories_by_section(load_job_titles(_job_titles_path))
    _invalidated = db.invalidate_stale_categorizations(_section_hashes)
    if _invalidated:
        logger.info(
            "Invalidated %d stale categorization cache rows (section content changed).",
            _invalidated,
        )
except Exception as exc:
    logger.warning("Cache invalidation skipped: %s", exc)

from web.services.job_tracker import JobTracker
job_tracker = JobTracker(db)

# ---------------------------------------------------------------------------
# Scrape Orchestration & Email Services
# ---------------------------------------------------------------------------
from web.services.scrape_orchestrator import ScrapeOrchestrator, ScrapeResult
from web.services.email_service import EmailService
from web.services.job_ranking import rank_jobs
from web.services.salary_validator import SALARY_MIN, SALARY_MAX

_scrape_orchestrator = ScrapeOrchestrator(db, Path(_PROJECT_ROOT))
_email_service = EmailService()

# ---------------------------------------------------------------------------
# Salary wizard — persistent PDF storage (served back for audit page-linking)
# ---------------------------------------------------------------------------
_WIZARD_PDF_DIR = Path(_PROJECT_ROOT) / "data" / "wizard_pdfs"
_WIZARD_PDF_DIR.mkdir(parents=True, exist_ok=True)
# Salary calculator routes — extracted to web/routes/salary.py
from web.routes.salary import (
    router as _salary_router,
    init_db as _salary_init_db,
    CURRENT_SCHOOL_YEAR as _CURRENT_SCHOOL_YEAR,
    get_roi_verdict,                     # re-exported for tests
    _PERF_LANE_MAP,                      # re-exported for tests
)
_salary_init_db(db)  # inject db into salary router (avoids circular imports)


# Salary name/lane aliases and lane normalization — extracted to web/utils/salary_names.py
from web.utils.salary_names import _SALARY_NAME_ALIASES, _LANE_ALIASES, _normalize_lane_name  # noqa: E402


# =============================================================================
# ### UTILITY FUNCTIONS ###
# Lane normalization, district name matching, slug helpers, email builder,
# Pydantic request models, rate-limit helpers, misc pure functions.
# =============================================================================


# Stop-words that appear in many CO district names — fuzzy matches that share
# only these words are not real matches (e.g. "Adams County School District 14"
# fuzzy-matching "Douglas County School District" because both have "County
# School District"). Counted in `_distinctive_token_overlap` below.
_DISTRICT_STOP_WORDS = frozenset({
    "school", "schools", "district", "districts", "county", "public",
    "education", "association", "the", "of", "and", "for", "in", "no", "re",
    "consolidated", "valley", "joint", "city", "town", "area",
})


def _distinctive_token_overlap(a: str, b: str) -> int:
    """Number of distinctive (non-stop-word, length-3+) tokens shared between two names."""
    import re as _re
    def _toks(s):
        return {t for t in _re.findall(r"\w+", s.lower())
                if t not in _DISTRICT_STOP_WORDS and len(t) >= 3 and not t.isdigit()}
    return len(_toks(a) & _toks(b))


def _normalize_district_name_with_method(district_name: str) -> tuple[str, str]:
    """Same as _normalize_district_name but returns (resolved, method).

    method ∈ {"alias", "salary_db_exact", "districts_db_exact", "substring",
              "fuzzy", "none"}. Callers that auto-persist aliases should ONLY
      do so for high-confidence methods (alias / exact / substring) — never
      "fuzzy", which has produced bad aliases like
      "adams county school district 14" → "Douglas County School District".
    """
    import difflib as _difflib

    if not district_name:
        return district_name, "none"
    name_lower = district_name.strip().lower()

    if name_lower in _SALARY_NAME_ALIASES:
        return _SALARY_NAME_ALIASES[name_lower], "alias"

    try:
        with db._cursor() as cur:
            cur.execute(
                "SELECT DISTINCT district_name FROM salary_rules WHERE LOWER(district_name) = %s LIMIT 1",
                (name_lower,),
            )
            row = cur.fetchone()
            if row:
                return row[0], "salary_db_exact"

            cur.execute("SELECT name FROM districts WHERE LOWER(name) = %s", (name_lower,))
            row = cur.fetchone()
            if row:
                return row[0], "districts_db_exact"

            cur.execute(
                "SELECT name FROM districts WHERE LOWER(name) ILIKE %s OR %s ILIKE CONCAT('%%', LOWER(name), '%%')",
                (f"%{name_lower}%", name_lower),
            )
            rows = cur.fetchall()
            if len(rows) == 1:
                return rows[0][0], "substring"

            # Fuzzy match — tightened cutoff (was 0.6 → 0.85) and stop-word guard.
            cur.execute("SELECT name FROM districts")
            all_names = [r[0] for r in cur.fetchall()]
        matches = _difflib.get_close_matches(
            district_name.strip(), all_names, n=1, cutoff=0.85
        )
        if matches:
            candidate = matches[0]
            # Reject if the match shares ONLY stop-words (e.g. "Adams County School
            # District 14" vs "Douglas County School District" — both share "County
            # School District" but no distinctive token).
            if _distinctive_token_overlap(district_name, candidate) >= 1:
                logger.info("District fuzzy match: %r → %r", district_name.strip(), candidate)
                return candidate, "fuzzy"
            logger.info(
                "District fuzzy match REJECTED (stop-words only): %r → %r",
                district_name.strip(), candidate,
            )
    except Exception as exc:
        logger.warning("Fuzzy district name match failed for %r: %s", district_name, exc)
    return district_name, "none"


def _normalize_district_name(district_name: str) -> str:
    """Backwards-compatible wrapper. See _normalize_district_name_with_method."""
    resolved, _method = _normalize_district_name_with_method(district_name)
    return resolved


# _district_to_slug, _slug_to_district — moved to web/routes/public.py
# Re-exported via the public router import below.


# ---------------------------------------------------------------------------
# Background jobs, startup/shutdown — extracted to web/lifecycle.py
# ---------------------------------------------------------------------------
import web.lifecycle as _lifecycle  # noqa: E402
_lifecycle.init(db, _scrape_orchestrator, _email_service, job_tracker)

# Re-export for scrape_audit.py which accesses these via `app._last_scrape_result` etc.
_scrape_result_to_dict = _lifecycle._scrape_result_to_dict
_dict_to_scrape_result = _lifecycle._dict_to_scrape_result
run_scrape = _lifecycle.run_scrape
seed_districts_from_yaml = _lifecycle.seed_districts_from_yaml


def __getattr__(name: str):
    """Proxy lifecycle state so `app._last_scrape_result` etc. work transparently."""
    if name in ("_last_scrape_result", "_last_scrape_timestamp", "_scrape_running"):
        return getattr(_lifecycle, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

# ---------------------------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------------------------
@asynccontextmanager
async def _lifespan(app_instance: FastAPI):
    await _lifecycle.startup_event()
    yield
    await _lifecycle.shutdown_event()

app = FastAPI(title="OneBoard", version="1.0.0", lifespan=_lifespan)
app.include_router(_salary_router)
# Artemis routes — extracted to web/routes/artemis.py
from web.routes.artemis import router as _artemis_router, _DIG_VAULT_DIR  # noqa: E402
app.include_router(_artemis_router)
# Gemini extraction routes — extracted to web/routes/gemini.py
from web.routes.gemini import router as _gemini_router  # noqa: E402
app.include_router(_gemini_router)
# Analytics routes — extracted to web/routes/analytics.py
from web.routes.analytics import router as _analytics_router  # noqa: E402
app.include_router(_analytics_router)
# Salary Wizard routes — extracted to web/routes/salary_wizard.py
from web.routes.salary_wizard import router as _salary_wizard_router  # noqa: E402
app.include_router(_salary_wizard_router)
# Scrape audit routes — extracted to web/routes/scrape_audit.py
from web.routes.scrape_audit import router as _scrape_audit_router  # noqa: E402
app.include_router(_scrape_audit_router)
# Subscriber, contact, district-request routes — extracted to web/routes/subscribers.py
from web.routes.subscribers import router as _subscribers_router  # noqa: E402
from web.routes.subscribers import (  # noqa: E402 — re-export for test backwards compat
    SubscriberCreate, ContactMessage, DistrictDetectRequest, DistrictRequestBody,
)
app.include_router(_subscribers_router)
# Reports routes — extracted to web/routes/reports.py
from web.routes.reports import router as _reports_router  # noqa: E402
app.include_router(_reports_router)
# Comp Lab routes — extracted to web/routes/comp_lab.py
from web.routes.comp_lab import router as _comp_lab_router  # noqa: E402
app.include_router(_comp_lab_router)
# Re-export extraction functions used by remaining app.py routes (lines ~4299, ~4621)
# and by artemis.py auto-submit (_get_app()._run_salary_gemini)
from web.services.gemini_extraction import _annotate_salary_rows, _audit_salary_rows, _run_salary_gemini  # noqa: E402

app.add_middleware(GZipMiddleware, minimum_size=500)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://oneboardk12.com",
        "https://www.oneboardk12.com",
    ],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-Admin-Key"],
)


# ---------------------------------------------------------------------------
# Middleware — rate limiting, redirects, security headers, pageview logging
# ---------------------------------------------------------------------------
from web.middleware import (  # noqa: E402
    register_middleware,
    _rate_buckets, _get_rate_limit_tier,  # re-exported for tests
)
register_middleware(app, db)


# ---------------------------------------------------------------------------
# In-memory response cache — extracted to web/cache.py
# ---------------------------------------------------------------------------
from web.cache import _response_cache, _CACHE_TTL, _cache_get, _cache_set, _cache_clear  # noqa: E402


# Static files & templates
_WEB_DIR = Path(__file__).resolve().parent
app.mount("/static", StaticFiles(directory=str(_WEB_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(_WEB_DIR / "templates"))
templates.env.filters["salary"] = lambda v: f"${int(v):,}" if v else "—"
# Cache-busting: injected into all templates as {{ sv }}. Changes on every
# restart/deploy so browsers always fetch the latest JS/CSS.
templates.env.globals["sv"] = str(int(_time.time()))

# ---------------------------------------------------------------------------
# Text processing & serialization — extracted to web/utils/text.py
# ---------------------------------------------------------------------------
import re

from web.utils.text import (  # noqa: E402
    _JS_JUNK_RE, _TITLE_SMALL_WORDS, _TITLE_NOT_ACRONYMS,
    _title_case, _normalize_location, _clean_title,
    _DATE_FORMATS, _validate_date,
    _serialize_row, _serialize_rows,
)

# ---------------------------------------------------------------------------
# Pydantic request/response models
# ---------------------------------------------------------------------------

# Pydantic models re-exported from web.routes.subscribers (see include_router above).

# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

BASE_URL = os.environ.get("BASE_URL", "https://oneboardk12.com")
# Email HTML builder — extracted to web/utils/email_html.py
from web.utils.email_html import _EMAIL_PHYSICAL_ADDRESS, _build_email_html  # noqa: F401


# Public pages & SEO — extracted to web/routes/public.py
from web.routes.public import router as _public_router, _district_to_slug, _slug_to_district  # noqa: E402, F401
app.include_router(_public_router)

# Job board & district API — extracted to web/routes/jobs.py
from web.routes.jobs import router as _jobs_router, _CO_REGIONS  # noqa: E402, F401
app.include_router(_jobs_router)


# Subscriber routes (create, preview, test, unsubscribe) moved to web/routes/subscribers.py


# District detect, request, and contact routes moved to web/routes/subscribers.py


# Salary calculator endpoints moved to web/routes/salary.py

# _send_district_request_email moved to web/routes/subscribers.py

# Admin panel routes — extracted to web/routes/admin.py
from web.routes.admin import router as _admin_router  # noqa: E402
app.include_router(_admin_router)

from web.auth import require_admin  # noqa: E402 — FastAPI Depends() auth guard


# Email cron functions — re-exported for backwards compatibility
from web.services.email_cron import send_subscriber_emails, send_daily_stats_email  # noqa: E402
