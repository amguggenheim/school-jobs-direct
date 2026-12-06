"""Seen-job state: what has already been reported, and nothing else.

The whole "which postings are new?" question reduces to a map of stable job
keys to the UTC timestamps each was first and most recently reported, plus a
per-district count baseline from the last run. That lives in one JSON file so
the sweep needs no database.

The rules this file exists to enforce:

* **Atomic writes.** Temp file in the same directory, ``flush`` + ``fsync``,
  then ``os.replace``. A crash mid-write leaves the previous state intact,
  never a truncated file.
* **Corruption degrades, never crashes and never wipes.** A malformed or
  truncated state file is moved aside to ``<name>.corrupt-<timestamp>`` and
  the run continues as if nothing had been seen — loudly, via
  :attr:`SeenStore.load_error`, which the report surfaces in its status block.
  The alternative (crashing) means no report at all; the other alternative
  (silently treating it as empty without saying so) means a mystery duplicate
  report.
* **Merge, never replace.** ``commit`` re-reads the file and merges, so a
  concurrent or overlapping run cannot clobber the other's keys. This project
  has been burned by DELETE+INSERT before.
* **Commit is the caller's decision.** ``filter_new`` is read-only on
  purpose: ``run.py`` only commits after the report has actually been shown to
  the user, so a failure to emit can never swallow a posting permanently.

Three things this module deliberately gets right, each of which was once
wrong:

1. **Recency, not discovery, is the prune clock.** ``commit`` stamps
   ``last_seen`` on every key the run still saw, and ``prune`` ages entries
   out by ``last_seen``. Ageing by ``first_seen`` (the old behaviour) meant a
   posting that stayed open past the window — Denver's October pool postings,
   for instance — was forgotten and came back badged NEW. ``first_seen`` is
   still stored, because "when did I first see this role" is genuinely useful
   information; it is just not a retention signal.
2. **The title is a value, not part of the identity.** A posting is
   identified by its district plus the strongest locator available: the ATS's
   own ``job_id``, else the canonicalized URL, else (only when there is
   neither) the title. An ATS that edits a title between runs — appending a
   requisition number, a date, a building, or fixing a typo — therefore does
   not re-badge the posting as NEW. It shows up through :meth:`retitles` as a
   *retitled* posting instead, which the renderer can badge RETITLED.
3. **A per-district count baseline.** A single district whose selector
   quietly breaks returns zero and reads as a quiet board; the only existing
   "broken" signal needs *every* responding district to be empty, which will
   never happen across fifty of them. :meth:`suspect_districts` compares this
   run's per-district counts against the last committed run's and names the
   ones that collapsed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, NamedTuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

logger = logging.getLogger(__name__)

# Bumped when the on-disk shape changes. An unknown (newer) version is treated
# as unreadable rather than guessed at; an older one is read and upgraded in
# place on the next write.
#
#   1 -> 2: entries gained ``last_seen``; the file gained ``district_counts``;
#           job keys stopped mixing the title into the hash. Version 1 keys
#           are still *read* (see _legacy_job_key) so upgrading cannot
#           re-badge a shelf full of already-reported postings.
STATE_VERSION = 2

# Default retention for pruning. 120 days of *silence* is long enough that a
# posting which sat open all semester does not reappear as "new" (it is being
# re-stamped every run while it stays open), and short enough that the file
# stays small and greppable.
DEFAULT_PRUNE_DAYS = 120

# A district is "suspect" when it returns fewer than this fraction of what it
# returned on the last committed run.
#
# Originally 0.5, on the reasoning that job boards breathe and the signal
# wanted was a collapse rather than a dip. Tightened to 0.7 after a live
# observation: Cherry Creek returned 50 postings on one run where three
# consecutive runs minutes later each returned exactly 85, and the scraper
# proved deterministic. That 41% loss was never reproduced and never
# explained — which is precisely the shape of a silently truncated page, and
# a 0.5 threshold would have waved it through.
#
# The asymmetry this whole tool is built on decides it: a spurious SUSPECT
# line costs one line of report that a human dismisses in a second, while a
# silently truncated board costs a job the user never learns existed.
SUSPECT_DROP_RATIO = 0.7

# Largest prune window we will attempt to turn into a date. Anything beyond
# this overflows `timedelta` / `datetime` arithmetic, and a window of ~2,700
# years already means "keep everything forever".
_MAX_PRUNE_DAYS = 1_000_000

# Caps on the human-readable values stored next to a key.
_MAX_STORED_DISTRICT = 120
_MAX_STORED_TITLE = 160


def _utc_now_iso() -> str:
    """Current time as UTC ISO-8601 with a trailing Z (storage format)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _field(job: Any, name: str, default: str = "") -> Any:
    """Read ``name`` off a JobListing-like object or a plain dict.

    Scrapers hand back ``JobListing`` dataclasses, but tests and fixtures
    sometimes use dicts; supporting both costs one function and removes a
    whole class of ``AttributeError``.
    """
    if isinstance(job, dict):
        value = job.get(name, default)
    else:
        value = getattr(job, name, default)
    return default if value is None else value


