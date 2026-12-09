"""Salary researcher: resolve a new posting's salary from its own public detail page.

The gap it closes: inline enrichment (``jobsweep.salary_lookup``) can only
resolve what the scrapers already captured, and the scrapers do not capture
pay grades — the Dec 7, 2026 run carried 0 of 96 records with a grade, so
coverage came only from hand-written cache entries. Aaron should not have
to ask for salary research by hand. This module runs automatically, for
every NEW posting that is still blank after enrichment, and reads the
posting's own public detail page for the figure enrichment could not
reach.

RESOLUTION ORDER PER POSTING (public sources only, never guess, never
borrow another district's schedule, range, or average)
------------------------------------------------------------------------
Steps (a)–(c) already ran in enrichment (the single resolver chain,
``salary_lookup.resolve_chain``); the researcher re-checks (c) cheaply
because the known-grade map grows during the run, and the rest because
it runs after enrichment, on a posting enrichment left blank:

a. dollars the posting itself stated (enrichment, listing text).
b. a grade in the listing text -> the district's schedule cache
   (enrichment).
c. a grade already learned for this (district, title) in
   ``data/known_pay_grades.json`` -> the schedule cache. No fetch needed.
d. NEW — fetch the posting's own public detail page (its ``url``) with
   the repo's own HTTP helper (``BaseScraper._get``: retries, timeouts,
   host throttle, wall-clock budget) and extract salary/grade text from
   it, then resolve via (a)/(b): dollars the detail page states win;
   otherwise a grade on the page resolves against the district's
   schedule. A grade found here that resolves is LEARNED (see below).
e. Illinois public data for the posting's own district (role range, then
   ISBE district average) — the same lookup enrichment uses.
f. Still blank: the posting keeps a blank salary and a specific reason
   (``login-gated``, ``detail fetch failed``, ``no salary or grade on
   detail page``, ``grade X found but no schedule cached``, ...). A blank
   with a reason is the honest outcome; a guessed figure is never written.

PUBLIC ONLY, EVER (README invariant 9)
----------------------------------------
The detail fetch is a plain anonymous GET of the posting's own public
URL. It never follows a login link, never sends credentials, never
submits a form, and never touches anything behind a login: a page that
answers 401/403, redirects to a login URL, or shows a login form
instead of the posting is recorded as ``login-gated`` and left blank.
The fetcher sends no Authorization header and no cookies from any
store — a fresh session per research run, User-Agent only.

LEARNING
--------
When step (d) finds a pay grade for a (district, title) and that grade
resolves against the schedule cache, the grade is written to
``data/known_pay_grades.json`` (same entry shape as the hand-written
entries: district, grade, source, title) so the next run resolves it
via step (c) without a fetch. Only grades that resolve are learned: an
entry that can never resolve is noise in a curated file, and the
researcher will simply re-discover the grade next run. Schedules
themselves (``data/salary_schedules.json``) are hand-verified curated
data and are NEVER written by this module — only a person edits them.

BOUNDS (a run must never blow up because of this)
-------------------------------------------------
* New postings only: the caller passes the run's new jobs, and the
  researcher additionally skips any posting carried forward from a
  snapshot (``stale_since`` set) — carried-forward postings are never
  re-researched.
* Still blank only: a posting that already has dollars is skipped.
* One detail fetch per posting, and the scraper's wall-clock budget
  bounds the whole research phase: once it is spent the researcher
  stops and the rest stay unresearched (reported as such), rather than
  each failing one by one.
* Non-fatal: any fetch/parse/write failure leaves the posting blank
  with a reason and never raises out of the run-level entry point.
* Dry-run: research still runs (it is read-only), but learning does not
  write the file.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from .export import write_json_atomic
from .job_fields import _field_of, _set_field
from .pay_grades import find_pay_grades, grade_signal
from .salary_caches import (
    KNOWN_GRADES,
    PublicSalaryCache,
    SalaryCache,
    load_known_grades,
    normalize_posting_url,
    resolve,
    resolve_public,
)
from .salary_lookup import apply_resolution, has_dollars, resolve_chain
from utils.salary import find_salary_statements

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parent.parent

# Blank reasons. Each is specific enough to act on: "login-gated" means
# the board will not show the page anonymously; "no salary or grade on
# detail page" means the page loaded and said nothing about pay.
REASON_LOGIN_GATED = "login-gated"
REASON_FETCH_FAILED = "detail fetch failed"
REASON_RATE_LIMITED = "detail fetch rate-limited"
REASON_NO_URL = "no detail page URL"
REASON_NO_SALARY_TEXT = "no salary or grade on detail page"
REASON_NO_PUBLIC_RANGE = "no public range found"
REASON_AMBIGUOUS_SALARY = "ambiguous: multiple salary statements"
REASON_AMBIGUOUS_GRADES = "ambiguous: multiple pay grades"
REASON_TITLE_NOT_FOUND = "posting title not in detail page heading"
REASON_BUDGET_SPENT = "salary research stopped early (time budget spent)"

#: Blank reasons that are temporary: the next run retries the posting
#: instead of leaving it blank forever. A login gate, a page with no pay
#: text, an ambiguous page, or a missing URL are not transient — retrying
#: them would fetch the same answer every week.
TRANSIENT_BLANK_REASONS = frozenset({
    REASON_FETCH_FAILED, REASON_RATE_LIMITED, REASON_BUDGET_SPENT,
})

#: Via labels for the run summary (keys are the ``via`` values below).
VIA_LABELS = {
    "stated": "posting-stated",
    "grade": "detail-page grade",
    "known-grade": "known grade",
    "public": "public data",
}

# Phrases that mean the page is a gate, not the posting. A bare "Sign In"
# link in a page header is NOT one of these — the title check in
# ``_is_login_page`` keeps a real job page from being misread as a gate.
_LOGIN_ONLY_PHRASES = (
    "sign in to view",
    "log in to view",
    "login to view",
    "sign in to see",
    "must sign in",
    "must log in",
    "please log in to",
    "please sign in to",
)

_LOGIN_URL_WORDS = ("login", "signin", "sign-in")


class DetailFetchBlocked(Exception):
    """The board refused an anonymous fetch (HTTP 401/403): the page is gated."""


class DetailFetchRateLimited(Exception):
    """The board rate-limited the fetch (HTTP 429)."""


class DetailFetchFailed(Exception):
    """The fetch failed after the helper's retries (timeout, DNS, 5xx, ...)."""


