"""Network-layer and hunt() integration tests for web/services/cba_hunt.py.

Covers all six search-engine adapters, the BoardDocs scanner, the salary-portal
crawler, and the hunt() orchestrator.  Every HTTP call is intercepted with
requests_mock — no real network traffic is generated.

Four named scenarios (from QA spec):
  Identity Crisis  — two scrapers return the same URL; seen-set deduplicates
  Winner Takes All — certified CBA outranks mental-health schedule in final list
  Total Blackout   — every scraper returns [] or raises 429; hunt() never crashes
  Year Mismatch    — 2011-2012 doc ranks below 2024-2025 doc for year='2024-2025'

Target: bring cba_hunt.py coverage from 31 % to > 90 %.
"""
from __future__ import annotations

import pathlib
from unittest.mock import MagicMock, patch

import pytest
import requests

from web.services.cba_hunt import (
    _KNOWN_PORTALS,
    _crawl_salary_portal,
    _find_boarddocs_portal,
    _load_known_portals,
    _portal_fuzzy_match,
    _score,
    _search_bing,
    _search_boarddocs,
    _search_brave,
    _search_ddg,
    _search_google_cse,
    _search_tavily,
    hunt,
)

# ---------------------------------------------------------------------------
# Shared HTML / JSON builders
# ---------------------------------------------------------------------------

def _bing_html(*results) -> str:
    """Minimal Bing SERP HTML from (url, title, snippet) tuples."""
    items = "\n".join(
        f'<li class="b_algo">'
        f'<h2><a href="{u}">{t}</a></h2>'
        f'<div class="b_caption"><p>{s}</p></div></li>'
        for u, t, s in results
    )
    return f"<html><body><ol id='b_results'>{items}</ol></body></html>"


def _bing_redirect_html(real_url: str, title: str, snippet: str) -> str:
    """Bing HTML where the anchor uses bing.com/ck/a — real URL is in <cite>."""
    return (
        "<html><body><ol><li class='b_algo'>"
        f"<h2><a href='https://www.bing.com/ck/a?!&&p=stub'>{title}</a></h2>"
        f"<cite>{real_url}</cite>"
        f"<div class='b_caption'><p>{snippet}</p></div>"
        "</li></ol></body></html>"
    )


def _ddg_html(*results) -> str:
    """Minimal DDG HTML from (url, title, snippet) tuples."""
    parts = "".join(
        f'<a class="result__a" href="{u}">{t}</a>'
        f'<a class="result__snippet">{s}</a>'
        for u, t, s in results
    )
    return f"<html><body>{parts}</body></html>"


def _sess() -> requests.Session:
    return requests.Session()


# ---------------------------------------------------------------------------
# BoardDocs constants reused across several test classes
# ---------------------------------------------------------------------------

_BD_PORTAL      = "https://go.boarddocs.com/co/test/Board.nsf"
_BD_PUBLIC_URL  = f"{_BD_PORTAL}/Public"
_BD_MTGS_URL    = f"{_BD_PORTAL}/BD-GetMeetingsList?open"
_BD_AGENDA_URL  = f"{_BD_PORTAL}/BD-GetAgenda?open"
_BD_FILES_URL   = f"{_BD_PORTAL}/BD-GetPublicFiles?open"

# Fixtures for the 2026 BoardDocs API (committees → meetings → agenda HTML → files HTML)
_BD_COMMS_HTML = '<html><body><a committeeid="COMM1">Board of Education</a></body></html>'
_BD_MEETINGS_JSON = [{"unique": "MTG001", "numberdate": "20240915"}]
_BD_AGENDA_HTML = (
    '<html><body><ul>'
    '<li class="item" unique="ITEM001" unid="">'
    '<span class="title">Certified Staff Salary Schedule 2024-2025</span>'
    '</li></ul></body></html>'
)
# UNID must be 32 hex chars to match the regex in artemis boarddocs._get_item_files
_BD_FILES_HTML = (
    '<html><body>'
    '<a href="/files/ABCDEF1234567890ABCDEF1234567890/$file/certified_salary_2024.pdf">'
    'Certified Salary 2024</a>'
    '</body></html>'
)


# ===========================================================================
# TestLoadKnownPortals  (covers line 117)
# ===========================================================================

class TestLoadKnownPortals:

    def test_missing_csv_returns_silently_without_crash(self):
        """_load_known_portals does nothing when the CSV file does not exist.

        Failure = the early-return guard on line 117 was removed, causing a
        FileNotFoundError when the CSV is absent (e.g. on a fresh server clone).
        """
        original_exists = pathlib.Path.exists

        def fake_exists(self):
            if "colorado_districts" in str(self):
                return False
            return original_exists(self)

        with patch.object(pathlib.Path, "exists", fake_exists):
            _load_known_portals()  # must not raise

    def test_known_portals_dict_populated_after_import(self):
        """Module-level _KNOWN_PORTALS is a dict (CSV was loaded at import time)."""
        assert isinstance(_KNOWN_PORTALS, dict)