def _normalize_for_key(text: Any) -> str:
    """Lowercase, whitespace-collapsed form used inside dedupe keys."""
    try:
        return " ".join(str(text).split()).casefold()
    except Exception:
        return ""


# Query parameters that identify a *click*, not a posting. If these stay in
# the dedupe key, the same job re-badges as NEW every time a campaign tag
# changes — which would quietly destroy the meaning of the NEW badge.
_TRACKING_PARAM_PREFIXES = ("utm_",)
_TRACKING_PARAMS = frozenset(
    {
        "gclid", "fbclid", "msclkid", "dclid", "igshid", "mc_cid", "mc_eid",
        "_hsenc", "_hsmi", "_ga", "_gl", "yclid", "ref_src", "trk", "trkcampaign",
    }
)


def _is_tracking_param(name: str) -> bool:
    lowered = name.casefold()
    return lowered in _TRACKING_PARAMS or lowered.startswith(_TRACKING_PARAM_PREFIXES)


def _canonical_url(raw: Any) -> str:
    """Canonical URL form for keying.

    Drops the fragment (never identifies a different posting), a trailing
    slash, and any tracking parameters; sorts the surviving query parameters
    so that a platform reordering them does not look like a new job. Case-folds
    scheme and host only — path and remaining query values stay as-is because
    several ATS platforms use case-sensitive job ids there.
    """
    try:
        text = str(raw or "").strip()
        if not text:
            return ""
        parts = urlsplit(text)
        path = parts.path.rstrip("/") or parts.path
        query = ""
        if parts.query:
            kept = [
                (name, value)
                for name, value in parse_qsl(parts.query, keep_blank_values=True)
                if not _is_tracking_param(name)
            ]
            query = urlencode(sorted(kept))
        return urlunsplit(
            (parts.scheme.lower(), parts.netloc.lower(), path, query, "")
        )
    except Exception:
        return _normalize_for_key(raw)


def _as_count(value: Any) -> int | None:
    """A posting count as a non-negative int, or ``None`` if it is not one."""
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number >= 0 else None


class Retitle(NamedTuple):
    """One posting whose locator is already known but whose title changed.

    ``key`` is the same :meth:`SeenStore.job_key` the renderer uses for the
    NEW badge, so a renderer can test membership of the mapping returned by
    :meth:`SeenStore.retitles` exactly the way it tests ``meta.new_keys``.
    """

    key: str
    district: str
    previous_title: str
    current_title: str


