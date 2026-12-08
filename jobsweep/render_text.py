"""The region-grouped prose report: ``render_text``.

The console report — one section per region, new postings first, badged
``NEW``, then the standing list, then the labeled "Possible / unsure"
rows — plus the filter-audit sections (the leadership-word rejects, the
full discard pile, the status block) that make a wrongly dropped posting
catchable. ``render_table`` (one table per role type, the default) lives
in :mod:`jobsweep.render`, which re-exports ``render_text`` so existing
imports keep working.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from .filters import classify_role, is_unsure
from .render import (
    _bucket_label,
    _format_posted,
    _format_run_time,
    _grade_of,
    _is_new,
    _markdown_href,
    _markdown_text,
    _plural,
    _shorten,
)
from .salary_format import format_salary

if TYPE_CHECKING:
    from .render import RunMeta

# Row caps for the *console report*. The terminal has no size limit and the
# standing list is the whole point, so these exist only as a runaway guard.
MAX_ROWS_PER_REGION_TEXT = 500
MAX_ROWS_TOTAL_TEXT = 2000

def _partition_region(jobs: list, meta: RunMeta) -> tuple[list, list, list]:
    """Split one region's jobs into ``(new, standing, unsure)``.

    ``unsure`` takes precedence over the new/standing split: a borderline
    title belongs in the clearly-labeled section wherever it came from, so a
    guess is never presented with the same confidence as a hit.

    The verdict is recomputed with :func:`classify_role` rather than stashed on
    the job object. It is pure and deterministic, so recomputing cannot
    disagree with the filtering pass, and the renderers stay usable on any
    list of jobs with no preparation step.
    """
    new_rows: list = []
    standing_rows: list = []
    unsure_rows: list = []
    for job in jobs:
        verdict = classify_role(_text_of(job, "title"), pay_grade=_grade_of(job))
        if is_unsure(verdict):
            unsure_rows.append(job)
        elif _is_new(job, meta):
            new_rows.append(job)
        else:
            standing_rows.append(job)
    return new_rows, standing_rows, unsure_rows



def _apply_caps(
    groups: dict[str, list], per_region: int, total: int
) -> tuple[dict[str, list], dict[str, int], int]:
    """Truncate ``groups`` to the row caps.

    Returns ``(capped_groups, omitted_per_region, omitted_total)`` so the
    renderers can print an honest "N more" note. Truncation is always visible;
    rows are never dropped quietly.
    """
    capped: dict[str, list] = {}
    omitted: dict[str, int] = {}
    budget = max(total, 0)
    omitted_total = 0

    for region, jobs in groups.items():
        allowed = max(min(per_region, budget), 0)
        kept = jobs[:allowed]
        dropped = len(jobs) - len(kept)
        budget -= len(kept)
        capped[region] = kept
        if dropped > 0:
            omitted[region] = dropped
            omitted_total += dropped
    return capped, omitted, omitted_total


def render_text(groups: dict, meta: "RunMeta") -> str:
    """Markdown digest — the console report, and the record written to disk.

    Structure, top to bottom: headline counts, status block (loud if anything
    failed), then one section per region. Inside a region: everything new
    since the last run first, badged ``NEW``, then the rest of the standing
    list, then the labeled "Possible / unsure" rows.

    One line per posting so the report stays scannable in a terminal:
    ``- **NEW** [Title](url) ($min–$max) - District - Location - posted DATE``
    """
    groups = groups or {}
    meta = meta or RunMeta()
    capped, omitted, omitted_total = _apply_caps(
        groups, MAX_ROWS_PER_REGION_TEXT, MAX_ROWS_TOTAL_TEXT
    )
    total_open = sum(len(jobs) for jobs in groups.values())
    total_new = meta.total_new or 0

    lines: list[str] = []
    lines.append("# OneBoard admin sweep")
    lines.append("")
    lines.append(
        f"**{total_open} open {_plural(total_open, 'role')}** matching the admin / "
        f"district C&I filter across {len(groups)} "
        f"{_plural(len(groups), 'region')} &middot; **{total_new} new** since the "
        f"last run &middot; {_format_run_time(meta.started_at)}".replace("&middot;", "·")
    )
    lines.append("")

    # Status first: broken must never hide below the fold.
    lines.extend(render_text_status(meta, omitted_total))
    lines.append("")

    # The leadership-word audit goes right under the status block, before any
    # job rows, so a wrongly rejected "Assistant Principal - ..." is seen first.
    lines.extend(render_text_leadership_rejects(meta))

    if not groups:
        if meta.severity == "broken":
            lines.append(
                "**No postings are shown because the sweep itself failed.** "
                "This is not a quiet day - see the status block above."
            )
        else:
            lines.append(
                "No open administrator or district curriculum-and-instruction "
                "postings matched the filter. " + _coverage_sentence(meta)
            )
        lines.append("")
        # Zero matches is exactly when the discard pile matters most, so the
        # audit is printed here too rather than returning early without it.
        lines.extend(_render_text_filtered_out(meta))
        return "\n".join(lines)

    for region, jobs in capped.items():
        new_rows, standing_rows, unsure_rows = _partition_region(jobs, meta)
        headline = f"## {region} - {len(jobs)} open"
        if new_rows:
            headline += f", {len(new_rows)} new"
        lines.append(headline)
        lines.append("")

        if new_rows:
            lines.append(f"**New since the last run ({len(new_rows)})**")
            lines.append("")
            lines.extend(_render_text_rows(new_rows, badge=True, meta=meta))
            lines.append("")

        if standing_rows:
            if new_rows:
                lines.append(f"**Still open ({len(standing_rows)})**")
                lines.append("")
            lines.extend(_render_text_rows(standing_rows, badge=False, meta=meta))
            lines.append("")

        if unsure_rows:
            lines.append(f"**Possible / unsure ({len(unsure_rows)})** - "
                         "leadership-level titles the filter could not place "
                         "confidently, shown so a near-miss stays visible")
            lines.append("")
            lines.extend(_render_text_rows(unsure_rows, badge=False, meta=meta))
            lines.append("")

        if omitted.get(region):
            lines.append(
                f"_...and {omitted[region]} more in {region} not shown "
                f"(row cap {MAX_ROWS_PER_REGION_TEXT})._"
            )
            lines.append("")

    lines.extend(_render_text_filtered_out(meta))

    return "\n".join(lines)


def _coverage_sentence(meta: "RunMeta") -> str:
    """Say whether every district reported in, without overclaiming.

    "Every district reported in." is only true when every attempted district
    answered, none returned an empty board, none were abandoned on timeout and
    none were skipped. Anything else is spelled out.
    """
    attempted = meta.districts_attempted or 0
    skipped = max(attempted - (meta.districts_ok or 0) - meta.failed_count, 0)
    abandoned = len(getattr(meta, "abandoned_districts", None) or [])
    problems = []
    if meta.failed_count:
        problems.append(f"{meta.failed_count} failed")
    if meta.zero_count:
        problems.append(f"{meta.zero_count} returned zero postings")
    if abandoned:
        problems.append(f"{abandoned} timed out")
    if skipped:
        problems.append(f"{skipped} were skipped")
    if not problems and meta.severity == "clean" and attempted:
        return "Every district reported in."
    if not problems:
        return "The run was not clean - see the status block above."
    return "NOT every district reported in: " + ", ".join(problems) + " (see the status block above)."


# Words that make a rejected title worth a human look. Matched on word starts
# so "Principals" and "Instructional" count but "Deanna" does not.
_LEADERSHIP_WORD_RE = re.compile(
    r"\b(?:principal|dean|director|superintendent|administrator|coordinator|"
    r"supervisor|curriculum|instruction(?:al)?)s?\b",
    re.IGNORECASE,
)


def render_text_leadership_rejects(meta: "RunMeta") -> list[str]:
    """Short top-of-report block: rejected titles that contain a leadership word.

    The full "Filtered out" section has ~1,800 lines and ranks tier-1 kills
    last, so a wrongly dropped "Assistant Principal - Carpenter Elementary"
    is nearly invisible there. This block is the ten-line version of it.
    """
    hits = []
    for entry in list(getattr(meta, "filtered_out", None) or []):
        if isinstance(entry, dict) and _LEADERSHIP_WORD_RE.search(str(entry.get("title") or "")):
            hits.append(entry)
    if not hits:
        return []

    lines = [
        f"## Rejected despite a leadership word ({len(hits)})",
        "",
        "_Titles the filter dropped that contain principal, dean, director, "
        "superintendent, administrator, coordinator, supervisor, curriculum or "
        "instruction. Most are correct — an Athletic Director or a Drama "
        "Production Assistant Director is not an administrator posting. Scan "
        "for any that are: a wrongly-rejected AP is the one error nothing "
        "else in this report can show you._",
        "",
    ]
    for entry in sorted(hits, key=lambda e: (str(e.get("title") or "").lower(), str(e.get("district") or ""))):
        title = _markdown_text(_shorten(entry.get("title") or "(untitled)", 90))
        district = _markdown_text(_shorten(entry.get("district") or "", 40))
        reason = _markdown_text(_shorten(entry.get("reason") or "no reason recorded", 70))
        lines.append(f"- {title}" + (f" - {district}" if district else "") + f"  _[{reason}]_")
    lines.append("")
    return lines


# Exclusion reasons ordered by how likely they are to hide a genuine miss.
# A leadership title rejected over its *domain* or its *tier* is a judgment
# call worth reading; a wrestling coach is not. Groups are printed in this
# order so the rows that deserve a human eye come first.
_FILTER_REASON_RISK_ORDER = (
    "unrecognized domain",
    "out-of-scope domain",
    "below assistant-principal tier",
    "no administrator or leadership signal",
    "athletics subject",
    "performing-arts",
    "before/after-school",
    "club / camp",
    "classifier error",
)


def _filter_reason_rank(reason: str) -> int:
    """Sort key placing judgment-call rejections ahead of obvious ones."""
    lowered = (reason or "").lower()
    for index, marker in enumerate(_FILTER_REASON_RISK_ORDER):
        if marker in lowered:
            return index
    return len(_FILTER_REASON_RISK_ORDER)


def _render_text_filtered_out(meta: "RunMeta") -> list[str]:
    """Render the discard pile, grouped by the reason each posting was cut.

    This exists because a filter miss is invisible by construction. If
    "Coordinator of English Language Arts" is dropped, the digest looks like
    a normal quiet day — there is no error, no zero count, nothing to notice.
    Printing what was thrown away, with the reason, is what makes that
    catchable. Judgment-call reasons sort first; obvious ones last.
    """
    filtered = list(getattr(meta, "filtered_out", None) or [])
    if not filtered:
        return []

    by_reason: dict[str, list[dict]] = {}
    for entry in filtered:
        if not isinstance(entry, dict):
            continue
        reason = str(entry.get("reason") or "no reason recorded")
        by_reason.setdefault(reason, []).append(entry)

    if not by_reason:
        return []

    lines = [
        "---",
        "",
        f"## Filtered out ({len(filtered)})",
        "",
        "_Everything the filter rejected, and why. Scan the top groups — those "
        "are the judgment calls. If a real role is in here, the filter needs "
        "fixing, and this list is the only place it would show up._",
        "",
    ]

    ordered_reasons = sorted(
        by_reason, key=lambda r: (_filter_reason_rank(r), -len(by_reason[r]), r)
    )
    for reason in ordered_reasons:
        entries = by_reason[reason]
        lines.append(f"**{_markdown_text(reason)}** ({len(entries)})")
        lines.append("")
        for entry in sorted(entries, key=lambda e: str(e.get("title") or "")):
            title = _markdown_text(_shorten(entry.get("title") or "(untitled)", 110))
            district = _markdown_text(_shorten(entry.get("district") or "", 44))
            lines.append(f"- {title}" + (f" — {district}" if district else ""))
        lines.append("")

    return lines


def _render_text_rows(jobs: list, *, badge: bool, meta: "RunMeta | None" = None) -> list[str]:
    """One markdown bullet per posting.

    District, location, posted date and bucket all live on the same line after
    the link, which keeps the report scannable without sub-headings.
    """
    lines: list[str] = []
    for job in jobs:
        title = _markdown_text(_text_of(job, "title")) or "(untitled posting)"
        href = _markdown_href(_field_of(job, "url", ""))
        salary = format_salary(job)

        # A retitled posting is one we have already shown under a different
        # title. Badging it NEW would be a lie; hiding it would bury the fact
        # that a district edited the role. So it gets its own badge.
        retitles = getattr(meta, "retitled_keys", None) or {} if meta else {}
        retitle = None
        if retitles:
            try:
                from .state import SeenStore
                retitle = retitles.get(SeenStore.job_key(job))
            except Exception:
                retitle = None
        if retitle is not None:
            head = "- **RETITLED** "
        else:
            head = "- **NEW** " if badge else "- "
        if href:
            head += f"[{title}]({href})"
        else:
            # Honest about the dead link rather than linking nowhere.
            head += f"**{title}** _(no usable link in the posting)_"
        if salary:
            head += f" {salary}"
        if retitle is not None:
            previous = _markdown_text(_shorten(getattr(retitle, "previous_title", ""), 70))
            if previous:
                head += f" _(was: {previous})_"

        tail = [bit for bit in (
            _markdown_text(_text_of(job, "district")),
            _markdown_text(_text_of(job, "location")),
            (f"posted {_format_posted(job)}" if _format_posted(job) else ""),
            _bucket_label(job),
        ) if bit]
        lines.append(f"{head} - {' · '.join(tail)}" if tail else head)
    return lines


def render_text_status(meta: RunMeta, omitted_total: int) -> list[str]:
    """Status block for the markdown report."""
    attempted = meta.districts_attempted or 0
    clean_header = f"## STATUS: clean - all {attempted} districts reported"
    if meta.zero_count:
        # A clean run with empty boards in it is still worth a caveat in the
        # heading, not just a bullet further down.
        clean_header += f" ({meta.zero_count} returned nothing)"
    header = {
        "broken": f"## !! STATUS: BROKEN - {meta.broken_reason}",
        "degraded": f"## STATUS: partial - {meta.failed_count} of {attempted} districts failed",
        "clean": clean_header,
    }[meta.severity]

    lines = [header, ""]
    lines.append(
        f"- Districts: **{attempted}** attempted · **{meta.districts_ok}** ok · "
        f"**{meta.failed_count}** failed · **{meta.zero_count}** returned nothing"
    )
    lines.append(
        f"- Postings: **{meta.total_scraped}** scraped · **{meta.total_kept}** matched "
        f"the admin filter · **{meta.total_new}** new since last run"
    )
    suspects = list(getattr(meta, "suspect_districts", None) or [])
    if suspects:
        lines.append(
            "- **SUSPECT districts** (returned far fewer postings than last run "
            "— the likely shape of a scraper that quietly stopped matching):"
        )
        for entry in suspects:
            try:
                district_name, previous_count, current_count = entry
            except Exception:
                continue
            lines.append(
                f"    - {district_name}: {previous_count} -> {current_count} postings"
            )
    lines.append(
        f"- Window: {_format_run_time(meta.started_at)} -> {_format_run_time(meta.finished_at)}"
    )

    if meta.districts_failed:
        lines.append("- **Failed districts:**")
        for entry in meta.districts_failed:
            name, error = _unpack_failure(entry)
            lines.append(f"    - {name}: {_shorten(error, 160)}")
    if meta.districts_zero:
        lines.append(
            "- **Returned zero postings** (scraped fine, found nothing - a quiet "
            "board, or a broken selector): "
            + ", ".join(str(n) for n in meta.districts_zero)
        )
    if getattr(meta, "abandoned_districts", None):
        lines.append(
            "- **Abandoned after timeout** (their HTTP sessions were revoked; "
            "whatever they would have returned is NOT in this list): "
            + ", ".join(str(n) for n in meta.abandoned_districts)
        )
    if omitted_total:
        lines.append(f"- **{omitted_total} row(s) omitted** by the report size caps.")
    for note in meta.notes or []:
        lines.append(f"- **Note:** {_shorten(note, 300)}")
    return lines


def _unpack_failure(entry: Any) -> tuple[str, str]:
    """Tolerate a failure entry that is not a clean ``(name, error)`` pair."""
    try:
        name, error = entry
        return str(name), str(error)
    except Exception:
        return str(entry), "(unparseable failure record)"
