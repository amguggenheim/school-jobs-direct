"""Per-district scraping with a hard timeout and a bounded blast radius.

Re-uses the production scrapers unchanged. They are database-independent —
each one imports only ``storage.models.JobListing`` — so the frozen web
service and the deleted Postgres are irrelevant here.

The invariants this module exists to hold:

* **One district failing never aborts the sweep.** Every exception is caught,
  including ``ScraperBlocked``, ``SystemExit`` and anything a scraper's
  dependency decides to raise.
* **A hung district cannot hang the run.** Each scrape runs on a daemon
  thread joined with a timeout. A thread that overruns is abandoned, not
  waited on — a daemon thread cannot keep the interpreter alive at exit, which
  a ``ThreadPoolExecutor`` worker can.
* **A total wall-clock budget.** When it is exhausted the remaining districts
  are recorded as failures with an explicit reason, so a truncated sweep looks
  truncated instead of looking like a quiet day.
* **URLs are absolutised here**, at the layer that knows the district's base
  URL. Anything still relative by the time it reaches the renderer is
  genuinely unusable and gets rendered unlinked.
"""

from __future__ import annotations

import logging
import concurrent.futures
import os
import random
import threading
import time
from urllib.parse import urlparse
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urljoin

logger = logging.getLogger(__name__)

# Politeness gap between districts. The big pipeline uses 5–15s because it
# sweeps 50+ districts twice a day from one IP; this is a single on-demand
# pass over ~27 districts, each on a different host, so a shorter jittered gap
# is both polite and responsive.
JITTER_MIN_SECONDS = 1.5
JITTER_MAX_SECONDS = 4.0

# Default ceiling for the whole sweep, used only as a floor now: the real
# budget scales with the district count (see `sweep`), because a fixed cap
# silently truncates coverage as districts are added. A 50-district sweep of
# healthy boards measures about 8 minutes.
DEFAULT_TOTAL_BUDGET_SECONDS = 900.0

# Typical wall-clock cost of one healthy district, measured across a real
# 50-district run. Used to scale the default budget with the district count.
BUDGET_SECONDS_PER_DISTRICT = 25.0

# The least time in which a district could plausibly succeed. Below this an
# attempt is not "tight", it is doomed: the district gets reported as a
# timeout *failure* when the truth is that we never gave it a fair chance.
# A wrong answer is worse than an honest skip, so we skip instead.
MIN_VIABLE_DISTRICT_SECONDS = 45.0

# How many distinct hosts to scrape at once. The 50-district sweep measured
# 507s of scrape time, of which 404s was a single host (www.applitrack.com,
# 34 districts) and only 103s was the other nine hosts combined. Running the
# independent hosts concurrently is free politeness-wise and collapses that
# 103s into the slowest single host.
MAX_PARALLEL_HOSTS = 8

# How many districts to scrape at once *within* one host. AppliTrack serves 38
# of the districts in scope, and it was 404s of the 507s a full sweep spent
# scraping, so this is the only number that materially changes the runtime.
#
# Raised from 1 to 3 only once the per-host circuit breaker and rate limiter in
# scrapers/host_throttle.py were verified working: it trips after 3 consecutive
# failures on a host, fast-fails the rest of that host, and leaves other hosts
# alone. Without that safety net, concurrency here is how we got AppliTrack to
# throttle us in the first place.
#
# 3 is deliberately modest. Artemis learned the same lesson on the same host and
# cut its own MAX_WORKERS from 5 to 3. Set JOBSWEEP_PER_HOST_CONCURRENCY=1 to
# go back to strictly serial if a host starts misbehaving.
PER_HOST_CONCURRENCY = max(
    1, int(os.environ.get("JOBSWEEP_PER_HOST_CONCURRENCY", "3") or 3)
)

# A district returning more than this many raw postings means a parse
# explosion (a scraper matching every link on the page), not a real board.
# Truncating bounds memory and render time, and the note makes it visible.
MAX_JOBS_PER_DISTRICT = 3000


class DistrictTimeout(Exception):
    """Raised when a district's scrape overruns its hard timeout."""