class SeenStore:
    """JSON-backed record of which job keys have already been reported."""

    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        # Populated by _load() when the file could not be read; the run copies
        # this into the report's status block so a reset is never invisible.
        self.load_error: str | None = None
        self._seen: dict[str, dict]
        self._counts: dict[str, dict]
        self._seen, self._counts = self._load()

    # -- loading / saving ------------------------------------------------

    def _load(self) -> tuple[dict[str, dict], dict[str, dict]]:
        """Read the state file, degrading to empty-with-a-warning on any fault.

        Returns ``(seen, district_counts)``. Both are empty on any fault, and
        a fault is always recorded in :attr:`load_error`.
        """
        if not self.path.exists():
            logger.info("No seen-state file at %s — first run, treating as empty.", self.path)
            return {}, {}

        try:
            raw_text = self.path.read_text(encoding="utf-8")
        except Exception as exc:
            self.load_error = (
                f"Could not read seen-state file {self.path} ({type(exc).__name__}: {exc}). "
                f"Treating as empty — this report may repeat postings you have already seen."
            )
            logger.error(self.load_error)
            return {}, {}

        if not raw_text.strip():
            # An empty file is what a truncated write would leave behind.
            self.load_error = (
                f"Seen-state file {self.path} is empty. Treating as empty — this report "
                f"may repeat postings you have already seen."
            )
            logger.error(self.load_error)
            return {}, {}

        try:
            data = json.loads(raw_text)
        except Exception as exc:
            self._quarantine(f"unparseable JSON ({type(exc).__name__})")
            return {}, {}

        if not isinstance(data, dict):
            self._quarantine(f"top level is {type(data).__name__}, expected object")
            return {}, {}

        version = data.get("version", STATE_VERSION)
        if not isinstance(version, int) or version > STATE_VERSION:
            self._quarantine(f"unsupported state version {version!r}")
            return {}, {}

        seen = data.get("seen")
        if not isinstance(seen, dict):
            self._quarantine("missing or malformed 'seen' map")
            return {}, {}

        # Normalize entry shapes. An entry that is a bare string is read as a
        # first_seen timestamp (a shape earlier drafts could have written);
        # anything else gets a placeholder rather than being discarded.
        #
        # Nothing is rewritten here. A version-1 entry has no ``last_seen``,
        # and inventing one on read would be a lie about when the posting was
        # last on the board; prune() handles the undated case explicitly.
        cleaned: dict[str, dict] = {}
        malformed = 0
        for key, entry in seen.items():
            if not isinstance(key, str) or not key:
                malformed += 1
                continue
            if isinstance(entry, dict):
                cleaned[key] = entry
            elif isinstance(entry, str):
                cleaned[key] = {"first_seen": entry}
            else:
                malformed += 1
                cleaned[key] = {"first_seen": ""}
        if malformed:
            logger.warning(
                "Seen-state file %s had %d malformed entr(ies) — kept as seen anyway.",
                self.path,
                malformed,
            )

        counts = self._clean_counts(data.get("district_counts"))

        if version < STATE_VERSION:
            logger.info(
                "Seen-state file %s is version %d — reading it as-is and upgrading to "
                "version %d on the next write. Version-%d keys stay recognised, so "
                "nothing already reported will re-badge as NEW.",
                self.path, version, STATE_VERSION, version,
            )

        logger.info(
            "Loaded %d seen job key(s) and %d district count baseline(s) from %s.",
            len(cleaned), len(counts), self.path,
        )
        return cleaned, counts

    @staticmethod
    def _clean_counts(raw: Any) -> dict[str, dict]:
        """Normalize the ``district_counts`` map; never raises.

        Accepts either the stored ``{"count": int, "at": iso}`` shape or a
        bare integer, so a hand-edited file stays readable. A malformed entry
        is dropped rather than poisoning the baseline: no baseline means "no
        opinion", which is the safe direction — it can only cost a missed
        flag, never a false one.
        """
        if not isinstance(raw, dict):
            return {}
        cleaned: dict[str, dict] = {}
        for district, value in raw.items():
            if not isinstance(district, str) or not district.strip():
                continue
            if isinstance(value, dict):
                count = _as_count(value.get("count"))
                at = value.get("at")
                at = str(at) if isinstance(at, str) else ""
            else:
                count = _as_count(value)
                at = ""
            if count is None:
                continue
            cleaned[district] = {"count": count, "at": at}
        return cleaned

    def _quarantine(self, why: str) -> None:
        """Move a corrupt state file aside and record a loud warning.

        Renaming rather than overwriting means a bad parse can never destroy
        the history — the file is still on disk to inspect or restore.
        """
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        quarantine_path = self.path.with_name(f"{self.path.name}.corrupt-{stamp}")
        moved = False
        try:
            os.replace(self.path, quarantine_path)
            moved = True
        except Exception as exc:
            logger.error("Could not quarantine corrupt state file: %r", exc)

        self.load_error = (
            f"Seen-state file {self.path} was unreadable ({why}). "
            + (f"Moved to {quarantine_path.name}. " if moved else "Could not move it aside. ")
            + "Starting from an empty history — this report may repeat postings."
        )
        logger.error(self.load_error)

    def _write(self, seen: dict[str, dict], counts: dict[str, dict]) -> None:
        """Atomically persist state: temp file, fsync, ``os.replace``."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": STATE_VERSION,
            "updated_at": _utc_now_iso(),
            "seen": seen,
            "district_counts": counts,
        }
        # NamedTemporaryFile in the *same directory* so os.replace is a true
        # atomic rename (it is not atomic across filesystems).
        handle = tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(self.path.parent),
            prefix=f".{self.path.name}.",
            suffix=".tmp",
            delete=False,
        )
        tmp_name = handle.name
        try:
            with handle:
                json.dump(payload, handle, indent=2, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.path)
        except Exception:
            # Never leave a stray temp file behind on failure.
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    # -- keys ------------------------------------------------------------

    @staticmethod
    def _compose_key(district: str, identity: str) -> str:
        """Hash ``identity`` under ``district``, with a readable prefix.

        The district is part of the key both as a readable prefix (so the state
        file can be eyeballed) and inside the hash, so two districts posting
        the same ``job_id`` never collide.
        """
        digest = hashlib.sha256(f"{district}|{identity}".encode("utf-8")).hexdigest()[:16]
        slug = "".join(ch if ch.isalnum() else "-" for ch in district)[:24].strip("-")
        return f"{slug or 'unknown'}|{digest}"

    @staticmethod
    def job_key(job: Any) -> str:
        """Stable dedupe key for one posting: ``district`` + its locator.

        The locator is the strongest identifier the posting carries:

        1. the ATS's own ``job_id`` — survives URL churn
        2. the canonical URL — unique per posting on every platform in the
           registry, including AppliTrack, which builds
           ``default.aspx?AppliTrackJobId=<id>`` per posting and dedupes on
           that id before it ever reaches this module
        3. the title — only for a posting carrying neither an id nor a URL,
           where it is the only identifying text there is

        **The title is not part of the identity** when a real locator exists.
        An earlier version always mixed it in, on the premise that districts
        re-use one URL for several postings; that premise is false for every
        scraper in this repo. The cost of the old key was real and one-sided:
        an ATS appending a requisition number or a date to a title, or fixing
        a typo in it, re-badged a posting the user had already read. Such a
        change now surfaces through :meth:`retitles` instead.

        Volatile fields are deliberately excluded — ``posted_date``,
        ``first_seen``, ``last_seen``, ``notified``, ``location`` and
        ``description_snippet`` all change after a posting has been reported,
        and mixing any of them in would re-report everything on every run.
        """
        district = _normalize_for_key(_field(job, "district"))
        job_id = _normalize_for_key(_field(job, "job_id"))
        url = _canonical_url(_field(job, "url"))
        title = _normalize_for_key(_field(job, "title"))

        if job_id:
            locator = f"id:{job_id}"
        elif url:
            locator = f"url:{url}"
        elif title:
            # No id and no URL: the title is the only handle this posting has.
            locator = f"title:{title}"
        else:
            locator = "noloc"

        return SeenStore._compose_key(district, locator)

    @staticmethod
    def _legacy_job_key(job: Any) -> str:
        """The version-1 key for ``job`` — read-only migration shim.

        Version 1 mixed the title into the hash. Entries written by it are
        still on disk, and recomputing their key from what version 1 stored
        (district and title, but never the URL) is impossible. So both keys
        are computed for every incoming posting and both are consulted; the
        first ``commit`` that sees a posting again rewrites its entry under
        the version-2 key and drops the version-1 one.

        Deletable once every state file in use has been through one commit.
        """
        district = _normalize_for_key(_field(job, "district"))
        job_id = _normalize_for_key(_field(job, "job_id"))
        url = _canonical_url(_field(job, "url"))
        title = _normalize_for_key(_field(job, "title"))

        if job_id:
            locator = f"id:{job_id}"
        elif url:
            locator = f"url:{url}"
        else:
            locator = "noloc"

        return SeenStore._compose_key(district, f"{locator}|title:{title}")

    @staticmethod
    def _keys_for(job: Any) -> tuple[str, str]:
        """``(current_key, legacy_key)`` for one posting."""
        return SeenStore.job_key(job), SeenStore._legacy_job_key(job)

    def _lookup(self, job: Any) -> tuple[str, str | None]:
        """``(current_key, matched_key)``; ``matched_key`` is None if unknown.

        ``matched_key`` is the current key when the entry is already on the
        version-2 shape, the legacy key when only a version-1 entry exists.
        """
        key, legacy = self._keys_for(job)
        if key in self._seen:
            return key, key
        if legacy != key and legacy in self._seen:
            return key, legacy
        return key, None

    # -- public API ------------------------------------------------------

    def is_seen(self, job: Any) -> bool:
        """True if this posting has been reported in a previous run."""
        return self._lookup(job)[1] is not None

    def filter_new(self, jobs: list) -> list:
        """Return the subset of ``jobs`` never reported before.

        Also collapses duplicates *within* this batch — the same posting can
        legitimately appear twice from one district (a paginated listing that
        repeats a row) and it should only occupy one line in the report.

        Pure with respect to stored state: nothing is marked seen here. That
        is :meth:`commit`'s job, and the run only calls it after the report
        has actually been shown.
        """
        if not jobs:
            return []
        fresh: list = []
        batch_keys: set[str] = set()
        for job in jobs:
            try:
                key, matched = self._lookup(job)
            except Exception as exc:
                # A job we cannot key is reported rather than dropped; a
                # duplicate line is a far smaller failure than a lost posting.
                logger.warning("Could not key a job (%r) — reporting it as new.", exc)
                fresh.append(job)
                continue
            if matched is not None or key in batch_keys:
                continue
            batch_keys.add(key)
            fresh.append(job)
        return fresh

    def retitles(self, jobs: list) -> dict[str, Retitle]:
        """Postings already known under a different title, keyed by job key.

        A locator that matches a remembered entry whose stored title differs
        is a *retitled* posting, not a new one. Returning it lets the renderer
        badge it (RETITLED) and say what it used to be called, instead of the
        old behaviour of silently re-badging it NEW.

        Read-only, like :meth:`filter_new`. Titles are compared
        whitespace- and case-insensitively, so re-indentation or a change of
        capitalization is not reported as a retitle. Version-1 entries cannot
        participate: their key contains the old title, so a retitled posting
        found only under a legacy key reads as new exactly once, on the first
        run after the upgrade.
        """
        found: dict[str, Retitle] = {}
        for job in jobs or []:
            try:
                key, matched = self._lookup(job)
            except Exception:
                continue
            if matched is None or matched != key:
                # Unknown, or known only under a version-1 key (whose identity
                # already includes the title, so nothing changed).
                continue
            entry = self._seen.get(key)
            if not isinstance(entry, dict):
                continue
            previous = str(entry.get("title") or "")
            current = str(_field(job, "title") or "")
            if not previous or not current:
                continue
            if _normalize_for_key(previous) == _normalize_for_key(current):
                continue
            found[key] = Retitle(
                key=key,
                district=str(_field(job, "district") or entry.get("district") or ""),
                previous_title=previous,
                current_title=current,
            )
        return found

    def commit(
        self,
        jobs: list,
        *,
        seen_jobs: list | None = None,
        district_counts: dict | None = None,
    ) -> None:
        """Record the outcome of a run and persist it atomically, once.

        ``jobs``
            The postings just reported as new. Each gets an entry with
            ``first_seen`` and ``last_seen`` stamped now. This is the only
            argument that can *create* an entry, which is what keeps the
            "never mark something seen that he did not see" invariant: the
            caller derives it from :meth:`filter_new`, and the renderer always
            lifts new postings to the top of the report.
        ``seen_jobs``
            Every posting still on the boards this run (the full kept list).
            Entries already remembered get their ``last_seen`` bumped;
            anything *not* already remembered is ignored rather than created,
            because the standing list is truncated for display and a posting
            below the cut was not actually shown. Without this argument a
            posting that stays open for longer than the prune window ages out
            and comes back badged NEW — the bug this parameter exists to fix.
        ``district_counts``
            ``{district: n}`` for the districts that responded, recorded as
            the baseline :meth:`suspect_districts` compares the next run
            against.

        Re-reads the file first and merges, so an overlapping run's keys are
        preserved. ``first_seen`` on an existing entry is never moved: it
        answers "when did I first see this role", which is information the
        user wants, and it is no longer the prune clock.
        """
        new_jobs = list(jobs or [])
        still_seen = list(seen_jobs or [])
        counts_in = district_counts if isinstance(district_counts, dict) else None
        if not new_jobs and not still_seen and not counts_in:
            return

        # Merge onto whatever is on disk right now, not just onto the snapshot
        # we read at construction time.
        if self.path.exists():
            on_disk_seen, on_disk_counts = self._load()
        else:
            on_disk_seen, on_disk_counts = {}, {}
        merged = dict(on_disk_seen)
        for key, entry in self._seen.items():
            merged.setdefault(key, entry)
        counts = dict(on_disk_counts)
        for district, entry in self._counts.items():
            counts.setdefault(district, entry)

        now = _utc_now_iso()
        added = 0
        stamped = 0
        migrated = 0

        for job in new_jobs:
            try:
                key, legacy = self._keys_for(job)
            except Exception:
                continue
            entry = merged.get(key)
            if entry is None and legacy != key and legacy in merged:
                entry = merged.pop(legacy)
                migrated += 1
            if entry is None:
                merged[key] = {
                    "first_seen": now,
                    "last_seen": now,
                    # Stored so a human can read the state file and recognize
                    # what a key refers to — and, for the title, so a changed
                    # title is detectable (see retitles()).
                    "district": str(_field(job, "district"))[:_MAX_STORED_DISTRICT],
                    "title": str(_field(job, "title"))[:_MAX_STORED_TITLE],
                }
                added += 1
            else:
                merged[key] = _touched(entry, now, job)
                stamped += 1

        for job in still_seen:
            try:
                key, legacy = self._keys_for(job)
            except Exception:
                continue
            if key in merged:
                merged[key] = _touched(merged[key], now, job)
                stamped += 1
            elif legacy != key and legacy in merged:
                merged[key] = _touched(merged.pop(legacy), now, job)
                migrated += 1
                stamped += 1
            # Otherwise: not remembered. Deliberately NOT created here.

        if counts_in is not None:
            counts = _with_recorded_counts(counts, counts_in, now)

        self._write(merged, counts)
        self._seen = merged
        self._counts = counts
        logger.info(
            "Committed %d new job key(s) to %s (%d total, %d re-stamped, %d migrated "
            "from the version-1 key shape, %d district baseline(s)).",
            added, self.path, len(merged), stamped, migrated, len(counts),
        )

    def prune(self, older_than_days: int = DEFAULT_PRUNE_DAYS) -> int:
        """Drop entries not seen for more than ``older_than_days``.

        Returns the number of entries removed. Writes only when something
        actually changed.

        The clock is ``last_seen`` — the last run that still found the posting
        on a board — not ``first_seen``. Ageing by ``first_seen`` forgot
        postings that were still open, which brought them back badged NEW on
        the next run; that was the single worst failure this file could
        produce, because it trains the user to distrust the badge.

        An entry with no usable ``last_seen`` is stamped with "now" rather
        than removed. That covers version-1 entries (written before
        ``last_seen`` existed) and unparseable timestamps: dropping an entry
        we cannot date would re-report the posting, which is the one outcome
        worse than a slightly larger file.
        """
        try:
            days = int(older_than_days)
        except (TypeError, ValueError, OverflowError):
            days = DEFAULT_PRUNE_DAYS
        if days <= 0:
            logger.warning("prune() called with %r days — ignoring.", older_than_days)
            return 0
        # timedelta overflows past ~2.7M years, and datetime arithmetic
        # overflows well before that. A window that large means "never prune"
        # anyway, so clamp instead of raising on the caller.
        if days > _MAX_PRUNE_DAYS:
            logger.warning(
                "prune() window of %s days is absurd — clamping to %d (nothing will age out).",
                days,
                _MAX_PRUNE_DAYS,
            )
            days = _MAX_PRUNE_DAYS

        try:
            cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        except (OverflowError, OSError, ValueError):
            # Belt and braces: an unrepresentable cutoff means nothing is old
            # enough to remove, which is the safe direction.
            logger.warning("prune() cutoff for %d days is unrepresentable — nothing pruned.", days)
            return 0
        kept: dict[str, dict] = {}
        removed = 0
        repaired = 0
        now = _utc_now_iso()

        for key, entry in self._seen.items():
            fields = entry if isinstance(entry, dict) else {}
            stamp = _parse_state_timestamp(fields.get("last_seen"))
            if stamp is None:
                repaired += 1
                fixed = dict(fields)
                if not fixed.get("first_seen"):
                    fixed["first_seen"] = now
                fixed["last_seen"] = now
                kept[key] = fixed
                continue
            if stamp < cutoff:
                removed += 1
                continue
            kept[key] = entry

        if removed or repaired:
            self._write(kept, self._counts)
            self._seen = kept
            logger.info(
                "Pruned %d entr(ies) unseen for more than %d days%s.",
                removed,
                days,
                f", repaired {repaired} undated entr(ies)" if repaired else "",
            )
        return removed

    def count(self) -> int:
        """How many job keys are currently remembered."""
        return len(self._seen)

    # -- per-district count baseline -------------------------------------

    def previous_counts(self) -> dict[str, int]:
        """The per-district posting counts from the last committed run."""
        return {
            district: entry.get("count", 0)
            for district, entry in self._counts.items()
            if isinstance(entry, dict)
        }

    def previous_count(self, district: Any) -> int | None:
        """Last committed count for ``district``, or ``None`` if unknown.

        Matching ignores case and surrounding whitespace, which is all the
        district-name drift this layer can honestly fix; a genuine rename
        ("… School District" to "… SD") reads as a district with no baseline,
        and a district with no baseline is never flagged.
        """
        wanted = _normalize_for_key(district)
        if not wanted:
            return None
        for name, entry in self._counts.items():
            if _normalize_for_key(name) == wanted and isinstance(entry, dict):
                return _as_count(entry.get("count"))
        return None

    def suspect_districts(
        self,
        current_counts: dict,
        *,
        ratio: float = SUSPECT_DROP_RATIO,
        min_previous: int = 1,
    ) -> list[tuple[str, int, int]]:
        """Districts whose posting count collapsed since the last run.

        Returns ``(district, previous, current)`` triples, worst drop first.
        A district that returned 40 postings last run and 0 or 3 this run is
        the signature of a selector that quietly stopped matching — which from
        every other signal in the pipeline is indistinguishable from a quiet
        board, because the scrape "succeeded".

        ``current_counts`` should carry one entry per district that actually
        responded. A district that raised is already named in
        ``districts_failed`` and needs no second report; including it here
        anyway is harmless, just redundant.

        Scope, stated so it is not mistaken for more than it is: this compares
        one run against one run. A district stuck at zero flags on the run it
        drops and is then named by ``districts_zero`` every run after. A
        district that settles at a permanently lower-but-nonzero level flags
        once, when it drops.
        """
        if not isinstance(current_counts, dict) or not current_counts:
            return []
        try:
            threshold_ratio = float(ratio)
        except (TypeError, ValueError):
            threshold_ratio = SUSPECT_DROP_RATIO
        if not 0.0 < threshold_ratio <= 1.0:
            threshold_ratio = SUSPECT_DROP_RATIO
        floor = _as_count(min_previous)
        if floor is None or floor < 1:
            floor = 1

        suspects: list[tuple[str, int, int]] = []
        for district, raw_current in current_counts.items():
            if not isinstance(district, str) or not district.strip():
                continue
            current = _as_count(raw_current)
            if current is None:
                continue
            previous = self.previous_count(district)
            if previous is None or previous < floor:
                continue
            if current < previous * threshold_ratio:
                suspects.append((district, previous, current))

        suspects.sort(key=lambda row: (-(row[1] - row[2]), row[0]))
        return suspects


def _touched(entry: Any, now: str, job: Any) -> dict:
    """``entry`` with ``last_seen`` bumped and its stored labels refreshed.

    Refreshing the stored title is what makes a RETITLED posting report once
    and then settle: the next run compares against the title the user was
    last shown.
    """
    fields = dict(entry) if isinstance(entry, dict) else {}
    if not fields.get("first_seen"):
        # An entry with no usable first_seen (a version-1 placeholder, or a
        # malformed one kept rather than dropped) gets dated from here.
        fields["first_seen"] = now
    fields["last_seen"] = now
    district = str(_field(job, "district"))[:_MAX_STORED_DISTRICT]
    title = str(_field(job, "title"))[:_MAX_STORED_TITLE]
    if district:
        fields["district"] = district
    if title:
        fields["title"] = title
    return fields


def _with_recorded_counts(counts: dict[str, dict], incoming: dict, now: str) -> dict[str, dict]:
    """``counts`` with ``incoming`` recorded as the new baseline."""
    merged = dict(counts)
    for district, raw in incoming.items():
        if not isinstance(district, str) or not district.strip():
            continue
        count = _as_count(raw)
        if count is None:
            logger.warning(
                "Ignoring non-numeric posting count %r for district %r.", raw, district
            )
            continue
        # Drop any differently-spelled variant of the same name so the
        # baseline cannot end up with two entries for one district.
        wanted = _normalize_for_key(district)
        for existing in [k for k in merged if _normalize_for_key(k) == wanted]:
            merged.pop(existing, None)
        merged[district] = {"count": count, "at": now}
    return merged


def _parse_state_timestamp(raw: Any) -> datetime | None:
    """Parse a stored UTC ISO-8601 timestamp, or ``None`` if unusable.

    This is deliberately *not* ``utils.dates`` — that module is the canonical
    parser for a posting's ``posted_date`` (a calendar date from a scraper).
    These are second-resolution UTC timestamps this module wrote itself, and
    rounding them to a date would make pruning off-by-a-day.
    """
    if not raw:
        return None
    try:
        text = str(raw).strip().replace("Z", "+00:00")
        parsed = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def job_keys(jobs: Iterable) -> list[str]:
    """Convenience: keys for a batch, used in debug logging."""
    return [SeenStore.job_key(job) for job in jobs]