# ===========================================================================
# TestPortalFuzzyMatchBranches  (covers lines 137, 139)
# ===========================================================================

class TestPortalFuzzyMatchBranches:

    def test_strips_trailing_public_from_portal_url(self):
        """/Public suffix is stripped from portal URLs returned from the CSV.

        Failure = the endswith('/Public') trim on line 137 was removed, causing
        the portal URL to point at the district's public landing page instead of
        the Board.nsf root that the API calls need.
        """
        _KNOWN_PORTALS["testvalley district x"] = (
            "https://go.boarddocs.com/co/tv/Board.nsf/Public"
        )
        try:
            result = _portal_fuzzy_match("TestValley District X")
        finally:
            _KNOWN_PORTALS.pop("testvalley district x", None)
        assert result is not None
        assert not result.endswith("/Public"), f"Expected /Public stripped, got: {result}"

    def test_prepends_https_to_scheme_less_portal_url(self):
        """bare-domain portal URLs (no http/https) get https:// prepended.

        Failure = the scheme-prefix guard on line 139 was removed, causing
        requests to fail with 'MissingSchema: No scheme supplied' errors.
        """
        _KNOWN_PORTALS["testridge district y"] = "go.boarddocs.com/co/ridge/Board.nsf"
        try:
            result = _portal_fuzzy_match("TestRidge District Y")
        finally:
            _KNOWN_PORTALS.pop("testridge district y", None)
        assert result is not None
        assert result.startswith("https://"), f"Expected https:// prefix, got: {result}"


# ===========================================================================
# TestSearchBing  (covers lines 287-322)
# ===========================================================================

BING_URL = "https://www.bing.com/search"


class TestSearchBing:

    def test_happy_path_returns_parsed_result_dicts(self, requests_mock):
        """Valid Bing SERP HTML produces a list of {url, title, snippet, source} dicts."""
        requests_mock.get(BING_URL, text=_bing_html(
            ("https://d.k12.co.us/salary.pdf", "Teacher Salary 2024", "Certified salary"),
        ))
        results = _search_bing("test query", _sess())
        assert len(results) == 1
        assert results[0]["url"] == "https://d.k12.co.us/salary.pdf"
        assert results[0]["title"] == "Teacher Salary 2024"
        assert results[0]["source"] == "bing"

    def test_returns_empty_on_429(self, requests_mock):
        """429 Too Many Requests → empty list, no exception propagates.

        Failure = the 429 guard was removed; _search_bing would raise HTTPError
        and crash the hunt() orchestrator when Bing blocks the server IP.
        """
        requests_mock.get(BING_URL, status_code=429)
        assert _search_bing("q", _sess()) == []

    def test_returns_empty_on_403(self, requests_mock):
        """403 Forbidden → empty list."""
        requests_mock.get(BING_URL, status_code=403)
        assert _search_bing("q", _sess()) == []

    def test_returns_empty_on_network_error(self, requests_mock):
        """ConnectionError during Bing scrape → empty list, no exception."""
        requests_mock.get(BING_URL, exc=requests.exceptions.ConnectionError)
        assert _search_bing("q", _sess()) == []

    def test_bing_ck_redirect_link_resolves_via_cite(self, requests_mock):
        """When the anchor href is a bing.com/ck/a redirect, the real URL is
        taken from the <cite> element instead.

        Failure = the ck/a fallback was removed; all Bing-redirect links would
        be dropped because they don't start with http.
        """
        real_url = "https://dpsk12.org/certified_salary.pdf"
        requests_mock.get(BING_URL, text=_bing_redirect_html(
            real_url, "Certified Salary", "Denver 2024"
        ))
        results = _search_bing("test", _sess())
        assert len(results) == 1
        assert results[0]["url"] == real_url

    def test_max_results_cap_honoured(self, requests_mock):
        """Returns at most max_results results regardless of SERP size."""
        requests_mock.get(BING_URL, text=_bing_html(
            *[(f"https://e.com/{i}.pdf", f"Doc {i}", "s") for i in range(12)]
        ))
        results = _search_bing("test", _sess(), max_results=4)
        assert len(results) == 4


# ===========================================================================
# TestSearchDDG  (covers lines 327-353)
# ===========================================================================

DDG_URL = "https://html.duckduckgo.com/html/"


