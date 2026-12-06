# jobsweep — administrator & C&I job sweep

A self-contained subproject inside the OneBoard repo. It answers one question
on demand: **what school-administrator and district curriculum-and-instruction
jobs are open right now, across the districts I care about?**

```bash
set -a; source ./.env.local-demo; set +a      # credentials (no email needed)
python -m jobsweep.run --report               # the whole thing
```

Run it under `caffeinate -i` if you walk away — see *Measuring*, below.

## What it is, and is not

This is **not** the OneBoard web app. That app (job board, salary calculator,
FastAPI service, Postgres) has been frozen since ~June 2026 and its Render
service and database are gone. Most of the repo root, and most of `CLAUDE.md`,
describes that dead system.

jobsweep is a personal tool with a deliberately small surface:

- **No database.** "New since last run" is a JSON file of seen-job keys.
- **No server, nothing public.**
- **No email.** Output is markdown in a terminal.
- **No LLM in the decision path.** The filter is deterministic and testable.

## Layout

| File | Responsibility |
|---|---|
| `run.py` | CLI entry point, orchestration, exit codes |
| `scrape.py` | Host-grouped sweep, per-district timeouts, runtime budget |
| `filters.py` | The tiering logic that decides keep/drop (~490 lines) |
| `vocabulary.py` | Pure word tables the filter consumes (~540 lines) |
| `state.py` | `SeenStore` — what has been seen before, atomic writes |
| `render.py` | Region-grouped markdown report, status block, filter audit |
| `config.py` | Which districts and regions are in scope |
| `ops/` | Optional launchd scheduling (not required; see below) |

`filters.py` and `vocabulary.py` are split on purpose. Changing *scope* is
almost always editing the vocabulary; changing *how a decision is made* is the
logic. Keeping them together buried the latter in a few hundred lines of the
former.

## What it borrows from the parent repo

Deliberately shared, not duplicated:

- `scrapers/` — the ten ATS adapters, plus `host_throttle.py` (per-host rate
  limiting and circuit breaking). These are the genuinely reusable asset.
- `storage/models.py` — the `JobListing` dataclass, which normalizes dates and
  mines compensation at construction.
- `utils/dates.py` — the single posted-date parser. Do not add another.
- `utils/salary.py` — compensation parsing.
- `config/district_registry.yaml` — the district list, shared with Artemis.

Everything else under `jobsweep/` is owned by jobsweep.

## Scope of roles

**In:** principal, assistant/associate principal, dean, campus administrator;
district leadership; curriculum & instruction; equity/DEI; instructional
coaching; administrative Teacher-on-Special-Assignment. ELA and literacy
subjects are in scope; other academic subjects are deliberately not.

**Out:** classroom teaching, paraprofessionals, athletic and non-academic
coaching, clerical, facilities, food service, IT, transport, security. Charter
networks are excluded by config (`--include-charters` to override).

The hard case the filter has to get right, and is tested on: `Assistant
Principal/Athletic Director` is kept, bare `Athletic Director` is dropped, and
`Middle School Dean's Assistant` is dropped because there the rank belongs to
someone else.

## Invariants

These are the promises. Breaking one is a bug even if nothing raises.

1. **If the user never saw it, it is never marked seen.** State is committed
   only after the report is emitted.
2. **"No new jobs" and "the pipeline is broken" never look alike.** Every run
   carries a status block. All-districts-failed still produces a report.
3. **A transport failure is never reported as an empty board.** A scraper that
   cannot reach a host raises; it does not return `[]`. (This was a real bug:
   AppliTrack reported four HTTP 500s as "scraped fine, found nothing".)
4. **Nothing about compensation is ever inferred.** Scraped from the posting or
   absent — never estimated from a salary schedule or a comparable role.
5. **A rejected posting is auditable.** Every drop is listed with its reason,
   because a filter that silently discards a real role is indistinguishable
   from a quiet job market.
6. **Politeness:** districts sharing a host are scraped strictly one at a time.
   Only different hosts overlap. ~34 of 50 districts are on `applitrack.com`,
   which has throttled us before.

## Measuring

`time.monotonic()` is `mach_absolute_time()` on macOS and **stops while the
machine sleeps**. A sweep once measured 93 minutes of wall clock against 67
seconds of monotonic time because the laptop slept; a later one lost 39 minutes
to `Clamshell Sleep` even under `caffeinate -i`, which blocks idle sleep but not
a closing lid.

So: measure work with monotonic elapsed, not wall clock, and keep the lid open
for timed runs. Real figures on 50 districts — roughly 507s of scrape time, of
which ~404s is AppliTrack alone.

## Known gaps

Kept here rather than in a tracker, because this is an audience of one.

- Jefferson County's careers site serves an outage notice; nothing to scrape.
- North Shore Chicago coverage is 26 of 42 districts that serve grade 8.
- A hung Playwright scrape cannot be cancelled the way an HTTP one can.
- Salary renders only where a scraper populates the field; most do not yet.
