# OneBoard K12 — Architecture Guide for Claude
<!-- Last synced: 2026-12-07 -->

## What Is This

> **Status (2026-12):** the web app below is frozen (Render service and DB gone). The only live code is **`jobsweep/`**, a personal, private weekly leadership-job sweep (Denver Metro + Chicago North Shore/North Side). Read `jobsweep/README.md` first for anything jobsweep: target profile, failure recovery (retry → snapshots → stale carry-forward), skip ledger, page build, launchd wrapper. Run `.venv/bin/python -m pytest tests/jobsweep -q`. Never make it public.

OneBoard (oneboardk12.com) is a K-12 job + salary intelligence platform. Scrapes 50+ districts, normalizes listings, serves a public job board + salary calculator (89% of CO teachers, 20+ districts). FastAPI on Render (Docker + Postgres). Production = `main`. Local staging on port 8001 (`staging` alias).

## Ground Rules

- **Don't refactor and add features in the same change.** Fix bugs in isolation; add features in isolation.
- **Run tests after every non-trivial change**: `python -m pytest tests/ -q` (3,050+ tests, all must pass).
- **`web/app.py` stays ~350 lines** — pure wiring. Logic lives in `web/routes/`, `web/middleware.py`, `web/lifecycle.py`.
- **No over-engineering.** No abstractions for one-time use. No error handling for impossible scenarios.
- **Staging-first deploys.** `main` (local) → push to `staging` branch → verify on `school-jobs-staging.onrender.com` → fast-forward `main`. Never push directly to main.
- **Documentation & process:** Update the `Last synced` date on every commit that touches CLAUDE.md.
- **Loose TypeScript checking on frontend:** `npx tsc` validates `web/static/*.js` files without a build step. Uses `tsconfig.json` with `allowJs: true, checkJs: true, noEmit: true, strict: false`. Add JSDoc annotations (`@param`, `@returns`) to key functions. ~436 type errors on initial run (mostly untyped DOM queries). No build step, not blocking deployment.

## Architecture

```
Browser → FastAPI web service (web/app.py, SCHEDULER_ROLE=web — HTTP only)
Render worker (scripts/run_scheduler.py, SCHEDULER_ROLE=worker) → APScheduler cron
Both → PostgreSQL (postgres_db.py)
     → Scrapers (10 ATS adapters)
     → Gemini API (PDF extraction, diagnostics)
     → Brevo API (transactional email)
```

In-process services: `ScrapeOrchestrator`, `ScrapeAnomaly`, `ScraperDiagnostics`, `EmailService`, `gemini_extraction` (CBA Hunt was deleted — Artemis is the sole PDF search). All cron jobs register centrally in `web/services/scheduler_jobs.py`, gated by `SCHEDULER_ROLE` (`web` = none, `worker` = all, `both` = legacy/staging/local). Worker runs: lightweight scrapes (`SCRAPE_TIMES`, 04:00 + 20:00), heavyweight (Playwright) +2h, silent-zero rescue +15min, email jobs (07:00 stats, 08:30 subscriber alerts, 14:00 personal Slack, 14:01 Carla charter email), Wayback queue drain/stager/progress, zombie sweep 03:30, PDF vault check 05:00, weekly LLM monitors. Dead-man's switch stays a separate Render Cron — must fire even if web AND worker are dead.

**Charter ELA/ELD alert**: daily email to Carla at 14:01 UTC (`email_cron._send_carla_charter_alert`, template `charter_alert_email.py`, sent via Brevo). Covers the 3 non-PERA Denver charter networks wired as registry districts: DSST Public Schools (Workday), KIPP Colorado (JazzHR), Rocky Mountain Prep (JazzHR).

## File Map