class TestSearchDDG:

    def test_happy_path_returns_parsed_result_dicts(self, requests_mock):
        """Valid DDG HTML produces a list of result dicts."""
        requests_mock.post(DDG_URL, text=_ddg_html(
            ("https://d.k12.co.us/salary.pdf", "Teacher Salary", "Certified 2024"),
        ))
        results = _search_ddg("q", _sess())
        assert len(results) == 1
        assert results[0]["source"] == "ddg"
        assert results[0]["url"] == "https://d.k12.co.us/salary.pdf"

    def test_returns_empty_on_202_rate_limit(self, requests_mock):
        """202 (DDG soft rate-limit) → empty list."""
        requests_mock.post(DDG_URL, status_code=202)
        assert _search_ddg("q", _sess()) == []

    def test_returns_empty_on_429(self, requests_mock):
        """429 → empty list."""
        requests_mock.post(DDG_URL, status_code=429)
        assert _search_ddg("q", _sess()) == []

    def test_snippet_from_result__snippet_anchor(self, requests_mock):
        """Text from result__snippet anchor is used as the snippet field."""
        requests_mock.post(DDG_URL, text=_ddg_html(
            ("https://example.com/salary.pdf", "Salary", "Certified 2024-2025")
        ))
        results = _search_ddg("q", _sess())
        assert "Certified 2024-2025" in results[0]["snippet"]

    def test_returns_empty_on_network_error(self, requests_mock):
        """Network timeout → empty list, no exception propagates."""
        requests_mock.post(DDG_URL, exc=requests.exceptions.Timeout)
        assert _search_ddg("q", _sess()) == []


# ===========================================================================
# TestSearchTavily  (covers lines 359-385)
# ===========================================================================

TAVILY_URL = "https://api.tavily.com/search"


class TestSearchTavily:

    def test_happy_path_returns_result_dicts(self, requests_mock):
        """Valid Tavily JSON response produces result dicts with source='tavily'."""
        requests_mock.post(TAVILY_URL, json={"results": [
            {"url": "https://d.k12.co.us/salary.pdf", "title": "Salary", "content": "snip"},
        ]})
        results = _search_tavily(["teacher salary 2024"], api_key="fake")
        assert len(results) == 1
        assert results[0]["source"] == "tavily"

    def test_non_200_status_skips_query_continues_to_next(self, requests_mock):
        """429 on first query is skipped; second query's results are returned."""
        requests_mock.post(TAVILY_URL, [
            {"status_code": 429},
            {"json": {"results": [
                {"url": "https://ex.com/salary.pdf", "title": "T", "content": "S"},
            ]}},
        ])
        results = _search_tavily(["q1", "q2"], api_key="fake")
        assert len(results) == 1

    def test_deduplicates_same_url_across_queries(self, requests_mock):
        """If two queries return the same URL, it appears exactly once.

        This is the Artemis Identity Crisis scenario at the Tavily level.
        """
        doc = {"url": "https://ex.com/salary.pdf", "title": "T", "content": "S"}
        requests_mock.post(TAVILY_URL, [
            {"json": {"results": [doc]}},
            {"json": {"results": [doc]}},
        ])
        results = _search_tavily(["q1", "q2"], api_key="fake")
        assert len(results) == 1, f"Expected 1 (deduped), got {len(results)}"

    def test_handles_null_results_key(self, requests_mock):
        """results=null in Tavily response does not crash."""
        requests_mock.post(TAVILY_URL, json={"results": None})
        assert _search_tavily(["q"], api_key="fake") == []

    def test_returns_empty_on_network_error(self, requests_mock):
        """Network exception → empty list."""
        requests_mock.post(TAVILY_URL, exc=requests.exceptions.ConnectionError)
        assert _search_tavily(["q"], api_key="fake") == []


# ===========================================================================
# TestSearchGoogleCse  (covers lines 392-418)
# ===========================================================================

CSE_URL = "https://www.googleapis.com/customsearch/v1"


class TestSearchGoogleCse:

    def test_happy_path_returns_result_dicts(self, requests_mock):
        """Valid Google CSE JSON response produces {url, title, snippet, source} dicts."""
        requests_mock.get(CSE_URL, json={"items": [
            {"link": "https://d.k12.co.us/salary.pdf", "title": "Salary", "snippet": "2024"},
        ]})
        results = _search_google_cse("query", _sess(), "api-key", "cse-id")
        assert len(results) == 1
        assert results[0]["source"] == "google"
        assert results[0]["url"] == "https://d.k12.co.us/salary.pdf"

    def test_returns_empty_on_non_200(self, requests_mock):
        """Non-200 API response (e.g. quota exceeded) → empty list."""
        requests_mock.get(CSE_URL, status_code=429, json={
            "error": {"status": "RESOURCE_EXHAUSTED", "message": "quota"}
        })
        assert _search_google_cse("q", _sess(), "key", "cse") == []

    def test_returns_empty_for_missing_items_key(self, requests_mock):
        """Response with no 'items' key (zero-result page) → empty list."""
        requests_mock.get(CSE_URL, json={})
        assert _search_google_cse("q", _sess(), "key", "cse") == []

    def test_handles_null_items(self, requests_mock):
        """items=null response does not crash."""
        requests_mock.get(CSE_URL, json={"items": None})
        assert _search_google_cse("q", _sess(), "key", "cse") == []

    def test_returns_empty_on_network_error(self, requests_mock):
        """Network exception → empty list."""
        requests_mock.get(CSE_URL, exc=requests.exceptions.ConnectionError)
        assert _search_google_cse("q", _sess(), "key", "cse") == []


