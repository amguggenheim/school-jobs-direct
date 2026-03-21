# OneBoard: Full Product Explainer

OneBoard is a job and salary intelligence platform for K-12 educators built entirely on publicly available data. It consolidates job postings from 50+ school districts into a single searchable interface and pairs them with the most comprehensive teacher salary database in Colorado — 24,600+ data points across 22 districts, covering 88% of the state's teachers.

---

## The Problem

In the Denver metro area (and Chicago and Boston, where OneBoard also scrapes), almost all school districts hire independently. Each uses a different Applicant Tracking System — Workday, AppliTrack, Oracle HCM, PeopleSoft, SchoolSpring, and others. For a teacher looking for a job, this means:

- Visiting 20+ different career pages daily
- Managing logins across incompatible platforms
- Manually tracking which postings are new
- No way to compare what different districts actually pay for the same role

OneBoard collapses this entire ecosystem into one place — and then layers salary intelligence on top.

---

## What Teachers See

### Job Board

A single-page app that loads all active listings and filters them client-side for instant performance. No pagination lag, no server round-trips on filter changes.

- **Search**: Free-text across title, district, and location
- **Category pills**: Elementary, Secondary, SPED, School Admin, Executive, Instructional Coach, Early Childhood, Student Support, Summer School
- **Filter dropdowns**: By district, by region, sort by newest/oldest/district
- **NEW badge**: Tracks your last visit via `localStorage` and highlights postings you haven't seen
- **Smart ranking**: 70/30 rule — 70% classroom roles surface first, with a diversity penalty so one district doesn't dominate the feed

### Salary Calculator

Four tools in one interface, accessible at `/salary-calculator`:

**1. Single District Salary Lookup**
Enter a district, experience level, and education lane. Returns exact base salary plus applicable stipends (NBCT, bilingual, SpEd, hard-to-fill). Supports both flat-dollar and percentage-of-base stipends. Non-CBA districts (those without published step-and-lane schedules) show entry-level placement salary with an orange asterisk tooltip explaining the limitation.

**2. Multi-District Comparison**
Select 2–4 districts and see a side-by-side salary comparison at your exact career stage. Includes cost-of-living adjustment using MIT Living Wage data (Denver as baseline), longevity bonuses, and further incentive details per district.

**3. Degree ROI Calculator**
Calculates whether pursuing an advanced degree or graduate credits is financially sound:
- Annual salary increase from lane advancement
- Break-even time to recoup tuition cost
- Lifetime earnings gain with compounding COLA (default 2.5%/year)
- Yes/No verdict based on years until retirement

**4. Lifetime Earnings**
Career earnings projection across districts, accounting for step progression, lane advancement, and COLA assumptions.

### Our Data Page

Public methodology page at `/#data` with:
- Live stats from the database (districts, district-years, data points, teacher coverage %)
- Interactive Leaflet map with district bubbles (blue = union, purple = non-union, tan = data collected)
- Four-step methodology walkthrough with flip-card screenshots
- Report descriptions (State of Metro Salary, Longitudinal Analysis, State of Metro Jobs)

### Email Alerts

Daily or weekly digests matching selected districts and job categories. Delivered via Brevo (transactional email). Unsubscribe link in every email. Subscriber preferences stored as JSONB — districts, positions, categories, frequency.

---

## What Stakeholders Get (B2B)

### State of Metro Reports

Generated from the admin panel, downloadable as inline HTML or PDF:

**State of Metro — Salary**
Entry-level and veteran salary rankings by region, stipend comparisons, min-to-max spreads, union status across all active districts.

**Longitudinal Analysis**
Multi-year salary trends across all districts. Year-over-year changes, compound annual growth rates (CAGR), experience premiums, education lane premiums, competitiveness rankings at career benchmarks (0, 5, 10, 15 years).

**State of Metro — Jobs**
Posting activity and hiring velocity by region. Active postings by district, top role categories, posting velocity (7-day and 30-day), fill rate proxies.

### V2 Custom Reports