class ResearchBudgetSpent(Exception):
    """The scraper's wall-clock budget for the research phase ran out."""


def _is_blank(job: Any) -> bool:
    """True when the posting has no dollars yet.

    The negation of :func:`salary_lookup.has_dollars` — one definition
    for the whole pipeline, so a posting can never be "blank" here and
    "has dollars" in enrichment. A posting whose raw text only says
    "Commensurate with experience" (no figure) is blank; one whose raw
    text carries a dollar figure is not, even if the figure never parsed.
    """
    return not has_dollars(job)


def _parse_detail_page(html: str) -> tuple[str, bool, str]:
    """Text of a detail page, whether it has a password field, and its heading.

    Scripts/styles are dropped before the text is read, so a login form
    hidden in page furniture is still found by the field check while its
    script text never pollutes the salary extraction. The heading is the
    page's ``<title>`` plus its ``<h1>`` text: what the page says it is
    about, as opposed to everything it mentions. One parse serves the
    login check, the title gate and the extraction below.
    """
    soup = BeautifulSoup(html or "", "lxml")
    for dead in soup(["script", "style", "noscript"]):
        dead.decompose()
    heading = " ".join(
        tag.get_text(" ", strip=True) for tag in soup.find_all(["title", "h1"])
    )
    return (
        soup.get_text(" ", strip=True),
        soup.find("input", {"type": "password"}) is not None,
        heading,
    )