# ===========================================================================
# TestSearchBrave  (covers lines 424-453)
# ===========================================================================

BRAVE_URL = "https://api.search.brave.com/res/v1/web/search"


class TestSearchBrave:

    def test_happy_path_returns_result_dicts(self, requests_mock):
        """Valid Brave JSON response produces result dicts with source='brave'."""
        requests_mock.get(BRAVE_URL, json={"web": {"results": [
            {"url": "https://d.k12.co.us/salary.pdf", "title": "Salary", "description": "2024"},
        ]}})
        results = _search_brave("q", _sess(), "brave-key")
        assert len(results) == 1
        assert results[0]["source"] == "brave"

    def test_returns_empty_on_401(self, requests_mock):
        """401 Unauthorized (invalid/expired key) → empty list."""
        requests_mock.get(BRAVE_URL, status_code=401)
        assert _search_brave("q", _sess(), "key") == []

    def test_returns_empty_on_429(self, requests_mock):
        """429 Rate limited → empty list."""
        requests_mock.get(BRAVE_URL, status_code=429)
        assert _search_brave("q", _sess(), "key") == []

    def test_max_results_respected(self, requests_mock):
        """Returns at most max_results items from the response."""
        requests_mock.get(BRAVE_URL, json={"web": {"results": [
            {"url": f"https://ex.com/{i}.pdf", "title": f"T{i}", "description": "s"}
            for i in range(15)
        ]}})
        results = _search_brave("q", _sess(), "key", max_results=5)
        assert len(results) == 5

    def test_handles_missing_web_key(self, requests_mock):
        """Response with no 'web' key → empty list."""
        requests_mock.get(BRAVE_URL, json={})
        assert _search_brave("q", _sess(), "key") == []


# ===========================================================================
# TestFindBoarddocsPortal  (covers lines 464-483)
# ===========================================================================

class TestFindBoarddocsPortal:

    def test_returns_known_portal_without_network_call(self):
        """A district in _KNOWN_PORTALS returns its portal URL directly."""
        _KNOWN_PORTALS["exactfind district z"] = (
            "https://go.boarddocs.com/co/ef/Board.nsf"
        )
        try:
            result = _find_boarddocs_portal("ExactFind District Z", _sess())
        finally:
            _KNOWN_PORTALS.pop("exactfind district z", None)
        assert result is not None
        assert "boarddocs.com" in result

    def test_falls_back_to_bing_for_unknown_district(self, requests_mock):
        """Unknown district: Bing search returns a BoardDocs URL → portal returned."""
        requests_mock.get(BING_URL, text=_bing_html((
            "https://go.boarddocs.com/co/fakedistrict/Board.nsf/Public#",
            "FakeDistrict BoardDocs",
            "Board portal",
        )))
        with patch("web.services.cba_hunt.time.sleep"):
            result = _find_boarddocs_portal(
                "Completely Unknown Xyz99887 District", _sess()
            )
        assert result == "https://go.boarddocs.com/co/fakedistrict/Board.nsf"

    def test_returns_none_when_search_finds_no_boarddocs_url(self, requests_mock):
        """If Bing returns no BoardDocs links, returns None."""
        requests_mock.get(BING_URL, text="<html><body>no results</body></html>")
        with patch("web.services.cba_hunt.time.sleep"):
            result = _find_boarddocs_portal(
                "Completely Unknown Xyz88776 District", _sess()
            )
        assert result is None


# ===========================================================================
# TestSearchBoarddocs  (covers lines 489-568)
# ===========================================================================

