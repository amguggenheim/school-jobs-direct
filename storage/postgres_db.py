"""Postgres database layer for the school district job scraper.

Replaces the SQLite storage backend with PostgreSQL via psycopg2.
Connects using a DATABASE_URL environment variable or an explicit URL
passed to the constructor.
"""
from __future__ import annotations

import collections
import hashlib
import json
import logging
import os
import re
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import time

import psycopg2
import psycopg2.extras
import psycopg2.pool

from storage.models import JobListing
from utils import tripwires

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _generate_job_id(district: str, title: str, url: str = "", location: str = "") -> str:
    """Create a deterministic SHA-256 job ID from district + title + location.

    The *url* parameter is accepted for backwards compatibility but is
    intentionally excluded from the hash so that the same posting at a
    different URL (common with Applitrack / Workday redirects) resolves
    to the same job_id.  Location is included so that the same role posted
    at different school sites is treated as a distinct opening.
    """
    raw = f"{district.strip().lower()}|{title.strip().lower()}|{location.strip().lower()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _now() -> datetime:
    """Return the current UTC timestamp."""
    return datetime.now(timezone.utc)


# SQL fragment: best-available date (posted_date when parseable, else first_seen)
_DATE_COALESCE_SQL = """
    COALESCE(
        CASE
            WHEN posted_date IS NOT NULL AND posted_date != '' THEN
                CASE
                    WHEN posted_date ~ '^\\d{4}-\\d{2}-\\d{2}' THEN posted_date::date
                    WHEN posted_date ~ '^\\d{1,2}/\\d{1,2}/\\d{4}' THEN TO_DATE(posted_date, 'FMMM/FMDD/YYYY')
                    WHEN posted_date ~ '^(January|February|March|April|May|June|July|August|September|October|November|December) \\d' THEN TO_DATE(
                        SPLIT_PART(posted_date, '+', 1), 'FMMonth FMDD, YYYY')
                    ELSE NULL
                END
            ELSE NULL
        END,
        first_seen::date
    )
""".strip()


def _parse_lane(lane: str) -> tuple[str, int | None]:
    """Parse a canonical education lane string into (base_degree, credits_above_base).

    Examples:
        'BA'    → ('BA', None)
        'BA+15' → ('BA', 15)
        'BA+24' → ('BA', 24)
        'MA+30' → ('MA', 30)
        'PhD'   → ('PhD', None)
        'DOC'   → ('DOC', None)

    Unrecognised strings return (lane, None).
    """
    m = re.match(r'^(BA|MA|PhD|EdD|EdS|DOC)(?:\+?(\d+))?$', lane.strip())
    if not m:
        return lane.strip(), None
    base = m.group(1)
    credits = int(m.group(2)) if m.group(2) else None
    return base, credits


# ---------------------------------------------------------------------------
# Schema DDL
# ---------------------------------------------------------------------------

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id              TEXT PRIMARY KEY,
    district            TEXT NOT NULL,
    title               TEXT NOT NULL,
    url                 TEXT NOT NULL,
    category            TEXT DEFAULT '',
    location            TEXT DEFAULT '',
    posted_date         TEXT,
    closing_date        TEXT,
    description_snippet TEXT DEFAULT '',
    first_seen          TIMESTAMP NOT NULL,
    last_seen           TIMESTAMP NOT NULL,
    last_active         TIMESTAMP,
    is_active           BOOLEAN NOT NULL DEFAULT TRUE,
    notified            BOOLEAN DEFAULT FALSE
);

