# OneBoard K12 — Technical Handoff Document

**Last Updated**: March 22, 2026
**Version**: 1.8.0
**Production**: [oneboardk12.com](https://oneboardk12.com)
**Staging**: [school-jobs-staging.onrender.com](https://school-jobs-staging.onrender.com)
**Repo**: [github.com/oneboardjobs/School-Jobs-Direct](https://github.com/oneboardjobs/School-Jobs-Direct)

---

## Table of Contents

1. [What This Is](#what-this-is)
2. [Infrastructure & Hosting](#infrastructure--hosting)
3. [System Architecture](#system-architecture)
4. [Codebase Map](#codebase-map)
5. [Database Schema](#database-schema)
6. [Scraper System](#scraper-system)
7. [Scraper Resilience](#scraper-resilience)
8. [Salary Calculator](#salary-calculator)
9. [CBA / Salary Extraction (Hermes)](#cba--salary-extraction-hermes)
10. [Artemis — Bulk PDF Harvester](#artemis--bulk-pdf-harvester)
11. [Email System](#email-system)
12. [Admin Dashboard](#admin-dashboard)
13. [API Reference](#api-reference)
14. [Security & Rate Limiting](#security--rate-limiting)
15. [Testing](#testing)
16. [Deployment & Operations](#deployment--operations)
17. [Environment Variables](#environment-variables)
18. [Known Issues & Gotchas](#known-issues--gotchas)
19. [Runbooks](#runbooks)

---

## What This Is

OneBoard K12 is a K-12 teacher job board aggregator for Colorado (with some Illinois districts). It:

- **Scrapes** job listings from 100+ school districts across 9 ATS platforms twice daily
- **Normalizes** job titles into categories (elementary, secondary, SPED, admin, etc.)
- **Serves** a public job board with search/filter + a salary calculator
- **Alerts** subscribers via daily email digests when matching jobs appear
- **Extracts** salary schedules from CBA/salary PDFs using Gemini AI
- **Self-heals** broken scrapers with circuit breakers, auto-retry, and AI diagnostics

---

## Infrastructure & Hosting

| Component | Service | Plan | Notes |
|-----------|---------|------|-------|
| Web server | Render.com | Starter ($7/mo) | Docker runtime, auto-deploy on push |
| Database | Render PostgreSQL | Free (1GB) | Shared instance, no connection pooler |
| Email | Brevo (Sendinblue) | Free tier | Transactional API, 300 emails/day |
| AI | Google Gemini API | Pay-per-use | `gemini-2.5-flash` for extraction + diagnostics |
| DNS | Render | Included | `oneboardk12.com` + `www.oneboardk12.com` |
| CI/CD | GitHub → Render | Auto-deploy | Push to `main` → prod, push to `staging` → staging |

### Render Config (`render.yaml`)

- **Production**: `main` branch, `RUN_SCRAPER=true`, `SCRAPE_TIMES=04:00,20:00`
- **Staging**: `staging` branch, `RUN_SCRAPER=false`, `STAGING=true` (emails suppressed)
- Health check: `GET /health` (returns `{"status": "ok"}`)
- Docker base: `python:3.11-slim` with Playwright Chromium

### Render Limitations

- **Free DB**: 1GB storage, no connection pooler, single region
- **Starter plan**: 512MB RAM, spins down after inactivity (cold starts ~30s)
- **Deploy downtime**: Brief 502 during deploys (~30-60s) — health check fails once then recovers
- **No persistent disk**: Files in `data/wizard_pdfs/` are lost on redeploy. PDFs are stored in DB and re-cached on demand.

---

## System Architecture

```
┌─────────────┐
│   Browser   │
└──────┬──────┘
       │ HTTPS
       ▼
┌──────────────────────────────────────────────────────────┐
│              FastAPI Web Server (web/app.py)              │
│  ┌─────────┬───────────┬──────────┬─────────┬─────────┐ │
│  │ Jobs API│Subscribers│ Salary   │ Admin   │Analytics│ │
│  │         │           │Calculator│ Panel   │  + Ask  │ │
│  └─────────┴───────────┴──────────┴─────────┴─────────┘ │
│  ┌─────────────────────────────────────────────────────┐ │
│  │        APScheduler (in-process cron)                │ │
│  │  04:00 + 20:00 → ScrapeOrchestrator                │ │
│  │  07:00 → daily stats email                         │ │
│  │  08:30 → subscriber alert emails                   │ │
│  └─────────────────────────────────────────────────────┘ │
└────┬───────────────┬────────────────┬────────────────────┘
     │               │                │
     ▼               ▼                ▼
┌──────────┐  ┌────────────┐  ┌──────────────┐
│PostgreSQL│  │  Scrapers  │  │ External APIs│
│   (DB)   │  │ (9 types)  │  │              │
│          │  │ Requests + │  │ Gemini API   │
│          │  │ Playwright │  │ Brevo API    │
└──────────┘  └────────────┘  │ Bing/DDG API │
                              └──────────────┘
```

### Request Flow

1. All requests hit FastAPI (`web/app.py`, ~1,650 lines)
2. Routes are split across `web/routes/` modules (salary, scrape_audit, gemini, etc.)
3. All DB access goes through `storage/postgres_db.py` (~3,400 lines) using `psycopg2.pool.ThreadedConnectionPool`
4. Scrapers are instantiated per-district by `scrapers/registry.py` based on `config/district_registry.yaml`
5. Background jobs (scrapes, email) run via APScheduler in the same process

### Key Design Decisions

- **Monolith**: Everything runs in one process. No microservices, no task queue, no Redis. Simple to deploy and debug.
- **In-memory state**: `_extract_jobs`, `_hunt_jobs` dicts track Gemini extraction jobs. Lost on restart. `JobTracker` (`web/services/job_tracker.py`) is hybrid — persists to Postgres but caches in memory.
- **No ORM**: Raw SQL everywhere via `psycopg2`. All queries parameterized.
- **Playwright for SPAs**: 4 scrapers use headless Chromium (RedRover, Oracle HCM, PeopleSoft, EdJoin login). Others use `requests`.

---

## Codebase Map

```
school-jobs-direct/
├── CLAUDE.md                           # Architecture guide (for AI assistants)
├── HANDOFF.md                          # This file
├── README.md                           # Project overview + setup
├── Dockerfile                          # python:3.11-slim + Playwright
├── render.yaml                         # Render.com deployment blueprint
├── requirements.txt                    # Python dependencies
│
├── config/
│   ├── district_registry.yaml          # All 100+ districts: name, URL, scraper, region
│   ├── job_titles.txt                  # Title matching patterns + exclusions (! prefix)
│   ├── positions.json                  # Subscription category definitions
│   └── scraper_config.yaml             # Scraper timeouts, thresholds
│
├── data/
│   ├── colorado_districts.csv          # District metadata for Artemis (domain, portal URLs)
│   ├── wizard_pdfs/                    # Cached salary/CBA PDFs (transient, rebuilt from DB)
│   └── *.csv                           # Legacy salary schedule CSVs
│
├── scrapers/
│   ├── base.py                         # BaseScraper: session management, retries, Playwright
│   ├── registry.py                     # Factory: scraper type → class mapping
│   ├── applitrack.py                   # Frontline/AppliTrack (~70% of districts)
│   ├── browser_scraper.py              # PeopleSoft (Playwright)
│   ├── edjoin.py                       # EdJoin REST API
│   ├── generic_html.py                 # Generic HTML/BeautifulSoup
│   ├── infor_paradox.py                # Infor/Paradox preloaded JSON
│   ├── oracle_hcm.py                   # Oracle HCM (Playwright)
│   ├── redrover.py                     # RedRover K12 (Playwright React SPA)
│   ├── schoolspring.py                 # PowerSchool SchoolSpring REST API
│   └── workday.py                      # Workday JSON API
│
├── storage/
│   ├── postgres_db.py                  # ALL SQL queries (~3,400 lines)
│   └── models.py                       # JobListing dataclass
│
├── utils/
│   ├── text_match.py                   # Job title categorization + exclusions
│   ├── sender.py                       # Brevo transactional email API wrapper
│   ├── config_loader.py                # YAML config parser
│   └── salary_utils.py                 # Step-band conversion, lane sorting, filename parsing
│
├── web/
│   ├── app.py                          # FastAPI app: pages, scrape triggers, salary calc (~1,650 lines)
│   ├── auth.py                         # Admin key validation middleware
│   ├── routes/
│   │   ├── analytics.py                # Analytics + admin subscriber management + AI "Ask"
│   │   ├── artemis.py                  # Artemis admin: CBA hunt, dig, bulk dig, resume
│   │   ├── gemini.py                   # Gemini extraction: PDF upload, extract, serve
│   │   ├── salary.py                   # Public salary calc + compare + ROI + lifetime
│   │   ├── salary_wizard.py            # Admin salary CRUD: import, rename, audit, history
│   │   ├── scrape_audit.py             # Scrape health dashboard API + district management
│   │   └── subscribers.py              # Subscriber CRUD, alerts, contact form, district request
│   ├── services/
│   │   ├── cba_hunt.py                 # CBA PDF search (Bing + DDG + BoardDocs)
│   │   ├── email_cron.py              # Scheduled email jobs (stats + subscriber alerts)
│   │   ├── email_service.py            # Email digest generation + subscriber matching
│   │   ├── email_report_builder.py     # HTML template for daily stats email
│   │   ├── gemini_extraction.py        # PDF → salary grid via Gemini (prompts, parsing, validation)
│   │   ├── job_tracker.py              # Hybrid in-memory + Postgres job tracker
│   │   ├── salary_validator.py         # Salary sanity bounds ($20K–$200K range)
│   │   ├── scrape_anomaly.py           # Anomaly detection: zeros, drops, malformed → alerts
│   │   ├── scrape_orchestrator.py      # Fan-out scrape + dedup + upsert + self-healing
│   │   ├── scraper_diagnostics.py      # AI diagnosis for broken scrapers (Gemini + email)
│   │   └── task_resumption.py          # Bulk dig resume across Render redeploys
│   ├── static/
│   │   ├── app.js                      # Public job board frontend
│   │   ├── style.css                   # Global styles
│   │   ├── salary_calculator.js        # Salary wizard UI (multi-step, compare, ROI)
│   │   ├── admin_core.js              # Scrape health dashboard JS
│   │   ├── admin_salary.js             # Salary wizard admin JS
│   │   └── admin_artemis.js            # Artemis admin panel JS
│   └── templates/
│       ├── index.html                  # Main job board page
│       ├── salary_calculator.html      # Salary calculator page
│       ├── admin_dashboard.html        # Admin panel (tabs: scrape, salary, artemis, analytics)
│       ├── admin_scrape.html           # Scrape health tab
│       └── ...
│
├── artemis/                            # Standalone bulk PDF harvester
│   ├── main.py                         # CLI entry point
│   ├── config.py                       # Scoring thresholds, target years, vault paths
│   ├── orchestrator.py                 # Per-district scrape coordinator
│   ├── utils/scorer.py                 # Unified PDF relevance scorer
│   └── scrapers/                       # 7 source scrapers
│       ├── boarddocs.py
│       ├── boardbook.py
│       ├── diligent.py
│       ├── wayback.py
│       ├── ddg_search.py
│       ├── direct_crawl.py
│       ├── google_search.py
│       └── nctq.py
│
├── scripts/
│   ├── import_salary_data.py           # Single CSV → PostgreSQL import
│   ├── import_all_salaries.py          # Batch import all salary CSVs
│   └── tag_districts.py               # Tag districts in DB before Artemis run
│
└── tests/                              # 1,902 pytest tests (71% line coverage)
    ├── test_scrapers.py                # Scraper HTML parsing for all ATS platforms
    ├── test_app_routes.py              # 33 route tests + salary calc + ROI
    ├── test_salary_wizard.py           # Salary wizard CRUD
    ├── test_scrape_orchestrator.py     # Orchestrator dedup + upsert
    ├── test_email_services.py          # Email generation + subscriber matching
    ├── test_salary_validator.py        # Salary sanity bounds
    ├── test_salary_utils.py            # Step-band, lane sort, filename parsing
    ├── test_artemis_main.py            # Artemis orchestrator
    ├── test_artemis_scrapers.py        # Artemis source scrapers
    ├── test_oracle_hcm.py             # Oracle HCM scraper
    ├── test_app_helpers.py            # App helper functions
    └── test_api_endpoints.py          # API integration tests
```

---

## Database Schema

PostgreSQL via `psycopg2.pool.ThreadedConnectionPool` (min=1, max=10).
All queries are parameterized. Tables auto-created/migrated on startup via `_create_tables()`.

### Core Tables

```sql
-- Job listings (scraped data)
jobs (
    job_id          TEXT PRIMARY KEY,     -- SHA-256(district + title + location)
    district        TEXT NOT NULL,
    title           TEXT NOT NULL,
    url             TEXT NOT NULL,
    category        TEXT,                 -- elementary, secondary, sped, etc.
    location        TEXT,
    posted_date     TEXT,
    closing_date    TEXT,
    description_snippet TEXT,
    first_seen      TIMESTAMP DEFAULT NOW(),
    last_seen       TIMESTAMP DEFAULT NOW(),
    is_active       BOOLEAN DEFAULT TRUE,
    notified        BOOLEAN DEFAULT FALSE
)

-- District configuration + health
districts (
    name            TEXT PRIMARY KEY,
    url             TEXT NOT NULL,
    scraper         TEXT NOT NULL,        -- applitrack, redrover, workday, etc.
    region          TEXT DEFAULT '',
    city_state      TEXT DEFAULT '',
    active          BOOLEAN DEFAULT TRUE,
    needs_repair    BOOLEAN DEFAULT FALSE, -- circuit breaker flag
    diagnosis       TEXT DEFAULT '',       -- AI diagnosis from Gemini
    diagnosed_at    TIMESTAMP,             -- when diagnosis was generated
    domain          TEXT DEFAULT '',       -- base domain for Artemis
    boarddocs_url   TEXT DEFAULT '',       -- BoardDocs portal URL
    diligent_url    TEXT DEFAULT '',
    boardbook_url   TEXT DEFAULT '',
    website_url     TEXT DEFAULT '',
    portal_type     TEXT DEFAULT ''
)

-- Scrape run history
scrape_runs (
    id              SERIAL PRIMARY KEY,
    district        TEXT NOT NULL,
    jobs_found      INTEGER DEFAULT 0,
    new_jobs        INTEGER DEFAULT 0,
    removed_jobs    INTEGER DEFAULT 0,
    errors          TEXT DEFAULT '',
    duration_seconds FLOAT DEFAULT 0,
    status          TEXT DEFAULT 'success',  -- success, anomaly, degraded
    run_time        TIMESTAMP DEFAULT NOW()
)

-- Salary schedules (step-and-lane grids)
salary_schedules (
    id              SERIAL PRIMARY KEY,
    district_name   TEXT NOT NULL,
    school_year     TEXT NOT NULL,          -- '2025-2026'
    experience_years INTEGER NOT NULL,
    education_lane  TEXT NOT NULL,          -- 'BA', 'MA', 'MA+30', 'PhD'
    salary_amount   INTEGER NOT NULL,
    UNIQUE(district_name, school_year, experience_years, education_lane)
)

-- Per-district salary rules
salary_rules (
    district_name       TEXT PRIMARY KEY,
    school_year         TEXT NOT NULL,
    max_entry_experience INTEGER,          -- NULL = no cap
    stipends            JSONB,             -- {"nbct": 3000, "bilingual": 1500}
    notes               TEXT,
    extra_rules         JSONB DEFAULT '{}', -- experience_to_step, longevity, etc.
    hidden_from_calc    BOOLEAN DEFAULT FALSE,
    cba_pdf_key         TEXT DEFAULT '',
    source_url          TEXT DEFAULT '',
    pay_model           TEXT DEFAULT 'standard',
    audit_overrides     JSONB DEFAULT '{}',
    source_file         TEXT DEFAULT '',
    extraction_flags    JSONB DEFAULT '{}',
    force_import_note   TEXT DEFAULT '',
    effective_date      TEXT DEFAULT '',
    rule_citations      JSONB DEFAULT '{}'
)

-- Email subscribers
subscribers (
    id              SERIAL PRIMARY KEY,
    email           TEXT UNIQUE NOT NULL,
    positions       JSONB NOT NULL,        -- ["elementary", "math"]
    districts       JSONB,
    categories      JSONB DEFAULT '[]',
    keywords        JSONB DEFAULT '[]',
    exclusions      JSONB DEFAULT '[]',
    created_at      TIMESTAMP DEFAULT NOW(),
    is_active       BOOLEAN DEFAULT TRUE
)

-- Scraper failure log (structured errors)
scraper_failures (
    id              SERIAL PRIMARY KEY,
    district        TEXT NOT NULL,
    scraper_type    TEXT NOT NULL,
    error_message   TEXT DEFAULT '',
    error_type      TEXT DEFAULT 'unknown',
    failed_at       TIMESTAMP DEFAULT NOW()
)

-- Analytics
pageviews (
    id              SERIAL PRIMARY KEY,
    ip_hash         TEXT NOT NULL,
    path            TEXT DEFAULT '/',
    visited_at      TIMESTAMP DEFAULT NOW()
)

-- Salary import history (snapshots)
salary_history (
    id              SERIAL PRIMARY KEY,
    district_name   TEXT NOT NULL,
    school_year     TEXT NOT NULL,
    imported_at     TIMESTAMP DEFAULT NOW(),
    row_count       INTEGER DEFAULT 0,
    pdf_key         TEXT DEFAULT ''
)

-- CBA PDF storage
cba_pdfs (
    md5_key         TEXT PRIMARY KEY,
    pdf_bytes       BYTEA NOT NULL,
    filename        TEXT DEFAULT '',
    district_name   TEXT DEFAULT '',
    uploaded_at     TIMESTAMP DEFAULT NOW()
)
```

### Key Indexes

```sql
idx_jobs_district_active      ON jobs (district, is_active)
idx_jobs_category_active      ON jobs (category, is_active)
idx_jobs_first_seen           ON jobs (first_seen DESC)
idx_scrape_runs_district_time ON scrape_runs (district, run_time DESC)
idx_scrape_runs_success       ON scrape_runs (district, run_time DESC)
                              WHERE errors IS NULL OR errors = ''
```

### `extra_rules` JSONB Keys (in `salary_rules`)

| Key | Example | Purpose |
|-----|---------|---------|
| `experience_to_step` | `[{min:0, max:7, step:0}, ...]` | Band-based step conversion (BVSD, D49) |
| `hard_to_fill_max_experience` | `15` | Override max experience for hard-to-fill roles |
| `longevity_notes` | `"$500 at 15 years"` | Tooltip text |
| `longevity_bonuses` | `[{years:15, amount:500}]` | Longevity table data |
| `further_incentives_notes` | `"..."` | Extra text below salary result |

---

## Scraper System

### Architecture

All scrapers extend `BaseScraper` (`scrapers/base.py`) and implement `fetch_listings() -> list[JobListing]`.

| Scraper | File | Method | % of Districts |
|---------|------|--------|----------------|
| AppliTrack/Frontline | `applitrack.py` | requests + BeautifulSoup | ~70% |
| RedRover K12 | `redrover.py` | Playwright (React SPA) | ~10% |
| SchoolSpring | `schoolspring.py` | requests REST API | ~8% |
| Oracle HCM | `oracle_hcm.py` | Playwright | ~5% |
| Workday | `workday.py` | requests JSON API | ~3% |
| PeopleSoft | `browser_scraper.py` | Playwright | ~2% |
| EdJoin | `edjoin.py` | requests REST API | ~1% |
| Infor/Paradox | `infor_paradox.py` | Preloaded JSON | ~1% |
| Generic HTML | `generic_html.py` | requests + BeautifulSoup | <1% |

### Scrape Cycle

1. APScheduler fires at configured times (default 04:00 + 20:00 UTC)
2. `ScrapeOrchestrator.run()` loads districts from `config/district_registry.yaml`
3. Circuit-broken districts (`needs_repair=True`) are skipped (except up to 2 auto-retries)
4. For each district: instantiate scraper → `fetch_listings()` → title categorization → dedup → upsert
5. `check_anomalies()` runs per-district after scrape
6. Results stored in `scrape_runs` table
7. `ScrapeResult` object cached on `app._last_scrape_result` for dashboard

### AppliTrack Deep Dive

AppliTrack is the most critical scraper. Key implementation details:

- **URL construction**: `{base_url}/jobpostings/Output.asp?all=1` — fetches all jobs at once
- **URL overrides**: `_URL_OVERRIDES` dict for districts whose AppliTrack URL differs from registry
- **Bot detection avoidance**: Browser-like headers (`Accept`, `Sec-Fetch-*`, `User-Agent`)
- **Redirect protection**: `allow_redirects=False` — AppliTrack redirects through `default.aspx` which corrupts the URL. Manual redirect handling only follows to other `Output.asp` URLs.
- **Response validation**: Checks for `VacanciesAreOnThisPage` or `applyFor` markers
- **Two parsing strategies**:
  1. `_TITLE_PATTERN` regex: `<td id='wrapword'>title</td>...JobID: 123` (preferred)
  2. `_APPLY_PATTERN` regex: `applyFor('123','...','Title')` (fallback)
- **Batch extraction**: `_batch_extract_details()` does a single DOM pass to extract locations/dates for all jobs, avoiding per-job traversals that timeout on large districts (170+ jobs)
- **`ScraperBlocked` propagation**: Re-raised before generic `except Exception` to surface 403/429

### Job Deduplication

`job_id = SHA-256(district + title + location)` — URL intentionally excluded so the same job at a different URL isn't duplicated.

### Adding a New District

1. Add entry to `config/district_registry.yaml`:
   ```yaml
   New District Name:
     region: Denver Metro
     city_state: "Denver, CO"
     url: https://jobs.example.com
     scraper: applitrack
   ```
2. Deploy. Auto-scraped on next cycle.

### Adding a New Scraper Type

1. Create `scrapers/new_platform.py` extending `BaseScraper`
2. Implement `fetch_listings() -> list[JobListing]`
3. Register in `scrapers/registry.py`
4. Add test cases in `tests/test_scrapers.py`

---

## Scraper Resilience

### Three-Layer Defense

```
Layer 1: Anomaly Detection (scrape_anomaly.py)
    ├── 3 consecutive zero-job runs → circuit breaker
    ├── >50% drop from 7-day avg → webhook alert
    └── >20% malformed results → degraded status

Layer 2: Circuit Breaker (districts.needs_repair)
    ├── Broken district skipped in future scrape cycles
    ├── Prevents wasting time on known-broken scrapers
    └── Admin can manually clear via Reset button

Layer 3: Self-Healing (scrape_orchestrator.py)
    ├── Each cycle: retry up to 2 broken districts (24h cooldown)
    ├── If jobs found → auto-clear circuit breaker
    └── If still broken → wait another 24h

Layer 4: AI Diagnostics (scraper_diagnostics.py)
    ├── When circuit breaker trips → background thread
    ├── Fetches district URL (first 10KB of HTML)
    ├── Sends HTML + error history to Gemini
    ├── Stores plain-English diagnosis in districts.diagnosis
    ├── Emails admin with diagnosis
    └── Shown in dashboard as blue "Dx" badge
```

### Diagnostic Bot Flow

1. `scrape_anomaly.py` calls `db.set_district_needs_repair(district, True)`
2. Immediately launches `_launch_diagnosis(db, district)` in a daemon thread
3. Thread looks up district URL and scraper type from `districts` table
4. `scraper_diagnostics.diagnose_district()`:
   - `requests.get(district_url)` with browser headers, captures first 10KB
   - Queries last 3 error messages from `scrape_runs`
   - Sends structured prompt to `gemini-2.5-flash`
   - Stores diagnosis: `db.set_district_diagnosis(name, diagnosis_text)`
   - Sends email to `ADMIN_EMAIL` via `utils.sender.send_email()`
5. Diagnosis cleared when `set_district_needs_repair(name, False)` is called (manual reset or self-heal)

### Webhook Alerts

`DISCORD_WEBHOOK_URL` and `SLACK_WEBHOOK_URL` env vars. Fires on anomaly detection. Always logged regardless of webhook config.

---

## Salary Calculator

### Endpoints

| Endpoint | Purpose |
|----------|---------|
| `POST /api/calculate-salary` | Single district salary lookup |
| `GET /api/salary-compare` | Multi-district comparison |
| `POST /api/salary-roi` | ROI calculator (degree upgrade payoff) |
| `POST /api/calculate-lifetime-earnings` | Career earnings projection |

### Calculation Flow

1. **Validate** input via `salary_validator.py` (bounds check)
2. **Load rules** from `salary_rules` table
3. **Cap experience**: `credited_exp = min(experience, max_entry_experience)`
4. **Snapshot** `years_credited = credited_exp` (BEFORE step conversion)
5. **Step-band conversion** (if `experience_to_step` in `extra_rules`)
6. **Lane fallback**: `PhD → MA+90 → MA+60 → MA+45 → MA+30 → MA`
7. **Graduate credit floor match**: picks highest qualifying lane
8. **Salary lookup** from `salary_schedules` table
9. **Add stipends** (NBCT, bilingual, etc.)
10. **Final validation** (sanity bounds: $20K–$200K)

### BVSD Step-Band System

BVSD stores salary rows at step 0–3, not years 0–30. `experience_to_step` bands:
```json
[
  {"min": 0,  "max": 7,   "step": 0},
  {"min": 8,  "max": 14,  "step": 1},
  {"min": 15, "max": 21,  "step": 2},
  {"min": 22, "max": 999, "step": 3}
]
```
No year cap (`max_entry_experience = NULL`). The step conversion IS the cap. `experience_to_step` and `max_entry_experience` are mutually exclusive — never set both.

---

## CBA / Salary Extraction (Hermes)

### Flow

1. Admin uploads PDF to `/api/admin/salary-wizard` or a CBA is found by Artemis
2. PDF stored in `cba_pdfs` table (bytea) + cached to `data/wizard_pdfs/`
3. PDF sent to `gemini-2.5-flash` with structured extraction prompt
4. Gemini returns JSON: school year, lanes, experience rows, salary amounts
5. Response parsed/validated by `gemini_extraction.py`
6. Admin reviews extracted data in salary wizard UI
7. On approval: `replace_salary_schedule()` writes to `salary_schedules` + `salary_rules`

### PDF Serving

Both `/api/admin/salary-wizard/pdf/{key}` and `/api/admin/cba/pdf/{key}` use `StreamingResponse` (not `FileResponse`) to prevent Render 502 timeouts on large files. PDFs are cached to disk after first DB fetch.

### In-Memory Job Tracking

- `_extract_jobs: dict[str, dict]` — Gemini extraction jobs
- `_hunt_jobs: dict[str, dict]` — CBA search jobs
- Both lost on restart/redeploy. Running jobs show as missing after deploy.

---

## Artemis — Bulk PDF Harvester

Standalone package (`artemis/`) for offline bulk CBA/salary PDF discovery. Also used via admin panel.

### Codenames

| Codename | System | Entry Point |
|----------|--------|-------------|
| **Artemis** (Big Dig) | Bulk offline harvester | `python3 -m artemis.main` |
| **Artemis** (Scout) | Admin panel real-time search | `web/services/cba_hunt.py` |

Both share the unified scorer (`artemis/utils/scorer.py`) and threshold (`MIN_DOWNLOAD_SCORE = 400`).

### Sources (7 scrapers)

| Source | File | Method |
|--------|------|--------|
| BoardDocs | `boarddocs.py` | API scrape of meeting documents |
| Diligent | `diligent.py` | Meeting document portal |
| BoardBook | `boardbook.py` | Organization document archive |
| Wayback Machine | `wayback.py` | Internet Archive CDX API |
| DuckDuckGo | `ddg_search.py` | Web search for salary PDFs |
| Direct Crawl | `direct_crawl.py` | District website crawl |
| NCTQ | `nctq.py` | Teacher Contract Database |
| Google (optional) | `google_search.py` | Custom Search API (needs key) |

### Key Config (`artemis/config.py`)

| Setting | Value | Purpose |
|---------|-------|---------|
| `MIN_DOWNLOAD_SCORE` | 400 | Both Big Dig and Scout gate |
| `INSTANT_WIN_SCORE` | 1000 | Stop scraping more sources |
| `GEMINI_SCORE_THRESHOLD` | 400 | Minimum score to send PDF to Gemini |
| `MAX_SESSION_MB` | 5000 | Per-run download budget |
| `MAX_WORKERS` | 3 | Concurrent scrapers |
| `TARGET_YEARS` | 2019–2026 | School years to harvest |

### Vault Structure

```
~/Desktop/OneBoard_Vault/     (Mac dev)
./OneBoard_Vault/             (Render / Linux)
Override: ARTEMIS_VAULT_PATH env var

manifest.csv                  ← all downloaded PDFs logged
{District_Name}/
  boarddocs/                  ← from boarddocs.py
  wayback/                    ← from wayback.py
  direct/                     ← from direct_crawl.py
  ddg/                        ← from ddg_search.py
  google/                     ← from google_search.py
  boardbook/                  ← from boardbook.py
  nctq/                       ← from nctq.py
```

### Running

```bash
python3 -m artemis.main                            # Full run (all districts)
python3 -m artemis.main --district "Denver"         # Single (fuzzy match)
python3 -m artemis.main --scrapers boarddocs nctq   # Specific scrapers
python3 -m artemis.main --dry-run                   # Preview only
```

---

## Email System

### Provider

**Brevo** (formerly Sendinblue) via HTTP API. Wrapper: `utils/sender.py`.

Gmail vars exist in `render.yaml` but are NOT used. Brevo is the active sender.

### Scheduled Jobs (APScheduler)

| Time | Job | Module |
|------|-----|--------|
| 04:00, 20:00 | Scrape all districts | `scrape_orchestrator.py` |
| 07:00 | Daily stats email to admin | `email_cron.py` |
| 08:30 | Subscriber alert digests | `email_cron.py` |

### Email Types

1. **Daily admin stats**: scrape summary, new jobs, failures → `ADMIN_EMAIL`
2. **Subscriber alerts**: new jobs matching preferences → each subscriber
3. **AI diagnostic alerts**: circuit breaker diagnosis → `ADMIN_EMAIL`
4. **Contact form**: user messages → `ADMIN_EMAIL`

### Staging

`STAGING=true` suppresses all outbound email (logged instead).

---

## Admin Dashboard

### Access

All admin pages require `?key=YOUR_ADMIN_KEY` query param.

| Page | URL | JS File |
|------|-----|---------|
| Scrape Health | `/admin/scrape?key=...` | `admin_core.js` |
| Salary Wizard | `/admin/salary-guide?key=...` | `admin_salary.js` |
| Artemis | `/admin?key=...` | `admin_artemis.js` |
| Analytics | `/admin/analytics?key=...` | (inline) |

### Scrape Health Dashboard

Per-district table showing:

| Column | Source |
|--------|--------|
| District name | `district_registry.yaml` |
| Job count | Current scrape result |
| Last new job | `jobs.first_seen` |
| 24h delta | `scrape_runs` (last 24h vs prior 24h) |
| Uptime | Days since last error (or days since first run if no errors) |
| Scraper type | `districts.scraper` |
| Status | Computed from scrape result + intelligence query |

### Status Badges

| Badge | Color | Meaning |
|-------|-------|---------|
| OK | Green | Scraper ran successfully |
| Error | Red | Exception thrown (click for details) |
| Skipped | Orange | Circuit breaker active |
| Stale | Orange | >50% drop from previous run |
| Zero | Red | Returned 0 jobs |
| Silent | Orange | 3 consecutive successful runs with 0 jobs |
| Dx | Blue | AI diagnosis available (click to read) |

### Actions

| Button | Action |
|--------|--------|
| **Reset** | Clears circuit breaker + resets uptime counter |
| **Re-scrape** | Triggers immediate scrape for single district |

---

## API Reference

### Public Endpoints

| Method | Path | Purpose |
|--------|------|---------|
| `GET` | `/api/jobs` | Job listings (filterable by district, category, search) |
| `GET` | `/api/districts` | Active district list |
| `GET` | `/api/positions` | Subscription category definitions |
| `GET` | `/api/salary-districts` | Districts with salary data |
| `GET` | `/api/salary-rules/{district}` | Salary rules for a district |
| `POST` | `/api/calculate-salary` | Single salary calculation |
| `GET` | `/api/salary-compare` | Multi-district salary comparison |
| `POST` | `/api/salary-roi` | ROI calculator |
| `POST` | `/api/calculate-lifetime-earnings` | Lifetime earnings projection |
| `POST` | `/api/subscribers` | Create/update subscriber |
| `GET` | `/api/unsubscribe` | Unsubscribe page |
| `POST` | `/api/contact` | Contact form |
| `POST` | `/api/districts/detect` | Auto-detect district from domain |
| `POST` | `/api/districts/request` | Request a new district |
| `POST` | `/api/preview-alert` | Preview email alert |
| `POST` | `/api/test-alert` | Send test alert email |
| `POST` | `/api/log-time` | Log page view |
| `GET` | `/health` | Health check |

### Admin Endpoints (require `X-Admin-Key` header or `?key=` param)

| Method | Path | Purpose |
|--------|------|---------|
| **Scrape** | | |
| `GET` | `/api/admin/scrape-health` | Quick health check |
| `GET` | `/api/admin/scrape-audit` | Full audit with district health table |
| `GET` | `/api/admin/scrape-status` | Current scrape status |
| `POST` | `/api/admin/trigger-scrape` | Trigger full scrape cycle |
| `POST` | `/api/admin/rescrape` | Re-scrape single district |
| `GET` | `/api/admin/rescrape/{job_id}` | Check rescrape job status |
| `POST` | `/api/admin/dismiss-stale` | Dismiss stale alert |
| `POST` | `/api/admin/dismiss-zero` | Dismiss zero-job alert |
| `POST` | `/api/admin/enable-district` | Re-enable disabled district |
| `POST` | `/api/admin/clear-repair` | Clear circuit breaker |
| `GET` | `/api/admin/scraper-health` | Scraper health summary |
| `GET` | `/api/admin/districts` | All districts (active + inactive) |
| `POST` | `/api/admin/add-district` | Add new district |
| `POST` | `/api/admin/toggle-district` | Enable/disable district |
| **Salary** | | |
| `POST` | `/api/admin/salary-wizard` | Upload PDF for extraction |
| `GET` | `/api/admin/salary-wizard/job/{id}` | Check extraction job status |
| `GET` | `/api/admin/salary-wizard/pdf/{key}` | Serve salary PDF |
| `POST` | `/api/admin/salary-wizard/import` | Import extracted salary data |
| `GET` | `/api/admin/salary-wizard/district/{name}` | District salary detail |
| `POST` | `/api/admin/salary-wizard/rename-district` | Rename district in salary data |
| `PATCH` | `/api/admin/salary-wizard/district/{name}/rules` | Update salary rules |
| `PATCH` | `/api/admin/salary-wizard/district/{name}/rename-lane` | Rename education lane |
| `DELETE` | `/api/admin/salary-wizard/district/{name}` | Delete district salary data |
| `GET` | `/api/admin/salary-history/{name}` | Salary import history |
| `DELETE` | `/api/admin/salary-history/{id}` | Delete history snapshot |
| `POST` | `/api/admin/salary-wizard/verify-override` | Add audit override |
| `DELETE` | `/api/admin/salary-wizard/verify-override` | Remove audit override |
| `GET` | `/api/admin/salary-coverage` | Salary data coverage report |
| `GET` | `/api/admin/salary-source-urls` | Source URLs for all districts |
| `GET` | `/api/admin/proxy-pdf` | Proxy external PDF for preview |
| `PATCH` | `/api/admin/salary-wizard/district/{name}/source-url` | Update source URL |
| `POST` | `/api/admin/salary-districts/{name}/toggle-calc` | Show/hide from calculator |
| **CBA** | | |
| `GET` | `/api/admin/cba/pdf/{key}` | Serve CBA PDF |
| `POST` | `/api/admin/cba/store-pdf` | Store CBA PDF |
| `POST` | `/api/admin/salary-wizard/store-pdf` | Store salary PDF |
| `POST` | `/api/admin/cba-rules-extract` | Extract CBA rules via Gemini |
| **Artemis** | | |
| `POST` | `/api/admin/artemis-run` | Start Artemis hunt for district |
| `GET` | `/api/admin/artemis-log` | Get hunt log |
| `GET` | `/api/admin/artemis-log/{job_id}` | Get specific hunt job |
| `POST` | `/api/admin/artemis-calibrate` | Calibrate scorer on URLs |
| `POST` | `/api/admin/bulk-dig` | Start bulk dig (all districts) |
| `GET` | `/api/admin/bulk-dig/{job_id}` | Check bulk dig status |
| `POST` | `/api/admin/bulk-dig/{job_id}/resume` | Resume interrupted dig |
| `GET` | `/api/admin/interrupted-digs` | List interrupted digs |
| `POST` | `/api/admin/bulk-discover` | Bulk discovery (no download) |
| `GET` | `/api/admin/bulk-discover/{job_id}` | Check bulk discover status |
| **Analytics** | | |
| `GET` | `/api/admin/analytics` | Dashboard analytics |
| `GET` | `/api/admin/subscribers` | Subscriber list |
| `DELETE` | `/api/admin/subscribers/{email}` | Delete subscriber |
| `POST` | `/api/analytics/ask` | AI-powered analytics question |
| `GET` | `/api/analytics/starter-questions` | Suggested questions |
| `GET` | `/api/analytics/*` | Various analytics endpoints |
| `GET` | `/api/admin/trends/*` | Trend analysis endpoints |
| **Email** | | |
| `POST` | `/api/admin/send-stats-email` | Trigger stats email |
| **Data** | | |
| `POST` | `/api/admin/import-salary-data` | Import salary CSV |

---

## Security & Rate Limiting

### Authentication

- Admin endpoints require `ADMIN_API_KEY` via:
  - `X-Admin-Key` header (preferred)
  - `?key=` query param (for browser navigation like PDF links)
- Validated with `secrets.compare_digest()` (timing-safe comparison)

### Rate Limiting

In-memory token bucket middleware, 4 tiers:

| Tier | Routes | Limit |
|------|--------|-------|
| `read` | `/api/jobs`, `/api/districts`, `/api/positions` | 60/min |
| `calc` | `/api/calculate-salary`, `/api/salary-roi`, `/api/salary-compare` | 30/min |
| `write` | `/api/subscribers`, `/api/contact` | 15/min |
| `sensitive` | `/api/preview-alert`, `/api/test-alert` | 5/min |

### Real IP Behind Proxy

Render proxy obscures client IP. Always use:
```python
ip = request.headers.get("x-forwarded-for", "").split(",")[0].strip() or request.client.host
```

### Security Headers

All responses include: `Content-Security-Policy`, `Strict-Transport-Security`, `X-Frame-Options`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: strict-origin-when-cross-origin`.

### SQL Injection Prevention

All queries use parameterized statements (`%s` placeholders). f-strings only interpolate SQL structure (column names, keywords), never user values.

### XSS Prevention

- Frontend `esc()` escapes all 5 HTML special chars (`& < > " '`)
- `escapeHTML()` in public JS uses `textContent`/`innerHTML`
- Jinja2 auto-escaping on all templates

### Input Sanitization

- Contact form: `html.escape()` before email body
- PDF keys: hex-only validation (`[0-9a-f]{32}`)
- District names: validated against DB entries
- Pydantic models on all public endpoints with size limits, email format checks, enum constraints

### SSRF Protection

`/api/admin/proxy-pdf` validates scheme (http/https only), resolves hostname, blocks private IPs / loopback / link-local / multicast.

### Error Handling

Public endpoints return generic error messages. Admin endpoints include exception details for debugging. All errors logged server-side.

---

## Testing

```bash
python3 -m pytest tests/ -q          # All 1,902 tests (~60s)
python3 -m pytest tests/ -v          # Verbose
python3 -m pytest tests/test_scrapers.py -v   # Specific file
```

### Test Coverage Map

| Test File | Coverage Area | Tests |
|-----------|--------------|-------|
| `test_scrapers.py` | HTML parsing for all 9 ATS platforms | ~300 |
| `test_app_routes.py` | 33 routes, admin key protection, salary calc | ~400 |
| `test_salary_wizard.py` | Import, rename, audit, history, overrides | ~200 |
| `test_scrape_orchestrator.py` | Dedup, upsert, fan-out logic | ~100 |
| `test_email_services.py` | Email generation, subscriber matching | ~100 |
| `test_salary_validator.py` | Sanity bound checks | ~50 |
| `test_salary_utils.py` | Step-band, lane sort, filename parsing | ~100 |
| `test_artemis_main.py` | Orchestrator, fuzzy match | ~150 |
| `test_artemis_scrapers.py` | All 7 Artemis source scrapers | ~150 |
| `test_oracle_hcm.py` | Oracle HCM scraper | ~30 |
| `test_app_helpers.py` | App helper functions | ~50 |
| `test_api_endpoints.py` | API integration tests | ~60 |

### Coverage Gaps

- Gemini extraction: ~5% (hard to test without API)
- `resolve_floor_match_lane()`: requires live DB
- Scraper diagnostics: new, no tests yet
- Self-healing orchestrator flow: no integration test

---

## Deployment & Operations

### Deploy Process

1. Push to `main` branch
2. Render auto-deploys (Docker build, ~3 min)
3. Brief 502 during restart (~30-60s)
4. Health check passes → traffic routes to new instance
5. `_create_tables()` runs on startup (safe migrations)

### Staging

1. Push to `staging` branch → deploys to `school-jobs-staging.onrender.com`
2. `STAGING=true`: emails suppressed (logged instead)
3. `RUN_SCRAPER=false`: no cron scrapes (trigger manually from admin)
4. Verify, then merge `staging` → `main`

### Render Shell Access

```bash
# In Render dashboard → Shell tab
python3 -m artemis.main                    # Run Artemis
python3 scripts/tag_districts.py           # Tag districts
python3 -c "from storage.postgres_db import PostgresDB; db = PostgresDB(); print(db.get_districts())"
```

### Monitoring Checklist

- [ ] Check `/admin/scrape?key=...` after each scrape cycle
- [ ] Watch for orange/red badges
- [ ] Click blue "Dx" badges to read AI diagnoses
- [ ] Check Render dashboard → Events for deploy failures
- [ ] Check Render dashboard → Logs for runtime errors
- [ ] Monitor Brevo dashboard for email delivery rates

---

## Environment Variables

### Required

| Variable | Purpose |
|----------|---------|
| `DATABASE_URL` | PostgreSQL connection string |
| `ADMIN_API_KEY` | Admin endpoint authentication |
| `GOOGLE_API_KEY` | Gemini API (extraction, diagnostics, analytics Ask) |
| `BREVO_API_KEY` | Transactional email via Brevo |
| `ADMIN_EMAIL` | Receives stats emails + diagnostic alerts |
| `BASE_URL` | `https://oneboardk12.com` (prod) or `http://localhost:8000` (dev) |

### Production Only

| Variable | Purpose |
|----------|---------|
| `RUN_SCRAPER` | `true` to enable APScheduler cron |
| `SCRAPE_TIMES` | Comma-separated 24h times (default `04:00,20:00`) |

### Optional

| Variable | Purpose |
|----------|---------|
| `DISCORD_WEBHOOK_URL` | Anomaly alerts to Discord |
| `SLACK_WEBHOOK_URL` | Anomaly alerts to Slack |
| `KOFI_PAGE_ID` | Ko-fi donation widget |
| `EMAIL_PHYSICAL_ADDRESS` | CAN-SPAM footer address |
| `ARTEMIS_VAULT_PATH` | Override vault directory |
| `STAGING` | `true` to suppress emails + mark as staging |

---

## Known Issues & Gotchas

1. **`app.py` is ~1,650 lines**: Still contains public pages, scrape triggers, salary calculator, rate limiting. Further extraction possible but not urgent.

2. **In-memory job tracking**: `_extract_jobs` and `_hunt_jobs` are plain dicts. Lost on restart/redeploy. Running extraction jobs vanish after deploy.

3. **Single Gemini key**: Used by salary extraction, CBA extraction, analytics Ask, AND scraper diagnostics. If rate-limited or rotated, all four break.

4. **`experience_to_step` vs `max_entry_experience`**: Mutually exclusive. BVSD uses step-band (no year cap). Most districts use year cap. Never set both.

5. **`years_credited` must be snapshotted BEFORE `_apply_experience_to_step()`**: The function returns a step number, not years. The note string must use the pre-conversion value.

6. **PostgreSQL regex in SQL**: Use raw strings (`r"""`) for any SQL containing `\d`, `\+`, etc. to avoid Python deprecation warnings.

7. **PDF serving uses StreamingResponse**: `FileResponse` caused 502 timeouts on Render for large PDFs. Both endpoints now stream via `io.BytesIO`.

8. **No persistent disk on Render**: `data/wizard_pdfs/` is ephemeral. PDFs are stored in DB (`cba_pdfs` table) and re-cached on demand.

9. **Deploy causes brief 502**: Render restarts the app during deploy. Health check fails once, then recovers. Normal behavior.

10. **Free DB limits**: 1GB PostgreSQL on Render free tier. Monitor usage in Render dashboard.

11. **Playwright browser memory**: PeopleSoft/Oracle HCM/RedRover scrapers share one Chromium instance. Memory-intensive — can cause OOM on Render starter plan if too many Playwright scrapers run simultaneously.

---

## Runbooks

### Scraper returning 0 jobs

1. Check admin dashboard → is it circuit-broken (orange "Skipped" badge)?
2. If yes, click blue "Dx" badge for AI diagnosis
3. Try manual re-scrape (🔄 button) to test
4. If still failing: check the district's URL manually in browser
5. Common causes: site redesign, bot detection, URL change, ATS migration
6. Fix the scraper code, deploy, click "Reset" to clear circuit breaker

### Site returning 502

1. Check Render dashboard → Events tab
2. If during deploy: wait 60s, it should recover
3. If persistent: check Logs tab for crash stacktrace
4. Common causes: OOM (too many Playwright scrapers), startup error, DB connection failure
5. Try manual restart from Render dashboard

### Salary calculator showing wrong values

1. Check `salary_schedules` table for the district/year/lane
2. Check `salary_rules` for `max_entry_experience`, `stipends`, `extra_rules`
3. Use `/api/calculate-salary` directly with curl to test
4. Check if `experience_to_step` is set (step-band vs year-based)

### Adding salary data for a new district

1. Go to admin → Salary tab
2. Upload the salary schedule PDF
3. Gemini extracts the grid → review and approve
4. Or: import via `scripts/import_salary_data.py` with a CSV

### Resetting a circuit-broken district

1. Admin dashboard → find district → click "Reset" button
2. Or via API: `POST /api/admin/clear-repair` with `{"district": "Name"}`
3. District will be included in next scrape cycle
4. Uptime counter resets to 0

### Running Artemis manually

```bash
# On Render shell:
python3 scripts/tag_districts.py && python3 -m artemis.main

# Single district:
python3 -m artemis.main --district "Denver"

# Dry run:
python3 -m artemis.main --dry-run
```

### Checking interrupted bulk digs

```bash
curl -H "X-Admin-Key: YOUR_KEY" https://oneboardk12.com/api/admin/interrupted-digs
```

Resume via admin panel or:
```bash
curl -X POST -H "X-Admin-Key: YOUR_KEY" https://oneboardk12.com/api/admin/bulk-dig/{job_id}/resume
```
