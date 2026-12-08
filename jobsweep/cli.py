"""Command-line arguments for the sweep: ``_build_parser``.

Pure argument definition — it touches nothing else, so it lives here
instead of in :mod:`jobsweep.run`, which stays the orchestrator. Imported
by ``run.main``.
"""

from __future__ import annotations

import argparse

from . import config as sweep_config
from .scrape import BUDGET_SECONDS_PER_DISTRICT, DEFAULT_TOTAL_BUDGET_SECONDS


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