CREATE TABLE IF NOT EXISTS scrape_runs (
    id               SERIAL PRIMARY KEY,
    run_time         TIMESTAMP NOT NULL,
    district         TEXT NOT NULL,
    jobs_found       INTEGER DEFAULT 0,
    jobs_matched     INTEGER DEFAULT 0,
    new_jobs         INTEGER DEFAULT 0,
    errors           TEXT DEFAULT '',
    duration_seconds REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS districts (
    name     TEXT PRIMARY KEY,
    region   TEXT DEFAULT '',
    url      TEXT NOT NULL,
    scraper  TEXT NOT NULL,
    notes    TEXT DEFAULT '',
    active   BOOLEAN DEFAULT TRUE,
    added_at TIMESTAMP DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS subscribers (
    id                SERIAL PRIMARY KEY,
    email             TEXT NOT NULL,
    districts         JSONB DEFAULT '[]',
    categories        JSONB DEFAULT '[]',
    keywords          JSONB DEFAULT '[]',
    exclusions        JSONB DEFAULT '[]',
    positions         JSONB DEFAULT '[]',
    frequency         TEXT DEFAULT 'daily',
    unsubscribe_token TEXT NOT NULL,
    active            BOOLEAN DEFAULT TRUE,
    created_at        TIMESTAMP DEFAULT NOW(),
    UNIQUE(email)
);

CREATE TABLE IF NOT EXISTS district_requests (
    id                SERIAL PRIMARY KEY,
    url               TEXT NOT NULL,
    name              TEXT DEFAULT '',
    detected_platform TEXT DEFAULT '',
    status            TEXT DEFAULT 'pending',
    submitted_at      TIMESTAMP DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS pageviews (
    id              SERIAL PRIMARY KEY,
    visited_at      TIMESTAMP DEFAULT NOW(),
    path            TEXT DEFAULT '/',
    ip_hash         TEXT,
    user_agent      TEXT,
    visitor_id      TEXT
);

CREATE TABLE IF NOT EXISTS salary_schedules (
    id              SERIAL PRIMARY KEY,
    district_name   TEXT NOT NULL,
    school_year     TEXT NOT NULL,
    experience_years INTEGER NOT NULL,
    education_lane  TEXT NOT NULL,
    salary_amount   INTEGER NOT NULL,
    UNIQUE(district_name, school_year, experience_years, education_lane)
);

CREATE TABLE IF NOT EXISTS salary_rules (
    id                    SERIAL PRIMARY KEY,
    district_name         TEXT NOT NULL,
    school_year           TEXT NOT NULL,
    max_entry_experience  INTEGER,
    lane_definitions      JSONB DEFAULT '{}',
    stipends              JSONB DEFAULT '{}',
    notes                 TEXT DEFAULT '',
    updated_at            TIMESTAMP DEFAULT NOW(),
    CONSTRAINT salary_rules_district_year_key UNIQUE (district_name, school_year)
);

CREATE TABLE IF NOT EXISTS scrape_summaries (
    id        SERIAL PRIMARY KEY,
    saved_at  TIMESTAMP DEFAULT NOW(),
    data      JSONB NOT NULL
);

-- Cache of (title → category) decisions. Populated by regex matcher first,
-- then Gemini for anything regex misses. Subsequent scrapes hit this cache
-- instead of re-classifying. Low-confidence rows are surfaced to admin review.
CREATE TABLE IF NOT EXISTS title_categorizations (
    title_lower TEXT PRIMARY KEY,
    category    TEXT NOT NULL,       -- category name or '__EXCLUDED__' or '__UNKNOWN__'
    confidence  REAL NOT NULL DEFAULT 1.0,
    source      TEXT NOT NULL,       -- 'regex' | 'gemini' | 'manual'
    reviewed    BOOLEAN NOT NULL DEFAULT FALSE,
    seen_count  INTEGER NOT NULL DEFAULT 1,
    last_seen_at TIMESTAMP NOT NULL DEFAULT NOW(),
    created_at  TIMESTAMP NOT NULL DEFAULT NOW(),
    -- The specific config pattern (or 'gemini:<reason>' / 'manual:override')
    -- that decided this row. Lets us answer "which pattern caused this?"
    -- and "if I tighten X, which titles will re-categorize?".
    matched_pattern TEXT,
    -- Which # Section in config/job_titles.txt the deciding pattern came from
    -- (e.g. 'student_support', '_exclusions', 'gemini', 'manual'). Drives
    -- per-section cache invalidation when the corresponding section changes.
    decided_by_section TEXT,
    -- Hash of the section content at decision time. On startup, rows whose
    -- (decided_by_section, config_section_hash) doesn't match the current
    -- section hash get invalidated (except 'manual'-source rows).
    config_section_hash TEXT,
    -- When the *category* (not just last_seen) changed. Drives the Recent
    -- Wins panel: a title that sat as __UNKNOWN__ for months and finally
    -- got categorized today shows up as a fresh win even though created_at
    -- is old. Updated by upsert_categorization when category differs from
    -- the existing row.
    category_decided_at TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_title_cat_review
    ON title_categorizations (reviewed, confidence)
    WHERE reviewed = FALSE;

-- Cache of (district, title → inferred location). Populated by Gemini when a
-- scraper returns an empty location. Keyed on district+title_lower because
-- job URLs change but title+district is stable enough that repeat postings
-- (e.g. recurring "3rd Grade Teacher - Lincoln Elementary") dedupe cleanly.
-- Low-confidence rows (< floor) are still cached so we don't re-query Gemini
-- for titles that are genuinely ambiguous.
-- Monthly Gemini spend meter. One row per calendar month (UTC). Updated by
-- web/services/gemini_budget.py on every Gemini call. Cap trips → alert_sent
-- flips TRUE and all Gemini callers are blocked for the rest of the month.
CREATE TABLE IF NOT EXISTS gemini_spend_monthly (
    month       TEXT PRIMARY KEY,           -- 'YYYY-MM' UTC
    usd         DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    alert_sent  BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at  TIMESTAMP NOT NULL DEFAULT NOW()
);

-- Dismissed missing-location entries. When an admin reviews a job that has
-- no location and decides it's fine (e.g., district-wide role, excluded job
-- that shows up pre-categorization), they dismiss it here so it stops
-- counting against the missing-location badge.
CREATE TABLE IF NOT EXISTS dismissed_missing_locations (
    district    TEXT NOT NULL,
    title_lower TEXT NOT NULL,
    dismissed_at TIMESTAMP NOT NULL DEFAULT NOW(),
    PRIMARY KEY (district, title_lower)
);

CREATE TABLE IF NOT EXISTS location_inferences (
    district     TEXT NOT NULL,
    title_lower  TEXT NOT NULL,
    location     TEXT NOT NULL,         -- inferred location, or '' if Gemini couldn't tell
    confidence   REAL NOT NULL DEFAULT 0.0,
    source       TEXT NOT NULL,         -- 'gemini' | 'manual'
    seen_count   INTEGER NOT NULL DEFAULT 1,
    last_seen_at TIMESTAMP NOT NULL DEFAULT NOW(),
    created_at   TIMESTAMP NOT NULL DEFAULT NOW(),
    PRIMARY KEY (district, title_lower)
);

CREATE TABLE IF NOT EXISTS salary_history (
    id            SERIAL PRIMARY KEY,
    district_name TEXT NOT NULL,
    school_year   TEXT NOT NULL,
    imported_at   TIMESTAMP NOT NULL DEFAULT NOW(),
    schedule      JSONB NOT NULL,
    rules         JSONB NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_jobs_district ON jobs (district);
CREATE INDEX IF NOT EXISTS idx_jobs_category ON jobs (category);
CREATE INDEX IF NOT EXISTS idx_jobs_last_seen ON jobs (last_seen);
CREATE INDEX IF NOT EXISTS idx_jobs_first_seen ON jobs (first_seen);
CREATE INDEX IF NOT EXISTS idx_scrape_runs_district_time ON scrape_runs (district, run_time DESC);
CREATE INDEX IF NOT EXISTS idx_pageviews_date ON pageviews(visited_at);
CREATE INDEX IF NOT EXISTS idx_pageviews_ip ON pageviews(ip_hash);
CREATE INDEX IF NOT EXISTS idx_salary_schedules_district ON salary_schedules(district_name, school_year);
CREATE INDEX IF NOT EXISTS idx_salary_schedules_sort ON salary_schedules(district_name, education_lane, experience_years);
CREATE INDEX IF NOT EXISTS idx_salary_history_district ON salary_history (district_name, imported_at DESC);

CREATE TABLE IF NOT EXISTS job_tracking (
    job_id      TEXT PRIMARY KEY,
    job_type    TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'running',
    payload     JSONB NOT NULL DEFAULT '{}',
    created_at  TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMP NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_job_tracking_type_status ON job_tracking (job_type, status);
CREATE INDEX IF NOT EXISTS idx_job_tracking_created ON job_tracking (created_at);

CREATE TABLE IF NOT EXISTS scraper_failures (
    id              SERIAL PRIMARY KEY,
    district_name   TEXT NOT NULL,
    scraper_type    TEXT NOT NULL,
    error_message   TEXT DEFAULT '',
    error_type      TEXT DEFAULT 'unknown',
    failed_at       TIMESTAMP NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_scraper_failures_district_time
    ON scraper_failures (district_name, failed_at DESC);

CREATE TABLE IF NOT EXISTS cba_pdfs (
    pdf_key   TEXT PRIMARY KEY,
    pdf_data  BYTEA NOT NULL,
    filename  TEXT DEFAULT '',
    stored_at TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS salary_pdfs (
    pdf_key   TEXT PRIMARY KEY,
    pdf_data  BYTEA NOT NULL,
    filename  TEXT DEFAULT '',
    stored_at TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS pdf_recovery_log (
    id            SERIAL PRIMARY KEY,
    district_name TEXT NOT NULL,
    school_year   TEXT,
    pdf_kind      TEXT,
    pdf_key       TEXT,
    recovered_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    cleared_at    TIMESTAMPTZ NULL
);
CREATE INDEX IF NOT EXISTS idx_pdf_recovery_active
  ON pdf_recovery_log (district_name) WHERE cleared_at IS NULL;

CREATE TABLE IF NOT EXISTS email_send_runs (
    id                 SERIAL PRIMARY KEY,
    job_name           TEXT NOT NULL,
    run_started_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    run_finished_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    duration_ms        INT NOT NULL DEFAULT 0,
    subscribers_total  INT NOT NULL DEFAULT 0,
    emails_sent        INT NOT NULL DEFAULT 0,
    emails_failed      INT NOT NULL DEFAULT 0,
    error_message      TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_email_send_runs_job_finished
  ON email_send_runs (job_name, run_finished_at DESC);

-- Silent-zero rescue queue. When the main parallel scrape returns 0 jobs
-- for a district that had >5 last run AND the run completed in <5s with no
-- errors, we suspect ATS burst-throttling (200 OK + 0 results, mostly
-- AppliTrack/Frontline). Rather than retry inline (recreates the burst),
-- the orchestrator inserts a row here and a separate APScheduler tick
-- (15 min after each main scrape) drains the queue sequentially with a
-- 45s delay between districts. See web/services/silent_zero_rescue.py.
CREATE TABLE IF NOT EXISTS silent_zero_queue (
    district         TEXT PRIMARY KEY,
    flagged_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    attempts         INTEGER NOT NULL DEFAULT 0,
    last_attempt_at  TIMESTAMPTZ,
    last_result      TEXT DEFAULT '',
    resolved_at      TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_silent_zero_queue_pending
    ON silent_zero_queue (flagged_at)
    WHERE resolved_at IS NULL;
"""

# ---------------------------------------------------------------------------
# Database class
# ---------------------------------------------------------------------------

class _SlowQueryCursor:
    """Wrapper around psycopg2 cursor that logs execute() calls exceeding 500ms."""

    def __init__(self, cursor) -> None:
        self._cursor = cursor

    def execute(self, query: str, args=None) -> None:
        """Execute query and log WARNING if duration > 500ms."""
        start_time = time.time()
        try:
            if args is not None:
                self._cursor.execute(query, args)
            else:
                self._cursor.execute(query)
        finally:
            duration_ms = (time.time() - start_time) * 1000
            if duration_ms > 500:
                query_display = query[:100].replace('\n', ' ')
                logger.warning(
                    "Slow query (%.1fms): %s",
                    duration_ms, query_display
                )

    def fetchall(self):
        return self._cursor.fetchall()

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchmany(self, size=None):
        return self._cursor.fetchmany(size)

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class _PooledCursor:
    """Context manager that borrows a connection from the pool, yields a
    cursor, and returns the connection when done."""

    def __init__(self, db: "PostgresDB") -> None:
        self._db = db
        self._conn = None
        self._cur = None

    def __enter__(self):
        self._conn = self._db._getconn()
        raw_cur = self._conn.cursor()
        self._cur = _SlowQueryCursor(raw_cur)
        return self._cur

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._cur:
            self._cur.close()
        if self._conn:
            self._db._putconn(self._conn)
        return False


class PostgresDB:
    """Thin Postgres wrapper with connection pooling.

    Uses ``psycopg2.pool.ThreadedConnectionPool`` so multiple threads
    (FastAPI thread-pool, background scraper) can safely share connections.
    """

    _CONNECT_RETRIES = 3
    _CONNECT_BACKOFF = 2  # seconds
    _POOL_MIN = 2
    _POOL_MAX = 20

    def __init__(self, database_url: Optional[str] = None, *,
                 create_tables: bool = True) -> None:
        self.database_url = database_url or os.environ.get("DATABASE_URL", "")
        if not self.database_url:
            raise ValueError(
                "No database URL provided. Pass one explicitly or set the "
                "DATABASE_URL environment variable."
            )
        self._pool: Optional[psycopg2.pool.ThreadedConnectionPool] = None
        self._connect()
        # create_tables=False lets CLI consumers (Artemis) connect without
        # re-running the DDL/migration block — the web app keeps the default
        # and remains the sole owner of schema changes.
        if create_tables:
            self._create_tables()

    def _connect(self) -> None:
        """Create the connection pool with retries."""
        for attempt in range(1, self._CONNECT_RETRIES + 1):
            try:
                self._pool = psycopg2.pool.ThreadedConnectionPool(
                    self._POOL_MIN, self._POOL_MAX, self.database_url,
                )
                return
            except psycopg2.OperationalError:
                if attempt == self._CONNECT_RETRIES:
                    # Re-raise without exposing DATABASE_URL in traceback
                    raise ValueError("Database connection failed after all retries") from None
                logger.warning(
                    "DB pool creation attempt %d/%d failed, retrying in %ds...",
                    attempt, self._CONNECT_RETRIES, self._CONNECT_BACKOFF,
                )
                time.sleep(self._CONNECT_BACKOFF)

    def _getconn(self):
        """Get a connection from the pool, recreating pool if closed.
        Fails fast with a 5-second timeout instead of blocking forever."""
        if self._pool is None or self._pool.closed:
            logger.warning("DB pool lost, recreating...")
            self._connect()
        try:
            conn = self._pool.getconn()
        except psycopg2.pool.PoolError:
            logger.error("Connection pool exhausted (max=%d)", self._POOL_MAX)
            raise
        conn.autocommit = True
        return conn

    def _putconn(self, conn) -> None:
        """Return a connection to the pool."""
        if self._pool and not self._pool.closed:
            self._pool.putconn(conn)

    def pool_stats(self) -> dict:
        """Return connection pool usage stats."""
        if not self._pool or self._pool.closed:
            return {"status": "closed", "min": self._POOL_MIN, "max": self._POOL_MAX}
        # ThreadedConnectionPool tracks connections in _used and _pool dicts
        used = len(getattr(self._pool, "_used", {}))
        available = len(getattr(self._pool, "_pool", []))
        return {
            "status": "ok",
            "min": self._POOL_MIN,
            "max": self._POOL_MAX,
            "used": used,
            "available": available,
            "total": used + available,
        }

    def _cursor(self):
        """Return a context-managed cursor that auto-returns the connection."""
        return _PooledCursor(self)

    @contextmanager
    def transaction(self):
        """Context manager for explicit transactions.

        Yields a psycopg2 cursor with autocommit disabled.  Commits on clean
        exit; rolls back and re-raises on any exception.  Always resets the
        connection to autocommit=True before returning it to the pool so that
        other callers are not affected.

        Usage::

            with self.db.transaction() as cur:
                self.db.upsert_job_cur(job, cur)
                self.db.log_scrape_run_cur(cur, district=name, ...)
        """
        conn = self._getconn()
        conn.autocommit = False
        cur = conn.cursor()
        try:
            yield cur
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()
            conn.autocommit = True  # Reset before returning to pool
            self._putconn(conn)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _create_tables(self) -> None:
        """FROZEN: All new schema changes go through Alembic (migrations/versions/*.py).

        Do not add new CREATE TABLE or ALTER TABLE here. See MIGRATION_STRATEGY.md.

        Ensure all required tables, columns, and indexes exist.
        Runs on every startup. Idempotent — safe to re-run on any deploy.
        """
        with self._cursor() as cur:
            cur.execute(_SCHEMA_SQL)
            self._run_column_migrations(cur)
            self._run_data_migrations(cur)
        logger.info("Database tables verified / created.")

    def _run_column_migrations(self, cur) -> None:
        """Add columns that were introduced after the initial schema.

        All use ADD COLUMN IF NOT EXISTS — safe to re-run.
        Future schema changes should use Alembic instead (see migrations/).

        Fires a Slack tripwire on any ALTER TABLE error and re-raises
        to prevent silent migration failures.
        """
        try:
            # Subscribers
            for col, default in [("categories", "'[]'"), ("keywords", "'[]'"),
                                 ("exclusions", "'[]'"), ("positions", "'[]'")]:
                cur.execute(f"ALTER TABLE subscribers ADD COLUMN IF NOT EXISTS {col} JSONB DEFAULT {default};")

            # Districts
            cur.execute("ALTER TABLE districts ADD COLUMN IF NOT EXISTS city_state TEXT DEFAULT '';")
            for col in ("domain", "boarddocs_url", "diligent_url", "boardbook_url", "website_url", "portal_type"):
                cur.execute(f"ALTER TABLE districts ADD COLUMN IF NOT EXISTS {col} TEXT DEFAULT '';")
            cur.execute("ALTER TABLE districts ADD COLUMN IF NOT EXISTS needs_repair BOOLEAN DEFAULT FALSE;")
            cur.execute("ALTER TABLE districts ADD COLUMN IF NOT EXISTS diagnosis TEXT DEFAULT '';")
            cur.execute("ALTER TABLE districts ADD COLUMN IF NOT EXISTS diagnosed_at TIMESTAMP;")
            cur.execute("ALTER TABLE districts ADD COLUMN IF NOT EXISTS last_base_delay REAL DEFAULT 1.0;")
            cur.execute("ALTER TABLE districts ADD COLUMN IF NOT EXISTS county TEXT DEFAULT '';")
            cur.execute("ALTER TABLE districts ADD COLUMN IF NOT EXISTS coli_index INTEGER DEFAULT 100;")
            # Peak-baseline drift tracker (Layer 3 — soft signal for scrapers
            # that don't have an API truth source). See update_peak_if_higher /
            # check_peak_drift below.
            cur.execute("ALTER TABLE districts ADD COLUMN IF NOT EXISTS peak_jobs_count INT NOT NULL DEFAULT 0;")
            cur.execute("ALTER TABLE districts ADD COLUMN IF NOT EXISTS peak_jobs_at TIMESTAMP NULL;")
            cur.execute("ALTER TABLE districts ADD COLUMN IF NOT EXISTS peak_drift_alerted_at TIMESTAMP NULL;")
            # Artemis admin controls — per-district scraper disable list (comma-separated)
            # and freshness tracking (last successful Artemis run that downloaded ≥1 PDF).
            cur.execute("ALTER TABLE districts ADD COLUMN IF NOT EXISTS disabled_scrapers TEXT DEFAULT '';")
            cur.execute("ALTER TABLE districts ADD COLUMN IF NOT EXISTS last_artemis_success_at TIMESTAMPTZ NULL;")
            # Distributed Wayback job queue (Tier 2, 2026-05-01).
            # One worker (local laptop + Render cron + GH Actions runners) can
            # claim a job, run the CDX query, store the result row count, and
            # release. Single-IP throttle on one worker doesn't block the
            # others — that's the whole point.
            # status values:
            #   pending     — ready to claim
            #   in_progress — a worker has it, claimed_at < NOW() - 1h means abandoned
            #   done        — completed successfully
            #   failed      — non-throttle error
            #   throttled   — Wayback rate-limited this worker; retry on a different IP
            cur.execute("""
                CREATE TABLE IF NOT EXISTS wayback_queue (
                    id              SERIAL PRIMARY KEY,
                    district        TEXT NOT NULL,
                    target_year     INT  NOT NULL,
                    domain          TEXT NOT NULL,
                    status          TEXT NOT NULL DEFAULT 'pending',
                    claimed_at      TIMESTAMPTZ NULL,
                    claimed_by      TEXT NULL,
                    completed_at    TIMESTAMPTZ NULL,
                    candidate_count INT  NOT NULL DEFAULT 0,
                    error_msg       TEXT NOT NULL DEFAULT '',
                    retry_count     INT  NOT NULL DEFAULT 0,
                    enqueued_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    UNIQUE (district, target_year, domain, status)
                );
            """)
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_wayback_queue_status_enqueued "
                "ON wayback_queue (status, enqueued_at);"
            )

            # Scheduler heartbeat — one row per scheduler role
            # ('worker' / 'web' / 'both'). The worker process upserts last_seen
            # every minute; the web admin dashboard reads it via
            # /api/admin/worker-status to confirm the worker is alive.
            # Added 2026-05-01 alongside the web/worker process split.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS scheduler_heartbeat (
                    role      TEXT PRIMARY KEY,
                    last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
            """)

            # bargaining_unit_type: forward-compat for charters + non-union districts.
            # Values:
            #   ''           — unset / unknown (default for current districts)
            #   'union'      — has a teacher CBA via local NEA/AFT affiliate
            #   'authorizer' — charter that shares bargaining structure with its
            #                  authorizing district
            #   'employer'   — non-union district setting comp via board policy /
            #                  employee handbook only
            # Added 2026-05-01 ahead of charter expansion (LLM review consensus:
            # add the column now even though we defer charter integration, so
            # we don't have to retrofit later across hundreds of rows).
            cur.execute(
                "ALTER TABLE districts ADD COLUMN IF NOT EXISTS bargaining_unit_type TEXT DEFAULT '';"
            )

            # Artemis per-source telemetry — one row per (district, scraper) attempt.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS artemis_source_runs (
                    id                   SERIAL PRIMARY KEY,
                    district_name        TEXT NOT NULL,
                    scraper              TEXT NOT NULL,
                    run_started_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    candidates_found     INT NOT NULL DEFAULT 0,
                    candidates_downloaded INT NOT NULL DEFAULT 0,
                    duration_ms          INT NOT NULL DEFAULT 0,
                    status               TEXT NOT NULL DEFAULT 'ok',
                    error_message        TEXT DEFAULT ''
                );
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_artemis_source_runs_district_time
                    ON artemis_source_runs (district_name, run_started_at DESC);
            """)

            # Scrape runs
            cur.execute("ALTER TABLE scrape_runs ADD COLUMN IF NOT EXISTS status TEXT DEFAULT 'success';")
            cur.execute("ALTER TABLE scrape_runs ADD COLUMN IF NOT EXISTS content_hash TEXT DEFAULT '';")
            cur.execute("ALTER TABLE scrape_runs ADD COLUMN IF NOT EXISTS scraper_type TEXT DEFAULT '';")
            cur.execute("ALTER TABLE scrape_runs ADD COLUMN IF NOT EXISTS fingerprint JSONB DEFAULT '{}';")

            # Salary rules — JSONB columns
            for col in ("audit_overrides", "extraction_flags", "extra_rules", "rule_citations"):
                cur.execute(f"ALTER TABLE salary_rules ADD COLUMN IF NOT EXISTS {col} JSONB DEFAULT '{{}}';")
            # Salary rules — TEXT columns
            for col in ("source_file", "force_import_note", "effective_date", "source_url",
                         "cba_pdf_key", "archive_folder"):
                cur.execute(f"ALTER TABLE salary_rules ADD COLUMN IF NOT EXISTS {col} TEXT DEFAULT '';")
            cur.execute("ALTER TABLE salary_rules ADD COLUMN IF NOT EXISTS pay_model TEXT DEFAULT 'standard';")
            cur.execute("ALTER TABLE salary_rules ADD COLUMN IF NOT EXISTS hidden_from_calc BOOLEAN NOT NULL DEFAULT FALSE;")
            cur.execute("ALTER TABLE salary_rules ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'active';")
            cur.execute("ALTER TABLE salary_rules ADD COLUMN IF NOT EXISTS is_non_union BOOLEAN DEFAULT FALSE;")

            # Salary history
            cur.execute("ALTER TABLE salary_history ADD COLUMN IF NOT EXISTS pdf_key TEXT DEFAULT '';")

            # Salary schedules (lane precision)
            cur.execute("ALTER TABLE salary_schedules ADD COLUMN IF NOT EXISTS base_degree TEXT;")
            cur.execute("ALTER TABLE salary_schedules ADD COLUMN IF NOT EXISTS lane_credits INTEGER;")

            # Jobs lifecycle
            cur.execute("ALTER TABLE jobs ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE;")
            cur.execute("ALTER TABLE jobs ADD COLUMN IF NOT EXISTS last_active TIMESTAMP;")

            # Full-text search (PG12+)
            try:
                cur.execute("""
                    ALTER TABLE jobs ADD COLUMN IF NOT EXISTS search_vector TSVECTOR
                    GENERATED ALWAYS AS (
                        to_tsvector('english',
                            coalesce(title, '') || ' ' || coalesce(district, '') || ' ' ||
                            coalesce(location, '') || ' ' || coalesce(category, ''))
                    ) STORED;
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS idx_jobs_search ON jobs USING GIN(search_vector);")
            except Exception as exc:
                logger.warning("search_vector column skipped (requires PG12+): %s", exc)

            # Pageviews
            cur.execute("ALTER TABLE pageviews ADD COLUMN IF NOT EXISTS time_on_page_seconds INTEGER;")
            cur.execute("ALTER TABLE pageviews ADD COLUMN IF NOT EXISTS visitor_id TEXT;")

            # Additional tables
            cur.execute("""
                CREATE TABLE IF NOT EXISTS district_aliases (
                    alias TEXT PRIMARY KEY, canonical TEXT NOT NULL, created_at TIMESTAMP DEFAULT NOW());
            """)

            # Indexes (must come after column migrations)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_jobs_district_active ON jobs (district, is_active);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_jobs_district_cat_active ON jobs (district, category, is_active);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_pageviews_visitor ON pageviews(visitor_id);")
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_scrape_runs_success
                ON scrape_runs (district, run_time DESC) WHERE errors = '' OR errors IS NULL;
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_scrape_runs_time ON scrape_runs (run_time DESC);")

            # Salary read-path indexes — calculator / reports hit these under user load.
            # salary_rules filter: (district_name, school_year, status) + hidden_from_calc
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_salary_rules_active
                ON salary_rules (district_name, school_year, status, hidden_from_calc);
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_salary_rules_status ON salary_rules (status);")
        except Exception as exc:
            error_msg = f"Column migration failed: {type(exc).__name__}: {exc}"
            tripwires.fire("migration_failure", error_msg, min_interval_s=300)
            raise

    def _run_data_migrations(self, cur) -> None:
        """One-time data fixups that run idempotently on startup."""
        # Deduplicate jobs by district+title+location
        cur.execute("""
            DELETE FROM jobs WHERE job_id IN (
                SELECT job_id FROM (
                    SELECT job_id, ROW_NUMBER() OVER (
                        PARTITION BY LOWER(TRIM(district)), LOWER(TRIM(title)),
                                     LOWER(TRIM(COALESCE(location, '')))
                        ORDER BY last_seen DESC
                    ) AS rn FROM jobs
                ) ranked WHERE rn > 1);
        """)
        if cur.rowcount:
            logger.info("Dedup: removed %d duplicate job rows.", cur.rowcount)

        # Migrate job_ids to district+title+location hash
        cur.execute("""
            UPDATE jobs SET job_id = encode(sha256(convert_to(
                lower(trim(district)) || '|' || lower(trim(title)) || '|' ||
                lower(trim(coalesce(location, ''))), 'UTF8')), 'hex')
            WHERE job_id != encode(sha256(convert_to(
                lower(trim(district)) || '|' || lower(trim(title)) || '|' ||
                lower(trim(coalesce(location, ''))), 'UTF8')), 'hex');
        """)
        if cur.rowcount:
            logger.info("Hash migration: updated %d job_id(s).", cur.rowcount)

        # Clean up empty-string dates
        cur.execute("UPDATE jobs SET posted_date = NULL WHERE posted_date = '';")
        cur.execute("UPDATE jobs SET closing_date = NULL WHERE closing_date = '';")

        # 2026-04-25: Add replayability columns to title_categorizations.
        # Pre-existing rows get NULL for these — they're invalidated lazily as
        # they're touched, or via the startup invalidation pass when section
        # content changes.
        for col, sql_type in [
            ("matched_pattern",     "TEXT"),
            ("decided_by_section",  "TEXT"),
            ("config_section_hash", "TEXT"),
            # When the *category* (not just last_seen) changed. Lets the
            # Recent Wins panel surface __UNKNOWN__ → real promotions
            # without showing every refreshed cache hit.
            ("category_decided_at", "TIMESTAMP"),
            # 2026-05-06: representative district where this title was most
            # recently seen. Excluded titles never enter `jobs`, so we can't
            # join cache → jobs → districts to get region. Stamping district
            # at upsert time lets the admin Excluded Jobs panel filter by
            # state via cache → districts directly.
            ("last_district",       "TEXT"),
        ]:
            cur.execute(
                f"ALTER TABLE title_categorizations "
                f"ADD COLUMN IF NOT EXISTS {col} {sql_type}"
            )

        # Backfill base_degree / lane_credits
        cur.execute(r"""
            UPDATE salary_schedules
            SET base_degree = CASE
                WHEN education_lane ~ '^(BA|MA|PhD|EdD|EdS|DOC)(\+\d+)?$'
                    THEN regexp_replace(education_lane, '\+.*$', '')
                ELSE education_lane END,
            lane_credits = CASE
                WHEN education_lane ~ '^(BA|MA|PhD|EdD|EdS|DOC)\+(\d+)$'
                    THEN CAST(regexp_replace(education_lane, '^[^+]+\+', '') AS INTEGER)
                ELSE NULL END
            WHERE base_degree IS NULL;
        """)
        if cur.rowcount:
            logger.info("Lane backfill: populated base_degree/lane_credits for %d rows.", cur.rowcount)

        # BVSD step-band enforcement
        cur.execute("""
            UPDATE salary_rules SET extra_rules = jsonb_set(
                COALESCE(extra_rules, '{}'), '{experience_to_step}',
                '[{"min":0,"max":7,"step":0},{"min":8,"max":14,"step":1},{"min":15,"max":21,"step":2},{"min":22,"max":999,"step":3}]'::jsonb
            ), max_entry_experience = NULL
            WHERE district_name = 'Boulder Valley School District';
        """)

        # Deactivate jobs matching exclusion patterns
        for pat in ["%hourly itinerant%", "%behavior program facilitator%", "%advisor-gt%",
                    "%student support assistant%", "%school support assistant%", "%health assistant%",
                    "%before/after sch%", "%executive office assistant%",
                    "%assistant principal's assistant%", "%assistant principal%s assistant%",
                    "%classroom aide%", "%office executive assistant%",
                    "%campus supervisor%", "%internal posting only%", "%charter%",
                    # 2026-04-15: new exclusions added after Scrape Audit review
                    "%network administrator%", "%network administrrator%", "%peoplesoft%",
                    "%erp systems%", "%erp programmer%", "%system integration engineer%",
                    "%it security analyst%", "%it client services%", "%it college student%",
                    "%user support specialist%", "%technology support specialist%",
                    "%application specialist%", "%admissions specialist%",
                    "%facility rental specialist%", "%executive assistant%",
                    "%school security%", "%security officer%", "%security patrol%",
                    "%security guard%", "%security assistant%", "%safety and security%",
                    "%career/job fair%", "%recruitment fair%", "%recruitment event%",
                    "%banquet server%", "%sous chef%", "%procurement manager%",
                    "%procurement agent%", "%senior buyer%", "%manager, accounting%",
                    "%manager, budget%", "%manager of contract%", "%manager, facilities%",
                    "%partnerships coordinator%", "%community field coordinator%",
                    "%scheduler/dispatcher%", "%student teaching-%", "%first years chaplain%",
                    "%director of musical%", "%director - office of basic%",
                    "%director of facilities%", "%director of capital%",
                    "%behavior specialist%", "%behavioral specialist%",
                    "%boces behavioral%", "%family advocate%", "%braillist%",
                    "%career discovery%", "%anticipated career discovery%",
                    "%office assistant iii%", "%community liaison%", "%compact engines%",
                    "%sport utility%", "%real-time transcriber%", "%game management%",
                    "%curriculum implementation team%", "%auto technology licensed%",
                    "%licensed project contributor%", "%ot assessment specialist%",
                    "%audiology assistant%", "%title ix - nondiscrimination%",
                    # 2026-04-15: pre-approved hourly workers, food-mgmt services, contractors
                    "%food management%", "%activity worker%", "%event worker%",
                    "%contractor%", "%facilities director%",
                    # 2026-04-21: non-teaching clerical/support roles surfaced by Gemini triage
                    "%administrative specialist%", "%isf assistant%",
                    "%instructional materials%",
                    # 2026-04-24: external-apply redirects + non-teaching support/ops roles
                    "%apply directly with%", "%site aide%", "%operations and data%",
                    "%coordinator of operations%", "%aide-%", "%icts support%",
                    "%erp application%", "%preschool assistant%",
                    "%irrigation specialist%",
                    # 2026-04-25: surfaced via Recent Wins audit
                    "%asst advisor%", "%advisor asst%",
                    "%business professionals of america%",
                    "%national honor society%", "%future medical professionals%",
                    "%internships%", "%chromezone%", "%building coordinator%",
                    "%summer building%", "%base program site director%",
                    "%library media/tech assistant%", "%media/tech assistant%",
                    "%esy social worker%", "%esy bcba%", "%esy clinician%",
                    "%esy receptionist%", "%esy: bcba%", "%esy: social worker%",
                    "%esy: clinician%",
                    "%extended school year (esy) social worker%",
                    "%extended school year (esy) bcba%",
                    "%director of operations%", "%general counsel%",
                    "%oss esy principal%", "%special services aide%",
                    "%special education teacher assistant%"]:
            cur.execute("UPDATE jobs SET is_active = FALSE WHERE is_active = TRUE AND LOWER(title) LIKE %s", (pat,))
            if cur.rowcount:
                logger.info("Deactivated %d job(s) matching exclusion pattern '%s'.", cur.rowcount, pat)

        # 2026-04-15: Reactivate jobs over-excluded by substring matches. These
        # are legit teaching roles that the allowlist in utils/text_match.py now
        # protects, but existing rows were already marked inactive by prior runs.
        cur.execute("""
            UPDATE jobs SET is_active = TRUE
            WHERE is_active = FALSE
              AND LOWER(title) LIKE '%school psychologist - %'
              AND last_active > NOW() - INTERVAL '30 days'
        """)
        if cur.rowcount:
            logger.info("Reactivated %d school psychologist job(s) over-excluded by !substitute.", cur.rowcount)
        cur.execute("""
            UPDATE jobs SET is_active = TRUE
            WHERE is_active = FALSE
              AND LOWER(title) LIKE '%teacher pool%'
              AND last_active > NOW() - INTERVAL '30 days'
        """)
        if cur.rowcount:
            logger.info("Reactivated %d teacher pool job(s) over-excluded by !pool.", cur.rowcount)

        # 2026-04-25: Reactivate jobs wrongly excluded by overly-broad doormen.
        # Patterns now allowlisted in utils/text_match.py — flip recent rows back.
        # Each pattern is a substring that identifies a legit teacher title that
        # was being eaten by !deaf, !severe needs, !turnaround, !ets, !facilitator,
        # !homebound, !band director, !nce instructor, !instructional support staff,
        # !enrollment, or !transition services.
        for desc, pat in [
            ("teacher of the deaf",            "%teacher of the deaf%"),
            ("teacher, deaf",                  "%teacher, deaf%"),
            ("teacher - deaf",                 "%teacher - deaf%"),
            ("deaf and hard of hearing",       "%deaf and hard of hearing%"),
            ("deaf/hard of hearing",           "%deaf/hard of hearing%"),
            ("deaf/hard-of-hearing",           "%deaf/hard-of-hearing%"),
            ("severe needs teacher",           "%severe needs teacher%"),
            ("turnaround: teacher",            "%turnaround: teacher%"),
            ("turnaround: school-based",       "%turnaround: school-based%"),
            ("turnaround: clinical",           "%turnaround: clinical%"),
            ("turnaround: specialist",         "%turnaround: specialist%"),
            ("turnaround: coordinator",        "%turnaround: coordinator%"),
            ("turnaround: assistant head",     "%turnaround: assistant head%"),
            ("turnaround: ml director",        "%turnaround: ml director%"),
            ("turnaround principal",           "%turnaround principal%"),
            ("instructional support staff-middle", "%instructional support staff-middle%"),
            ("instructional support staff-elementary", "%instructional support staff-elementary%"),
            ("gifted and talented education facilitator", "%gifted and talented education facilitator%"),
            ("co-teaching facilitator",        "%co-teaching facilitator%"),
            ("homebound teacher",              "%homebound teacher%"),
            ("teacher of the homebound",       "%teacher of the homebound%"),
            ("teacher- band director",         "%teacher- band director%"),
            ("teacher - band director",        "%teacher - band director%"),
            ("music teacher and band director","%music teacher and band director%"),
            ("band director/teacher",          "%band director/teacher%"),
            ("concurrent enrollment",          "%concurrent enrollment%"),
            ("science instructor",             "%science instructor%"),
            ("ets, teacher",                   "%ets, %teacher%"),
            ("ets k-",                         "%ets k-%"),
            ("special education teacher/case manager", "%special education teacher/case manager%"),
        ]:
            cur.execute(
                "UPDATE jobs SET is_active = TRUE WHERE is_active = FALSE "
                "AND LOWER(title) LIKE %s AND last_active > NOW() - INTERVAL '30 days'",
                (pat,),
            )
            if cur.rowcount:
                logger.info("Reactivated %d '%s' job(s) — over-excluded by broad doorman.", cur.rowcount, desc)

        # Charter and ESY/ExtendedSchoolYear exclusions removed entirely on 2026-04-25.
        # Reactivate recent rows previously deactivated by !charter, !esy,
        # !extended school year, !bond. We don't filter by another exclusion
        # match here — if a row was active when first scraped and only got
        # deactivated by these specific patterns, it should come back. Other
        # exclusions still apply on next scrape if relevant.
        for desc, pat in [
            ("esy",                          "%esy%"),
            ("extended school year",         "%extended school year%"),
        ]:
            cur.execute(
                "UPDATE jobs SET is_active = TRUE WHERE is_active = FALSE "
                "AND LOWER(title) LIKE %s AND last_active > NOW() - INTERVAL '30 days'",
                (pat,),
            )
            if cur.rowcount:
                logger.info("Reactivated %d '%s' job(s) — exclusion removed.", cur.rowcount, desc)

        # Deactivate uncategorized jobs
        cur.execute("UPDATE jobs SET is_active = FALSE WHERE is_active = TRUE AND LOWER(category) = 'other'")
        if cur.rowcount:
            logger.info("Deactivated %d 'other' category job(s).", cur.rowcount)

        # 2026-05-03: Stale future-SY sweep relaxed from 60d to 180d. The
        # earlier 60d threshold over-fired on legitimate spring-for-fall
        # postings (e.g. Douglas County's "(2026-2027 School Year)" SPED
        # listings explicitly tagged for next year were getting deactivated).
        # 180d still catches the DPSK "Pooled - 2026-2027 SY" zombie class
        # (those have been listed for 9+ months) without harming normal
        # forward-looking hires. Idempotent.
        cur.execute(r"""
            UPDATE jobs SET is_active = FALSE
            WHERE is_active = TRUE
              AND posted_date IS NOT NULL
              AND posted_date <> ''
              AND (
                CASE WHEN posted_date ~ '^\d{4}-\d{2}-\d{2}$'
                     THEN TO_DATE(posted_date, 'YYYY-MM-DD')
                     WHEN posted_date ~ '^\d{1,2}/\d{1,2}/\d{4}$'
                     THEN TO_DATE(posted_date, 'FMMM/FMDD/YYYY')
                     ELSE NULL
                END
              ) < (CURRENT_DATE - INTERVAL '180 days')
              AND (
                title ~* '\m20[2-9][0-9]\s*[-–]\s*20[2-9][0-9]\M'
                OR title ~* '\msy\s*[2-9][0-9]\s*[-–]?\s*[2-9][0-9]\M'
              )
              AND (
                CASE
                  -- 4-digit form: extract first year, compare to current SY start
                  WHEN title ~* '\m20[2-9][0-9]\s*[-–]\s*20[2-9][0-9]\M' THEN
                    SUBSTRING(title FROM '\m(20[2-9][0-9])\s*[-–]\s*20[2-9][0-9]\M')::int
                  -- 2-digit form: SY26-27 → 2026
                  WHEN title ~* '\msy\s*([2-9][0-9])\s*[-–]?\s*[2-9][0-9]\M' THEN
                    2000 + SUBSTRING(title FROM '\msy\s*([2-9][0-9])\s*[-–]?\s*[2-9][0-9]\M')::int
                END
              ) > (
                -- Current SY start: Aug-Dec → this year, Jan-Jul → last year
                CASE WHEN EXTRACT(MONTH FROM CURRENT_DATE) >= 8
                     THEN EXTRACT(YEAR FROM CURRENT_DATE)::int
                     ELSE EXTRACT(YEAR FROM CURRENT_DATE)::int - 1
                END
              )
        """)
        if cur.rowcount:
            logger.info(
                "Deactivated %d stale future-SY job(s) (posted >180d ago, SY hasn't started).",
                cur.rowcount,
            )

        # 2026-05-03: Reactivate jobs that the older 60-day sweep wrongly
        # deactivated. Mirrors the relaxed criteria: any job currently
        # is_active=FALSE that DOES reference a future SY but is NOT
        # actually 180d+ old gets flipped back. Idempotent — once the row
        # is back to is_active=TRUE the WHERE clause won't match it again.
        cur.execute(r"""
            UPDATE jobs SET is_active = TRUE
            WHERE is_active = FALSE
              AND posted_date IS NOT NULL
              AND posted_date <> ''
              AND (
                CASE WHEN posted_date ~ '^\d{4}-\d{2}-\d{2}$'
                     THEN TO_DATE(posted_date, 'YYYY-MM-DD')
                     WHEN posted_date ~ '^\d{1,2}/\d{1,2}/\d{4}$'
                     THEN TO_DATE(posted_date, 'FMMM/FMDD/YYYY')
                     ELSE NULL
                END
              ) >= (CURRENT_DATE - INTERVAL '180 days')
              AND (
                title ~* '\m20[2-9][0-9]\s*[-–]\s*20[2-9][0-9]\M'
                OR title ~* '\msy\s*[2-9][0-9]\s*[-–]?\s*[2-9][0-9]\M'
              )
        """)
        if cur.rowcount:
            logger.info(
                "Reactivated %d future-SY job(s) wrongly deactivated by the prior 60d sweep.",
                cur.rowcount,
            )

        # 2026-05-03: Reverse the strategic narrow that deactivated 21
        # Boston Metro + Chicago Suburbs districts on 2026-05-02. User
        # wants to keep scraping all districts; the public-facing region
        # filters in app.js still drop MA/IL from chip presets.
        # Idempotent — once flipped back to TRUE this no-ops.
        cur.execute("""
            UPDATE districts SET active = TRUE
            WHERE active = FALSE
              AND region IN ('Boston Metro', 'Chicago Suburbs')
        """)
        if cur.rowcount:
            logger.info(
                "Reactivated %d Boston Metro / Chicago Suburbs district(s).",
                cur.rowcount,
            )

        # Recategorize misclassified jobs
        for new_cat, pat, old_cat in [
            ("early_childhood", "%early childhood%", "senior_admin"),
            ("student_support", "%social worker%", "senior_admin"),
            ("student_support", "%restorative practice%", "senior_admin"),
            ("school_admin", "%climate and culture%", "senior_admin"),
            ("student_support", "%english as a second language%", "secondary"),
            ("student_support", "%english language development%", "secondary"),
            ("student_support", "%english language learning%", "secondary"),
        ]:
            cur.execute(
                "UPDATE jobs SET category = %s WHERE is_active = TRUE AND LOWER(category) = %s AND LOWER(title) LIKE %s",
                (new_cat, old_cat, pat))
            if cur.rowcount:
                logger.info("Recategorized %d job(s) '%s' from %s → %s.", cur.rowcount, pat, old_cat, new_cat)

        # Significant/Moderate Support Needs are specialized SpEd programs that the
        # user categorizes as student_support, not sped. Title-specific so we recategorize
        # regardless of whatever category the match pipeline previously assigned.
        for pat in ["%significant support needs%", "%moderate needs teacher%"]:
            cur.execute(
                "UPDATE jobs SET category = 'student_support' "
                "WHERE is_active = TRUE AND LOWER(title) LIKE %s AND category != 'student_support'",
                (pat,),
            )
            if cur.rowcount:
                logger.info("Recategorized %d job(s) '%s' → student_support.", cur.rowcount, pat)

        # Clean up orphaned scrape_runs
        cur.execute("DELETE FROM scrape_runs WHERE district NOT IN (SELECT name FROM districts)")
        if cur.rowcount:
            logger.info("Cleaned up %d orphaned scrape_run(s).", cur.rowcount)

        # Backfill empty locations from district city_state
        cur.execute("""
            UPDATE jobs j SET location = d.city_state FROM districts d
            WHERE j.district = d.name AND j.is_active = TRUE
              AND (j.location IS NULL OR j.location = '')
              AND d.city_state IS NOT NULL AND d.city_state != ''
        """)
        if cur.rowcount:
            logger.info("Backfilled location for %d job(s).", cur.rowcount)

        # Fix PeopleSoft deep links
        cur.execute(r"""
            UPDATE jobs SET url = regexp_replace(url,
                'Page=HRS_APP_JBPST_FL&Action=U&FOCUS=Applicant&SiteId=\d+&JobOpeningId=\d+&PostingSeq=\d+',
                'FOCUS=Applicant&SiteId=3')
            WHERE url LIKE '%HRS_APP_JBPST_FL%'
        """)
        if cur.rowcount:
            logger.info("Fixed %d PeopleSoft deep link URL(s).", cur.rowcount)

        # Fix Oracle HCM proxy-domain URLs
        for old_host, new_host in [("dpsjobboard.dpsk12.org", "esgj.fa.us2.oraclecloud.com"),
                                   ("careers.dpsk12.org", "esgj.fa.us2.oraclecloud.com")]:
            cur.execute("UPDATE jobs SET url = REPLACE(url, %s, %s) WHERE url LIKE %s",
                        (old_host, new_host, f"%{old_host}%"))
            if cur.rowcount:
                logger.info("Fixed %d Oracle HCM URL(s): %s → %s.", cur.rowcount, old_host, new_host)

    def _fetchall_dicts(self, cur) -> List[Dict[str, Any]]:
        """Convert a cursor's results to a list of dicts."""
        columns = [desc[0] for desc in cur.description]
        return [dict(zip(columns, row)) for row in cur.fetchall()]

    # ------------------------------------------------------------------
    # Jobs
    # ------------------------------------------------------------------

    _UPSERT_JOB_SQL = """
        INSERT INTO jobs (
            job_id, district, title, url, category, location,
            posted_date, closing_date, description_snippet,
            first_seen, last_seen, is_active, notified
        ) VALUES (
            %s, %s, %s, %s, %s, %s,
            %s, %s, %s,
            %s, %s, TRUE, %s
        )
        ON CONFLICT (job_id) DO UPDATE
            SET last_seen           = EXCLUDED.last_seen,
                is_active           = TRUE,
                url                 = EXCLUDED.url,
                category            = COALESCE(NULLIF(EXCLUDED.category, ''), jobs.category),
                location            = COALESCE(NULLIF(EXCLUDED.location, ''), jobs.location),
                posted_date         = COALESCE(NULLIF(EXCLUDED.posted_date, ''), jobs.posted_date),
                closing_date        = COALESCE(NULLIF(EXCLUDED.closing_date, ''), jobs.closing_date),
                description_snippet = COALESCE(NULLIF(EXCLUDED.description_snippet, ''), jobs.description_snippet),
                notified            = CASE
                                        WHEN jobs.is_active = FALSE THEN FALSE
                                        ELSE jobs.notified
                                      END
        RETURNING (xmax = 0) AS is_new;
    """

    _city_state_cache: dict[str, str] = {}

    def _get_city_state(self, district: str, cur) -> str:
        """Return cached city_state for a district."""
        if district not in self._city_state_cache:
            cur.execute("SELECT city_state FROM districts WHERE name = %s", (district,))
            row = cur.fetchone()
            self._city_state_cache[district] = (row[0] if row and row[0] else "")
        return self._city_state_cache[district]

    def _upsert_job_exec(self, job: JobListing, cur) -> bool:
        """Execute the upsert SQL on the given cursor. Returns True if new."""
        now = _now()
        location = job.location or ""
        if not location.strip():
            location = self._get_city_state(job.district, cur)
        job_id = job.job_id or _generate_job_id(job.district, job.title, job.url, location)
        cur.execute(self._UPSERT_JOB_SQL, (
            job_id, job.district, job.title, job.url,
            job.category or "", location,
            job.posted_date or None, job.closing_date or None,
            job.description_snippet or "",
            now, now, job.notified,
        ))
        row = cur.fetchone()
        return bool(row and row[0])

    def upsert_job(self, job: JobListing) -> bool:
        """Insert a new job or update *last_seen* if it already exists.

        Returns ``True`` when the job is brand-new, ``False`` on update.
        On conflict, is_active is always reset to TRUE (handles reactivation).
        notified is reset to FALSE if the job was previously inactive so that
        subscribers are alerted about the reposted opening.
        """
        with self._cursor() as cur:
            return self._upsert_job_exec(job, cur)

    def upsert_job_cur(self, job: JobListing, cur) -> bool:
        """Upsert a job using an externally provided cursor.

        Identical to ``upsert_job`` but uses the caller's cursor so the
        operation participates in an existing transaction.  Returns ``True``
        when the row is brand-new.
        """
        return self._upsert_job_exec(job, cur)

    # Bidirectional search synonyms. If the user's full query matches any term
    # in a group, we expand to all terms in the group (OR'd on title+snippet).
    # Deliberately conservative: expansion only happens when the query EXACTLY
    # matches a group term, so "english teacher" stays literal but "english"
    # alone expands to also match "ELA Teacher", "Language Arts Teacher", etc.
    # Not sourced from config/job_titles.txt on purpose — that file is edited
    # frequently for categorization and coupling search to it would make every
    # category tweak silently change search results.
    _SEARCH_SYNONYM_GROUPS = [
        frozenset({"english", "ela", "language arts", "literacy"}),
        frozenset({"math", "mathematics", "maths"}),
        frozenset({"pe", "physical education", "phys ed"}),
        frozenset({"sped", "special education", "special ed"}),
        frozenset({"ece", "early childhood", "pre-k", "prek", "preschool"}),
        frozenset({"social studies", "history", "social science"}),
        frozenset({"esl", "ell", "mll", "english language learner", "english learner"}),
        frozenset({"slp", "speech language pathologist", "speech therapist", "speech"}),
        frozenset({"psychologist", "psychology"}),
        frozenset({"counselor", "counseling"}),
        frozenset({"librarian", "media specialist", "library"}),
        frozenset({"principal", "assistant principal", "ap"}),
        frozenset({"tech", "technology", "computer science", "cs"}),
    ]

    # Normalized-form lookup built lazily from _SEARCH_SYNONYM_GROUPS. Keyed
    # on each group term with all non-alphanumerics stripped, so "E.L.A.",
    # "ela", "ELA", and "e-l-a" all resolve to the same group. Multi-word
    # queries like "english teacher" normalize to "englishteacher" and miss
    # the lookup → stay literal, preserving the "only expand exact matches"
    # contract.
    _NORMALIZED_SYNONYM_LOOKUP: "Optional[Dict[str, List[str]]]" = None

    @staticmethod
    def _normalize_search(s: str) -> str:
        """Strip case + all non-alphanumerics. 'Pre-K' → 'prek', 'E.L.A.' → 'ela'."""
        return re.sub(r"[^a-z0-9]", "", s.lower())

    @classmethod
    def _get_synonym_lookup(cls) -> Dict[str, List[str]]:
        """Lazy-build and memoize the normalized → sorted-group lookup."""
        if cls._NORMALIZED_SYNONYM_LOOKUP is None:
            lookup: Dict[str, List[str]] = {}
            for group in cls._SEARCH_SYNONYM_GROUPS:
                sorted_group = sorted(group)
                for term in group:
                    lookup[cls._normalize_search(term)] = sorted_group
            cls._NORMALIZED_SYNONYM_LOOKUP = lookup
        return cls._NORMALIZED_SYNONYM_LOOKUP

    @classmethod
    def _expand_search_terms(cls, query: str) -> List[str]:
        """Return the list of terms to OR together for a given search query.

        Expansion only triggers when the normalized full query exactly matches
        a known group term. Otherwise returns [query_lower] so longer queries
        stay literal.
        """
        raw = (query or "").strip()
        if not raw:
            return []
        norm = cls._normalize_search(raw)
        if not norm:
            return []
        lookup = cls._get_synonym_lookup()
        if norm in lookup:
            return lookup[norm]
        return [raw.lower()]

    def get_all_jobs(
        self,
        district: Optional[str] = None,
        categories: Optional[List[str]] = None,
        search: Optional[str] = None,
        region_districts: Optional[List[str]] = None,
        since: Optional[str] = None,
        recency_days: Optional[int] = None,
        limit: int = 5000,
    ) -> List[Dict[str, Any]]:
        """Return jobs with optional filters.

        Parameters
        ----------
        district     : filter by exact district name (case-insensitive).
        categories   : filter by one or more categories (case-insensitive).
        search       : case-insensitive substring match on title or
                       description_snippet.
        since        : ISO timestamp — only return jobs with first_seen >= this.
        recency_days : when set, only return jobs whose effective date
                       (posted_date if parseable, else first_seen) is within
                       the last N days. Used by the public front page so the
                       default view doesn't surface ancient jobs.
        """
        clauses: List[str] = []
        params: List[Any] = []

        if district:
            clauses.append("LOWER(district) = LOWER(%s)")
            params.append(district)
        if categories:
            placeholders = ", ".join(["LOWER(%s)"] * len(categories))
            clauses.append(f"LOWER(category) IN ({placeholders})")
            params.extend(categories)
        if search:
            # Expand synonyms (e.g. "english" → {english, ela, language arts, literacy}).
            # Expansion only happens when the full query matches a known group term.
            expanded = self._expand_search_terms(search)
            expanded_likes = [f"%{term}%" for term in expanded]
            title_or = " OR ".join(["LOWER(title) LIKE %s"] * len(expanded_likes))
            snippet_or = " OR ".join(["LOWER(description_snippet) LIKE %s"] * len(expanded_likes))

            # Word-prefix matching on district: uses the ORIGINAL query only.
            # Expanding into district search would be nonsense (typing "english"
            # shouldn't match "Language Arts School District" by name).
            search_words = search.lower().split()
            if search_words:
                word_clauses = " AND ".join(
                    [r"LOWER(district) ~ ('\m' || %s)"] * len(search_words)
                )
                clauses.append(
                    f"(({title_or}) OR ({word_clauses}) OR ({snippet_or}))"
                )
                params.extend(expanded_likes)
                params.extend(search_words)
                params.extend(expanded_likes)
            else:
                clauses.append(f"(({title_or}) OR ({snippet_or}))")
                params.extend(expanded_likes)
                params.extend(expanded_likes)
        if region_districts is not None:
            if region_districts:
                placeholders = ", ".join(["%s"] * len(region_districts))
                clauses.append(f"district IN ({placeholders})")
                params.extend(region_districts)
            else:
                # No districts in this region — return nothing
                clauses.append("FALSE")

        if since:
            clauses.append("first_seen >= %s")
            params.append(since)

        if recency_days is not None and recency_days > 0:
            # Effective date = posted_date when parseable, else first_seen.
            # CURRENT_DATE - %s::int gives a date N days ago. Same coalesce
            # pattern used by deactivate_zombie_jobs so both ends of the
            # job lifecycle agree on what "old" means.
            clauses.append(f"{_DATE_COALESCE_SQL} >= (CURRENT_DATE - %s::int)")
            params.append(recency_days)

        # Only show currently active jobs (is_active = TRUE).
        # Historical queries bypass this by querying the table directly.
        clauses.append("is_active = TRUE")

        where = " WHERE " + " AND ".join(clauses)
        # Safety: f-string only inserts SQL structure (column names, operators, %s placeholders).
        # All user-supplied values are in `params` and passed to execute() separately.
        # Diverse interleaving: double round-robin by category then district.
        # Partition by (category, district) so we cycle through districts
        # within a category. Then rank districts within each category and
        # categories globally. Sorting by cd_rank first, then alternating
        # dist_ord and cat_ord ensures no clustering by category or district.
        sql = f"""SELECT * FROM (
                    SELECT *,
                      ROW_NUMBER() OVER (
                        PARTITION BY category, district
                        ORDER BY last_seen DESC
                      ) as cd_rank,
                      DENSE_RANK() OVER (
                        PARTITION BY category
                        ORDER BY district
                      ) as dist_ord,
                      DENSE_RANK() OVER (
                        ORDER BY category
                      ) as cat_ord
                    FROM jobs{where}
                  ) ranked
                  ORDER BY cd_rank ASC, dist_ord ASC, cat_ord ASC, last_seen DESC
                  LIMIT %s;"""
        params.append(limit)

        with self._cursor() as cur:
            cur.execute(sql, params)
            return self._fetchall_dicts(cur)

    _positions_lock = __import__("threading").Lock()

    def _load_positions_config(self) -> Dict[str, Any]:
        """Load positions.json config. Cached after first load (thread-safe)."""
        if not hasattr(self, "_positions_cache"):
            with self._positions_lock:
                if not hasattr(self, "_positions_cache"):  # double-check after lock
                    config_path = Path(__file__).resolve().parent.parent / "config" / "positions.json"
                    if config_path.exists():
                        try:
                            with open(config_path) as f:
                                self._positions_cache = json.load(f)
                        except (json.JSONDecodeError, OSError) as exc:
                            logger.error("Failed to parse positions.json: %s", exc)
                            self._positions_cache = {}
                    else:
                        logger.warning("positions.json not found at %s; position filtering disabled.", config_path)
                        self._positions_cache = {}
        return self._positions_cache

    def get_jobs_for_subscriber(self, subscriber: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Return jobs that match a subscriber's preferences.

        Matching logic:
        - If positions are specified, match jobs using position-based term
          matching: for each selected position, build LIKE clauses for its
          search terms against the job's category and title.
        - Falls back to legacy category + keyword matching if no positions.
        - District and exclusion filters always apply.
        """
        districts: List[str] = subscriber.get("districts") or []
        categories: List[str] = subscriber.get("categories") or []
        keywords: List[str] = subscriber.get("keywords") or []
        exclusions: List[str] = subscriber.get("exclusions") or []
        positions: List[str] = subscriber.get("positions") or []

        clauses: List[str] = []
        params: List[Any] = []

        # District filter
        if districts:
            placeholders = ", ".join(["%s"] * len(districts))
            clauses.append(f"LOWER(district) IN ({placeholders})")
            params.extend([d.lower() for d in districts])

        # Position-based matching (new system)
        if positions:
            positions_config = self._load_positions_config()
            pos_clauses: List[str] = []

            for pos_key in positions:
                # pos_key format: "category_key:position_key"
                parts = pos_key.split(":", 1)
                if len(parts) != 2:
                    continue
                cat_key, position_key = parts

                # Look up terms from positions config
                cat_config = positions_config.get(cat_key, {})
                pos_config = cat_config.get("positions", {}).get(position_key, {})
                terms = pos_config.get("terms", [])

                if not terms:
                    continue

                # Build title LIKE clauses for each term
                term_clauses: List[str] = []
                for term in terms:
                    term_clauses.append("LOWER(title) LIKE %s")
                    params.append(f"%{term.lower()}%")

                title_expr = f"({' OR '.join(term_clauses)})"

                # If location_terms are specified, require at least one to
                # match the job's location (or title) — this lets positions
                # like "Elementary School Admin" filter by school level.
                location_terms = pos_config.get("location_terms", [])
                if location_terms:
                    loc_clauses: List[str] = []
                    for lt in location_terms:
                        loc_clauses.append("(LOWER(COALESCE(location, '')) LIKE %s OR LOWER(title) LIKE %s)")
                        params.append(f"%{lt.lower()}%")
                        params.append(f"%{lt.lower()}%")
                    title_expr = f"({title_expr} AND ({' OR '.join(loc_clauses)}))"

                pos_clauses.append(title_expr)

            if pos_clauses:
                clauses.append(f"({' OR '.join(pos_clauses)})")
            else:
                # Positions were selected but no terms resolved (e.g. config missing).
                # Log a warning; fall through to return all jobs rather than nothing.
                logger.warning(
                    "Subscriber %s has positions %s but no terms resolved; returning all jobs.",
                    subscriber.get("email", "?"), positions,
                )
        else:
            # Legacy category + keyword matching for backwards compatibility
            if categories:
                placeholders = ", ".join(["%s"] * len(categories))
                clauses.append(f"LOWER(category) IN ({placeholders})")
                params.extend([c.lower() for c in categories])

            if keywords:
                kw_parts: List[str] = []
                for kw in keywords:
                    kw_parts.append(
                        "(LOWER(title) LIKE %s OR LOWER(description_snippet) LIKE %s)"
                    )
                    like = f"%{kw.lower()}%"
                    params.extend([like, like])
                clauses.append(f"({' OR '.join(kw_parts)})")

        # Exclusion filter
        for exc in exclusions:
            clauses.append(
                "LOWER(title) NOT LIKE %s AND LOWER(description_snippet) NOT LIKE %s"
            )
            like = f"%{exc.lower()}%"
            params.extend([like, like])

        # Only email active jobs — no point alerting on a posting that
        # has since been taken down.
        clauses.append("is_active = TRUE")

        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        # Safety: f-string only inserts SQL structure (%s placeholders, column names).
        # All user-supplied values are in `params` and passed to execute() separately.
        sql = f"SELECT * FROM jobs{where} ORDER BY last_seen DESC;"

        with self._cursor() as cur:
            cur.execute(sql, params)
            return self._fetchall_dicts(cur)

    def deactivate_missing_jobs(
        self,
        district: str,
        run_start_time: datetime,
        grace_hours: int = 72,
    ) -> int:
        """Mark jobs inactive for a district that weren't seen in the current run.

        A 72-hour grace window prevents false deactivations from ATS
        maintenance windows (e.g. Applitrack pulls jobs down on weekends).
        Jobs are only deactivated if last_seen is older than
        run_start_time - grace_hours.

        Returns the number of jobs deactivated.
        """
        cutoff = run_start_time - timedelta(hours=grace_hours)
        sql = """
            UPDATE jobs
            SET is_active   = FALSE,
                last_active = NOW()
            WHERE district  = %s
              AND is_active  = TRUE
              AND last_seen  < %s
        """
        with self._cursor() as cur:
            cur.execute(sql, (district, cutoff))
            count = cur.rowcount
            if count:
                logger.info(
                    "[%s] Deactivated %d job(s) not seen in current run "
                    "(grace window: %dh, cutoff: %s)",
                    district, count, grace_hours, cutoff.isoformat(),
                )
            return count

    def count_jobs(self) -> int:
        """Return total number of jobs."""
        with self._cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM jobs;")
            return cur.fetchone()[0]

    def count_jobs_since(self, since: str) -> int:
        """Return number of jobs posted since a given date.

        Prefers posted_date over first_seen so counts stay accurate
        even after a database rebuild.
        """
        with self._cursor() as cur:
            cur.execute(f"SELECT COUNT(*) FROM jobs WHERE {_DATE_COALESCE_SQL} >= %s::date;", (since,))
            return cur.fetchone()[0]

    def find_near_duplicate_jobs(self, similarity_threshold: float = 0.90) -> List[Dict[str, Any]]:
        """Find jobs within the same district that likely represent the same real job.

        Uses PostgreSQL's similarity() from pg_trgm to compare title+location.
        Two jobs are flagged if within the same active district they score >= threshold.
        Requires the pg_trgm extension (CREATE EXTENSION IF NOT EXISTS pg_trgm).

        Returns list of dicts: {district, title_a, title_b, location_a, location_b, similarity}
        Returns [] silently if pg_trgm isn't available.
        """
        with self._cursor() as cur:
            try:
                cur.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
            except Exception:
                # No superuser, extension may not be creatable — skip the check
                return []

            # Self-join active jobs in the same district, skipping identical rows.
            # Using a < b on job_id to avoid (a,b) and (b,a) duplicate pairs.
            cur.execute(
                """
                SELECT a.district, a.title, b.title, a.location, b.location,
                       similarity(a.title || ' ' || COALESCE(a.location,''),
                                  b.title || ' ' || COALESCE(b.location,'')) AS sim,
                       a.job_id, b.job_id
                  FROM jobs a
                  JOIN jobs b
                    ON a.district = b.district
                   AND a.job_id < b.job_id
                   AND a.is_active = TRUE
                   AND b.is_active = TRUE
                 WHERE similarity(a.title || ' ' || COALESCE(a.location,''),
                                  b.title || ' ' || COALESCE(b.location,'')) >= %s
                 ORDER BY sim DESC
                 LIMIT 100
                """,
                (similarity_threshold,),
            )
            return [
                {
                    "district": r[0],
                    "title_a": r[1],
                    "title_b": r[2],
                    "location_a": r[3] or "",
                    "location_b": r[4] or "",
                    "similarity": float(r[5]),
                    "job_id_a": r[6],
                    "job_id_b": r[7],
                }
                for r in cur.fetchall()
            ]

    def count_active_districts(self) -> int:
        """Return number of active districts."""
        with self._cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM districts WHERE active = TRUE;")
            return cur.fetchone()[0]

    def get_aged_out_jobs(self, days: int = 90) -> list[dict]:
        """Return jobs older than *days* by posted_date (or first_seen fallback).

        These are jobs still in the DB but hidden from the site by the 90-day
        display filter.  Returns list of dicts with title, district, posted_date.
        """
        cutoff = (_now() - timedelta(days=days)).strftime("%Y-%m-%d")
        sql = f"""
            SELECT title, district, posted_date, first_seen
            FROM jobs
            WHERE {_DATE_COALESCE_SQL} < %s::date
            ORDER BY district, title;
        """
        with self._cursor() as cur:
            cur.execute(sql, (cutoff,))
            rows = cur.fetchall()
        return [
            {
                "title": r[0],
                "district": r[1],
                "date": r[2] or (r[3].strftime("%Y-%m-%d") if r[3] else "unknown"),
            }
            for r in rows
        ]

    def deactivate_zombie_jobs(self, days: int = 90) -> dict:
        """Mark jobs as inactive when their effective posted date is older than
        *days*, regardless of whether scrapers still see them.

        Why: today the only thing that flips `is_active` to FALSE is a
        successful scrape that DOESN'T return the job. So a posting the
        district forgot to take down (but the ATS still serves) would stay
        active indefinitely, and a posting under a circuit-broken scraper
        also stays active because nothing dethrones it. Both lead to
        "Math Teacher (posted 18 months ago)" zombies on the public board.

        Effective date = posted_date when parseable, else first_seen.

        Returns dict with:
          total:  rows deactivated this call
          recent: subset of `total` whose first_seen was within the last
                  14 days. A high `recent` value is the regression signal —
                  it means we just scraped a job and the sweep killed it,
                  which usually points at a posted_date parser change rather
                  than legitimate aging-out.
        """
        cutoff = (_now() - timedelta(days=days)).strftime("%Y-%m-%d")
        # CTE so we get aggregate counts in one round-trip and avoid a second
        # query that could race with concurrent scrape inserts.
        sql = f"""
            WITH killed AS (
                UPDATE jobs
                SET is_active = FALSE,
                    last_active = NOW()
                WHERE is_active = TRUE
                  AND {_DATE_COALESCE_SQL} < %s::date
                RETURNING first_seen
            )
            SELECT
                COUNT(*) AS total,
                COUNT(*) FILTER (
                    WHERE first_seen > NOW() - INTERVAL '14 days'
                ) AS recent
            FROM killed;
        """
        with self._cursor() as cur:
            cur.execute(sql, (cutoff,))
            row = cur.fetchone()
        total = int(row[0]) if row else 0
        recent = int(row[1]) if row else 0
        if total:
            logger.info(
                "Deactivated %d zombie job(s) older than %d days (recent: %d)",
                total, days, recent,
            )
        return {"total": total, "recent": recent}

    def purge_old_records(self, days: int = 365) -> int:
        """Delete inactive job records older than *days* since they were last active.

        Only removes rows where is_active = FALSE so that historical posting
        data is preserved for analytics.  Active jobs are never deleted.
        Default retention is 1 year of inactive history.

        Returns the number of rows deleted.
        """
        cutoff = _now() - timedelta(days=days)
        sql = "DELETE FROM jobs WHERE is_active = FALSE AND last_active < %s;"
        with self._cursor() as cur:
            cur.execute(sql, (cutoff,))
            return cur.rowcount

    # ------------------------------------------------------------------
    # Scrape runs
    # ------------------------------------------------------------------

    _LOG_SCRAPE_RUN_SQL = """
        INSERT INTO scrape_runs
            (run_time, district, jobs_found, jobs_matched, new_jobs, errors,
             duration_seconds, status, content_hash, scraper_type, fingerprint)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
    """

    def _log_scrape_run_exec(
        self, cur, district: str, jobs_found: int, jobs_matched: int,
        new_jobs: int, errors: str, duration_seconds: float, status: str,
        content_hash: str = "", scraper_type: str = "",
        fingerprint: dict | None = None,
    ) -> None:
        import json as _json
        if not status:
            status = "fail" if errors else "success"
        cur.execute(self._LOG_SCRAPE_RUN_SQL, (
            _now(), district, jobs_found, jobs_matched,
            new_jobs, errors, duration_seconds, status, content_hash,
            scraper_type, _json.dumps(fingerprint or {}),
        ))

    def log_scrape_run(
        self,
        district: str,
        jobs_found: int = 0,
        jobs_matched: int = 0,
        new_jobs: int = 0,
        errors: str = "",
        duration_seconds: float = 0.0,
        status: str = "",
        content_hash: str = "",
        scraper_type: str = "",
        fingerprint: dict | None = None,
    ) -> None:
        """Record a single scrape run."""
        with self._cursor() as cur:
            self._log_scrape_run_exec(
                cur, district, jobs_found, jobs_matched,
                new_jobs, errors, duration_seconds, status, content_hash,
                scraper_type, fingerprint,
            )

    def log_scrape_run_cur(
        self,
        cur,
        district: str,
        jobs_found: int = 0,
        jobs_matched: int = 0,
        new_jobs: int = 0,
        errors: str = "",
        duration_seconds: float = 0.0,
        status: str = "",
        content_hash: str = "",
        scraper_type: str = "",
        fingerprint: dict | None = None,
    ) -> None:
        """Log a scrape run using an externally provided cursor (for transactions)."""
        self._log_scrape_run_exec(
            cur, district, jobs_found, jobs_matched,
            new_jobs, errors, duration_seconds, status, content_hash,
            scraper_type, fingerprint,
        )

    def get_content_hash_age(self, district: str) -> Optional[int]:
        """Return days since content hash last changed, or None if no history."""
        sql = """
            SELECT content_hash, run_time FROM scrape_runs
            WHERE district = %s AND content_hash != '' AND status = 'success'
            ORDER BY run_time DESC LIMIT 30;
        """
        with self._cursor() as cur:
            cur.execute(sql, (district,))
            rows = cur.fetchall()
        if not rows:
            return None
        current_hash = rows[0][0]
        last_changed = rows[0][1]
        for h, t in rows[1:]:
            if h != current_hash:
                break
            last_changed = t
        now = _now()
        if last_changed.tzinfo is None:
            from datetime import timezone
            last_changed = last_changed.replace(tzinfo=timezone.utc)
        return (now - last_changed).days

    # ------------------------------------------------------------------
    # Rate-limit memory
    # ------------------------------------------------------------------

    def get_all_district_base_delays(self) -> Dict[str, float]:
        """Return per-district base_delay for all districts with elevated delays."""
        sql = "SELECT name, last_base_delay FROM districts WHERE last_base_delay > 1.0"
        with self._cursor() as cur:
            cur.execute(sql)
            return {row[0]: row[1] for row in cur.fetchall()}

    def set_district_base_delay(self, district: str, delay: float) -> None:
        """Persist the rate-limit base_delay for a district."""
        sql = "UPDATE districts SET last_base_delay = %s WHERE name = %s"
        with self._cursor() as cur:
            cur.execute(sql, (delay, district))

    # ------------------------------------------------------------------
    # Fingerprint regression
    # ------------------------------------------------------------------

    def get_previous_fingerprint(self, district: str) -> Optional[dict]:
        """Return the fingerprint from the most recent successful scrape run."""
        import json as _json
        sql = r"""
            SELECT fingerprint FROM scrape_runs
            WHERE district = %s AND status = 'success'
              AND fingerprint IS NOT NULL AND fingerprint::text != '{}'
            ORDER BY run_time DESC LIMIT 1 OFFSET 1
        """
        with self._cursor() as cur:
            cur.execute(sql, (district,))
            row = cur.fetchone()
        if not row or not row[0]:
            return None
        fp = row[0]
        return fp if isinstance(fp, dict) else _json.loads(fp)

    def get_district_intelligence(self) -> Dict[str, Dict[str, Any]]:
        """Return per-district maintenance intelligence in a single query.

        Returns a dict keyed by district name with fields:
            silent_failure   bool   — 3 consecutive successful runs with 0 jobs
            last_new_job     datetime | None — most recent first_seen in jobs table
            new_24h          int    — new jobs found in last 24 hours
            new_prev_24h     int    — new jobs found in prior 24-hour window
        """
        sql = """
            WITH recent_clean AS (
                SELECT district, jobs_found, new_jobs, run_time,
                       ROW_NUMBER() OVER (
                           PARTITION BY district ORDER BY run_time DESC
                       ) AS rn
                FROM scrape_runs
                WHERE errors = '' OR errors IS NULL
            ),
            silent_failures AS (
                SELECT district,
                       (  COUNT(*)        FILTER (WHERE rn <= 3) = 3
                        AND COUNT(*) FILTER (WHERE rn <= 3 AND jobs_found = 0) = 3
                       ) AS silent_failure
                FROM recent_clean
                GROUP BY district
            ),
            job_deltas AS (
                SELECT district,
                       COALESCE(SUM(new_jobs) FILTER (
                           WHERE run_time >= NOW() - INTERVAL '24 hours'
                       ), 0) AS new_24h,
                       COALESCE(SUM(new_jobs) FILTER (
                           WHERE run_time >= NOW() - INTERVAL '48 hours'
                             AND run_time <  NOW() - INTERVAL '24 hours'
                       ), 0) AS new_prev_24h
                FROM scrape_runs
                GROUP BY district
            ),
            last_job AS (
                SELECT district, MAX(first_seen) AS last_new_job_found
                FROM jobs
                GROUP BY district
            ),
            last_error AS (
                SELECT district, MAX(run_time) AS last_error_at
                FROM scrape_runs
                WHERE errors IS NOT NULL AND errors != ''
                GROUP BY district
            ),
            last_clean_run AS (
                SELECT district, MAX(run_time) AS last_clean_at
                FROM scrape_runs
                WHERE errors IS NULL OR errors = ''
                GROUP BY district
            ),
            first_run AS (
                SELECT district, MIN(run_time) AS first_run_at
                FROM scrape_runs
                GROUP BY district
            ),
            all_districts AS (
                SELECT DISTINCT district FROM scrape_runs
            )
            SELECT ad.district,
                   COALESCE(sf.silent_failure, FALSE) AS silent_failure,
                   COALESCE(jd.new_24h, 0)      AS new_24h,
                   COALESCE(jd.new_prev_24h, 0) AS new_prev_24h,
                   lj.last_new_job_found,
                   le.last_error_at,
                   lcr.last_clean_at,
                   fr.first_run_at
            FROM all_districts ad
            LEFT JOIN silent_failures  sf  ON sf.district  = ad.district
            LEFT JOIN job_deltas       jd  ON jd.district  = ad.district
            LEFT JOIN last_job         lj  ON lj.district  = ad.district
            LEFT JOIN last_error       le  ON le.district  = ad.district
            LEFT JOIN last_clean_run   lcr ON lcr.district = ad.district
            LEFT JOIN first_run        fr  ON fr.district  = ad.district;
        """
        with self._cursor() as cur:
            cur.execute(sql)
            rows = self._fetchall_dicts(cur)
        result = {r["district"]: r for r in rows}

        # Merge diagnosis data from districts table
        diag_sql = """
            SELECT name, diagnosis, diagnosed_at FROM districts
            WHERE diagnosis IS NOT NULL AND diagnosis != '';
        """
        with self._cursor() as cur:
            cur.execute(diag_sql)
            for row in cur.fetchall():
                name = row[0]
                if name in result:
                    result[name]["diagnosis"] = row[1]
                    result[name]["diagnosed_at"] = row[2]

        # Merge peak-baseline tracker so callers can compute first_scrape
        # status (peak_jobs_at IS NULL + has scrape runs).
        peak_sql = "SELECT name, peak_jobs_at FROM districts;"
        with self._cursor() as cur:
            cur.execute(peak_sql)
            for row in cur.fetchall():
                name = row[0]
                if name in result:
                    result[name]["peak_jobs_at"] = row[1]

        return result

    def get_last_scrape_time(self) -> Optional[datetime]:
        """Return the most recent successful scrape run_time, or None."""
        sql = """
            SELECT run_time FROM scrape_runs
            WHERE errors = '' OR errors IS NULL
            ORDER BY run_time DESC LIMIT 1;
        """
        with self._cursor() as cur:
            cur.execute(sql)
            row = cur.fetchone()
            return row[0] if row else None

    def log_scraper_failure(
        self,
        district_name: str,
        scraper_type: str,
        error_message: str,
        error_type: str = "unknown"
    ) -> None:
        """
        Log a scraper failure to the database for historical tracking.

        Args:
            district_name: Name of the district that failed
            scraper_type: Type of scraper (applitrack, redrover, etc.)
            error_message: The error message or exception string
            error_type: Category of error (timeout, blocked, parse_error, unknown)
        """
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO scraper_failures
                   (district_name, scraper_type, error_message, error_type)
                   VALUES (%s, %s, %s, %s)""",
                (district_name, scraper_type, error_message, error_type)
            )

    # ----- PDF auto-recovery audit log -----

    def log_pdf_recovery(
        self,
        district_name: str,
        school_year: Optional[str],
        pdf_kind: Optional[str],
        pdf_key: Optional[str],
    ) -> None:
        """Record an auto-recovered orphan PDF reference. Surfaces in admin UI."""
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO pdf_recovery_log
                   (district_name, school_year, pdf_kind, pdf_key)
                   VALUES (%s, %s, %s, %s)""",
                (district_name, school_year or "", pdf_kind or "", pdf_key or ""),
            )

    def get_active_pdf_recoveries(self) -> Dict[str, List[Dict[str, Any]]]:
        """Return uncleared recoveries grouped by district_name.

        Each entry: {school_year, pdf_kind, pdf_key, recovered_at}.
        """
        result: Dict[str, List[Dict[str, Any]]] = {}
        with self._cursor() as cur:
            cur.execute(
                """SELECT district_name, school_year, pdf_kind, pdf_key, recovered_at
                   FROM pdf_recovery_log
                   WHERE cleared_at IS NULL
                   ORDER BY recovered_at DESC"""
            )
            for row in cur.fetchall():
                result.setdefault(row[0], []).append({
                    "school_year": row[1],
                    "pdf_kind": row[2],
                    "pdf_key": row[3],
                    "recovered_at": row[4].isoformat() if row[4] else None,
                })
        return result

    def clear_pdf_recoveries(self, district_name: str) -> int:
        """Mark all active recoveries for a district as cleared. Returns count."""
        with self._cursor() as cur:
            cur.execute(
                """UPDATE pdf_recovery_log
                   SET cleared_at = NOW()
                   WHERE district_name = %s AND cleared_at IS NULL""",
                (district_name,),
            )
            return cur.rowcount or 0

    def get_recent_scraper_failures(
        self,
        district_name: Optional[str] = None,
        days: int = 30
    ) -> List[Dict[str, Any]]:
        """
        Get recent scraper failures, optionally filtered by district.

        Args:
            district_name: Optional district to filter by
            days: Number of days to look back (default: 30)

        Returns:
            List of failure records with timestamps
        """
        with self._cursor() as cur:
            if district_name:
                cur.execute(
                    """SELECT district_name, scraper_type, error_message,
                              error_type, failed_at
                       FROM scraper_failures
                       WHERE district_name = %s
                         AND failed_at >= NOW() - INTERVAL '%s days'
                       ORDER BY failed_at DESC""",
                    (district_name, days)
                )
            else:
                cur.execute(
                    """SELECT district_name, scraper_type, error_message,
                              error_type, failed_at
                       FROM scraper_failures
                       WHERE failed_at >= NOW() - INTERVAL '%s days'
                       ORDER BY failed_at DESC
                       LIMIT 100""",
                    (days,)
                )
            return self._fetchall_dicts(cur)

    def get_previous_scrape_counts(self) -> Dict[str, int]:
        """Return the most recent jobs_found per district from scrape_runs.

        Used for staleness detection — comparing the current run against
        the previous run to flag big drops.
        """
        sql = """
            SELECT DISTINCT ON (district) district, jobs_found
            FROM scrape_runs
            WHERE errors = '' OR errors IS NULL
            ORDER BY district, run_time DESC;
        """
        with self._cursor() as cur:
            cur.execute(sql)
            rows = self._fetchall_dicts(cur)
        return {r["district"]: r["jobs_found"] for r in rows}

    def get_avg_scrape_durations(self) -> Dict[str, float]:
        """Return average scrape duration per district from last 10 successful runs."""
        sql = """
            SELECT district, AVG(duration_seconds) as avg_dur
            FROM (
                SELECT district, duration_seconds,
                       ROW_NUMBER() OVER (PARTITION BY district ORDER BY run_time DESC) rn
                FROM scrape_runs
                WHERE (errors = '' OR errors IS NULL) AND duration_seconds > 0
            ) sub
            WHERE rn <= 10
            GROUP BY district;
        """
        with self._cursor() as cur:
            cur.execute(sql)
            rows = self._fetchall_dicts(cur)
        return {r["district"]: float(r["avg_dur"]) for r in rows}

    def get_7day_rolling_avg(self, district: str) -> Optional[float]:
        """Return the 7-day rolling average of jobs_found for a district.

        Only considers successful runs (no errors). Returns None if no
        data exists in the window.
        """
        sql = """
            SELECT AVG(jobs_found) AS avg_jobs
            FROM scrape_runs
            WHERE district = %s
              AND (errors = '' OR errors IS NULL)
              AND run_time >= NOW() - INTERVAL '7 days';
        """
        with self._cursor() as cur:
            cur.execute(sql, (district,))
            row = cur.fetchone()
            return float(row[0]) if row and row[0] is not None else None

    def update_scrape_run_status(self, district: str, status: str) -> None:
        """Update the status of the most recent scrape run for a district."""
        sql = """
            UPDATE scrape_runs SET status = %s
            WHERE id = (
                SELECT id FROM scrape_runs
                WHERE district = %s
                ORDER BY run_time DESC LIMIT 1
            );
        """
        with self._cursor() as cur:
            cur.execute(sql, (status, district))

    def get_consecutive_zero_runs(self, district: str) -> int:
        """Count consecutive most-recent runs where jobs_found = 0.

        Only considers runs without errors (empty results, not failures).
        Returns the streak length (0 if the most recent run found jobs).

        2026-05-01 hardening: require the streak to span ≥30 minutes —
        Weld County RE-4 trips the circuit breaker every few hours via
        3 zero-runs within a 12-minute window (RedRover transient
        rate-limits/timeouts that recover on the next scheduled scrape).
        Per-minute flap shouldn't fire urgent alerts. If a district had
        nonzero jobs within the last 4 hours, return 0 — not a real
        outage, just a transient blip.

        2026-05-02 hardening: require ≥1 nonzero run in the past 30 days
        before treating a zero-streak as a silent failure. Pueblo D60/D70
        legitimately post 0 teacher jobs for stretches; without this, the
        circuit breaker fires on districts that have never produced
        results, drowning real outages in noise. If there's no nonzero
        run within 30d, it's not a regression — there's no baseline.
        """
        sql = """
            SELECT jobs_found, run_time
            FROM scrape_runs
            WHERE district = %s AND (errors = '' OR errors IS NULL)
            ORDER BY run_time DESC
            LIMIT 10;
        """
        with self._cursor() as cur:
            cur.execute(sql, (district,))
            rows = cur.fetchall()

        count = 0
        first_zero_time = None
        last_nonzero_time = None
        for jobs_found, run_time in rows:
            if jobs_found == 0:
                count += 1
                first_zero_time = run_time  # earliest in the streak (loop walks back)
            else:
                last_nonzero_time = run_time
                break

        # Suppress streaks that span less than 30 minutes — those are
        # transient rate-limits / timeouts, not silent failures. If a
        # nonzero run was within 4 hours of the streak start, it's flap.
        if count >= 3 and first_zero_time is not None:
            if last_nonzero_time is not None:
                # Streak doesn't go back forever — there was a nonzero run
                # somewhere in the window.
                gap = (last_nonzero_time - first_zero_time).total_seconds() if last_nonzero_time > first_zero_time else 0
                # If the most recent nonzero was within 4 hours of the
                # earliest zero, the district is alive — short-circuit
                # the alert.
                if abs(gap) < 4 * 3600:
                    return 0

        # No-baseline guard: require a nonzero run within the past 30 days
        # before flagging a zero-streak as silent failure. This catches
        # the Pueblo class of false positive — districts that legitimately
        # have no postings for weeks at a time.
        if count >= 3:
            baseline_sql = """
                SELECT 1 FROM scrape_runs
                WHERE district = %s
                  AND jobs_found > 0
                  AND run_time > NOW() - INTERVAL '30 days'
                LIMIT 1
            """
            with self._cursor() as cur2:
                cur2.execute(baseline_sql, (district,))
                if cur2.fetchone() is None:
                    return 0
        return count

    def get_consecutive_failed_runs(self, district: str) -> int:
        """Count consecutive most-recent runs that failed (errors set).

        Walks back from the latest run; stops at the first success.
        Used by anomaly detection to trigger AI diagnosis when a scraper
        repeatedly raises (e.g. Jeffco PeopleSoft ScraperBlocked) — the
        zero-streak path won't catch this because failed runs DO log errors.
        """
        sql = """
            SELECT errors
            FROM scrape_runs
            WHERE district = %s
            ORDER BY run_time DESC
            LIMIT 10;
        """
        with self._cursor() as cur:
            cur.execute(sql, (district,))
            rows = cur.fetchall()
        count = 0
        for (errors,) in rows:
            if errors and str(errors).strip():
                count += 1
            else:
                break
        return count

    def purge_old_scrape_runs(self, keep_days: int = 90) -> int:
        """Delete scrape_runs older than *keep_days*.

        Returns the number of rows deleted.
        """
        sql = """
            DELETE FROM scrape_runs
            WHERE run_time < NOW() - INTERVAL '1 day' * %s;
        """
        with self._cursor() as cur:
            cur.execute(sql, (keep_days,))
            return cur.rowcount

    # ------------------------------------------------------------------
    # Silent-zero rescue queue
    # ------------------------------------------------------------------

    def flag_silent_zero(self, district: str) -> None:
        """Flag a district as a suspected silent-zero (burst-throttled)
        scrape result. UPSERTs into silent_zero_queue:
          - new row → attempts=0, fresh flagged_at
          - existing unresolved row → reset flagged_at, leave attempts intact
            so we don't lose the "we already tried 2 times this cycle" state
          - resolved row → reopen by clearing resolved_at, reset attempts
        """
        sql = """
            INSERT INTO silent_zero_queue (district, flagged_at, attempts)
            VALUES (%s, NOW(), 0)
            ON CONFLICT (district) DO UPDATE
              SET flagged_at  = NOW(),
                  attempts    = CASE
                      WHEN silent_zero_queue.resolved_at IS NOT NULL THEN 0
                      ELSE silent_zero_queue.attempts
                  END,
                  resolved_at = NULL;
        """
        with self._cursor() as cur:
            cur.execute(sql, (district,))

    def get_pending_rescues(
        self, max_attempts: int = 3, stale_hours: int = 6,
    ) -> List[Dict[str, Any]]:
        """Return districts queued for rescue. Excludes resolved rows,
        rows already over max_attempts, and stale flags (older than
        stale_hours — point of a rescue is to retry in the next 10–15
        min, not days later)."""
        sql = """
            SELECT district, flagged_at, attempts, last_attempt_at, last_result
              FROM silent_zero_queue
             WHERE resolved_at IS NULL
               AND attempts < %s
               AND flagged_at > NOW() - INTERVAL '1 hour' * %s
             ORDER BY flagged_at ASC;
        """
        with self._cursor() as cur:
            cur.execute(sql, (max_attempts, stale_hours))
            return self._fetchall_dicts(cur)

    def mark_rescue_attempt(
        self, district: str, result: str, succeeded: bool,
    ) -> None:
        """Record the outcome of a rescue attempt.

        succeeded=True → mark resolved (resolved_at=NOW).
        succeeded=False → increment attempts, store last_result.
        """
        if succeeded:
            sql = """
                UPDATE silent_zero_queue
                   SET attempts        = attempts + 1,
                       last_attempt_at = NOW(),
                       last_result     = %s,
                       resolved_at     = NOW()
                 WHERE district = %s;
            """
        else:
            sql = """
                UPDATE silent_zero_queue
                   SET attempts        = attempts + 1,
                       last_attempt_at = NOW(),
                       last_result     = %s
                 WHERE district = %s;
            """
        with self._cursor() as cur:
            cur.execute(sql, (result, district))

    def purge_resolved_rescues(self, hours: int = 24) -> int:
        """Delete resolved rescue rows older than *hours*. Returns row count."""
        sql = """
            DELETE FROM silent_zero_queue
             WHERE resolved_at IS NOT NULL
               AND resolved_at < NOW() - INTERVAL '1 hour' * %s;
        """
        with self._cursor() as cur:
            cur.execute(sql, (hours,))
            return cur.rowcount

    # ------------------------------------------------------------------
    # Districts
    # ------------------------------------------------------------------

    def get_districts(self, active_only: bool = True) -> List[Dict[str, Any]]:
        """Return tracked districts as a list of dicts."""
        sql = "SELECT * FROM districts"
        params: List[Any] = []
        if active_only:
            sql += " WHERE active = TRUE"
        sql += " ORDER BY name;"
        with self._cursor() as cur:
            cur.execute(sql, params)
            return self._fetchall_dicts(cur)

    def add_district(
        self,
        name: str,
        region: str,
        url: str,
        scraper: str,
        notes: str = "",
        city_state: str = "",
        domain: str = "",
        boarddocs_url: str = "",
        diligent_url: str = "",
        boardbook_url: str = "",
        website_url: str = "",
        portal_type: str = "",
    ) -> bool:
        """Add a new district. Returns ``True`` on success, ``False`` if the
        district already exists."""
        sql = """
            INSERT INTO districts (name, region, url, scraper, notes, city_state,
                                   domain, boarddocs_url, diligent_url, boardbook_url, website_url, portal_type)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (name) DO UPDATE SET
                region = EXCLUDED.region,
                url = EXCLUDED.url,
                scraper = EXCLUDED.scraper,
                notes = EXCLUDED.notes,
                city_state = EXCLUDED.city_state,
                domain = EXCLUDED.domain,
                boarddocs_url = EXCLUDED.boarddocs_url,
                diligent_url = EXCLUDED.diligent_url,
                boardbook_url = EXCLUDED.boardbook_url,
                website_url = EXCLUDED.website_url,
                portal_type = EXCLUDED.portal_type;
        """
        with self._cursor() as cur:
            cur.execute(sql, (name, region, url, scraper, notes, city_state,
                              domain, boarddocs_url, diligent_url, boardbook_url, website_url, portal_type))
            return cur.rowcount > 0

    def get_districts_for_artemis(self, name: Optional[str] = None) -> List[Dict[str, Any]]:
        """Load districts with Artemis portal metadata from the unified table.

        Returns dicts with: name, domain, boarddocs_url, diligent_url,
        boardbook_url, website_url, portal_type.  Filters to districts
        that have at least a domain set (i.e. have Artemis-relevant data).
        """
        sql = """SELECT name, domain, boarddocs_url, diligent_url,
                        boardbook_url, website_url, portal_type,
                        COALESCE(disabled_scrapers, '') AS disabled_scrapers,
                        last_artemis_success_at
                 FROM districts
                 WHERE domain != '' AND domain IS NOT NULL"""
        params: List[Any] = []
        if name:
            sql += " AND name = %s"
            params.append(name)
        sql += " ORDER BY name;"
        with self._cursor() as cur:
            cur.execute(sql, params)
            return self._fetchall_dicts(cur)

    # ------------------------------------------------------------------
    # Artemis admin controls + telemetry
    # ------------------------------------------------------------------

    def get_disabled_scrapers(self, district_name: str) -> List[str]:
        """Return the list of scrapers an admin has disabled for a district."""
        sql = "SELECT COALESCE(disabled_scrapers, '') FROM districts WHERE name = %s;"
        with self._cursor() as cur:
            cur.execute(sql, (district_name,))
            row = cur.fetchone()
        if not row:
            return []
        raw = (row[0] or "").strip()
        if not raw:
            return []
        return [s.strip() for s in raw.split(",") if s.strip()]

    def set_disabled_scrapers(self, district_name: str, scrapers: List[str]) -> bool:
        """Replace a district's disabled-scrapers list. Returns True on success."""
        clean = ",".join(s.strip() for s in scrapers if s and s.strip())
        sql = "UPDATE districts SET disabled_scrapers = %s WHERE name = %s;"
        with self._cursor() as cur:
            cur.execute(sql, (clean, district_name))
            return cur.rowcount > 0

    def record_artemis_source_run(
        self,
        district_name: str,
        scraper: str,
        candidates_found: int,
        candidates_downloaded: int,
        duration_ms: int,
        status: str = "ok",
        error_message: str = "",
    ) -> None:
        """Insert a row into artemis_source_runs telemetry."""
        sql = """
            INSERT INTO artemis_source_runs
                (district_name, scraper, candidates_found, candidates_downloaded,
                 duration_ms, status, error_message)
            VALUES (%s, %s, %s, %s, %s, %s, %s);
        """
        with self._cursor() as cur:
            cur.execute(sql, (
                district_name, scraper, candidates_found, candidates_downloaded,
                duration_ms, status, error_message or "",
            ))

    def get_artemis_source_stats(self, district_name: Optional[str] = None,
                                  days: int = 30) -> List[Dict[str, Any]]:
        """Aggregated per-(district, scraper) stats over the last N days."""
        sql = """
            SELECT district_name, scraper,
                   COUNT(*) AS attempts,
                   SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS ok_count,
                   SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END) AS error_count,
                   SUM(candidates_found) AS total_candidates,
                   SUM(candidates_downloaded) AS total_downloaded,
                   AVG(duration_ms)::INT AS avg_duration_ms,
                   MAX(run_started_at) AS last_run_at
            FROM artemis_source_runs
            WHERE run_started_at >= NOW() - (%s || ' days')::INTERVAL
        """
        params: List[Any] = [str(int(days))]
        if district_name:
            sql += " AND district_name = %s"
            params.append(district_name)
        sql += " GROUP BY district_name, scraper ORDER BY district_name, scraper;"
        with self._cursor() as cur:
            cur.execute(sql, params)
            return self._fetchall_dicts(cur)

    def get_latest_source_errors(self, district_name: str) -> List[Dict[str, Any]]:
        """Return the most-recent run row per scraper for a district (for the
        'why zero?' hover tooltip in the admin UI)."""
        sql = """
            SELECT DISTINCT ON (scraper)
                   scraper, status, error_message, candidates_found,
                   candidates_downloaded, run_started_at
            FROM artemis_source_runs
            WHERE district_name = %s
            ORDER BY scraper, run_started_at DESC;
        """
        with self._cursor() as cur:
            cur.execute(sql, (district_name,))
            return self._fetchall_dicts(cur)

    def mark_artemis_success(self, district_name: str) -> None:
        """Stamp last_artemis_success_at = NOW() on a district."""
        sql = "UPDATE districts SET last_artemis_success_at = NOW() WHERE name = %s;"
        with self._cursor() as cur:
            cur.execute(sql, (district_name,))

    def get_last_artemis_success(self, district_name: str):
        """Return the last_artemis_success_at timestamp or None."""
        sql = "SELECT last_artemis_success_at FROM districts WHERE name = %s;"
        with self._cursor() as cur:
            cur.execute(sql, (district_name,))
            row = cur.fetchone()
        return row[0] if row else None

    def update_district_url(self, name: str, new_url: str) -> None:
        """Update a district's URL (e.g. after detecting a redirect)."""
        sql = "UPDATE districts SET url = %s WHERE name = %s;"
        with self._cursor() as cur:
            cur.execute(sql, (new_url, name))
        self._city_state_cache.clear()

    # ------------------------------------------------------------------
    # Scheduler heartbeat — see scheduler_heartbeat table.
    # ------------------------------------------------------------------
    def scheduler_heartbeat_update(self, role: str) -> None:
        """Upsert NOW() into scheduler_heartbeat for the given role."""
        sql = """
            INSERT INTO scheduler_heartbeat (role, last_seen)
            VALUES (%s, NOW())
            ON CONFLICT (role) DO UPDATE SET last_seen = NOW();
        """
        with self._cursor() as cur:
            cur.execute(sql, (role,))

    def scheduler_heartbeat_get(self, role: str):
        """Return the last_seen timestamp for the given role, or None."""
        sql = "SELECT last_seen FROM scheduler_heartbeat WHERE role = %s;"
        with self._cursor() as cur:
            cur.execute(sql, (role,))
            row = cur.fetchone()
        return row[0] if row else None

    def set_district_active(self, name: str, active: bool) -> None:
        """Set a district's active status."""
        sql = "UPDATE districts SET active = %s WHERE name = %s;"
        with self._cursor() as cur:
            cur.execute(sql, (active, name))
        self._city_state_cache.clear()

    def set_district_needs_repair(self, name: str, needs_repair: bool) -> None:
        """Mark a district as needing repair (circuit breaker).

        Clearing the flag also clears any stored diagnosis.
        """
        if needs_repair:
            sql = "UPDATE districts SET needs_repair = %s WHERE name = %s;"
            params = (needs_repair, name)
        else:
            sql = "UPDATE districts SET needs_repair = %s, diagnosis = '', diagnosed_at = NULL WHERE name = %s;"
            params = (needs_repair, name)
        with self._cursor() as cur:
            cur.execute(sql, params)

    def set_district_diagnosis(self, name: str, diagnosis: str) -> None:
        """Store an AI diagnosis for a circuit-broken district."""
        sql = "UPDATE districts SET diagnosis = %s, diagnosed_at = NOW() WHERE name = %s;"
        with self._cursor() as cur:
            cur.execute(sql, (diagnosis, name))

    def get_districts_needing_repair(self) -> List[str]:
        """Return names of districts marked as needing repair."""
        sql = "SELECT name FROM districts WHERE needs_repair = TRUE ORDER BY name;"
        with self._cursor() as cur:
            cur.execute(sql)
            return [r[0] for r in cur.fetchall()]

    # ------------------------------------------------------------------
    # Peak-baseline drift tracker (Layer 3 — soft signal)
    #
    # For scrapers without a truth source (no API metadata, no rendered
    # count), we keep a per-district rolling 90-day peak. If a current
    # scrape comes in well below that peak, we Slack a soft alert. The
    # peak decays after 90 days so districts can rotate seasonally.
    # ------------------------------------------------------------------
    PEAK_DECAY_DAYS = 90
    PEAK_MIN_FOR_ALERT = 20
    PEAK_DRIFT_THRESHOLD = 0.75  # current < 75% of peak → drift

    def update_peak_if_higher(self, district_name: str, current_count: int) -> Dict[str, Any]:
        """Bump the rolling peak when a scrape genuinely sees more jobs.

        - If ``current_count`` exceeds the stored peak: set peak to current
          and stamp ``peak_jobs_at = NOW()``.
        - Else if ``peak_jobs_at`` is older than ``PEAK_DECAY_DAYS``: reset
          the peak to current (decay window — districts rotate seasonally).
        - Else: no-op.

        Returns ``{"updated": bool, "new_peak": int}``.
        """
        select_sql = (
            "SELECT peak_jobs_count, peak_jobs_at FROM districts WHERE name = %s;"
        )
        update_sql = (
            "UPDATE districts SET peak_jobs_count = %s, peak_jobs_at = NOW() "
            "WHERE name = %s;"
        )
        with self._cursor() as cur:
            cur.execute(select_sql, (district_name,))
            row = cur.fetchone()
            if row is None:
                return {"updated": False, "new_peak": 0}
            peak_count = int(row[0] or 0)
            peak_at = row[1]

            if current_count > peak_count:
                cur.execute(update_sql, (current_count, district_name))
                return {"updated": True, "new_peak": current_count}

            if peak_at is not None:
                # Compare in UTC; tolerate naive timestamps from the DB.
                now = datetime.now(timezone.utc)
                peak_at_utc = peak_at if peak_at.tzinfo else peak_at.replace(tzinfo=timezone.utc)
                age_days = (now - peak_at_utc).days
                if age_days > self.PEAK_DECAY_DAYS:
                    cur.execute(update_sql, (current_count, district_name))
                    return {"updated": True, "new_peak": current_count}

            return {"updated": False, "new_peak": peak_count}

    def check_peak_drift(self, district_name: str, current_count: int) -> Optional[Dict[str, Any]]:
        """Return drift info if current is well below the 90-day peak.

        Returns ``None`` if the peak isn't large enough to be a useful
        baseline (< ``PEAK_MIN_FOR_ALERT``), if we've never recorded a
        peak, or if the current count is within ``PEAK_DRIFT_THRESHOLD``
        of the peak.
        """
        sql = (
            "SELECT peak_jobs_count, peak_jobs_at FROM districts WHERE name = %s;"
        )
        with self._cursor() as cur:
            cur.execute(sql, (district_name,))
            row = cur.fetchone()
        if row is None:
            return None
        peak_count = int(row[0] or 0)
        peak_at = row[1]
        if peak_count < self.PEAK_MIN_FOR_ALERT or peak_at is None:
            return None
        if current_count >= peak_count * self.PEAK_DRIFT_THRESHOLD:
            return None
        return {
            "district": district_name,
            "peak": peak_count,
            "current": current_count,
            "peak_at": peak_at.isoformat(),
        }

    def should_alert_peak_drift(self, district_name: str, cooldown_hours: int = 24) -> bool:
        """True iff we haven't Slacked a drift alert for this district within
        ``cooldown_hours``. Caller is responsible for stamping after sending.
        """
        sql = "SELECT peak_drift_alerted_at FROM districts WHERE name = %s;"
        with self._cursor() as cur:
            cur.execute(sql, (district_name,))
            row = cur.fetchone()
        if row is None:
            return False
        alerted_at = row[0]
        if alerted_at is None:
            return True
        now = datetime.now(timezone.utc)
        alerted_utc = alerted_at if alerted_at.tzinfo else alerted_at.replace(tzinfo=timezone.utc)
        return (now - alerted_utc).total_seconds() >= cooldown_hours * 3600

    def stamp_peak_drift_alerted(self, district_name: str) -> None:
        """Mark that a drift alert was just sent — feeds the dedupe cooldown."""
        sql = "UPDATE districts SET peak_drift_alerted_at = NOW() WHERE name = %s;"
        with self._cursor() as cur:
            cur.execute(sql, (district_name,))

    def get_zombie_repair_districts(self, stuck_days: int = 30) -> List[Dict[str, Any]]:
        """Return districts stuck in needs_repair for more than *stuck_days*.

        Uses diagnosed_at as the flagging timestamp. A district 'zombie' means
        self-healing retry never succeeded and no one cleared it manually —
        these won't fix themselves and need attention.
        """
        sql = r"""
            SELECT name, diagnosed_at, diagnosis
              FROM districts
             WHERE needs_repair = TRUE
               AND diagnosed_at IS NOT NULL
               AND diagnosed_at < NOW() - make_interval(days => %s)
          ORDER BY diagnosed_at ASC;
        """
        with self._cursor() as cur:
            cur.execute(sql, (stuck_days,))
            return [
                {
                    "name": r[0],
                    "diagnosed_at": r[1].isoformat() if r[1] else None,
                    "diagnosis": r[2] or "",
                }
                for r in cur.fetchall()
            ]

    def get_repair_districts_eligible_for_retry(self, cooldown_hours: int = 24) -> List[str]:
        """Return circuit-broken districts whose last scrape attempt was
        more than *cooldown_hours* ago (eligible for auto-retry).
        """
        sql = r"""
            SELECT d.name
            FROM districts d
            LEFT JOIN LATERAL (
                SELECT MAX(run_time) AS last_attempt
                FROM scrape_runs sr
                WHERE sr.district = d.name
            ) lr ON TRUE
            WHERE d.needs_repair = TRUE
              AND (lr.last_attempt IS NULL
                   OR lr.last_attempt < NOW() - make_interval(hours => %s))
            ORDER BY lr.last_attempt ASC NULLS FIRST;
        """
        with self._cursor() as cur:
            cur.execute(sql, (cooldown_hours,))
            return [r[0] for r in cur.fetchall()]

    # ------------------------------------------------------------------
    # Subscribers
    # ------------------------------------------------------------------

    def add_subscriber(
        self,
        email: str,
        districts: Optional[List[str]] = None,
        categories: Optional[List[str]] = None,
        keywords: Optional[List[str]] = None,
        exclusions: Optional[List[str]] = None,
        positions: Optional[List[str]] = None,
        frequency: str = "daily",
    ) -> Dict[str, Any]:
        """Create a new subscriber and return the row as a dict.

        If the email already exists, return the existing record unchanged.
        """
        token = str(uuid.uuid4())
        sql = """
            INSERT INTO subscribers
                (email, districts, categories, keywords, exclusions, positions, frequency, unsubscribe_token)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (email) DO UPDATE SET
                districts = EXCLUDED.districts,
                categories = EXCLUDED.categories,
                keywords = EXCLUDED.keywords,
                exclusions = EXCLUDED.exclusions,
                positions = EXCLUDED.positions,
                frequency = EXCLUDED.frequency,
                active = TRUE
            RETURNING *;
        """
        with self._cursor() as cur:
            cur.execute(sql, (
                email,
                psycopg2.extras.Json(districts or []),
                psycopg2.extras.Json(categories or []),
                psycopg2.extras.Json(keywords or []),
                psycopg2.extras.Json(exclusions or []),
                psycopg2.extras.Json(positions or []),
                frequency,
                token,
            ))
            row = cur.fetchone()
            columns = [desc[0] for desc in cur.description]
            return dict(zip(columns, row))

    def get_subscriber_by_email(self, email: str) -> Optional[Dict[str, Any]]:
        """Look up a subscriber by email. Returns ``None`` if not found."""
        sql = "SELECT * FROM subscribers WHERE email = %s;"
        with self._cursor() as cur:
            cur.execute(sql, (email,))
            row = cur.fetchone()
            if not row:
                return None
            columns = [desc[0] for desc in cur.description]
            return dict(zip(columns, row))

    def deactivate_subscriber(self, email: str, token: str) -> bool:
        """Deactivate a subscriber only if the email and unsubscribe token
        match. Returns ``True`` on success."""
        sql = """
            UPDATE subscribers
               SET active = FALSE
             WHERE email = %s AND unsubscribe_token = %s AND active = TRUE;
        """
        with self._cursor() as cur:
            cur.execute(sql, (email, token))
            return cur.rowcount > 0

    def admin_deactivate_subscriber(self, email: str) -> bool:
        """Admin-only: deactivate a subscriber by email (no token needed)."""
        sql = "UPDATE subscribers SET active = FALSE WHERE email = %s AND active = TRUE;"
        with self._cursor() as cur:
            cur.execute(sql, (email,))
            return cur.rowcount > 0

    def count_subscribers(self) -> int:
        """Return the number of active subscribers."""
        with self._cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM subscribers WHERE active = TRUE;")
            row = cur.fetchone()
            return row[0] if row else 0

    def get_active_subscribers(self) -> List[Dict[str, Any]]:
        """Return all active subscribers."""
        sql = "SELECT * FROM subscribers WHERE active = TRUE ORDER BY created_at;"
        with self._cursor() as cur:
            cur.execute(sql)
            return self._fetchall_dicts(cur)

    def get_all_subscribers(self) -> List[Dict[str, Any]]:
        """Return all active subscribers for backup/audit purposes."""
        sql = "SELECT email, districts, positions, frequency, created_at FROM subscribers WHERE active = TRUE ORDER BY created_at;"
        with self._cursor() as cur:
            cur.execute(sql)
            return self._fetchall_dicts(cur)

    # ------------------------------------------------------------------
    # Email send runs (dead-man's switch telemetry)
    # ------------------------------------------------------------------

    def record_email_send_run(
        self,
        job_name: str,
        run_started_at: datetime,
        run_finished_at: datetime,
        subscribers_total: int,
        emails_sent: int,
        emails_failed: int,
        error_message: str = "",
    ) -> None:
        """Insert one row per email cron invocation.

        Read by scripts/deadmans_switch.py to detect when the cron silently stops.
        """
        duration_ms = max(0, int((run_finished_at - run_started_at).total_seconds() * 1000))
        sql = """
            INSERT INTO email_send_runs
                (job_name, run_started_at, run_finished_at, duration_ms,
                 subscribers_total, emails_sent, emails_failed, error_message)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s);
        """
        with self._cursor() as cur:
            cur.execute(sql, (
                job_name, run_started_at, run_finished_at, duration_ms,
                subscribers_total, emails_sent, emails_failed, error_message or "",
            ))

    def get_last_email_send_run(self, job_name: str) -> Optional[Dict[str, Any]]:
        """Return the most-recent run row for a given job_name, or None."""
        sql = """
            SELECT job_name, run_started_at, run_finished_at, duration_ms,
                   subscribers_total, emails_sent, emails_failed, error_message
            FROM email_send_runs
            WHERE job_name = %s
            ORDER BY run_finished_at DESC
            LIMIT 1;
        """
        with self._cursor() as cur:
            cur.execute(sql, (job_name,))
            rows = self._fetchall_dicts(cur)
        return rows[0] if rows else None

    # ------------------------------------------------------------------
    # District requests
    # ------------------------------------------------------------------

    def add_district_request(
        self,
        url: str,
        name: str = "",
        detected_platform: str = "",
    ) -> Dict[str, Any]:
        """Record a user-submitted district request and return the new row."""
        sql = """
            INSERT INTO district_requests (url, name, detected_platform)
            VALUES (%s, %s, %s)
            RETURNING *;
        """
        with self._cursor() as cur:
            cur.execute(sql, (url, name, detected_platform))
            columns = [desc[0] for desc in cur.description]
            return dict(zip(columns, cur.fetchone()))

    # ------------------------------------------------------------------
    # Analytics / Page Views
    # ------------------------------------------------------------------

    def log_pageview(self, path: str, ip_hash: str, user_agent: str = "", visitor_id: str = "") -> None:
        """Log a page view."""
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO pageviews (path, ip_hash, user_agent, visitor_id) VALUES (%s, %s, %s, %s)",
                (path, ip_hash, user_agent[:500], visitor_id or None)
            )

    def log_time_on_page(self, path: str, ip_hash: str, seconds: int) -> None:
        """Update the most recent unrecorded pageview for this visitor with time spent."""
        with self._cursor() as cur:
            cur.execute(
                """UPDATE pageviews SET time_on_page_seconds = %s
                   WHERE id = (
                       SELECT id FROM pageviews
                       WHERE ip_hash = %s AND path = %s AND time_on_page_seconds IS NULL
                       ORDER BY visited_at DESC
                       LIMIT 1
                   )""",
                (seconds, ip_hash, path),
            )

    def get_pageview_stats(self, days: int = 30, exclude_ip_hash: str = None) -> Dict[str, Any]:
        """Get page view statistics for the last N days.

        Pass days=0 for all-time stats.
        Pass exclude_ip_hash to filter out a specific visitor (e.g. the admin themselves).
        """
        exclude_clause = "AND ip_hash != %s" if exclude_ip_hash else ""
        date_clause = "visited_at >= NOW() - INTERVAL '%s days'" if days > 0 else "TRUE"

        def params():
            """Build query params: (days,) when filtered, () for all-time, plus exclude_ip_hash if set."""
            base = (days,) if days > 0 else ()
            return (*base, exclude_ip_hash) if exclude_ip_hash else base

        with self._cursor() as cur:
            cur.execute(
                f"SELECT COUNT(*) FROM pageviews WHERE {date_clause} {exclude_clause}",
                params(),
            )
            total_views = cur.fetchone()[0]

            cur.execute(
                f"SELECT COUNT(DISTINCT ip_hash) FROM pageviews WHERE {date_clause} {exclude_clause}",
                params(),
            )
            unique_visitors = cur.fetchone()[0]

            cur.execute(
                f"""SELECT ROUND(AVG(time_on_page_seconds) FILTER (WHERE time_on_page_seconds IS NOT NULL))::INTEGER
                    FROM pageviews
                    WHERE {date_clause} {exclude_clause}""",
                params(),
            )
            avg_time = cur.fetchone()[0]

            cur.execute(
                f"""SELECT DATE(visited_at) as date,
                           COUNT(*) as views,
                           COUNT(DISTINCT ip_hash) as unique_visitors,
                           ROUND(AVG(time_on_page_seconds) FILTER (WHERE time_on_page_seconds IS NOT NULL))::INTEGER as avg_time
                    FROM pageviews
                    WHERE {date_clause} {exclude_clause}
                    GROUP BY DATE(visited_at)
                    ORDER BY date DESC""",
                params(),
            )
            daily_stats = []
            for row in cur.fetchall():
                daily_stats.append({
                    'date': row[0].isoformat() if row[0] else None,
                    'views': row[1],
                    'unique_visitors': row[2],
                    'avg_time_on_page_seconds': row[3],
                })

            cur.execute(
                f"""SELECT path,
                           COUNT(*) as views,
                           COUNT(DISTINCT ip_hash) as unique_visitors,
                           ROUND(AVG(time_on_page_seconds) FILTER (WHERE time_on_page_seconds IS NOT NULL))::INTEGER as avg_time
                    FROM pageviews
                    WHERE {date_clause} {exclude_clause}
                    GROUP BY path
                    ORDER BY views DESC""",
                params(),
            )
            page_stats = [
                {
                    'path': row[0],
                    'views': row[1],
                    'unique_visitors': row[2],
                    'avg_time_on_page_seconds': row[3],
                }
                for row in cur.fetchall()
            ]

            # Return visitor stats (cookie-based visitor_id)
            cur.execute(
                f"""SELECT COUNT(DISTINCT visitor_id) FROM pageviews
                    WHERE {date_clause}
                    AND visitor_id IS NOT NULL {exclude_clause}""",
                params(),
            )
            unique_cookie_visitors = cur.fetchone()[0]

            cur.execute(
                f"""SELECT COUNT(*) FROM (
                        SELECT visitor_id FROM pageviews
                        WHERE {date_clause}
                        AND visitor_id IS NOT NULL {exclude_clause}
                        GROUP BY visitor_id
                        HAVING COUNT(DISTINCT DATE(visited_at)) > 1
                    ) t""",
                params(),
            )
            return_visitors = cur.fetchone()[0]

            # Frequency breakdown: how many visitors came N distinct days
            cur.execute(
                f"""SELECT visit_days, COUNT(*) AS visitors FROM (
                        SELECT visitor_id, COUNT(DISTINCT DATE(visited_at)) AS visit_days
                        FROM pageviews
                        WHERE {date_clause}
                        AND visitor_id IS NOT NULL {exclude_clause}
                        GROUP BY visitor_id
                    ) t
                    GROUP BY visit_days
                    ORDER BY visit_days""",
                params(),
            )
            visit_frequency = [
                {"days": row[0], "visitors": row[1]}
                for row in cur.fetchall()
            ]

            return {
                'total_pageviews': total_views,
                'unique_visitors': unique_visitors,
                'unique_cookie_visitors': unique_cookie_visitors,
                'return_visitors': return_visitors,
                'visit_frequency': visit_frequency,
                'avg_time_on_page_seconds': avg_time,
                'daily_stats': daily_stats,
                'page_stats': page_stats,
            }

    # ------------------------------------------------------------------
    # Pre-built analytics queries (power the /api/analytics/* endpoints)
    # ------------------------------------------------------------------

    @staticmethod
    def _date_where(
        days: int,
        start_date: Optional[str],
        end_date: Optional[str],
        col: str = "first_seen",
    ) -> tuple:
        """Return (WHERE clause fragment, params tuple) for a date window.

        Prefer explicit start_date/end_date (school-year queries) over rolling days.
        end_date is treated as exclusive (< end_date) so "2025-06-30" includes Jun 29.
        """
        if start_date and end_date:
            return f"{col} >= %s AND {col} < %s", (start_date, end_date)
        return f"{col} >= NOW() - (%s || ' days')::INTERVAL", (str(days),)

    def get_jobs_by_district(
        self,
        days: int = 90,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Return posting counts per district. Accepts rolling days or explicit date range."""
        where, params = self._date_where(days, start_date, end_date)
        sql = f"""
            SELECT district, COUNT(*) AS job_count
            FROM jobs
            WHERE {where}
            GROUP BY district
            ORDER BY job_count DESC;
        """
        with self._cursor() as cur:
            cur.execute(sql, params)
            return [{"district": r[0], "job_count": r[1]} for r in cur.fetchall()]

    def get_posting_trends(
        self,
        days: int = 90,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        district: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Return daily new-job counts. Accepts rolling days or explicit date range."""
        where, params = self._date_where(days, start_date, end_date)
        if district:
            where += " AND LOWER(district) = LOWER(%s)"
            params = params + (district,)
        sql = f"""
            SELECT DATE(first_seen) AS date, COUNT(*) AS new_jobs
            FROM jobs
            WHERE {where}
            GROUP BY DATE(first_seen)
            ORDER BY date ASC;
        """
        with self._cursor() as cur:
            cur.execute(sql, params)
            return [
                {"date": r[0].isoformat() if r[0] else None, "new_jobs": r[1]}
                for r in cur.fetchall()
            ]

    def get_top_job_titles(
        self,
        days: int = 90,
        limit: int = 20,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Return the most-posted job titles. Accepts rolling days or explicit date range."""
        where, params = self._date_where(days, start_date, end_date)
        sql = f"""
            SELECT title, COUNT(*) AS count
            FROM jobs
            WHERE {where}
            GROUP BY title
            ORDER BY count DESC
            LIMIT %s;
        """
        with self._cursor() as cur:
            cur.execute(sql, params + (limit,))
            return [{"title": r[0], "count": r[1]} for r in cur.fetchall()]

    def get_top_categories(
        self,
        days: int = 90,
        limit: int = 10,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Return job counts by category. Accepts rolling days or explicit date range."""
        where, params = self._date_where(days, start_date, end_date)
        sql = f"""
            SELECT COALESCE(NULLIF(category, ''), 'Uncategorized') AS category, COUNT(*) AS count
            FROM jobs
            WHERE {where}
            GROUP BY category
            ORDER BY count DESC
            LIMIT %s;
        """
        with self._cursor() as cur:
            cur.execute(sql, params + (limit,))
            return [{"category": r[0], "count": r[1]} for r in cur.fetchall()]

    def fuzzy_match_district(self, term: str) -> List[str]:
        """Return district names that contain term (case-insensitive), up to 5.

        Searches the districts registry first, then jobs table as fallback,
        so both scrape-registry names and salary-only names are covered.
        """
        pattern = f"%{term.strip()}%"
        sql = """
            SELECT DISTINCT name FROM (
                SELECT name FROM districts WHERE LOWER(name) ILIKE LOWER(%s)
                UNION
                SELECT DISTINCT district AS name FROM jobs
                WHERE LOWER(district) ILIKE LOWER(%s)
            ) combined
            ORDER BY name
            LIMIT 5;
        """
        with self._cursor() as cur:
            cur.execute(sql, (pattern, pattern))
            return [row[0] for row in cur.fetchall()]

    def get_district_posting_history(
        self, district_name: str, months: int = 12
    ) -> List[Dict[str, Any]]:
        """Return monthly posting counts for a single district (all-time history)."""
        sql = """
            SELECT
                DATE_TRUNC('month', first_seen)::date AS month,
                COUNT(*) AS jobs_posted,
                SUM(CASE WHEN is_active THEN 1 ELSE 0 END) AS currently_active
            FROM jobs
            WHERE LOWER(district) = LOWER(%s)
              AND first_seen >= NOW() - (%s || ' months')::INTERVAL
            GROUP BY DATE_TRUNC('month', first_seen)
            ORDER BY month DESC;
        """
        with self._cursor() as cur:
            cur.execute(sql, (district_name, str(months)))
            return [
                {
                    "month": r[0].isoformat() if r[0] else None,
                    "jobs_posted": r[1],
                    "currently_active": r[2],
                }
                for r in cur.fetchall()
            ]

    def get_subscriber_growth(self, days: int = 90) -> List[Dict[str, Any]]:
        """Return daily subscriber signups for the last N days."""
        sql = """
            SELECT DATE(created_at) AS date, COUNT(*) AS new_subscribers
            FROM subscribers
            WHERE created_at >= NOW() - (%s || ' days')::INTERVAL
            GROUP BY DATE(created_at)
            ORDER BY date DESC;
        """
        with self._cursor() as cur:
            cur.execute(sql, (str(days),))
            return [
                {
                    "date": r[0].isoformat() if r[0] else None,
                    "new_subscribers": r[1],
                }
                for r in cur.fetchall()
            ]

    # Lane fallback chains — matches salary.py lane_fallbacks.
    # Used by comparison queries so districts with non-standard lane names
    # (e.g. MA+45 instead of MA+30) still appear in results.
    _LANE_FALLBACKS = {
        "PhD": ["EdD", "MA+90", "MA+60", "MA+45", "MA+30", "MA+15", "MA", "MA+0"],
        "EdD": ["PhD", "MA+90", "MA+60", "MA+45", "MA+30", "MA+15", "MA", "MA+0"],
        "MA+90": ["MA+60", "MA+45", "MA+30", "MA+15", "MA", "MA+0"],
        "MA+60": ["MA+45", "MA+30", "MA+15", "MA", "MA+0"],
        "MA+45": ["MA+30", "MA+15", "MA", "MA+0"],
        "MA+30": ["MA+15", "MA", "MA+0"],
        "MA+15": ["MA", "MA+0"],
        "MA": ["MA+0"],
        "BA+90": ["BA+60", "BA+45", "BA+30", "BA+15", "BA", "BA+0"],
        "BA+60": ["BA+45", "BA+30", "BA+15", "BA", "BA+0"],
        "BA+45": ["BA+30", "BA+15", "BA", "BA+0"],
        "BA+30": ["BA+15", "BA", "BA+0"],
        "BA+15": ["BA", "BA+0"],
        "BA": ["BA+0"],
    }

    def get_salary_comparison(
        self, lane: str = "BA", experience: int = 0, school_year: str = None
    ) -> List[Dict[str, Any]]:
        """Return salary amounts across all districts for a given lane + experience step.

        Applies lane fallback so districts that store data under a different
        lane name (e.g. MA+45 instead of MA+30) still appear in results.
        """
        lanes_to_try = [lane] + self._LANE_FALLBACKS.get(lane, [])
        placeholders = ",".join(["%s"] * len(lanes_to_try))
        lane_params = tuple(l.lower() for l in lanes_to_try)

        if school_year:
            sql = f"""
                SELECT DISTINCT ON (district_name)
                    district_name, salary_amount, school_year
                FROM salary_schedules
                WHERE LOWER(education_lane) IN ({placeholders})
                  AND experience_years = %s
                  AND school_year = %s
                ORDER BY district_name,
                         array_position(ARRAY[{placeholders}]::text[], LOWER(education_lane)),
                         salary_amount DESC;
            """
            params = lane_params + (experience, school_year) + lane_params
        else:
            sql = f"""
                SELECT DISTINCT ON (district_name)
                    district_name, salary_amount, school_year
                FROM salary_schedules
                WHERE LOWER(education_lane) IN ({placeholders})
                  AND experience_years = %s
                ORDER BY district_name,
                         array_position(ARRAY[{placeholders}]::text[], LOWER(education_lane)),
                         salary_amount DESC;
            """
            params = lane_params + (experience,) + lane_params
        with self._cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
        # Re-sort by salary descending (DISTINCT ON requires district_name ordering)
        rows.sort(key=lambda r: r[1] or 0, reverse=True)
        return [
            {
                "district": r[0],
                "salary": r[1],
                "school_year": r[2],
            }
            for r in rows
        ]

    def get_salary_yoy(
        self, lane: str = "BA", experience: int = 0
    ) -> List[Dict[str, Any]]:
        """Compare 2024-2025 vs 2025-2026 salaries per district for a lane + step.

        Uses lane fallback so districts with non-standard lane names appear.
        """
        lanes_to_try = [lane] + self._LANE_FALLBACKS.get(lane, [])
        placeholders = ",".join(["%s"] * len(lanes_to_try))
        lane_params = tuple(l.lower() for l in lanes_to_try)

        sql = f"""
            SELECT
                COALESCE(s1.district_name, s2.district_name) AS district,
                s1.salary_amount AS salary_2024_2025,
                s2.salary_amount AS salary_2025_2026,
                CASE
                    WHEN s1.salary_amount IS NOT NULL AND s2.salary_amount IS NOT NULL
                    THEN ROUND(((s2.salary_amount - s1.salary_amount)::numeric
                         / NULLIF(s1.salary_amount, 0)) * 100, 1)
                    ELSE NULL
                END AS pct_change
            FROM
                (SELECT DISTINCT ON (district_name)
                     district_name, salary_amount
                 FROM salary_schedules
                 WHERE LOWER(education_lane) IN ({placeholders})
                   AND experience_years = %s
                   AND school_year = '2024-2025'
                 ORDER BY district_name,
                          array_position(ARRAY[{placeholders}]::text[], LOWER(education_lane))
                ) s1
            FULL OUTER JOIN
                (SELECT DISTINCT ON (district_name)
                     district_name, salary_amount
                 FROM salary_schedules
                 WHERE LOWER(education_lane) IN ({placeholders})
                   AND experience_years = %s
                   AND school_year = '2025-2026'
                 ORDER BY district_name,
                          array_position(ARRAY[{placeholders}]::text[], LOWER(education_lane))
                ) s2
            ON s1.district_name = s2.district_name
            ORDER BY COALESCE(s2.salary_amount, s1.salary_amount) DESC NULLS LAST;
        """
        params = lane_params + (experience,) + lane_params + lane_params + (experience,) + lane_params
        with self._cursor() as cur:
            cur.execute(sql, params)
            return [
                {
                    "district": r[0],
                    "2024-2025": r[1],
                    "2025-2026": r[2],
                    "change_%": float(r[3]) if r[3] is not None else None,
                }
                for r in cur.fetchall()
            ]

    def get_salary_lane_compare(
        self, experience: int = 0, school_year: str = "2025-2026"
    ) -> List[Dict[str, Any]]:
        """Compare BA / MA / MA+30 / PhD salaries per district at a given experience step.

        Each column applies a fallback chain matching the lane_fallbacks in
        salary.py so districts that store data under non-standard lane names
        (e.g. MA+45 instead of MA+30, or EdD instead of PhD) still show values.
        """
        sql = r"""
            SELECT
                district_name,
                COALESCE(
                    MAX(CASE WHEN LOWER(education_lane) = 'ba' THEN salary_amount END),
                    MAX(CASE WHEN LOWER(education_lane) = 'ba+0' THEN salary_amount END)
                ) AS "BA",
                COALESCE(
                    MAX(CASE WHEN LOWER(education_lane) = 'ma' THEN salary_amount END),
                    MAX(CASE WHEN LOWER(education_lane) = 'ma+0' THEN salary_amount END),
                    MAX(CASE WHEN LOWER(education_lane) = 'ma+15' THEN salary_amount END),
                    MAX(CASE WHEN LOWER(education_lane) = 'ba+90' THEN salary_amount END)
                ) AS "MA",
                COALESCE(
                    MAX(CASE WHEN LOWER(education_lane) IN ('ma+30','ma +30','ma + 30') THEN salary_amount END),
                    MAX(CASE WHEN LOWER(education_lane) = 'ma+45' THEN salary_amount END),
                    MAX(CASE WHEN LOWER(education_lane) = 'ma+15' THEN salary_amount END),
                    MAX(CASE WHEN LOWER(education_lane) = 'ma' THEN salary_amount END)
                ) AS "MA+30",
                COALESCE(
                    MAX(CASE WHEN LOWER(education_lane) IN ('phd','edd','doctorate') THEN salary_amount END),
                    MAX(CASE WHEN LOWER(education_lane) = 'ma+90' THEN salary_amount END),
                    MAX(CASE WHEN LOWER(education_lane) = 'ma+60' THEN salary_amount END),
                    MAX(CASE WHEN LOWER(education_lane) = 'ma+45' THEN salary_amount END),
                    MAX(CASE WHEN LOWER(education_lane) IN ('ma+30','ma +30','ma + 30') THEN salary_amount END)
                ) AS "PhD"
            FROM salary_schedules
            WHERE experience_years = %s
              AND school_year = %s
            GROUP BY district_name
            HAVING MAX(CASE WHEN LOWER(education_lane) = 'ba' THEN salary_amount END) IS NOT NULL
                OR MAX(CASE WHEN LOWER(education_lane) = 'ma' THEN salary_amount END) IS NOT NULL
            ORDER BY COALESCE(
                MAX(CASE WHEN LOWER(education_lane) = 'ba' THEN salary_amount END),
                MAX(CASE WHEN LOWER(education_lane) = 'ma' THEN salary_amount END)
            ) DESC NULLS LAST;
        """
        with self._cursor() as cur:
            cur.execute(sql, (experience, school_year))
            return [
                {
                    "district": r[0],
                    "BA":     r[1],
                    "MA":     r[2],
                    "MA+30":  r[3],
                    "PhD":    r[4],
                }
                for r in cur.fetchall()
            ]

    def get_salary_progression(
        self, district: str, lane: str = "MA", school_year: str = "2025-2026"
    ) -> List[Dict[str, Any]]:
        """Return salary at every experience step for a district/lane/year.

        Applies lane fallback so districts with non-standard lane names still work.
        """
        lanes_to_try = [lane] + self._LANE_FALLBACKS.get(lane, [])
        placeholders = ",".join(["%s"] * len(lanes_to_try))
        lane_params = tuple(l.lower() for l in lanes_to_try)

        sql = f"""
            SELECT DISTINCT ON (experience_years)
                experience_years, salary_amount, education_lane
            FROM salary_schedules
            WHERE district_name = %s
              AND LOWER(education_lane) IN ({placeholders})
              AND school_year = %s
            ORDER BY experience_years,
                     array_position(ARRAY[{placeholders}]::text[], LOWER(education_lane))
        """
        params = (district,) + lane_params + (school_year,) + lane_params
        with self._cursor() as cur:
            cur.execute(sql, params)
            return [
                {"year": r[0], "salary": r[1], "lane": r[2]}
                for r in cur.fetchall()
            ]

    def get_salary_anomalies(
        self, school_year_old: str = "2024-2025", school_year_new: str = "2025-2026"
    ) -> List[Dict[str, Any]]:
        """Detect salary anomalies between two school years.

        Flags: frozen salaries, large jumps, truncated schedules, new/removed stipends.
        """
        alerts = []

        # 1) YoY changes for BA entry (step 0) — find outliers
        yoy = self.get_salary_yoy(lane="BA", experience=0)
        changes = [r["change_%"] for r in yoy if r["change_%"] is not None]
        if changes:
            import statistics
            mean_change = statistics.mean(changes)
            std_change = statistics.pstdev(changes) if len(changes) > 1 else 0

            for r in yoy:
                pct = r["change_%"]
                if pct is None:
                    continue
                if pct == 0 and r.get("2024-2025"):
                    alerts.append({
                        "severity": "red",
                        "district": r["district"],
                        "message": f"BA salary frozen at ${r['2025-2026']:,.0f} — no change from prior year.",
                        "detail": "Frozen schedule",
                    })
                elif std_change > 0 and abs(pct - mean_change) > 2 * std_change:
                    direction = "above" if pct > mean_change else "below"
                    alerts.append({
                        "severity": "yellow",
                        "district": r["district"],
                        "message": f"{pct:+.1f}% BA change is >2 std dev {direction} mean ({mean_change:.1f}%).",
                        "detail": "Outlier change",
                    })

        # 2) Truncated schedules — districts with max step < 20
        sql = """
            SELECT district_name, MAX(experience_years) AS max_step
            FROM salary_schedules
            WHERE school_year = %s
            GROUP BY district_name
            HAVING MAX(experience_years) < 20
            ORDER BY MAX(experience_years)
        """
        with self._cursor() as cur:
            cur.execute(sql, (school_year_new,))
            for r in cur.fetchall():
                alerts.append({
                    "severity": "green",
                    "district": r[0],
                    "message": f"Schedule maxes out at step {r[1]} — teachers reach top pay faster.",
                    "detail": "Truncated schedule",
                })

        # 3) New or removed stipends
        sql_rules = """
            SELECT r1.district_name,
                   r1.stipends AS old_stipends,
                   r2.stipends AS new_stipends
            FROM salary_rules r1
            FULL OUTER JOIN salary_rules r2
              ON r1.district_name = r2.district_name
            WHERE r1.school_year = %s AND r2.school_year = %s
              AND r1.stipends IS DISTINCT FROM r2.stipends
        """
        try:
            with self._cursor() as cur:
                cur.execute(sql_rules, (school_year_old, school_year_new))
                for r in cur.fetchall():
                    import json as _json
                    old = set((s.get("name", "") for s in (_json.loads(r[1]) if r[1] else [])))
                    new = set((s.get("name", "") for s in (_json.loads(r[2]) if r[2] else [])))
                    added = new - old
                    removed = old - new
                    if added:
                        alerts.append({
                            "severity": "green",
                            "district": r[0],
                            "message": f"New stipend(s) for {school_year_new}: {', '.join(added)}.",
                            "detail": "New stipend detected",
                        })
                    if removed:
                        alerts.append({
                            "severity": "red",
                            "district": r[0],
                            "message": f"Removed stipend(s): {', '.join(removed)}.",
                            "detail": "Stipend removed",
                        })
        except Exception:
            pass  # stipends column may not exist in all environments

        return alerts

    def get_posting_duration_stats(self, district: Optional[str] = None) -> Dict[str, Any]:
        """Average posting duration (days visible) by category and by district.

        Only includes closed jobs (is_active = FALSE) with a valid last_active.
        """
        dist_filter = ""
        dist_params: tuple = ()
        if district:
            dist_filter = " AND LOWER(district) = LOWER(%s)"
            dist_params = (district,)
        by_category_sql = f"""
            SELECT category,
                   COUNT(*) AS count,
                   ROUND(AVG(EXTRACT(EPOCH FROM (last_active - first_seen)) / 86400)::numeric, 1) AS avg_days,
                   ROUND(PERCENTILE_CONT(0.5) WITHIN GROUP (
                       ORDER BY EXTRACT(EPOCH FROM (last_active - first_seen)) / 86400
                   )::numeric, 1) AS median_days
            FROM jobs
            WHERE NOT is_active
              AND last_active IS NOT NULL
              AND last_active > first_seen
              AND category != ''
              {dist_filter}
            GROUP BY category
            HAVING COUNT(*) >= {'1' if district else '5'}
            ORDER BY avg_days DESC;
        """
        by_district_sql = """
            SELECT district,
                   COUNT(*) AS count,
                   ROUND(AVG(EXTRACT(EPOCH FROM (last_active - first_seen)) / 86400)::numeric, 1) AS avg_days,
                   ROUND(PERCENTILE_CONT(0.5) WITHIN GROUP (
                       ORDER BY EXTRACT(EPOCH FROM (last_active - first_seen)) / 86400
                   )::numeric, 1) AS median_days
            FROM jobs
            WHERE NOT is_active
              AND last_active IS NOT NULL
              AND last_active > first_seen
            GROUP BY district
            HAVING COUNT(*) >= 3
            ORDER BY avg_days DESC;
        """
        with self._cursor() as cur:
            cur.execute(by_category_sql, dist_params)
            by_category = [
                {"category": r[0], "count": r[1], "avg_days": float(r[2]), "median_days": float(r[3])}
                for r in cur.fetchall()
            ]
            cur.execute(by_district_sql)
            by_district = [
                {"district": r[0], "count": r[1], "avg_days": float(r[2]), "median_days": float(r[3])}
                for r in cur.fetchall()
            ]
        return {"by_category": by_category, "by_district": by_district}

    def get_hot_roles(self, days: int = 30, district: Optional[str] = None) -> List[Dict[str, Any]]:
        """Roles posted by 3+ districts (or all roles for a single district) in the last N days."""
        dist_filter = ""
        params: list = [days]
        if district:
            dist_filter = " AND LOWER(district) = LOWER(%s)"
            params.append(district)
        having = "HAVING COUNT(DISTINCT district) >= 3" if not district else ""
        sql = f"""
            SELECT category,
                   COUNT(DISTINCT district) AS district_count,
                   COUNT(*) AS total_postings
            FROM jobs
            WHERE is_active
              AND category != ''
              AND first_seen >= NOW() - INTERVAL '%s days'
              {dist_filter}
            GROUP BY category
            {having}
            ORDER BY total_postings DESC;
        """
        with self._cursor() as cur:
            cur.execute(sql, tuple(params))
            return [
                {"category": r[0], "district_count": r[1], "total_postings": r[2]}
                for r in cur.fetchall()
            ]

    def get_weekly_posting_volume(self, district: Optional[str] = None) -> List[Dict[str, Any]]:
        """Weekly posting counts for seasonality analysis."""
        where = "first_seen >= NOW() - INTERVAL '18 months'"
        params: tuple = ()
        if district:
            where += " AND LOWER(district) = LOWER(%s)"
            params = (district,)
        sql = f"""
            SELECT DATE_TRUNC('week', first_seen)::date AS week_start,
                   COUNT(*) AS count
            FROM jobs
            WHERE {where}
            GROUP BY DATE_TRUNC('week', first_seen)::date
            ORDER BY week_start;
        """
        with self._cursor() as cur:
            cur.execute(sql, params)
            return [{"week": r[0].isoformat(), "count": r[1]} for r in cur.fetchall()]

    def get_job_lifecycle_stats(self, district: str = None) -> Dict[str, Any]:
        """Return active/inactive job counts and average days-active per district (or all)."""
        base_where = "WHERE LOWER(district) = LOWER(%s)" if district else ""
        params: tuple = (district,) if district else ()
        sql = f"""
            SELECT
                COUNT(*) AS total_ever,
                SUM(CASE WHEN is_active THEN 1 ELSE 0 END) AS currently_active,
                SUM(CASE WHEN NOT is_active THEN 1 ELSE 0 END) AS inactive,
                ROUND(AVG(
                    EXTRACT(EPOCH FROM (
                        COALESCE(last_active, last_seen) - first_seen
                    )) / 86400
                )::numeric, 1) AS avg_days_active
            FROM jobs
            {base_where};
        """
        with self._cursor() as cur:
            cur.execute(sql, params)
            r = cur.fetchone()
            return {
                "total_ever": r[0] or 0,
                "currently_active": r[1] or 0,
                "inactive": r[2] or 0,
                "avg_days_active": float(r[3]) if r[3] is not None else None,
            }

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Salary schedules & rules
    # ------------------------------------------------------------------

    def upsert_salary_schedule(
        self,
        district_name: str,
        school_year: str,
        experience_years: int,
        education_lane: str,
        salary_amount: int,
    ) -> None:
        """Insert or update a single salary schedule cell.

        Validates bounds before writing — poisoned rows (negative, >$500k,
        non-numeric) are rejected at the DB boundary, not just at display.
        """
        from web.services.salary_validator import (
            validate_salary_amount,
            validate_experience_years,
            SalaryValidationError,
        )
        lane = str(education_lane).strip()
        try:
            validate_experience_years(int(experience_years))
            validate_salary_amount(int(salary_amount), district_name, lane, int(experience_years))
        except SalaryValidationError as exc:
            logger.error("Rejected bad salary row at upsert: %s", exc)
            raise
        base_deg, lane_cred = _parse_lane(lane)
        sql = """
            INSERT INTO salary_schedules
                (district_name, school_year, experience_years, education_lane, salary_amount,
                 base_degree, lane_credits)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (district_name, school_year, experience_years, education_lane)
            DO UPDATE SET salary_amount = EXCLUDED.salary_amount,
                          base_degree   = EXCLUDED.base_degree,
                          lane_credits  = EXCLUDED.lane_credits;
        """
        with self._cursor() as cur:
            cur.execute(sql, (district_name, school_year, experience_years, lane, salary_amount,
                               base_deg, lane_cred))

    def replace_salary_schedule(
        self,
        district_name: str,
        school_year: str,
        rows: list,
    ) -> int:
        """Upsert salary schedule rows for district+school_year.

        Only removes rows that the caller explicitly deleted (i.e. cells present
        in the DB but absent from *rows*).  Rows present in both are updated;
        new rows are inserted.  This is non-destructive: a partial save can
        never wipe data that wasn't touched.

        Returns count of upserted rows.
        """
        from web.services.salary_validator import (
            validate_salary_amount,
            validate_experience_years,
            SalaryValidationError,
        )

        # Deduplicate rows by (experience_years, education_lane) — last value wins.
        deduped: dict[tuple, dict] = {}
        for row in rows:
            key = (int(row["experience_years"]), str(row["education_lane"]).strip())
            deduped[key] = row

        # Validate BEFORE opening the transaction so a single bad row fails
        # the import cleanly instead of partially writing and rolling back.
        for row in deduped.values():
            lane = str(row["education_lane"]).strip()
            exp = int(row["experience_years"])
            amount = int(row["salary_amount"])
            try:
                validate_experience_years(exp)
                validate_salary_amount(amount, district_name, lane, exp)
            except SalaryValidationError as exc:
                logger.error("Rejected bad salary row in replace_salary_schedule: %s", exc)
                raise

        with self.transaction() as cur:
            # Upsert each row
            count = 0
            for row in deduped.values():
                lane = str(row["education_lane"]).strip()
                base_deg, lane_cred = _parse_lane(lane)
                cur.execute(
                    """INSERT INTO salary_schedules
                        (district_name, school_year, experience_years, education_lane, salary_amount,
                         base_degree, lane_credits)
                       VALUES (%s, %s, %s, %s, %s, %s, %s)
                       ON CONFLICT (district_name, school_year, experience_years, education_lane)
                       DO UPDATE SET salary_amount = EXCLUDED.salary_amount,
                                     base_degree   = EXCLUDED.base_degree,
                                     lane_credits  = EXCLUDED.lane_credits""",
                    (
                        district_name,
                        school_year,
                        int(row["experience_years"]),
                        lane,
                        int(row["salary_amount"]),
                        base_deg,
                        lane_cred,
                    ),
                )
                count += 1

            # Remove only rows that were explicitly deleted (in DB but not in payload)
            if deduped:
                keep_keys = list(deduped.keys())
                placeholders = ",".join(["(%s, %s)"] * len(keep_keys))
                params: list = [district_name, school_year]
                for exp, lane in keep_keys:
                    params.extend([exp, lane])
                cur.execute(
                    f"""DELETE FROM salary_schedules
                        WHERE district_name = %s AND school_year = %s
                        AND (experience_years, education_lane) NOT IN ({placeholders})""",
                    params,
                )

            return count

    def save_salary_history_snapshot(
        self,
        district_name: str,
        school_year: str,
        schedule_rows: list,
        rules_dict: dict,
        pdf_key: str = "",
    ) -> None:
        """Save a versioned snapshot of a district's salary data.

        Called before replace_salary_schedule() so every import preserves
        the previous data. Each row is a distinct snapshot keyed by
        (district_name, school_year, imported_at).
        """
        sql = """
            INSERT INTO salary_history (district_name, school_year, schedule, rules, pdf_key)
            VALUES (%s, %s, %s::jsonb, %s::jsonb, %s)
        """
        with self._cursor() as cur:
            cur.execute(sql, (
                district_name,
                school_year,
                json.dumps(schedule_rows),
                json.dumps(rules_dict),
                pdf_key or "",
            ))

    # ------------------------------------------------------------------
    # Title categorization cache (regex first, Gemini fallback)
    # ------------------------------------------------------------------

    def get_cached_categorizations(self, titles: List[str]) -> Dict[str, Dict[str, Any]]:
        """Bulk-lookup categorization cache for a list of lowercased titles.

        Returns: {title_lower: {"category": str, "confidence": float, "source": str}}
        Only includes titles present in the cache.
        """
        if not titles:
            return {}
        with self._cursor() as cur:
            cur.execute(
                "SELECT title_lower, category, confidence, source FROM title_categorizations "
                "WHERE title_lower = ANY(%s::text[])",
                (list(titles),),
            )
            return {
                row[0]: {"category": row[1], "confidence": float(row[2]), "source": row[3]}
                for row in cur.fetchall()
            }

    def upsert_categorization(
        self,
        title_lower: str,
        category: str,
        confidence: float,
        source: str,
        matched_pattern: str | None = None,
        decided_by_section: str | None = None,
        config_section_hash: str | None = None,
        last_district: str | None = None,
    ) -> None:
        """Insert or update a categorization cache entry.

        On conflict, increments seen_count and updates last_seen_at. Preserves
        'manual' source over 'gemini' over 'regex' so user overrides stick.

        The matched_pattern / decided_by_section / config_section_hash trio
        is the replayability layer — see the table comment for what each
        means and how they enable per-section invalidation.
        """
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO title_categorizations
                    (title_lower, category, confidence, source, seen_count, last_seen_at,
                     matched_pattern, decided_by_section, config_section_hash,
                     category_decided_at, last_district)
                VALUES (%s, %s, %s, %s, 1, NOW(), %s, %s, %s, NOW(), %s)
                ON CONFLICT (title_lower) DO UPDATE SET
                    seen_count = title_categorizations.seen_count + 1,
                    last_seen_at = NOW(),
                    last_district = COALESCE(EXCLUDED.last_district,
                                             title_categorizations.last_district),
                    -- Auto-clear reviewed flag when a regex retry promotes a
                    -- placeholder verdict (__UNKNOWN__/__EXCLUDED__) to a real
                    -- category. The human review was needed because nothing
                    -- categorized the title; now it's categorized, so the
                    -- review queue ghost drops out.
                    reviewed = CASE
                        WHEN title_categorizations.source = 'manual' THEN title_categorizations.reviewed
                        WHEN title_categorizations.category IN ('__UNKNOWN__', '__EXCLUDED__')
                             AND EXCLUDED.category NOT IN ('__UNKNOWN__', '__EXCLUDED__')
                            THEN TRUE
                        ELSE title_categorizations.reviewed
                    END,
                    -- Bump category_decided_at when the resolved category will actually
                    -- differ from what's currently stored (and the precedence rules in
                    -- the CASE blocks below would let the new value win).
                    category_decided_at = CASE
                        WHEN title_categorizations.source = 'manual' THEN title_categorizations.category_decided_at
                        WHEN title_categorizations.source = 'gemini' AND EXCLUDED.source = 'regex'
                            THEN title_categorizations.category_decided_at
                        WHEN title_categorizations.category <> EXCLUDED.category THEN NOW()
                        ELSE title_categorizations.category_decided_at
                    END,
                    -- Only overwrite category/confidence if the existing source
                    -- is lower-priority than the incoming one.
                    category = CASE
                        WHEN title_categorizations.source = 'manual' THEN title_categorizations.category
                        WHEN title_categorizations.source = 'gemini' AND EXCLUDED.source = 'regex'
                            THEN title_categorizations.category
                        ELSE EXCLUDED.category
                    END,
                    confidence = CASE
                        WHEN title_categorizations.source = 'manual' THEN title_categorizations.confidence
                        WHEN title_categorizations.source = 'gemini' AND EXCLUDED.source = 'regex'
                            THEN title_categorizations.confidence
                        ELSE EXCLUDED.confidence
                    END,
                    source = CASE
                        WHEN title_categorizations.source = 'manual' THEN title_categorizations.source
                        WHEN title_categorizations.source = 'gemini' AND EXCLUDED.source = 'regex'
                            THEN title_categorizations.source
                        ELSE EXCLUDED.source
                    END,
                    matched_pattern = CASE
                        WHEN title_categorizations.source = 'manual' THEN title_categorizations.matched_pattern
                        WHEN title_categorizations.source = 'gemini' AND EXCLUDED.source = 'regex'
                            THEN title_categorizations.matched_pattern
                        ELSE EXCLUDED.matched_pattern
                    END,
                    decided_by_section = CASE
                        WHEN title_categorizations.source = 'manual' THEN title_categorizations.decided_by_section
                        WHEN title_categorizations.source = 'gemini' AND EXCLUDED.source = 'regex'
                            THEN title_categorizations.decided_by_section
                        ELSE EXCLUDED.decided_by_section
                    END,
                    config_section_hash = CASE
                        WHEN title_categorizations.source = 'manual' THEN title_categorizations.config_section_hash
                        WHEN title_categorizations.source = 'gemini' AND EXCLUDED.source = 'regex'
                            THEN title_categorizations.config_section_hash
                        ELSE EXCLUDED.config_section_hash
                    END
                """,
                (title_lower, category, confidence, source,
                 matched_pattern, decided_by_section, config_section_hash,
                 last_district),
            )

    def invalidate_stale_categorizations(
        self,
        current_section_hashes: dict[str, str],
    ) -> int:
        """Delete cache rows whose decided_by_section's hash has changed.

        Skips rows with source='manual' (admin overrides are preserved across
        config edits). Skips rows with no decided_by_section (legacy rows
        from before the schema change — they get a free pass on first run,
        will be re-populated with section info on next decision).

        Returns count of rows invalidated.
        """
        if not current_section_hashes:
            return 0
        with self._cursor() as cur:
            # Build a VALUES list of (section, hash) for the join.
            values_sql = ",".join(["(%s, %s)"] * len(current_section_hashes))
            params: list = []
            for section, h in current_section_hashes.items():
                params.extend([section, h])
            cur.execute(
                f"""
                WITH current_hashes(section, hash) AS (VALUES {values_sql})
                DELETE FROM title_categorizations tc
                 USING current_hashes ch
                 WHERE tc.decided_by_section = ch.section
                   AND tc.config_section_hash IS NOT NULL
                   AND tc.config_section_hash <> ch.hash
                   AND tc.source <> 'manual'
                """,
                params,
            )
            return cur.rowcount or 0

    def get_review_queue(
        self,
        max_confidence: float = 0.80,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """Return categorization rows flagged for human review.

        Includes:
          - low-confidence Gemini decisions (the original use case)
          - rows the weekly LLM monitor flagged as Gemini-disagrees
          - rows the admin marked wrong via the Recent Wins ✗/↻ flow
            (these get reviewed=FALSE so they show up here for follow-up)

        Sorted by seen_count desc — most-seen flagged titles first.
        """
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT title_lower, category, confidence, source, seen_count,
                       created_at, matched_pattern
                  FROM title_categorizations
                 WHERE reviewed = FALSE
                   AND (
                        source = 'gemini' AND confidence < %s
                        OR source = 'manual'
                   )
              ORDER BY seen_count DESC, confidence ASC
                 LIMIT %s
                """,
                (max_confidence, limit),
            )
            return [
                {
                    "title_lower": row[0],
                    "category": row[1],
                    "confidence": float(row[2]),
                    "source": row[3],
                    "seen_count": row[4],
                    "created_at": row[5].isoformat() if row[5] else None,
                    "matched_pattern": row[6],
                }
                for row in cur.fetchall()
            ]

    def set_manual_categorization(self, title_lower: str, category: str) -> None:
        """Admin override — mark a categorization as manually confirmed."""
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO title_categorizations
                    (title_lower, category, confidence, source, reviewed, last_seen_at)
                VALUES (%s, %s, 1.0, 'manual', TRUE, NOW())
                ON CONFLICT (title_lower) DO UPDATE SET
                    category = EXCLUDED.category,
                    confidence = 1.0,
                    source = 'manual',
                    reviewed = TRUE
                """,
                (title_lower, category),
            )

    # ------------------------------------------------------------------
    # Location inference cache (Gemini fallback for empty scraper locations)
    # ------------------------------------------------------------------

    def get_cached_location_inferences(
        self, pairs: List[Tuple[str, str]]
    ) -> Dict[Tuple[str, str], Dict[str, Any]]:
        """Bulk lookup for (district, title_lower) pairs.

        Returns {(district, title_lower): {"location": str, "confidence": float, "source": str}}
        for rows present in the cache (including cached empty/low-confidence rows).
        """
        if not pairs:
            return {}
        districts = [d for d, _ in pairs]
        titles = [t for _, t in pairs]
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT district, title_lower, location, confidence, source
                  FROM location_inferences
                 WHERE (district, title_lower) IN (
                     SELECT UNNEST(%s::text[]), UNNEST(%s::text[])
                 )
                """,
                (districts, titles),
            )
            return {
                (row[0], row[1]): {
                    "location": row[2],
                    "confidence": float(row[3]),
                    "source": row[4],
                }
                for row in cur.fetchall()
            }

    def upsert_location_inference(
        self,
        district: str,
        title_lower: str,
        location: str,
        confidence: float,
        source: str,
    ) -> None:
        """Insert or update a location-inference cache entry.

        On conflict, increments seen_count and updates last_seen_at. Preserves
        'manual' source over 'gemini' so admin overrides stick.
        """
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO location_inferences
                    (district, title_lower, location, confidence, source, seen_count, last_seen_at)
                VALUES (%s, %s, %s, %s, %s, 1, NOW())
                ON CONFLICT (district, title_lower) DO UPDATE SET
                    seen_count = location_inferences.seen_count + 1,
                    last_seen_at = NOW(),
                    location = CASE
                        WHEN location_inferences.source = 'manual' THEN location_inferences.location
                        ELSE EXCLUDED.location
                    END,
                    confidence = CASE
                        WHEN location_inferences.source = 'manual' THEN location_inferences.confidence
                        ELSE EXCLUDED.confidence
                    END,
                    source = CASE
                        WHEN location_inferences.source = 'manual' THEN location_inferences.source
                        ELSE EXCLUDED.source
                    END
                """,
                (district, title_lower, location, confidence, source),
            )

    # ------------------------------------------------------------------
    # Gemini monthly spend meter
    # ------------------------------------------------------------------

    def get_gemini_spend(self, month: str) -> Optional[Dict[str, Any]]:
        """Return the row for a given UTC month ('YYYY-MM'), or None."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT usd, alert_sent FROM gemini_spend_monthly WHERE month = %s",
                (month,),
            )
            row = cur.fetchone()
            if row is None:
                return None
            return {"usd": float(row[0]), "alert_sent": bool(row[1])}

    def upsert_gemini_spend(self, month: str, usd: float, alert_sent: bool) -> None:
        """Write-through for the monthly meter. Overwrites usd — caller owns the running total."""
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO gemini_spend_monthly (month, usd, alert_sent, updated_at)
                VALUES (%s, %s, %s, NOW())
                ON CONFLICT (month) DO UPDATE SET
                    usd = EXCLUDED.usd,
                    alert_sent = EXCLUDED.alert_sent,
                    updated_at = NOW()
                """,
                (month, float(usd), bool(alert_sent)),
            )

    # ------------------------------------------------------------------
    # Dismissed missing-location entries
    # ------------------------------------------------------------------

    def dismiss_missing_location(self, district: str, title: str) -> None:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO dismissed_missing_locations (district, title_lower)
                VALUES (%s, %s)
                ON CONFLICT DO NOTHING
                """,
                (district, title.lower()),
            )

    def get_dismissed_missing_locations(self) -> set:
        """Return set of (district, title_lower) pairs that are dismissed."""
        with self._cursor() as cur:
            cur.execute("SELECT district, title_lower FROM dismissed_missing_locations")
            return {(row[0], row[1]) for row in cur.fetchall()}

    # ──────────────────────────────────────────────────────────────────────
    # Distributed Wayback queue (Tier 2, 2026-05-01)
    # ──────────────────────────────────────────────────────────────────────

    def enqueue_wayback_job(
        self,
        district: str,
        target_year: int,
        domain: str,
    ) -> bool:
        """Add a (district, target_year, domain) job to the queue.

        Skips silently if an identical job is already pending/in_progress
        — the UNIQUE constraint enforces this. Returns True if a row was
        inserted, False if a duplicate was skipped.
        """
        sql = """
            INSERT INTO wayback_queue (district, target_year, domain, status)
            VALUES (%s, %s, %s, 'pending')
            ON CONFLICT (district, target_year, domain, status) DO NOTHING;
        """
        with self._cursor() as cur:
            cur.execute(sql, (district, int(target_year), domain))
            return cur.rowcount > 0

    def claim_wayback_job(self, worker_id: str) -> Optional[Dict[str, Any]]:
        """Claim the oldest pending job atomically. Returns None when the
        queue is empty.

        Uses SELECT FOR UPDATE SKIP LOCKED so concurrent workers don't
        collide on the same row — Postgres assigns each worker a different
        pending job in one round-trip.
        """
        sql = """
            WITH claimed AS (
                SELECT id FROM wayback_queue
                 WHERE status = 'pending'
                 ORDER BY enqueued_at
                 LIMIT 1
                 FOR UPDATE SKIP LOCKED
            )
            UPDATE wayback_queue q
               SET status = 'in_progress',
                   claimed_at = NOW(),
                   claimed_by = %s
              FROM claimed
             WHERE q.id = claimed.id
            RETURNING q.id, q.district, q.target_year, q.domain, q.retry_count;
        """
        with self._cursor() as cur:
            cur.execute(sql, (worker_id,))
            row = cur.fetchone()
        if not row:
            return None
        return {
            "id":          row[0],
            "district":    row[1],
            "target_year": row[2],
            "domain":      row[3],
            "retry_count": row[4],
        }

    def complete_wayback_job(
        self,
        job_id: int,
        candidate_count: int,
        candidates: Optional[list] = None,
    ) -> None:
        """Mark a job 'done'. Call after the worker successfully ran the
        CDX query.

        candidates: optional list of {url, score, title, snippet, year}
            dicts. When set, stores the top 5 in candidates_json so
            downstream tools can read the actual URLs instead of just
            the count. Pre-2026-05-01 worker only stored the count;
            new column is JSONB so old rows stay NULL.
        """
        # Truncate to top 5 by score to keep row size sane (a 5-cand list
        # is ~1-2 KB; a 50-cand list could be 20+ KB and overrun heap
        # if all 397 jobs return 50 each).
        top = None
        if candidates:
            top = sorted(
                candidates,
                key=lambda c: c.get("score", 0) if isinstance(c, dict) else 0,
                reverse=True,
            )[:5]
            # Strip any heavy fields; keep just the essentials
            top = [
                {
                    "url":     c.get("url", ""),
                    "score":   int(c.get("score", 0) or 0),
                    "title":   (c.get("title") or "")[:200],
                    "snippet": (c.get("snippet") or "")[:200],
                    "year":    str(c.get("year", ""))[:8],
                    "source":  c.get("source", ""),
                }
                for c in top if isinstance(c, dict)
            ]

        if top is not None:
            sql = """
                UPDATE wayback_queue
                   SET status = 'done',
                       completed_at = NOW(),
                       candidate_count = %s,
                       candidates_json = %s::jsonb
                 WHERE id = %s;
            """
            with self._cursor() as cur:
                cur.execute(
                    sql,
                    (int(candidate_count), json.dumps(top), int(job_id)),
                )
        else:
            sql = """
                UPDATE wayback_queue
                   SET status = 'done',
                       completed_at = NOW(),
                       candidate_count = %s
                 WHERE id = %s;
            """
            with self._cursor() as cur:
                cur.execute(sql, (int(candidate_count), int(job_id)))

    def get_wayback_candidates(
        self,
        *,
        min_score: int = 250,
        limit: int = 200,
        district: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Return rows whose stored candidates include at least one PDF
        scoring >= min_score. Used by the admin UI / a follow-up
        download script to surface actually-actionable hits.

        Each returned row: {district, target_year, candidate_count,
                            candidates: [{url, score, ...}, ...]}.
        """
        params: List[Any] = []
        sql = """
            SELECT district, target_year, candidate_count, candidates_json
              FROM wayback_queue
             WHERE status = 'done'
               AND candidate_count > 0
               AND candidates_json IS NOT NULL
        """
        if district:
            sql += " AND district = %s"
            params.append(district)
        sql += " ORDER BY candidate_count DESC LIMIT %s"
        params.append(int(limit))
        out: List[Dict[str, Any]] = []
        with self._cursor() as cur:
            cur.execute(sql, params)
            for r in cur.fetchall():
                cands = r[3] or []
                # Filter cands by min_score
                if isinstance(cands, list):
                    keep = [c for c in cands if isinstance(c, dict)
                                 and int(c.get("score", 0) or 0) >= min_score]
                    if not keep:
                        continue
                else:
                    keep = []
                out.append({
                    "district":        r[0],
                    "target_year":     r[1],
                    "candidate_count": r[2],
                    "candidates":      keep,
                })
        return out

    def fail_wayback_job(
        self,
        job_id: int,
        error_msg: str,
        *,
        throttled: bool = False,
    ) -> None:
        """Mark a job failed. If `throttled=True`, status is 'throttled'
        which `requeue_throttled_jobs` will return to 'pending' after a
        cooldown — let a different worker (different IP) retry."""
        new_status = "throttled" if throttled else "failed"
        sql = """
            UPDATE wayback_queue
               SET status = %s,
                   completed_at = NOW(),
                   error_msg = %s,
                   retry_count = retry_count + 1
             WHERE id = %s;
        """
        with self._cursor() as cur:
            cur.execute(sql, (new_status, (error_msg or "")[:500], int(job_id)))

    def requeue_throttled_jobs(self, cooldown_minutes: int = 240) -> int:
        """Move 'throttled' jobs back to 'pending' after a cooldown so a
        different worker (presumably a different IP) can retry. Skip jobs
        that have already failed too many times. Returns the count."""
        sql = """
            UPDATE wayback_queue
               SET status = 'pending',
                   claimed_at = NULL,
                   claimed_by = NULL,
                   error_msg = ''
             WHERE status = 'throttled'
               AND retry_count < 5
               AND completed_at < NOW() - (%s || ' minutes')::INTERVAL;
        """
        with self._cursor() as cur:
            cur.execute(sql, (str(int(cooldown_minutes)),))
            return cur.rowcount

    def reclaim_abandoned_wayback_jobs(self, stale_hours: int = 1) -> int:
        """Reset jobs stuck in 'in_progress' for more than `stale_hours`
        back to 'pending'. A worker that crashed mid-job leaves an
        in_progress row; this releases it for re-claim."""
        sql = """
            UPDATE wayback_queue
               SET status = 'pending',
                   claimed_at = NULL,
                   claimed_by = NULL
             WHERE status = 'in_progress'
               AND claimed_at < NOW() - (%s || ' hours')::INTERVAL;
        """
        with self._cursor() as cur:
            cur.execute(sql, (str(int(stale_hours)),))
            return cur.rowcount

    def wayback_queue_status(self) -> Dict[str, int]:
        """Return {status: count} for the queue. Used by admin UI + worker
        startup banner."""
        sql = "SELECT status, COUNT(*) FROM wayback_queue GROUP BY status;"
        with self._cursor() as cur:
            cur.execute(sql)
            return {row[0]: int(row[1]) for row in cur.fetchall()}

    def recent_active_titles_by_district(self, since_iso: str) -> Dict[str, set]:
        """Return {district: {title_lower, ...}} for active jobs first seen
        on or after `since_iso`. Used by the admin Excluded Jobs panel to
        suppress stale entries that have been sitting on a district's site
        for years (charter-school referrals, etc.) — they crowd out recent
        false-positives that admin actually wants to triage."""
        out: Dict[str, set] = {}
        with self._cursor() as cur:
            cur.execute(
                """SELECT district, LOWER(title) AS title_lower
                     FROM jobs
                    WHERE is_active = TRUE
                      AND first_seen >= %s::timestamptz""",
                (since_iso,),
            )
            for d, t in cur.fetchall():
                out.setdefault(d, set()).add(t)
        return out

    def save_scrape_summary(self, data: dict) -> None:
        """Persist the latest scrape result summary as JSON, replacing any previous."""
        with self._cursor() as cur:
            cur.execute("DELETE FROM scrape_summaries")
            cur.execute(
                "INSERT INTO scrape_summaries (data) VALUES (%s::jsonb)",
                (json.dumps(data),),
            )

    def load_scrape_summary(self) -> Optional[dict]:
        """Return the most recently saved scrape summary, or None."""
        with self._cursor() as cur:
            cur.execute("SELECT data FROM scrape_summaries ORDER BY saved_at DESC LIMIT 1")
            row = cur.fetchone()
            return row[0] if row else None

    def get_excluded_titles_recent(self, days: int = 7) -> List[Dict[str, Any]]:
        """Return distinct excluded titles seen within the last `days` days.

        Sourced from `title_categorizations` (the durable categorization
        cache), so it captures historical exclusions across many scrape
        runs — not just the latest scrape's in-memory result. Each row is
        one distinct title; `seen_count` reports how many times that title
        has been re-seen across all districts.

        Each row carries the `last_district` stamped on the cache row at
        upsert time (excluded titles never enter `jobs`, so we can't go
        cache → jobs → districts). The district name joins to `districts`
        for region. Legacy rows pre-dating the column will have no district
        and surface as `region=""` until the title is seen again.

        Used by the admin Excluded Jobs audit panel.
        """
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT tc.title_lower,
                       tc.matched_pattern,
                       tc.decided_by_section,
                       tc.seen_count,
                       tc.last_seen_at,
                       tc.source,
                       COALESCE(d.region, '') AS region
                  FROM title_categorizations tc
                  LEFT JOIN districts d ON d.name = tc.last_district
                 WHERE tc.category = '__EXCLUDED__'
                   AND tc.last_seen_at >= NOW() - (%s || ' days')::interval
                 ORDER BY tc.last_seen_at DESC, tc.title_lower
                """,
                (str(int(days)),),
            )
            rows = cur.fetchall()

        return [
            {
                "title": t,
                "matched_pattern": p or "",
                "decided_by_section": s or "",
                "seen_count": int(c or 0),
                "last_seen_at": ls.isoformat() if ls else None,
                "source": src or "",
                "region": region or "",
            }
            for (t, p, s, c, ls, src, region) in rows
        ]

    def upsert_salary_rules(
        self,
        district_name: str,
        school_year: str,
        max_entry_experience: Optional[int] = None,
        notes: str = "",
        stipends: Optional[Dict[str, Any]] = None,
        lane_definitions: Optional[Dict[str, Any]] = None,
        source_file: str = "",
        extraction_flags: Optional[Dict[str, Any]] = None,
        extra_rules: Optional[Dict[str, Any]] = None,
        force_import_note: str = "",
        effective_date: str = "",
        pay_model: str = "standard",
        source_url: str = "",
        is_non_union: bool = False,
    ) -> None:
        """Insert or update salary rules for a district."""
        import psycopg2.extras as _extras
        sql = """
            INSERT INTO salary_rules
                (district_name, school_year, max_entry_experience, notes, stipends, lane_definitions,
                 source_file, extraction_flags, extra_rules, force_import_note, effective_date,
                 pay_model, source_url, is_non_union, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (district_name, school_year) DO UPDATE SET
                max_entry_experience  = EXCLUDED.max_entry_experience,
                notes                 = EXCLUDED.notes,
                stipends              = EXCLUDED.stipends,
                lane_definitions      = EXCLUDED.lane_definitions,
                source_file           = EXCLUDED.source_file,
                extraction_flags      = EXCLUDED.extraction_flags,
                extra_rules           = EXCLUDED.extra_rules,
                force_import_note     = EXCLUDED.force_import_note,
                effective_date        = EXCLUDED.effective_date,
                pay_model             = EXCLUDED.pay_model,
                source_url            = EXCLUDED.source_url,
                is_non_union          = EXCLUDED.is_non_union,
                updated_at            = NOW();
        """
        with self._cursor() as cur:
            cur.execute(sql, (
                district_name,
                school_year,
                max_entry_experience,
                notes,
                _extras.Json(stipends or {}),
                _extras.Json(lane_definitions or {}),
                source_file or "",
                _extras.Json(extraction_flags or {}),
                _extras.Json(extra_rules or {}),
                force_import_note or "",
                effective_date or "",
                pay_model or "standard",
                source_url or "",
                is_non_union,
            ))

    def update_salary_rules_technical(
        self,
        district_name: str,
        school_year: str,
        source_file: str = "",
        extraction_flags: Optional[Dict[str, Any]] = None,
        effective_date: str = "",
    ) -> None:
        """Update only technical/extraction metadata fields, preserving all manually-entered rules.

        Use this when re-importing a PDF for a district+year that already has rules.
        Fields NOT touched: max_entry_experience, notes, stipends, lane_definitions,
        extra_rules, force_import_note, pay_model, source_url.
        """
        import psycopg2.extras as _extras
        sql = """
            INSERT INTO salary_rules
                (district_name, school_year, source_file, extraction_flags, effective_date, updated_at)
            VALUES (%s, %s, %s, %s, %s, NOW())
            ON CONFLICT (district_name, school_year) DO UPDATE SET
                source_file      = EXCLUDED.source_file,
                extraction_flags = EXCLUDED.extraction_flags,
                effective_date   = CASE
                    WHEN EXCLUDED.effective_date <> '' THEN EXCLUDED.effective_date
                    ELSE salary_rules.effective_date
                END,
                updated_at       = NOW();
        """
        with self._cursor() as cur:
            cur.execute(sql, (
                district_name,
                school_year,
                source_file or "",
                _extras.Json(extraction_flags or {}),
                effective_date or "",
            ))

    def set_hidden_from_calc(self, district_name: str, hidden: bool) -> None:
        """Show or hide a district from the public salary calculator (all years)."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE salary_rules SET hidden_from_calc = %s, updated_at = NOW() WHERE district_name = %s",
                (hidden, district_name),
            )

    def set_salary_status(
        self, district_name: str, school_year: str, status: str, archive_folder: str = None
    ) -> None:
        """Move a district+year between staged/active/archived.

        archive_folder=None preserves the existing folder (used by import to avoid wiping it).
        archive_folder="" explicitly clears the folder.
        archive_folder="FolderName" sets a specific folder.
        """
        if status not in ("staged", "active", "archived", "trashed"):
            raise ValueError(f"Invalid status: {status}")
        # Reset hidden_from_calc when activating so the district appears in the public calculator
        hidden_reset = ", hidden_from_calc = FALSE" if status == "active" else ""
        with self._cursor() as cur:
            if archive_folder is not None:
                cur.execute(
                    f"""UPDATE salary_rules
                       SET status = %s, archive_folder = %s{hidden_reset}, updated_at = NOW()
                       WHERE district_name = %s AND school_year = %s""",
                    (status, archive_folder if status == "archived" else "", district_name, school_year),
                )
            else:
                # Preserve existing archive_folder
                cur.execute(
                    f"""UPDATE salary_rules
                       SET status = %s{hidden_reset}, updated_at = NOW()
                       WHERE district_name = %s AND school_year = %s""",
                    (status, district_name, school_year),
                )

    def get_archive_folders(self) -> List[str]:
        """Return distinct archive folder names."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT DISTINCT archive_folder FROM salary_rules WHERE status = 'archived' AND archive_folder != '' ORDER BY archive_folder"
            )
            return [row[0] for row in cur.fetchall()]

    def update_source_url(self, district_name: str, school_year: str, source_url: str) -> None:
        """Set only the source_url for a district+year, creating a rules row if none exists."""
        sql = """
            INSERT INTO salary_rules (district_name, school_year, source_url, updated_at)
            VALUES (%s, %s, %s, NOW())
            ON CONFLICT (district_name, school_year) DO UPDATE SET
                source_url = EXCLUDED.source_url,
                updated_at = NOW();
        """
        with self._cursor() as cur:
            cur.execute(sql, (district_name, school_year, source_url))

    def get_source_urls(self) -> List[Dict[str, Any]]:
        """Return district_name, school_year, source_url for every row that has a source_url set."""
        sql = """
            SELECT district_name, school_year, source_url
            FROM salary_rules
            WHERE source_url IS NOT NULL AND source_url <> ''
            ORDER BY district_name, school_year DESC;
        """
        with self._cursor() as cur:
            cur.execute(sql)
            return [{"district_name": r[0], "school_year": r[1], "source_url": r[2]} for r in cur.fetchall()]

    def set_audit_cleared(self, district_name: str, school_year: str, cleared: bool) -> None:
        """Set or remove the audit_cleared_at flag for a district+year."""
        if cleared:
            import json as _json
            from datetime import datetime as _dt
            val = _json.dumps({"audit_cleared_at": _dt.utcnow().isoformat()})
            with self._cursor() as cur:
                cur.execute("""
                    INSERT INTO salary_rules (district_name, school_year, audit_overrides)
                    VALUES (%s, %s, %s::jsonb)
                    ON CONFLICT (district_name, school_year)
                    DO UPDATE SET audit_overrides = salary_rules.audit_overrides || %s::jsonb;
                """, (district_name, school_year, val, val))
        else:
            with self._cursor() as cur:
                cur.execute("""
                    UPDATE salary_rules
                    SET audit_overrides = audit_overrides - 'audit_cleared_at'
                    WHERE district_name = %s AND school_year = %s;
                """, (district_name, school_year))

    def get_salary_coverage(self) -> List[Dict[str, Any]]:
        """Return per-district salary data summary from the DB.

        Each row has: district_name, school_year, row_count, lane_count,
        max_experience, min_salary, max_salary, has_rules.
        Ordered by district_name.
        """
        sql = """
            SELECT
                ss.district_name,
                ss.school_year,
                COUNT(*)                        AS row_count,
                COUNT(DISTINCT ss.education_lane) AS lane_count,
                MAX(ss.experience_years)        AS max_experience,
                MIN(ss.salary_amount)           AS min_salary,
                MAX(ss.salary_amount)           AS max_salary,
                (sr.district_name IS NOT NULL)  AS has_rules,
                sr.max_entry_experience,
                sr.notes,
                sr.updated_at,
                sr.audit_overrides,
                COALESCE(sr.status, 'active') AS status,
                COALESCE(sr.archive_folder, '') AS archive_folder,
                COALESCE(sr.is_non_union, FALSE) AS is_non_union,
                COALESCE((sr.extra_rules->>'no_cba')::boolean, FALSE) AS no_cba
            FROM salary_schedules ss
            LEFT JOIN salary_rules sr
                ON sr.district_name = ss.district_name
               AND sr.school_year   = ss.school_year
            GROUP BY ss.district_name, ss.school_year, sr.district_name,
                     sr.max_entry_experience, sr.notes, sr.updated_at, sr.audit_overrides,
                     sr.status, sr.archive_folder, sr.is_non_union, sr.stipends, sr.extra_rules
            ORDER BY ss.district_name;
        """
        with self._cursor() as cur:
            cur.execute(sql)
            return self._fetchall_dicts(cur)

    def get_salary_schedule(self, district_name: str) -> List[Dict[str, Any]]:
        """Return all salary schedule rows for a single district."""
        sql = """
            SELECT district_name, school_year, experience_years, education_lane, salary_amount
            FROM salary_schedules
            WHERE district_name = %s
            ORDER BY education_lane, experience_years;
        """
        with self._cursor() as cur:
            cur.execute(sql, (district_name,))
            return self._fetchall_dicts(cur)

    def batch_get_salaries(
        self, specs: list[dict[str, Any]]
    ) -> dict[tuple[str, str, int, str], Optional[int]]:
        """Fetch multiple salary lookups in one DB round-trip.

        Args:
            specs: list of {district, school_year, experience_years, education_lane}

        Returns:
            dict keyed by (district, school_year, experience_years, education_lane) → salary_amount
            Missing entries omitted. Lane case-insensitive match.
        """
        if not specs:
            return {}

        result = {}
        with self._cursor() as cur:
            for spec in specs:
                district = spec.get("district", "")
                year = spec.get("school_year", "")
                exp = spec.get("experience_years", 0)
                lane = spec.get("education_lane", "")

                cur.execute(
                    """SELECT district_name, salary_amount
                       FROM salary_schedules
                       WHERE district_name = %s
                         AND school_year = %s
                         AND experience_years = %s
                         AND LOWER(education_lane) = LOWER(%s)
                       LIMIT 1""",
                    (district, year, exp, lane),
                )
                row = cur.fetchone()
                if row:
                    result[(row[0], year, exp, lane)] = row[1]

        return result

    def resolve_floor_match_lane(
        self,
        district_name: str,
        school_year: str,
        base_degree: str,
        credits: int | None,
    ) -> str | None:
        """Return the best-matching education_lane using a floor-match on credits.

        Finds the lane with the highest credit threshold that does not exceed
        the user's actual graduate credits. For doctoral degrees (PhD, EdD, etc.)
        credits should be None and the base lane is returned directly.

        Examples:
            User has BA+22 credits → matches BA+18 (if that's the highest ≤ 22)
            User has MA+50 credits → matches MA+45 (if that's the highest ≤ 50)
            User has PhD, credits=None → matches PhD

        Returns None if no qualifying lane exists for this district/year/degree.
        """
        effective_credits = credits if credits is not None else 0
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT education_lane
                FROM salary_schedules
                WHERE district_name = %s
                  AND school_year = %s
                  AND base_degree = %s
                  AND (lane_credits IS NULL OR lane_credits <= %s)
                ORDER BY lane_credits DESC NULLS LAST
                LIMIT 1
                """,
                (district_name, school_year, base_degree, effective_credits),
            )
            row = cur.fetchone()
            return row[0] if row else None

    def get_salary_rules(
        self, district_name: str, school_year: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """Return salary rules for a district.

        If school_year is given, returns the exact year's row (or None).
        Otherwise returns the most recently updated row across all years.
        """
        if school_year:
            sql = """
                SELECT district_name, school_year, max_entry_experience,
                       lane_definitions, stipends, notes, status,
                       source_file, extraction_flags, force_import_note,
                       effective_date, pay_model
                FROM salary_rules
                WHERE district_name = %s AND school_year = %s;
            """
            params: tuple = (district_name, school_year)
        else:
            sql = """
                SELECT district_name, school_year, max_entry_experience,
                       lane_definitions, stipends, notes, status,
                       source_file, extraction_flags, force_import_note,
                       effective_date, pay_model
                FROM salary_rules
                WHERE district_name = %s
                ORDER BY school_year DESC
                LIMIT 1;
            """
            params = (district_name,)
        with self._cursor() as cur:
            cur.execute(sql, params)
            row = cur.fetchone()
            if not row:
                return None
            return {
                "district_name": row[0],
                "school_year": row[1],
                "max_entry_experience": row[2],
                "lane_definitions": row[3] or {},
                "stipends": row[4] or {},
                "notes": row[5] or "",
                "status": row[6] or "active",
                "source_file": row[7] or "",
                "extraction_flags": row[8] or {},
                "force_import_note": row[9] or "",
                "effective_date": row[10] or "",
                "pay_model": row[11] or "standard",
            }

    def get_all_salary_rules(self, district_name: str) -> List[Dict[str, Any]]:
        """Return all salary rules rows for a district, ordered by school_year desc."""
        sql = """
            SELECT district_name, school_year, max_entry_experience,
                   lane_definitions, stipends, notes, extra_rules
            FROM salary_rules
            WHERE district_name = %s
            ORDER BY school_year DESC;
        """
        with self._cursor() as cur:
            cur.execute(sql, (district_name,))
            rows = cur.fetchall()
        result = []
        for row in rows:
            extra = row[6] or {}
            result.append({
                "district_name": row[0],
                "school_year": row[1],
                "max_entry_experience": row[2],
                "lane_definitions": row[3] or {},
                "stipends": row[4] or {},
                "notes": row[5] or "",
                "lane_advancement_note": extra.get("lane_advancement_note") or "",
                "placement_guarantee": extra.get("placement_guarantee") or "",
            })
        return result

    def get_audit_overrides(self, district_name: str) -> Dict[str, Any]:
        """Return the audit_overrides dict for a district (most recent year, empty dict if none)."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT audit_overrides FROM salary_rules WHERE district_name = %s ORDER BY school_year DESC LIMIT 1",
                (district_name,),
            )
            row = cur.fetchone()
            return (row[0] or {}) if row else {}

    def set_audit_override(
        self, district_name: str, lane: str, step: int, note: str = ""
    ) -> None:
        """Mark a specific lane+step cell as manually verified.

        Creates the salary_rules row if it doesn't exist (rare edge case).
        The override key is '{lane}_{step}' e.g. 'PhD_35'.
        """
        key = f"{lane}_{step}"
        payload = json.dumps({key: {"verified": True, "note": note}})
        sql = """
            INSERT INTO salary_rules (district_name, school_year, audit_overrides)
            VALUES (%s, %s, %s::jsonb)
            ON CONFLICT (district_name, school_year) DO UPDATE
                SET audit_overrides = COALESCE(salary_rules.audit_overrides, '{}'::jsonb) || %s::jsonb;
        """
        # Look up the current school year for this district
        current_year = ''
        try:
            with self._cursor() as cur:
                cur.execute(
                    "SELECT school_year FROM salary_rules WHERE district_name = %s "
                    "ORDER BY school_year DESC LIMIT 1",
                    (district_name,),
                )
                row = cur.fetchone()
                if row:
                    current_year = row[0]
        except Exception:
            pass
        with self._cursor() as cur:
            cur.execute(sql, (district_name, current_year, payload, payload))

    def delete_audit_override(self, district_name: str, lane: str, step: int) -> None:
        """Remove a previously verified override for a lane+step cell."""
        key = f"{lane}_{step}"
        sql = """
            UPDATE salary_rules
            SET audit_overrides = audit_overrides - %s
            WHERE district_name = %s;
        """
        with self._cursor() as cur:
            cur.execute(sql, (key, district_name))

    def prune_audit_overrides(self, district_name: str, valid_keys: List[str]) -> int:
        """Remove override entries whose lane_step key is no longer in valid_keys.

        Called after every successful import so stale overrides don't silently
        suppress future audit flags on a restructured schedule.
        Returns the number of orphaned keys removed.
        """
        overrides = self.get_audit_overrides(district_name)
        if not overrides:
            return 0
        # Exclude special metadata keys that are not lane_step overrides
        _SPECIAL_KEYS = {"audit_cleared_at"}
        orphaned = [k for k in overrides if k not in set(valid_keys) and k not in _SPECIAL_KEYS]
        if not orphaned:
            return 0
        # JSONB subtraction with a text[] array removes all listed keys atomically
        sql = """
            UPDATE salary_rules
            SET audit_overrides = audit_overrides - %s::text[]
            WHERE district_name = %s;
        """
        with self._cursor() as cur:
            cur.execute(sql, (orphaned, district_name))
        return len(orphaned)

    def get_all_audit_overrides(self) -> Dict[str, Any]:
        """Return audit overrides for all districts as {district_name: overrides_dict}."""
        sql = "SELECT district_name, audit_overrides FROM salary_rules WHERE audit_overrides IS NOT NULL AND audit_overrides != '{}'::jsonb ORDER BY school_year DESC"
        with self._cursor() as cur:
            cur.execute(sql)
            result: Dict[str, Any] = {}
            for row in cur.fetchall():
                result.setdefault(row[0], row[1] or {})
            return result

    def get_all_salary_schedules(self) -> List[Dict[str, Any]]:
        """Return every row in salary_schedules, ordered by district then experience."""
        sql = """
            SELECT district_name, school_year, experience_years, education_lane, salary_amount
            FROM salary_schedules
            ORDER BY district_name, education_lane, experience_years;
        """
        with self._cursor() as cur:
            cur.execute(sql)
            return self._fetchall_dicts(cur)

    def count_salary_districts(self) -> int:
        """Return number of distinct districts with salary schedule data."""
        with self._cursor() as cur:
            cur.execute("SELECT COUNT(DISTINCT district_name) FROM salary_schedules;")
            row = cur.fetchone()
            return row[0] if row else 0

    def get_district_salary_full(self, district_name: str, school_year: str = None) -> Dict[str, Any]:
        """Return complete salary data for one district: schedule rows, rules, overrides.

        If school_year is provided, filters to that year only.
        Otherwise defaults to the most recent year in the database.
        """
        if school_year:
            sql_sched = """
                SELECT experience_years, education_lane, salary_amount, school_year
                FROM salary_schedules
                WHERE district_name = %s AND school_year = %s
                ORDER BY education_lane, experience_years;
            """
            sched_args = (district_name, school_year)
            sql_rules = """
                SELECT school_year, max_entry_experience, notes, stipends,
                       lane_definitions, audit_overrides, source_file, extraction_flags,
                       extra_rules, force_import_note, effective_date, pay_model, source_url,
                       hidden_from_calc, is_non_union
                FROM salary_rules
                WHERE district_name = %s AND school_year = %s
                ORDER BY school_year DESC;
            """
            rules_args = (district_name, school_year)
        else:
            sql_sched = """
                SELECT experience_years, education_lane, salary_amount, school_year
                FROM salary_schedules
                WHERE district_name = %s
                  AND school_year = (
                      SELECT MAX(school_year) FROM salary_schedules WHERE district_name = %s
                  )
                ORDER BY education_lane, experience_years;
            """
            sched_args = (district_name, district_name)
            sql_rules = """
                SELECT school_year, max_entry_experience, notes, stipends,
                       lane_definitions, audit_overrides, source_file, extraction_flags,
                       extra_rules, force_import_note, effective_date, pay_model, source_url,
                       hidden_from_calc, is_non_union
                FROM salary_rules
                WHERE district_name = %s
                ORDER BY school_year DESC;
            """
            rules_args = (district_name,)

        with self._cursor() as cur:
            cur.execute(sql_sched, sched_args)
            schedule = [
                {
                    "district_name": district_name,
                    "school_year": r[3],
                    "experience_years": r[0],
                    "education_lane": r[1],
                    "salary_amount": r[2],
                }
                for r in cur.fetchall()
            ]

            cur.execute(sql_rules, rules_args)
            rules_rows = cur.fetchall()

        def _parse_rules_row(rules_row: tuple) -> Dict[str, Any]:
            extra = rules_row[8] or {}
            return {
                "school_year": rules_row[0] or "",
                "max_entry_experience": rules_row[1],
                "notes": rules_row[2] or "",
                "stipends": rules_row[3] or {},
                "lane_definitions": rules_row[4] or {},
                "source_file": rules_row[6] or "",
                "extraction_flags": rules_row[7] or {},
                "longevity_notes": extra.get("longevity_notes") or "",
                "longevity_bonuses": extra.get("longevity_bonuses") or [],
                "lane_advancement_note": extra.get("lane_advancement_note") or "",
                "cola_applied": extra.get("cola_applied") or "",
                "placement_guarantee": extra.get("placement_guarantee") or "",
                "force_import_note": rules_row[9] or "",
                "effective_date": rules_row[10] or "",
                "pay_model": rules_row[11] or "standard",
                "compensation_addons": extra.get("compensation_addons") or {},
                "source_url": rules_row[12] or "",
                "cba_pdf_key": extra.get("cba_pdf_key") or "",
                "rule_citations": extra.get("rule_citations") or {},
                "hard_to_fill_max_experience": extra.get("hard_to_fill_max_experience"),
                "further_incentives_notes": extra.get("further_incentives_notes") or "",
                "experience_to_step": extra.get("experience_to_step") or [],
                "no_cba": bool(extra.get("no_cba", False)),
                "hidden_from_calc": bool(rules_row[13]) if len(rules_row) > 13 else False,
                "is_non_union": bool(rules_row[14]) if len(rules_row) > 14 else False,
            }

        _empty_rules: Dict[str, Any] = {
            "school_year": "", "max_entry_experience": None, "notes": "",
            "stipends": {}, "lane_definitions": {}, "source_file": "",
            "extraction_flags": {}, "longevity_bonuses": [],
            "lane_advancement_note": "", "cola_applied": "",
            "placement_guarantee": "", "force_import_note": "",
            "effective_date": "", "pay_model": "standard",
            "compensation_addons": {}, "source_url": "",
            "cba_pdf_key": "", "rule_citations": {},
            "hard_to_fill_max_experience": None, "further_incentives_notes": "",
            "experience_to_step": [], "hidden_from_calc": False,
        }

        # Build per-year rules map and keep latest as the default "rules" key
        rules_by_year: Dict[str, Any] = {}
        overrides: Dict[str, Any] = {}
        for rr in rules_rows:
            parsed = _parse_rules_row(rr)
            rules_by_year[parsed["school_year"]] = parsed
            if not overrides:  # first row (most recent) carries overrides
                overrides = rr[5] or {}

        # "rules" = entry matching the most-recent schedule year, or latest rules
        sched_years = sorted(set(r["school_year"] for r in schedule), reverse=True)
        rules: Dict[str, Any] = _empty_rules
        for yr in sched_years:
            if yr in rules_by_year:
                rules = rules_by_year[yr]
                break
        if rules is _empty_rules and rules_rows:
            rules = _parse_rules_row(rules_rows[0])

        with self._cursor() as cur:
            cur.execute(
                "SELECT MAX(school_year) FROM salary_schedules WHERE district_name = %s",
                (district_name,),
            )
            row = cur.fetchone()
            max_school_year = row[0] if row and row[0] else (sched_years[0] if sched_years else "")

        return {
            "schedule": schedule,
            "rules": rules,
            "rules_by_year": rules_by_year,
            "overrides": overrides,
            "max_school_year": max_school_year,
        }

    def rename_salary_lane(self, district_name: str, school_year: str,
                           old_lane: str, new_lane: str) -> int:
        """Rename an education lane for a district+year. Returns number of rows updated."""
        with self.transaction() as cur:
            cur.execute(
                """UPDATE salary_schedules
                   SET education_lane = %s
                   WHERE district_name = %s AND school_year = %s AND education_lane = %s""",
                (new_lane, district_name, school_year, old_lane),
            )
            return cur.rowcount

    def copy_salary_schedule(self, district_name: str, old_school_year: str,
                             new_school_year: str) -> int:
        """Rename salary schedule year: copy schedules + rules to new year, delete old.

        All steps run in one transaction so a failure leaves the old data intact.
        Returns number of schedule rows moved.
        """
        with self.transaction() as cur:
            # 0. Delete any existing data in new year (in case of retry/conflict)
            cur.execute(
                "DELETE FROM salary_schedules WHERE district_name = %s AND school_year = %s",
                (district_name, new_school_year),
            )
            cur.execute(
                "DELETE FROM salary_rules WHERE district_name = %s AND school_year = %s",
                (district_name, new_school_year),
            )

            # 1. Copy schedule rows
            cur.execute(
                """INSERT INTO salary_schedules (district_name, school_year, experience_years, education_lane, salary_amount)
                   SELECT %s, %s, experience_years, education_lane, salary_amount
                   FROM salary_schedules
                   WHERE district_name = %s AND school_year = %s""",
                (district_name, new_school_year, district_name, old_school_year),
            )
            rows_copied = cur.rowcount

            # 2. Copy rules (if any) — preserve all fields including hidden_from_calc + audit_overrides
            cur.execute(
                """INSERT INTO salary_rules (district_name, school_year, max_entry_experience, notes,
                       stipends, lane_definitions, source_file, extraction_flags, extra_rules,
                       force_import_note, effective_date, pay_model, source_url, updated_at,
                       status, archive_folder, is_non_union, hidden_from_calc, audit_overrides)
                   SELECT district_name, %s, max_entry_experience, notes,
                       stipends, lane_definitions, source_file, extraction_flags, extra_rules,
                       force_import_note, effective_date, pay_model, source_url, NOW(),
                       status, archive_folder, is_non_union, hidden_from_calc, audit_overrides
                   FROM salary_rules
                   WHERE district_name = %s AND school_year = %s""",
                (new_school_year, district_name, old_school_year),
            )

            # 3. Delete old year
            cur.execute(
                "DELETE FROM salary_schedules WHERE district_name = %s AND school_year = %s",
                (district_name, old_school_year),
            )
            cur.execute(
                "DELETE FROM salary_rules WHERE district_name = %s AND school_year = %s",
                (district_name, old_school_year),
            )

            return rows_copied

    def wipe_district_year_salary_data(self, district_name: str, school_year: str) -> Dict[str, int]:
        """Delete salary data for a specific district + school_year only."""
        with self.transaction() as cur:
            cur.execute(
                "DELETE FROM salary_schedules WHERE district_name = %s AND school_year = %s",
                (district_name, school_year),
            )
            sched = cur.rowcount
            cur.execute(
                "DELETE FROM salary_rules WHERE district_name = %s AND school_year = %s",
                (district_name, school_year),
            )
            rules = cur.rowcount
        return {"schedules": sched, "rules": rules}

    def wipe_district_salary_data(self, district_name: str) -> Dict[str, int]:
        """Delete all salary data for a district atomically.

        Returns dict of row counts deleted per table.
        """
        with self.transaction() as cur:
            cur.execute("DELETE FROM salary_schedules WHERE district_name = %s", (district_name,))
            sched = cur.rowcount
            cur.execute("DELETE FROM salary_rules WHERE district_name = %s", (district_name,))
            rules = cur.rowcount
            cur.execute("DELETE FROM salary_history WHERE district_name = %s", (district_name,))
            hist = cur.rowcount
        return {"schedules": sched, "rules": rules, "history": hist}

    def get_salary_history_snapshots(self, district_name: str, school_year: Optional[str] = None) -> List[Dict[str, Any]]:
        """Return metadata for all history snapshots for a district (no schedule blob)."""
        if school_year:
            sql = """
                SELECT id, district_name, school_year, imported_at, pdf_key
                FROM salary_history
                WHERE district_name = %s AND school_year = %s
                ORDER BY imported_at DESC;
            """
            params = (district_name, school_year)
        else:
            sql = """
                SELECT id, district_name, school_year, imported_at, pdf_key
                FROM salary_history
                WHERE district_name = %s
                ORDER BY imported_at DESC;
            """
            params = (district_name,)
        with self._cursor() as cur:
            cur.execute(sql, params)
            return [
                {
                    "id": r[0],
                    "district_name": r[1],
                    "school_year": r[2],
                    "imported_at": r[3].isoformat() if r[3] else None,
                    "pdf_key": r[4] or "",
                }
                for r in cur.fetchall()
            ]

    def delete_salary_history_snapshot(self, snapshot_id: int) -> bool:
        """Delete one salary_history snapshot by id. Returns True if a row was deleted."""
        with self._cursor() as cur:
            cur.execute("DELETE FROM salary_history WHERE id = %s", (snapshot_id,))
            return cur.rowcount > 0

    def get_salary_history_snapshot(self, snapshot_id: int) -> Optional[Dict[str, Any]]:
        """Return a single history snapshot (including schedule + rules JSONB) by id."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT id, district_name, school_year, schedule, rules, imported_at FROM salary_history WHERE id = %s",
                (snapshot_id,),
            )
            row = cur.fetchone()
            if not row:
                return None
            return {
                "id": row[0],
                "district_name": row[1],
                "school_year": row[2],
                "schedule": row[3] if isinstance(row[3], list) else [],
                "rules": row[4] if isinstance(row[4], dict) else {},
                "imported_at": row[5].isoformat() if row[5] else None,
            }

    def get_entry_salary_distribution(self, lane_prefix: str = "ba") -> Dict[str, Any]:
        """Return entry salary statistics across all districts for outlier detection.

        Entry = minimum experience_years available per district for any matching lane.
        lane_prefix: 'ba' for BA lanes, 'ma' for MA lanes, etc. (case-insensitive LIKE match)
        Returns dict with count, median, min, max, and raw sorted list.
        Returns count=0 if no data available.
        """
        pattern = lane_prefix.lower() + "%"
        sql = """
            WITH entry_steps AS (
                SELECT district_name, MIN(experience_years) AS entry_step
                FROM salary_schedules
                WHERE LOWER(education_lane) LIKE %s
                GROUP BY district_name
            )
            SELECT ss.district_name, ss.salary_amount
            FROM salary_schedules ss
            JOIN entry_steps es
              ON es.district_name = ss.district_name
             AND ss.experience_years = es.entry_step
             AND LOWER(ss.education_lane) LIKE %s
            ORDER BY ss.salary_amount;
        """
        with self._cursor() as cur:
            cur.execute(sql, (pattern, pattern))
            rows = [(r[0], r[1]) for r in cur.fetchall()]

        if not rows:
            return {"count": 0, "median": None, "min": None, "max": None, "salaries": [], "districts": []}

        rows.sort(key=lambda r: r[1])
        salaries_sorted = [r[1] for r in rows]
        districts_sorted = [r[0] for r in rows]
        median = salaries_sorted[len(salaries_sorted) // 2]
        return {
            "count": len(salaries_sorted),
            "median": median,
            "min": salaries_sorted[0],
            "max": salaries_sorted[-1],
            "salaries": salaries_sorted,
            "districts": districts_sorted,
        }

    def get_prior_year_entry_salary(
        self, district_name: str, current_school_year: str
    ) -> Optional[Dict[str, Any]]:
        """Return the prior year's entry-BA salary for a district, or None if unavailable.

        Queries salary_history for the most recent import of this district that is NOT
        the current school_year. Returns {"school_year": str, "entry_ba_salary": int} or None.
        """
        sql = """
            SELECT school_year, schedule
            FROM salary_history
            WHERE district_name = %s AND school_year != %s
            ORDER BY imported_at DESC
            LIMIT 1;
        """
        with self._cursor() as cur:
            cur.execute(sql, (district_name, current_school_year))
            row = cur.fetchone()

        if not row:
            return None

        prior_year, schedule_json = row
        ba_rows = [
            r for r in schedule_json
            if str(r.get("education_lane", "")).upper().startswith("BA")
        ]
        if not ba_rows:
            return None
        entry_step = min(r["experience_years"] for r in ba_rows)
        entry_ba_rows = [r for r in ba_rows if r["experience_years"] == entry_step]
        if not entry_ba_rows:
            return None
        return {"school_year": prior_year, "entry_ba_salary": entry_ba_rows[0]["salary_amount"]}

    # ------------------------------------------------------------------
    # Job Tracking
    # ------------------------------------------------------------------

    class _DequeEncoder(json.JSONEncoder):
        """JSON encoder that converts deque → list for JSONB storage."""
        def default(self, obj):
            if isinstance(obj, collections.deque):
                return list(obj)
            return super().default(obj)

    def upsert_job_tracking(self, job_id: str, job_type: str, status: str, payload: dict) -> None:
        """Insert or update a job tracking record."""
        payload_json = json.dumps(payload, cls=self._DequeEncoder, default=str)
        with self._cursor() as cur:
            cur.execute(
                r"""INSERT INTO job_tracking (job_id, job_type, status, payload, created_at, updated_at)
                    VALUES (%s, %s, %s, %s::jsonb, NOW(), NOW())
                    ON CONFLICT (job_id) DO UPDATE
                        SET status = EXCLUDED.status,
                            payload = EXCLUDED.payload,
                            updated_at = NOW()
                """,
                (job_id, job_type, status, payload_json),
            )

    def get_job_tracking(self, job_id: str) -> Optional[Dict]:
        """Fetch a single job tracking record. Returns dict or None."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT job_id, job_type, status, payload, created_at, updated_at "
                "FROM job_tracking WHERE job_id = %s",
                (job_id,),
            )
            row = cur.fetchone()
            if not row:
                return None
            return {
                "job_id": row[0],
                "job_type": row[1],
                "status": row[2],
                "payload": row[3] if isinstance(row[3], dict) else (json.loads(row[3]) if row[3] else {}),
                "created_at": row[4],
                "updated_at": row[5],
            }

    def list_job_tracking(self, job_type: Optional[str] = None, limit: int = 50) -> List[Dict]:
        """List recent job tracking records, optionally filtered by type."""
        with self._cursor() as cur:
            if job_type:
                cur.execute(
                    "SELECT job_id, job_type, status, payload, created_at, updated_at "
                    "FROM job_tracking WHERE job_type = %s "
                    "ORDER BY created_at DESC LIMIT %s",
                    (job_type, limit),
                )
            else:
                cur.execute(
                    "SELECT job_id, job_type, status, payload, created_at, updated_at "
                    "FROM job_tracking ORDER BY created_at DESC LIMIT %s",
                    (limit,),
                )
            rows = cur.fetchall()
            return [
                {
                    "job_id": r[0],
                    "job_type": r[1],
                    "status": r[2],
                    "payload": r[3] if isinstance(r[3], dict) else (json.loads(r[3]) if r[3] else {}),
                    "created_at": r[4],
                    "updated_at": r[5],
                }
                for r in rows
            ]

    def mark_interrupted_jobs(self) -> int:
        """Mark all 'running' jobs as 'interrupted' (e.g. after a restart). Returns count."""
        with self._cursor() as cur:
            cur.execute(
                r"""UPDATE job_tracking
                    SET status = 'interrupted',
                        payload = jsonb_set(
                            CASE WHEN payload ? 'status' THEN payload ELSE payload END,
                            '{status}',
                            '"interrupted"'::jsonb
                        ),
                        updated_at = NOW()
                    WHERE status = 'running'
                """,
            )
            return cur.rowcount

    def get_interrupted_jobs(self, max_age_hours: int = 6) -> List[Dict]:
        """Return recently interrupted jobs that may be resumable.

        Only returns jobs interrupted within the last max_age_hours (default 6h)
        to avoid re-running ancient stale tasks.
        """
        with self._cursor() as cur:
            cur.execute(
                """SELECT job_id, job_type, status, payload, created_at, updated_at
                   FROM job_tracking
                   WHERE status = 'interrupted'
                     AND updated_at > NOW() - INTERVAL '%s hours'
                   ORDER BY created_at DESC""",
                (max_age_hours,),
            )
            rows = cur.fetchall()
            return [
                {
                    "job_id": r[0],
                    "job_type": r[1],
                    "status": r[2],
                    "payload": r[3] if isinstance(r[3], dict) else (json.loads(r[3]) if r[3] else {}),
                    "created_at": r[4],
                    "updated_at": r[5],
                }
                for r in rows
            ]

    def purge_job_tracking(self, max_age_hours: int = 48) -> int:
        """Delete job tracking records older than max_age_hours. Returns count."""
        with self._cursor() as cur:
            cur.execute(
                "DELETE FROM job_tracking WHERE created_at < NOW() - INTERVAL '1 hour' * %s",
                (max_age_hours,),
            )
            return cur.rowcount

    # ------------------------------------------------------------------
    # CBA PDFs
    # ------------------------------------------------------------------

    def store_cba_pdf(self, pdf_key: str, pdf_data: bytes, filename: str) -> None:
        """Dual-write CBA PDF to legacy BYTEA + R2. BYTEA is authoritative; R2
        failures (network, missing creds) are logged but don't fail the upload."""
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO cba_pdfs (pdf_key, pdf_data, filename) VALUES (%s, %s, %s) "
                "ON CONFLICT (pdf_key) DO NOTHING",
                (pdf_key, psycopg2.Binary(pdf_data), filename),
            )
        try:
            from storage.r2_storage import store_pdf
            store_pdf("cba", pdf_key, pdf_data, filename)
        except Exception as exc:
            logging.getLogger(__name__).warning("R2 cba upload failed (BYTEA fallback active): %s", exc)

    def get_cba_pdf(self, pdf_key: str):
        """Return (pdf_data: bytes, filename: str) or None if not found.
        Checks R2 first, falls back to legacy DB storage for old PDFs."""
        from storage.r2_storage import get_pdf
        result = get_pdf("cba", pdf_key)
        if result:
            return result
        # Fallback: check legacy DB storage
        with self._cursor() as cur:
            cur.execute(
                "SELECT pdf_data, filename FROM cba_pdfs WHERE pdf_key = %s",
                (pdf_key,),
            )
            row = cur.fetchone()
            if row:
                return bytes(row[0]), row[1]
            return None

    def store_salary_pdf(self, pdf_key: str, pdf_data: bytes, filename: str) -> None:
        """Dual-write salary PDF to legacy BYTEA + R2. BYTEA is authoritative; R2
        failures (network, missing creds) are logged but don't fail the upload."""
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO salary_pdfs (pdf_key, pdf_data, filename) VALUES (%s, %s, %s) "
                "ON CONFLICT (pdf_key) DO NOTHING",
                (pdf_key, psycopg2.Binary(pdf_data), filename),
            )
        try:
            from storage.r2_storage import store_pdf
            store_pdf("salary", pdf_key, pdf_data, filename)
        except Exception as exc:
            logging.getLogger(__name__).warning("R2 salary upload failed (BYTEA fallback active): %s", exc)

    def get_salary_pdf(self, pdf_key: str):
        """Return (pdf_data: bytes, filename: str) or None if not found.
        Checks R2 first, falls back to legacy DB storage for old PDFs."""
        from storage.r2_storage import get_pdf
        result = get_pdf("salary", pdf_key)
        if result:
            return result
        # Fallback: check legacy DB storage
        with self._cursor() as cur:
            cur.execute(
                "SELECT pdf_data, filename FROM salary_pdfs WHERE pdf_key = %s",
                (pdf_key,),
            )
            row = cur.fetchone()
            if row:
                return bytes(row[0]), row[1]
            return None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def close(self) -> None:
        """Close all connections in the pool."""
        if self._pool and not self._pool.closed:
            self._pool.closeall()
            logger.info("Database connection pool closed.")
