"""Target-profile report: flat records, markdown rendering, JSON export.

Schema is documented in jobsweep/README.md ("JSON output"). Flat on purpose.
Salary is only what the scraper captured; nothing is inferred.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from typing import Any

from .families import family_index, family_label
from .job_fields import _field_of, _text_of
from .salary_lookup import display_marker_for_basis
from .render import (
    RunMeta,
    _format_run_time,
    _is_new,
    _markdown_href,
    _markdown_text,
    _plural,
    _render_text_status,
    _short_district,
    _shorten,
)
from .scope import parse_location

SCHEMA_VERSION = 1


def _num(value: Any):
    try:
        return None if value in (None, "") else float(value)
    except (TypeError, ValueError):
        return None


def _resolved_display(salary_min: float | None, salary_max: float | None,
                      salary_period: str | None) -> str:
    """``$99,687–$146,454`` / ``$21.86–$32.12/hr`` for a resolved range.

    Same convention as render.format_salary: annual ranges carry no
    suffix, hourly/daily ranges keep their unit — an hourly figure is
    never annualised.
    """
    unit = {"hour": "/hr", "day": "/day"}.get(str(salary_period or "").casefold(), "")
    decimals = 2 if unit else 0

    def money(value: float) -> str:
        return f"${value:,.{decimals}f}"

    if salary_min is not None and salary_max is not None:
        if abs(salary_max - salary_min) < 0.005:
            return f"{money(salary_min)}{unit}"
        low, high = (salary_min, salary_max) if salary_max >= salary_min else (salary_max, salary_min)
        return f"{money(low)}–{money(high)}{unit}"
    single = salary_min if salary_min is not None else salary_max
    return f"{money(single)}{unit}" if single is not None else ""


def make_record(job: Any, verdict: dict, scope_status: str, target_match: bool | None,
                target_reason: str, meta: RunMeta, family: str | None = None) -> dict:
    """One flat, JSON-safe record for a kept posting."""
    area, school = parse_location(_field_of(job, "location", ""))
    salary_raw = _text_of(job, "salary_raw")
    salary_min = _num(_field_of(job, "salary_min", None))
    salary_max = _num(_field_of(job, "salary_max", None))
    salary_period = _text_of(job, "salary_period") or None
    pay_grade = _text_of(job, "pay_grade") or None
    salary_source = _text_of(job, "salary_source") or None
    salary_basis = _text_of(job, "salary_basis") or None
    # Resolved, not posting-stated: the dollars came from the posting's own
    # district's published schedule or public data (jobsweep.salary_lookup)
    # and the source says so. The display string is the verbatim posting
    # text when the posting stated pay; otherwise the resolved figure,
    # marked by its basis so a reader can always tell the kinds apart:
    # "· schedule" for a schedule lookup, "· public data" for a district's
    # own published range for the role, "· district avg" for a district's
    # own ISBE average (shown as "avg $X", never as a range).
    salary_resolved = bool(salary_source) and not salary_raw
    if salary_raw:
        salary_display = salary_raw
    elif salary_min is not None or salary_max is not None:
        if salary_basis == "public-average":
            salary_display = f"avg ${salary_min:,.0f} · district avg"
        else:
            salary_display = _resolved_display(salary_min, salary_max, salary_period)
            if salary_resolved:
                salary_display += display_marker_for_basis(salary_basis) or " · schedule"
    else:
        salary_display = None
    return {
        "district": _text_of(job, "district"),
        "title": _text_of(job, "title"),
        "url": _text_of(job, "url"),
        "location": _text_of(job, "location"),
        "area": area or None,
        "area_unknown": scope_status == "unknown" or not area,
        "school": school or None,
        "posted_date": _text_of(job, "posted_date") or None,
        "salary": salary_display,
        "salary_min": salary_min,
        "salary_max": salary_max,
        "salary_period": salary_period,
        "pay_grade": pay_grade,
        "salary_source": salary_source,
        "salary_basis": salary_basis,
        "salary_resolved": salary_resolved,
        "bucket": verdict.get("bucket", ""),
        "filter_reason": verdict.get("reason", ""),
        "target_match": target_match,
        "target_reason": target_reason,
        # Which target family matched (jobsweep.families); None for Other and
        # for the broad profile. The report groups target matches by family.
        "family": family,
        "is_new": bool(_is_new(job, meta)),
        # ISO time of the last good scrape when carried forward from a
        # snapshot because this run's scrape of the district failed.
        "stale_since": (_text_of(job, "stale_since") or None),
    }


def _sort_key(rec: dict):
    return (rec.get("posted_date") or "", rec.get("title") or "")


def _row_title(rec: dict) -> str:
    title = _markdown_text(rec["title"]) or "(untitled posting)"
    if len(title) > 70:
        title = title[:67].rstrip() + "…"
    href = _markdown_href(rec["url"])
    return f"[{title}]({href})" if href else f"**{title}** _(no usable link)_"


def _target_table(records: list[dict]) -> list[str]:
    """The target-matches table for one family group."""
    lines = ["| | Role | School | Area | District | Posted | Salary | Why |",
             "|---|---|---|---|---|---|---|---|"]
    for rec in sorted(records, key=_sort_key, reverse=True):
        lines.append(
            f"| {'•' if rec['is_new'] else ''} | {_row_title(rec)} | "
            f"{_markdown_text(rec['school'] or '—')} | {_markdown_text(rec['area'] or 'unknown')} | "
            f"{_short_district(rec['district'])} | {rec['posted_date'] or '—'} | "
            f"{_markdown_text(rec['salary'] or '—')} | {_markdown_text(rec['target_reason'])} |"
        )
    return lines


def render_target_report(target: list[dict], other: list[dict], meta: RunMeta, jobs_by_key: dict) -> str:
    """Markdown: target matches grouped by family, then near misses, then the
    filtered-out audit.

    Target matches are grouped by family (jobsweep.families.FAMILY_ORDER) so
    the list reads as "APs, then English C&I, then equity..." instead of one
    undifferentiated table. Other leadership is shown as "Near misses" — the
    borderline that missed the profile, each with its reason. The
    filtered-out audit is capped at 30 rows here; the full list is in the
    JSON (``"dropped"``) and on the HTML page.
    """
    lines = [
        "# OneBoard target sweep",
        "",
        f"**{len(target)} target {_plural(len(target), 'match', 'matches')}** · "
        f"{len(other)} near misses · {_format_run_time(meta.started_at)} · • = new",
        "",
    ]
    lines.extend(_render_text_status(meta, 0))

    lines += ["", f"## Target matches ({len(target)})", ""]
    if not target:
        lines.append("_None in scope right now. Check the status block above "
                     "(out-of-area counts, failed districts) before reading this as a quiet market._")
    else:
        by_family: dict[str, list[dict]] = {}
        for rec in target:
            by_family.setdefault(str(rec.get("family") or ""), []).append(rec)
        for family in sorted(by_family, key=family_index):
            group = by_family[family]
            label = family_label(family) if family else "Other targets"
            lines += ["", f"### {label} ({len(group)})", ""]
            lines.extend(_target_table(group))

    lines += ["", f"## Near misses — other leadership ({len(other)})", "",
              "_Kept leadership postings that missed the target profile, with why. "
              "If one of these should have been on your list, that's a filter miss: "
              "record the decision and it becomes a permanent test._", ""]
    if other:
        lines += ["| | Role | School | Area | Posted | Why not |", "|---|---|---|---|---|---|"]
        for rec in sorted(other, key=lambda r: (r["target_reason"], tuple(-ord(c) for c in (r["posted_date"] or "")))):
            lines.append(
                f"| {'•' if rec['is_new'] else ''} | {_row_title(rec)} | "
                f"{_markdown_text(rec['school'] or '—')} | {_markdown_text(rec['area'] or 'unknown')} | "
                f"{rec['posted_date'] or '—'} | {_markdown_text(rec['target_reason'])} |"
            )
    else:
        lines.append("_None._")

    # The dropped audit on the primary surface: the terminal report is the
    # thing actually read, and it previously could not answer "did it drop
    # something I wanted?" Capped here; the JSON and the HTML page carry all.
    filtered = list(getattr(meta, "filtered_out", None) or [])
    lines += ["", f"## Filtered out ({len(filtered)})", ""]
    if not filtered:
        lines.append("_Nothing was dropped._")
    else:
        shown = sorted(filtered, key=lambda e: str(e.get("title") or ""))[:30]
        lines.append("_First 30 by title; the full list is in the JSON "
                     "(`\"dropped\"`) and on the HTML page._")
        lines.append("")
        for entry in shown:
            title = _markdown_text(_shorten(str(entry.get("title") or "(untitled)"), 90))
            district = _markdown_text(_shorten(str(entry.get("district") or ""), 40))
            reason = _markdown_text(_shorten(str(entry.get("reason") or "no reason recorded"), 70))
            lines.append(f"- {title}" + (f" — {district}" if district else "") + f"  _[{reason}]_")
        if len(filtered) > len(shown):
            lines.append("")
            lines.append(f"_...and {len(filtered) - len(shown)} more in the JSON / HTML audit._")
    return "\n".join(lines)


def build_json(target: list[dict], other: list[dict], meta: RunMeta, profile: str,
               district_status: list[dict], regions: tuple, args_info: dict) -> dict:
    out_of_area = [
        {"district": d, "area": a, "count": c}
        for d, areas in sorted(meta.out_of_area.items())
        for a, c in sorted(areas.items(), key=lambda kv: -kv[1])
    ]
    return {
        "schema_version": SCHEMA_VERSION,
        "run": {
            "started_at": _iso(meta.started_at),
            "finished_at": _iso(meta.finished_at),
            "profile": profile,
            "regions": list(regions),
            "severity": meta.severity,
            "total_scraped": meta.total_scraped,
            "total_kept_in_scope": meta.total_kept,
            "total_new": meta.total_new,
            "area_unknown_count": meta.area_unknown_count,
            "notes": [str(n) for n in meta.notes],
            **args_info,
        },
        "target_matches": target,
        "other_leadership": other,
        "out_of_area": out_of_area,
        "out_of_area_total": sum(r["count"] for r in out_of_area),
        # Every out-of-area posting by name, so a mis-scoped real role is findable.
        "out_of_area_jobs": [
            {"title": str(r.get("title", "")), "district": str(r.get("district", "")),
             "url": str(r.get("url", "")), "area": str(r.get("area", "") or "unknown")}
            for r in (meta.out_of_area_jobs or [])
        ],
        "districts": district_status,
        # Every posting dropped, with its reason. The audit trail for "did it
        # miss something?" — never trimmed. That is the classify_role drops
        # (in-scope districts, before the location check) plus the
        # target-profile exclusions: principal / superintendent / chief /
        # executive roles the user ruled not wanted ("not wanted: ...").
        "dropped": [
            {"district": str(r.get("district", "")), "title": str(r.get("title", "")),
             "url": str(r.get("url", "")), "reason": str(r.get("reason", ""))}
            for r in (meta.filtered_out or [])
        ],
    }


def _iso(value: Any):
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()
    return str(value) if value else None


def write_json_atomic(path: str, payload: dict, *, fsync: bool = True,
                      sort_keys: bool = False) -> None:
    """Write via temp file + rename so a crash never leaves half a file.

    The one atomic JSON writer in the sweep: the seen-state store and the
    snapshot writer both delegate here. ``fsync`` (on by default) flushes
    the temp file to disk before the rename; ``sort_keys`` keeps the
    seen-state file's key order stable.
    """
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False, sort_keys=sort_keys)
            handle.write("\n")
            if fsync:
                handle.flush()
                os.fsync(handle.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
