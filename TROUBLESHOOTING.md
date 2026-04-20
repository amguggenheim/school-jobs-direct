# OneBoard K12 — Troubleshooting Runbook

Fast paths for the most common "something's broken" situations. Keyed by
symptom, not by subsystem — find what you're seeing, follow the steps.

Keep your admin key handy: the admin dashboard is at `/admin?key=YOUR_KEY`.

---

## A single district returned 0 jobs

**Symptom:** Admin dashboard → Scrape Health tab shows 0 for a district
that should have postings.

1. Look at the **status badge** for that district:
   - **Zero (red)**: one run returned 0 — could be legitimate (district
     genuinely has no open roles right now).
   - **Silent (orange)**: 3+ consecutive zero runs. Scraper is almost
     certainly broken. A `Dx` (blue) badge means AI diagnosis is ready —
     click it to read Gemini's guess at what changed.
   - **Skipped (orange)**: circuit breaker tripped. Manual re-test via the
     "Re-scrape" button. If it comes back non-zero, click "Reset" to clear
     the breaker.
   - **Error (red)**: click it to see the last stack trace / message.
2. If diagnosis says "site URL changed" or similar:
   - Open `data/colorado_districts.csv` and/or `config/district_registry.yaml`
     and update the relevant URL.
   - Push to staging, verify, then main.
3. If no diagnosis yet, re-trigger one manually:
   - Render shell: `python3 -c "from web.services.scraper_diagnostics import diagnose_district; diagnose_district('Douglas County SD')"`

## Personal Slack job alert didn't fire (8 AM / 4 PM Mountain)

**Symptom:** no message in Slack at the expected time.

1. Confirm the cron actually ran (Render logs, grep for
   `Personal Slack alert query`). If you see that line, the function ran.
2. If the line is missing, the scheduler never fired — likely a recent
   deploy restart landed on top of the 14:00 or 22:00 UTC window.
3. Fire it manually on the Render shell:
   ```
   python3 -c "from web.services.email_cron import _send_personal_slack_alerts; _send_personal_slack_alerts()"
   ```
   You'll either see the alert land in Slack (confirming logic is fine)
   or a tripwire line in the logs pinpointing the crash.
4. A one-shot admin trigger endpoint also exists:
   ```
   POST /api/admin/send-personal-slack  (requires X-Admin-Key)
   ```

## Daily stats email didn't arrive

1. Check Render logs around 07:00 UTC for `Stats email sent` or
   `Failed to send stats email`.
2. `BREVO_API_KEY` env var missing or revoked → Brevo dashboard → check
   API keys.
3. Trigger manually: `POST /api/admin/send-stats-email`.

## Salary calculator shows wrong number or $0

1. Confirm the district actually has data:
   ```sql
   SELECT school_year, COUNT(*) FROM salary_schedules
    WHERE district_name = 'Cherry Creek School District' GROUP BY 1;
   ```
2. Confirm `salary_rules` row exists for that `(district, school_year)`
   with `status = 'active'`. If status is `pending` or `archived` the
   calculator skips it.
3. `hidden_from_calc` flag — run:
   ```sql
   SELECT hidden_from_calc, status FROM salary_rules
    WHERE district_name = '...' AND school_year = '2025-2026';
   ```
   If hidden, it won't appear in the public calculator.
4. For "Lifetime earnings: $0" specifically: check browser devtools
   network tab for `/api/calculate-lifetime-earnings` — a 500 means the
   server crashed, a 200 with `lifetime_earnings: 0` means the math ran
   but produced zero (usually missing salary rows past a certain year).

## Scrape looks stuck

1. Admin dashboard → Scrape Health → "Last run started" — if older than
   ~90 minutes and no completion, something is hung.
2. `/health?verbose=1` — pool stats. If `used` is pinned at the max
   value, the pool is exhausted.
3. Render "Restart Service" is safe — scrapes resume on the next cron
   tick. Any bulk dig in progress auto-resumes from its last checkpoint
   (see `JobTracker`).

## Gemini extraction says "truncated"

This is the hard-fail we added on purpose. Gemini hit its output token
limit mid-JSON, and the old silent-recovery path could have dropped rows
without anyone noticing.

1. Re-run the extraction on the same PDF — a second attempt often comes
   back within budget.
2. If it keeps truncating, split the PDF into two smaller sections and
   extract each separately.
3. If salary extractions keep failing: bump `max_output_tokens` in
   `web/services/gemini_extraction.py` for the salary path only; CBA is
   a different call site with its own limit.

## Gemini budget cap reached ($25 monthly)

1. Admin dashboard → Gemini budget indicator.
2. If legitimately hit: bump `GEMINI_MONTHLY_BUDGET_USD` env var on
   Render (default $25).
3. If unexpectedly early: something is looping — check recent logs for
   repeated extraction calls on the same district.

## Subscriber emails stopped

