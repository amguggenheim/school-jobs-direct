"""Rendering: region-grouped digest as markdown for the terminal.

The workflow is on-demand: the user asks, the sweep runs, and he reads the
list in the terminal. There is no email path; this module has exactly one
renderer, :func:`render_text`.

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
* **Salary is never invented.** See :func:`format_salary`.
* **The filter audit is catchable.** Rejected titles that contain a leadership
  word are surfaced in a short block at the top, because a wrongly rejected
  assistant principal is one line among ~1,800 in the full discard list.
"""

from __future__ import annotations

import html
import logging
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from utils.dates import normalize_posted_date, parse_posted_date

from .config import REGION_DISPLAY_ORDER
from .filters import classify_role, is_unsure
from .salary_lookup import display_marker_for_basis
from .state import SeenStore

logger = logging.getLogger(__name__)

# Timestamps are stored and compared in UTC and displayed in the user's
# timezone. He reads the Chicago-suburb postings from Denver too, so one
# display zone is correct.
DISPLAY_TZ = ZoneInfo("America/Denver")

# Jobs whose district is not in the registry land here rather than vanishing.
UNKNOWN_REGION = "Other / unmatched district"

# Row caps for the *console report*. The terminal has no size limit and the
# standing list is the whole point, so these exist only as a runaway guard.
MAX_ROWS_PER_REGION_TEXT = 500
MAX_ROWS_TOTAL_TEXT = 2000

# Longest salary string we will display.
MAX_SALARY_CHARS = 60

