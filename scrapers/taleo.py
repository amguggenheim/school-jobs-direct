"""Scraper for Oracle Taleo career sections (``/careersection/N/jobsearch.ftl``).

Taleo is a *different product* from Oracle HCM Cloud (``scrapers/oracle_hcm.py``,
``*.fa.*.oraclecloud.com/hcmUI/CandidateExperience/``). Same vendor, different
generation, incompatible API — nothing here is shared with that adapter.

The board renders client-side from one JSON endpoint:

    POST https://{host}/careersection/rest/jobboard/searchjobs?lang=en&portal={id}

Two things about it are non-obvious and were established by capturing the real
request the browser makes (see the two notes below). Both have already cost
someone a debugging session; do not "simplify" them away.

1. **A ``tz`` header is mandatory.** With neither ``tz`` nor ``tzname`` present
   the endpoint answers HTTP 500 ``An Error Occurred in TEE`` — every time,
   cold session or warm. With either one present it answers 200. The *value* is
   not validated (``tz: banana`` works), only the presence, but we send a real
   one anyway because the server renders posting dates in that zone.

2. **The ``portal`` query parameter is mandatory.** Without it the response
   carries ``careerSectionUnAvailable: true`` and no jobs. The id is not in the
   career-section URL; it is embedded in the landing page's RequireJS config as
   ``queryString: 'portal=NNNNNNNNNN'``, so :meth:`_resolve_portal_id` reads it
   from there when the registry URL does not already carry it.

3. **The User-Agent must look like a desktop browser.** Taleo serves a phone a
   two-column list with the posting date dropped, and the shared session's UA
   rotates through mostly-mobile strings, so posted_date came and went between
   runs. See :data:`_DESKTOP_UA`.

Paging is a 1-based ``pageNo`` in the POST body. Page size is fixed by the
career section's own configuration (25 for CPS) and *cannot* be raised from the
client: sending ``pageSize: 100`` is echoed back in ``pagingData.pageSize`` but
still yields 25 rows. ``pagingData.pageSize`` is therefore the echo of what we
asked for, not what we got, and is never trusted here.

Live-measured tail behavior (CPS, Dec 2026): the board reports
``totalCount`` 925 but serves 840 rows — pages 1-27 full at 25, then short
tail pages (23/25/25/20/20/7/22/17/6), final page empty. The shortfall is the
board's own serving, not the walk: ascending and descending walks return the
identical 840 ids, repeat fetches of the same page are bit-identical, and a
session warmed by the landing page changes nothing. So a header count of 925
against 840 parsed is ~91%, not a pagination failure — the 80% truncation
floor passes, and the <98% soft flag still fires, which is correct: the board
overstates its own inventory. Do not "fix" the walk by stopping at the first
short page; the short pages are where the tail lives. (A browser check that
derived 881 from header ranges — 35 full pages assumed — was a miscount: the
ranges overstate the rows served on pages 28-35 by 41.)
"""

from __future__ import annotations

import json
import logging
import math
import re
from datetime import datetime
from urllib.parse import parse_qs, quote, urlparse

from storage.models import JobListing
from .base import BaseScraper, ScraperBlocked

logger = logging.getLogger(__name__)


# Hard ceiling on pagination. 48 pages x 25 = 1,200 postings, which leaves
# headroom above the ~920 CPS carries without ever letting a server that
# mis-reports its total walk us forever. In a sweep the real bound hits first:
# `district_timeout_seconds` (120s in config/scraper_config.yaml) at roughly
# 2.4s per page.
_MAX_PAGES = 48

# Used only to estimate how many pages a reported total implies, when the
# server has not yet shown us a full page of its own.
_ASSUMED_PAGE_SIZE = 25

# A reported total this small makes the truncation ratio below meaningless —
# one dropped row out of 3 reads as 33% missing.
_MIN_TOTAL_FOR_TRUNCATION_CHECK = 10

# Fraction of the server's own reported total we must come away with before a
# cleanly-finished pagination is considered trustworthy. CPS measures ~91%
# (Dec 2026: 840 of 925 — the board's own tail pages are short, see the
# module docstring), so 80% is a floor, not a target.
_TRUNCATION_RATIO = 0.80