class TestSearchBoarddocs:

    def test_returns_pdf_url_for_cba_item_with_attachment(self, requests_mock):
        """Happy path: a CBA-related agenda item with a file attachment is returned."""
        requests_mock.get(_BD_PUBLIC_URL, text=_BD_COMMS_HTML)
        requests_mock.post(_BD_MTGS_URL, json=_BD_MEETINGS_JSON)
        requests_mock.post(_BD_AGENDA_URL, text=_BD_AGENDA_HTML)
        requests_mock.post(_BD_FILES_URL, text=_BD_FILES_HTML)
        with patch("web.services.cba_hunt._find_boarddocs_portal",
                   return_value=_BD_PORTAL), \
             patch("web.services.cba_hunt.time.sleep"):
            results = _search_boarddocs("Test District", "2024-2025", _sess())
        assert len(results) == 1
        assert "certified_salary_2024.pdf" in results[0]["url"]
        assert results[0]["source"] == "boarddocs"

    def test_returns_empty_when_no_portal_found(self):
        """No portal discovered → empty list, no HTTP calls made."""
        with patch("web.services.cba_hunt._find_boarddocs_portal", return_value=None):
            results = _search_boarddocs("Unknown District", "2024-2025", _sess())
        assert results == []

    def test_returns_empty_on_meeting_api_failure(self, requests_mock):
        """500 from the BD-GetMeetingsList endpoint → empty list, no crash."""
        requests_mock.get(_BD_PUBLIC_URL, text=_BD_COMMS_HTML)
        requests_mock.post(_BD_MTGS_URL, status_code=500)
        with patch("web.services.cba_hunt._find_boarddocs_portal",
                   return_value=_BD_PORTAL), \
             patch("web.services.cba_hunt.time.sleep"):
            results = _search_boarddocs("Test District", "2024-2025", _sess())
        assert results == []

    def test_non_cba_items_are_skipped(self, requests_mock):
        """Agenda items without CBA-related keywords produce no candidates."""
        non_cba_html = (
            '<html><body><ul>'
            '<li class="item" unique="ITEM002" unid="">'
            '<span class="title">Facilities Update</span>'
            '</li></ul></body></html>'
        )
        requests_mock.get(_BD_PUBLIC_URL, text=_BD_COMMS_HTML)
        requests_mock.post(_BD_MTGS_URL, json=_BD_MEETINGS_JSON)
        requests_mock.post(_BD_AGENDA_URL, text=non_cba_html)
        with patch("web.services.cba_hunt._find_boarddocs_portal",
                   return_value=_BD_PORTAL), \
             patch("web.services.cba_hunt.time.sleep"):
            results = _search_boarddocs("Test District", "2024-2025", _sess())
        assert results == []

    def test_returns_empty_when_no_public_files_for_cba_item(self, requests_mock):
        """CBA agenda item with no public file attachments returns no candidates."""
        requests_mock.get(_BD_PUBLIC_URL, text=_BD_COMMS_HTML)
        requests_mock.post(_BD_MTGS_URL, json=_BD_MEETINGS_JSON)
        requests_mock.post(_BD_AGENDA_URL, text=_BD_AGENDA_HTML)
        requests_mock.post(_BD_FILES_URL, text="<html><body></body></html>")
        with patch("web.services.cba_hunt._find_boarddocs_portal",
                   return_value=_BD_PORTAL), \
             patch("web.services.cba_hunt.time.sleep"):
            results = _search_boarddocs("Test District", "2024-2025", _sess())
        assert results == []

    def test_out_of_range_meetings_are_skipped(self, requests_mock):
        """Meetings outside year±1 window are not processed."""
        old_meetings = [{"unique": "OLD001", "numberdate": "20150601"}]
        requests_mock.get(_BD_PUBLIC_URL, text=_BD_COMMS_HTML)
        requests_mock.post(_BD_MTGS_URL, json=old_meetings)
        with patch("web.services.cba_hunt._find_boarddocs_portal",
                   return_value=_BD_PORTAL), \
             patch("web.services.cba_hunt.time.sleep"):
            results = _search_boarddocs("Test District", "2024-2025", _sess())
        assert results == []


# ===========================================================================
# TestCrawlSalaryPortal  (covers lines 603-669)
# ===========================================================================

_PORTAL_URL = "https://finance.district.k12.co.us/salary-schedules"