def _is_login_page(final_url: str, text: str, has_password_field: bool,
                   title: str) -> bool:
    """True when the fetched page is a login gate, not the posting.

    A redirect to a login URL is definitive. Otherwise the posting's own
    title on the page proves it is the job page — a header "Sign In" link
    does not make it a gate. With no title on the page, a login-only
    phrase or a password field means the board wants credentials first,
    and the researcher stops there.
    """
    path = urlparse(final_url or "").path.lower()
    if any(word in path for word in _LOGIN_URL_WORDS):
        return True
    lowered = text.lower()
    if title and title.lower() in lowered:
        return False
    if any(phrase in lowered for phrase in _LOGIN_ONLY_PHRASES):
        return True
    return has_password_field


def _detail_source(job: Any, snippet: str) -> str:
    """Provenance for a figure read off the posting's own detail page."""
    url = str(_field_of(job, "url") or "")
    today = date.today().isoformat()
    return (
        f"Job detail page ({url}), found by salary researcher {today}: "
        f"'{snippet}'"
    )


def _apply_stated(job: Any, parsed, source: str) -> None:
    """Attach dollars the posting itself stated on its detail page.

    Mirrors ``utils.salary.apply_to_listing`` for a blank posting: the
    verbatim text becomes ``salary_raw`` (so the display shows the
    posting's own words, with no basis marker), and the parsed figures
    become min/max/period. The guards in ``apply_to_listing`` are vacuous
    here — the posting is blank — so the fields are set directly.
    """
    if parsed.raw:
        _set_field(job, "salary_raw", parsed.raw)
    if parsed.minimum is not None:
        _set_field(job, "salary_min", parsed.minimum)
    if parsed.maximum is not None:
        _set_field(job, "salary_max", parsed.maximum)
    if parsed.period:
        _set_field(job, "salary_period", parsed.period)
    _set_field(job, "salary_source", source)
    _set_field(job, "salary_basis", "")


def _title_on_page(title: str, heading: str) -> bool:
    """True when the posting's title appears in the page's heading.

    The heading (``<title>`` + ``<h1>``), not the whole text: a list page
    mentions every posting's title somewhere, so "the title is on the
    page" proved nothing — a list headed "Job Listings" with a
    paraprofessional's lone "$18.50 - $22.00 per hour" and this
    Assistant Principal's title further down attached the para's pay to
    the AP. A real detail page names its posting in its heading.
    Whitespace-collapsed and case-insensitive. An empty title never
    matches. A detail page that keeps its title outside ``<title>`` and
    ``<h1>`` stays blank: a missed figure, never a borrowed one.
    """
    if not title or not title.strip():
        return False
    squashed_title = " ".join(title.split()).casefold()
    squashed_heading = " ".join(heading.split()).casefold()
    return squashed_title in squashed_heading