| Path | Purpose |
|------|---------|
| `web/app.py` | FastAPI wiring (~350 lines) |
| `web/lifecycle.py` | Background jobs, startup/shutdown, scheduler |
| `web/middleware.py` | Rate limiting, redirects, security headers, pageviews |
| `web/routes/public.py` | Public pages, sitemap, robots, SEO |
| `web/routes/jobs.py` | Job board + district API (extracted from app.py) |
| `web/routes/admin.py` | Admin dashboard, stats API, scrape test, salary import |
| `web/routes/subscribers.py` | Subscriber CRUD, contact, district request |
| `web/routes/scrape_audit.py` | Scrape audit (health, status, trigger, rescrape, dismiss) |
| `web/routes/salary_wizard.py` | Salary wizard CRUD |
| `web/routes/salary.py` | Public + admin salary API |
| `web/routes/analytics.py` | Analytics endpoints |
| `web/routes/reports.py` | Reports (State of Metro, Longitudinal, V2 Custom) |
| `web/routes/artemis.py` | Artemis admin (single-district run, bulk dig/discover, wayback queue, coverage metric) |
| `web/routes/gemini.py` | Gemini extraction endpoints |
| `web/routes/comp_lab.py` | Comp Lab admin endpoints (analyses meta, run, run-multi) |
| `web/services/email_cron.py` | Scheduled email jobs (stats, subscribers, Slack, charter alert) |
| `web/services/email_service.py` | Gmail SMTP sender (scrape audit email) |
| `web/services/charter_alert_email.py` | Branded HTML for charter ELA/ELD alert email |
| `web/services/scheduler_jobs.py` | Central APScheduler job registration (`SCHEDULER_ROLE` gate) |
| `web/services/scrape_orchestrator.py` | Fan-out scrape, dedup, upsert, self-heal |
| `web/services/scrape_anomaly.py` | Consecutive zeros / rolling avg / malformed detection |
| `web/services/scraper_diagnostics.py` | AI diagnosis on circuit-broken scrapers |
| `web/services/silent_zero_rescue.py` | Sequential retry drain for silent-zero districts |
| `web/services/gemini_extraction.py` | PDF → salary grid via Gemini |
| `web/services/gemini_budget.py` | Shared monthly Gemini spend cap (DB-persisted, email on breach) |
| `web/services/gemini_cache.py` | Extraction job-state disk cache (redeploy breadcrumbs) |
| `web/services/gemini_categorizer.py` | Gemini fallback title categorizer (batched, capped) |
| `web/services/gemini_location_inferrer.py` | Gemini fallback for missing job locations (cached, batched) |
| `web/services/salary_validator.py` | Salary/experience sanity bounds |
| `web/services/lane_fallback.py` | Shared lane fallback chain (calculator + Comp Lab) |
| `web/services/job_ranking.py` | Front-page 70/30 job ranking + geographic diversity |
| `web/services/comp_lab.py` | Comp Lab — 13 named analyses (4,100+ lines, largest service) |
| `web/services/comp_memo.py` | Comp Lab memo renderer (self-contained HTML, inline SVG charts) |
| `web/services/comp_summary_llm.py` | Gemini exec summary for memos (number-consistency checked) |
| `web/services/union_names.py` | District → local teachers' association names |
| `web/services/coverage_metric.py` | L0–L5 acquisition coverage tiers per district/state |
| `web/services/email_report_builder.py` | HTML for daily stats email |
| `web/services/task_resumption.py` | Bulk dig resume across redeploys |
| `web/services/job_tracker.py` | Hybrid in-memory + Postgres job tracker |
| `web/static/salary_calculator.js` | Salary wizard frontend (multi-step, compare, ROI) |
| `web/static/lane_roi_calculator.js` | Degree ROI calculator (compounding COLA math) |
| `web/static/app.js` | Job board frontend |
| `web/static/admin_core.js` | Admin scrape health, Trends tab, reports |
| `web/static/admin_salary.js` | Salary wizard admin |
| `web/static/admin_artemis.js` | Artemis admin (bulk dig, discovery) |
| `web/static/admin_comp_lab.js` | Comp Lab admin frontend (`window.renderCompLab`) |
| `storage/postgres_db.py` | All SQL (~5,500 lines, ThreadedConnectionPool) |
| `storage/models.py` | `JobListing` dataclass — normalizes dates at construction |
| `scrapers/` | One file per ATS, all extend `BaseScraper` |
| `utils/text_match.py` | Categorization + exclusions (word-boundary regex) |
| `utils/dates.py` | Canonical `posted_date` parser |
| `utils/sender.py` | Brevo wrapper |
| `utils/slack.py` | Slack webhook (suppressed when STAGING=true) |
| `scripts/diff_categorization.py` | Categorization diff tool |
| `scripts/llm_categorization_monitor.py` | Weekly LLM correction loop |
| `scripts/exclusion_coverage_check.py` | Weekly Slack alert if rollup coverage <85% |
| `scripts/deadmans_switch.py` | Standalone Render cron — health + scrape freshness |
| `scripts/run_scheduler.py` | Worker entrypoint — BlockingScheduler with all cron jobs |
| `scripts/pdf_vault_check.py` | Daily R2/BYTEA PDF integrity check + auto-recovery |
| `scripts/brevo_suppression_sync.py` | Daily Brevo blocked/unsub sync → `subscribers.active` |
| `config/job_titles.txt` | Category patterns + exclusions (`!`-prefixed) |
| `config/exclusion_rollups.json` | Admin rollup definitions |
| `config/district_registry.yaml` | District list (name, URL, scraper type, region) |

## Database

`psycopg2.pool.ThreadedConnectionPool` (min=2, max=20). All queries parameterized. `_create_tables()` runs on startup; new schema changes go through Alembic (`migrations/`).

Hot-path indexes: `idx_jobs_district_cat_active`, `idx_salary_rules_active`, `idx_salary_rules_status`, `idx_scrape_runs_time`.

