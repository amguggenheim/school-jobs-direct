"""Rendering: region-grouped digest as markdown for the terminal.

The workflow is on-demand: the user asks, the sweep runs, and he reads the
list in the terminal. There is no email path. The default renderer is :func:`render_table`
(one table per role type); :func:`render_text` (in
:mod:`jobsweep.render_text`, re-exported here) is the region-grouped
list used with ``--list``.

Digest shape: the **full standing list** of currently-open matching roles,
grouped by region, with anything new since the last run badged ``NEW`` and
sorted to the top of its region. On-demand means he wants the whole current
picture with the deltas marked, not deltas alone.

:func:`group_by_region` turns a flat job list into ``{region: [jobs]}``;
:func:`render_text` turns that plus a :class:`RunMeta` into what the user
reads.

What this module is careful about:

* **Never silent.** The report leads with a status block. "No new postings"
  and "every district failed" are worded completely differently, at the top,
  before the jobs.
* **Links are either safe and absolute, or absent.** :func:`safe_href` only
  emits ``http``/``https``. A posting with a relative, missing, ``javascript:``
  or otherwise unusable URL renders as plain text with a note: never dropped,
  never linked to nowhere.
* **Salary is never invented.** See
  :func:`jobsweep.salary_format.format_salary`.
* **The filter audit is catchable.** Rejected titles that contain a leadership
  word are surfaced in a short block at the top, because a wrongly rejected
  assistant principal is one line among ~1,800 in the full discard list.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from utils.dates import normalize_posted_date, parse_posted_date

from .config import REGION_DISPLAY_ORDER
from .filters import (
    BUCKET_CURRICULUM_INSTRUCTION,
    BUCKET_DISTRICT_ADMIN,
    BUCKET_EXECUTIVE,
    BUCKET_SCHOOL_ADMIN,
    classify_role,
    is_unsure,
)
from .job_fields import _field_of, _text_of
from .salary_format import format_salary
from .state import SeenStore

# Timestamps are stored and compared in UTC and displayed in the user's
# timezone. He reads the Chicago-suburb postings from Denver too, so one
# display zone is correct.
DISPLAY_TZ = ZoneInfo("America/Denver")

# Jobs whose district is not in the registry land here rather than vanishing.
UNKNOWN_REGION = "Other / unmatched district"

# Human labels for the classifier's buckets.
_BUCKET_LABELS = {
    BUCKET_SCHOOL_ADMIN: "School administration",
    BUCKET_DISTRICT_ADMIN: "District leadership",
    BUCKET_CURRICULUM_INSTRUCTION: "Curriculum & instruction",
    BUCKET_EXECUTIVE: "Executive",
}


@dataclass
class RunMeta:
    """Everything the digest needs to say about *how the run went*.

    ``started_at`` / ``finished_at`` accept either a timezone-aware
    ``datetime`` or a UTC ISO-8601 string; the renderers format whichever they
    get into America/Denver local time.

    ``districts_failed`` is a list of ``(district_name, error_string)`` pairs.
    ``districts_zero`` is a list of district names that scraped cleanly but
    returned nothing at all — the signature of a silently broken selector, so
    it is always surfaced.

    ``new_keys`` carries the :meth:`SeenStore.job_key` of every posting that is
    new since the last run, which is how the renderers know what to badge
    ``NEW`` and sort to the top. Empty means nothing is badged; under
    ``--force-all`` the seen-state is bypassed, so every posting is in it.
    """

    started_at: Any = None
    finished_at: Any = None
    districts_attempted: int = 0
    districts_ok: int = 0
    districts_failed: list = field(default_factory=list)
    districts_zero: list = field(default_factory=list)
    total_scraped: int = 0
    total_kept: int = 0
    total_new: int = 0
    # Keys of the postings that are new since the last run (see above).
    new_keys: set = field(default_factory=set)
    # Districts whose scrape overran its hard timeout and was abandoned. Their
    # worker threads may still be unwinding, and whatever they would have
    # returned is not in this digest, so they are named explicitly.
    abandoned_districts: list = field(default_factory=list)
    # Every posting the filter rejected, as {"title", "district", "reason"}.
    # Rendered as an auditable list rather than a count: a filter that drops
    # a real role looks identical to a quiet job market, and reading the
    # discard pile is the only way to catch that.
    filtered_out: list = field(default_factory=list)
    # Postings whose locator matched a remembered one but whose title changed.
    # Maps job_key -> state.Retitle. Badged RETITLED rather than NEW, so an ATS
    # editing a title (appending a req number, fixing a typo) does not look
    # like a fresh posting.
    retitled_keys: dict = field(default_factory=dict)
    # (district, previous_count, current_count) for districts that returned far
    # fewer raw postings than last run. This is the per-district counterpart to
    # the all-districts-empty check in `severity`: without it, ONE district
    # whose selector quietly breaks is indistinguishable from a quiet board.
    suspect_districts: list = field(default_factory=list)
    # Postings that classify_role kept but location_scope put out of area:
    # {district: {area: count}}. Counted, never listed, never silent.
    out_of_area: dict = field(default_factory=dict)
    # The same postings as a list of {title, district, url, area}, so the JSON
    # can name them (a count alone hides a mis-scoped real role).
    out_of_area_jobs: list = field(default_factory=list)
    # Postings kept with an unparseable / ambiguous location (area unknown).
    area_unknown_count: int = 0
    # Free-form warnings surfaced in the status block (corrupt state file,
    # unmerged registry additions, send retries, runtime budget exhausted).
    notes: list = field(default_factory=list)

    # -- derived helpers used by both renderers ------------------------

    @property
    def failed_count(self) -> int:
        return len(self.districts_failed or [])

    @property
    def zero_count(self) -> int:
        return len(self.districts_zero or [])

    @property
    def severity(self) -> str:
        """``"broken"``, ``"degraded"`` or ``"clean"``.

        "Broken" means the sweep learned nothing: no districts were attempted,
        every one failed, or — the subtle case — every district that
        "succeeded" returned an empty board.

        That last rule exists because of a live observation: districts pointed
        at a hostname that does not resolve came back as a *clean zero*, since
        the scraper catches the connection error and returns ``[]``. From this
        layer a swallowed network failure and a quiet board are identical, so
        the only honest reading of "every board was empty" is "the pipeline is
        broken" — a real district job board is never completely empty.
        """
        attempted = self.districts_attempted or 0
        if attempted == 0:
            return "broken"
        # A district that collapsed against its own history is the single most
        # likely shape of a silent failure, so it degrades the whole run.
        if self.suspect_districts:
            return "degraded"
        if self.districts_ok == 0:
            return "broken"
        if self.total_scraped == 0 and self.zero_count >= self.districts_ok:
            return "broken"
        if self.failed_count:
            return "degraded"
        return "clean"

    @property
    def broken_reason(self) -> str:
        """Why the run is broken, phrased for a human. ``""`` if it is not."""
        if self.severity != "broken":
            return ""
        attempted = self.districts_attempted or 0
        if attempted == 0:
            return "no districts were loaded at all"
        if self.districts_ok == 0:
            return f"0 of {attempted} districts returned"
        return (
            f"all {self.districts_ok} district(s) that responded returned an "
            f"empty board - that is a broken scrape, not a quiet day"
        )


# ---------------------------------------------------------------------------
# Per-job helpers (field access lives in jobsweep.job_fields)
# ---------------------------------------------------------------------------


def _is_new(job: Any, meta: RunMeta) -> bool:
    """True if this posting is in ``meta.new_keys``."""
    keys = getattr(meta, "new_keys", None)
    if not keys:
        return False
    try:
        return SeenStore.job_key(job) in keys
    except Exception:
        return False


def _grade_of(job: Any) -> str | None:
    """The pay-grade text for a verdict recompute (same rule as run._job_grade:
    the resolver's ``pay_grade`` wins, else the raw salary text). The
    renderers recompute verdicts from titles, so without this a posting kept
    in run.py on an admin-grade signal would lose its `unsure:` label here.
    """
    grade = _text_of(job, "pay_grade")
    return grade or _text_of(job, "salary_raw") or None



def __getattr__(name: str):
    """Lazily expose ``render_text`` (defined in :mod:`jobsweep.render_text`).

    ``render_text.py`` imports shared helpers from this module, so this
    module cannot import it at the top level without a cycle. The lazy
    attribute keeps ``from jobsweep.render import render_text`` working
    exactly as before.
    """
    if name == "render_text":
        from .render_text import render_text

        return render_text
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

# ---------------------------------------------------------------------------
# URLs
# ---------------------------------------------------------------------------


def safe_href(raw: Any) -> str | None:
    """Return an absolute ``http(s)`` URL safe to put in a link, else ``None``.

    Rejects relative paths (the scrape layer resolves those against the
    district's base URL, so anything still relative here is unusable),
    ``javascript:``, ``data:``, ``mailto:`` and every other scheme, plus
    anything containing control characters, whitespace, or markdown-breaking
    parentheses. The caller renders a ``None`` result as plain text.
    """
    try:
        text = str(raw or "").strip()
    except Exception:
        return None
    if not text:
        return None
    # Control characters and raw whitespace inside a URL are either an
    # injection attempt or a scraper bug; either way it is not a link.
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        return None
    if " " in text or "\t" in text:
        return None
    lowered = text.casefold()
    if not (lowered.startswith("http://") or lowered.startswith("https://")):
        return None
    # Needs something after the scheme to be a real destination.
    remainder = text.split("//", 1)[1] if "//" in text else ""
    if not remainder or remainder.startswith("/"):
        return None
    return text


def _markdown_href(raw: Any) -> str | None:
    """Safe URL, additionally escaped for a markdown ``[text](url)`` target.

    Unbalanced parentheses in a URL break markdown link parsing, so they are
    percent-encoded. Everything else about the URL is left alone.
    """
    href = safe_href(raw)
    if href is None:
        return None
    return href.replace("(", "%28").replace(")", "%29")


def _markdown_text(value: str) -> str:
    """Neutralize characters that would break a markdown bullet or link text."""
    text = " ".join(str(value).split())
    # `[` / `]` would terminate the link text early; backticks and pipes can
    # confuse terminal markdown renderers and tables.
    return text.replace("[", "(").replace("]", ")").replace("`", "'").replace("|", "/")


# ---------------------------------------------------------------------------
# Grouping
# ---------------------------------------------------------------------------


def group_by_region(jobs: list, districts: list[dict]) -> dict[str, list]:
    """Group jobs by their district's region.

    ``districts`` is the registry slice from :func:`jobsweep.config.load_districts`
    and supplies the district → region mapping. A job whose district is not in
    that list is put under :data:`UNKNOWN_REGION` rather than dropped — a
    rename upstream should produce a visible oddity in the digest, not a
    disappearance.

    Regions come back in display order (``Denver Metro``, ``Chicago Suburbs``,
    then any other region alphabetically, then the unmatched bucket last).
    Only regions that actually have jobs appear as keys. Within a region, jobs
    are ordered by district name, then newest posted date first, then title;
    the renderers lift the ``NEW`` ones to the top of the region from there.
    """
    region_of: dict[str, str] = {}
    for district in districts or []:
        try:
            name = str(_field_of(district, "name", "")).strip()
            region = str(_field_of(district, "region", "")).strip()
        except Exception:
            continue
        if name:
            region_of[name.casefold()] = region or UNKNOWN_REGION

    buckets: dict[str, list] = {}
    for job in jobs or []:
        district_name = _text_of(job, "district")
        region = region_of.get(district_name.casefold(), UNKNOWN_REGION)
        buckets.setdefault(region or UNKNOWN_REGION, []).append(job)

    def _region_sort_key(region: str):
        if region == UNKNOWN_REGION:
            return (2, "")
        if region in REGION_DISPLAY_ORDER:
            return (0, f"{REGION_DISPLAY_ORDER.index(region):03d}")
        return (1, region.casefold())

    ordered: dict[str, list] = {}
    for region in sorted(buckets, key=_region_sort_key):
        ordered[region] = sorted(buckets[region], key=_job_sort_key)
    return ordered


def _job_sort_key(job: Any):
    """District A→Z, then newest posted date first, then title A→Z."""
    posted = parse_posted_date(_field_of(job, "posted_date", "")) or datetime(
        1970, 1, 1, tzinfo=timezone.utc
    )
    return (
        _text_of(job, "district").casefold(),
        -posted.timestamp(),
        _text_of(job, "title").casefold(),
    )


def _bucket_label(job: Any) -> str:
    verdict = classify_role(_text_of(job, "title"), pay_grade=_grade_of(job))
    return _BUCKET_LABELS.get(verdict.get("bucket", ""), "")


# ---------------------------------------------------------------------------
# Shared formatting bits
# ---------------------------------------------------------------------------


def _as_local_datetime(value: Any) -> datetime | None:
    """Coerce a ``datetime`` or UTC ISO string into America/Denver local time."""
    if value is None:
        return None
    moment: datetime | None = None
    if isinstance(value, datetime):
        moment = value
    else:
        try:
            text = str(value).strip().replace("Z", "+00:00")
            moment = datetime.fromisoformat(text)
        except (TypeError, ValueError):
            return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    try:
        return moment.astimezone(DISPLAY_TZ)
    except Exception:
        return moment


def _format_run_time(value: Any) -> str:
    """"Thu Dec 4, 3:12 PM MST", or "unknown" if the value is unusable."""
    local = _as_local_datetime(value)
    if local is None:
        return "unknown"
    # %-d / %-I are glibc/BSD extensions for un-padded values; both are
    # available on macOS and Linux, which is everywhere this runs.
    return local.strftime("%a %b %-d, %-I:%M %p %Z")


def _format_posted(job: Any) -> str:
    """Posted date as ``YYYY-MM-DD``, via the canonical parser, or ``""``."""
    return normalize_posted_date(_field_of(job, "posted_date", "")) or ""


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    return singular if count == 1 else (plural or f"{singular}s")


def _shorten(value: Any, limit: int) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


# ---------------------------------------------------------------------------
# Markdown / plain text — the primary output
# ---------------------------------------------------------------------------


# Role types in the order they matter to the reader: a principalship outranks a
# coordinator role, and "newest first" only makes sense within a type.
_BUCKET_ORDER = (
    "School administration",
    "Executive",
    "District leadership",
    "Curriculum & instruction",
)

# District names are long and repetitive in a table ("Cherry Creek School
# District" is 28 characters of which 17 are boilerplate). Trimming the
# boilerplate buys back the width that makes a row fit on one line.
_DISTRICT_NOISE = re.compile(
    r"\s+(School District|Public Schools|School Dist\.?|Schools)$", re.I
)


def _short_district(name: str) -> str:
    trimmed = _DISTRICT_NOISE.sub("", str(name or "").strip())
    return trimmed if len(trimmed) <= 26 else trimmed[:25].rstrip() + "…"


def render_table(groups: dict, meta: "RunMeta") -> str:
    """One readable table per role type, each role a clickable link.

    The region-grouped list reads well for one district but buries the
    comparison actually being made — which principalships are open, where, and
    for how much. This puts that on one screen.

    Readability decisions, all learned from staring at the first draft:
    one table per role type instead of a Type column (a repeated value in
    every row is wasted width); no Region column, because the district name
    already says it; district boilerplate trimmed; and a NEW marker rather
    than a column.
    """
    from .render_text import render_text_leadership_rejects, render_text_status

    groups = groups or {}
    meta = meta or RunMeta()

    rows_by_bucket: dict[str, list[dict]] = {}
    total = 0
    for region, jobs in groups.items():
        for job in jobs or []:
            title = _markdown_text(_text_of(job, "title")) or "(untitled posting)"
            if len(title) > 56:
                title = title[:53].rstrip() + "…"
            href = _markdown_href(_field_of(job, "url", ""))
            bucket = _bucket_label(job)
            rows_by_bucket.setdefault(bucket, []).append({
                "cell": f"[{title}]({href})" if href
                        else f"**{title}** _(no usable link)_",
                "district": _short_district(_text_of(job, "district")),
                "salary": format_salary(job).strip("()") or "—",
                "posted": _format_posted(job) or "—",
                "sort": str(_field_of(job, "posted_date", "") or ""),
                "new": "•" if _is_new(job, meta) else "",
            })
            total += 1

    lines = [
        "# OneBoard admin sweep",
        "",
        f"**{total} open {_plural(total, 'role')}** · "
        f"{_format_run_time(meta.started_at)} · • = new since last run",
        "",
    ]
    lines.extend(render_text_status(meta, 0))

    ordered = [b for b in _BUCKET_ORDER if b in rows_by_bucket]
    ordered += [b for b in sorted(rows_by_bucket) if b not in _BUCKET_ORDER]
    for bucket in ordered:
        rows = sorted(rows_by_bucket[bucket], key=lambda r: r["sort"], reverse=True)
        lines.append("")
        lines.append(f"## {bucket} ({len(rows)})")
        lines.append("")
        lines.append("| | Role | District | Salary | Posted |")
        lines.append("|---|---|---|---|---|")
        for row in rows:
            lines.append(
                f"| {row['new']} | {row['cell']} | {row['district']} | "
                f"{row['salary']} | {row['posted']} |"
            )

    lines.append("")
    lines.extend(render_text_leadership_rejects(meta))
    return "\n".join(lines)