def _resolve_detail_text(job: Any, text: str, heading: str,
                         schedule_cache: SalaryCache,
                         public_cache: PublicSalaryCache
                         ) -> tuple[str | None, str | None, str | None]:
    """Resolve one posting from its detail-page text.

    Returns ``(via, grade_found, blank_reason)``: ``via`` is ``"stated"``
    (dollars the page states), ``"grade"`` (a grade on the page, resolved
    against the district's schedule), ``"public"`` (the district's own
    public data), or ``None`` when nothing resolved. ``grade_found`` is
    the grade label on the page, if any — the caller decides whether it
    is learnable (it is, when it resolves against the schedule cache).
    ``blank_reason`` names why the page yielded nothing, when the reason
    is more specific than "no salary or grade".

    Exactly-one rule (Dec 8, 2026): a detail page is trusted only when
    it carries exactly one salary figure and the posting's title. A list
    page or a "similar jobs" sidebar carries several postings' figures —
    taking the first one attached a paraprofessional's $18.50/hr to an
    Assistant Principal posting. Several different figures mean the page
    is not clearly this one posting: blank, reason "ambiguous: multiple
    salary statements", learn nothing. The same rule applies to grades.
    And a figure or grade on a page whose heading (``<title>`` / ``<h1>``)
    does not name this posting's title is not this posting's figure:
    blank, learn nothing. That second check is what stops a list page
    carrying exactly one figure — another posting's — from passing. When in
    doubt the page leaves a blank, never a wrong figure.
    """
    district = str(_field_of(job, "district") or "")
    title = str(_field_of(job, "title") or "")
    statements = find_salary_statements(text)
    grades = find_pay_grades(text, district)
    if len(statements) > 1:
        return None, None, REASON_AMBIGUOUS_SALARY
    if len(grades) > 1 and not statements:
        return None, None, REASON_AMBIGUOUS_GRADES
    if (statements or grades) and not _title_on_page(title, heading):
        return None, None, REASON_TITLE_NOT_FOUND
    # (a') exactly one salary statement, title on the page: the dollars
    # the detail page states win over everything else. A grade alongside
    # the dollars is learned only when there is exactly one of it — with
    # several grades, none of them is attributable to this posting.
    if statements:
        parsed = statements[0]
        _apply_stated(job, parsed, _detail_source(job, parsed.raw))
        grade = grades[0] if len(grades) == 1 else None
        if grade:
            _set_field(job, "pay_grade", grade)
            _set_field(job, "pay_grade_signal", grade_signal(grade))
        return "stated", grade, None
    # (b') a single grade on the detail page against the district's
    # schedule. The certified-schedule pointer only resolves for a
    # teacher-scale title (see ``salary_caches.resolve``): an
    # administrator never takes the teacher span.
    if grades:
        grade = grades[0]
        _set_field(job, "pay_grade", grade)
        _set_field(job, "pay_grade_signal", grade_signal(grade))
        resolution = resolve(district, grade, schedule_cache, title=title)
        if resolution is not None:
            apply_resolution(job, resolution)
            return "grade", grade, None
        return None, grade, None
    # (e) the district's own public data — same-district only, same lookup
    # enrichment uses. A grade that did not resolve does not block this:
    # an Illinois posting can still resolve from its district's data.
    # The public lookup reads the posting's own district and title, not
    # the page, so the title gate above does not apply to it.
    resolution = resolve_public(district, title, public_cache)
    if resolution is not None:
        apply_resolution(job, resolution)
        return "public", None, None
    return None, None, None


def research_posting(job: Any, schedule_cache: SalaryCache,
                     public_cache: PublicSalaryCache,
                     known_grades: dict, fetch_page) -> dict:
    """Research one new posting's salary; mutates the job in place.

    ``fetch_page`` is ``url -> (html, final_url)``; it raises
    :class:`DetailFetchBlocked` (401/403), :class:`DetailFetchRateLimited`
    (429), :class:`DetailFetchFailed` (anything else), or
    :class:`ResearchBudgetSpent`. Returns an outcome dict: ``researched``
    (False when the posting was not blank to begin with), ``resolved``,
    ``via`` (``"stated"`` / ``"grade"`` / ``"known-grade"`` /
    ``"public"``), ``reason`` (the blank reason when unresolved), and
    ``learned`` (the known-grades entry to file, or ``None``).
    """
    district = str(_field_of(job, "district") or "")
    title = str(_field_of(job, "title") or "")
    outcome: dict = {
        "researched": True, "resolved": False, "via": None,
        "reason": None, "learned": None,
    }
    if not _is_blank(job):
        outcome["researched"] = False
        return outcome
    # (c) a grade already learned for this (district, title) resolves
    # without a fetch. The chain's known-grade step only — enrichment
    # already ran the other steps, and the detail fetch below is what
    # is left. The map here is the run's evolving one, so a grade
    # learned from an earlier posting this run resolves the next.
    resolution, grade_used, _via = resolve_chain(
        district=district, title=title, known_grades=known_grades,
        cache=schedule_cache, steps=("known",))
    if resolution is not None:
        _set_field(job, "pay_grade", grade_used)
        apply_resolution(job, resolution)
        outcome.update(resolved=True, via="known-grade")
        return outcome
    # (d) the posting's own public detail page.
    url = str(_field_of(job, "url") or "").strip()
    detail_reason: str | None = None
    grade_found: str | None = None
    if not url or urlparse(url).scheme not in ("http", "https"):
        detail_reason = REASON_NO_URL
    else:
        try:
            html, final_url = fetch_page(url)
        except DetailFetchBlocked:
            detail_reason = REASON_LOGIN_GATED
        except DetailFetchRateLimited:
            detail_reason = REASON_RATE_LIMITED
        except DetailFetchFailed:
            detail_reason = REASON_FETCH_FAILED
        else:
            text, has_password_field, heading = _parse_detail_page(html)
            if _is_login_page(final_url, text, has_password_field, title):
                detail_reason = REASON_LOGIN_GATED
            else:
                via, grade_found, blank_reason = _resolve_detail_text(
                    job, text, heading, schedule_cache, public_cache)
                if via is not None:
                    outcome.update(resolved=True, via=via)
                    # Learnable only when the grade actually resolves: the
                    # "grade" path resolved by construction, and a "stated"
                    # page can carry a resolvable grade alongside its
                    # dollars. A "public" resolution never learns — a grade
                    # found there did not resolve, by definition. The
                    # title-gated resolve below is what keeps a borrowed
                    # CERTIFIED pointer from being learned for an
                    # administrator title.
                    if (via in ("stated", "grade") and grade_found
                            and resolve(district, grade_found, schedule_cache,
                                        title=title) is not None):
                        outcome["learned"] = {
                            "district": district,
                            "grade": grade_found,
                            "source": (
                                f"Job detail page ({url}), found by salary "
                                f"researcher {date.today().isoformat()}: grade "
                                f"{grade_found} in the posting text"
                            ),
                            "title": title,
                        }
                    return outcome
                detail_reason = (
                    blank_reason
                    or (f"grade {grade_found} found but no schedule cached"
                        if grade_found
                        else REASON_NO_SALARY_TEXT)
                )
    # (e) Illinois public data — the posting's own district only. This runs
    # even when the detail page was gated or failed: the public lookup
    # needs no fetch.
    resolution = resolve_public(district, title, public_cache)
    if resolution is not None:
        apply_resolution(job, resolution)
        outcome.update(resolved=True, via="public")
        return outcome
    outcome["reason"] = detail_reason or REASON_NO_PUBLIC_RANGE
    return outcome


