"""CLI entry point: one command that sweeps, filters, diffs and reports.

    python -m jobsweep.run --report

The **console markdown report is the primary surface**. The workflow is
on-demand: the user asks, this runs, and he reads the list in the terminal.
There is no email path: the report is read in the terminal.

Exit codes
----------
``0`` clean — every district reported in and the report was emitted.
``1`` partial — some districts failed, but a report was produced.
``2`` hard failure — no districts loaded, every district failed, the report
      or the report could not be emitted.

State
-----
"New since the last run" is tracked in a single JSON file (``--state``).
State is committed **only after the full report has been rendered and printed
to stdout**. If the user never saw it, it is never marked seen. That holds for
every invocation: a run without ``--report`` prints only a one-line summary,
which does not show any posting, so it leaves the seen-state untouched.
``--dry-run`` is a full rehearsal that touches nothing: no state write.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

from . import config as sweep_config
from .export import build_json, make_record, render_target_report, write_json_atomic
from .job_fields import _text_of
from .scope import parse_location, SCOPE_OUT, SCOPE_UNKNOWN, decide_scope, is_district_level_area
from .grade_level import grade_level_detail
from .target import resolve_verdict, target_decision_with_family
from .recovery import carry_forward, retry_failed, save_snapshots


def _is_stale(job) -> bool:
    """True for a posting carried forward from a last-good snapshot."""
    if isinstance(job, dict):
        return bool(job.get("stale_since"))
    return bool(getattr(job, "stale_since", None))


def _job_grade(job) -> str | None:
    """The pay-grade text classification may use as a leadership signal.

    The meeting point with the salary resolver: the resolver sets
    ``pay_grade`` on the posting ("ADMIN09", "APT 3", "ADM-04") and this
    wins. Until it runs, the raw salary text is the fallback — a grade
    named there ("Range 9, Grade ADMIN09") still signals. A posting with
    neither simply has no grade, and a missing grade changes nothing.
    """
    try:
        if isinstance(job, dict):
            grade = (job.get("pay_grade") or "").strip()
            if grade:
                return grade
            return (job.get("salary_raw") or "").strip() or None
        grade = str(getattr(job, "pay_grade", "") or "").strip()
        if grade:
            return grade
        return str(getattr(job, "salary_raw", "") or "").strip() or None
    except Exception:
        return None

# target_decision reasons that are dropped outright rather than shown as Other.
UNWANTED_LEADERSHIP_REASONS = frozenset({
    "principal (not assistant/associate)", "superintendent level",
    "chief level", "executive level",
})
from .render import RunMeta, group_by_region, render_table, render_text
from .scrape import (
    BUDGET_SECONDS_PER_DISTRICT,
    DEFAULT_TOTAL_BUDGET_SECONDS,
    sweep,
)
from .state import SeenStore

logger = logging.getLogger("jobsweep")

EXIT_CLEAN = 0
EXIT_PARTIAL = 1
EXIT_HARD_FAILURE = 2


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------


def _setup_logging(log_path: Path, verbose: bool) -> None:
    """Log to a rotating file plus stderr.

    Console logging goes to **stderr**, never stdout: stdout carries the
    markdown report and has to stay pipeable (``--report > today.md``).
    """
    from logging.handlers import RotatingFileHandler

    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    root.handlers.clear()

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(log_path, maxBytes=5_242_880, backupCount=3)
        file_handler.setFormatter(formatter)
        file_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
        root.addHandler(file_handler)
    except Exception as exc:
        # An unwritable log directory must not stop the sweep.
        print(f"warning: could not open log file {log_path}: {exc!r}", file=sys.stderr)

    console = logging.StreamHandler(sys.stderr)
    console.setFormatter(formatter)
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    root.addHandler(console)


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m jobsweep.run",
        description=(
            "Sweep district job boards for administrator and district "
            "curriculum-and-instruction roles, and print a region-grouped "
            "report with anything new since the last run badged NEW."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "exit codes: 0 = clean, 1 = some districts failed, "
            "2 = hard failure (nothing scraped or report not emitted)"
        ),
    )
    parser.add_argument(
        "--report",
        action="store_true",
        help="print the full markdown report to stdout (the primary output)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "rehearsal: render and print, but never write "
            "the seen-state file (so nothing is marked as already-reported)"
        ),
    )
    parser.add_argument(
        "--districts",
        default="",
        help="comma-separated district names to limit the sweep to (substring match ok)",
    )
    parser.add_argument(
        "--regions",
        default="",
        help=(
            "comma-separated regions to sweep "
            f"(default: {', '.join(sweep_config.TARGET_REGIONS)})"
        ),
    )
    parser.add_argument(
        "--include-charters",
        action="store_true",
        help=(
            "also sweep the charter networks in jobsweep.config.EXCLUDED_DISTRICTS "
            "(excluded by default — the user asked for no charters)"
        ),
    )
    parser.add_argument(
        "--force-all",
        action="store_true",
        help="ignore the seen-state file: report every match and badge it all NEW",
    )
    parser.add_argument(
        "--state",
        default=str(sweep_config.DEFAULT_STATE_PATH),
        help="path to the seen-state JSON file",
    )
    parser.add_argument(
        "--timeout-per-district",
        type=float,
        default=None,
        help="hard wall-clock seconds per district (default: from scraper_config.yaml)",
    )
    parser.add_argument(
        "--max-runtime",
        type=float,
        default=None,
        help="total wall-clock budget for the whole sweep. Default scales with "
             f"the district count ({BUDGET_SECONDS_PER_DISTRICT:.0f}s each, at "
             f"least {DEFAULT_TOTAL_BUDGET_SECONDS:.0f}s), because a fixed cap "
             "silently drops districts as the registry grows.",
    )
    parser.add_argument(
        "--no-jitter",
        action="store_true",
        help="skip the polite pause between districts (faster, less polite)",
    )
    parser.add_argument(
        "--prune-days",
        type=int,
        default=120,
        help="drop seen-state entries older than this many days after a commit",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="render the region-grouped list instead of the default tables",
    )
    parser.add_argument(
        "--no-filtered",
        action="store_true",
        help="omit the 'Filtered out' audit section from the report. It is "
             "shown by default: a filter that drops a real role is otherwise "
             "indistinguishable from a quiet job market.",
    )
    parser.add_argument(
        "--profile",
        choices=("target", "broad"),
        default="target",
        help="'target' (default) adds a stricter second layer (AP/dean, coaches, "
             "district equity/EL/English roles, literacy, English chairs). Kept "
             "leadership that misses it is listed under 'Other leadership', never "
             "dropped. 'broad' is the old behavior: every kept role, no second layer.",
    )
    parser.add_argument(
        "--json",
        default="",
        metavar="PATH",
        help="also write the final grouped results as JSON (schema in README)",
    )
    parser.add_argument(
        "--no-recovery",
        action="store_true",
        help="skip the failed-district retry, snapshots and stale carry-forward",
    )
    parser.add_argument(
        "--no-salary-lookup",
        action="store_true",
        help="skip pay-grade enrichment (salary resolution from published "
             "district schedules, jobsweep.salary_lookup). Grades are then "
             "not parsed and no schedule dollars are resolved.",
    )
    parser.add_argument("--verbose", action="store_true", help="debug-level logging")
    return parser


def _split_csv(raw: str) -> list[str]:
    return [part.strip() for part in str(raw or "").split(",") if part.strip()]


def _select_districts(districts: list[dict], wanted: list[str]) -> tuple[list[dict], list[str]]:
    """Filter ``districts`` to the ``--districts`` selection.

    Matching is exact first, then substring, then word-prefix (so
    "Doug County" finds "Douglas County School District"), all
    case-insensitive. Returns ``(selected, unmatched_names)`` — an unmatched
    name is reported rather than silently ignored, because a typo would
    otherwise look like "that district has no openings".
    """
    by_name = {str(d.get("name", "")): d for d in districts}
    selected: dict[str, dict] = {}
    unmatched: list[str] = []

    for query in wanted:
        needle = query.casefold()
        hits = [name for name in by_name if name.casefold() == needle]
        if not hits:
            hits = [name for name in by_name if needle in name.casefold()]
        if not hits:
            query_words = needle.split()
            hits = [
                name
                for name in by_name
                if all(
                    any(word.startswith(part) for word in name.casefold().split())
                    for part in query_words
                )
            ]
        if not hits:
            unmatched.append(query)
            continue
        for name in hits:
            selected[name] = by_name[name]

    # Preserve registry order rather than the order they were typed.
    ordered = [d for d in districts if str(d.get("name", "")) in selected]
    return ordered, unmatched


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """Run the sweep. Returns the process exit code; never raises."""
    args = _build_parser().parse_args(argv)
    _setup_logging(sweep_config.DEFAULT_LOG_PATH, args.verbose)

    started_at = datetime.now(timezone.utc)
    meta = RunMeta(started_at=started_at, finished_at=started_at)

    try:
        exit_code = _run(args, meta)
    except Exception as exc:
        # Top-level net: an unexpected crash still has to say something useful.
        logger.exception("Sweep crashed: %r", exc)
        print(
            f"\n## !! STATUS: BROKEN - the sweep crashed before producing a report\n\n"
            f"- `{type(exc).__name__}: {exc}`\n"
            f"- Log: {sweep_config.DEFAULT_LOG_PATH}\n",
            file=sys.stdout,
        )
        exit_code = EXIT_HARD_FAILURE

    return _exit_now(exit_code)


def _exit_now(code: int) -> int:
    """Return ``code``, guaranteeing the process can actually exit.

    A district that blew through its timeout leaves an abandoned daemon
    thread, possibly parked in a C-level socket read or a Playwright call.
    Daemon threads do not block interpreter shutdown, but a wedged
    third-party ``atexit`` handler can. Since the whole point of
    ``--timeout-per-district`` is a bounded wall clock, flush the logs and
    hard-exit when such a thread is still alive.
    """
    leftovers = [
        thread.name
        for thread in threading.enumerate()
        if thread.name.startswith("jobsweep-") and thread.is_alive()
    ]
    if not leftovers:
        return code

    logger.warning(
        "%d abandoned scraper thread(s) still running (%s) — hard-exiting with code %d.",
        len(leftovers),
        ", ".join(leftovers[:5]),
        code,
    )
    logging.shutdown()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)
    return code  # pragma: no cover - unreachable


def _run(args: argparse.Namespace, meta: RunMeta) -> int:
    # --- districts ------------------------------------------------------
    regions = tuple(_split_csv(args.regions)) or sweep_config.TARGET_REGIONS
    districts = sweep_config.load_districts(
        regions, include_excluded=args.include_charters
    )
    if not args.include_charters and sweep_config.EXCLUDED_DISTRICTS:
        # Said out loud so a missing district reads as a deliberate choice
        # rather than a scraper that quietly stopped working.
        meta.notes.append(
            "Charter networks excluded by config ("
            + ", ".join(sorted(sweep_config.EXCLUDED_DISTRICTS))
            + "). Pass --include-charters to include them."
        )

    # Districts the registry marks `active: false` are skipped deliberately.
    # Saying so keeps "we chose not to sweep this" distinct from "this
    # district has no openings" — the same reason the charter note exists.
    for deactivated_name, deactivated_reason in sweep_config.deactivated_districts():
        # Prefer the sentence that actually explains it. The notes field
        # starts with the platform ("PeopleSoft (Playwright)"), which is not
        # the part worth reading; the reason and the date are.
        sentences = [s.strip() for s in deactivated_reason.split(". ") if s.strip()]
        explanation = next(
            (s for s in sentences
             if any(marker in s.upper() for marker in ("DOWN", "UNAVAIL", "202", "MIGRAT"))),
            sentences[0] if sentences else "",
        )
        meta.notes.append(
            f"{deactivated_name} was NOT swept — the registry marks it inactive"
            + (f": {explanation[:190].rstrip('.')}." if explanation else ".")
        )

    unmerged = sweep_config.warn_if_unmerged_additions()
    if unmerged:
        meta.notes.append(unmerged)

    wanted = _split_csv(args.districts)
    if wanted:
        districts, unmatched = _select_districts(districts, wanted)
        if unmatched:
            note = (
                "No district matched " + ", ".join(f"'{name}'" for name in unmatched)
                + " — check the spelling against config/district_registry.yaml."
            )
            meta.notes.append(note)
            logger.error(note)

    if not districts:
        meta.notes.append(
            "No districts were selected, so nothing could be scraped. This is a "
            "configuration problem, not an empty job market."
        )
        meta.finished_at = datetime.now(timezone.utc)
        _emit(args, {}, meta)
        return EXIT_HARD_FAILURE

    # --- scrape ---------------------------------------------------------
    scraping_settings = sweep_config.load_scraping_settings()
    timeout_per_district = (
        float(args.timeout_per_district)
        if args.timeout_per_district
        else sweep_config.load_district_timeout_seconds()
    )
    # Scale the budget to the work unless the user named one. A fixed cap
    # was quietly skipping the districts added most recently, which is the
    # worst possible place to lose coverage.
    total_budget_seconds = (
        float(args.max_runtime)
        if args.max_runtime is not None
        else max(
            DEFAULT_TOTAL_BUDGET_SECONDS,
            len(districts) * BUDGET_SECONDS_PER_DISTRICT,
        )
    )
    logger.info(
        "Sweeping %d district(s) across %s — %.0fs per district, %.0fs total budget.",
        len(districts),
        ", ".join(regions),
        timeout_per_district,
        total_budget_seconds,
    )

    result = sweep(
        districts,
        scraping_settings,
        timeout_per_district=timeout_per_district,
        total_budget_seconds=total_budget_seconds,
        jitter=not args.no_jitter,
    )

    # --- recovery (target profile runs only; see jobsweep/recovery.py) ----
    # One sequential retry for failed districts, a last-good snapshot for every
    # district that scraped, and stale carry-forward for any still failing, so
    # a flaky week never silently empties a district from the page.
    meta.carried_forward = {}
    if not args.no_recovery:
        try:
            retry_failed(result, districts, scraping_settings, timeout_per_district)
            if not args.dry_run:
                save_snapshots(result)
            meta.carried_forward = carry_forward(result)
        except Exception as exc:  # recovery must never sink the report
            logger.error("Recovery step failed: %r", exc)
            meta.notes.append(f"Recovery step failed ({type(exc).__name__}); see log.")
    meta.district_diag = dict(result.district_diag or {})

    meta.districts_attempted = result.districts_attempted
    meta.districts_ok = result.districts_ok
    meta.districts_failed = result.districts_failed
    meta.districts_zero = result.districts_zero
    meta.abandoned_districts = result.abandoned
    meta.total_scraped = len(result.jobs)  # includes carried-forward (stale) postings
    meta.notes.extend(result.notes)

    # --- salary enrichment (before classification) ----------------------
    # Pay grades resolve to dollars from the district's published schedule
    # (jobsweep.salary_lookup), and the grade itself is attached as a
    # filter signal — BEFORE classification runs, so the filter layer can
    # read it (grade_signal_for). Illinois postings with no grade resolve
    # from the district's own public salary data instead (role range,
    # then district average) — always the posting's own district, never
    # another district's numbers. A posting whose dollars cannot be
    # resolved is left exactly as it was: a missing dollar figure never
    # counts against a posting in filtering, and enrichment never raises.
    if not args.no_salary_lookup:
        try:
            from .salary_lookup import PublicSalaryCache, SalaryCache, cache_status, enrich_jobs

            enrichment = enrich_jobs(
                result.jobs, SalaryCache.load(), PublicSalaryCache.load())
            logger.info(
                "Salary enrichment: %d of %d postings carry a pay grade, "
                "%d resolved to dollars (%d from Illinois public data).",
                enrichment["graded"], enrichment["total"], enrichment["resolved"],
                enrichment["public_resolved"],
            )
            if enrichment["resolved"]:
                meta.notes.append(
                    f"Salary: {enrichment['resolved']} posting(s) resolved to "
                    "dollars from the district's own published salary schedule "
                    "or public salary data (source recorded per posting)."
                )
            for status in cache_status():
                if status["stale"]:
                    logger.warning(
                        "Salary cache stale: %s (data year %s, refresh was due %s). "
                        "Run `python -m jobsweep.salary_lookup refresh`.",
                        status["name"], status["data_year"], status["refresh_due"],
                    )
                    meta.notes.append(
                        f"Salary data note: {status['name']} is past its refresh "
                        f"date (data year {status['data_year']}); figures are from "
                        "the last verified year, not the current one."
                    )
        except Exception as exc:  # enrichment must never sink a run
            logger.error("Salary enrichment failed: %r", exc)

    # --- filter ---------------------------------------------------------
    # Every rejected posting is recorded with the reason it was rejected, not
    # just counted. A filter that silently drops a real role looks exactly
    # like a quiet job market, and the only way to catch that is to be able
    # to read what was thrown away.
    kept = []
    verdict_of: dict[int, dict] = {}      # id(job) -> classify verdict
    scope_of: dict[int, str] = {}         # id(job) -> "in" | "unknown"
    profile_of: dict[int, tuple] = {}     # id(job) -> (is_target, reason, family)
    not_wanted_count = 0
    scope_by_district = {
        str(d.get("name", "")).strip().casefold(): d.get("location_scope")
        for d in districts
    }
    # Registry flag: a school NAMED "Elementary" is usually K-8 (CPS).
    k8_by_district = {
        str(d.get("name", "")).strip().casefold(): bool(d.get("elementary_means_k8"))
        for d in districts
    }
    for job in result.jobs:
        title = ""
        try:
            title = job.get("title", "") if isinstance(job, dict) else getattr(job, "title", "")
        except Exception:
            title = ""
        district = ""
        try:
            district = (job.get("district", "") if isinstance(job, dict)
                        else getattr(job, "district", "")) or ""
        except Exception:
            district = ""
        # Target profile: classify_role plus the safety-net rescue, so a
        # posting naming a target-family word is never silently dropped.
        # The posting's pay grade rides along: an administrative grade is a
        # leadership-level signal for titles the word tables would drop for
        # lack of a recognized domain (see _job_grade).
        verdict = resolve_verdict(
            title, rescue=(args.profile == "target"), pay_grade=_job_grade(job))
        if verdict.get("keep"):
            # Config-driven location scope. Out-of-area postings are COUNTED
            # (see meta.out_of_area), so "nothing nearby" never looks like
            # "the scraper broke".
            location = (job.get("location", "") if isinstance(job, dict)
                        else getattr(job, "location", "")) or ""
            status, area = decide_scope(
                scope_by_district.get(str(district).strip().casefold()),
                location, verdict.get("bucket", ""),
            )
            if status == SCOPE_OUT:
                per_area = meta.out_of_area.setdefault(str(district), {})
                per_area[area or "unknown"] = per_area.get(area or "unknown", 0) + 1
                meta.out_of_area_jobs.append({
                    "title": title, "district": str(district), "area": area or "unknown",
                    "url": str((job.get("url", "") if isinstance(job, dict)
                                else getattr(job, "url", "")) or ""),
                })
                continue
            if status == SCOPE_UNKNOWN:
                meta.area_unknown_count += 1
            # User decision 2026-12-06: principal / superintendent / chief /
            # executive roles are not wanted even as a safety net. They are
            # excluded here, before kept is counted, so total_kept never
            # counts a posting that also sits in the dropped audit: the Dec 7
            # run counted 22 of them twice (118 kept, 96 shown). They still
            # go to the dropped audit (searchable on the page), not Other
            # leadership. The target decision is made once here and reused
            # below, so no posting is classified twice.
            if args.profile == "target":
                district_key = str(district).strip().casefold()
                match, why, family = target_decision_with_family(
                    title, verdict, parse_location(location)[1],
                    location=location,
                    district_level_location=is_district_level_area(
                        scope_by_district.get(district_key), location),
                    elementary_means_k8=k8_by_district.get(district_key, False),
                )
                if not match and str(why).split(" [")[0] in UNWANTED_LEADERSHIP_REASONS:
                    meta.filtered_out.append({
                        "title": title, "district": str(district),
                        "url": str((job.get("url", "") if isinstance(job, dict)
                                    else getattr(job, "url", "")) or ""),
                        "reason": f"not wanted: {why.split(' [')[0]}",
                    })
                    not_wanted_count += 1
                    continue
                profile_of[id(job)] = (match, why, family)
            kept.append(job)
            verdict_of[id(job)] = verdict
            scope_of[id(job)] = status
            continue
        try:
            url = (job.get("url", "") if isinstance(job, dict) else getattr(job, "url", "")) or ""
        except Exception:
            url = ""
        meta.filtered_out.append({
            "title": title,
            "district": district,
            "url": str(url),
            "reason": verdict.get("reason", "") or "no reason recorded",
        })
    for district_name, per_area in meta.out_of_area.items():
        breakdown = ", ".join(f"{a} {c}" for a, c in sorted(per_area.items(), key=lambda kv: -kv[1]))
        meta.notes.append(
            f"Out of area (location_scope): {district_name} - {sum(per_area.values())} "
            f"leadership posting(s) outside your area, not listed ({breakdown})."
        )
    if meta.area_unknown_count:
        meta.notes.append(
            f"{meta.area_unknown_count} kept posting(s) had no parseable area "
            "(empty or ambiguous location) and are shown flagged 'unknown'."
        )
    if not_wanted_count:
        meta.notes.append(
            f"{not_wanted_count} leadership posting(s) matched the admin filter "
            "but were set aside as not-wanted leadership (principal / "
            "superintendent / chief / executive) and moved to the dropped "
            "audit instead of the list."
        )
    meta.total_kept = len(kept)
    logger.info(
        "%d of %d postings matched the admin filter (%d filtered out).",
        len(kept), len(result.jobs), len(meta.filtered_out),
    )

    if args.no_filtered:
        # Dropped before rendering rather than never collected, so the log
        # line above still reports the true filtered-out count.
        meta.filtered_out = []

    # --- diff against the seen-state ------------------------------------
    store: SeenStore | None = None
    new_jobs: list = []
    if args.force_all:
        new_jobs = [j for j in kept if not _is_stale(j)]
        meta.notes.append(
            "--force-all: the seen-state file was ignored, so every role below is "
            "badged NEW whether or not you have already seen it."
        )
    else:
        store = SeenStore(args.state)
        if store.load_error:
            meta.notes.append(store.load_error)
        new_jobs = store.filter_new([j for j in kept if not _is_stale(j)])
        logger.info(
            "%d of %d matches are new (%d keys already remembered).",
            len(new_jobs),
            len(kept),
            store.count(),
        )

    meta.total_new = len(new_jobs)
    meta.new_keys = {SeenStore.job_key(job) for job in new_jobs}

    # Per-district RAW posting counts — deliberately pre-admin-filter. A broken
    # selector shows up in the raw count; the admin-filtered count legitimately
    # swings run to run as districts post and fill ordinary jobs. Districts that
    # failed or were abandoned are omitted: they are already reported as
    # failures, and recording 0 for them would poison the baseline.
    district_counts: dict[str, int] = {}
    for job in result.jobs:
        if _is_stale(job):
            continue  # carried-forward postings are not this run's scrape
        job_district = str(
            (job.get("district") if isinstance(job, dict) else getattr(job, "district", ""))
            or ""
        ).strip()
        if job_district:
            district_counts[job_district] = district_counts.get(job_district, 0) + 1
    for zero_district in result.districts_zero:
        district_counts.setdefault(str(zero_district).strip(), 0)

    # Both of these read the PRE-commit state, so they must run before commit.
    if store is not None:
        try:
            meta.retitled_keys = store.retitles(kept)
        except Exception as exc:
            logger.error("Retitle detection failed: %r", exc)
        try:
            meta.suspect_districts = store.suspect_districts(district_counts)
            for suspect_name, previous, current in meta.suspect_districts:
                logger.warning(
                    "SUSPECT: %s returned %d posting(s), down from %d last run.",
                    suspect_name, current, previous,
                )
        except Exception as exc:
            logger.error("Suspect-district check failed: %r", exc)

    meta.finished_at = datetime.now(timezone.utc)

    groups = group_by_region(kept, districts)
    args._districts_info = [
        {"district": str(d.get("name", "")).strip(),
         "region": str(d.get("report_region") or d.get("region") or ""),
         "scraper": str(d.get("scraper", "")),
         "raw_count": district_counts.get(str(d.get("name", "")).strip(), 0)}
        for d in districts
    ]

    # --- target profile / JSON records -----------------------------------
    region_of = {
        str(d.get("name", "")).strip().casefold():
            str(d.get("report_region") or d.get("region") or "")
        for d in districts
    }
    target_recs: list[dict] = []
    other_recs: list[dict] = []
    for job in kept:
        verdict = verdict_of.get(id(job), {})
        district_key = str(_text_of(job, "district")).strip().casefold()
        k8_flag = k8_by_district.get(district_key, False)
        if args.profile == "target":
            # Decided once in the first loop above (which also excluded the
            # not-wanted roles before kept was counted); the recompute here
            # is only a backstop for a job that somehow missed that pass.
            if id(job) in profile_of:
                match, why, family = profile_of[id(job)]
            else:
                match, why, family = target_decision_with_family(
                    _text_of(job, "title"), verdict, parse_location(_text_of(job, "location"))[1],
                    location=_text_of(job, "location"),
                    district_level_location=is_district_level_area(scope_by_district.get(district_key), _text_of(job, "location")),
                    elementary_means_k8=k8_flag,
                )
        else:
            match, why, family = None, "", None
        rec = make_record(job, verdict, scope_of.get(id(job), "in"), match, why, meta, family=family)
        rec["grade_level"], rec["grade_note"] = grade_level_detail(rec["title"], rec["school"] or "", k8_flag)
        rec["region"] = region_of.get(rec["district"].casefold(), "")
        (target_recs if match else other_recs).append(rec)
    if args.profile == "broad":
        # Without the profile nothing is "other"; everything kept is plain output.
        target_recs, other_recs = [], target_recs + other_recs

    # --- emit -----------------------------------------------------------
    emitted, report_shown = _emit(args, groups, meta, target_recs, other_recs, kept)
    if not emitted:
        # The user never saw the report, so nothing may be marked as seen.
        logger.error("Report could not be emitted — seen-state left untouched.")
        return EXIT_HARD_FAILURE

    # --- commit ---------------------------------------------------------
    # The invariant: a posting is marked seen only if the user was actually
    # shown it. A summary-only run (no --report) shows counts, not postings.
    if args.dry_run:
        logger.info("--dry-run: seen-state not written (%d job(s) stay unseen).", len(new_jobs))
    elif args.force_all:
        logger.info("--force-all: seen-state not written (the diff was bypassed).")
    elif not report_shown:
        logger.warning(
            "No full report was printed (run without --report), so seen-state was NOT "
            "written and these %d posting(s) stay NEW. Re-run with --report.",
            len(new_jobs),
        )
    elif store is not None:
        try:
            # `new_jobs` creates entries; `seen_jobs` only refreshes last_seen
            # on keys already remembered, which is what stops a long-open
            # posting ageing out and returning badged NEW.
            store.commit(new_jobs, seen_jobs=[j for j in kept if not _is_stale(j)],
                         district_counts=district_counts)
            store.prune(args.prune_days)
        except Exception as exc:
            logger.error("Could not write seen-state: %r", exc)
            meta.notes.append(f"Seen-state write failed ({type(exc).__name__}) — the next run may repeat these postings.")

    # --- exit code ------------------------------------------------------
    if meta.severity == "broken":
        return EXIT_HARD_FAILURE
    if meta.severity == "degraded":
        return EXIT_PARTIAL
    return EXIT_CLEAN


def _district_status(meta: RunMeta, info: list[dict]) -> list[dict]:
    """Per-district status rows for the JSON: ok / zero / failed / abandoned.

    ``info`` is one {"district","region","scraper","raw_count"} dict per swept
    district; every swept district gets exactly one row.
    """
    failed = {}
    for entry in meta.districts_failed or []:
        name, error = (entry if isinstance(entry, (tuple, list)) and len(entry) == 2 else (str(entry), ""))
        failed[str(name)] = str(error)
    zero = {str(n) for n in meta.districts_zero or []}
    abandoned = {str(n) for n in meta.abandoned_districts or []}
    rows = []
    for d in info:
        name = d["district"]
        if name in abandoned:
            status, detail = "abandoned", "exceeded its timeout; nothing from it is in this report"
        elif name in failed:
            status, detail = "failed", failed[name]
        elif name in zero:
            status, detail = "zero", "scraped fine, returned nothing"
        else:
            status, detail = "ok", ""
        diag = (getattr(meta, "district_diag", None) or {}).get(name, {}) or {}
        skipped = dict(diag.get("skipped") or {})
        rows.append({**d, "status": status, "detail": detail,
                     "out_of_area": sum(meta.out_of_area.get(name, {}).values()),
                     "skipped": skipped,
                     "skipped_unexpected": sum(v for k, v in skipped.items()
                                               if not str(k).startswith("duplicate")),
                     "skip_samples": list(diag.get("samples") or []),
                     "reported_total": diag.get("reported_total"),
                     "carried_forward": (getattr(meta, "carried_forward", None) or {}).get(name, 0)})
    rows.append({"district": "(all)", "region": "", "scraper": "", "raw_count": meta.total_scraped,
                 "status": meta.severity, "detail": f"{meta.districts_ok}/{meta.districts_attempted} districts ok",
                 "out_of_area": sum(sum(v.values()) for v in meta.out_of_area.values())})
    return rows


def _emit(args: argparse.Namespace, groups: dict, meta: RunMeta,
          target_recs: list | None = None, other_recs: list | None = None,
          kept: list | None = None) -> tuple[bool, bool]:
    """Render and print. Returns ``(ok, report_shown)``.

    ``ok`` is False if nothing reached the user. ``report_shown`` is True only
    when the full report (every posting) was printed: that is the one thing
    that licenses marking postings as seen.

    With ``--report`` the full markdown report goes to stdout. Without it, a
    short summary goes to stdout instead (``report_shown`` False) — but a
    broken sweep always prints the full status block, because the one thing
    that must never be quiet is a failure.
    """
    try:
        # Table is the default: it puts the comparison that actually gets
        # made — which principalships are open, where, for how much — on
        # one screen. --list restores the region-grouped prose form.
        if args.profile == "target":
            report = render_target_report(target_recs or [], other_recs or [], meta, {})
        else:
            report = (render_text if args.list else render_table)(groups, meta)
    except Exception as exc:
        logger.exception("Rendering the report failed: %r", exc)
        print(
            "## !! STATUS: BROKEN - the report could not be rendered\n\n"
            f"- `{type(exc).__name__}: {exc}`",
        )
        return False, False

    if getattr(args, "json", ""):
        try:
            write_json_atomic(args.json, build_json(
                target_recs or [], other_recs or [], meta, args.profile,
                _district_status(meta, args._districts_info), tuple(_split_csv(args.regions)) or sweep_config.TARGET_REGIONS,
                {"districts_requested": _split_csv(args.districts), "force_all": bool(args.force_all)},
            ))
        except Exception as exc:
            logger.error("Could not write --json file: %r", exc)
            meta.notes.append(f"--json write failed ({type(exc).__name__}: {exc}).")

    report_shown = bool(args.report or meta.severity == "broken")
    try:
        if report_shown:
            print(report)
        else:
            total_open = sum(len(jobs) for jobs in groups.values())
            print(
                f"{meta.total_new} new / {total_open} open admin "
                f"role(s) across {len(groups)} region(s). "
                f"{meta.districts_ok}/{meta.districts_attempted} districts ok"
                + (f", {meta.failed_count} failed" if meta.failed_count else "")
                + ". Nothing was marked seen; re-run with --report for the full list."
            )
        sys.stdout.flush()
    except Exception as exc:
        logger.error("Could not write the report to stdout: %r", exc)
        return False, False

    return True, report_shown


if __name__ == "__main__":
    raise SystemExit(main())