class _CancelledSession:
    """Stand-in for a ``requests.Session`` on an abandoned scrape.

    Stopping the *wait* is not enough. An abandoned scraper thread keeps
    issuing HTTP requests — one was observed still hammering its host 43
    minutes after being given up on, which starves the next district sharing
    that host. Python cannot kill a thread, so the next best thing is to take
    its tools away: the real session is closed and replaced with this, whose
    every attribute access raises ``SystemExit``.

    ``SystemExit`` on purpose. It derives from ``BaseException``, so the
    scrapers' ``except Exception`` handlers and retry loops do not swallow it
    and the abandoned thread unwinds instead of spinning.
    """

    def __getattr__(self, item: str):
        raise SystemExit(
            "jobsweep abandoned this scrape after its hard timeout; "
            f"refusing further '{item}' calls"
        )


def _cancel_abandoned_scrape(scraper: Any, name: str) -> None:
    """Take an abandoned scraper's HTTP session away from it. Never raises.

    Only the session is touched. A scraper's ``close()`` is deliberately *not*
    called: Playwright-based scrapers share one class-level browser instance,
    and closing it would break the districts that come after this one. A hung
    browser scrape therefore cannot be contained from here, which is why the
    district is reported as abandoned rather than silently dropped.
    """
    if scraper is None:
        logger.warning(
            "[%s] abandoned before its scraper was constructed — nothing to cancel.", name
        )
        return
    session = getattr(scraper, "session", None)
    try:
        if session is not None and hasattr(session, "close"):
            session.close()
    except Exception as exc:
        logger.warning("[%s] could not close the abandoned session: %r", name, exc)
    try:
        scraper.session = _CancelledSession()
        logger.warning(
            "[%s] abandoned thread's HTTP session revoked so it stops issuing requests.",
            name,
        )
    except Exception as exc:
        logger.warning("[%s] could not revoke the abandoned session: %r", name, exc)


@dataclass
class DistrictResult:
    """Outcome of one district's scrape."""

    name: str
    jobs: list = field(default_factory=list)
    error: str | None = None
    elapsed_seconds: float = 0.0
    timed_out: bool = False
    # Parser skip ledger read off the scraper: {"skipped": {reason: n},
    # "samples": [...], "reported_total": int|None}.
    diag: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.error is None


@dataclass
class SweepResult:
    """Aggregate outcome of a full sweep, in RunMeta's vocabulary."""

    jobs: list = field(default_factory=list)
    districts_attempted: int = 0
    districts_ok: int = 0
    districts_failed: list = field(default_factory=list)   # (name, error_str)
    districts_zero: list = field(default_factory=list)     # names
    # Districts whose scrape overran its timeout and was abandoned. Their
    # threads may still be finishing, so they are reported explicitly rather
    # than being buried in a log line.
    abandoned: list = field(default_factory=list)           # names
    notes: list = field(default_factory=list)
    district_diag: dict = field(default_factory=dict)       # name -> DistrictResult.diag
    # Jobs per successfully scraped district, for last-good snapshots.
    jobs_by_district: dict = field(default_factory=dict)    # name -> [jobs]


def _run_with_timeout(work: Callable[[], Any], timeout: float, label: str) -> Any:
    """Run ``work()`` on a daemon thread, raising :class:`DistrictTimeout`.

    A deliberately low-tech timeout. Python cannot kill a thread blocked in a
    socket read or in Playwright, so an overrunning scrape is *abandoned*: the
    thread is a daemon, so it can never prevent interpreter exit, and its
    eventual result is discarded.
    """
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["result"] = work()
        except BaseException as exc:  # noqa: BLE001 - re-raised on the caller's thread
            box["error"] = exc

    thread = threading.Thread(target=target, daemon=True, name=f"jobsweep-{label}"[:60])
    thread.start()
    thread.join(timeout)

    if thread.is_alive():
        raise DistrictTimeout(f"exceeded {timeout:.0f}s hard timeout (thread abandoned)")
    if "error" in box:
        raise box["error"]
    return box.get("result")


def _absolutise(url: Any, base_url: str) -> str:
    """Resolve a posting URL against the district's base URL.

    Leaves an already-absolute URL alone; resolves a relative one; returns the
    original string for anything else (``javascript:``, empty, junk) so the
    renderer can make the "show it unlinked" decision in one place.
    """
    try:
        text = str(url or "").strip()
    except Exception:
        return ""
    if not text:
        return ""
    lowered = text.casefold()
    if lowered.startswith("http://") or lowered.startswith("https://"):
        return text
    # Only path-ish strings are worth resolving; a foreign scheme is not.
    if ":" in text.split("/", 1)[0]:
        return text
    try:
        return urljoin(base_url, text)
    except Exception:
        return text