# Human labels for the classifier's buckets.
_BUCKET_LABELS = {
    "school_admin": "School administration",
    "district_admin": "District leadership",
    "curriculum_instruction": "Curriculum & instruction",
    "executive": "Executive",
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
# Field access helpers (JobListing dataclass or plain dict)
# ---------------------------------------------------------------------------


def _field_of(job: Any, name: str, default: Any = "") -> Any:
    """Read ``name`` off a JobListing-like object or a dict, never raising."""
    try:
        if isinstance(job, dict):
            value = job.get(name, default)
        else:
            value = getattr(job, name, default)
    except Exception:
        return default
    return default if value is None else value


def _text_of(job: Any, name: str) -> str:
    """String field, whitespace-collapsed."""
    try:
        return " ".join(str(_field_of(job, name, "")).split())
    except Exception:
        return ""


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


# ---------------------------------------------------------------------------
# Salary
# ---------------------------------------------------------------------------

# Markers that tell us the figure is a rate, not an annual salary. Keeping the
# unit visible is the honest option — annualizing would invent a number.
_HOURLY_MARKERS = ("per hour", "/hour", "/hr", "hourly", "an hour")
_DAILY_MARKERS = ("per day", "/day", "daily", "per diem", "a day")


def _as_number(raw: Any) -> float | None:
    """Coerce to a usable positive finite number, else ``None``.

    Zero is treated as unknown on purpose: platforms with a salary column use
    ``0`` as their "not provided" placeholder, and rendering ``($0)`` would be
    worse than rendering nothing.
    """
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if math.isnan(value) or math.isinf(value) or value <= 0:
        return None
    return value


def _money(value: float, decimals: int) -> str:
    """``95000`` → ``$95,000``; ``42.5`` with 2 decimals → ``$42.50``."""
    return f"${value:,.{decimals}f}"


def _clean_salary_text(raw: str) -> str:
    """Collapse whitespace, unescape entities, truncate to the display cap."""
    text = html.unescape(str(raw))
    text = " ".join(text.split())
    # Trim punctuation that reads as noise at the end of a parenthetical.
    text = text.strip(" .,;:-–—|/")
    if len(text) > MAX_SALARY_CHARS:
        text = text[: MAX_SALARY_CHARS - 1].rstrip() + "…"
    return text


def format_salary(job: Any) -> str:
    """Return the parenthesised salary display string, or ``""`` if unknown.

    Salary display is formatted here and in sibling places that share the
    convention (``export._resolved_display``,
    ``salary_lookup.Resolution.display``); keep them in step when this
    changes. Resolution order:

    1. ``salary_min`` / ``salary_max`` when either is a usable positive number
    2. ``salary_raw`` when it is a non-empty string
    3. nothing — return ``""``

    Fields are read with ``getattr``-style access and defaults, so this works
    today against the current ``storage.models.JobListing`` (which has no
    salary fields at all) and keeps working unchanged once the scraper agent
    adds them.

    **Nothing is ever inferred.** No estimating from a salary schedule, no
    interpolating from a similar role, no carrying a figure over from another
    district, no annualizing an hourly rate. If the posting did not state a
    number this returns ``""`` and the digest shows no parenthetical at all —
    not ``(N/A)``, not ``(—)``. Every figure the user sees came from the
    posting itself.

    The one exception is a schedule *lookup* (jobsweep.salary_lookup): when
    the posting stated a pay grade instead of dollars, the enrichment stage
    resolves that grade against the district's own published schedule and
    records the source in ``salary_source``. That is not an estimate — it
    is the district's published range for that exact grade — but it is
    still marked: a resolved figure renders with a marker naming its basis
    (``· schedule`` for a schedule lookup, ``· public data`` for a
    district's own published range for the role, ``· district avg`` for a
    district's own ISBE average, shown as ``avg $X`` and never as a
    range), so a reader can always tell it from a posting-stated figure.
    A figure with no source and no posting text still renders nothing.

    Examples::

        ($95,000–$112,000)                   annual range
        ($95,000)                            single annual figure
        ($42.50/hr)                          hourly rate, unit preserved
        ($99,687–$146,454 · schedule)        schedule-resolved range
        (Per administrator salary schedule)  unparsed source text, cleaned
    """
    try:
        raw_text = str(_field_of(job, "salary_raw", "") or "")
        lowered = raw_text.casefold()
        # `salary_period` is authoritative when the parser set it: it is read
        # from what the posting actually said. Sniffing `salary_raw` for unit
        # words is only a fallback, and it silently failed for "Pay:
        # $42.50/hour" — the period was known but never consulted, so an
        # hourly rate rendered as "($42)", losing both the unit and the cents.
        period = str(_field_of(job, "salary_period", "") or "").casefold()
        if period in ("hour", "hourly", "hr"):
            unit, decimals = "/hr", 2
        elif period in ("day", "daily"):
            unit, decimals = "/day", 2
        elif period in ("year", "yearly", "annual", "annually"):
            unit, decimals = "", 0
        elif any(marker in lowered for marker in _HOURLY_MARKERS):
            unit, decimals = "/hr", 2
        elif any(marker in lowered for marker in _DAILY_MARKERS):
            unit, decimals = "/day", 2
        else:
            unit, decimals = "", 0

        low = _as_number(_field_of(job, "salary_min", None))
        high = _as_number(_field_of(job, "salary_max", None))
        # Resolved figures (jobsweep.salary_lookup) carry their source and
        # no posting-stated text; mark them by basis so they are never
        # mistaken for a figure the posting itself printed. A district
        # average renders as "avg $X", never as a range.
        basis = str(_field_of(job, "salary_basis", "") or "").strip()
        resolved = bool(str(_field_of(job, "salary_source", "") or "").strip()) and not raw_text.strip()
        if basis == "public-average" and low is not None:
            return f"(avg {_money(low, 0)} · district avg)"
        marker = display_marker_for_basis(basis) if resolved else ""
        if resolved and not marker:
            # Records written before the basis field existed carry a source
            # but no basis; those were schedule lookups.
            marker = " · schedule"

        if low is not None and high is not None:
            # A reversed range is a source-data error, not a reason to hide the
            # figures; present the ends in order.
            if high < low:
                low, high = high, low
            if abs(high - low) < 0.005:
                return f"({_money(low, decimals)}{unit}{marker})"
            # En dash between the ends, per the display spec.
            return f"({_money(low, decimals)}–{_money(high, decimals)}{unit}{marker})"

        single = low if low is not None else high
        if single is not None:
            return f"({_money(single, decimals)}{unit}{marker})"

        cleaned = _clean_salary_text(raw_text) if raw_text.strip() else ""
        if cleaned:
            return f"({cleaned})"
        return ""
    except Exception as exc:  # pragma: no cover - salary must never break a digest
        logger.warning("format_salary failed (%r) — omitting salary.", exc)
        return ""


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
    lines.extend(_render_text_status(meta, 0))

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
    lines.extend(_render_text_leadership_rejects(meta))
    return "\n".join(lines)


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
    lines.extend(_render_text_status(meta, omitted_total))
    lines.append("")

    # The leadership-word audit goes right under the status block, before any
    # job rows, so a wrongly rejected "Assistant Principal - ..." is seen first.
    lines.extend(_render_text_leadership_rejects(meta))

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


def _render_text_leadership_rejects(meta: "RunMeta") -> list[str]:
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


def _render_text_status(meta: RunMeta, omitted_total: int) -> list[str]:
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
