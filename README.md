# OneBoard K12

Colorado-Front-Range K-12 salary intelligence and job board. Tracks 50+ Colorado districts (with partial coverage in Boston Metro and Chicago Suburbs); the salary calculator covers ~24 Colorado districts and is expanding. Features include salary comparison, email alerts, and multi-platform ATS integration.

**Production**: [oneboardk12.com](https://oneboardk12.com)

---

## ⚡ The Greek Fleet — Internal Codenames

These names are used throughout the codebase and in Claude conversations. When referencing these systems, use the codename.

| Codename | What It Is | Key Files |
|----------|-----------|-----------|
| **Artemis** | Salary/CBA document hunter — 6 scrapers (BoardDocs, Diligent, BoardBook, Wayback, DDG, direct crawl, NCTQ) with Finalsite/Edlio CMS support, LLM-assisted scoring, and Playwright rendering. Covers 2019–2026. 410+ PDFs across 41 Colorado districts. | `artemis/` (bulk offline scraper) · `web/services/cba_hunt.py` (real-time hunt) |
| **Hermes** | AI document processor — sends PDFs to Gemini, extracts structured salary schedule data and CBA metadata | `web/routes/gemini.py` · `web/services/gemini_extraction.py` |
| **Athena** | Salary calculator UI — multi-step wizard, district comparison, ROI calculator | `web/static/salary_calculator.js` · `web/templates/salary_calculator.html` · `web/app.py` `/api/calculate-salary` |

### Artemis — Bulk PDF Vault Structure

When Artemis runs offline (the `artemis/` package), it writes to:

```
~/Desktop/OneBoard_Vault/
├── manifest.csv                          ← every downloaded file + SHA-256 hash
├── error.log                             ← every failure with timestamp
├── reorg.py                              ← organizes PDFs into year folders
│
├── Cherry_Creek_Schools/
│   ├── direct/                           ← raw downloads from direct_crawl.py
│   │   ├── direct_unknown_{uuid}.pdf     ← Finalsite resource-manager PDFs
│   │   └── ...
│   ├── boarddocs/                        ← from boarddocs.py
│   ├── nctq/                             ← from nctq.py
│   ├── 2024-2025/                        ← organized by reorg.py
│   │   ├── salary__Certified_Salary_Schedule.pdf
│   │   └── cba__Negotiated_Agreement.pdf
│   └── 2025-2026/
│       └── salary__Certified_Salary_Schedule.pdf
│
├── Jeffco_Public_Schools/
│   └── ...
└── Douglas_County_SD/
    └── ...
```

**File naming:** `{source}_{YYYY-MM-DD}_{sanitized_original_name}.pdf`
- `source` → `boarddocs` | `diligent` | `boardbook` | `wayback` | `ddg` | `direct` | `nctq` | `google`
- `date` → ISO date if known from meeting date or Wayback timestamp; `unknown` otherwise
- `sanitized_name` → URL-decoded (`%20` → `_`), special chars stripped, truncated to 80 chars
- Finalsite PDFs use UUID filenames (`direct_unknown_{uuid}.pdf`) — `reorg.py` reads PDF content to classify and organize them

**Vault organization:** Run `python3 reorg.py --dry-run` to preview, `python3 reorg.py` to copy PDFs into `{district}/{year}/` folders with `salary__` or `cba__` prefixes.

### Running Artemis

```bash
# Full run — all 41 districts, 8 scrapers (30–60 min)
python3 scripts/tag_districts.py && python3 -m artemis.main

# Single district — fuzzy matching (no exact names needed)
python3 -m artemis.main --district "Denver"
python3 -m artemis.main --district "Adams 12"        # → Adams 12 Five Star
python3 -m artemis.main --district "Doug County"     # → Douglas County SD

# Specific scrapers only
python3 -m artemis.main --scrapers boarddocs wayback nctq

# NCTQ only — fast, 5 districts with public salary schedules + CBAs
python3 -m artemis.main --scrapers nctq

# Dry run — show what would be scraped
python3 -m artemis.main --dry-run
```

**Coverage:** School years 2019-20 through 2025-26 (7 years). Set by `TARGET_YEARS` in `artemis/config.py`.

**Scrapers:** boarddocs, diligent, boardbook, wayback, ddg, direct, nctq.

### Artemis — Scoring & CMS Intelligence

The unified scorer (`artemis/utils/scorer.py`) uses a three-tier system to separate salary/CBA documents from noise:

| Tier | Signal | Example |
|------|--------|---------|
| **Relevance gate** | Must contain salary/CBA keyword | "salary", "negotiated", "teacher", "cba" |
| **URL tier** | Path keywords + year match | `/salary-schedules/2025-26-Licensed.pdf` → +600 |
| **Rich tier** | Link text, title, snippet | "2025-2026 Certified Salary Schedule" → +715 |

**Kill switches** prevent false positives: bell schedules, job descriptions, yearbooks, handbooks, etc.

**LLM scorer** (`artemis/utils/llm_scorer.py`): Optional Gemini sidecar reviews borderline candidates (score 150-249). Costs ~$0.01/district. Correctly rejects "Salary Calculator" links and "Climate Survey" PDFs while promoting "Initial Teacher Placement Schedule."

**CMS detection** in the direct scraper:

| CMS | Detection | How PDFs are found |
|-----|-----------|-------------------|
| **Finalsite** | `/fs/resource-manager/view/{uuid}` in href | UUID links detected as PDFs, scored by link text (opaque URL) |
| **Edlio/SharpSchool** | CDN hostname in page HTML | Probes 19 known salary subdirectories on CDN directly |
| **BoardDocs** | `go.boarddocs.com` URL in CSV | Dedicated scraper fetches meeting attachments |
| **Schoolblocks** | Standard HTML | 3-tier crawl finds links normally |

**District HR URLs** (`hr_salary_url` column in CSV): When set, the direct scraper starts from the HR/salary page instead of the homepage — faster and more precise. 25+ of 41 districts have verified HR URLs.

---

## 📐 Architecture Overview

```
┌─────────────┐
│   Browser   │
└──────┬──────┘
       │ HTTPS
       ▼
┌─────────────────────────────────────────────────┐
│           FastAPI Web Server (app.py)           │
│  ┌──────────┬──────────┬──────────┬──────────┐ │
│  │  Jobs    │Subscribers│ Salary  │  Admin  │ │
│  │  API     │   API    │Calculator│  Panel  │ │
│  └──────────┴──────────┴──────────┴──────────┘ │
└────────────┬────────────────────────┬───────────┘
             │                        │
             ▼                        ▼
    ┌────────────────┐      ┌────────────────┐
    │   PostgreSQL   │      │    Scrapers    │
    │   Database     │◄─────│   (Playwright  │
    │                │      │    + Requests) │
    └────────────────┘      └────────────────┘
             │                        │
             ▼                        ▼
    ┌────────────────┐      ┌────────────────┐
    │  Email Service │      │  ATS Platforms │
    │    (Brevo)     │      │   (8+ systems) │
    └────────────────┘      └────────────────┘
```

---

## 🗂️ Project Structure

```
school-jobs-direct/
├── artemis/                         # Bulk PDF harvester (Artemis)
│   ├── main.py                      # CLI entry point + orchestrator
│   ├── config.py                    # Scoring thresholds, target years
│   ├── utils/
│   │   ├── scorer.py                # Unified PDF relevance scorer (3-tier + kill switches)
│   │   ├── llm_scorer.py            # Gemini LLM sidecar for borderline candidates
│   │   ├── downloader.py            # PDF download + retry + SSL fallback
│   │   └── manifest.py              # Vault manifest CSV management
│   └── scrapers/                    # 7 source scrapers
│       ├── direct_crawl.py          # District website crawler (Finalsite, Edlio, Playwright)
│       ├── boarddocs.py             # BoardDocs meeting attachments
│       ├── boardbook.py             # BoardBook portal scraper
│       ├── nctq.py                  # NCTQ Teacher Contract Database
│       ├── ddg_search.py            # DuckDuckGo search
│       ├── diligent.py              # Diligent board portal scraper
│       └── wayback.py               # Wayback Machine historical PDFs
│
├── config/
│   ├── district_registry.yaml       # District definitions
│   ├── job_titles.txt               # Title matching patterns + exclusions
│   ├── positions.json               # Subscription categories
│   └── scraper_config.yaml          # Scraper timeouts/thresholds
│
├── data/
│   ├── colorado_districts.csv       # District registry for Artemis
│   ├── *_salary_schedule.csv        # District salary grids
│   └── salary_rules.csv             # Experience caps, stipends
│
├── scrapers/
│   ├── base.py                      # Base scraper class
│   ├── registry.py                  # Scraper factory
│   ├── applitrack.py                # Frontline/Applitrack
│   ├── redrover.py                  # RedRover K12 (Playwright)
│   ├── schoolspring.py              # PowerSchool SchoolSpring
│   ├── oracle_hcm.py               # Oracle HCM (Playwright)
│   ├── workday.py                   # Workday ATS
│   └── ...
│
├── scripts/
│   ├── import_salary_data.py        # CSV → PostgreSQL import
│   ├── import_all_salaries.py       # Batch import script
│   └── tag_districts.py             # Tag districts before Artemis run
│
├── storage/
│   ├── postgres_db.py               # Database layer (~4,100 lines)
│   └── models.py                    # JobListing dataclass
│
├── utils/
│   ├── config_loader.py             # YAML config parser
│   ├── text_match.py                # Job title categorization
│   └── sender.py                    # Brevo API email wrapper
│
├── web/
│   ├── app.py                       # FastAPI wiring (~300 lines)
│   ├── lifecycle.py                 # Background jobs, startup/shutdown, district seeding
│   ├── middleware.py                # Rate limiting, redirects, security headers, pageviews
│   ├── auth.py                      # Admin authentication (timing-safe)
│   ├── cache.py                     # In-memory response cache
│   ├── routes/
│   │   ├── public.py                # Homepage, salary calc page, sitemap, SEO
│   │   ├── admin.py                 # Admin dashboard, stats, scrape test
│   │   ├── jobs.py                  # Job board + district API
│   │   ├── artemis.py               # Artemis admin (hunt, dig, resume)
│   │   ├── salary.py                # Salary calc API (Pydantic validated)
│   │   ├── salary_wizard.py         # Salary wizard admin CRUD
│   │   ├── scrape_audit.py          # Scrape audit admin routes
│   │   ├── subscribers.py           # Subscriber CRUD, contact form
│   │   ├── analytics.py             # Analytics API
│   │   ├── reports.py               # State of Metro + custom reports (HTML/PDF)
│   │   └── gemini.py                # Gemini extraction endpoints
│   ├── utils/
│   │   ├── text.py                  # Title cleaning, date validation, serialization
│   │   ├── email_html.py            # Branded email template builder
│   │   └── salary_names.py          # District name aliases, lane normalization
│   ├── services/
│   │   ├── cba_hunt.py              # CBA PDF search (Bing + DDG + BoardDocs)
│   │   ├── email_cron.py            # Scheduled email jobs
│   │   ├── email_service.py         # Digest + subscriber alerts via Brevo
│   │   ├── gemini_extraction.py     # PDF → salary grid via Gemini
│   │   ├── job_tracker.py           # Hybrid in-memory + Postgres job tracker
│   │   ├── salary_validator.py      # Salary sanity checks
│   │   ├── scrape_anomaly.py        # Anomaly detection + circuit breaker
│   │   ├── scraper_diagnostics.py   # AI diagnosis for broken scrapers (Gemini)
│   │   ├── task_resumption.py       # Bulk dig resume across redeploys
│   │   └── scrape_orchestrator.py   # Fan-out scrape + upsert + self-healing
│   ├── static/
│   │   ├── app.js                   # Job board frontend
│   │   ├── style.css                # Global styles
│   │   ├── salary_calculator.js     # Salary wizard UI
│   │   ├── admin_core.js            # Scrape health dashboard
│   │   ├── admin_salary.js          # Salary wizard admin
│   │   └── admin_artemis.js         # Artemis admin panel JS
│   └── templates/
│       ├── index.html               # Main job board
│       ├── salary_calculator.html   # Salary comparison wizard
│       ├── admin_dashboard.html     # Admin panel
│       └── ...
│
├── tests/                           # 2,143 pytest tests
├── migrations/                      # Alembic database migrations
├── Dockerfile                       # Production container
├── render.yaml                      # Render.com deployment
├── requirements.txt                 # Python dependencies
├── alembic.ini                      # Alembic configuration
└── CLAUDE.md                        # Architecture guide for Claude
```

---

## 🔄 Data Flow

### 1. Job Scraping Pipeline

```
District Registry (YAML)
    ↓
Scraper Factory (registry.py)
    ↓
Platform-Specific Scraper (applitrack, redrover, etc.)
    ↓
Raw Job Listings (JobListing objects)
    ↓
Exclusion Filtering (word-boundary regex; allowlist override)
    ↓
title_categorizations Cache Lookup (replayable: matched_pattern, decided_by_section, config_section_hash)
    ↓
Regex Categorization (Phase 0 overrides → Phase 1/2/3 priority order)
    ↓
Gemini Fallback for regex-misses (batched per district, capped per month)
    ↓
Database Upsert (postgres_db.py)
    ↓
Job Deduplication (by job_id hash)
```

**Categorization tooling:**
- `scripts/diff_categorization.py` — preview pattern changes against historical titles before merging.
- `scripts/llm_categorization_monitor.py` — weekly Gemini QA pass on cached decisions; mismatches flag the review queue and Slack.
- `tests/test_categorization_invariants.py` — invariants (allowlist coupling, must-classify, must-exclude) that fail loudly when a pattern change regresses.
- Admin dashboard "Recent Wins" tab (under Excluded Jobs) — skim what just started passing the bouncer.

See **CLAUDE.md → Job Categorization** for the full architecture.

### 2. Salary Calculator Pipeline

```
User Input (district, experience, education lane)
    ↓
Validation (salary_validator.py)
    ↓
Experience Cap Application (salary_rules table)
    ↓
Lane Fallback Logic (PhD → MA+60 → MA+45 ...)
    ↓
Base Salary Lookup (salary_schedules table)
    ↓
Stipend Addition (NBCT, etc.)
    ↓
Final Validation (sanity bounds)
    ↓
Return to User
```

### 3. Email Alert Pipeline

```
Daily Scrape Completion
    ↓
New Jobs Detected (via last_seen timestamp)
    ↓
Subscriber Query (active subscribers only)
    ↓
Job-to-Subscriber Matching (positions, districts, categories)
    ↓
HTML Email Generation (email_report_builder.py)
    ↓
Brevo Transactional API Send (utils/sender.py)
    ↓
Mark Jobs as Notified (notified = true)
```

### 4. Scraper Resilience Pipeline

```
Scrape Completes
    ↓
Anomaly Detection (scrape_anomaly.py)
    ├── 3 consecutive zeros → Circuit breaker trips
    │       ↓
    │   AI Diagnosis (scraper_diagnostics.py)
    │       ├── Fetch district URL (capture HTML)
    │       ├── Send HTML + errors to Gemini
    │       ├── Store diagnosis in districts table
    │       └── Email admin with diagnosis
    │
    ├── >50% drop from 7-day avg → Webhook alert
    └── >20% malformed → Degraded status

Next Scrape Cycle
    ↓
Self-Healing Check (scrape_orchestrator.py)
    ├── Up to 2 circuit-broken districts retried (24h cooldown)
    ├── If jobs found → auto-clear circuit breaker
    └── If still broken → wait another 24h
```

---

## 🚀 Quick Start

### Prerequisites
- Python 3.11+
- PostgreSQL 14+
- Playwright (for browser-based scrapers)

### 1. Clone & Install

```bash
git clone https://github.com/yourusername/school-jobs-direct
cd school-jobs-direct

# Install Python dependencies
pip install -r requirements.txt

# Install Playwright browsers
playwright install chromium
```

### 2. Database Setup

```sql
-- Create database (tables auto-created on first startup via _create_tables())
CREATE DATABASE schooljobs;
```

### 3. Environment Configuration

```bash
# Copy environment template
cp .env.example .env

# Edit .env with your values
nano .env
```

Required variables:
- `DATABASE_URL` - PostgreSQL connection string
- `BREVO_API_KEY` - Brevo API key for transactional email
- `ADMIN_API_KEY` - Secure random key for admin endpoints
- `GOOGLE_API_KEY` - Gemini API key (salary extraction + scraper diagnostics)
- `ADMIN_EMAIL` - Receives daily stats + diagnostic alerts
- `BASE_URL` - `https://oneboardk12.com` in prod, `http://localhost:8000` locally

Optional variables:
- `RUN_SCRAPER` - Set `true` to enable APScheduler scrape cron
- `SCRAPE_TIMES` - Comma-separated 24h times, e.g. `04:00,20:00`
- `DISCORD_WEBHOOK_URL` - Anomaly alerts to Discord
- `SLACK_WEBHOOK_URL` - Anomaly alerts to Slack
- `STAGING` - Set `true` to suppress outbound emails **and Slack**. Do NOT set on prod.
- `SLACK_WEBHOOK_URL` - **Required on prod** — dead-man's switch, anomaly alerts, personal job alerts all silently no-op without it.

### 4. Import Salary Data

```bash
# Import all district salary schedules
DATABASE_URL="your-db-url" python3 scripts/import_all_salaries.py
```

### 5. Run Locally

```bash
# Start server
uvicorn web.app:app --reload --host 0.0.0.0 --port 8000

# Visit http://localhost:8000
```

---

## 📊 Database Schema

### Core Tables

```sql
-- Job listings (scraped data)
CREATE TABLE jobs (
    job_id TEXT PRIMARY KEY,
    district TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    category TEXT,
    location TEXT,
    posted_date TEXT,
    closing_date TEXT,
    description_snippet TEXT,
    first_seen TIMESTAMP DEFAULT NOW(),
    last_seen TIMESTAMP DEFAULT NOW(),
    notified BOOLEAN DEFAULT FALSE
);

-- Salary schedules (CSV imports)
CREATE TABLE salary_schedules (
    id SERIAL PRIMARY KEY,
    district_name TEXT NOT NULL,
    school_year TEXT NOT NULL,
    experience_years INTEGER NOT NULL,
    education_lane TEXT NOT NULL,
    salary_amount INTEGER NOT NULL,
    UNIQUE(district_name, school_year, experience_years, education_lane)
);

-- Salary rules (experience caps, stipends)
CREATE TABLE salary_rules (
    district_name TEXT PRIMARY KEY,
    school_year TEXT NOT NULL,
    max_entry_experience INTEGER,
    stipends JSONB,  -- {"nbct": 3000, "bilingual": 1500}
    notes TEXT
);

-- Email subscribers
CREATE TABLE subscribers (
    id SERIAL PRIMARY KEY,
    email TEXT UNIQUE NOT NULL,
    positions JSONB NOT NULL,  -- ["elementary", "math"]
    districts JSONB,            -- ["Denver", "Aurora"]
    categories JSONB,           -- ["teacher", "principal"]
    created_at TIMESTAMP DEFAULT NOW(),
    is_active BOOLEAN DEFAULT TRUE
);

-- Page views (analytics)
CREATE TABLE pageviews (
    id SERIAL PRIMARY KEY,
    ip_hash TEXT NOT NULL,
    visited_at TIMESTAMP DEFAULT NOW()
);

-- Districts (configuration + health)
CREATE TABLE districts (
    name TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    scraper TEXT NOT NULL,
    region TEXT,
    city_state TEXT,
    is_active BOOLEAN DEFAULT TRUE,
    needs_repair BOOLEAN DEFAULT FALSE,   -- circuit breaker flag
    diagnosis TEXT DEFAULT '',             -- AI diagnosis from Gemini
    diagnosed_at TIMESTAMP                -- when diagnosis was generated
);

-- Scrape run history (anomaly detection + uptime tracking)
CREATE TABLE scrape_runs (
    id SERIAL PRIMARY KEY,
    district TEXT NOT NULL,
    jobs_found INTEGER DEFAULT 0,
    new_jobs INTEGER DEFAULT 0,
    removed_jobs INTEGER DEFAULT 0,
    errors TEXT DEFAULT '',
    duration_seconds FLOAT DEFAULT 0,
    status TEXT DEFAULT 'success',         -- success, anomaly, degraded
    run_time TIMESTAMP DEFAULT NOW()
);
```

---

## 🧪 Testing

```bash
# Run full test suite (2,143 tests)
python3 -m pytest tests/ -q

# Run specific test file
python3 -m pytest tests/test_scrapers.py -v

# Test salary calculator endpoint
curl -X POST http://localhost:8000/api/calculate-salary \
  -H "Content-Type: application/json" \
  -d '{"district":"Denver Public Schools","experience":5,"lane":"MA","nbct":false}'
```

---

## 🔐 Security

- **Authentication**: Admin endpoints require `ADMIN_API_KEY` via `X-Admin-Key` header (timing-safe `secrets.compare_digest()`)
- **Rate Limiting**: 4-tier in-memory token bucket — `read` 60/min, `calc` 30/min, `write` 15/min, `sensitive` 5/min
- **Security Headers**: `Content-Security-Policy`, `Strict-Transport-Security`, `X-Frame-Options`, `X-Content-Type-Options: nosniff`, `Referrer-Policy`
- **HTTPS Enforced**: Automatic redirect in production
- **SQL Injection**: 100% parameterized queries throughout
- **XSS Prevention**: `esc()` escapes all 5 HTML special chars; Jinja2 auto-escaping on templates
- **SSRF Protection**: URL proxy validates scheme, resolves hostname, blocks private/loopback IPs
- **Input Validation**: Pydantic models with size limits, email format checks, enum constraints on all public endpoints
- **File Uploads**: PDF type validation (extension + magic bytes), 20MB size limit, disk space check
- **Error Handling**: Public endpoints return generic messages; admin endpoints include details for debugging
- **Real IP**: Uses `X-Forwarded-For` header behind Render proxy

---

## 📈 Monitoring

### Public Pages
- **Job Board** (`/`) — SPA with Browse Jobs, Email Alerts, FAQ, Contact, Our Data, Privacy views
- **Salary Calculator** (`/salary-calculator`) — step-and-lane lookup, district comparison, ROI, lifetime earnings, NBCT calculator
- **Our Data** (`/#data`) — coverage map, methodology, report descriptions. Stats pulled live from `/api/data-coverage`

### Admin Dashboard
- **Scrape Health**: `/admin/scrape?key=YOUR_KEY` — per-district health table with job counts, uptime, error/diagnosis modals, reset/rescrape buttons
- **Analytics & Reports**: `/admin/analytics?key=YOUR_KEY` — Salary Trends tab (longitudinal + metro salary), Job Trends tab (metro jobs + legacy PDF), Site Analytics tab (traffic/visitors)
- **Salary Wizard**: `/admin/salary?key=YOUR_KEY` — PDF upload, Gemini extraction, salary schedule import. Non-destructive UPSERT, auto-aliasing, status preservation, percentage stipends, no-CBA district handling. See [Data Cleaning Guide](/admin/salary-guide) for workflow.

### Scrape Health Badges
| Badge | Meaning |
|-------|---------|
| **OK** (green) | Scraper ran successfully |
| **Error** (red) | Scraper threw an exception (click for details) |
| **Skipped** (orange) | Circuit breaker active — district skipped |
| **Stale** (orange) | >50% drop from previous run |
| **Zero** (red) | Returned 0 jobs |
| **Silent** (orange) | 3 consecutive successful runs with 0 jobs |
| **Dx** (blue) | AI diagnosis available (click to read) |

### Daily Audit Emails
Sent to `ADMIN_EMAIL` daily with:
- Scrape success/failure counts
- New jobs found per district
- Excluded jobs report
- Staleness alerts (>50% job drop)
- Auto-disabled districts

### Dead-man's switch

`scripts/deadmans_switch.py` runs as a **separate Render Cron Job**
(hourly), independent of the web process. It alerts to
`SLACK_WEBHOOK_URL` when `/health` is unreachable or `scrape_runs`
hasn't advanced in 20 hours. Silent on success. Must be wired up
manually in the Render dashboard — setup steps in `TROUBLESHOOTING.md`.

### AI Diagnostic Alerts
Sent to `ADMIN_EMAIL` when a circuit breaker trips:
- District name, URL, scraper type
- Gemini-generated diagnosis (2-3 sentences)
- Explains likely cause: site changes, bot detection, URL redirects, platform migration

---

## 🛠️ Supported ATS Platforms

| Platform | Type | Districts | Notes |
|----------|------|-----------|-------|
| Applitrack/Frontline | REST API | 70%+ | Most common K-12 system |
| RedRover K12 | SPA (Playwright) | 10% | React-based, requires browser |
| SchoolSpring | REST API | 8% | PowerSchool acquisition |
| Oracle HCM | SPA (Playwright) | 5% | Large urban districts |
| Workday | JSON API | 3% | Fortune 500 districts |
| PeopleSoft | SPA (Playwright) | 2% | Legacy Oracle system |
| EdJoin | REST API | 1% | California-specific |
| Infor/Paradox | Preloaded JSON | 1% | Modern ATS |

---

## 🚢 Deployment (Render.com)

1. Push to GitHub
2. Connect to Render via Blueprint (`render.yaml`)
3. Set environment variables in dashboard
4. Deploys automatically on git push

**Render Resources**:
- Web Service: Starter ($7/mo)
- PostgreSQL: Free tier (1GB)
- Docker runtime

---

## 🤝 Contributing

### Adding a New District

1. Edit `config/district_registry.yaml`:
   ```yaml
   New District Name:
     region: Denver Metro
     city_state: "Denver, CO"
     url: https://jobs.example.com
     scraper: applitrack
   ```

2. Deploy (auto-scraped on next run)

### Adding a New ATS Platform

1. Create `scrapers/platform_name.py` extending `BaseScraper`
2. Implement `fetch_listings() -> List[JobListing]`
3. Register in `scrapers/registry.py`
4. Test with `scrape-test` endpoint

---

## 📝 License

Proprietary - All Rights Reserved

---

## 📞 Support

- **Issues**: GitHub Issues
- **Email**: support@oneboardk12.com
- **Documentation**: This README + inline code comments

---

## 🔄 Recent Updates

- **Mar 28 2026**: Full modular refactor — app.py 1,650 → 300 lines. Extracted to `web/lifecycle.py`, `web/middleware.py`, `web/routes/public.py`, `web/routes/admin.py`. Alembic migrations, CI/CD with Postgres, `_create_tables()` split into 3 methods.
- **Mar 28 2026**: White-box security audit — Pydantic on salary endpoints, rate limiter XFF hardening, Gemini bounds checks, generic error messages, scrape error recording, browser crash cascade fix.
- **Mar 28 2026**: Scraper hardening — PeopleSoft 3-retry with fresh contexts + 60s polling, SchoolSpring selector cap, route handler safety, daemon thread cleanup.
- **Mar 28 2026**: Visitor cookie tracking (`ob_vid`) with return visitor analytics + visit frequency breakdown.
- **Mar 28 2026**: Email scoped to Colorado districts, template matched to site branding, `credited_experience` bug fixed.
- **Mar 22 2026**: Security hardening — CSP header, `esc()` single-quote escaping, error info leakage fix, unprotected admin endpoint fix
- **Mar 22 2026**: Frontend hardening — polling race guards, tooltip consolidation + Escape key, localStorage try/catch, dead code removal
- **Mar 22 2026**: Server-side JobPosting JSON-LD for Google for Jobs integration (replaces client-side JS generation)
- **Mar 22 2026**: Title normalization — mostly-caps titles auto-corrected, preserves acronyms (ECE-8, PK-5, K-12)
- **Mar 22 2026**: Test coverage expanded to 1,883 tests — `resolve_floor_match_lane` + Gemini extraction fully covered
- **Mar 22 2026**: Dead code cleanup — vulture audit removed unused imports, stale migrations directory
- **Mar 13 2026**: Finalsite resource-manager PDF detection — unlocked Cherry Creek (28 PDFs), Jeffco, Greeley, Harrison, Mapleton, Englewood, Eagle County, Summit. 142 new PDFs in one run.
- **Mar 13 2026**: LLM scorer (Gemini) for borderline candidates — correctly rejects Climate Surveys while promoting Teacher Placement Schedules.
- **Mar 2026**: AI diagnostic bot — Gemini diagnoses circuit-broken scrapers and emails admin
- **Mar 2026**: Self-healing scrapers — circuit-broken districts auto-retry every 24h, auto-clear on recovery
- **Mar 2026**: AppliTrack hardening — browser-like headers, redirect protection, batch DOM extraction
- **Mar 2026**: NCTQ scraper added to Artemis (5 Colorado districts)
- **Feb 2026**: Salary validation layer, multi-district comparison, analytics dashboard

---

**Last Updated**: April 19, 2026
**Version**: 2.1.0
**Tests**: 2,143
**app.py**: 300 lines (pure wiring)
**Vault**: 410+ PDFs across 41 Colorado districts