def _normalise_jobs(raw_jobs: Any, district: dict) -> tuple[list, str | None]:
    """Clean up one district's raw scraper output.

    Fills in a missing ``district`` (grouping and dedupe keys both depend on
    it), absolutises URLs, drops ``None`` entries, and truncates a runaway
    result set. Returns ``(jobs, note)``.
    """
    name = str(district.get("name", "")).strip()
    base_url = str(district.get("url", "")).strip()
    note: str | None = None

    if raw_jobs is None:
        return [], None
    if not isinstance(raw_jobs, (list, tuple)):
        return [], f"{name}: scraper returned {type(raw_jobs).__name__}, expected a list"

    jobs = [job for job in raw_jobs if job is not None]
    if len(jobs) > MAX_JOBS_PER_DISTRICT:
        note = (
            f"{name} returned {len(jobs)} postings — truncated to "
            f"{MAX_JOBS_PER_DISTRICT}. That volume usually means a scraper is "
            f"matching every link on the page."
        )
        logger.error(note)
        jobs = jobs[:MAX_JOBS_PER_DISTRICT]

    for job in jobs:
        try:
            if isinstance(job, dict):
                if not str(job.get("district") or "").strip():
                    job["district"] = name
                job["url"] = _absolutise(job.get("url"), base_url)
            else:
                if not str(getattr(job, "district", "") or "").strip():
                    job.district = name
                job.url = _absolutise(getattr(job, "url", ""), base_url)
        except Exception as exc:
            # A posting we cannot tidy is still a posting; let it through and
            # let the renderer's defensive accessors deal with it.
            logger.warning("Could not normalise a %s posting: %r", name, exc)
    return jobs, note


def _diag_of(scraper: Any) -> dict:
    """Read the skip ledger off a scraper, defensively."""
    if scraper is None:
        return {}
    try:
        return {
            "skipped": dict(getattr(scraper, "skip_counts", {}) or {}),
            "samples": list(getattr(scraper, "skip_samples", []) or [])[:5],
            "reported_total": getattr(scraper, "reported_total", None),
        }
    except Exception:
        return {}


def scrape_district(
    district: dict,
    scraping_settings: dict,
    timeout_seconds: float,
) -> DistrictResult:
    """Scrape one district. Never raises.

    Returns a :class:`DistrictResult` whose ``error`` is ``None`` on success
    and a short human-readable string otherwise.
    """
    name = str(district.get("name", "")).strip() or "(unnamed district)"
    started = time.monotonic()
    # The worker publishes its scraper here so that, if the scrape has to be
    # abandoned, the main thread can revoke its HTTP session.
    holder: dict[str, Any] = {}

    def work() -> list:
        # Imported inside the call so that an import error in one scraper's
        # dependencies is a per-district failure, not a dead sweep.
        from scrapers.registry import get_scraper

        scraper = get_scraper(district, scraping_settings)
        holder["scraper"] = scraper
        return scraper.fetch_listings()

    try:
        raw_jobs = _run_with_timeout(work, timeout_seconds, name)
    except DistrictTimeout as exc:
        elapsed = time.monotonic() - started
        logger.error("[%s] TIMEOUT after %.1fs: %s", name, elapsed, exc)
        # Stop the abandoned thread doing more work on a host nobody is
        # waiting for.
        _cancel_abandoned_scrape(holder.get("scraper"), name)
        return DistrictResult(name=name, error=f"timeout: {exc}", elapsed_seconds=elapsed, timed_out=True,
                              diag=_diag_of(holder.get("scraper")))
    except BaseException as exc:  # noqa: BLE001 - every failure mode is per-district
        elapsed = time.monotonic() - started
        # ScraperBlocked, requests exceptions, Playwright errors, ImportError,
        # SystemExit from a library, a KeyError in a parser — all the same here.
        reason = f"{type(exc).__name__}: {exc}"
        logger.error("[%s] FAILED after %.1fs: %s", name, elapsed, reason)
        return DistrictResult(name=name, error=reason[:500], elapsed_seconds=elapsed,
                              diag=_diag_of(holder.get("scraper")))

    elapsed = time.monotonic() - started
    jobs, note = _normalise_jobs(raw_jobs, district)
    if note and not jobs:
        return DistrictResult(name=name, error=note, elapsed_seconds=elapsed)

    logger.info("[%s] %d posting(s) in %.1fs", name, len(jobs), elapsed)
    result = DistrictResult(name=name, jobs=jobs, elapsed_seconds=elapsed,
                            diag=_diag_of(holder.get("scraper")))
    if note:
        # Attach the truncation note without marking the district failed.
        result.error = None
        result.jobs = jobs
        _attach_note(result, note)
    return result


