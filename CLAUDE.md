# OneBoard K12 — Architecture Guide for Claude

## What Is This

OneBoard (oneboardk12.com) is a job and salary intelligence platform for K-12 educators. It scrapes job listings from 50+ school districts, normalizes them, and serves a public job board + salary calculator covering 89% of Colorado teachers. Teachers can compare salaries across 20+ districts, calculate degree/credit ROI, and subscribe to email alerts. An admin panel handles scrape monitoring, salary data ingestion, reports, and analytics.

Hosted on Render.com (Docker + PostgreSQL). Production on main branch. Local staging on port 8001 (`staging` alias).

---

## Ground Rules

- **Do not refactor and add features at the same time.** Fix bugs in isolation. Add features in isolation.
- **Run the test suite after every non-trivial change.** `cd /path/to/project && python -m pytest tests/ -q`
- **2,220+ tests, all must pass.** If a test breaks, fix it before shipping.
- **app.py is ~300 lines** — pure wiring (imports, DB init, router includes, middleware, templates).
- **No over-engineering.** Don't add abstractions for one-time use. Don't add error handling for scenarios that can't happen.

---

## Architecture

```
Browser → FastAPI (web/app.py) → PostgreSQL (postgres_db.py)
                              → APScheduler (scrape cron, email cron)
                              → Scrapers (8+ ATS adapters)
                              → Gemini API (CBA/salary PDF extraction)
                              → Brevo API (transactional email)
```

### Key services (all in-process)
- **APScheduler**: runs scrapes at configured times (`SCRAPE_TIMES` env var, default 04:00 + 20:00) and daily email jobs (07:00 stats, 08:30 subscriber alerts)
- **ScrapeOrchestrator** (`web/services/scrape_orchestrator.py`): fan-out scraper, dedup, upsert, self-healing retry
- **ScrapeAnomaly** (`web/services/scrape_anomaly.py`): anomaly detection — consecutive zeros, rolling avg drops, malformed results; fires webhook alerts + triggers AI diagnostics
- **ScraperDiagnostics** (`web/services/scraper_diagnostics.py`): AI-powered diagnosis of broken scrapers via Gemini + admin email alerts
- **EmailService** (`web/services/email_service.py`): daily digest + subscriber alerts via Brevo
- **CBA hunter** (`web/services/cba_hunt.py`): multi-source PDF search (Bing + DDG + BoardDocs)
- **Gemini salary extraction** (`web/services/gemini_extraction.py` + `web/routes/gemini.py`): PDF → structured salary grid via `gemini-2.5-flash`

---

## File Map

| Path | Purpose |
|------|---------|
| `web/app.py` | FastAPI app wiring: imports, DB init, router includes, middleware, templates (~300 lines) |
| `web/lifecycle.py` | Background jobs, startup/shutdown, district seeding, scheduler config |
| `web/middleware.py` | Rate limiting, redirects, security headers, pageview logging, exception handler |
| `web/routes/public.py` | Public pages: homepage, salary calculator, sitemap, robots.txt, SEO routes |
| `web/routes/admin.py` | Admin dashboard pages, stats API, scrape test, salary import |
| `web/routes/subscribers.py` | Subscriber CRUD, contact form, district request routes |
| `web/services/email_cron.py` | Scheduled email jobs: subscriber alerts + daily admin stats |
| `web/routes/scrape_audit.py` | Scrape audit admin routes (health, audit, status, trigger, rescrape, dismiss, enable) |
| `web/routes/salary_wizard.py` | Salary wizard admin CRUD (import, rename, audit, history, overrides) |
| `web/routes/salary.py` | Public + admin salary API routes |
| `web/routes/analytics.py` | Analytics API endpoints |
| `web/routes/reports.py` | Reports: State of Metro (Jobs + Salary), Longitudinal, V2 Custom Salary, V2 Custom Hiring Analysis (HTML + PDF) |
| `web/routes/artemis.py` | Artemis admin routes (CBA hunt, dig triggers, bulk dig resume) |
| `web/routes/gemini.py` | Gemini extraction endpoints |
| `web/services/gemini_extraction.py` | Gemini PDF → salary grid parsing + audit annotation |
| `web/services/salary_validator.py` | Sanity bounds for salary amounts/experience |
| `web/services/cba_hunt.py` | CBA PDF search (Bing + DDG + BoardDocs) |
| `web/services/email_report_builder.py` | HTML for daily stats email |
| `web/services/scraper_diagnostics.py` | AI diagnosis for circuit-broken scrapers (Gemini + email alert) |
| `web/services/scrape_anomaly.py` | Anomaly detection: consecutive zeros, rolling avg drops, malformed results |
| `web/services/scrape_orchestrator.py` | Fan-out scrape + upsert logic + self-healing retry |
| `web/services/task_resumption.py` | Bulk dig resume across Render redeploys |
| `web/services/job_tracker.py` | Hybrid in-memory + Postgres job tracker (survives redeploys) |
| `web/static/salary_calculator.js` | Salary wizard frontend — multi-step, comparison, ROI |
| `web/static/app.js` | Job board frontend |
| `web/templates/` | Jinja2 templates (index, salary_calculator, admin_dashboard, admin_scrape, etc.) |
| `storage/postgres_db.py` | All SQL — ~4,100 lines, psycopg2 ThreadedConnectionPool |
| `storage/models.py` | `JobListing` dataclass — normalizes `posted_date`/`closing_date` to ISO at construction (via `utils.dates`) |
| `scrapers/` | One file per ATS platform; all extend `BaseScraper` |
| `utils/text_match.py` | Job title categorization + exclusion logic (word-boundary regex compilation, attribution-aware matchers) |
| `scripts/diff_categorization.py` | Diff tool: see "Diff tool" under Job Categorization |
| `scripts/llm_categorization_monitor.py` | Weekly LLM correction loop (cron) |
| `scripts/exclusion_coverage_check.py` | Weekly Slack alert when rollup coverage drops below 85% (cron) |
| `config/exclusion_rollups.json` | Admin-page rollup definitions (label + exact + contains) — see "Exclusion rollups" |
| `tests/test_categorization_invariants.py` | Allowlist coupling + must-classify/must-exclude invariants |
| `tests/test_exclusion_rollups.py` | Every `!pattern` has a rollup home + title-aware router invariants |
| `tests/exclusion_rollup_orphans.txt` | Snapshot of un-rolled exclusion patterns (ratchet for the test above) |
| `utils/dates.py` | Canonical `posted_date` parser — single source of truth for all mixed-format date strings |
| `utils/sender.py` | Brevo API wrapper for transactional email |
| `utils/slack.py` | Slack webhook helper (suppressed when `STAGING=true`) |
| `scripts/deadmans_switch.py` | Standalone Render cron — alerts when `/health` fails or `scrape_runs` goes stale |
| `config/job_titles.txt` | Category patterns + exclusions (lines starting with `!`) |
| `config/district_registry.yaml` | All districts: name, URL, scraper type, region |
| `data/*.csv` | Salary schedule CSVs (one per district) |
| `tests/` | 2,220 pytest tests |

