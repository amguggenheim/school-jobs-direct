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
- **No email.** Output is markdown in a terminal, plus (with `--json`) an HTML
  page built by `html_report.py`.
- **No LLM in the decision path.** The filter is deterministic and testable.

## Layout

| File | Responsibility |
|---|---|
| `run.py` | CLI entry point, orchestration, exit codes |
| `scrape.py` | Host-grouped sweep, per-district timeouts, runtime budget |
| `filters.py` | The tiering logic that decides keep/drop (~490 lines) |
| `vocabulary.py` | Pure word tables the filter consumes (~540 lines) |
| `state.py` | `SeenStore` — what has been seen before, atomic writes |
| `scope.py` | Config-driven location scope (`location_scope` per district) |
| `target.py` | The stricter target profile layer (default) |
| `recovery.py` | Failed-district retry, last-good snapshots, stale carry-forward |
| `export.py` | Flat records, target report markdown, `--json` writer |
| `apply_decisions.py` | Merges a swipe-review export into the decisions file |
| `html_report.py` | Builds the page from the JSON (`site/` fetches `data.json`; `--inline` embeds it) |
| `report_page.html` | The page template (OneBoard look, picks in localStorage, audit drawers) |
| `render.py` | Region-grouped markdown report, status block, filter audit |
| `config.py` | Which districts and regions are in scope |
| `ops/` | Optional launchd scheduling — not required, and off by default |

`ops/` lives inside the package rather than at the repo root so that the whole
subproject is one directory. Nothing in it runs unless you choose to install
it: `jobsweep/ops/install.sh` schedules a weekly run (Sunday 18:00), and
`check_jobsweep.sh` reports whether a scheduled run has gone stale. The wrapper
(`ops/run_jobsweep.sh`, `JOBSWEEP_MODE=local` by default) writes
`data/jobsweep/latest.json`, builds `data/jobsweep/site/` and an inline copy at
`~/Desktop/Leadership Openings.html`, and keeps the old page on a hard failure.
Headless runs cannot publish the online artifact; the `/jobsweep` Claude skill
does that. The wrapper exists because
launchd gets four things wrong on a laptop — it provides no `HOME` (so
Playwright cannot find its Chromium), it fires a missed interval before Wi-Fi
has associated (which would report every district as failed), it will happily
overlap two runs, and idle sleep kills a multi-minute sweep.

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

## Running the tests

```bash
pip install -r requirements.txt
pytest tests/jobsweep
```