| Table | Purpose |
|-------|---------|
| `jobs` | Listings; `is_active`; `job_id` = SHA-256 of district+title+location (URL deliberately excluded — URLs change, jobs don't) |
| `salary_schedules` | Step-and-lane grids; unique on (district, school_year, experience_years, lane) |
| `salary_rules` | Per-district `max_entry_experience`, `stipends` JSONB, `extra_rules` JSONB |
| `districts` | Registry + `is_active`, `needs_repair`, `diagnosis`, `diagnosed_at` |
| `subscribers` | JSONB prefs |
| `scrape_runs` | Per-run history + `scraper_failures` |
| `pageviews` | IP-hashed analytics |
| `wayback_queue` | DB-backed Wayback work queue (drained by worker + GH Actions) |
| `silent_zero_queue` | Districts flagged for the sequential rescue pass |
| `scheduler_heartbeat` | Worker role + timestamp; read by `/api/admin/worker-status` |
| `gemini_spend_monthly` | Monthly Gemini spend meter (budget cap) |
| `title_categorizations` / `location_inferences` | Gemini decision caches |

`extra_rules` JSONB keys: `experience_to_step` (band list `[{min, max, step}]`), `hard_to_fill_max_experience`, `longevity_notes`, `longevity_bonuses`, `further_incentives_notes`.

## Salary Calculator

Flow (`/api/calculate-salary`, `/api/salary-compare`):

1. Validate input (`salary_validator.py`).
2. Load `salary_rules`.
3. **Cap experience**: `credited_exp = min(experience, max_entry_experience)`. **Snapshot `years_credited` here, before step conversion** — note string + `credited_experience` response field must use this pre-conversion value.
4. Step-band: `_apply_experience_to_step(credited_exp, extra_rules)` for districts like BVSD that store rows as step numbers, not years.
5. Lane fallback: shared chain in `web/services/lane_fallback.py` (PhD → EdD → MA+90 → … → MA+15 → MA; BA ladder likewise). Used by calculator AND Comp Lab — edit in one place only.
6. Graduate-credit floor match: `db.resolve_floor_match_lane(district, year, base_deg, credits)`.
7. Lookup in `salary_schedules`.
8. Add stipends (NBCT, bilingual, SpEd, hard-to-fill). Supports flat (`nbct: 5000`) and percentage (`sped_pct: 5.0`).
9. Re-validate, return.

`calculate_lifetime_earnings` shares stipend logic via `_apply_stipends`.

**BVSD step-band**: rows 0–3, no year cap (`max_entry_experience = NULL`). Step conversion *is* the cap. `experience_to_step` and `max_entry_experience` are mutually exclusive — never set both.

### CBA extraction (Salary Wizard) — safety rules

Admin uploads PDF → stored in `data/wizard_pdfs/` → `gemini-2.5-flash` → JSON → admin reviews → `replace_salary_schedule()` UPSERTs to DB.

- **UPSERT, never DELETE+INSERT.** A 2026-03-16 incident wiped a clean schedule when re-import was treated as replace. Only rows the admin explicitly removes are deleted. Don't "optimize" this back.
- All write endpoints normalize district names via `_normalize_district_name()`. "N/A"/"UNKNOWN"/"TBD" rejected. Aliases in `web/utils/salary_names.py`.
- Import preserves existing status (archived stays archived). Only brand-new imports land in "staged".
- Rename merges into target — never deletes target data.
- `is_non_union`, `hidden_from_calc`, `audit_overrides` preserved across saves and year changes.
- Percentage stipends (`_pct` keys) parsed as float.
- **Salary validation is enforced at the DB boundary.** `upsert_salary_schedule` + `replace_salary_schedule` run `validate_salary_amount` + `validate_experience_years` before any write.
- **Gemini truncation is hard-fail.** If `candidates_token_count` hits cap mid-JSON, `gemini_extraction` raises rather than returning partial.

Extraction + CBA jobs tracked via `JobTracker` (in-memory + Postgres write-through). Survives restarts. Both have Cancel buttons.

## Comp Lab (admin Trends → Comp Lab)

1-page comp memos for HR teams / union researchers. 13 named analyses in `web/services/comp_lab.py`, all returning the same dict shape so `comp_memo.py` renders any identically. Two narratives per analysis (HR vs union framing; union view pulls "Prepared for" from `union_names.py`). Endpoints: `GET /api/admin/comp-lab/analyses`, `POST .../run`, `POST .../run-multi` (frontend caps: 3 analyses, 25 peers).

Invariants (from docstrings):
- Memo HTML is fully self-contained (inline styles, injected as innerHTML). CSP forbids Chart.js — charts are inline SVG.
- Three defensibility layers on every memo: audit-trail `span.audit-num` with `data-source`, missing-data disclosure when <70% of peers have data, fixed scope footer.
- District naming drift ("School District" vs "SD") — reuse the `coverage_metric.py` variant pattern; never crash on a missing peer.
- `admin_comp_lab.js` keeps `FALLBACK_NEEDS` as a mirror of `ANALYSIS_CATALOG[].needs` — keep in lockstep.
- LLM exec summary (`comp_summary_llm.py`, Gemini 2.5 Flash) is optional and silent-fail: number-consistency-checked against the facts brief, one retry, then memo renders without it.

## Job Categorization

`utils/text_match.py` categorizes into buckets and applies exclusions. Five layers: exclusions → cache → category overrides → regex → Gemini fallback.

**Word-boundary matching for exclusions** (`_compile_exclusion`). Punctuation-anchored patterns (`aide-`, `ns manager,`) skip boundary on the punctuation side. Fixes: `!bond` matching "Carbondale", `!intern` matching "Boston International", etc.

**Selective word-bound for categories** (`_category_match`): single-word alphanumeric → `\b\b`; multi-word phrases stay substring; hyphenated/punctuated stay substring.

**Suffix-aware exclusions**: trailing `+` opts into auto-pluralization (`!tutor+` → tutor/tutoring/tutored/tutors). E-drop applied before `-ing`/`-ed`.

Priority order in `matches_any_title()`:
1. `_CATEGORY_OVERRIDES` (hardcoded, e.g. `"dual language" → "elementary"`)
2. Title-only: `executive`, `senior_admin`, `school_admin`, `instructional_coach`, `summer_school`, `student_support`
3. Title+location: `early_childhood`, `sped`, `elementary`, `secondary`
4. Combined text for remaining categories

`matches_any_title_with_attribution()` returns `(category, matched_pattern, section_name)` — orchestrator stores attribution in cache for replay.

**Allowlist**: phrases that bypass exclusion (e.g. `"teacher of the deaf"` overrides `!deaf`). Invariant test enforces every allowlist phrase has a category pattern.

**Cache** (`title_categorizations`): `(title_lower → category, confidence, source, matched_pattern, decided_by_section, config_section_hash)`. Per-section invalidation on startup via `db.invalidate_stale_categorizations()` — preserves `source='manual'` and Gemini decisions. Orchestrator retries regex on `__UNKNOWN__` cache hits.

### Adding exclusions

1. Add `!term` (or `!term+`) to `config/job_titles.txt`.
2. Migration in `_create_tables()` to deactivate existing matches: `UPDATE jobs SET is_active = FALSE WHERE LOWER(title) LIKE '%term%'`.
3. Run diff tool to verify.

### Diff tool

```bash
python -m scripts.diff_categorization                           # cache vs current matcher
python -m scripts.diff_categorization --before-config HEAD~1    # vs git ref
python -m scripts.diff_categorization --probe '!coordinator'    # what does new pattern match
python -m scripts.diff_categorization --explain "7th Grade Science Teacher" --location "Carbondale"
python -m scripts.diff_categorization --regression-class win    # filter to wins
```

Buckets: `regression | recategorization | win | informational`. Default lookback 365d. Diff mode bypasses cache + Gemini.

### Invariants (`tests/test_categorization_invariants.py`)

1. **Allowlist coupling** — every `_ALLOWLIST` entry produces a categorizable title.
2. **Must-classify / must-exclude** — curated titles must categorize or stay excluded.

### Exclusion rollups (`config/exclusion_rollups.json`)

Excluded Jobs panel groups raw `!pattern`s into ~25 buckets. Loaded once at module import in `web/routes/admin.py`, embedded via Jinja `tojson` as `window.EXCLUSION_ROLLUPS`. Two title-aware routers stay inline in `admin_core.js` (`_technicianBucket`, `_llmManualBucket`).

Coverage telemetry shows "X% in named rollups". Below 85% → tail growing. Auto-suggester lists top 10 unrolled raw reasons.

`tests/test_exclusion_rollups.py`:
- `test_every_exclusion_has_rollup_home` — every `!pattern` matches a rollup or is in `tests/exclusion_rollup_orphans.txt` (ratchet snapshot).
- `test_technician_router` + `test_llm_manual_router` — locked router behavior.

### LLM weekly loop

`scripts/llm_categorization_monitor.py` runs Mondays 06:00 UTC. Targeted ~75 cached decisions across five buckets. Mismatches >0.7 confidence flip to `reviewed=FALSE` for `/admin/review-queue`. ~$0.10/run.

`scripts/exclusion_coverage_check.py` runs Mondays 06:30 UTC. Slack alert if 7d coverage <85% AND sample ≥50.

`scripts/uncertainty_cluster_flagger.py` runs Tuesdays 06:00 UTC — Slacks clusters of similarly-shaped titles the categorizer is repeatedly uncertain about. `scripts/active_board_sweeper.py` runs Wednesdays 06:00 UTC — Gemini re-checks live board jobs (`is_active=TRUE`), mismatches go to the Review Queue.

## Scraper Architecture

All extend `BaseScraper`. Playwright scrapers share a single browser via `BaseScraper._get_browser()` / `_new_context()`.

| Scraper | File | Type |
|---------|------|------|
| AppliTrack/Frontline | `applitrack.py` | REST (~70% of districts) |
| RedRover K12 | `redrover.py` | Playwright |
| SchoolSpring | `schoolspring.py` | REST |
| Oracle HCM | `oracle_hcm.py` | Playwright |
| Workday | `workday.py` | JSON API |
| PeopleSoft | `browser_scraper.py` | Playwright |
| EdJoin | `edjoin.py` | REST |
| Infor/Paradox | `infor_paradox.py` | Preloaded JSON |
| JazzHR/Resumator | `jazzhr.py` | Server-rendered HTML (KIPP CO, Rocky Mountain Prep) |
| Generic HTML | `generic_html.py` | BeautifulSoup |

### Cross-scraper hardening contract

All scrapers follow these points so anomaly detection can distinguish "blocked" from "silent zero":

1. **Re-raise `ScraperBlocked` before any generic `except Exception`.** 403/429 must propagate, including in probe loops + pagination.
2. **Content-marker sniff on empty parse.** If page returned valid-looking content but parser got 0, raise `ScraperBlocked(status_code=503)` instead of `[]`.
3. **Pure-parser unit test** for each scraper using canned response bytes.
4. **Count discarded rows** with `self._note_skip(reason, sample)` (skip ledger on `BaseScraper`; set `self.reported_total` when the board reports a count). A bare `continue` in a parse loop is a silent drop. Done in Taleo, AppliTrack, RedRover, SchoolSpring, Workday, Oracle HCM.
5. **A pagination loop that stops early with a partial list raises `ScraperBlocked`** (never returns the partial as success). Empty-on-first-page still returns `[]` so per-scraper fallbacks run. Done in SchoolSpring, Workday, Oracle HCM; Taleo already did.

AppliTrack-specific: browser-like headers, `allow_redirects=False` (manual handling — base pages redirect through `default.aspx` and corrupt `Output.asp` paths), batch DOM extraction, pre-compiled regex.

PeopleSoft (Fluid 9.2+) gotchas — verified live against Jeffco 2026-05-02:
- Bare component URL drops on a tile-menu landing page. Always deep-link with `?Page=HRS_APP_SCHJOB_FL&Action=U` to land directly on Search Jobs results.
- Job grid lives inside `#ptifrmtgtframe` iframe. JS evaluation must run on the actual `Frame` object (`page.frames`), not `FrameLocator` (which has no `.evaluate()`).
- Pagination is via a `<div class="ps_box-more">more</div>` sibling of the grid container — NOT an anchor, NOT a `submitAction_win0` button, NOT a Next button. Click that DIV repeatedly until row count reaches the displayed total ("X jobs found"). `PTS_MORE$N` anchors are facet-expanders, not job pagination.
- Job rows are `<li id="HRS_AGNT_RSLT_I$0_row_N">`. The text-based parser only sees rows that are visible — DOM may have all rows but virtualization hides them. The "more" click un-virtualizes the next 50.

### Anomaly detection (`scrape_anomaly.py`)

After each scrape: (1) consecutive zeros (3+ → circuit breaker `needs_repair=True`), (2) >50% drop from 7d avg, (3) >20% missing title/URL → degraded. Alerts via Discord/Slack webhooks.

False-positive guards (2026-05-02):
- Consecutive-zero alerts require ≥1 nonzero run in the past 30d before firing — districts that legitimately post 0 jobs for stretches (Pueblo D60/D70 in summer) no longer trip the breaker.
- Peak-drift alerts during May–July require >50% drop (vs. default 25%). End-of-school-year ramp-down is normal, not scraper drift.

### Self-healing & diagnostics

- Circuit breaker after 3 consecutive zero runs. Skipped by orchestrator.
- Each scrape cycle, up to 2 broken districts auto-retry (24h cooldown).
- AI diagnosis: Gemini reviews HTML + recent errors → stored in `districts.diagnosis`, email to `ADMIN_EMAIL`, blue "Dx" badge. Clearing breaker clears diagnosis.
- AI diagnosis ALSO fires on 3 consecutive `status=fail` runs (raised exceptions / ScraperBlocked), not just zero-with-success — so Jeffco-class breakage gets diagnosed instead of going dark.

### Consult Gemini for hard problems

`scripts/consult_gemini.py` — CLI that sends a problem + optional file context to Gemini Pro. Has its own `$25/mo` budget cap (separate from production Gemini budget) tracked in `data/consult_budget.json`. Use for: stuck debugging where a different training family's perspective helps (the Jeffco grid-scroll fix was a 3-iteration consult). Source `.env.local` first to get `GOOGLE_API_KEY`. Default model is `gemini-2.5-pro`.

## Rate Limiting & Security

Token-bucket middleware tiers: `read` 60/min (jobs/districts/positions), `calc` 30/min (salary endpoints), `write` 15/min (subscribers/contact), `sensitive` 5/min (preview/test alert). Uses rightmost `X-Forwarded-For` IP.

- **Auth**: `ADMIN_API_KEY` via `secrets.compare_digest()`. All admin routes use `Depends(require_admin)`.
- **SQL**: 100% parameterized. f-strings only for SQL structure, never values.
- **XSS**: Frontend `esc()` / `escapeHTML()`. Jinja2 auto-escape on all templates.
- **Headers**: `X-Frame-Options`, `X-Content-Type-Options: nosniff`, HSTS, Referrer-Policy, CSP (self + Google Fonts + Leaflet + Ko-fi).
- **SSRF**: `/api/admin/proxy-pdf` validates scheme, blocks private/loopback/link-local/multicast.
- **Input**: Pydantic on all public endpoints with size + format constraints.
- **Errors**: Generic messages to clients, full details server-side.
- **File uploads**: PDF extension + magic bytes, 20MB / 200-page cap, disk space check.
- **PDFs**: New → Cloudflare R2 (`oneboard` bucket). Legacy → Postgres BYTEA fallback (`storage/r2_storage.py`).
- **AI rate limit**: Gemini extraction + analytics ask = 10 req/min/IP.
- **Container**: Non-root `appuser`.

Contact form input escaped with `html.escape()` before email body.

## Why we did it this way

Don't "fix" these without reading the why:

- **APScheduler in a dedicated Render worker (`SCHEDULER_ROLE`)** — split from web 2026-05 so a slow scrape / Wayback OOM can't 502 the user-facing service. Staging + local keep the legacy single-process layout (`SCHEDULER_ROLE=both`). Worker heartbeats to DB every minute; web reads it via `/api/admin/worker-status`. Dead-man's switch still separate so it fires when both are dead.
- **psycopg2 + threaded pool (not async)** — work is CPU-bound on parsing/PDF. Async adds complexity without throughput on Starter.
- **No Sentry** — Render captures stdout; anomaly + AI diagnostics + dead-man's cover silent breakage. Solo project.
- **Salary wizard UPSERT (not DELETE+INSERT)** — see 2026-03-16 incident above.
- **`job_id` excludes URL** — URLs change (redirects, query params, CMS migrations); jobs don't. Including URL would re-create every listing on ATS config tweaks.

## Environment Variables

| Variable | Required | Purpose |
|----------|----------|---------|
| `DATABASE_URL` | Yes | Postgres |
| `ADMIN_API_KEY` | Yes | Admin auth |
| `GOOGLE_API_KEY` | Yes | Gemini (extraction + analytics ask) |
| `BREVO_API_KEY` | Yes | Email |
| `ADMIN_EMAIL` | Yes | Daily stats recipient |
| `BASE_URL` | Yes | `https://oneboardk12.com` prod / `http://localhost:8000` local |
| `SCHEDULER_ROLE` | Prod | `web` (HTTP-only, no cron) / `worker` (all cron) / `both` (staging + local default) |
| `RUN_SCRAPER` | Prod | `true` enables scrape cron (legacy; web ignores it when `SCHEDULER_ROLE=web`) |
| `SCRAPE_TIMES` | Prod | e.g. `04:00,20:00` (worker only) |
| `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD` | Prod | Gmail SMTP (scrape audit email) |
| `SLACK_WEBHOOK_URL` | No | Slack alerts; silent no-op if unset |
| `STAGING` | Staging | `true` suppresses email + Slack. **Do NOT set on prod.** |
| `WAYBACK_DISABLED` | No | `true` on worker pauses Wayback queue drain/stager/progress jobs |
| `SILENT_ZERO_RESCUE_DISABLED` | No | Kill switch for the silent-zero rescue pass |
| `GUEST_API_KEY` | No | Guest-role auth (guest salary portal) |
| `EMAIL_PHYSICAL_ADDRESS`, `KOFI_PAGE_ID` | No | Optional |

## Running Locally

```bash
pip install -r requirements.txt
playwright install chromium
# export DATABASE_URL, ADMIN_API_KEY, GOOGLE_API_KEY, BREVO_API_KEY, ADMIN_EMAIL, BASE_URL
uvicorn web.app:app --reload --host 0.0.0.0 --port 8000
```

`staging` alias: cd to project, source `.env.local` (gitignored, has external DB + keys), uvicorn on port 8001.

Scraper cron does NOT run locally unless `RUN_SCRAPER=true` (and `SCHEDULER_ROLE` ≠ `web`).

## Testing

```bash
python3 -m pytest tests/ -q              # all 3,050+
python3 -m pytest tests/test_scrapers.py -v
```

CI runs on GitHub Actions with a real Postgres 15 service container on every push to `main`.

## Gotchas

- **`years_credited` snapshot** must happen *before* `_apply_experience_to_step()` — that function returns a step number, not years.
- **`experience_to_step` vs `max_entry_experience` are mutually exclusive.**
- **PostgreSQL regex in SQL** — use raw strings (`r"""`) for `\d`, `\+`.
- **PDF serving** uses `StreamingResponse` (not `FileResponse`) to avoid Render gateway 502 timeouts. Cached to disk after first DB fetch.
- **`posted_date` normalized at `JobListing` boundary** via `utils/dates.normalize_posted_date`. Don't re-parse downstream — use `parse_posted_date` if you need a `datetime`. The DB-level `CASE` fallback is belt-and-suspenders for legacy rows only.
- **Single Gemini key** — rotation/rate limit breaks salary wizard *and* analytics simultaneously.
- **`/health` is cheap by default** — pool stats only with `?verbose=1`.
- **`app.py` module-level `__getattr__`** proxies `_last_scrape_result`, `_last_scrape_timestamp`, `_scrape_running` from `web.lifecycle` for `scrape_audit.py` compat.
- **Title normalization**: ALL CAPS / >50% caps auto-converted via `_clean_title()`. Acronyms preserved (ECE, STEM, IB, ECE-8, PK-5, K-12).
- **JSON-LD JobPosting** rendered server-side in `index.html` (not client-side JS) so Googlebot sees it without executing JS.

## Admin Dashboard

- **Scrape health** (`/admin/scrape?key=...`): job count + delta, 24h delta, uptime, status badges (OK / Error / Skipped / Stale / Zero / Silent / Dx). Reset + re-scrape buttons.
- **Job Pipeline tab** (formerly Scrape Audit): two sub-tabs — Scraper, Job Categorization. Both have a state filter (All/Colorado/Chicago/Boston) derived from `region`.
- **Trends tab**: 6 sub-tabs — Salary Trends, Coverage, Salary Reports, Job Market, Job Reports, Comp Lab. Report region dropdowns are CO-only. (Backups panel still exists in the template but is no longer reachable from the nav.)

### Backups / Export

- `GET /api/admin/salary-export?fmt=csv|json`
- `GET /api/admin/salary-export-pdfs?table=salary|cba&page=N` (10/ZIP, `ZIP_STORED`)

### Performance

- `/api/admin/salary-coverage` has 60s cache TTL; districts with `audit_cleared_at` skip full audit.
- `set_salary_status()` auto-resets `hidden_from_calc=FALSE` when status → `active`. Busts `salary_districts` cache.

## Public Pages

- Job board (`/`) — SPA: Browse, Email Alerts, Add District, FAQ, Contact, Our Data, Privacy.
- Salary calculator (`/salary-calculator`) — separate page, no-CBA districts get orange asterisk tooltip.
- Our Data (`/#data`) — Leaflet map from `/api/data-coverage` (public).
- Privacy (`/#privacy`) — `/ethics` + `/privacy` redirect here.

## SEO

- Search Console verified (`/google788cae1bbc37be1c.html`).
- `/sitemap.xml` includes per-district salary ghost pages.
- FAQPage + JobPosting structured data.

---

## Artemis — Bulk PDF Acquisition

Standalone salary/CBA PDF harvester.

```bash
python3 scripts/tag_districts.py && python3 -m artemis.main
python3 -m artemis.main --scrapers direct
python3 -m artemis.main --district "Douglas County SD"
python3 -m artemis.main --dry-run
python3 -m artemis.main --stage       # after download, push confirmed PDFs to wizard as status='staged'
python3 -m artemis.main --skip-fresh  # skip districts harvested successfully <60 days ago
python3 -m artemis.main --state delaware  # per-state CSV; --state all merges every data/*_districts.csv
```

Phases: scout (per scraper) → score (unified) → download (highest first). With `--stage`, Artemis additionally posts today's downloaded salary/CBA pairs to `/api/admin/salary-wizard/import` so they land as `salary_rules.status='staged'` for human review (refuses to overwrite any combo already `active` or `archived`). See `artemis/stager.py`.

- `--skip-fresh` — skip districts whose `last_artemis_success_at` is within 60 days.
- `--gap-aware` — ON by default (opt out via `--no-gap-aware`). Queries `salary_rules` per district for missing-year gaps (`artemis/utils/gap_hunter.py`) and passes them to `wayback.discover_per_year` as target years. Requires `DATABASE_URL`.
- `--state {name}` — reads `data/{state}_districts.csv` (lowercased; per-state CSVs landed with the NCES import). `--state all` merges every `data/*_districts.csv`, CO first, dedup by name. Default reads `data/colorado_districts.csv`.

Scrapers (`artemis/scrapers/`):

| Scraper | Purpose |
|---------|---------|
| `direct_crawl` | 3-tier crawl + Playwright + sitemap + Edlio CDN |
| `boarddocs` / `boardbook` / `diligent` | Board meeting portals (one fires per district based on `portal_type`) |
| `ddg_search` / `bing_search` | Site-restricted search engines |
| `wayback` | Internet Archive CDX with per-year iteration (v2 #2). Persistent IP-throttle backoff (4h on 403, 30min on 429-burst); state in `{vault}/wayback_backoff.json` survives process restarts |
| `nctq` | National Council on Teacher Quality contract DB |
| `union_associations` | Local teachers'-union sites (AEA, DCTA, PEA, CSEA, ECEA, JCEA, BVEA, CCEA) (v2 #3) |
| `html_render` | Tier-3 fallback: when a page has year+role+table-shape but no PDF, render via Playwright `page.pdf()` (Brighton 27J class) (v2 #5) |
| `google_drive_public` | Public Drive folder enumeration via data-id sniff + anchor-regex; supports Sheets→PDF export. Fires only when registry has `drive_url` (v2 #6) |
| `news_search` | DDG site-restricted across CO news outlets (Chalkbeat, Denver Post, Gazette, Durango Herald, etc.) for "[district] negotiated agreement filetype:pdf" |
| `casb_wayback` | Wayback CDX of statewide associations (CASB, Colorado EA) filtered by district-distinctive tokens |
| `propublica_990` | ProPublica Nonprofit Explorer API → recent Form 990 PDFs for the local teachers' association (some carry CBA as Schedule O exhibit) |
| `cde_transparency` | CDE Financial Transparency portal scrape (best-effort; rarely yields step-and-lane schedules but cheap to run) |

Google Custom Search scraper was retired — produced 0 files in production.

Wayback also runs as a DB-backed `wayback_queue` drained by the worker: 10-min drain (`scripts/wayback_worker.py`), 15-min stager to wizard (`scripts/wayback_stager.py`), hourly Slack progress report. Pause all three with `WAYBACK_DISABLED=true` on the worker. A parallel GitHub Actions drain (`.github/workflows/wayback-drain.yml`) runs the same worker from Azure IPs to spread Wayback's per-IP throttling.

Direct crawl CMS support: Finalsite (`/fs/resource-manager/view/{uuid}`, no `.pdf` ext, Playwright fallback), Edlio/SharpSchool (CDN at `cdnsm5-ss*.sharpschool.com`, probes 19 known salary subdirs), Schoolblocks (standard), custom (3-tier: homepage → HR → salary → deep).

### Scorer (`artemis/utils/scorer.py`)

Three tiers + relevance gate. Must contain salary/CBA keyword anywhere to score >0. URL tier: holy-grail keywords (+200), strong match (+100), year (+300), kill words (-1000). Rich tier: title/snippet (+150/+75), doc-type (+300), year (+200), recency (+100). `MIN_DOWNLOAD_SCORE = 250`.

- "classified" is **NOT** a kill word ("Classified Salary Schedule" is valid).
- "job description" **IS** a kill word.
- Opaque URLs (UUID viewers, `DisplayFile.aspx`) get zero URL-tier — rich tier must carry.

Optional `llm_scorer.py` (Gemini) reviews borderline 150–249 candidates.

### Vault

Downloads to `OneBoard_Vault/` (`ARTEMIS_VAULT_PATH`):

```
OneBoard_Vault/
  manifest.csv
  reorg.py
  {safe_slug(district)}/
    direct/  boarddocs/  boardbook/  nctq/
    2024-2025/  2025-2026/
```

`python3 reorg.py --dry-run` → preview, then `python3 reorg.py` to organize. Reads PDF content for opaque-UUID classification.

District registry: `data/colorado_districts.csv`. `hr_salary_url` column lets direct scraper skip discovery — only set when verified.

`scripts/discover_district.py` — auto-domain acquisition tool. Outputs domain, board portal URL, salary schedule URL, AND CBA URL — these are often separate pages on a district site (BVSD combines them; many districts have `/staff/master-agreement` for CBA and `/staff/salary-schedules` for salary on different pages). Confidence: `high` = domain + portal + salary + CBA all populated; `medium` = domain + at least one of {salary, CBA, portal}; `low` = domain only; `none` = no domain. Combined-page detection: if a single page contains both salary and CBA signals, both fields point to it. Run: `python -m scripts.discover_district "District Name"` or `--file inputs.txt`.

`--auto-discover`: if the named district isn't in the registry, run `scripts/discover_district` to find its URLs and add a row before proceeding (high/medium confidence only — low/none aborts with exit 1).

### Salary calculator drift validator (`web/services/salary_tripwire.py`)

Independent validator that compares the calculator's output against the salary ranges *required* in posted job descriptions (CO Equal Pay for Equal Work Act). For each district, parses `$XX,XXX - $YY,YYY` patterns out of active classroom-teacher job descriptions, looks up the calc's value at a sample (experience, lane), flags drift if calc sits outside the posted range.

Use cases: catches stale CBA imports, detects when a district renegotiated mid-year and the wizard upload fell behind, surfaces step-and-lane gaps before a candidate notices.

Not a gap-filler. Read-only. Returns `list[TripwireEvent]`; integrate into the admin Trends → Salary Reports panel or a weekly Slack alert.
