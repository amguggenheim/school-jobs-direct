"""Pay-grade -> dollars, resolved from districts' published salary schedules.

The problem it solves: most Denver-metro boards do not print a dollar figure
on a leadership posting. They print a pay grade instead — Cherry Creek's
``Pay Range: Range 9, Grade ADMIN09``, Aurora's ``Salary Range: APT 3``,
Adams 14's ``PAY GRADE: ADM-04`` — and the dollars live on the district's
published salary schedule. The sweep used to leave those salaries blank
(Dec 7, 2026 run: 4 of 32 targets, 9 of 64 near misses had dollars). This
module closes that gap by looking the grade up in the district's own
published schedule. Aaron's direction, Dec 7, 2026: "you have access to the
internet, salaries should be easy to find" — he is right, and the lookup
below is the mechanism.

HARD RULE (same as ``utils/salary.py``): never invent a dollar figure. A
resolved salary is a lookup, not an estimate:

* the (district, grade) pair must exist in the schedule cache
  (``data/salary_schedules.json``), with its source recorded;
* a grade that is ambiguous, or a district with no cached schedule, leaves
  the salary blank — the posting is never penalised for that (see
  ``MISSING_DOLLARS_NEVER_COUNTS`` below);
* an hourly schedule figure is never annualised.

DISTRICT BY DISTRICT, ALWAYS
-----------------------------
A resolution uses ONLY the posting's own district's schedule or the
posting's own district's public salary data. Never another district's
numbers, never a regional or statewide average: salaries are district by
district, and a figure borrowed across districts is a fabricated figure.
Both lookups key on the exact district name; an unknown district resolves
to nothing. ``test_salary_lookup.py`` locks this in with cross-district
cases (Cherry Creek's ADMIN04 must not resolve for Aurora, and CPS's
Assistant Principal range must not resolve for New Trier).

ILLINOIS: PUBLIC SALARIES, SAME DISTRICT ONLY
----------------------------------------------
Illinois has no pay grades on its boards, but its salaries are public.
For an Illinois posting with no dollars, the resolver falls back to the
district's own published public salary data (``PublicSalaryCache``,
``data/illinois_public_salaries.json``), in two tiers — both strictly
same-district:

1. **Role range** — the district's own published range for that exact
   role (Chicago Public Schools states the range on its own postings).
   A role range is the posting's own district, own role, own dollars —
   the strongest Illinois evidence there is.
2. **District average** — the ISBE Illinois Report Card average
   administrator / average teacher salary for the district (SY 2024-25).
   Used ONLY as a labelled average (``avg $131,785 · district avg``),
   never as a range, and only when the posting's title class matches the
   average: administrator titles (principal, director, manager,
   coordinator, ...) take the administrator average; teacher-scale titles
   (coach, specialist, interventionist, teacher, ...) take the teacher
   average. Hourly postings and titles that fit neither class get
   nothing. The administrator average mixes every administrator in the
   district (superintendent included), so it is context for an
   administrator posting, not that role's pay — the record's source says
   exactly what the figure is.

If a district has no entry in the public cache, the posting stays
blank rather than borrowing another district's numbers.

ANNUAL REFRESH (ONCE A YEAR, NOT EVERY SWEEP)
----------------------------------------------
Schedules and public salary data change once a year, so the resolver is
built to be refreshed once a year and cached the rest of the year. Each
cache file records ``school_year`` / ``data_year``, ``refreshed_on`` and
``refresh_due``; the sweep never refetches — it reads the checked-in JSON.
``python -m jobsweep.salary_lookup check`` reports whether either cache
is past its refresh date; ``python -m jobsweep.salary_lookup refresh``
prints the per-source checklist. The refresh itself is a person
re-verifying each source against the new year's publication, updating the
JSON, bumping the year, and rerunning the tests and the backfill. Cadence:
Colorado schedules each August (new school year); ISBE Report Card each
fall.

WHERE THIS PLUGS INTO THE PIPELINE
------------------------------------
1. **Enrichment stage — ``jobsweep/run.py::_run``, after recovery, before
   the filter loop.** ``enrich_jobs(result.jobs)`` runs on every scraped
   posting: it parses the pay grade out of the text the scraper already
   captured (``salary_raw`` / ``description_snippet`` / ``location``),
   resolves dollars from the cache, and attaches three fields to the
   posting — ``pay_grade``, ``pay_grade_signal``, ``salary_source`` — plus
   ``salary_min`` / ``salary_max`` / ``salary_period`` / ``salary_basis``
   when resolvable. Resolution order per posting: a dollar figure the
   posting itself stated wins; then the pay grade against the district's
   published schedule; then — Illinois only — the district's own public
   salary data (role range first, district average second). Each step is
   strictly same-district. It never raises and never overwrites a dollar
   figure the posting itself stated. It needs no network: the caches are
   checked-in JSON files, so a rerun does not refetch anything.
2. **Filter signal — ``grade_signal_for(job)``.** This is the entry point
   the filter layer reads. Classification today (``jobsweep/filters.py``,
   ``classify_role``) is title-only; the grade signal is available to it as
   an additional, advisory signal — it is NOT a verdict on its own:

   * ``"admin"`` — an administrator-schedule grade (``ADMIN09``,
     ``ATP 3`` / ``APT 3``, ``ADM-04``). The district pays this role on its
     admin schedule, which indicates a leadership-level role.
   * ``"support"`` — an ESP/support-schedule grade (``ESP08``, ``ESP11``).
     Hourly, non-exempt. A director title can still sit on ESP (Cherry
     Creek's Before/After School Assistant Director is ESP08), so this
     signal must never veto a title-based keep — it only says which
     schedule pays the role.
   * ``"certified"`` — the posting points at the certified/licensed
     schedule with no grade. Placement (and therefore pay) depends on the
     person's education and experience step, so the resolver returns the
     whole schedule span, marked as a span.
   * ``"classified"`` — a classified hourly grade (``Grade 4, $19.41/hour``).
     Indicates a non-leadership, hourly role.
   * ``"unknown"`` — no grade found in the posting text.

   A filter that wants the grade reads ``grade_signal_for(job)``; it must
   never read ``salary_min``/``salary_max`` as a keep/drop test.
3. **Display — ``jobsweep/export.py::make_record``.** The record carries
   ``pay_grade``, ``salary_source`` and ``salary_resolved`` alongside the
   salary fields, so the markdown table, the JSON and the HTML page all
   show a resolved range — and any reader can tell a schedule-resolved
   figure from a posting-stated one.

MISSING_DOLLARS_NEVER_COUNTS
-----------------------------
A posting with no dollar figure — because the board shows only a grade the
cache does not cover, because the grade text was never captured, or because
the board shows nothing at all — must never count against it in filtering.
No filter in this repo reads a salary field today (verified Dec 7, 2026:
``grep salary`` across ``filters.py``, ``target.py``, ``scope.py``,
``run.py`` returns nothing in the classify path), and this module keeps it
that way: enrichment only *adds* information. ``test_salary_lookup.py``
locks the rule in: enriching a posting that cannot be resolved leaves its
filter verdict exactly as classification alone decided.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from .job_fields import _field_of
from .pay_grades import (
    ADMIN_GRADE_PREFIXES,
    SIGNAL_ADMIN,
    SIGNAL_CERTIFIED,
    SIGNAL_CLASSIFIED,
    SIGNAL_SUPPORT,
    SIGNAL_UNKNOWN,
    _posting_text,
    extract_pay_grade,
    grade_signal,
    grade_signal_for,
)
from .salary_caches import (
    BASIS_MARKERS,
    BASIS_PUBLIC_AVERAGE,
    BASIS_PUBLIC_RANGE,
    BASIS_SCHEDULE,
    DEFAULT_CACHE_PATH,
    DEFAULT_PUBLIC_CACHE_PATH,
    PublicSalaryCache,
    Resolution,
    SalaryCache,
    _as_float,
    display_marker_for_basis,
    format_money_range,
    resolve,
    resolve_public,
    role_key_for_title,
    title_salary_class,
)

# Re-exported so the existing import surface is untouched: everything
# above is importable from jobsweep.salary_lookup exactly as before.
# (``_posting_text`` / ``_as_float`` are the two private helpers the
# enrichment stage shares with the new modules.)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Enrichment (the pipeline stage)
# ---------------------------------------------------------------------------


def _set(job: Any, name: str, value: Any) -> None:
    if isinstance(job, dict):
        job[name] = value
    else:
        try:
            setattr(job, name, value)
        except Exception:
            pass


def enrich_listing(job: Any, cache: SalaryCache,
                   public_cache: PublicSalaryCache | None = None,
                   known_grades: dict | None = None) -> dict:
    """Enrich one posting with its pay grade and resolved salary.

    Sets ``pay_grade`` and ``pay_grade_signal`` whenever a grade is found
    in the posting's own text, and ``salary_min`` / ``salary_max`` /
    ``salary_period`` / ``salary_source`` / ``salary_basis`` when the
    salary resolves. Resolution order, all strictly same-district: a
    dollar figure the posting itself stated is never overwritten; then
    the pay grade against the district's published schedule; then a grade
    already learned for this (district, title) — a grade the researcher
    read off an earlier posting's detail page and filed in
    ``data/known_pay_grades.json``; then the district's own public
    salary data (role range, then district average). ``known_grades`` is
    the (district, title) -> entry map; when it is ``None`` the lookup is
    skipped (the caller — the run — loads the file and passes it in, so
    unit tests that do not pass it see no file I/O). A posting that
    cannot be resolved is left exactly as it was (blank salary, no
    penalty — see the module docstring). Returns a small stats dict
    (``graded``, ``resolved``, ``basis``) for the run log.
    """
    district = str(_field_of(job, "district") or "")
    grade = _field_of(job, "pay_grade") or extract_pay_grade(_posting_text(job), district)
    if grade:
        _set(job, "pay_grade", grade)
        _set(job, "pay_grade_signal", grade_signal(grade))
    else:
        _set(job, "pay_grade_signal", SIGNAL_UNKNOWN)
    resolved = False
    basis = ""
    # "Has dollars" means the posting itself stated a figure — parsed
    # min/max, or a "$<digits>" in the captured text. A non-empty
    # salary_raw alone does NOT count: grade-only prose such as
    # "Salary Range: APT 3" is text, not dollars, and is exactly what
    # resolution exists for. A posting-stated figure always wins over a
    # schedule lookup.
    captured_text = " ".join(
        str(_field_of(job, field) or "")
        for field in ("salary_raw", "description_snippet")
    )
    has_dollars = (
        _as_float(_field_of(job, "salary_min", None)) is not None
        or _as_float(_field_of(job, "salary_max", None)) is not None
        or bool(re.search(r"\$\s*\d", captured_text))
    )
    if grade and not has_dollars:
        resolution = resolve(
            district, grade, cache, title=str(_field_of(job, "title") or ""))
        if resolution is not None:
            _set(job, "salary_min", resolution.min)
            _set(job, "salary_max", resolution.max)
            _set(job, "salary_period", resolution.period)
            _set(job, "salary_source", resolution.source)
            _set(job, "salary_basis", resolution.basis)
            resolved = True
            basis = resolution.basis
    # A grade learned for this (district, title) — the researcher read it
    # off an earlier posting's detail page. Before this step a learned
    # grade only helped if the same title was re-posted as brand-new and
    # researched; now it resolves here, before classification, so the
    # grade can feed the filter the first time the posting is seen. The
    # posting's own text grade, when it resolved above, wins over a
    # learned one; a learned grade only fills the gap the text left.
    if not resolved and not has_dollars and known_grades:
        title = str(_field_of(job, "title") or "")
        entry = known_grades.get((district, title))
        if entry is not None:
            known_grade = str(entry.get("grade") or "")
            resolution = (
                resolve(district, known_grade, cache, title=title)
                if known_grade else None
            )
            if resolution is not None:
                _set(job, "pay_grade", known_grade)
                _set(job, "pay_grade_signal", grade_signal(known_grade))
                _set(job, "salary_min", resolution.min)
                _set(job, "salary_max", resolution.max)
                _set(job, "salary_period", resolution.period)
                _set(job, "salary_source", resolution.source)
                _set(job, "salary_basis", resolution.basis)
                resolved = True
                basis = resolution.basis
    if not resolved and not has_dollars and public_cache is not None:
        resolution = resolve_public(district, str(_field_of(job, "title") or ""), public_cache)
        if resolution is not None:
            _set(job, "salary_min", resolution.min)
            _set(job, "salary_max", resolution.max)
            _set(job, "salary_period", resolution.period)
            _set(job, "salary_source", resolution.source)
            _set(job, "salary_basis", resolution.basis)
            resolved = True
            basis = resolution.basis
    # "Carries a grade" counts a grade from the posting's own text and a
    # grade the known-grade step just attached — both feed the filter.
    return {"graded": bool(_field_of(job, "pay_grade")),
            "resolved": resolved, "basis": basis}


def enrich_jobs(jobs: list, cache: SalaryCache | None = None,
                public_cache: PublicSalaryCache | None = None,
                known_grades: dict | None = None) -> dict:
    """Enrich every scraped posting before classification runs.

    Loads the default caches when none are supplied. Never raises: a failure
    here must not sink a sweep — the run proceeds with un-enriched
    postings and the failure is logged. Returns ``{"graded": n,
    "resolved": n, "public_resolved": n, "total": n}`` (``public_resolved``
    counts the Illinois public-data resolutions among the resolved).
    ``known_grades`` is passed through to :func:`enrich_listing`; when it
    is ``None`` the known-grade lookup is skipped (the run loads the file
    and passes it in).
    """
    total = len(jobs or [])
    graded = resolved = public_resolved = 0
    try:
        cache = cache if cache is not None else SalaryCache.load()
        public_cache = public_cache if public_cache is not None else PublicSalaryCache.load()
        for job in jobs or []:
            try:
                stats = enrich_listing(job, cache, public_cache, known_grades)
            except Exception as exc:  # one bad posting must not stop the run
                logger.warning("Salary enrichment failed for a posting: %r", exc)
                continue
            graded += int(stats["graded"])
            resolved += int(stats["resolved"])
            public_resolved += int(bool(stats["resolved"] and stats["basis"] != BASIS_SCHEDULE))
    except Exception as exc:  # pragma: no cover - enrichment must never sink a run
        logger.error("Salary enrichment failed: %r", exc)
    return {"graded": graded, "resolved": resolved,
            "public_resolved": public_resolved, "total": total}


# ---------------------------------------------------------------------------
# Annual refresh (once a year, not every sweep)
# ---------------------------------------------------------------------------


def school_year_for_date(on_date=None):
    """The school year containing a date, as ``"2026-2027"``.

    A school year starts July 1: December 2026 is in 2026-2027, May 2027
    is still 2026-2027, August 2027 is 2027-2028.
    """
    from datetime import date as date_class

    on_date = on_date or date_class.today()
    start_year = on_date.year if on_date.month >= 7 else on_date.year - 1
    return f"{start_year}-{start_year + 1}"


def cache_status(on_date=None):
    """Freshness of each salary cache: name, data year, refresh date, stale?

    A cache is stale when today is past its ``refresh_due`` date. Stale
    does not mean unusable — the sweep keeps resolving from it and logs a
    warning — it means the annual refresh is due.
    """
    from datetime import date as date_class

    today = (on_date or date_class.today()).isoformat()
    schedule_cache = SalaryCache.load()
    public_cache = PublicSalaryCache.load()
    return [
        {
            "name": "Colorado schedules (data/salary_schedules.json)",
            "data_year": schedule_cache.school_year,
            "entries": len(schedule_cache),
            "districts": len(schedule_cache.districts()),
            "refreshed_on": schedule_cache.refreshed_on,
            "refresh_due": schedule_cache.refresh_due,
            "stale": bool(schedule_cache.refresh_due and today > schedule_cache.refresh_due),
        },
        {
            "name": "Illinois public salaries (data/illinois_public_salaries.json)",
            "data_year": public_cache.data_year,
            "entries": len(public_cache),
            "districts": len(public_cache.districts()),
            "refreshed_on": public_cache.refreshed_on,
            "refresh_due": public_cache.refresh_due,
            "stale": bool(public_cache.refresh_due and today > public_cache.refresh_due),
        },
    ]


def _print_check():
    """``check``: report whether either cache is past its refresh date."""
    current_school_year = school_year_for_date()
    print(f"Current school year: {current_school_year}")
    any_stale = False
    for status in cache_status():
        state = "STALE — refresh due" if status["stale"] else "current"
        any_stale = any_stale or status["stale"]
        print(
            f"- {status['name']}: data year {status['data_year'] or '(none)'}, "
            f"{status['entries']} entries across {status['districts']} districts, "
            f"refreshed {status['refreshed_on'] or '(never)'}, "
            f"refresh due {status['refresh_due'] or '(not set)'} — {state}."
        )
    if any_stale:
        print("Run `python -m jobsweep.salary_lookup refresh` for the checklist.")
        return 1
    print("Both caches are current; no refresh needed.")
    return 0


def _print_refresh_checklist():
    """``refresh``: the per-source checklist for the annual refresh.

    This prints what a person needs to re-verify; it fetches nothing.
    The refresh itself is manual by design — each source is a published
    document that must be read, not scraped: open each URL, confirm the
    new year's figures, update the JSON, bump the year and refresh date,
    then rerun the tests and the backfill.
    """
    schedule_cache = SalaryCache.load()
    public_cache = PublicSalaryCache.load()
    print("Annual salary refresh checklist (once a year; see jobsweep/README.md).")
    print()
    print("1. Colorado schedules — data/salary_schedules.json")
    print(f"   Current data year: {schedule_cache.school_year or '(none)'}; "
          f"refresh due {schedule_cache.refresh_due or '(not set)'}.")
    print("   For each district in the file, open the district's published")
    print("   salary schedule for the new school year (schedules publish each")
    print("   August) and confirm every cached grade's min/mid/max. Add new")
    print("   grades only after reading them in the published document.")
    print("   Schedule source pages:")
    for source_url in sorted({
            str(row.get("source_url") or "")
            for row in schedule_cache._entries.values()
    }):
        if source_url:
            print(f"   - {source_url}")
    print()
    print("2. Illinois public salaries — data/illinois_public_salaries.json")
    print(f"   Current data year: {public_cache.data_year or '(none)'}; "
          f"refresh due {public_cache.refresh_due or '(not set)'}.")
    print("   Role ranges: re-check each district's own posting text for the")
    print("   role (CPS states its range on the posting). District averages:")
    print("   re-read the new ISBE Report Card's average administrator and")
    print("   average teacher salary for each district (the Report Card")
    print("   publishes each fall). Adopt the new year wholesale — never one")
    print("   district at a time, so districts stay comparable.")
    print("   Public-data source pages:")
    for source_url in public_cache.source_urls():
        print(f"   - {source_url}")
    print()
    print("3. After updating both files: bump data_year / refreshed_on /")
    print("   refresh_due in each file, run `pytest tests/jobsweep`, then")
    print("   rerun the backfill (`python -m jobsweep.backfill_salaries`).")
    return 0


def _main(arguments=None):
    """Command line entry point: ``check`` or ``refresh``."""
    import argparse

    parser = argparse.ArgumentParser(
        description="Annual salary-cache check and refresh checklist.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser(
        "check", help="report whether either salary cache is past its refresh date")
    subparsers.add_parser(
        "refresh", help="print the per-source checklist for the annual refresh")
    parsed = parser.parse_args(arguments)
    if parsed.command == "check":
        return _print_check()
    return _print_refresh_checklist()


if __name__ == "__main__":
    raise SystemExit(_main())