**Custom Salary Comparison** (POST endpoint returning JSON + PDF)
- District picker (2–10 districts, searchable dropdown)
- Year range filter
- Lane selection (BA, MA, MA+30, PhD — with PhD fallback when lane isn't available)
- Experience benchmarks
- Stipend toggles (NBCT, bilingual, SpEd, hard-to-fill)
- Union status
- Auto-generated insights

**Custom Hiring Analysis** (POST endpoint returning JSON + PDF)
- Role category checkboxes (Elementary, Secondary, SPED, Admin, Executive, Coach, etc.)
- Region filter (Colorado only)
- Lookback window (30 days to 1 year)
- Per-district breakdown: active postings, new posted, removed/deactivated, removal rate
- Average and median posting duration by category
- Auto-generated insights (highest poster, highest removal rate, sticky positions)

---

## Technical Architecture

### Stack

```
Browser → FastAPI (Python 3.11) → PostgreSQL
                                → APScheduler (scrape + email cron)
                                → 9 ATS scrapers (REST + Playwright)
                                → Gemini 2.5 Flash (PDF extraction + diagnostics)
                                → Brevo API (transactional email)
```

Hosted on Render.com (Docker container + managed PostgreSQL). Single-process architecture — all services run in-process via APScheduler.

### Database

PostgreSQL with `psycopg2.pool.ThreadedConnectionPool` (min 2, max 10 connections). All queries use parameterized statements. Schema created/migrated on startup.

| Table | Rows | Purpose |
|-------|------|---------|
| `jobs` | ~4,000 active | Scraped listings. `job_id` = SHA-256 of district+title+location. `is_active` flag toggled on deactivation. |
| `salary_schedules` | 24,600+ | Step-and-lane grids. Unique on (district, school_year, experience_years, lane). |
| `salary_rules` | ~125 | Per-district-year rules: `max_entry_experience`, `stipends` (JSONB), `extra_rules` (JSONB for step-bands, longevity, incentives, no_cba flag). |
| `salary_pdfs` | 139 | Uploaded salary schedule PDFs stored as BYTEA. Survives deploys. |
| `cba_pdfs` | 63 | Uploaded CBA PDFs stored as BYTEA. |
| `district_aliases` | ~40 | Maps name variants to canonical names (e.g., "Douglas County" → "Douglas County SD"). |
| `districts` | 53 | Registry: name, URL, scraper type, region, `is_active`, `needs_repair`, `diagnosis`. |
| `subscribers` | variable | Email alert preferences as JSONB. |
| `scrape_runs` | rolling | Per-run history with `scraper_failures` for error tracking. |
| `pageviews` | rolling | Privacy-preserving analytics (SHA-256 hashed IPs). |

### Scraper Engine

Runs twice daily (configurable via `SCRAPE_TIMES` env var, default 04:00 + 20:00 UTC). The `ScrapeOrchestrator` fans out across all active districts, deduplicates results, and upserts into PostgreSQL.

| Scraper | Platform | Method | Districts |
|---------|----------|--------|-----------|
| `applitrack.py` | AppliTrack/Frontline | REST API (XML/JSON) | ~70% of districts |
| `workday.py` | Workday | JSON API | 3 |
| `oracle_hcm.py` | Oracle HCM | Playwright (JS SPA) | 2 |
| `browser_scraper.py` | PeopleSoft | Playwright (iframes) | 1 |
| `redrover.py` | RedRover K12 | Playwright (React SPA) | 2 |
| `schoolspring.py` | SchoolSpring | REST API + Playwright fallback | 3 |
| `edjoin.py` | EdJoin | REST API | 1 |
| `infor_paradox.py` | Infor/Paradox | Preloaded JSON | 1 |
| `generic_html.py` | Custom sites | BeautifulSoup | 2 |

**AppliTrack hardening** (most common scraper):
- Browser-like headers (`Accept`, `Sec-Fetch-*`) to avoid bot detection
- Redirect protection — manual redirect handling to prevent URL corruption
- Response validation — checks for `VacanciesAreOnThisPage` markers before parsing
- Batch DOM extraction — single-pass processing for pages with 170+ listings
- Pre-compiled regex at module level

**Reliability:**
- 3 retries with exponential backoff per district
- Circuit breaker: 3 consecutive zero-job runs → `needs_repair = True`, district skipped
- Self-healing: up to 2 circuit-broken districts auto-retried per cycle (24h cooldown)
- AI diagnostics: on circuit break, Gemini analyzes the district's HTML + recent errors, stores plain-English diagnosis, sends admin email alert
- Anomaly detection: consecutive zeros, rolling average drops (>50%), malformed results (>20% missing title/URL)
- Orphaned scrape_runs auto-cleaned on startup for removed districts

**Deduplication:**
`job_id` = SHA-256 of `district + title + location` (URL intentionally excluded — some ATS platforms rotate URLs for the same posting). Existing jobs get their `last_seen` timestamp updated; missing jobs get `is_active = FALSE`.

### Job Categorization

`utils/text_match.py` runs a three-phase categorization:

1. **Phase 1** (title only): Executive, senior admin, school admin, instructional coach, summer school, student support
2. **Phase 1.5**: Hardcoded overrides (e.g., "dual language" → elementary)
3. **Phase 2** (title + location): Early childhood, SPED, elementary, secondary
4. **Phase 3**: Remaining categories

Exclusion patterns in `config/job_titles.txt` (lines starting with `!`) filter out non-target roles: substitutes, paraprofessionals, facilities, food service, transportation, athletics, office assistants. An allowlist prevents over-exclusion (e.g., "instructional coach" overrides `!coaching`).

### Salary Data Pipeline

#### Artemis — Bulk PDF Acquisition

Standalone pipeline (`python3 -m artemis.main`) that discovers, scores, and downloads salary schedule and CBA PDFs from district websites.

**Sources (8 scrapers):**
- District websites (3-tier crawl + Playwright + sitemap.xml + Edlio CDN shortcut)
- BoardDocs portals (12 districts mapped)
- BoardBook portals (3 districts)
- DuckDuckGo, Bing, Google Custom Search
- Wayback Machine (historical schedules)
- NCTQ Teacher Contract Database (5 districts)

**Scoring:**
Three-tier system with relevance gate. URL-tier keywords (+200 for "salary schedule," -1000 for "job description"), rich-tier title/snippet analysis, year detection, recency bonus. Minimum download score: 250. Instant-win score: 1000 (stops searching more sources). LLM sidecar (Gemini) reviews borderline candidates (score 150–249).

**Vault:**
PDFs download to `~/Desktop/OneBoard_Vault/` locally or `$ARTEMIS_VAULT_PATH` on Render. Organized by district slug and source. `reorg.py` script organizes into year folders, reading PDF content for opaque filenames.

#### Gemini Extraction

Admin uploads a salary schedule PDF → stored in PostgreSQL as BYTEA → sent to Gemini 2.5 Flash with a structured prompt → JSON response parsed and validated → admin reviews in the Salary Wizard UI → non-destructive UPSERT writes to database.

**Extraction handles:**
- Numbered and lettered step systems
- Multi-line and merged column headers
- Combined lane columns
- Shaded/blocked cells
- Multi-year schedules in a single document
- Non-union districts without step-and-lane grids

**Cost:** ~$0.001–0.003 per extraction via Gemini 2.5 Flash.

#### Human-in-the-Loop Audit

Every extracted schedule is reviewed against its source PDF before publication:
- Automated validation: salary bounds, monotonicity (each step ≥ previous), year-over-year continuity, completeness (≥80% of expected cells)
- Cell-level comparison in the Salary Wizard UI
- Per-cell override system for verified anomalies (e.g., salary floor patterns)
- `audit_cleared_at` flag — once cleared, the district skips re-audit on subsequent page loads (60-second cache TTL)

#### Data Integrity Safeguards

- **UPSERT, not DELETE+INSERT**: `replace_salary_schedule()` only removes rows explicitly deleted by the user
- **Name normalization**: All 12+ write endpoints normalize district names via `_normalize_district_name()` to prevent data fragmentation
- **Auto-alias system**: First name variant encounter creates a persistent DB-backed alias (`district_aliases` table)
- **Status preservation**: Import preserves existing status (archived stays archived). Only brand-new imports land in "staged"
- **Rename merges**: Never deletes target data
- **Rejected names**: "N/A", "UNKNOWN", "TBD" are rejected on import
- **Percentage stipends**: `_pct` suffix keys parsed as float, not silently dropped
- **`hidden_from_calc`**: Auto-resets to FALSE when status is set to "active"
- **Cache invalidation**: `salary_districts` cache busted on status changes

### Salary Calculator Logic

10-step pipeline for `/api/calculate-salary`:

1. Input validation (salary_validator.py)
2. Load rules from `salary_rules` table
3. Cap experience at `max_entry_experience`
4. Snapshot `years_credited` (before step conversion)
5. Step-band conversion for districts like BVSD that use step numbers instead of year counts
6. Lane fallback chain: PhD → MA+90 → MA+60 → MA+45 → MA+30 → MA
7. Graduate credit floor match — picks highest lane the user qualifies for
8. Salary lookup from `salary_schedules`
9. Add stipends (flat + percentage-of-base)
10. Final validation + return

**Non-CBA districts** (e.g., El Paso County SD 49, Harrison, Widefield, Woodland Park): `no_cba` flag in `extra_rules`. Calculator shows entry-level placement salary with max-in-lane reference. Orange asterisk tooltip explains the limitation across all three modes.

**COLI adjustment**: MIT Living Wage data stored in `county_coli.csv`. Denver = 1.0 baseline. Adjusts displayed salary to purchasing-power equivalent.

### Security

- **Authentication**: Admin key via `X-Admin-Key` header, validated with `secrets.compare_digest()` (timing-safe)
- **SQL injection**: All queries use parameterized statements across 1,800+ lines of SQL
- **Error suppression**: No internal error details in HTTP responses (logged server-side only)
- **CORS**: Locked to `oneboardk12.com` with specific methods (GET, POST, PATCH, DELETE, OPTIONS) and headers (Content-Type, X-Admin-Key)
- **Rate limiting**: 4 tiers — 60/min (read), 30/min (calc), 15/min (write), 5/min (sensitive). In-memory token bucket per IP
- **Input sanitization**: Contact form HTML-escaped before email body inclusion
- **Privacy**: IP addresses SHA-256 hashed for analytics. Salary calculator inputs never stored or logged. CAN-SPAM compliant emails with unsubscribe link.

### Testing

1,894 pytest tests. CI via GitHub Actions on every push to main.

| Test File | Coverage |
|-----------|----------|
| `test_scrapers.py` | HTML parsing for each ATS platform |
| `test_app_routes.py` | 33 public/admin routes, salary calc, ROI |
| `test_salary_wizard.py` | CRUD, rename, audit, history, overrides, name normalization, stipends, non-union |
| `test_artemis_main.py` + `test_artemis_scrapers.py` | Orchestrator, fuzzy match, all Artemis scrapers |
| `test_email_services.py` | Email generation, subscriber matching, digest formatting |
| `test_salary_validator.py` | Salary sanity bounds |
| `test_salary_smoke.py` | ROI contract tests |
| 12 additional test files | Base scraper, AppliTrack hardening, blacklist, LLM scorer, scrape audit routes, task resumption |

### Infrastructure

- **Hosting**: Render.com (Docker + managed PostgreSQL)
- **Runtime**: Python 3.11 (Docker), Python 3.9 (local dev)
- **Database**: PostgreSQL with ThreadedConnectionPool (2–10 connections)
- **Cron**: APScheduler — scrapes at configured times, email jobs at 07:00 (admin stats) and 08:30 (subscriber alerts)
- **PDF storage**: PostgreSQL BYTEA columns (survives Render deploys, unlike filesystem)
- **Backups**: Admin panel export — salary data as CSV/JSON, PDFs as paginated ZIPs (10 per file to avoid OOM on 512MB instance)
- **Local staging**: `staging` alias runs uvicorn on port 8001 with `.env.local` (gitignored)
- **SEO**: Google Search Console verified, XML sitemap with ghost pages, FAQPage structured data, Colorado-focused meta tags
- **Monitoring**: Daily admin stats email, scrape health dashboard with error/diagnosis badges, anomaly detection webhooks

---

## Data Coverage (as of March 2026)

- **25 districts** with salary data (22 in production, 3 staged for testing)
- **124 district-years** of salary history (up to 12 consecutive years per district)
- **24,600+ individual salary data points**
- **88% Colorado teacher coverage** by enrollment
- **53 districts** with job scraping active
- **~4,000 active job listings** at any time
- **139 salary schedule PDFs** + **63 CBA PDFs** stored in database

---

## In One Sentence

OneBoard is an educator-built salary intelligence platform that combines twice-daily job scraping across 9 ATS platforms with 24,600+ verified salary data points to give Colorado teachers — and the stakeholders who negotiate for them — a data-driven view of compensation across 22 school districts.