# Zone used for the mandatory tz header. Taleo renders posting dates in it, so
# a wrong zone can shift a date by one day either side of midnight; CPS and the
# other Taleo boards we care about are Central.
_TZ_NAME = "America/Chicago"
_TZ_FALLBACK_OFFSET = "GMT-06:00"

# Pinned desktop User-Agent, deliberately overriding the rotating one that
# `BaseScraper` puts on the session.
#
# Taleo does server-side device detection and serves a *mobile* job list to a
# phone UA: two columns (title, location) instead of three, with the posting
# date silently dropped. `BaseScraper._random_ua()` draws from
# `fake-useragent`, which returns an iPhone or Android string roughly two
# times in three, so CPS's `posted_date` was present or absent at random from
# one run to the next — measured, not theorised. Verified 2026-12-06: iPhone
# and Android UAs both yield 2 columns, desktop Chrome yields 3.
_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)

# `queryString: 'portal=4140430395'` inside the landing page's RequireJS config.
_PORTAL_RE = re.compile(r"portal=(\d{4,})")

# `/careersection/3/jobsearch.ftl` -> `3`. Some tenants use a name, not a digit.
_SECTION_RE = re.compile(r"/careersection/([^/]+)/")


def _request_headers() -> dict[str, str]:
    """Headers every search POST must carry. See notes 1 and 3 up top.

    All three entries are load-bearing:

    * ``tz`` — without it (or ``tzname``) the endpoint is a hard HTTP 500.
    * ``User-Agent`` — pinned to a desktop browser on purpose, overriding the
      session's rotating one. See :data:`_DESKTOP_UA`.
    * ``Accept`` — the session default asks for ``text/html``, which is wrong
      for a JSON endpoint and is exactly what ``_safe_json`` rejects.
    """
    headers = {
        "User-Agent": _DESKTOP_UA,
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "X-Requested-With": "XMLHttpRequest",
    }
    headers.update(_timezone_headers())
    return headers


