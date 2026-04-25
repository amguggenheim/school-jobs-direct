# OneBoard K12 → Chalkbeat Colorado

**A turnkey salary intelligence platform and teacher job board for Colorado public schools — ready to transfer.**

---

## What it is

OneBoard K12 ([oneboardk12.com](https://oneboardk12.com)) is a live, production web application that aggregates K-12 job postings and salary schedules across Colorado school districts, and serves them through a public job board and a salary calculator. It has been running for about a year with zero marketing.

## What it does

- **Public salary calculator.** Teachers enter their experience, degree, and graduate credits to see what they'd earn in any district — and compare two districts side-by-side, including stipends (NBCT, bilingual, SpEd, hard-to-fill) and cost-of-living adjustments.
- **Job board.** Scrapes 50+ Colorado districts twice daily, deduplicates, normalizes titles into categories (elementary / secondary / SpEd / student support / admin), and serves an active-listings feed with email alerts.
- **Research reports.** Three pre-built analyses: *State of Metro Jobs*, *State of Metro Salary*, and a multi-year *Longitudinal Analysis* (CAGR, lane premium, experience premium, union vs. non-union, competitiveness rankings). Each renders as inline HTML + downloadable PDF.

## Coverage

- **~89% of Colorado public-school teachers** covered by the salary calculator (by teacher count).
- **20+ districts** with cleaned, multi-year salary schedules.
- **50+ districts** scraped for job postings.
- **Multiple school years** of historical salary data (2022–23 through 2026–27) in most covered districts.

## Why Chalkbeat

- **Your current job board is your weakest surface.** OneBoard is a drop-in upgrade that serves readers directly and keeps them on your domain.
- **The longitudinal report is a story generator.** It surfaces things like "District X has fallen to 9th on entry pay among Denver metro districts" or "Union districts grew salaries 14% faster than non-union ones over four years." These are Chalkbeat stories waiting to be written.
- **Mission fit.** Public-interest journalism about public schools. OneBoard is non-commercial and was built for teachers, not advertisers. It belongs with an outlet that has the same orientation.
- **Audience overlap.** Chalkbeat readers are the exact people already searching "Denver teacher salary," "Jeffco starting pay," etc. The SEO tail alone brings steady organic traffic.

## What's in the handoff

- **Full codebase** (FastAPI + PostgreSQL + Docker, MIT-ish license, ~2,100 tests, CI on GitHub Actions).
- **Database** of salary schedules, scrape history, subscribers, analytics.
- **Infrastructure** on Render.com (transferable workspace) or portable to any Docker host.
- **Documentation** covering architecture, scraper contracts, salary calculator internals, and ops runbooks.
- **Domain** (oneboardk12.com) — can transfer or redirect to a Chalkbeat subdomain.

## Operating reality

- **Hosting**: ~$40/month on Render (web + Postgres + dead-man's-switch cron).
- **APIs**: Gemini (salary PDF extraction, ~$5–15/mo, capped). Brevo (transactional email, free tier).
- **Ongoing work**: Scrapers occasionally break when districts change their ATS — ~1–2 hours/month on average. Salary schedules are republished each spring; ingesting a district's PDF takes ~10 minutes via the admin wizard (Gemini does the extraction, admin reviews).
- **Monitoring**: Already has anomaly detection, circuit breakers, AI-powered scraper diagnostics, and a dead-man's-switch alert. Runs itself most months.

## What I'm asking for

A 30-minute conversation with the right person at Chalkbeat (product, editorial, or both) to walk through the tool live and discuss whether a transfer makes sense. If there's mutual interest, I can hand over access this quarter. No strings, no consulting arrangement required — though I'm happy to support the transition.

---

*Contact: [your email]*
*Live demo: oneboardk12.com · Salary calculator: oneboardk12.com/salary-calculator*