def _build_fetch_page(scraping_settings: dict | None):
    """The repo's own HTTP helper as a plain ``url -> (html, final_url)``.

    One ``BaseScraper``-backed fetcher per research run, so the scraper's
    retries, timeouts, host throttle and wall-clock budget all apply to
    detail fetches exactly as they apply to scrapes — and the budget
    bounds the whole research phase. A fresh session with no credentials:
    nothing is ever posted, no Authorization header is ever sent, and no
    cookies from any store are attached. The import is function-level:
    ``scrapers.base`` is heavy and ``jobsweep`` must not pull it in at
    module import time.
    """
    from scrapers.base import BaseScraper, ScraperBlocked

    class _DetailFetcher(BaseScraper):
        def fetch_listings(self):  # never called; only _get is used
            return []

    fetcher = _DetailFetcher(
        {"name": "salary-researcher", "url": ""}, scraping_settings or {})

    def fetch_page(url: str) -> tuple[str, str]:
        # The budget bounds the research phase: once spent, stop instead
        # of letting every remaining posting fail one by one.
        if fetcher.budget_seconds and (
            time.time() - fetcher._budget_started
        ) >= fetcher.budget_seconds:
            raise ResearchBudgetSpent(
                f"salary research used its {fetcher.budget_seconds:.0f}s budget"
            )
        try:
            resp = fetcher._get(url)
        except ScraperBlocked as exc:
            if exc.status_code in (401, 403):
                raise DetailFetchBlocked(
                    f"{exc.status_code} fetching {url}") from exc
            if exc.status_code == 429:
                raise DetailFetchRateLimited(
                    f"429 fetching {url}") from exc
            raise DetailFetchFailed(str(exc)) from exc
        except Exception as exc:  # requests errors, timeouts, size caps
            raise DetailFetchFailed(str(exc)) from exc
        return resp.text, str(resp.url)

    return fetch_page


