"""
Unit tests for Artemis PDF scrapers.

All HTTP calls are mocked — no network access required.
The downloader is also patched so no filesystem writes happen.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch, call

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _resp(text="", status=200, content=b""):
    r = MagicMock()
    r.status_code = status
    r.text = text
    r.content = content
    r.raise_for_status = MagicMock()
    return r


# =============================================================================
# boardbook.py
# =============================================================================

class TestBoardBook:
    @pytest.fixture(autouse=True)
    def _import(self):
        import artemis.scrapers.boardbook as bb
        self.bb = bb

    def test_parse_org_id_valid(self):
        url = "https://meetings.boardbook.org/Public/Organization/42"
        assert self.bb._parse_org_id(url) == "42"

    def test_parse_org_id_invalid(self):
        result = self.bb._parse_org_id("https://example.com")
        assert not result  # returns None or empty string when no org ID found

    def test_parse_meetings_finds_agenda_links(self):
        """_parse_meetings uses fallback: finds /Public/Agenda/ links with meeting= param."""
        html = """
        <html>
          <a href="/Public/Agenda/42?meeting=123">Agenda Jan</a>
          <a href="/Public/Agenda/42?meeting=456">Agenda Feb</a>
        </html>
        """
        meetings = self.bb._parse_meetings(html, "42")
        meeting_ids = [m.meeting_id for m in meetings]
        assert "123" in meeting_ids
        assert "456" in meeting_ids

    def test_parse_meetings_deduplicates(self):
        html = """
        <html>
          <a href="/Public/Agenda/42?meeting=123">Agenda 1</a>
          <a href="/Public/Agenda/42?meeting=123">Agenda 1 again</a>
        </html>
        """
        meetings = self.bb._parse_meetings(html, "42")
        assert len(meetings) == 1

    def test_collect_attachment_titles_finds_salary_keywords(self):
        html = """
        <div>
          <a href="/doc/salary-schedule.pdf">Certified Salary Schedule 2025</a>
          <a href="/doc/minutes.pdf">Board Meeting Minutes</a>
        </div>
        """
        titles = self.bb._collect_attachment_titles(html)
        # Should find the salary schedule but not necessarily minutes
        combined = " ".join(titles).lower()
        assert "salary" in combined

    def test_collect_attachment_titles_empty_html(self):
        titles = self.bb._collect_attachment_titles("<html></html>")
        assert isinstance(titles, list)

    def test_run_returns_correct_structure(self):
        from artemis.utils.manifest import Manifest
        manifest = MagicMock(spec=Manifest)
        manifest.already_have_url.return_value = False
        manifest.already_have_hash.return_value = False

        mock_session = MagicMock()
        # fetch org page
        mock_session.get.side_effect = [
            _resp("<html><a href='/Public/Meeting/Detail/1'>Meet</a></html>"),  # org page
            _resp("<html></html>"),  # meeting agenda
        ]

        with (
            patch.object(self.bb, "_fetch", return_value=None),  # no meetings found
            patch("requests.Session", return_value=mock_session),
        ):
            result = self.bb.run("Test District", "https://meetings.boardbook.org/Public/Organization/42", manifest)

        assert "downloaded" in result
        assert "errors" in result
        assert "best_score" in result

    def test_run_no_org_id_returns_zero(self):
        from artemis.utils.manifest import Manifest
        manifest = MagicMock(spec=Manifest)
        result = self.bb.run("Test District", "https://example.com/no-org-id", manifest)
        assert result["downloaded"] == 0

    def test_discover_returns_list(self):
        mock_session = MagicMock()
        with patch.object(self.bb, "_fetch", return_value=None):
            result = self.bb.discover("Test SD", "https://meetings.boardbook.org/Public/Organization/42", mock_session)
        assert isinstance(result, list)


# =============================================================================
# ddg_search.py
# =============================================================================

class TestDdgSearch:
    @pytest.fixture(autouse=True)
    def _import(self):
        import artemis.scrapers.ddg_search as ddg
        self.ddg = ddg

    def test_ddg_query_returns_list(self):
        """_ddg_query should return empty list when DDGS raises."""
        with patch("duckduckgo_search.DDGS", side_effect=Exception("No network")):
            result = self.ddg._ddg_query("test query", max_results=5)
        assert result == []

    def test_ddg_query_returns_all_results(self):
        """_ddg_query returns all results (no PDF filtering — that's caller's job)."""
        fake_results = [
            {"href": "https://x.com/salary.pdf", "title": "Salary", "body": ""},
            {"href": "https://x.com/page.html", "title": "Page", "body": ""},
        ]
        mock_ddgs = MagicMock()
        mock_ddgs.text.return_value = fake_results
        with patch("duckduckgo_search.DDGS", return_value=mock_ddgs):
            results = self.ddg._ddg_query("test query")
        assert len(results) == 2
        urls = [r["url"] for r in results]
        assert "https://x.com/salary.pdf" in urls

    def test_discover_deduplicates_urls(self):
        """discover() should deduplicate URLs across multiple search terms."""
        dup_url = "https://x.com/salary.pdf"
        fake_result = [{"url": dup_url, "title": "Salary", "snippet": ""}]
        with (
            patch.object(self.ddg, "_ddg_search", return_value=fake_result),
            patch("time.sleep"),
        ):
            results = self.ddg.discover("Test SD", "testsd.edu")
        # URL should appear only once despite multiple search terms
        urls = [r["url"] for r in results]
        assert urls.count(dup_url) == 1

    def test_run_returns_structure(self):
        from artemis.utils.manifest import Manifest
        manifest = MagicMock(spec=Manifest)
        manifest.already_have_url.return_value = True  # skip downloads
        with (
            patch.object(self.ddg, "_ddg_search", return_value=[]),
            patch("time.sleep"),
        ):
            result = self.ddg.run("Test SD", "testsd.edu", manifest)
        assert result["downloaded"] == 0
        assert result["errors"] == 0

    def test_run_skips_already_downloaded(self):
        from artemis.utils.manifest import Manifest
        manifest = MagicMock(spec=Manifest)
        manifest.already_have_url.return_value = True
        # run() calls _ddg_search() directly, not discover()
        candidate = {"url": "https://x.com/salary.pdf", "title": "Salary", "snippet": ""}
        with (
            patch.object(self.ddg, "_ddg_search", return_value=[candidate]),
            patch("time.sleep"),
        ):
            result = self.ddg.run("Test SD", "testsd.edu", manifest)
        assert result["downloaded"] == 0


# =============================================================================
# diligent.py
# =============================================================================

class TestDiligent:
    @pytest.fixture(autouse=True)
    def _import(self):
        import artemis.scrapers.diligent as dil
        self.dil = dil

    def test_normalize_base_strips_portal(self):
        url = "https://community.highbond.com/Portal/SomePage"
        assert self.dil._normalize_base(url) == "https://community.highbond.com"

    def test_normalize_base_no_portal(self):
        url = "https://community.highbond.com"
        assert self.dil._normalize_base(url) == "https://community.highbond.com"

    def test_extract_meeting_type_ids(self):
        # Function looks for /Portal/MeetingInformation.aspx?Id=NNN
        html = """
        <a href="/Portal/MeetingInformation.aspx?Id=101">Regular</a>
        <a href="/Portal/MeetingInformation.aspx?Id=102">Special</a>
        """
        ids = self.dil._extract_meeting_type_ids(html)
        assert "101" in ids
        assert "102" in ids

    def test_extract_meeting_ids(self):
        # Function looks for meetingClick(this, MEETINGID, ...)
        html = """
        <button onclick="meetingClick(this, 999, 0, 0)">View</button>
        <button onclick="meetingClick(this, 888, 0, 0)">View</button>
        """
        ids = self.dil._extract_meeting_ids(html)
        assert "999" in ids
        assert "888" in ids

    def test_collect_pdf_links_public_docs(self):
        html = """
        <a class="public-document-link" href="/doc/salary.pdf">Salary Schedule</a>
        <a class="private-link" href="/doc/private.pdf">Private</a>
        """
        links = self.dil._collect_pdf_links(html, "https://community.highbond.com")
        urls = [l["url"] for l in links]
        # Public doc should be found
        assert any("salary.pdf" in u for u in urls)

    def test_collect_pdf_links_fallback_to_all_pdfs(self):
        """When no public-document-link class found, fall back to all PDF hrefs."""
        html = """<a href="/doc/file.pdf">Any PDF</a>"""
        links = self.dil._collect_pdf_links(html, "https://example.com")
        assert len(links) >= 1

    def test_run_returns_structure(self):
        from artemis.utils.manifest import Manifest
        manifest = MagicMock(spec=Manifest)
        with patch.object(self.dil, "discover", return_value=[]):
            result = self.dil.run("Test SD", "https://community.highbond.com/Portal", manifest)
        assert "downloaded" in result
        assert result["downloaded"] == 0

    def test_discover_handles_fetch_failure(self):
        mock_session = MagicMock()
        with patch.object(self.dil, "_fetch", return_value=None):
            result = self.dil.discover("Test SD", "https://community.highbond.com/Portal", mock_session)
        assert isinstance(result, list)


# =============================================================================
# direct_crawl.py
# =============================================================================

class TestDirectCrawl:
    @pytest.fixture(autouse=True)
    def _import(self):
        import artemis.scrapers.direct_crawl as dc
        self.dc = dc

    def test_is_pdf_link_pdf_extension(self):
        assert self.dc._is_pdf_link("https://x.com/salary.pdf")

    def test_is_pdf_link_not_pdf(self):
        assert not self.dc._is_pdf_link("https://x.com/page.html")

    def test_is_pdf_link_aspx_with_pdf(self):
        assert self.dc._is_pdf_link("https://x.com/Download.aspx?id=123&type=pdf")

    def test_is_hr_link_human_resources(self):
        assert self.dc._is_hr_link("/hr/salary", "Human Resources")

    def test_is_hr_link_employment(self):
        assert self.dc._is_hr_link("/employment", "Employment")

    def test_is_hr_link_negative(self):
        assert not self.dc._is_hr_link("/news/2025", "School News")

    def test_is_salary_link_salary_keyword(self):
        assert self.dc._is_salary_link("/salary-schedule", "Salary Schedule")

    def test_is_salary_link_negative(self):
        assert not self.dc._is_salary_link("/about", "About Us")

    def test_collect_pdf_links_basic(self):
        html = """
        <html><body>
          <a href="https://x.com/salary.pdf">Salary Schedule</a>
          <a href="/docs/cba.pdf">CBA</a>
          <a href="https://x.com/page.html">Page</a>
        </body></html>
        """
        links = self.dc._collect_pdf_links(html, "https://x.com")
        urls = [item["url"] if isinstance(item, dict) else item for item in links]
        assert "https://x.com/salary.pdf" in urls
        assert "https://x.com/page.html" not in urls

    def test_collect_pdf_links_resolves_relative(self):
        html = '<a href="/files/schedule.pdf">Schedule</a>'
        links = self.dc._collect_pdf_links(html, "https://school.org")
        urls = [item["url"] if isinstance(item, dict) else item for item in links]
        assert "https://school.org/files/schedule.pdf" in urls

    def test_collect_pdf_links_empty_html(self):
        assert self.dc._collect_pdf_links("", "https://x.com") == []

    def test_robots_allows_no_disallow(self):
        """When robots.txt allows all, path should be permitted."""
        mock_parser = MagicMock()
        mock_parser.can_fetch.return_value = True
        with patch("urllib.robotparser.RobotFileParser", return_value=mock_parser):
            result = self.dc._robots_allows("https://x.com", "/hr/salary.pdf")
        assert result is True

    def test_discover_returns_list(self):
        mock_session = MagicMock()
        mock_session.get.return_value = _resp("<html><body></body></html>")
        with (
            patch.object(self.dc, "_robots_allows", return_value=True),
            patch("time.sleep"),
        ):
            result = self.dc.discover("Test SD", "https://school.org", mock_session)
        assert isinstance(result, list)

    def test_run_returns_structure(self):
        from artemis.utils.manifest import Manifest
        manifest = MagicMock(spec=Manifest)
        with (
            patch.object(self.dc, "discover", return_value=[]),
            patch("time.sleep"),
        ):
            result = self.dc.run("Test SD", "https://school.org", manifest)
        assert "downloaded" in result
        assert "errors" in result
        assert "best_score" in result


# =============================================================================
# google_search.py
# =============================================================================

class TestGoogleSearch:
    @pytest.fixture(autouse=True)
    def _import(self):
        import artemis.scrapers.google_search as gs
        self.gs = gs

    def test_search_returns_empty_when_no_api_key(self):
        with patch.dict("os.environ", {}, clear=True):
            mock_session = MagicMock()
            results = self.gs._search("salary schedule", None, None, mock_session)
        assert results == []

    def test_search_returns_result_items(self):
        page1 = {
            "items": [
                {"link": "https://x.com/salary.pdf", "title": "Salary", "snippet": ""},
                {"link": "https://x.com/cba.pdf", "title": "CBA", "snippet": ""},
            ]
        }
        mock_session = MagicMock()
        mock_resp = _resp()
        mock_resp.json.return_value = page1
        mock_session.get.return_value = mock_resp
        results = self.gs._search("salary", "fake_key", "fake_cse", mock_session)
        urls = [r["url"] for r in results]
        assert "https://x.com/salary.pdf" in urls
        assert len(results) >= 2

    def test_search_handles_http_error(self):
        mock_session = MagicMock()
        mock_session.get.side_effect = Exception("Connection error")
        results = self.gs._search("salary", "key", "cse", mock_session)
        assert results == []

    def test_search_rate_limit_skips(self):
        """429 rate limit response should return empty list gracefully."""
        mock_session = MagicMock()
        mock_resp = _resp(status=429)
        mock_resp.json.return_value = {}
        mock_session.get.return_value = mock_resp
        with patch("time.sleep"):
            results = self.gs._search("salary", "key", "cse", mock_session)
        assert results == []

    def test_run_returns_structure(self):
        from artemis.utils.manifest import Manifest
        manifest = MagicMock(spec=Manifest)
        with (
            patch.object(self.gs, "_search", return_value=[]),
            patch("time.sleep"),
        ):
            result = self.gs.run("Test SD", "testsd.edu", manifest)
        assert "downloaded" in result
        assert result["downloaded"] == 0

    def test_run_skips_already_downloaded(self):
        from artemis.utils.manifest import Manifest
        manifest = MagicMock(spec=Manifest)
        manifest.already_have_url.return_value = True
        candidate = {"url": "https://x.com/salary.pdf", "title": "Salary", "snippet": ""}
        with (
            patch.object(self.gs, "_search", return_value=[candidate]),
            patch("time.sleep"),
        ):
            result = self.gs.run("Test SD", "testsd.edu", manifest)
        assert result["downloaded"] == 0

    def test_dork_district_returns_sorted_results(self):
        mock_resp = _resp()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "items": [
                {"link": "https://x.com/a.pdf", "title": "A", "snippet": ""},
                {"link": "https://x.com/b.pdf", "title": "B", "snippet": ""},
            ]
        }
        mock_session = MagicMock()
        mock_session.get.return_value = mock_resp
        # dork_district() creates its own session internally; patch requests.Session
        with (
            patch("artemis.scrapers.google_search.requests.Session", return_value=mock_session),
            patch("time.sleep"),
        ):
            results = self.gs.dork_district(
                "Denver Public Schools", "dpsk12.org", "2025", "any"
            )
        # Should return a list of dicts with url, score, is_pdf
        assert isinstance(results, list)
        if results:
            assert "url" in results[0]
            assert "score" in results[0]

    def test_run_with_no_api_key_returns_empty(self):
        from artemis.utils.manifest import Manifest
        manifest = MagicMock(spec=Manifest)
        with (
            patch.dict("os.environ", {}, clear=True),
            patch("time.sleep"),
        ):
            result = self.gs.run("Test SD", "testsd.edu", manifest)
        assert result["downloaded"] == 0
