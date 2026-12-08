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

from .render import (
    RunMeta,
    _field_of,
    _format_posted,
    _format_run_time,
    _is_new,
    _markdown_href,
    _markdown_text,
    _plural,
    _render_text_status,
    _short_district,
    _text_of,
    format_salary,
)
from .scope import parse_location

SCHEMA_VERSION = 1


def _num(value: Any):
    try:
        return None if value in (None, "") else float(value)
    except (TypeError, ValueError):
        return None


def make_record(job: Any, verdict: dict, scope_status: str, target_match: bool | None,
                target_reason: str, meta: RunMeta) -> dict:
    """One flat, JSON-safe record for a kept posting."""
    area, school = parse_location(_field_of(job, "location", ""))
    salary_raw = _text_of(job, "salary_raw")
    return {
        "district": _text_of(job, "district"),
        "title": _text_of(job, "title"),
        "url": _text_of(job, "url"),
        "location": _text_of(job, "location"),
        "area": area or None,
        "area_unknown": scope_status == "unknown" or not area,
        "school": school or None,
        "posted_date": _text_of(job, "posted_date") or None,
        "salary": salary_raw or None,
        "salary_min": _num(_field_of(job, "salary_min", None)),
        "salary_max": _num(_field_of(job, "salary_max", None)),
        "salary_period": _text_of(job, "salary_period") or None,
        "bucket": verdict.get("bucket", ""),
        "filter_reason": verdict.get("reason", ""),
        "target_match": target_match,
        "target_reason": target_reason,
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


def render_target_report(target: list[dict], other: list[dict], meta: RunMeta, jobs_by_key: dict) -> str:
    """Markdown: target matches first, then the 'Other leadership' group."""
    lines = [
        "# OneBoard target sweep",
        "",
        f"**{len(target)} target {_plural(len(target), 'match', 'matches')}** · "
        f"{len(other)} other leadership · {_format_run_time(meta.started_at)} · • = new",
        "",
    ]
    lines.extend(_render_text_status(meta, 0))

    lines += ["", f"## Target matches ({len(target)})", ""]
    if not target:
        lines.append("_None in scope right now. Check the status block above "
                     "(out-of-area counts, failed districts) before reading this as a quiet market._")
    else:
        lines += ["| | Role | School | Area | District | Posted | Salary | Why |",
                  "|---|---|---|---|---|---|---|---|"]
        for rec in sorted(target, key=_sort_key, reverse=True):
            lines.append(
                f"| {'•' if rec['is_new'] else ''} | {_row_title(rec)} | "
                f"{_markdown_text(rec['school'] or '—')} | {_markdown_text(rec['area'] or 'unknown')} | "
                f"{_short_district(rec['district'])} | {rec['posted_date'] or '—'} | "
                f"{_markdown_text(rec['salary'] or '—')} | {_markdown_text(rec['target_reason'])} |"
            )

    lines += ["", f"## Other leadership (not on your list) ({len(other)})", "",
              "_Kept leadership postings that missed the target profile, with why. "
              "Use this to narrow down._", ""]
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
        # Every posting classify_role dropped (in-scope districts, before the
        # location check), with its reason. The audit trail for "did it miss
        # something?" — never trimmed.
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


def write_json_atomic(path: str, payload: dict) -> None:
    """Write via temp file + rename so a crash never leaves half a file."""
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