def _learn_grades(learned: dict, known_grades_path: str | Path | None) -> int:
    """Append learned grades to ``data/known_pay_grades.json``.

    Reads the file fresh (preserving its top-level keys, including
    ``notes``), appends entries not already present for the
    (district, title) pair, and writes atomically. Returns how many were
    written; 0 on any failure — a learning write that fails must never
    fail the run.
    """
    if not learned:
        return 0
    path = Path(known_grades_path) if known_grades_path is not None else KNOWN_GRADES
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Known pay grades unreadable (%s): %r", path, exc)
        return 0
    entries = list(data.get("entries", []) or [])
    have = {(str(e.get("district", "")), str(e.get("title", ""))) for e in entries}
    added = 0
    for (district, title), entry in sorted(learned.items()):
        if (district, title) in have:
            continue
        entries.append({
            "district": entry["district"],
            "grade": entry["grade"],
            "source": entry["source"],
            "title": entry["title"],
        })
        have.add((district, title))
        added += 1
    if not added:
        return 0
    data["entries"] = entries
    try:
        write_json_atomic(str(path), data)
    except Exception as exc:
        logger.warning("Could not write learned pay grades (%s): %r", path, exc)
        return 0
    return added


def research_new_postings(jobs, schedule_cache: SalaryCache | None = None,
                          public_cache: PublicSalaryCache | None = None,
                          known_grades: dict | None = None,
                          fetch_page=None, scraping_settings: dict | None = None,
                          learn: bool = True,
                          known_grades_path: str | Path | None = None,
                          retried: int = 0) -> dict:
    """Research every new, still-blank posting in ``jobs``.

    The run-level entry point. ``jobs`` is the run's new jobs (the caller
    passes only those) plus any retried postings — carried-over postings
    whose last run left them blank for a transient reason (see
    :func:`transient_retry_jobs`); ``retried`` is how many of the input
    jobs are retries, so the summary can say so. Carried-forward
    postings (``stale_since`` set) and postings that already have dollars
    are skipped and never counted. One detail fetch per researched
    posting; any failure leaves that posting blank with a reason. Never
    raises. Returns stats::

        {"researched": n, "resolved": n,
         "by_via": {"stated": n, "grade": n, "known-grade": n, "public": n},
         "blank": n, "reasons": {reason: count}, "learned": n,
         "stopped_early": bool, "retried": n}
    """
    cache = schedule_cache if schedule_cache is not None else SalaryCache.load()
    public = public_cache if public_cache is not None else PublicSalaryCache.load()
    known = dict(known_grades) if known_grades is not None else load_known_grades()
    stats: dict = {
        "researched": 0, "resolved": 0, "by_via": {}, "blank": 0,
        "reasons": {}, "learned": 0, "stopped_early": False,
        "retried": int(retried or 0),
    }
    fetch = fetch_page
    learned: dict = {}
    for index, job in enumerate(jobs or []):
        if _field_of(job, "stale_since"):
            continue  # carried forward: not new, never re-researched
        if not _is_blank(job):
            continue
        if fetch is None:
            fetch = _build_fetch_page(scraping_settings)
        try:
            outcome = research_posting(job, cache, public, known, fetch)
        except ResearchBudgetSpent:
            # The phase ran out of wall clock: stop here. The postings
            # from this one on stay unresearched and uncounted, but they
            # are marked with the budget reason so the next run retries
            # them (a posting that was never researched is not "blank for
            # lack of pay text" — it simply never got its fetch).
            stats["stopped_early"] = True
            for pending in (jobs or [])[index:]:
                _set_field(pending, "salary_blank_reason", REASON_BUDGET_SPENT)
            break
        except Exception as exc:  # one bad posting must not stop the run
            logger.warning("Salary research failed for a posting: %r", exc)
            outcome = {"researched": True, "resolved": False,
                       "via": None, "reason": REASON_FETCH_FAILED,
                       "learned": None}
        if not outcome.get("researched"):
            continue
        stats["researched"] += 1
        if outcome.get("resolved"):
            stats["resolved"] += 1
            via = str(outcome.get("via") or "")
            stats["by_via"][via] = stats["by_via"].get(via, 0) + 1
            entry = outcome.get("learned")
            if entry is not None:
                key = (str(entry.get("district", "")), str(entry.get("title", "")))
                if key not in known and key not in learned:
                    learned[key] = entry
                    # In-memory, so a second posting with the same title
                    # in this run resolves via (c) without another fetch.
                    known[key] = entry
            continue
        stats["blank"] += 1
        reason = str(outcome.get("reason") or REASON_NO_PUBLIC_RANGE)
        stats["reasons"][reason] = stats["reasons"].get(reason, 0) + 1
        _set_field(job, "salary_blank_reason", reason)
    if learn:
        stats["learned"] = _learn_grades(learned, known_grades_path)
    elif learned:
        logger.info(
            "Salary research learned %d grade(s) but did not write them "
            "(learning off, e.g. --dry-run).", len(learned))
    return stats