1. `SELECT COUNT(*) FROM subscribers WHERE active = TRUE;` — did the
   subscriber table get wiped? (Shouldn't happen; investigate if yes.)
2. Brevo dashboard → Sends today — is Brevo blocking us? Common cause:
   bounce rate exceeded threshold.
3. `STAGING=true` set on production by mistake would suppress all
   outbound emails silently. Check env vars.

## Common env-var checklist

| Variable | Required on Render? | Why it matters |
|---|---|---|
| `DATABASE_URL` | Yes | Without it, the app doesn't start. |
| `ADMIN_API_KEY` | Yes | Admin dashboard locked without it. |
| `GOOGLE_API_KEY` | Yes | Gemini salary extraction + analytics Ask. |
| `BREVO_API_KEY` | Yes | All outbound email. |
| `SLACK_WEBHOOK_URL` | Yes | All Slack alerts silently no-op without it. |
| `ADMIN_EMAIL` | Yes | Daily stats email target. |
| `RUN_SCRAPER` | Prod only | `true` enables the cron; `false` in staging. |
| `STAGING` | Staging only | Suppresses emails + Slack. Do NOT set on prod. |

## Dead-man's switch

`scripts/deadmans_switch.py` is a standalone script that alerts to Slack
when the app has gone silent. Intended to run as a **Render Cron Job**
(separate service from the web app — it fires even if the main app
process has crashed).

What it checks:
1. `/health` returns 200
2. Most recent `scrape_runs.run_time` is within 20 hours

Setup (one-time, on Render):
1. Render dashboard → New → Cron Job
2. Same repo, same Docker image as the web service
3. Schedule: `0 * * * *` (hourly)
4. Command: `python3 scripts/deadmans_switch.py`
5. Env vars: `DATABASE_URL`, `SLACK_WEBHOOK_URL`, `BASE_URL` (reuse from
   web service). Do NOT set `STAGING=true` — you want these alerts in
   prod.

Silent on success (no Slack spam). Posts `:rotating_light:` alerts only
when a check fails.

## Deploy: push to staging, then promote to main

Never push directly to main. The staging branch exists to catch things
locally-passing tests can't see (Render build, real DB connection,
live CSS/JS asset serving).

1. Commit locally.
2. Push to staging:
   ```
   git push origin main:staging
   ```
3. Wait ~2 min for the Render deploy. Visit
   `school-jobs-staging.onrender.com/admin?key=...` and exercise the
   affected feature. Staging has `STAGING=true` (no emails, no Slack)
   and `RUN_SCRAPER=false` (no cron), so it's safe to poke at.
4. If green, promote:
   ```
   git push origin main
   ```
5. If red, fix locally, re-push to staging, repeat. The staging branch
   is force-overwritten each cycle — no need to clean it up.

For Alembic migrations: the migration runs on startup in both staging
and prod. Verify on staging first that it ran cleanly before promoting.

## Roll back a bad commit

1. Find the last known-good SHA — `git log` locally, or Render dashboard
   → Deploys tab shows the previous deploy's commit.
2. Revert (do NOT reset — preserve history):
   ```
   git revert <bad-sha>
   git push origin main:staging
   ```
3. Verify on staging. If clean, `git push origin main`.
4. **Never force-push to main.** A revert commit is always the right
   move, even if the bad commit is minutes old.

Render also has a "Rollback" button on the dashboard that redeploys the
previous container image without a git change. Use it when the issue is
a bad env var or config and git itself is already clean.

## Recover from a stuck APScheduler job

**Symptom:** admin scrape audit shows "Last run started" >90 min ago
with no completion. `/health?verbose=1` shows pool `used` pinned at max.

1. Render dashboard → Restart Service. Safe to do, because:
   - In-flight scrapes roll back (`ScrapeOrchestrator` is transactional
     per-district).
   - Bulk dig jobs resume from their checkpoint on startup
     (`JobTracker.resume_interrupted`).
   - Email cron picks up on the next scheduled tick (07:00 / 08:30
     UTC).
2. After restart, scrape times should advance on the next cron tick
   (default 04:00 / 20:00 UTC).
3. If a single district is the culprit and you need to park it while
   you fix the scraper, disable it:
   ```sql
   UPDATE districts
      SET needs_repair = TRUE, is_active = FALSE
    WHERE name = 'Sticky District';
   ```
   Re-enable after the scraper is fixed.

## Useful one-off commands (Render shell)

Fire the personal Slack alert right now:
```
python3 -c "from web.services.email_cron import _send_personal_slack_alerts; _send_personal_slack_alerts()"
```

Re-diagnose a broken scraper:
```
python3 -c "from web.services.scraper_diagnostics import diagnose_district; diagnose_district('DISTRICT NAME')"
```

Count active jobs per district:
```
python3 -c "from web.app import db; rows = db.fetchall('SELECT district, COUNT(*) FROM jobs WHERE is_active=TRUE GROUP BY 1 ORDER BY 2 DESC'); [print(r) for r in rows]"
```

---

When in doubt: check Render logs first, admin dashboard second, database
third. Most symptoms have an observable signal in one of those three.