---

## Database

`postgres_db.py` uses `psycopg2.pool.ThreadedConnectionPool` (min=2, max=20).
All queries use parameterized statements. Tables are created/migrated on startup via `_create_tables()`.

**Hot-path indexes** (calculator / reports / scrape-audit read paths):
- `idx_jobs_district_cat_active` on `jobs (district, category, is_active)`
- `idx_salary_rules_active` on `salary_rules (district_name, school_year, status, hidden_from_calc)`
- `idx_salary_rules_status` on `salary_rules (status)`
- `idx_scrape_runs_time` on `scrape_runs (run_time DESC)` — feeds the dead-man's-switch freshness check

### Key tables

| Table | Purpose |
|-------|---------|
| `jobs` | Scraped job listings; `is_active` flag; `job_id` = SHA-256 of district+title+location (URL intentionally excluded) |
| `salary_schedules` | Step-and-lane salary grids; unique on (district, school_year, experience_years, lane) |
| `salary_rules` | Per-district rules: `max_entry_experience`, `stipends` JSONB, `extra_rules` JSONB |
| `districts` | District registry: name, URL, scraper type, `is_active`, `needs_repair`, `diagnosis`, `diagnosed_at` |
| `subscribers` | Email subscribers: positions/districts/categories JSONB prefs |
| `scrape_runs` | Per-run history; `scraper_failures` for structured error tracking |
| `pageviews` | IP-hashed visits for analytics |

### `extra_rules` JSONB (in `salary_rules`)

This column carries special district behavior that doesn't fit flat columns:

| Key | Used by | Meaning |
|-----|---------|---------|
| `experience_to_step` | BVSD, D49-style | Band list `[{min, max, step}]` — maps years range → salary table row |
| `hard_to_fill_max_experience` | some districts | Override max experience for hard-to-fill roles |
| `longevity_notes` | display | Text shown in salary tooltip longevity section |
| `longevity_bonuses` | display | List of `{years, amount}` objects for longevity table |
| `further_incentives_notes` | display | Extra text below salary result |

---

## Salary Calculator Deep Dive

### Flow (`/api/calculate-salary`, `/api/salary-compare`)

1. **Input validation** — `salary_validator.py` checks bounds
2. **Load rules** — `salary_rules` table: `max_entry_experience`, `stipends`, `extra_rules`
3. **Cap experience** — `credited_exp = min(experience, max_entry_experience)`
   → **Snapshot `years_credited = credited_exp` here** before step conversion
4. **Step-band conversion** — `_apply_experience_to_step(credited_exp, extra_rules)` — for districts like BVSD that store salary rows as step numbers (0, 1, 2, 3) rather than year counts
5. **Lane fallback** — if requested lane not in DB, walk fallback chain: `PhD → MA+90 → MA+60 → MA+45 → MA+30 → MA`
6. **Graduate credit floor match** — `db.resolve_floor_match_lane(district, year, base_deg, credits)` — picks the highest lane the user qualifies for given their credits
7. **Salary lookup** — `salary_schedules` table
8. **Add stipends** — NBCT, bilingual, SpEd, hard-to-fill from `stipends` JSONB. Supports both flat amounts (`nbct: 5000`) and percentage-of-base (`sped_pct: 5.0`, `bilingual_pct: 3.5`, `hard_to_fill_pct: 8`, `nbct_pct: 10`)
9. **Final validation** — sanity bounds again
10. **Return** — base salary, total with stipends, lane used, note string (includes `years_credited` for experience cap note)

### BVSD step-band system

BVSD stores salary rows at rows 0–3 (not years 0–30+). `experience_to_step` bands:
```json
[
  {"min": 0,  "max": 7,   "step": 0},
  {"min": 8,  "max": 14,  "step": 1},
  {"min": 15, "max": 21,  "step": 2},
  {"min": 22, "max": 999, "step": 3}
]
```
There is NO year cap (`max_entry_experience = NULL`). The step conversion IS the cap.

### CBA extraction (Salary Wizard)

Admin uploads a salary schedule PDF → stored in `data/wizard_pdfs/` → sent to `gemini-2.5-flash` with a structured prompt → JSON response parsed/validated → admin reviews/edits → `replace_salary_schedule()` writes to DB via non-destructive UPSERT.

**Critical safety rules** (added 2026-03-16):
- `replace_salary_schedule()` uses UPSERT, not DELETE+INSERT. Only rows explicitly removed by the user are deleted.
- All write endpoints normalize district names via `_normalize_district_name()` to prevent data fragmentation.
- Import preserves existing status (archived stays archived). Only brand-new imports land in "staged".
- Rename merges into target — never deletes existing target data.
- "N/A", "UNKNOWN", "TBD" are rejected as district names on import.
- District name aliases in `web/utils/salary_names.py` map PDF-extracted variants to canonical names.
- `is_non_union`, `hidden_from_calc`, `audit_overrides` are preserved across saves and year changes.
- Percentage stipends (`_pct` suffix keys) are parsed as float, not silently dropped.
- **Salary validation is enforced at the DB boundary**, not only at API display time. `upsert_salary_schedule` and `replace_salary_schedule` run `validate_salary_amount` + `validate_experience_years` before any write, so a bad import can never land in Postgres.
- **Gemini truncation is a hard-fail** on both salary and CBA paths. If `candidates_token_count` hits the cap mid-JSON, `gemini_extraction` raises rather than quietly returning the partial. Bump `max_output_tokens` or split the PDF — silent dropped rows are no longer possible.