def _timezone_headers() -> dict[str, str]:
    """Return the ``tz``/``tzname`` pair the endpoint refuses to work without.

    See note 1 in the module docstring: their absence is a hard 500, their
    value is not checked. The offset is computed live so it stays correct
    across daylight saving instead of drifting half the year.
    """
    offset = _TZ_FALLBACK_OFFSET
    try:
        from zoneinfo import ZoneInfo

        delta = datetime.now(ZoneInfo(_TZ_NAME)).utcoffset()
        if delta is not None:
            total_minutes = int(delta.total_seconds() // 60)
            sign = "+" if total_minutes >= 0 else "-"
            hours, minutes = divmod(abs(total_minutes), 60)
            offset = f"GMT{sign}{hours:02d}:{minutes:02d}"
    except Exception:  # pragma: no cover - missing tzdata on a slim image
        # The value is not validated, so a stale fallback still gets us a 200.
        pass
    return {"tz": offset, "tzname": _TZ_NAME}


def _search_payload(page_no: int) -> dict:
    """Build the search body, shaped exactly as the career section sends it.

    This is a verbatim reproduction of the captured browser request with only
    ``pageNo`` varied. A hand-simplified body (dropping the empty filter
    blocks, for instance) is not worth the risk: the endpoint's response to a
    body it dislikes is the same opaque 500 as a missing tz header, so there is
    no cheap way to tell a shape problem from anything else.
    """
    return {
        "multilineEnabled": False,
        "sortingSelection": {
            "sortBySelectionParam": "3",
            "ascendingSortingOrder": "false",
        },
        "fieldData": {
            "fields": {"KEYWORD": "", "LOCATION": "", "CATEGORY": ""},
            "valid": True,
        },
        "filterSelectionParam": {
            "searchFilterSelections": [
                {"id": "POSTING_DATE", "selectedValues": []},
                {"id": "LOCATION", "selectedValues": []},
                {"id": "JOB_FIELD", "selectedValues": []},
            ]
        },
        "advancedSearchFiltersSelectionParam": {
            "searchFilterSelections": [
                {"id": "ORGANIZATION", "selectedValues": []},
                {"id": "LOCATION", "selectedValues": []},
                {"id": "JOB_FIELD", "selectedValues": []},
                {"id": "JOB_NUMBER", "selectedValues": []},
                {"id": "URGENT_JOB", "selectedValues": []},
                {"id": "EMPLOYEE_STATUS", "selectedValues": []},
                {"id": "STUDY_LEVEL", "selectedValues": []},
            ]
        },
        "pageNo": page_no,
    }


def _decode_location(raw: object) -> str:
    """Turn a Taleo location cell into plain text.

    The cell is a JSON-encoded *array* inside a string, e.g.
    ``'["South Side-8555 South Michigan Avenue (Jane A Neil School)"]'``, and a
    posting can sit at more than one site. Anything that does not parse is
    passed through as-is rather than dropped.
    """
    if not isinstance(raw, str) or not raw.strip():
        return ""
    text = raw.strip()
    if text.startswith("["):
        try:
            decoded = json.loads(text)
        except (ValueError, TypeError):
            return text
        if isinstance(decoded, list):
            return "; ".join(str(item).strip() for item in decoded if str(item).strip())
        return str(decoded).strip()
    return text


class TaleoScraper(BaseScraper):
    """Scraper for Oracle Taleo career sections.

    Registry URL is the human-facing career section, optionally carrying the
    portal id so no discovery request is needed::

        https://cpsk12il.taleo.net/careersection/3/jobsearch.ftl?portal=4140430395
    """

    def fetch_listings(self) -> list[JobListing]:
        parsed = urlparse(self.base_url)
        host = parsed.netloc
        if not host:
            raise ScraperBlocked(
                f"Taleo URL has no host: {self.base_url!r}", status_code=503
            )

        section = self._resolve_section(parsed.path)
        portal = self._resolve_portal_id(parsed)
        api_url = (
            f"{parsed.scheme or 'https'}://{host}"
            f"/careersection/rest/jobboard/searchjobs?lang=en&portal={quote(portal)}"
        )
        detail_base = (
            f"{parsed.scheme or 'https'}://{host}"
            f"/careersection/{quote(section)}/jobdetail.ftl"
        )

        listings: list[JobListing] = []
        seen_ids: set[str] = set()
        reported_total = 0
        widest_page = 0  # largest row count the server has actually returned
        page_no = 1

        while page_no <= _MAX_PAGES:
            data = self._fetch_page(api_url, page_no)
            rows = data.get("requisitionList")
            paging = data.get("pagingData")
            if isinstance(paging, dict):
                total = paging.get("totalCount")
                # Take the max ever seen: a later page reporting a smaller
                # total must not shrink the truncation threshold below.
                if isinstance(total, int) and total > reported_total:
                    reported_total = total
                    self.reported_total = total

            if not rows:
                # The end of the result set. Taleo answers a past-the-end
                # pageNo with an empty list and a 200, not an error.
                break

            widest_page = max(widest_page, len(rows))
            new_on_page = 0
            for row in rows:
                listing = self._parse_row(row, detail_base)
                if listing is None:
                    self._note_skip("unparseable row", row)
                    continue
                if listing.job_id in seen_ids:
                    self._note_skip("duplicate job id")
                    continue
                seen_ids.add(listing.job_id)
                listings.append(listing)
                new_on_page += 1

            if new_on_page == 0:
                # A whole page of postings we already have means the server has
                # stopped advancing (a clamped pageNo would otherwise loop
                # until the page cap). Mid-run short pages are normal on this
                # board and do NOT stop us — only a page with nothing new does.
                logger.info(
                    "[%s] Taleo page %d was entirely duplicates — stopping",
                    self.district_name, page_no,
                )
                break

            page_no += 1

            # Don't spend a request on a page the reported total says is past
            # the end. Uses the widest page actually observed, never
            # pagingData.pageSize (which only echoes our own request).
            page_size = widest_page or _ASSUMED_PAGE_SIZE
            if reported_total and page_no > math.ceil(reported_total / page_size):
                break
        else:
            logger.warning(
                "[%s] Taleo pagination hit the %d-page cap with %d postings "
                "(reported total %d) — raise _MAX_PAGES if this board grew",
                self.district_name, _MAX_PAGES, len(listings), reported_total,
            )

        # A board that genuinely has nothing says so with totalCount 0. Zero
        # parsed postings against a nonzero reported total is a parser or
        # schema failure, and reporting it as an empty board is the exact bug
        # that hid two districts' job boards here. Never return [] for it.
        if not listings and reported_total:
            raise ScraperBlocked(
                f"Taleo returned {reported_total} postings but none parsed — "
                f"response schema likely changed",
                status_code=503,
            )

        if (
            reported_total >= _MIN_TOTAL_FOR_TRUNCATION_CHECK
            and len(listings) < reported_total * _TRUNCATION_RATIO
        ):
            raise ScraperBlocked(
                f"Taleo pagination incomplete: {len(listings)} of "
                f"{reported_total} reported postings",
                status_code=503,
            )

        # Tripwire, not a failure: a board that hands back postings but not one
        # posting date is the mobile-layout symptom (see _DESKTOP_UA) or a
        # career section reconfigured to hide the column. Either way the sweep's
        # date-windowed filtering goes quietly wrong, so say so out loud. A
        # Taleo section is allowed to not display a date, which is why this
        # warns rather than raising.
        if listings and not any(listing.posted_date for listing in listings):
            logger.warning(
                "[%s] Taleo returned %d postings with NO posting dates — the "
                "board served its mobile layout (date column dropped) or the "
                "career section's columns changed",
                self.district_name, len(listings),
            )

        logger.info(
            "[%s] Found %d listings across %d page(s) (reported total %d)",
            self.district_name, len(listings), page_no - 1, reported_total,
        )
        return listings

    # ------------------------------------------------------------------
    # URL / portal resolution
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_section(path: str) -> str:
        """Pull the career-section id out of the configured URL path."""
        match = _SECTION_RE.search(path or "")
        if match:
            return match.group(1)
        # Every Taleo board we have seen is /careersection/N/..., and section
        # "1" is the vendor default. Guessing beats failing outright: the
        # section only shapes the per-posting permalink, not the job data.
        return "1"

    def _resolve_portal_id(self, parsed) -> str:
        """Return the portal id, from the configured URL or the landing page.

        Preferring the configured URL is not just a micro-optimisation: it
        removes one request per sweep *and* one way for the scrape to fail.
        """
        from_query = parse_qs(parsed.query or "").get("portal", [])
        if from_query and from_query[0].strip():
            return from_query[0].strip()

        try:
            resp = self._get(self.base_url)
            html = resp.text
            resp.close()
        except ScraperBlocked:
            raise
        except Exception as exc:
            raise ScraperBlocked(
                f"Could not load Taleo career section to find its portal id: {exc}",
                status_code=503,
            ) from exc

        match = _PORTAL_RE.search(html or "")
        if not match:
            # Without a portal id every search POST comes back
            # careerSectionUnAvailable with no jobs — a hard failure, not a
            # quiet board.
            raise ScraperBlocked(
                "Taleo career section carries no portal id — cannot search "
                "(add ?portal=<id> to the registry URL)",
                status_code=503,
            )
        portal = match.group(1)
        logger.info(
            "[%s] Discovered Taleo portal id %s (add it to the registry URL "
            "to skip this request)", self.district_name, portal,
        )
        return portal

    # ------------------------------------------------------------------
    # One page
    # ------------------------------------------------------------------

    def _fetch_page(self, api_url: str, page_no: int) -> dict:
        """POST one search page. Raises ``ScraperBlocked``; never returns junk.

        Every failure mode here becomes ``ScraperBlocked(503)`` rather than an
        empty result, including a 200 whose body is not the expected job
        payload. Partial pagination is deliberately *not* returned quietly:
        this board carries ~900 postings, so losing a third of them would sit
        under the anomaly detector's drop thresholds and go unnoticed.
        """
        try:
            resp = self._post(
                api_url, json=_search_payload(page_no), headers=_request_headers()
            )
            data = self._safe_json(resp)
            resp.close()
        except ScraperBlocked:
            # 401/403/429 and the host breaker. Must propagate ahead of the
            # generic handler below (cross-scraper hardening contract, point 1).
            raise
        except Exception as exc:
            # Transport error, HTTP 500, or a body that is not JSON. The
            # endpoint answers a missing tz header with exactly a 500
            # text/plain "An Error Occurred in TEE", so this path is live.
            raise ScraperBlocked(
                f"Taleo search page {page_no} failed: {exc}", status_code=503
            ) from exc

        if not isinstance(data, dict):
            raise ScraperBlocked(
                f"Taleo search page {page_no} returned {type(data).__name__}, "
                f"not an object",
                status_code=503,
            )
        if data.get("careerSectionUnAvailable"):
            raise ScraperBlocked(
                "Taleo reports the career section unavailable "
                "(portal id wrong or board offline)",
                status_code=503,
            )
        if not isinstance(data.get("requisitionList"), list):
            # 200 with a body that isn't the job payload — the content-marker
            # case from the hardening contract, point 2.
            raise ScraperBlocked(
                f"Taleo search page {page_no} carried no requisitionList "
                f"(keys: {sorted(data)[:8]})",
                status_code=503,
            )
        return data

    # ------------------------------------------------------------------
    # One row
    # ------------------------------------------------------------------

    def _parse_row(self, row: object, detail_base: str) -> JobListing | None:
        """Convert one ``requisitionList`` entry to a :class:`JobListing`.

        Column *meaning* is not positional guesswork: the row tells us which
        cell is the title (``linkedColumn``) and which are locations
        (``locationsColumns``), because a career section's displayed columns
        are configurable per tenant. The posting date is whichever remaining
        cell parses as a date.
        """
        if not isinstance(row, dict):
            return None
        columns = row.get("column")
        if not isinstance(columns, list) or not columns:
            return None

        linked = row.get("linkedColumn")
        title_index = linked if isinstance(linked, int) and 0 <= linked < len(columns) else 0
        title = str(columns[title_index] or "").strip()
        if not title:
            return None

        # The permalink keys on the requisition number; the numeric jobId works
        # too, so either is a real URL a human can open. Without one we cannot
        # build a per-posting link, and a listing pointing at the search page
        # is worse than no listing.
        job_id = str(row.get("contestNo") or row.get("jobId") or "").strip()
        if not job_id:
            return None

        location_indexes = row.get("locationsColumns")
        location_parts: list[str] = []
        if isinstance(location_indexes, list):
            for index in location_indexes:
                if isinstance(index, int) and 0 <= index < len(columns):
                    decoded = _decode_location(columns[index])
                    if decoded:
                        location_parts.append(decoded)
        location = "; ".join(location_parts)

        used = {title_index} | {
            i for i in (location_indexes or []) if isinstance(i, int)
        }
        posted_date = self._find_date_column(columns, used)

        return JobListing(
            district=self.district_name,
            title=title,
            url=f"{detail_base}?job={quote(job_id)}",
            job_id=job_id,
            location=location,
            posted_date=posted_date,
            # The search payload carries no pay information at all — not a
            # salary field, not a range in any cell. Left empty on purpose
            # rather than inferred from anything.
            salary_raw="",
        )

    @staticmethod
    def _find_date_column(columns: list, used: set[int]) -> str | None:
        """Return the first unused cell that reads as a date, else ``None``.

        Passed through verbatim: ``JobListing`` normalises dates at its own
        boundary via ``utils.dates``, which stays the single parser.
        """
        from utils.dates import normalize_posted_date

        for index, cell in enumerate(columns):
            if index in used or not isinstance(cell, str):
                continue
            text = cell.strip()
            if not text:
                continue
            try:
                if normalize_posted_date(text):
                    return text
            except Exception:
                continue
        return None
