# OneBoard K12

A comprehensive K-12 teacher job board aggregator that scrapes, normalizes, and displays teaching positions across multiple school districts. Features include salary comparison tools, email alerts, and multi-platform ATS integration.

**Production**: [oneboardk12.com](https://oneboardk12.com)

---

## ⚡ The Greek Fleet — Internal Codenames

These names are used throughout the codebase and in Claude conversations. When referencing these systems, use the codename.

| Codename | What It Is | Key Files |
|----------|-----------|-----------|
| **Artemis** | Salary/CBA document hunter — 7 scrapers (BoardDocs, Diligent, BoardBook, Wayback, DDG, direct crawl, NCTQ) and the admin dashboard hunt tool. Covers 2019–2026. | `artemis/` (bulk offline scraper) · `web/services/cba_hunt.py` (real-time hunt) |
| **Hermes** | AI document processor — sends PDFs to Gemini, extracts structured salary schedule data and CBA metadata | `web/app.py` ~line 3430 (salary extraction endpoint) · `scripts/scraper_brain.py` (pre/post download LLM filter) |
| **Athena** | Salary calculator UI — multi-step wizard, district comparison, ROI calculator | `web/static/salary_calculator.js` · `web/templates/salary_calculator.html` · `web/app.py` `/api/calculate-salary` |

### Artemis — Bulk PDF Vault Structure

When Artemis runs offline (the `artemis/` package), it writes to:

```
~/Desktop/OneBoard_Vault/
├── manifest.csv                          ← every downloaded file + SHA-256 hash
├── error.log                             ← every failure with timestamp
│
├── Denver_Public_Schools/
│   ├── boarddocs/
│   │   ├── boarddocs_2024-05-15_Licensed_Personnel_Ratification.pdf
│   │   └── boarddocs_2023-11-14_Certified_Salary_Schedule_2023_2024.pdf
│   ├── wayback/
│   │   └── wayback_2022-09-01_DPS_Teacher_CBA_2022_2023.pdf
│   ├── google/
│   │   └── google_unknown_Salary_Schedule_2024.pdf
│   └── direct/
│       └── direct_unknown_HR_Salary_Guide.pdf
│
├── Jeffco_Public_Schools/
│   └── ...
└── Cherry_Creek_Schools/
    └── ...
```

**File naming:** `{source}_{YYYY-MM-DD}_{sanitized_original_name}.pdf`
- `source` → `boarddocs` | `diligent` | `boardbook` | `wayback` | `ddg` | `direct` | `nctq` | `google`
- `date` → ISO date if known from meeting date or Wayback timestamp; `unknown` otherwise
- `sanitized_name` → URL-decoded (`%20` → `_`), special chars stripped, truncated to 80 chars

### Running Artemis

```bash
# Full run — all 40 districts, 7 scrapers (30–60 min)
python3 -m artemis.main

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

**Scrapers:** boarddocs, diligent, boardbook, wayback, ddg, direct, nctq (Google excluded from defaults — needs API key).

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
│   ├── main.py                      # CLI entry point
│   ├── config.py                    # Scoring thresholds, target years
│   ├── orchestrator.py              # Per-district scrape coordinator
│   ├── utils/scorer.py              # Unified PDF relevance scorer
│   └── scrapers/                    # 7 source scrapers (boarddocs, wayback, etc.)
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
│   ├── postgres_db.py               # Database layer (~1,800 lines)
│   └── models.py                    # JobListing dataclass
│
├── utils/
│   ├── config_loader.py             # YAML config parser
│   ├── text_match.py                # Job title categorization
│   └── sender.py                    # Brevo API email wrapper
│
├── web/
│   ├── app.py                       # FastAPI main application (~1,650 lines)
│   ├── routes/
│   │   ├── artemis.py               # Artemis admin (hunt, dig, resume)
│   │   ├── salary.py                # Public + admin salary API
│   │   ├── salary_wizard.py         # Salary wizard admin CRUD
│   │   ├── scrape_audit.py          # Scrape audit admin routes
│   │   ├── subscribers.py           # Subscriber CRUD, contact form
│   │   ├── analytics.py             # Analytics API
│   │   └── gemini.py                # Gemini extraction endpoints
│   ├── services/
│   │   ├── cba_hunt.py              # CBA PDF search (Bing + DDG + BoardDocs)
│   │   ├── email_cron.py            # Scheduled email jobs
│   │   ├── email_service.py         # Digest + subscriber alerts via Brevo
│   │   ├── gemini_extraction.py     # PDF → salary grid via Gemini
│   │   ├── job_tracker.py           # Hybrid in-memory + Postgres job tracker
│   │   ├── salary_validator.py      # Salary sanity checks
│   │   └── scrape_orchestrator.py   # Fan-out scrape + upsert
│   ├── static/
│   │   ├── app.js                   # Job board frontend
│   │   ├── style.css                # Global styles
│   │   ├── salary_calculator.js     # Salary wizard UI
│   │   └── admin_artemis.js         # Artemis admin panel JS
│   └── templates/
│       ├── index.html               # Main job board
│       ├── salary_calculator.html   # Salary comparison wizard
│       ├── admin_dashboard.html     # Admin panel
│       └── ...
│
├── tests/                           # 1,690 pytest tests
├── Dockerfile                       # Production container
├── render.yaml                      # Render.com deployment
├── requirements.txt                 # Python dependencies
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
Title Matching & Categorization (text_match.py)
    ↓
Exclusion Filtering (exclusions.txt)
    ↓
Database Upsert (postgres_db.py)
    ↓
Job Deduplication (by job_id hash)
```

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
HTML Email Generation (email_builder.py)
    ↓
Gmail SMTP Send
    ↓
Mark Jobs as Notified (notified = true)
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
-- Create database
CREATE DATABASE schooljobs;

-- Run migrations (tables created on first startup)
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

-- Districts (configuration)
CREATE TABLE districts (
    name TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    scraper TEXT NOT NULL,
    region TEXT,
    city_state TEXT,
    is_active BOOLEAN DEFAULT TRUE
);
```

---

## 🧪 Testing

```bash
# Run full test suite (1,690 tests)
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

- **API Keys**: Admin endpoints require `ADMIN_API_KEY`
- **Rate Limiting**: 10 requests/minute on public APIs
- **HTTPS Enforced**: Automatic redirect in production
- **SQL Injection**: All queries use parameterized statements
- **Email Validation**: RFC 5322 compliant validation
- **Input Sanitization**: All user inputs sanitized before processing

---

## 📈 Monitoring

### Admin Dashboard
- **URL**: `/admin/analytics?key=YOUR_KEY`
- **Metrics**: Page views, unique visitors, subscribers, active jobs

### Daily Audit Emails
Sent to `ADMIN_EMAIL` daily with:
- Scrape success/failure counts
- New jobs found per district
- Excluded jobs report
- Staleness alerts (>50% job drop)
- Auto-disabled districts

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

- **Mar 2026**: Artemis bulk dig resume — interrupted digs survive Render redeploys and can be resumed from admin panel
- **Mar 2026**: Mobile responsive fixes — salary comparison cards, job category pills, 900px breakpoint
- **Mar 2026**: NCTQ scraper added to Artemis (5 Colorado districts)
- **Feb 2026**: Added salary validation layer
- **Feb 2026**: Geographic diversity in job prioritization
- **Feb 2026**: Admin analytics dashboard
- **Feb 2026**: Multi-district salary comparison
- **Feb 2026**: Aurora Public Schools added

---

**Last Updated**: March 2026
**Version**: 1.5.0