Extraction and CBA search jobs are tracked via `JobTracker` (`web/services/job_tracker.py`) — hybrid in-memory cache with write-through to PostgreSQL. Survives server restarts and Render redeploys. Both extractors have Cancel buttons in the UI.

---

## Job Categorization

`utils/text_match.py` categorizes jobs into buckets (elementary, secondary, sped/interventionist, school_admin, etc.) and applies exclusions. The system has five layers: exclusions → cache → category overrides → regex categorization → Gemini fallback.

### Matching mode (word-boundary regex)

**Exclusions** are word-boundary matched. `_compile_exclusion(term)` builds `\b<term>\b` for patterns starting/ending with alphanumerics; punctuation-anchored patterns (`aide-`, `ns manager,`, `ets, `) skip the boundary on the punctuation side because the punctuation already anchors. Why this matters: previously `!bond` substring-matched "Carbondale" in school-name locations; `!intern` matched "Boston International HS"; `!nce instructor` matched "Science Instructor". Word boundaries fixed all of these without an allowlist gymnastics pass.

**Category patterns** are *selectively* word-bounded via `_category_match`: single-word alphanumeric patterns (`principal`, `secondary`, `kindergarten`, `aba`) get `\b\b`; multi-word phrases (`instructional coach`, `3rd grade`, `head of school`) stay substring because they're already specific. Hyphenated/punctuated patterns like `teacher-cte` stay substring too.

### Suffix-aware exclusion compiler

Authors mark high-frequency exclusion roots with a trailing `+` to opt into auto-pluralization:

```
!tutor+        → tutor, tutoring, tutored, tutors
!substitute+   → substitute, substituting, substituted, substitutes
!monitor+      → monitor, monitoring, monitored, monitors
```

The expander applies the e-drop rule before `-ing`/`-ed` (substitute → substituting, not substituteing). Patterns where suffix matching would over-match just leave the `+` off and stay literal.

### Priority order in `matches_any_title()`

1. **Phase 0**: `_CATEGORY_OVERRIDES` — hardcoded pattern → category overrides (e.g. `"dual language" → "elementary"`, `"tosa-mtss" → "student_support"`)
2. **Phase 1**: Title-only, admin/coach/summer/support categories (`executive`, `senior_admin`, `school_admin`, `instructional_coach`, `summer_school`, `student_support`)
3. **Phase 2**: Combined title+location, school-level categories (`early_childhood`, `sped`, `elementary`, `secondary`)
4. **Phase 3**: Combined text for remaining role categories

`matches_any_title_with_attribution()` returns `(category, matched_pattern, section_name)` and is what the orchestrator calls — the attribution gets stored in the cache for replayability.

### Allowlist

`_ALLOWLIST` in `text_match.py` is a list of phrases that, when substring-matched against `title.lower()`, bypass exclusion entirely. It exists to protect specific real-teacher titles from being eaten by overly-broad exclusion rules (e.g. `"teacher of the deaf"` overrides `!deaf`, `"severe needs teacher"` overrides `!severe needs`, `"turnaround: teacher"` overrides `!turnaround`). The invariant test `tests/test_categorization_invariants.py::test_allowlist_phrase_classifies` enforces that every allowlist phrase has a corresponding category pattern that lands it somewhere — preventing the "allowlisted but no category" gap.

### Cache (`title_categorizations` table)

Decisions are cached `(title_lower → category, confidence, source, matched_pattern, decided_by_section, config_section_hash)`. The latter three are the **replayability layer**:

- `matched_pattern` — the specific pattern that decided this row (e.g. `concurrent enrollment`, `!facilitator`, `gemini:elementary@0.85`). Lets us answer "which pattern caused this row?" via DB query.
- `decided_by_section` — which `# Section` of `job_titles.txt` the pattern lives in.
- `config_section_hash` — sha256 prefix of the section's content at decision time.

**Per-section invalidation** runs on app startup: `db.invalidate_stale_categorizations(current_section_hashes)` deletes rows where the section's hash has changed (preserves `source='manual'` and Gemini decisions). Adding a pattern to `# Student Support` invalidates only student_support cache rows, not the 4000+ elementary teachers.

The orchestrator also retries regex on `__UNKNOWN__` cache hits — if patterns were added since the title was first seen, the new pattern gets a chance to fire and upserts the real category.

### Adding exclusions

1. Add `!term` (or `!term+` for suffix-aware) to `config/job_titles.txt`
2. Add startup migration in `postgres_db.py` `_create_tables()` to deactivate existing matching jobs:
   ```sql
   UPDATE jobs SET is_active = FALSE WHERE LOWER(title) LIKE '%term%'
   ```
3. Run the diff tool to verify the change does what you expect (see below).

### Diff tool: `scripts/diff_categorization.py`

Standalone script for safely making categorization changes. Modes:

```bash
# Diff cache vs current matcher (default; "before" = cached decisions)
python -m scripts.diff_categorization

# Diff against a specific git ref / config snapshot
python -m scripts.diff_categorization --before-config HEAD~1

# Per-pattern probe — "if I add !coordinator, what does it match?"
python -m scripts.diff_categorization --probe '!coordinator'

# Trace a single title through the pipeline
python -m scripts.diff_categorization --explain "7th Grade Science Teacher" --location "Carbondale"

# Filter to wins only — what newly passed the bouncer
python -m scripts.diff_categorization --regression-class win
```

Output buckets are tagged `regression | recategorization | win | informational` so CI alerting can fire on regressions but not on wins. Default lookback is 365d (K12 hiring is seasonal). Diff mode bypasses cache and Gemini.

### Invariant tests

`tests/test_categorization_invariants.py` enforces two invariants regardless of pattern set:

1. **Allowlist coupling** — every `_ALLOWLIST` entry must produce a categorizable synthetic title. Catches "shipped allowlist but forgot category pattern" gaps.
2. **Must-classify / must-exclude** — curated test titles must categorize (Math Teacher, 3rd Grade Teacher, etc.) or stay excluded (Substitute Teacher, Custodian, charter-school Math Teacher via location-side `!charter`).

When you tighten or loosen any pattern, the test suite tells you what broke.

### LLM weekly correction loop

`scripts/llm_categorization_monitor.py` runs weekly (Mondays 06:00 UTC via APScheduler). Targeted sample of ~75 cached decisions across five buckets — recent Gemini decisions, recent regex decisions, low-confidence Gemini rows, ambiguous-keyword titles, and `__EXCLUDED__` revalidation. Asks Gemini "is this right?", flips mismatches above 0.7 confidence to `reviewed=FALSE` so they surface in `/admin/review-queue`, and Slacks a summary. Cost: ~$0.10/run.

### Recent Wins admin tab

`/admin` → Job Pipeline → Job Categorization sub-tab → "Newly Added" collapsible. `GET /api/admin/recent-categorizations` returns the last 7 days of categorized titles, grouped by category, with `matched_pattern` attribution. Lets admin skim what just started passing through the bouncer without DB digs — the "did I accidentally include something?" check. The endpoint also returns a representative `region` per title (joined from `jobs` → `districts`) so the state filter chips work.

### Job Pipeline page (admin)

The admin sidebar's **Job Pipeline** tab (formerly "Scrape Audit") splits into two sub-tabs:

- **Scraper** — scraper health table, district health, missing locations.
- **Job Categorization** — Excluded Jobs (with rollup buckets, coverage % telemetry, "Top untriaged" auto-suggester), Newly Added, Job Categorization Quality Check (LLM monitor / cluster flagger / board sweeper / titles I've manually removed), All Active Jobs by Category, Flagged for Review.

Both sub-tabs surface a **state filter** ("All / Colorado / Chicago / Boston") that derives groups dynamically from `region` values present in the data — adding a new region just shows up as a new chip without code changes.

### Exclusion rollups (`config/exclusion_rollups.json`)

The Excluded Jobs panel groups raw exclusion reasons (`!pattern`s) into ~25 human-scannable buckets (Athletics, Health, Paraeducator/Aide, Facilities/Trades/Security/Transportation, etc.). Definitions live in `config/exclusion_rollups.json` so the rollup config is version-controlled separately from the rendering JS.

- **Loaded once at module import** in `web/routes/admin.py` (`_EXCLUSION_ROLLUPS`), embedded into the page via Jinja `tojson` as `window.EXCLUSION_ROLLUPS`. No extra HTTP request, no admin-key gymnastics.
- **Two title-aware routers** stay inline in `admin_core.js` (regex, can't easily JSON-serialize): `_technicianBucket` (Behavior → Health, HVAC → Facilities, IT → IT, HR → HR/Finance) and `_llmManualBucket` (routes generic `llm excluded` / `manual excluded` reasons to real buckets via title keyword).
- **Coverage telemetry** at the top of Excluded Jobs shows "X% in named rollups" with a green/amber/red pill. Drops below 85% → long tail growing, time to add a rollup.
- **Auto-suggester** inside the "Other patterns" tail bucket lists the top 10 unrolled raw reasons with `!pattern` chips, primed for copy-paste into `config/job_titles.txt` or `config/exclusion_rollups.json`.

### Exclusion rollup invariants (`tests/test_exclusion_rollups.py`)

- **`test_every_exclusion_has_rollup_home`** — parses every `!pattern` from `config/job_titles.txt`, checks each one matches a rollup's `exact` or `contains` clause (or is router-handled, or is in `tests/exclusion_rollup_orphans.txt`). The orphan file is a snapshot of patterns that don't yet have a rollup home; the test ratchets one direction (a NEW orphan added without an entry fails CI; reducing the orphan list never fails). To improve coverage: pick patterns from `tests/exclusion_rollup_orphans.txt`, add them to `config/exclusion_rollups.json`, then remove from the orphans file.
- **`test_technician_router` + `test_llm_manual_router`** — parametrized cases that lock down the title-aware routing behavior (Python re-implementation of the JS regex, kept inline in the test).

### Weekly exclusion coverage Slack alert

`scripts/exclusion_coverage_check.py` runs weekly (Mondays 06:30 UTC via APScheduler, immediately after the LLM monitor at 06:00). Computes the same coverage % the admin page shows, but on the last 7 days of newly-excluded jobs. Fires a Slack alert if coverage drops below 85% AND sample ≥ 50, with the top 5 untriaged reasons. Auto-suppressed on STAGING. Standalone runnable via `python -m scripts.exclusion_coverage_check`.

---

## Scraper Architecture

All scrapers extend `BaseScraper` (`scrapers/base.py`) and implement `fetch_listings() -> list[JobListing]`.

| Scraper | File | Type |
|---------|------|------|
| AppliTrack/Frontline | `applitrack.py` | REST API (most common) |
| RedRover K12 | `redrover.py` | Playwright (React SPA) |
| SchoolSpring | `schoolspring.py` | REST API |
| Oracle HCM | `oracle_hcm.py` | Playwright |
| Workday | `workday.py` | JSON API |
| PeopleSoft | `browser_scraper.py` | Playwright |
| EdJoin | `edjoin.py` | REST API |
| Infor/Paradox | `infor_paradox.py` | Preloaded JSON |
| Generic HTML | `generic_html.py` | BeautifulSoup |

Playwright scrapers share a single browser instance managed by `BaseScraper._get_browser()` / `_new_context()`.

---

## Why we did it this way

Short rationales for non-obvious architectural choices. Future-you / future-Claude: if you're tempted to "fix" one of these, read the why first.

- **APScheduler in-process (not Render Cron)** — scrapes and email jobs run inside the web worker so they share the same DB pool, cached configs, and in-memory `JobTracker` state. The dead-man's switch is the one piece deliberately split to a separate Render Cron Job, because it has to fire *even if the web process itself is dead*.
- **psycopg2 + threaded pool (not async)** — scrapers and report builders are CPU-bound on parsing/PDF work, not I/O-starved on DB. Async would add complexity without throughput gains on a Starter instance. Pool tuned to min=2, max=20.
- **No Sentry / external exception telemetry** — Render captures stdout fully, and the anomaly detector + AI diagnostics + dead-man's switch already cover "something silently broke." Adding Sentry would duplicate logs for a solo project.
- **Staging-first deploys, always** — every push goes `main` (local) → `staging` branch → verify on `school-jobs-staging.onrender.com` → fast-forward `main`. Staging has `STAGING=true` (no email, no Slack) and `RUN_SCRAPER=false` (no cron). Zero blast radius for schema migrations and frontend changes. Do not push directly to main.
- **Salary wizard uses UPSERT, never DELETE+INSERT** — a 2026-03-16 incident wiped a clean salary schedule when a re-import was interpreted as a replace. Only rows the admin explicitly removes are deleted now. If you "optimize" this back to a bulk replace, you will lose data.
- **`job_id` = SHA-256 of district+title+location, with URL deliberately excluded** — URLs change (redirects, query params, CMS migrations) while the underlying job doesn't. Excluding URL keeps dedup stable across scraper config tweaks. Adding URL back would re-create every listing every time a district touched their ATS config.

---

### AppliTrack hardening

AppliTrack is the most common scraper (~70% of districts). Key defenses:
- **Browser-like headers**: `Accept`, `Accept-Language`, `Sec-Fetch-*` headers to avoid bot detection.
- **Redirect protection**: `allow_redirects=False` — AppliTrack base pages redirect through `default.aspx` which corrupts the `Output.asp` URL path. Manual redirect handling only follows redirects to other `Output.asp` URLs.
- **Response validation**: Checks for `VacanciesAreOnThisPage` or `applyFor` markers before parsing. Logs a warning if markers exist but parser returns 0 listings.
- **Batch DOM extraction**: Single-pass `_batch_extract_details()` builds a job_id→section lookup and extracts all locations/dates in one loop. Replaced per-job DOM traversal that caused timeouts on 170+ job pages (Suburban Cook County).
- **Pre-compiled regex**: All patterns compiled at module level (`_APPLY_PATTERN`, `_TITLE_PATTERN`, `_HTML_TAG`, `_LOC_LABEL`, `_DATE_LABEL`, `_SECTION_ID`).
- **`ScraperBlocked` re-raise**: Ensures 403/429 errors propagate instead of being caught by the generic `except Exception`.

### Cross-scraper hardening pattern

All scrapers follow the same three-point resilience contract so the anomaly / circuit-breaker pipeline can distinguish "site blocked us" from "silent zero":

1. **Re-raise `ScraperBlocked` before any generic `except Exception`.** 403/429 must propagate to the orchestrator, not be swallowed as a quiet empty list. Applies to every `try/except` that wraps an HTTP call — including probe loops and pagination loops.
2. **Content-marker sniff on empty parse.** When the page/API returned *something* that looks valid (e.g. RedRover RSC chunks, AppliTrack `VacanciesAreOnThisPage`) but the parser extracted 0 listings, raise `ScraperBlocked` with `status_code=503` instead of returning `[]`. This catches site-shape changes before the 3-run circuit breaker does.
3. **Pure-parser unit test.** Each scraper ships a test that feeds canned response bytes into the parser so we catch regressions without live HTTP.

Hardened: AppliTrack, RedRover, SchoolSpring, Oracle HCM, Workday, Jeffco PeopleSoft (`browser_scraper.py`), EdJoin, Infor/Paradox, Generic HTML. All scrapers now follow the contract — a silent zero on any adapter should trip `ScraperBlocked` before the 3-run circuit breaker.

### Anomaly detection (`scrape_anomaly.py`)

After each district scrape, `check_anomalies()` runs three checks:
1. **Consecutive zeros**: 3+ successful runs with 0 jobs → circuit breaker trips (`needs_repair=True`)
2. **Rolling avg drop**: >50% drop from 7-day average → anomaly alert
3. **Malformed results**: >20% missing title/URL → degraded status

Alerts fire to Discord/Slack webhooks (if configured) and are always logged.

Scraper failures are logged to `scraper_failures` table and surfaced in the admin scrape dashboard with error badges. Silent failures (3 consecutive zero-job runs) get an orange badge.

### Self-healing & Diagnostics

- **Circuit breaker**: After 3 consecutive zero-job runs, a district is marked `needs_repair` and skipped by the orchestrator.
- **Self-healing**: Every scrape cycle, up to 2 circuit-broken districts are auto-retried (24h cooldown). If jobs are found, the circuit breaker auto-clears.
- **AI diagnostics** (`web/services/scraper_diagnostics.py`): When the circuit breaker trips, a background thread fetches the district URL, sends the HTML + recent errors to `gemini-2.5-flash`, and stores a plain-English diagnosis in `districts.diagnosis`. An email alert is sent to `ADMIN_EMAIL`. The diagnosis is shown in the admin dashboard as a blue "Dx" badge. Clearing the circuit breaker also clears the diagnosis.

---

## Rate Limiting

Four tiers, enforced via in-memory token bucket middleware:

| Tier | Routes | Limit |
|------|--------|-------|
| `read` | `/api/jobs`, `/api/districts`, `/api/positions` | 60/min |
| `calc` | `/api/calculate-salary`, `/api/salary-roi`, `/api/salary-compare`, `/api/calculate-lifetime-earnings` | 30/min |
| `write` | `/api/subscribers`, `/api/contact` | 15/min |
| `sensitive` | `/api/preview-alert`, `/api/test-alert` | 5/min |

## Security

- **Auth**: `ADMIN_API_KEY` via `secrets.compare_digest()` (timing-safe). All admin routes use `Depends(require_admin)`.
- **SQL**: 100% parameterized queries (`%s` placeholders). f-strings only interpolate SQL structure (column names, keywords), never user values.
- **XSS**: Frontend `esc()` escapes all 5 HTML special chars (`& < > " '`). `escapeHTML()` in public JS uses `textContent`/`innerHTML`. Jinja2 auto-escaping on all templates.
- **Security headers**: `X-Frame-Options`, `X-Content-Type-Options: nosniff`, `Strict-Transport-Security`, `Referrer-Policy`, `Content-Security-Policy` (allows self + Google Fonts + Leaflet CDN + Ko-fi).
- **SSRF protection**: `/api/admin/proxy-pdf` validates scheme (http/https only), resolves hostname, blocks private IPs / loopback / link-local / multicast.
- **Input validation**: Pydantic models on all public endpoints (including salary calc, ROI, lifetime earnings) with size limits, email format checks, enum constraints.
- **Error handling**: All endpoints return generic error messages (no exception text to clients). All errors logged server-side with full details.
- **File uploads**: PDF type validation (extension + magic bytes), 20MB size limit, 200-page cap, disk space check (200MB free).
- **PDF storage**: New PDFs stored in Cloudflare R2 (`oneboard` bucket). Legacy PDFs served from PostgreSQL BYTEA as fallback. See `storage/r2_storage.py`.
- **AI rate limiting**: Gemini extraction and analytics ask endpoints limited to 10 requests/minute per IP to prevent unbounded API costs.
- **Rate limiting**: Uses rightmost `X-Forwarded-For` IP (proxy-appended, not client-spoofable). See `web/middleware.py`.
- **Container security**: Dockerfile runs as non-root `appuser` (principle of least privilege).

---

## Email

Brevo (formerly Sendinblue) is used for all outbound email. Set `BREVO_API_KEY` env var. Gmail vars (`GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD`) are in render.yaml but **Brevo is the active sender** (`utils/sender.py`).

Contact form input is escaped with `html.escape()` before being included in email body.

---

## Real IP Behind Render Proxy

`request.client.host` always returns the proxy IP on Render. Use the **rightmost** IP in `X-Forwarded-For` (appended by Render's proxy, not spoofable by the client):

```python
xff = request.headers.get("x-forwarded-for", "")
parts = [p.strip() for p in xff.split(",") if p.strip()]
ip = parts[-1] if parts else (request.client.host or "unknown")
```

---

## Environment Variables

| Variable | Required | Purpose |
|----------|----------|---------|
| `DATABASE_URL` | Yes | PostgreSQL connection string |
| `ADMIN_API_KEY` | Yes | Admin endpoint auth |
| `GOOGLE_API_KEY` | Yes | Gemini API (salary extraction + analytics ask) |
| `BREVO_API_KEY` | Yes | Transactional email |
| `ADMIN_EMAIL` | Yes | Where daily stats emails go |
| `BASE_URL` | Yes | `https://oneboardk12.com` in prod, `http://localhost:8000` locally |
| `RUN_SCRAPER` | Prod | Set `true` to enable APScheduler scrape cron |
| `SCRAPE_TIMES` | Prod | Comma-separated 24h times, e.g. `04:00,20:00` |
| `EMAIL_PHYSICAL_ADDRESS` | No | Footer address in emails |
| `KOFI_PAGE_ID` | No | Ko-fi donation widget |
| `STAGING` | Staging | Set `true` to suppress outbound emails **and Slack notify** (logged instead). Do NOT set on prod. |

---

## Running Locally

```bash
# Install dependencies
pip install -r requirements.txt
playwright install chromium

# Set env vars (or export them manually)
export DATABASE_URL="postgresql://..."
export ADMIN_API_KEY="dev-key"
export GOOGLE_API_KEY="..."
export BREVO_API_KEY="..."
export ADMIN_EMAIL="you@example.com"
export BASE_URL="http://localhost:8000"

# Run
uvicorn web.app:app --reload --host 0.0.0.0 --port 8000
```

The scraper cron will NOT run locally unless `RUN_SCRAPER=true`. Safe to omit.

---

## Testing

```bash
python3 -m pytest tests/ -q        # all 2,220 tests
python3 -m pytest tests/ -v        # verbose
python3 -m pytest tests/test_scrapers.py -v   # specific file
```

| Test file | Covers |
|-----------|--------|
| `test_scrapers.py` | Scraper HTML parsing for each ATS platform |
| `test_app_routes.py` | Public pages, admin key protection (33 routes), salary calc, ROI |
| `test_salary_wizard.py` | Salary wizard CRUD: import, rename, audit, history, overrides, status preservation, name normalization, percentage stipends, is_non_union round-trip |
| `test_artemis_main.py` | Orchestrator: run_district, run_district_for_web, fuzzy match |
| `test_artemis_scrapers.py` | Artemis scrapers: BoardBook, DDG, Diligent, Direct, Google, NCTQ |
| `test_email_services.py` | Email generation, subscriber matching, digest formatting |
| `test_salary_validator.py` | Salary sanity bound checks |
| `test_scrape_orchestrator.py` | Orchestrator dedup + upsert logic |
| `test_salary_utils.py` | Step-band conversion, lane sort, filename parsing, title categorization, resolve_floor_match_lane |
| `test_app_helpers.py` | App helper functions |
| `test_oracle_hcm.py` | Oracle HCM scraper |
| `test_api_endpoints.py` | API endpoint integration tests |

**Test coverage is comprehensive.** Gemini extraction has 101 tests (mocked API). `resolve_floor_match_lane()` has 8 tests (mocked cursor). No significant gaps remain.

---

## Known Complexity / Gotchas

- **`app.py` is ~300 lines** — pure wiring after full extraction. All logic lives in `web/routes/`, `web/middleware.py`, and `web/lifecycle.py`. Module-level `__getattr__` proxies `_last_scrape_result`, `_last_scrape_timestamp`, and `_scrape_running` from `web.lifecycle` for `scrape_audit.py` compatibility.
- **Database migrations** use Alembic (`migrations/`). The existing `_create_tables()` in `postgres_db.py` still runs on startup for backwards compat. All NEW schema changes should be Alembic migrations: `python3 -m alembic revision -m "description"`, then `python3 -m alembic upgrade head`.
- **CI/CD** runs on GitHub Actions (`.github/workflows/test.yml`) with a real Postgres 15 service container. All 2,143 tests run on every push to `main`.
- **JobTracker** (`web/services/job_tracker.py`) — hybrid in-memory + Postgres tracker for all long-running jobs (extraction, CBA hunt, bulk dig). Survives restarts/redeploys. On startup, marks orphaned running jobs as "interrupted". Bulk dig jobs track `districts_completed` and can be resumed via `POST /api/admin/bulk-dig/{job_id}/resume`. Check interrupted digs via `GET /api/admin/interrupted-digs`.
- **Single Gemini key** — if it's rotated or rate-limited, salary wizard and analytics "Ask" both break simultaneously.
- **`experience_to_step` vs `max_entry_experience`** — these are mutually exclusive patterns. BVSD uses step-band (no year cap). Most districts use a year cap. Don't set both.
- **`years_credited` must be snapshotted BEFORE `_apply_experience_to_step()`** — the function returns a step number, not years. The note string and `credited_experience` response field must use the pre-conversion value (`years_credited`), not the post-conversion step.
- **PostgreSQL regex in SQL** — use raw strings (`r"""`) for any SQL containing `\d`, `\+`, etc. to avoid deprecation warnings.
- **Staging environment** — `staging` branch deploys to `school-jobs-staging.onrender.com`. Push to staging first, verify, then merge to main. Staging has `STAGING=true` (emails suppressed) and `RUN_SCRAPER=false` (no cron scrapes). To populate staging DB with test data, trigger a manual scrape from the admin panel.
- **PDF serving** — Both salary wizard and CBA PDF endpoints use `StreamingResponse` (not `FileResponse`) to avoid Render gateway 502 timeouts on large files. PDFs are cached to disk after first DB fetch.
- **`posted_date` is normalized at the `JobListing` boundary** — `utils/dates.normalize_posted_date` converts ISO, US slash, long-form month, `.NET /Date(ms)/`, and `datetime` objects to canonical `YYYY-MM-DD`. Unparseable input (e.g. `"Open Until Filled"`) becomes `None`. Downstream consumers (Slack alert, email, JSON-LD `validThrough`, SQL date math) should NOT re-parse — call `parse_posted_date` if a `datetime` is needed. The DB-level `CASE` fallback in `postgres_db.py` is now belt-and-suspenders for legacy rows only.
- **`calculate_lifetime_earnings` shares stipend logic** with `calculate_salary` via `_apply_stipends`. When adding a new stipend type, put it in the helper — both the single-year calculator and the lifetime projection pick it up automatically.
- **Dead-man's switch** — `scripts/deadmans_switch.py` runs as a separate Render Cron Job (hourly). It alerts when `/health` is unreachable or `scrape_runs` is stale beyond 20h. Independent of the web process, so it still fires when the app is crashed. Setup steps in `TROUBLESHOOTING.md`.
- **`/health` is cheap by default** — returns `{"status":"ok"}`. Pool stats are only included when `?verbose=1` is passed. Keeps the dead-man's switch from blowing up logs with internals.

---

## Public Pages

- **Job Board** (`/`) — SPA with views: Browse Jobs, Email Alerts, Add District, FAQ, Contact, Our Data, Privacy
- **Salary Calculator** (`/salary-calculator`) — separate page, navbar synced with main (4 links: Browse Jobs, Email Alerts, Salary & ROI, Our Data). No-CBA districts show orange asterisk tooltip on all modes (single, compare, ROI).
- **Our Data** (`/#data`) — embedded view with dynamic stats + Leaflet map from `/api/data-coverage`
- **Privacy & Ethics** (`/#privacy`) — embedded view, redirects from `/ethics` and `/privacy`
- `/api/data-coverage` — public endpoint, returns district count, district-years, data points, teacher coverage %, and district list with coordinates for the map. No admin key required. Stats are live from the database.

## Admin Dashboard — Scrape Health

The scrape health tab (`/admin/scrape?key=...`) shows per-district health with:
- **Job count** + change vs previous run
- **24h delta** (new jobs found vs prior 24h window)
- **Uptime** — days since last error. Resets to 0 on error/skip. Districts with no errors show days since first run.
- **Status badges**: OK (green), Error (red, clickable for details), Skipped (orange, circuit breaker), Stale (orange, >50% drop), Zero (red), Silent (orange, 3 consecutive zeros), Dx (blue, AI diagnosis available)
- **Reset button** — clears circuit breaker + uptime counter, logs a synthetic scrape run
- **Re-scrape button** — triggers immediate scrape for a single district

### Admin static files

| File | Purpose |
|------|---------|
| `web/static/admin_core.js` | Admin dashboard: scrape health, Trends tab (5 sub-tabs: Salary Trends, Salary Reports, Job Market, Job Reports, Backups), report generators, data export |
| `web/static/admin_salary.js` | Salary wizard admin: district list, PDF upload, extraction review |
| `web/static/admin_artemis.js` | Artemis admin: CBA hunt, bulk dig, resume interrupted digs |

---

## Admin Trends Tab — 5 Sub-Tabs

| Tab | Contents |
|-----|----------|
| Salary Trends | Progression charts, district picker (searchable dropdown, max 4), lane slider, COLA slider, YoY anomalies |
| Salary Reports | State of Metro Salary, Longitudinal Analysis, V2 Custom Salary Comparison (district picker, year range, lane/benchmark/stipend filters, PhD fallback) |
| Job Market | Posting volume (90d), jobs by district, posting duration by role, hot roles, seasonality, duration by district |
| Job Reports | State of Metro Jobs (region dropdown), V2 Custom Hiring Analysis (category checkboxes, region, lookback window) |
| Backups | Salary data export (CSV/JSON), salary schedule PDFs (paginated, 10/ZIP), CBA PDFs (paginated, 10/ZIP) |

All report region dropdowns are **Colorado-only** (no Chicago/Boston).

## Data Export & Backups

- `GET /api/admin/salary-export?fmt=csv` → ZIP with salary_schedules.csv + salary_rules.csv + district_aliases.csv
- `GET /api/admin/salary-export?fmt=json` → single JSON file
- `GET /api/admin/salary-export-pdfs?table=salary&page=1` → ZIP of 10 salary PDFs
- `GET /api/admin/salary-export-pdfs?table=cba&page=1` → ZIP of 10 CBA PDFs

New PDFs are stored in Cloudflare R2 (`storage/r2_storage.py`). Legacy PDFs remain in PostgreSQL (BYTEA) and are served as fallback. Both survive deploys.

## Performance Notes

- **Coverage endpoint** (`/api/admin/salary-coverage`): 60-second cache TTL. Districts with `audit_cleared_at` skip the full row-level audit and return CLEAN immediately. Cache is busted on imports, audit clears, and status changes.
- **`set_salary_status()`**: Auto-resets `hidden_from_calc = FALSE` when status is set to `active`. Also invalidates the `salary_districts` cache.
- **PDF export**: Paginated (10 per ZIP, `ZIP_STORED` — no compression since PDFs are already compressed). Individual PDFs fetched one at a time to avoid OOM on Render's 512MB instance.

## Local Staging Workflow

```bash
staging   # alias — cd to project, source .env.local, run uvicorn on port 8001
```

Workflow: commit → push to staging (`git push origin main:staging`) or test on localhost:8001 → verify → push to main.
`.env.local` contains external DATABASE_URL + API keys (gitignored).

## SEO

- Google Search Console verified (`/google788cae1bbc37be1c.html` route)
- Sitemap at `/sitemap.xml` includes all pages + per-district salary ghost pages
- Titles/descriptions focus on "Colorado Teacher Salary Comparison"
- FAQPage structured data for rich snippets
- **JobPosting JSON-LD** — server-side rendered in `index.html` (not client-side JS) so Googlebot sees it without executing JavaScript. Includes `description`, `jobLocation` (with `addressCountry: US`), `validThrough`, and `hiringOrganization`. Feeds Google for Jobs integration.
- **Title normalization** — ALL CAPS and mostly-caps titles (>50% uppercase) are auto-converted to title case via `_clean_title()`. Preserves acronyms (ECE, STEM, IB) and acronym-number combos (ECE-8, PK-5, K-12).

---

## Artemis — Bulk PDF Acquisition Pipeline

Artemis is the standalone salary/CBA PDF harvester. It discovers, scores, and downloads salary schedules and collective bargaining agreements from district websites.

### Running Artemis

```bash
cd /path/to/project
python3 scripts/tag_districts.py && python3 -m artemis.main
# Direct scraper only:
python3 -m artemis.main --scrapers direct
# Single district:
python3 -m artemis.main --district "Douglas County SD"
# Dry run:
python3 -m artemis.main --dry-run
```

### Architecture

```
artemis/main.py (orchestrator)
  → Phase 1: Scout — each scraper discovers candidates
  → Phase 2: Score — unified scorer ranks all candidates
  → Phase 3: Download — sorted by score, highest first
```

### Scrapers (`artemis/scrapers/`)

| Scraper | Source | Notes |
|---------|--------|-------|
| `direct_crawl.py` | District websites | 3-tier crawl + Playwright + sitemap.xml + Edlio CDN shortcut |
| `boarddocs.py` | BoardDocs portals | 12 districts |
| `boardbook.py` | BoardBook portals | 3 districts |
| `ddg_search.py` | DuckDuckGo | No API key needed |
| `bing_search.py` | Bing Search | Requires API key |
| `google_search.py` | Google Custom Search | Requires GOOGLE_API_KEY + GOOGLE_CSE_ID |
| `wayback.py` | Wayback Machine | Historical PDFs |
| `nctq.py` | NCTQ Teacher Contract DB | 5 Colorado districts mapped |

### Direct Crawl — CMS Support

The direct scraper handles multiple CMS platforms:

- **Finalsite** — PDFs served at `/fs/resource-manager/view/{uuid}` (no `.pdf` extension). Detected by `_is_pdf_link()`. Playwright rendering fallback for JS-heavy pages.
- **Edlio/SharpSchool** — CDN at `cdnsm5-ss*.sharpschool.com`. Probes 19 known salary subdirectories directly, bypassing JS.
- **Schoolblocks** — Standard HTML crawl works.
- **Custom sites** — 3-tier depth crawl: homepage → HR pages → salary sub-pages → deep links.

### Scorer (`artemis/utils/scorer.py`)

Three-tier scoring with relevance gate:

1. **Relevance gate** — must contain at least one salary/CBA keyword anywhere (URL, filename, title, snippet) to score > 0
2. **URL tier** — holy grail keywords (+200), strong match (+100), year bonus (+300), kill words (-1000)
3. **Rich tier** — title/snippet keywords (+150/+75), doc-type phrases (+300), year (+200), recency bonus (+100)

Key scoring decisions:
- "classified" is **NOT** a URL kill word — "Classified Salary Schedule" is a valid document type
- "job description" **IS** a kill word — prevents downloading JDs that contain "teacher"
- Opaque URLs (`resource-manager/view/{uuid}`, `DisplayFile.aspx`) get zero URL-tier score — rich tier must carry them
- `MIN_DOWNLOAD_SCORE = 250` — gate for downloading

### LLM Scorer (`artemis/utils/llm_scorer.py`)

Optional Gemini-powered sidecar for borderline candidates (score 150-249). Reviews link text + PDF first-page text to promote or reject. Requires `GOOGLE_API_KEY` (preferred) or `GEMINI_API_KEY`.

### District Registry

`data/colorado_districts.csv` — columns: district, domain, boarddocs_url, diligent_url, boardbook_url, website_url, portal_type, county, coli_index, hr_salary_url

The `hr_salary_url` column lets the direct scraper skip homepage discovery and start directly from the HR/salary page. Only set for districts where the correct page is known and verified.

### Vault

PDFs download to `OneBoard_Vault/` (configurable via `ARTEMIS_VAULT_PATH` env var):

```
OneBoard_Vault/
  manifest.csv                      ← all downloaded PDFs logged here
  reorg.py                          ← organizes PDFs into year folders
  {safe_slug(district)}/
    direct/     ← from direct_crawl.py
    boarddocs/  ← from boarddocs.py
    boardbook/  ← from boardbook.py
    nctq/       ← from nctq.py
    2024-2025/  ← organized by reorg.py
    2025-2026/
```

Run `python3 reorg.py --dry-run` to preview, `python3 reorg.py` to organize into year folders. Handles opaque UUID filenames by reading PDF content for classification.
