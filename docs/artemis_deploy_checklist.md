# Artemis — what to check before shipping

Tests don't cover real websites, real Gemini calls, or the admin UI. These are the things you have to look at yourself.

## Before pushing to staging (5 minutes, on your laptop)

- [ ] Start the local app. No errors in the boot logs.
- [ ] Open the admin dashboard. The Artemis tab loads.
- [ ] Run `python -m artemis.main --district "Boulder Valley SD" --dry-run`. It finishes without crashing.
- [ ] Run `python -m pytest tests/ -q`. Still 2719 green.

## On staging, before merging to main

Staging is `school-jobs-staging.onrender.com`. Email and Slack are off there, so nothing user-facing fires.

- [ ] Watch the deploy log. The database migration runs cleanly — no errors.
- [ ] Open the public job board. Jobs show up. Search works.
- [ ] Open the salary calculator. Boulder Valley + 5 years + MA returns a number.
- [ ] Open the Artemis admin. Click "run on Boulder Valley." Watch the live log box on the page — log lines actually appear there. (If they don't, the new logging plumbing is broken.)
- [ ] Upload a known-good PDF in the Salary Wizard. The extraction completes. A file shows up in `data/gemini_cache/`.
- [ ] Run Artemis on the four districts whose websites moved:
  - Montrose County SD RE-1J
  - Elizabeth SD C-1
  - Telluride SD R-1
  - Grand Valley SD 35J
  Each one's homepage loads (not 404). If any of the new domains are wrong, fix the CSV before going further.

## After merging to main

- [ ] First time you log into prod admin, watch the live log box for one Artemis run. Logs go where they're supposed to.
- [ ] One PDF actually lands in `OneBoard_Vault/`.
- [ ] Daily stats email next morning — scrape counts haven't dropped.

## Things you can't test up front

- Gemini quota — if a big Artemis run starts, the Salary Wizard might slow down or fail. No way to know until it happens. Watch for it.
- District site reactions — some districts might block aggressive scraping. If a district starts returning 403s, that's the signal to slow down.
- The retired clone — Wayback used to have two pipelines; only one survives. If your manifest looks weird after a real Wayback run, that's the place to start.

## What's actually risky vs not

Almost all changes this round are additive or Artemis-only. The two real risk surfaces:

1. **The new logging routing** — works in tests, but FastAPI + Render's worker model has its own quirks. The "watch the live log box" check above is the test.
2. **The four moved-domain districts** — only way to know the new domains are right is to fetch them.

Everything else is safe to ship.