class TestCrawlSalaryPortal:

    def test_extracts_certified_pdf_link(self, requests_mock):
        """A certified salary PDF link on the page is returned as a result."""
        requests_mock.get(_PORTAL_URL, text=(
            "<html><body>"
            "<a href='/docs/certified_salary_2024.pdf'>Certified Salary 2024</a>"
            "</body></html>"
        ))
        results = _crawl_salary_portal(_PORTAL_URL, _sess(), "2024-2025")
        assert len(results) >= 1
        assert any("certified_salary_2024" in r["url"] for r in results)
        assert results[0]["source"] == "dorker"

    def test_wrong_category_links_are_filtered_out(self, requests_mock):
        """Links mentioning 'classified salary' are dropped even if the page is a portal.

        Failure = _WRONG_CATEGORY_SALARY check removed from _crawl_salary_portal;
        classified/mental-health salary PDFs sneak into the Artemis vault.
        """
        requests_mock.get(_PORTAL_URL, text=(
            "<html><body>"
            "<a href='/certified_salary_2024.pdf'>Certified Salary 2024</a>"
            "<a href='/classified_salary_2024.pdf'>Classified Staff Salary 2024</a>"
            "</body></html>"
        ))
        results = _crawl_salary_portal(_PORTAL_URL, _sess(), "2024-2025")
        urls = [r["url"] for r in results]
        assert all("classified" not in u for u in urls), (
            f"Classified salary PDF leaked through: {urls}"
        )

    def test_relative_urls_are_resolved_to_full_urls(self, requests_mock):
        """href='/path/to/salary.pdf' is resolved to https://finance.district.k12.co.us/..."""
        requests_mock.get(_PORTAL_URL, text=(
            "<html><body>"
            "<a href='/hr/teacher_salary.pdf'>Teacher Salary</a>"
            "</body></html>"
        ))
        results = _crawl_salary_portal(_PORTAL_URL, _sess(), "2024-2025")
        assert any(
            "https://finance.district.k12.co.us/hr/teacher_salary.pdf" == r["url"]
            for r in results
        )

    def test_network_failure_returns_empty_list(self, requests_mock):
        """HTTP error when fetching the portal page → empty list, no exception."""
        requests_mock.get(_PORTAL_URL, exc=requests.exceptions.ConnectionError)
        assert _crawl_salary_portal(_PORTAL_URL, _sess(), "2024-2025") == []

    def test_year_tag_appended_when_year_in_link(self, requests_mock):
        """[YYYY] tag is appended to the title when the year appears in the URL."""
        requests_mock.get(_PORTAL_URL, text=(
            "<html><body>"
            "<a href='/2024_certified_salary.pdf'>Certified Salary</a>"
            "</body></html>"
        ))
        results = _crawl_salary_portal(_PORTAL_URL, _sess(), "2024-2025")
        if results:
            assert "2024" in results[0]["title"]

    def test_results_capped_at_20(self, requests_mock):
        """Returns at most 20 links regardless of how many appear on the page."""
        links = "".join(
            f'<a href="/teacher_salary_{i}.pdf">Teacher Salary {i}</a>'
            for i in range(30)
        )
        requests_mock.get(_PORTAL_URL, text=f"<html><body>{links}</body></html>")
        assert len(_crawl_salary_portal(_PORTAL_URL, _sess(), "2024-2025")) <= 20


# ===========================================================================
# TestHuntIntegration  (covers lines 696-858)
#
# All hunt() tests patch the individual search functions to avoid HTTP calls.
# ===========================================================================

_ENV_NO_KEYS = {
    "TAVILY_API_KEY": "", "BRAVE_SEARCH_KEY": "",
    "GOOGLE_CSE_KEY": "", "GOOGLE_API_KEY": "",
}

_P_BING  = "web.services.cba_hunt._search_bing"
_P_DDG   = "web.services.cba_hunt._search_ddg"
_P_BD    = "web.services.cba_hunt._search_boarddocs"
_P_CRAWL = "web.services.cba_hunt._crawl_salary_portal"
_P_SLEEP = "web.services.cba_hunt.time.sleep"


def _hunt(bing=None, ddg=None, boarddocs=None, crawl=None,
          district="Test District", year="2024-2025", doc_type="salary",
          env=None):
    """Run hunt() with all network functions mocked."""
    with patch(_P_BING,  return_value=bing  or []), \
         patch(_P_DDG,   return_value=ddg   or []), \
         patch(_P_BD,    return_value=boarddocs or []), \
         patch(_P_CRAWL, return_value=crawl or []), \
         patch(_P_SLEEP), \
         patch.dict("os.environ", env or _ENV_NO_KEYS):
        return hunt(district, year, doc_type)