The suite is hermetic: no network, no real email, no live scraping
(`tests/jobsweep/conftest.py` guards the send paths). It covers the classifier
and the target profile (`test_target_profile.py`, `fable_cases.py`), the
recorded decisions (`test_decisions.py`), the run pipeline, the scrapers'
parsers, and the HTML page. If `data/jobsweep_review/review_cases.py` is
absent from a fresh clone, the fable-review loader returns `[]` and those
cases are skipped (on the author's machine the file exists and they run).

## Title vocabulary

The live source of truth for title words is `jobsweep/vocabulary.py` (word
tables) plus `data/jobsweep_decisions.json` (recorded decisions, applied
before the tables — see "Recorded decisions" below). `config/job_titles.txt`
(1,235 lines) is a **frozen seed archive** used only by the frozen web app;
the sweep never reads it. Do not edit it to change sweep behavior — edit the
vocabulary, or record a decision.

## Scope of roles

Six target groups (2026-12-07), plus the English-leadership families below.
The governing rule: **tight enough not to get garbage, loose enough not to
accidentally miss something good** — borderline goes to Other (near misses)
with a reason, never silently dropped.

**In:** (1) AP roles — assistant/associate principal; (2) C&I roles, English-
scoped only (see below); (3) English-learner leadership roles — an EL-domain
word plus a leadership rank (Director of English Learner Programs, EL
Coordinator, ESL Coordinator), its own family separate from English (ELA),
matched before generic English; (4) equity roles; (5) discipline / culture roles
(dean, Dean of Students/Culture, House Leader, Disciplinarian, student
support); (6) instructional coaching roles — explicitly wanted (the old
"past instructional coach" charter quote in `filters.py` was wrong and is
fixed). Plus two English-leadership families: English department chairs /
coordinators (English/ELA/humanities/literacy/reading, kept directly, not via
kill-then-rescue) and admin TOSAs (TOSA - Administrative, Admin. TOSA, TOSA
Admin, Administrative Teacher on Special Assignment — AP overlap).

C&I is Target ONLY when scoped to English education / English leadership
(Director of English Curriculum, ELA Instructional Coordinator, Director of
Literacy, Coordinator of English Language Arts). Generic C&I stays Other:
Director of Curriculum and Instruction, Director of Teaching and Learning,
Coordinator of Curriculum, Director of Professional Development.

**Out:** classroom teaching — including classroom English teachers ("I'm not
interested in going back to the classroom yet"), paraprofessionals, athletic
and non-academic coaching, clerical, facilities, food service, IT, transport,
security. Charter networks are excluded by config (`--include-charters` to
override).

The hard case the filter has to get right, and is tested on: `Assistant
Principal/Athletic Director` is kept, bare `Athletic Director` is dropped, and
`Middle School Dean's Assistant` is dropped because there the rank belongs to
someone else.

## Target profile (default) and `--profile broad`

`python -m jobsweep.run --report` now applies the **target profile** to every
district: a second layer behind `classify_role` (word tables in
`vocabulary.py`, logic in `target.py`). `--profile broad` restores the old
behavior (every kept role, no second layer).

A kept posting is a **target match** if it falls in one of these families.
Each family is a *set of synonyms matched order-independently* on the
normalized title (case, punctuation, `Dept.`/`Asst`/`Prin`, `&`, `ELL` ->
`EL` are folded first), so "Chair, English Dept" and "English Department
Chairperson" are the same thing:

- **Assistant principal**: assistant / associate / vice principal, `Asst
  Prin`, `Vice-Principal`, `VP`, `A.P.`, `Ass't`, `Principal, Assistant`,
  `Assistant School Director`, and a bare `AP`. A finance / test / teacher word
  anywhere vetoes `AP` (Accounts Payable, AP Reader); a subject word vetoes it
  only directly after `AP` ("AP English"), not after a dash ("AP - Language
  Academy"). `AP Coordinator` / `AP Test Coordinator` are Other.
- **Dean**: any `Dean` (of Students/Culture/Academics/Instruction, Assistant
  Dean) but never Dean's Assistant / Secretary / Aide / Clerk / Intern,
  "Dean's List", or a person named Dean inside a school name. Deans are the
  discipline / culture family, alongside House Leader and Disciplinarian.
- **English C&I**: an English/ELA/literacy/humanities domain word (English,
  ELA, literacy, reading...) plus a curriculum/instruction leadership word
  (curriculum, instruction, teaching and learning, professional learning,
  professional development) plus a leadership rank (director, coordinator,
  supervisor, chief). Generic C&I without the English domain is Other.
  "Chief of English Curriculum" counts; "Chief Academic Officer" and
  "Executive Director of English Curriculum" do not.
- **TOSA admin**: TOSA / teacher on special assignment plus an admin marker
  (administrative, admin, administration) — "TOSA - Administrative",
  "Admin. TOSA", "TOSA Admin", "Administrative Teacher on Special
  Assignment". Instructional TOSAs are coaching, not admin.
- **Coach / instructional leader**: "coach" plus any of instructional, literacy,
  reading, ELA, English, content, academic, teacher, curriculum, writing, EL,
  bilingual..., in any word order ("Coach, Instructional", "Lit. Coach"); instructional
  specialist / facilitator / leader / support leader; literacy interventionist.
  A generic coach in another subject (math, science, special education, CTE...)
  goes to Other, "coach in a subject outside ELA / EL / equity / literacy".
- **Literacy** (literacy, reading, phonics, dyslexia, writing) at any level.
- **English / ELA / humanities department leader**: any English-type subject
  word (English, ELA, Language Arts, Humanities, Communication Arts, Reading,
  Literacy...) plus a department-leader word (chair / chairperson / co-chair /
  head / lead / leader / department / division). A director / coordinator /
  supervisor / manager / facilitator of an English subject with no
  department-leader word is English C&I, not a chair — unless the title is
  school-scoped ("ELA Program Coordinator (High School)"), which is a chair.
  "Lead Teacher, English" counts. "Head Start" does not.
- **District-level** roles (see "District vs school level" below) in
  **equity** (equity, DEI, diversity, belonging, culturally responsive, access
  and opportunity; "inclusion" only beside an equity word, because it is also
  special-ed inclusion), or **English/ELA instruction** — and rank-less
  English-learner titles, which still need district evidence. Rank-bearing EL
  leadership is its own family above and carries no district gate.
  "Bilingual Preferred / Spanish Bilingual Required" is a hiring requirement,
  not a topic.

**District vs school level.** Equity and English-instruction roles (and
rank-less EL titles) are Target only with evidence the role is district-level,
never from the classifier's bucket: the posting sits at a `district_level_prefixes`
area (CPS Central) or a location naming a central / district office or service
center; the title says district / district-wide / K-12 / network / citywide; or
it is a coordinator / manager / director / specialist / supervisor title with no
school-level word (teacher, department, chair, school, campus, grade...). Unsure
-> Other, reason "school-level EL/equity role". Literacy stays Target at any
level, and English department chairs stay Target. EL leadership ranks need no
district evidence — the rank itself is the district shape, the way a C&I rank
is — but the grade-level check still demotes elementary.

**Pay grades are a filter signal.** A posting that carries an administrative
pay grade — Cherry Creek `ADMIN09`, Aurora `APT 3`, Adams 14 `ADM-04` — is on
an administrator salary schedule, so classification treats the grade as a
leadership-level signal: a title the word tables would otherwise drop only
for lack of a recognized domain / leadership signal ("Coordinator of Special
Projects", "Director - Planning") is kept as `unsure:` instead. A classified
hourly grade (`G18`, `Classified Grade O/N`, `ESP08`) is not a signal, and an
admin grade never overrides a positive out-of-scope / off-discipline drop
("Director of Facilities" stays dropped). A missing dollar salary never
counts against a posting — classification never reads dollars; the grade
boost is additive only. The grade arrives on `JobListing.pay_grade`, set
by the salary resolver that enriches postings before classification; until
it runs, the raw salary text is the fallback (`run._job_grade`, same rule
in `render._grade_of`). The resolved grade is carried in the JSON record
as `pay_grade`.

**Salary resolution (jobsweep.salary_lookup).** After scraping and before
classification, `run.py` enriches every posting: the pay grade is parsed
off the posting text (`extract_pay_grade`) and attached as `pay_grade` /
`pay_grade_signal`, and dollars are resolved — posting-stated dollars win;
otherwise the grade looks up the posting's own district's published
schedule (`data/salary_schedules.json`: Cherry Creek ADMIN01–09 / ESP /
CERTIFIED, Aurora ATP 1–11, Adams 14 ADM-04, 2026-2027), and an Illinois
posting with no grade resolves from its own district's public data
(`data/illinois_public_salaries.json`: CPS's own published role ranges,
then the district's own ISBE average administrator / teacher salary).
District by district, always: a schedule or average cached for one
district never resolves for another's posting, and a district with no
verified same-district data stays blank. Every resolved figure records
its source (`salary_source`) and its kind (`salary_basis`: `schedule` /
`public-range` / `public-average`), and renders marked (`· schedule` /
`· public data` / `· district avg`; an average shows as `avg $X`, never
as a range). A missing dollar figure never counts against a posting.
Both caches are refreshed once a year, not every sweep: each records its
data year and `refresh_due` (2027-08-01); `python -m jobsweep.salary_lookup
check` reports staleness, `refresh` prints the per-source checklist, and
the run logs a warning (plus a report note) when a cache is past due.
`--no-salary-lookup` skips enrichment entirely.

The three salary caches are committed source data, not run outputs:
`data/salary_schedules.json` (Colorado pay-grade schedules),
`data/illinois_public_salaries.json` (Illinois public salaries), and
`data/known_pay_grades.json` (hand-verified grade labels for postings
whose board never prints a grade). Each entry records the published
source it was verified against — never add a figure that was not
checked against that source. They are refreshed once a year (see
`refresh_due` in each file; `python -m jobsweep.salary_lookup check`
reports staleness), and the refresh lands as a normal commit so the
diff shows exactly which figures changed. The weekly sweep reads
them from disk; a fresh clone works without any extra step. Run
outputs (`data/jobsweep/latest.json`, `latest.md`, `site/`, `local/`,
`snapshots/`) are gitignored and are never committed.

**Old postings stay in.** There is no posted-date cutoff anywhere in the
pipeline: a posting's age affects only sort order (newest first) and the
`NEW` badge. The one age rule is the snapshot carry-forward cap
(`recovery.MAX_SNAPSHOT_AGE_DAYS`): when a district's scrape fails, its
last-good postings are carried forward for 90 days, so a posting older than
60 days still shows. The seen-state prune (120 days of *silence*) only
affects whether a posting is badged NEW, never whether it appears.

**Recorded decisions.** `data/jobsweep_decisions.json` (gitignored, like the
seen-state) maps a normalized title to `{verdict: target|other|drop, reason,
date, family}`. It is applied at the top of `resolve_verdict` /
`target_decision`, before the word tables: an exact normalized-title match
wins. It is the escape hatch for a title the tables keep getting wrong, and
the guard against a future "fix" silently re-dropping a title already ruled
on. `tests/jobsweep/test_decisions.py` replays every entry through the full
pipeline and fails if the recorded verdict stops holding. Seed a decision for
a single title; do not edit the tables to force one title. Unlike the
salary caches above, the sweep's per-run state is gitignored:
`data/jobsweep/` (latest report, snapshots, HTML site),
`data/jobsweep_seen.json`, `data/jobsweep_decisions.json`, and
`data/jobsweep.log`.

**Reviewing near misses (swipe UI).** The HTML report has a "Review near
misses" button. It opens a one-card-at-a-time deck over the Other list:
title, district, school, posted date, and why it was a near miss. Swipe the
card right (or → / "Yes") to make it a target, left (or ← / "No") to keep it
a near miss, down (or ↓ / "Skip") to set it aside. A Yes is filed in a
family the page guesses from the title and reason — change it on the summary
screen if the guess is wrong. Decisions accumulate in the page (backed by
localStorage, so a refresh does not lose a half-finished review) and are
exported with "Download decisions (.json)". A static page cannot write to
disk, so there is deliberately no server: apply the export by hand with

```bash
python -m jobsweep.apply_decisions <downloaded file>
```

which normalizes each title with the real `normalize_title`, merges it into
`data/jobsweep_decisions.json` (same verdict re-applied is a no-op; a
different verdict is a conflict, skipped unless `--force`), and the next
sweep applies the decisions before the word tables. `--dry-run` previews the
merge without writing. `tests/jobsweep/test_apply_decisions.py` covers the
merge rules; the page's JavaScript is syntax-checked with `node --check`.
Decisions are per-title, not per-posting: the same title at another district
gets the same verdict next sweep, which is the point — and the reason to
swipe carefully.

**Other, by decision.** Never dropped, shown in Other with a label: classroom
reading / literacy teachers ("classroom literacy role"); culture & climate
roles; admin-adjacent coordinators (Title IX, Summer School,
AP / testing coordinators, Professional Development Facilitator, Peer
Evaluator); department / division chairs with no subject; interventionists who
are coaches / leads; strong leadership nouns (director, officer, administrator,
chief, vice president) over a domain the tables do not know. Generic C&I
(Director of Curriculum and Instruction, Director of Teaching and Learning,
Coordinator of Curriculum, Director of Professional Development) is Other here.
Discipline / student-support leaders (Disciplinarian, House Leader, Student
Support Leader) are **targets**, not Other — family discipline / culture.
**Still dropped**:
non-literacy classroom teaching, paras / aides / clerical / facilities / food /
transport / IT / security, athletics coaching, grade-level and team-lead
stipends (Grade Level Chair, Team Leader 7th Grade, Site Leader, Climate Team
Lead), non-ELA subject chairs and coaches (a title that also names an EL /
equity / literacy / humanities word is not out of discipline), and coordinators
or managers over an unrecognized domain (Program Coordinator, Case Manager).

Never target: bare principal, superintendent of any kind, chief, executive
director, the executive bucket. "Executive Director, Literacy" is literacy but
executive, so it is **dropped to the filtered-out audit** via
`UNWANTED_LEADERSHIP_REASONS` in `run.py` — it is not shown as Other, and the
README used to say otherwise. World Languages / math / science are not in the
profile.

**Secondary only.** Title and school are read for grade level separately
(`grade_level` in the JSON, plus `grade_note`); the title wins. Within each,
a grade range beats keywords: ranges ("K-8", "PreK-12", "1st-5th", "Grades K to
5", "ECE-5") are parsed numerically; upper bound >= 7 is secondary, <= 5 is
elementary, exactly 6 is elementary only when it starts at K (K-6). A single
grade ("Fifth Grade", "9th grade") is secondary from 6 up. Otherwise keywords:
middle school / level / grades / years, junior high, high school, senior high,
upper school, college prep, early college, freshman, academic center, secondary
(not after "post") -> `secondary`; elementary, primary, lower school, preschool,
early learning, early childhood, PreK, kindergarten, child parent center, Head
Start, early literacy, a trailing "ES" -> `elementary` -> **Other leadership,
"elementary level"**. Anything else -> `unknown`, eligible and flagged "[grade
level unknown]". A string containing "district" is never read as a school name.
Registry flag `elementary_means_k8: true` (CPS): a school NAMED "Elementary" /
"Elem" is `unknown`, eligible, tagged "CPS elementary, usually K-8"; elementary
in the TITLE still demotes.

**Safety net (nothing leadership-shaped vanishes).** Every kept leadership
posting that misses the profile goes under "Near misses — other leadership"
with its reason. In addition, a posting `classify_role` *rejected* for a
rank / signal / domain judgment ("no leadership signal", "below AP tier",
"no recognized domain") that still names a family word is rescued into Other
(or Target) with the original reason, e.g. "English Language Development"
rejected as "no leadership signal". Only clear non-leadership drops may vanish:
classroom teaching, paraprofessionals/aides/clerks/tutors, clerical,
facilities, security, IT, transport, food, wrong subject, translators. Two
overrides of those: "Lead Teacher, English" (department lead) and a literacy
interventionist. See "Other, by decision" above for the full list of what is
shown and what stays dropped. A test walks the real CPS harvest and fails if a family-word
title is dropped for any other reason.

`classify_role` and `normalize_title` have also grown abbreviation handling
(dotted initialisms `A.P.` / `E.L.L.`, `Ass't`, `Eng.`, `Rdg.`, `Instr.`,
`Lit.`, `ISL`, `VP`, `Hd.`, `Chairman`, camel-case `AssistantPrincipal`, common
misspellings), new EL / ELA vocabulary (MLL, ESOL, ENL, LEP, TBE, TPI, TESOL,
ELAR, RLA, READ Act), and "instructional support leader" as a coaching phrase.
`--profile broad` otherwise gives the old behavior.

## Location scope (`location_scope`)

Optional per-district registry block, generic (nothing checks for "CPS"):

```yaml
location_scope:
  include_prefixes: ["North/Northwest Side"]  # in scope at any role level
  district_level_prefixes: ["Central"]        # in scope only for district-level roles (district_admin,
                                              # curriculum_instruction, executive, unclassified)
  exclude_prefixes: ["West Side", "South Side"]  # explicitly out of area
  ambiguous_prefixes: ["Multiple Locations"]  # kept, flagged area_unknown
elementary_means_k8: true                     # sibling key, see grade level
```

Location is parsed as `<area>-<address> (<school>)` (the area ends at the first
hyphen that starts the address, so "North-Northwest Side-4420 ..." keeps its own
hyphen). An empty location, one with no parseable area, **or an area label
nobody listed** ("Citywide", "Network 1", "TBD") is **kept and flagged
`area_unknown`**, never dropped. Out of area is only `exclude_prefixes`, plus a
`district_level_prefixes` area for a school-level role: counted per district
and area in the status block (`Out of area (location_scope): ...`) and in the
JSON, and every such posting is named in `out_of_area_jobs`.
Other registry keys: `district_timeout_seconds` (per-district timeout, used as
`max(global, this)`; CPS has 240) and `report_region` (label used for the JSON
`region`; CPS is "Chicago North Side").

## JSON output (`--json PATH`)

Written atomically alongside the markdown. Flat; `schema_version` 1.

- `run`: `started_at`, `finished_at`, `profile`, `regions`, `severity`,
  `total_scraped`, `total_kept_in_scope`, `total_new`, `area_unknown_count`,
  `notes` (includes the out-of-area summary lines), `districts_requested`,
  `force_all`.
- `target_matches`, `other_leadership`: lists of jobs, each with `district`,
  `region`, `title`, `url`, `location`, `area` (parsed prefix or null),
  `area_unknown` (bool), `grade_level` (`elementary` / `secondary` / `unknown`), `grade_note` (e.g.
"CPS elementary, usually K-8", else empty), `school` (parenthetical or null), `posted_date`,
  `salary` (scraped text or null), `salary_min`, `salary_max`,
  `salary_period` (scraped only, never inferred), `pay_grade` (grade as
  stated on the posting, or null), `salary_source` (published schedule or
  public data a resolved figure came from, or null), `salary_basis`
  (`schedule` / `public-range` / `public-average`, or null for
  posting-stated figures), `salary_resolved` (bool: dollars came from a
  lookup, not the posting), `bucket`, `filter_reason`,
  `target_match` (bool; null under `broad`), `target_reason` (why it matched,
  or why it missed), `is_new`.
- `out_of_area`: `[{district, area, count}]`; `out_of_area_total`.
- `out_of_area_jobs`: `[{title, district, url, area}]`, one per out-of-area
  posting (same total as the counts), so a mis-scoped real role is findable.
- `districts`: one row per swept district: `district`, `region`, `scraper`,
  `raw_count` (pre-filter), `status` (`ok` / `zero` / `failed` / `abandoned`),
  `detail` (error text), `out_of_area`, `skipped` (`{reason: count}` of rows
  the parser discarded), `skipped_unexpected` (non-duplicate skips),
  `skip_samples` (up to 5), `reported_total` (the board's own count, when it
  gives one), `carried_forward` (stale postings shown for a failed district);
  plus a final `(all)` row whose status is the run severity (`clean` /
  `degraded` / `broken`).
- Each job also has `stale_since` (ISO time of the last good scrape) when it
  was carried forward rather than scraped this run.
- `dropped`: `[{district, title, url, reason}]`, every filtered-out posting.

## Failure recovery and completeness

A failed district should cost one week of freshness, never a week of openings.
Run order in `run.py` (target profile; `--no-recovery` turns it off):

1. Main sweep.
2. **Retry**: every failed or abandoned district gets one more sequential
   attempt (`recovery.retry_failed`).
3. **Snapshot**: every district that scraped (including a clean zero) writes
   `data/jobsweep/snapshots/<slug>.json` atomically. A clean zero replaces the
   old snapshot, so closed jobs are never resurrected.
4. **Carry forward**: districts still failing show their last snapshot's
   postings (max 21 days old), tagged *Stale · last checked …* on the page.
   Stale postings are excluded from seen-state and per-district counts, so
   they can neither consume nor fake a "New" badge.

**Skip ledger.** `BaseScraper._note_skip(reason, sample)` counts every row a
parser throws away. Taleo (CPS), AppliTrack and RedRover are instrumented;
Taleo also records the board's `reported_total`. Non-duplicate skips show in
District status and the page's health banner. Rows dropped inside a parser
used to sit below the accounting invariant, invisible.

**Pagination and truncation.** Each paginated scraper (Taleo, SchoolSpring,
Workday, Oracle HCM) pages until an empty page or the board's reported total.
Taleo in particular keeps going past short mid-run pages — CPS's tail pages
are short by design (pages 28+ serve 23/25/25/20/20/7/22/17/6 rows, measured
Dec 2026; see `scrapers/taleo.py`) — and stops only on an empty page, a page
of nothing but duplicates, or the reported-total page estimate. Page caps:
Taleo 48, the others 100. AppliTrack and RedRover serve one page.

- **Stopped early = failed.** If paging stops for any other reason (request
  error, bad payload, page cap) *after* some postings came back, the scraper
  raises `ScraperBlocked`. A partial list must never pass as the whole board,
  and it must never overwrite the last good snapshot. Recovery then retries and
  carries forward. (If nothing came back at all, the scraper's own fallbacks
  run as before and the district shows as zero.)
- **Hard fail under 75–80% of the board's total** (`_verify_against_displayed_total`,
  Taleo/SchoolSpring/Workday/Oracle ratios). Kept loose because some boards
  count internal or closed postings.
- **Soft flag under 98%.** Every scraper that can read the board's count stores
  it as `reported_total`. The page highlights "N of M listed" in District
  status and names the district in the health banner, so a 90% board is
  visible without failing.
- `MAX_JOBS_PER_DISTRICT = 3000` truncates runaway parsers with a note.

## Invariants

These are the promises. Breaking one is a bug even if nothing raises.

1. **If the user never saw it, it is never marked seen.** State is committed
   only after the report is emitted.
2. **"No new jobs" and "the pipeline is broken" never look alike.** Every run
   carries a status block. All-districts-failed still produces a report.
3. **A transport failure is never reported as an empty board.** A scraper that
   cannot reach a host raises; it does not return `[]`. (This was a real bug:
   AppliTrack reported four HTTP 500s as "scraped fine, found nothing".)
4. **Nothing about compensation is ever inferred.** Scraped from the posting,
   or looked up in the posting's own district's published schedule / public
   data with the source recorded — never estimated, never borrowed from
   another district. A figure with no source is absent.
5. **A rejected posting is auditable.** Every drop is listed with its reason,
   because a filter that silently discards a real role is indistinguishable
   from a quiet job market.
6. **A failed district is shown, not hidden.** Retried once; if still failing,
   carried forward as stale with its last-checked date, or named as missing in
   the page's health banner.
7. **Rows a parser discards are counted.** See the skip ledger above.
8. **Politeness:** districts sharing a host are scraped strictly one at a time.
   Only different hosts overlap. ~34 of 50 districts are on `applitrack.com`,
   which has throttled us before.
9. **Public only. Ever.** The sweep touches only what any member of
   the public can open in a browser with no login — no accounts, no
   credentials, no internal-only postings, no employee portals. A board
   that requires signing in is out of scope, full stop, even if the
   posting itself would be a perfect fit. Several boards (Brighton, Morton
   Grove, Littleton, Lake Forest) have login-gated internal boards that
   were never checked: that is the rule working, not a gap. Same for
   salaries: only public pay data — district salary schedules, ISBE
   report cards, and posting-stated ranges from public postings. Never
   non-public pay data, even if it would fill a gap.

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
  Expected back ~2026-12-15 on Workday; registry entry needs the new URL.
- Lake Forest HSD 115 is missing (lfhs.org TLS failure).
- Glencoe SD 35 and Northbrook ESD 27 return zero although their boards look
  populated.
- CPS parses ~834 of ~920 listed; passes the 80% check. The skip ledger is the
  first diagnostic.
- North Shore Chicago coverage is 26 of 42 districts that serve grade 8.
- A hung Playwright scrape cannot be cancelled the way an HTTP one can.
- Salary: the Dec 7, 2026 run was backfilled from the caches (targets 25/32,
  near misses 39/64 carry dollars). Still blank: DPS (grades not captured,
  detail pages not fetched) and Illinois districts with no verified
  same-district public data (Park Ridge-Niles, Diamond Lake, Skokie 73-5).