def transient_retry_jobs(kept_jobs, new_jobs,
                         previous_json_path: str | Path | None) -> list:
    """Carried-over postings to research again this run.

    Reads the previous run's JSON (``data/jobsweep/latest.json``) and
    returns the kept postings whose last run left them blank for a
    transient reason — a fetch that failed, a rate limit, or a research
    phase that ran out of time. Those are the only blanks worth a second
    fetch: a login gate or a page with no pay text will give the same
    answer every week. A posting is retried only when it is still in
    this run's kept set, still blank, not carried forward as stale, and
    not already being researched as new. Matching is by normalized URL —
    the same posting, not the same title. Never raises: an unreadable
    previous run means no retries.
    """
    if not previous_json_path:
        return []
    try:
        data = json.loads(Path(previous_json_path).read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Previous sweep JSON unreadable (%s): %r",
                       previous_json_path, exc)
        return []
    retry_urls: set[str] = set()
    for section in ("target_matches", "other_leadership"):
        for rec in data.get(section, []) or []:
            if rec.get("salary_min") is not None or rec.get("salary"):
                continue  # resolved since: nothing to retry
            reason = str(rec.get("salary_blank_reason") or "")
            if reason in TRANSIENT_BLANK_REASONS and rec.get("url"):
                retry_urls.add(normalize_posting_url(rec.get("url")))
    if not retry_urls:
        return []
    new_ids = {id(job) for job in new_jobs or []}
    return [
        job for job in kept_jobs or []
        if id(job) not in new_ids
        and not _field_of(job, "stale_since")
        and _is_blank(job)
        and normalize_posting_url(_field_of(job, "url")) in retry_urls
    ]


def summarize_research(stats: dict | None) -> str:
    """The run's one-line salary-research summary, or ``""`` when nothing ran.

    ``"Salary research: 9 new posting(s) researched, 5 resolved to
    dollars (3 posting-stated, 2 detail-page grade), 4 still blank
    (2 login-gated, 2 no salary or grade on detail page)."`` Reasons are
    grouped so the run output says why the blanks are blank. Retried
    postings (blank for a transient reason last run) are counted
    separately so "new" stays true.
    """
    if not stats or not stats.get("researched"):
        return ""
    researched = int(stats["researched"])
    resolved = int(stats.get("resolved") or 0)
    blank = int(stats.get("blank") or 0)
    retried = int(stats.get("retried") or 0)
    if retried:
        parts = [f"Salary research: {researched} posting(s) researched "
                 f"({researched - retried} new, {retried} retried), "
                 f"{resolved} resolved to dollars"]
    else:
        parts = [f"Salary research: {researched} new posting(s) researched, "
                 f"{resolved} resolved to dollars"]
    by_via = stats.get("by_via") or {}
    if resolved and by_via:
        breakdown = ", ".join(
            f"{count} {VIA_LABELS.get(via, via)}"
            for via, count in sorted(by_via.items(), key=lambda kv: -kv[1])
        )
        parts[0] += f" ({breakdown})"
    if blank:
        reasons = ", ".join(
            f"{count} {reason}"
            for reason, count in sorted(
                (stats.get("reasons") or {}).items(), key=lambda kv: -kv[1])
        )
        parts.append(f"{blank} still blank ({reasons})")
    if stats.get("stopped_early"):
        parts.append("research stopped early (time budget spent)")
    return "; ".join(parts) + "."