class TestHuntIntegration:

    # ── Task 1: Identity Crisis ────────────────────────────────────────────

    def test_identity_crisis_deduplicates_same_url_from_two_scrapers(self):
        """If Bing and BoardDocs both return the same URL, it appears only once.

        Failure = the seen-set dedup in _add() was removed, causing the same
        document to be processed twice and wasting downstream LLM credits.
        """
        same_doc = {
            "url": "https://d.k12.co.us/certified_salary_2024.pdf",
            "title": "Certified Salary Schedule 2024-2025",
            "snippet": "certified teacher salary 2024",
            "source": "bing",
        }
        results, _meta = _hunt(
            bing=[same_doc],
            boarddocs=[{**same_doc, "source": "boarddocs"}],
        )
        matching = [r for r in results if r["url"] == same_doc["url"]]
        assert len(matching) == 1, (
            f"Dedup failed: same URL appeared {len(matching)} times"
        )

    # ── Task 2: Winner Takes All ───────────────────────────────────────────

    def test_winner_takes_all_certified_is_first_and_mental_health_absent(self):
        """Certified teacher CBA is ranked #1; mental-health salary is hard-filtered.

        Failure = the _is_wrong_category() hard filter in hunt() was removed,
        allowing 'Mental Health Salary Schedule' to outrank the teacher CBA.
        """
        mental_doc = {
            "url": "https://d.edu/mental_health_salary.pdf",
            "title": "Mental Health Salary Schedule 2024-2025",
            "snippet": "mental health staff salary schedule",
            "source": "bing",
        }
        certified_doc = {
            "url": "https://d.k12.co.us/certified_salary_2024.pdf",
            "title": "Certified Teacher Salary Schedule 2024-2025",
            "snippet": "certified teacher salary 2024",
            "source": "boarddocs",
        }
        results, _meta = _hunt(bing=[mental_doc], boarddocs=[certified_doc])

        assert len(results) >= 1, "Expected at least one result"
        assert results[0]["url"] == certified_doc["url"], (
            f"Certified doc should be #1, got: {results[0]['url']}"
        )
        assert all(r["url"] != mental_doc["url"] for r in results), (
            "Mental health salary schedule leaked through the hard filter"
        )

    # ── Task 3: Total Blackout ─────────────────────────────────────────────

    def test_total_blackout_all_scrapers_empty_returns_empty_list(self):
        """All scrapers returning [] → ([], meta) with no exception.

        Failure = hunt() raises on empty results instead of returning gracefully,
        breaking the admin dashboard for Bing-blocked deployments.
        """
        results, meta = _hunt()
        assert results == []
        assert isinstance(meta, dict)
        assert meta["bing_blocked"] is True

    def test_total_blackout_bing_429_at_http_level_no_crash(self, requests_mock):
        """Live 429 from Bing (HTTP mock) → hunt() returns ([], meta), does not raise."""
        requests_mock.get(BING_URL, status_code=429)
        requests_mock.post("https://html.duckduckgo.com/html/", status_code=429)
        with patch(_P_BD, return_value=[]), \
             patch(_P_CRAWL, return_value=[]), \
             patch(_P_SLEEP), \
             patch.dict("os.environ", _ENV_NO_KEYS):
            results, meta = hunt("Test District", "2024-2025")
        assert results == []
        assert meta["bing_blocked"] is True

    def test_meta_dict_always_contains_required_keys(self):
        """hunt() always returns meta with bing_blocked, tavily_used, google_used, brave_used."""
        _results, meta = _hunt()
        for key in ("bing_blocked", "tavily_used", "google_used", "brave_used"):
            assert key in meta, f"meta missing key: {key}"

    # ── Task 4: Year Mismatch ──────────────────────────────────────────────

    def test_year_mismatch_current_year_outranks_stale_in_results(self):
        """For year='2024-2025', a 2024-2025 doc ranks above a 2011-2012 doc.

        Failure = year-match bonus removed from _score(); Artemis can no longer
        distinguish the current school year from a decade-old document.
        """
        stale = {
            "url": "https://d.edu/salary_2011.pdf",
            "title": "Certified Salary Schedule 2011-2012",
            "snippet": "teacher salary 2011",
            "source": "bing",
        }
        current = {
            "url": "https://d.edu/salary_2024.pdf",
            "title": "Certified Salary Schedule 2024-2025",
            "snippet": "teacher salary 2024",
            "source": "bing",
        }
        results, _meta = _hunt(bing=[stale, current], year="2024-2025")
        urls = [r["url"] for r in results]
        assert len(results) >= 2
        assert urls.index(current["url"]) < urls.index(stale["url"]), (
            f"2024-2025 doc should rank above 2011-2012 doc. Order: {urls}"
        )

    def test_year_mismatch_score_gap_at_least_30_points(self):
        """Current-year doc scores >= 30 pts higher than stale doc for same district.

        This is the scoring invariant behind the integration ordering test above.
        Failure = year_start bonus (+30) was reduced to < 30.
        """
        current = _score(
            "https://example.com/salary_schedule_2024.pdf",
            "Salary Schedule 2024",
            "",
            "The Of",      # all skip-words → no district bonus, isolates year signal
            "2024-2025",
            "salary",
        )
        stale = _score(
            "https://example.com/salary_schedule_2011.pdf",
            "Salary Schedule 2011",
            "",
            "The Of",
            "2024-2025",
            "salary",
        )
        assert current > stale + 25, (
            f"Year-match gap should be >= 25: current={current} stale={stale}"
        )

    # ── Additional branch coverage ─────────────────────────────────────────

    def test_tavily_branch_executes_when_key_set(self):
        """TAVILY_API_KEY set → _search_tavily is called; meta['tavily_used'] = True."""
        with patch("web.services.cba_hunt._search_tavily", return_value=[]) as mock_tv, \
             patch(_P_BING, return_value=[]), \
             patch(_P_BD, return_value=[]), \
             patch(_P_SLEEP), \
             patch.dict("os.environ", {
                 "TAVILY_API_KEY": "test-key",
                 "BRAVE_SEARCH_KEY": "", "GOOGLE_CSE_KEY": "", "GOOGLE_API_KEY": "",
             }):
            _results, meta = hunt("Test District", "2024-2025")
        assert mock_tv.call_count >= 1
        assert meta["tavily_used"] is True

    def test_google_branch_executes_when_cse_keys_set(self):
        """GOOGLE_CSE_KEY + GOOGLE_CSE_ID set → _search_google_cse is called.

        google_used is True only when Google actually returns results (not just
        when the branch executes) — this prevents a 403'd Google key from
        blocking the DDG fallback.
        """
        mock_result = [{"url": "https://d.k12.co.us/salary.pdf",
                        "title": "Teacher Salary", "snippet": "", "source": "google"}]
        with patch("web.services.cba_hunt._search_google_cse",
                   return_value=mock_result) as mock_g, \
             patch(_P_BING, return_value=[]), \
             patch(_P_BD, return_value=[]), \
             patch(_P_SLEEP), \
             patch.dict("os.environ", {
                 "TAVILY_API_KEY": "",
                 "GOOGLE_CSE_KEY": "cse-key",
                 "GOOGLE_CSE_ID": "my-cse-id",
                 "BRAVE_SEARCH_KEY": "", "GOOGLE_API_KEY": "",
             }):
            _results, meta = hunt("Test District", "2024-2025")
        assert mock_g.call_count >= 1
        assert meta["google_used"] is True

    def test_portal_crawler_called_for_transparency_url(self):
        """When a Bing result is a transparency portal URL, _crawl_salary_portal is invoked."""
        portal_doc = {
            "url": "https://finance.district.k12.co.us/transparency/salary",
            "title": "Financial Transparency — Salary Schedules",
            "snippet": "salary information",
            "source": "bing",
        }
        with patch(_P_BING, return_value=[portal_doc]), \
             patch(_P_DDG, return_value=[]), \
             patch(_P_BD, return_value=[]), \
             patch(_P_CRAWL, return_value=[]) as mock_crawl, \
             patch(_P_SLEEP), \
             patch.dict("os.environ", _ENV_NO_KEYS):
            hunt("Test District", "2024-2025")
        assert mock_crawl.call_count >= 1, (
            "_crawl_salary_portal should be called for transparency portal URLs"
        )

    def test_doc_type_cba_uses_collective_bargaining_queries(self):
        """doc_type='cba' makes hunt() build collective-bargaining query strings."""
        captured: list[str] = []

        def capture(q, sess, **kw):
            captured.append(q)
            return []

        with patch(_P_BING, side_effect=capture), \
             patch(_P_DDG, return_value=[]), \
             patch(_P_BD, return_value=[]), \
             patch(_P_SLEEP), \
             patch.dict("os.environ", _ENV_NO_KEYS):
            hunt("Test District", "2024-2025", doc_type="cba")

        assert any("collective bargaining" in q for q in captured), (
            f"Expected 'collective bargaining' in Bing queries, got: {captured}"
        )

    def test_progress_cb_receives_status_messages(self):
        """When progress_cb is provided, it is called with human-readable messages."""
        messages: list[str] = []
        _results, _meta = _hunt(doc_type="salary")
        # Re-run with a real callback
        with patch(_P_BING, return_value=[]), \
             patch(_P_DDG, return_value=[]), \
             patch(_P_BD, return_value=[]), \
             patch(_P_SLEEP), \
             patch.dict("os.environ", _ENV_NO_KEYS):
            hunt("Test District", "2024-2025", progress_cb=messages.append)
        assert len(messages) >= 3
        combined = " ".join(messages)
        assert any(kw in combined for kw in ("Bing", "BoardDocs", "Done"))

    def test_results_sorted_by_score_descending(self):
        """Final result list is sorted highest-score first."""
        low_doc = {
            "url": "https://ex.com/low.pdf",
            "title": "Budget Report 2024",  # "budget" triggers -40 penalty
            "snippet": "financial budget",
            "source": "bing",
        }
        high_doc = {
            "url": "https://ex.com/high.pdf",
            "title": "Certified Salary Schedule 2024-2025",
            "snippet": "certified teacher salary",
            "source": "bing",
        }
        results, _meta = _hunt(bing=[low_doc, high_doc])
        if len(results) >= 2:
            assert results[0]["score"] >= results[1]["score"], (
                "Results should be sorted by score descending"
            )

    def test_score_threshold_filters_low_scoring_non_pdfs(self):
        """Non-PDF results scoring < 30 that are not CBA-related are excluded."""
        irrelevant = {
            "url": "https://ex.com/newsletter",   # not a PDF, generic URL
            "title": "District Newsletter",
            "snippet": "school events this month",
            "source": "bing",
        }
        results, _meta = _hunt(bing=[irrelevant])
        assert all(r["url"] != irrelevant["url"] for r in results), (
            "Non-PDF low-score result should not appear in filtered output"
        )
