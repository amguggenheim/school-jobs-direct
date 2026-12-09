"""Backfill resolved salaries into an existing sweep JSON (one-off).

The Dec 7, 2026 sweep ran before pay-grade enrichment existed, so its
records carry no grade and no schedule-resolved dollars. This script
applies the resolver to that run after the fact:

1. Grade labels from ``data/known_pay_grades.json`` — grades read
   off the boards by browser verification that evening (the Oracle HCM
   list API carries no pay field, so the sweep never captured them).
   Each label resolves through ``jobsweep.salary_lookup`` against
   ``data/salary_schedules.json``; unresolvable grades stay blank.
2. Posting-stated dollar ranges (``data/verified_posting_ranges.json``)
   — figures the postings themselves state, recorded with that source,
   not schedule resolutions, keyed by the posting's normalized URL plus
   its title so a range is never applied to a different posting. DCSD's
   were verified by browser on the Workday detail pages; DPS's against
   the posting text as reproduced by independent mirrors (and the live
   board for the two directors).
3. Illinois public data (``resolve_public``): the posting's own
   district's published range for the role, else its ISBE district
   average for the title's class — strictly same-district, never
   borrowed. Districts with no public entry stay blank.

It then re-renders ``latest.md`` through the repo's own report path
(``render_target_report``) and rebuilds the HTML outputs
(``html_report.build``), so the refreshed run is exactly what a fresh run
with enrichment would have produced. Idempotent: re-running it changes
nothing the second time (already-resolved records are skipped).

Usage:
    .venv/bin/python -m jobsweep.backfill_salaries [--json PATH]
    (default: data/jobsweep/latest.json; writes latest.md + site/ + local/)
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

from .export import render_target_report, resolved_display, write_json_atomic
from .html_report import build as build_html
from .render import RunMeta
from .salary_caches import load_verified_ranges, verified_range_for
from .salary_lookup import (
    PublicSalaryCache,
    Resolution,
    SalaryCache,
    display_marker_for_basis,
    resolve,
    resolve_public,
)

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_JSON = REPO_ROOT / "data" / "jobsweep" / "latest.json"
KNOWN_GRADES = REPO_ROOT / "data" / "known_pay_grades.json"


def load_known_grades() -> dict[tuple[str, str], dict]:
    """(district, title) -> entry for ``data/known_pay_grades.json``.

    Public because the salary researcher shares it: a grade learned from
    a detail page is looked up the same way the backfill looks one up.
    """
    try:
        data = json.loads(KNOWN_GRADES.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Known pay grades unreadable (%s): %r", KNOWN_GRADES, exc)
        return {}
    out: dict[tuple[str, str], dict] = {}
    for entry in data.get("entries", []) or []:
        district = str(entry.get("district", ""))
        title = str(entry.get("title", ""))
        grade = str(entry.get("grade", ""))
        if district and title and grade:
            out[(district, title)] = entry
    return out


def _apply_resolution(rec: dict, grade: str, resolution: Resolution) -> None:
    rec["pay_grade"] = grade
    rec["salary_min"] = resolution.min
    rec["salary_max"] = resolution.max
    rec["salary_period"] = resolution.period or None
    rec["salary_source"] = resolution.source
    rec["salary_basis"] = resolution.basis
    rec["salary_resolved"] = True
    display = resolution.display()
    marker = display_marker_for_basis(resolution.basis)
    rec["salary"] = f"{display}{marker}" if display else None


def _apply_stated_range(rec: dict, low: float, high: float, period: str, source: str) -> None:
    rec["salary_min"] = low
    rec["salary_max"] = high
    rec["salary_period"] = period
    rec["salary_source"] = source
    rec["salary_basis"] = ""
    rec["salary_resolved"] = False
    rec["salary"] = resolved_display(low, high, period) or None


def backfill(sweep_json: Path) -> dict:
    """Apply resolutions to a sweep JSON in place; return coverage stats."""
    data = json.loads(sweep_json.read_text(encoding="utf-8"))
    cache = SalaryCache.load()
    public_cache = PublicSalaryCache.load()
    known = load_known_grades()
    verified_ranges = load_verified_ranges()
    stats = {"grade_resolved": 0, "stated_range": 0, "public_resolved": 0,
             "display_fixed": 0, "skipped": 0, "unresolved": 0}

    for section in ("target_matches", "other_leadership"):
        for rec in data.get(section, []) or []:
            if rec.get("salary_min") is not None or rec.get("salary"):
                # Two Dec 7 records carry posting-stated min/max in the JSON
                # but a null display string, so no rendered output shows
                # their dollars. Fill the display from the figures already
                # there — no lookup, no new numbers, posting-stated only.
                if not rec.get("salary") and rec.get("salary_min") is not None:
                    rec["salary"] = resolved_display(
                        rec.get("salary_min"), rec.get("salary_max"),
                        rec.get("salary_period")) or None
                    stats["display_fixed"] += 1
                stats["skipped"] += 1
                continue
            district = str(rec.get("district", ""))
            title = str(rec.get("title", ""))
            entry = known.get((district, title))
            if entry is not None:
                resolution = resolve(district, entry["grade"], cache, title=title)
                if resolution is not None:
                    _apply_resolution(rec, entry["grade"], resolution)
                    stats["grade_resolved"] += 1
                    continue
                stats["unresolved"] += 1
                logger.warning(
                    "Known grade %s for %s / %s did not resolve against the cache.",
                    entry["grade"], district, title,
                )
                continue
            # A verified range applies only to the posting it was
            # verified for: the normalized URL plus the title must both
            # match. A reposted title with a new URL gets nothing.
            verified = verified_range_for(rec.get("url"), title, verified_ranges)
            if verified is not None:
                _apply_stated_range(
                    rec, verified["min"], verified["max"],
                    verified["period"], verified["source"])
                stats["stated_range"] += 1
                continue
            public_resolution = resolve_public(district, title, public_cache)
            if public_resolution is not None:
                _apply_resolution(rec, "", public_resolution)
                stats["public_resolved"] += 1
                continue
            stats["unresolved"] += 1

    # --- re-render through the repo's own report path -------------------
    run = data.get("run", {}) or {}
    districts = data.get("districts", []) or []
    # The districts list carries one summary row ("(all)", status "clean")
    # that is not a district; the real districts are the other rows. A
    # "zero" district (scraped cleanly, returned nothing) counts as ok in
    # the original report, not as failed.
    real_districts = [d for d in districts if d.get("district") != "(all)"]
    meta = RunMeta(
        started_at=run.get("started_at"),
        finished_at=run.get("finished_at"),
        districts_attempted=len(real_districts),
        districts_ok=sum(1 for d in real_districts if d.get("status") in ("ok", "zero")),
        districts_failed=[
            (d.get("district", ""), d.get("detail", "")) for d in real_districts
            if d.get("status") == "failed"
        ],
        districts_zero=[d.get("district", "") for d in real_districts if d.get("status") == "zero"],
        total_scraped=int(run.get("total_scraped") or 0),
        total_kept=int(run.get("total_kept_in_scope") or 0),
        total_new=int(run.get("total_new") or 0),
        area_unknown_count=int(run.get("area_unknown_count") or 0),
        notes=list(run.get("notes") or []),
        filtered_out=list(data.get("dropped", []) or []),
    )
    # out_of_area is a flat list of {district, area, count} in the JSON;
    # rebuild the nested form the renderer expects.
    out_of_area: dict[str, dict[str, int]] = {}
    for row in data.get("out_of_area", []) or []:
        out_of_area.setdefault(str(row.get("district", "")), {})[str(row.get("area", ""))] = int(row.get("count", 0))
    meta.out_of_area = out_of_area
    meta.out_of_area_jobs = list(data.get("out_of_area_jobs", []) or [])

    target = data.get("target_matches", []) or []
    other = data.get("other_leadership", []) or []
    report = render_target_report(target, other, meta, {})

    out_dir = sweep_json.parent
    write_json_atomic(str(sweep_json), data)
    (out_dir / "latest.md").write_text(report, encoding="utf-8")
    build_html(sweep_json, out_dir / "site")
    build_html(sweep_json, out_dir / "local", inline=True)
    stats["targets_with_salary"] = sum(
        1 for r in target if r.get("salary_min") is not None or r.get("salary")
    )
    stats["other_with_salary"] = sum(
        1 for r in other if r.get("salary_min") is not None or r.get("salary")
    )
    stats["targets_total"] = len(target)
    stats["other_total"] = len(other)
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", type=Path, default=DEFAULT_JSON,
                        help="sweep JSON to backfill (default: data/jobsweep/latest.json)")
    args = parser.parse_args(argv)
    stats = backfill(args.json)
    print(
        f"Backfill complete: {stats['grade_resolved']} grade-resolved, "
        f"{stats['stated_range']} posting-stated ranges recorded, "
        f"{stats['public_resolved']} Illinois public-data resolutions, "
        f"{stats['display_fixed']} display strings filled from existing figures, "
        f"{stats['unresolved']} still blank, {stats['skipped']} already had salary."
    )
    print(
        f"Coverage now: targets {stats['targets_with_salary']}/{stats['targets_total']}, "
        f"near misses {stats['other_with_salary']}/{stats['other_total']}."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