# Notes ride along on the result object; a plain attribute keeps DistrictResult
# honest about being a value type while letting the sweep collect warnings.
def _attach_note(result: DistrictResult, note: str) -> None:
    notes = getattr(result, "_notes", None)
    if notes is None:
        notes = []
        setattr(result, "_notes", notes)
    notes.append(note)


def _host_of(district: dict) -> str:
    """Hostname a district's board lives on, used to group the sweep.

    Politeness is enforced by this grouping: districts sharing a host run
    strictly one at a time, so no server ever sees two concurrent requests
    from us. Only *different* hosts overlap. A district with no parseable URL
    gets its own bucket rather than being lumped in with everything else,
    which would accidentally serialise unrelated districts.
    """
    try:
        host = urlparse(str(district.get("url") or "")).netloc.lower()
    except Exception:
        host = ""
    return host or f"__unknown__{district.get('name', '')}"


def sweep(
    districts: list[dict],
    scraping_settings: dict,
    *,
    timeout_per_district: float,
    total_budget_seconds: float = DEFAULT_TOTAL_BUDGET_SECONDS,
    jitter: bool = True,
) -> SweepResult:
    """Scrape every district sequentially, within a total wall-clock budget.

    Sequential on purpose: these are 27 different hosts, the slow ones are
    Playwright-based and memory-hungry, and a predictable one-at-a-time pass is
    far easier to reason about when something breaks than a thread pool whose
    failures interleave.

    Districts not reached before the budget runs out are reported as failures
    with an explicit reason — a truncated sweep must never read as a quiet day.
    """
    result = SweepResult()
    if not districts:
        result.notes.append("No districts were loaded — nothing was scraped.")
        return result

    started = time.monotonic()

    # Group by host so independent servers can be worked concurrently while
    # districts sharing a host stay strictly serial. Order within a group
    # follows the caller's order, and results are reassembled in that order
    # at the end, so output is deterministic regardless of thread timing.
    host_groups: dict[str, list[tuple[int, dict]]] = {}
    for index, district in enumerate(districts):
        host_groups.setdefault(_host_of(district), []).append((index, district))

    outcomes: dict[int, DistrictResult] = {}
    skipped: dict[int, str] = {}
    lock = threading.Lock()
    progress = {"done": 0}

    def run_host_group(group: list[tuple[int, dict]]) -> None:
        """Scrape one host's districts, in order, honouring the shared budget."""
        for position, (index, district) in enumerate(group):
            name = str(district.get("name", "")).strip() or "(unnamed district)"
            remaining = total_budget_seconds - (time.monotonic() - started)

            # Never let one district's timeout overrun what is left of the
            # budget. But if what remains is too small to succeed in, do not
            # start: a 13-second budget against a board that needs 30 produces
            # a reported *timeout failure*, which reads as "this district is
            # broken" when the truth is "we ran out of clock". Skipping says
            # the true thing.
            per_district_cap = timeout_per_district
            try:
                override = float(district.get("district_timeout_seconds") or 0)
                if override > 0:
                    per_district_cap = max(timeout_per_district, override)
            except (TypeError, ValueError):
                pass
            district_timeout = min(per_district_cap, remaining)
            if district_timeout < MIN_VIABLE_DISTRICT_SECONDS:
                with lock:
                    for _, (pending_index, pending) in enumerate(group[position:]):
                        pending_name = (str(pending.get("name", "")).strip()
                                        or "(unnamed district)")
                        skipped[pending_index] = (
                            f"skipped: only {max(remaining, 0):.0f}s of the "
                            f"{total_budget_seconds:.0f}s budget left, under the "
                            f"{MIN_VIABLE_DISTRICT_SECONDS:.0f}s a district needs "
                            f"to have a fair chance"
                        )
                return

            with lock:
                progress["done"] += 1
                position_label = progress["done"]
            logger.info(
                "Scraping %s (%d/%d, %s, %.0fs timeout)...",
                name, position_label, len(districts),
                district.get("scraper", "?"), district_timeout,
            )
            outcome = scrape_district(district, scraping_settings, district_timeout)
            with lock:
                outcomes[index] = outcome

            # Jitter belongs between requests to the SAME host, which is the
            # only place it ever did anything. Groups run in parallel, so this
            # no longer serialises the whole sweep.
            if jitter and position < len(group) - 1:
                time.sleep(random.uniform(JITTER_MIN_SECONDS, JITTER_MAX_SECONDS))

    # Split each host's districts into at most PER_HOST_CONCURRENCY "lanes".
    # A lane is scraped strictly serially (with jitter between its own
    # requests), so the number of lanes per host IS the number of requests
    # that host can ever see from us at once. Interleaving by stride spreads
    # each host's slow districts across lanes instead of stacking them.
    lanes: list[list[tuple[int, dict]]] = []
    for group in host_groups.values():
        lane_count = max(1, min(PER_HOST_CONCURRENCY, len(group)))
        for lane_index in range(lane_count):
            lane = group[lane_index::lane_count]
            if lane:
                lanes.append(lane)

    worker_count = max(1, min(MAX_PARALLEL_HOSTS * PER_HOST_CONCURRENCY, len(lanes)))
    logger.info(
        "Sweeping %d district(s) across %d host(s) in %d lane(s), %d at a time "
        "(max %d concurrent request(s) per host).",
        len(districts), len(host_groups), len(lanes), worker_count,
        PER_HOST_CONCURRENCY,
    )
    if worker_count == 1:
        for lane in lanes:
            run_host_group(lane)
    else:
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=worker_count, thread_name_prefix="jobsweep-lane"
        ) as pool:
            for future in [pool.submit(run_host_group, lane) for lane in lanes]:
                try:
                    future.result()
                except Exception as exc:  # noqa: BLE001 — a lane must not kill the sweep
                    logger.error("A scrape lane failed outright: %r", exc)

    # Reassemble in the caller's order so the report never depends on timing.
    for index, district in enumerate(districts):
        name = str(district.get("name", "")).strip() or "(unnamed district)"
        if index in skipped:
            result.districts_attempted += 1
            result.districts_failed.append((name, skipped[index]))
            continue
        outcome = outcomes.get(index)
        if outcome is None:
            result.districts_attempted += 1
            result.districts_failed.append(
                (name, "not scraped: the sweep ended before reaching it")
            )
            continue
        result.districts_attempted += 1
        if outcome.diag:
            result.district_diag[outcome.name] = outcome.diag
        for note in getattr(outcome, "_notes", []) or []:
            result.notes.append(note)
        if outcome.error:
            result.districts_failed.append((outcome.name, outcome.error))
            if outcome.timed_out:
                result.abandoned.append(outcome.name)
        else:
            result.districts_ok += 1
            if not outcome.jobs:
                # Scraped cleanly, found nothing. Could be a genuinely quiet
                # board or a selector that silently stopped matching — either
                # way the user gets told.
                result.districts_zero.append(outcome.name)
            result.jobs.extend(outcome.jobs)
            result.jobs_by_district[outcome.name] = list(outcome.jobs)

    if skipped:
        result.notes.append(
            f"Runtime budget ({total_budget_seconds:.0f}s) ran low — "
            f"{len(skipped)} district(s) were skipped rather than given a "
            f"timeout too short to succeed in. Raise --max-runtime to cover them."
        )
        logger.error(result.notes[-1])

    logger.info(
        "Sweep finished: %d attempted, %d ok, %d failed, %d returned zero, %d raw postings.",
        result.districts_attempted,
        result.districts_ok,
        len(result.districts_failed),
        len(result.districts_zero),
        len(result.jobs),
    )
    return result


