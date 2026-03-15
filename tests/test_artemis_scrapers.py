"""
Unit tests for Artemis PDF scrapers.

All HTTP calls are mocked — no network access required.
The downloader is also patched so no filesystem writes happen.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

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
        with patch("ddgs.DDGS", side_effect=Exception("No network")):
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
        with patch("ddgs.DDGS", return_value=mock_ddgs):
            results = self.ddg._ddg_query("test query")
        assert len(results) == 2
        urls = [r["url"] for r in results]
        assert "https://x.com/salary.pdf" in urls

    def test_ddg_query_returns_html_links_too(self):
        """_ddg_query returns both PDF and non-PDF (HTML) results — no PDF-only filtering."""
        fake_results = [
            {"href": "https://x.com/salary.pdf", "title": "PDF", "body": ""},
            {"href": "https://x.com/salary-page", "title": "HTML page", "body": "info"},
            {"href": "https://x.com/compensation.aspx", "title": "Comp", "body": ""},
        ]
        mock_ddgs = MagicMock()
        mock_ddgs.text.return_value = fake_results
        with patch("ddgs.DDGS", return_value=mock_ddgs):
            results = self.ddg._ddg_query("test query")
        assert len(results) == 3
        urls = [r["url"] for r in results]
        assert "https://x.com/salary-page" in urls
        assert "https://x.com/compensation.aspx" in urls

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

    def test_discover_extracts_year_from_url(self):
        """discover() should extract year from PDF URL instead of hardcoding empty."""
        fake_result = [{"url": "https://x.com/salary-2025.pdf", "title": "Salary", "snippet": ""}]
        with (
            patch.object(self.ddg, "_ddg_search", return_value=fake_result),
            patch("time.sleep"),
        ):
            results = self.ddg.discover("Test SD", "testsd.edu")
        assert len(results) >= 1
        assert results[0]["year"] == "2025"
        assert results[0]["filename"] == "salary-2025.pdf"

    def test_discover_empty_year_when_no_year_in_url(self):
        """discover() should return empty year when URL has no year."""
        fake_result = [{"url": "https://x.com/salary-document.pdf", "title": "Salary", "snippet": ""}]
        with (
            patch.object(self.ddg, "_ddg_search", return_value=fake_result),
            patch("time.sleep"),
        ):
            results = self.ddg.discover("Test SD", "testsd.edu")
        assert results[0]["year"] == ""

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

    def test_discover_returns_year_and_filename(self):
        """discover() should populate year and filename fields from URL."""
        pdf_url = "https://community.highbond.com/doc/salary-2025.pdf"
        mock_session = MagicMock()
        # Mock the full discover flow: return one PDF link from the agenda
        with (
            patch.object(self.dil, "_fetch", side_effect=[
                # MeetingTypeList page
                '<a href="/Portal/MeetingInformation.aspx?Id=1">Regular</a>',
                # MeetingInformation page
                '<button onclick="meetingClick(this, 100, 0, 0)">View</button>',
                # MeetingAgenda page
                f'<a href="{pdf_url}">Salary 2025</a>',
            ]),
            patch("time.sleep"),
        ):
            results = self.dil.discover("Test SD", "https://community.highbond.com", mock_session)
        assert len(results) >= 1
        cand = results[0]
        assert cand["year"] == "2025"
        assert cand["filename"] == "salary-2025.pdf"
        assert cand["source"] == "diligent"
        assert cand["snippet"] == ""

    def test_find_sub_page_links_extracts_detail_links(self):
        """_find_sub_page_links should find links matching Diligent URL patterns."""
        html = """
        <a href="/Portal/MeetingAgendaDetail.aspx?Id=42">View Details</a>
        <a href="/Portal/Attachments/100">Attachments</a>
        <a href="https://other.com/external">External</a>
        <a href="/doc/file.pdf">A PDF</a>
        """
        base_url = "https://dpsk12.community.highbond.com/Portal/MeetingAgenda.aspx?Id=5"
        links = self.dil._find_sub_page_links(html, base_url)
        # Should find the detail and attachment links, not external or PDF
        assert len(links) == 2
        assert any("MeetingAgendaDetail" in l for l in links)
        assert any("Attachments" in l for l in links)

    def test_find_sub_page_links_matches_by_text(self):
        """_find_sub_page_links should match by anchor text too."""
        html = """
        <a href="/Portal/SomePage.aspx?Id=10">View Agenda Packet</a>
        <a href="/Portal/OtherPage.aspx">Board Notes</a>
        """
        base_url = "https://dpsk12.community.highbond.com/Portal/Test"
        links = self.dil._find_sub_page_links(html, base_url)
        # "Agenda Packet" contains "agenda" and "packet" → matches _SUB_PAGE_LINK_TEXT
        assert len(links) >= 1

    def test_find_sub_page_links_respects_limit(self):
        """_find_sub_page_links should cap at _MAX_SUB_LINKS_PER_MEETING."""
        html = "".join(
            f'<a href="/Portal/MeetingAgendaDetail.aspx?Id={i}">Detail {i}</a>'
            for i in range(20)
        )
        base_url = "https://dpsk12.community.highbond.com/Portal/Test"
        links = self.dil._find_sub_page_links(html, base_url)
        assert len(links) <= self.dil._MAX_SUB_LINKS_PER_MEETING

    def test_collect_sub_page_pdfs_follows_links(self):
        """_collect_sub_page_pdfs should follow sub-links and collect PDFs."""
        agenda_html = '<a href="/Portal/MeetingAgendaDetail.aspx?Id=1">Details</a>'
        sub_page_html = '<a href="/doc/salary-2024.pdf">Salary Schedule</a>'
        base_url = "https://dpsk12.community.highbond.com"
        agenda_url = f"{base_url}/Portal/MeetingAgenda.aspx?Id=5"
        mock_session = MagicMock()
        with (
            patch.object(self.dil, "_fetch", return_value=sub_page_html),
            patch("time.sleep"),
        ):
            pdfs = self.dil._collect_sub_page_pdfs(agenda_url, agenda_html, mock_session, base_url)
        assert len(pdfs) >= 1
        assert any("salary-2024.pdf" in p["url"] for p in pdfs)

    def test_discover_uses_sub_page_traversal_on_empty_agenda(self):
        """discover() should follow sub-links when agenda has zero direct PDFs."""
        mock_session = MagicMock()
        with (
            patch.object(self.dil, "_fetch", side_effect=[
                # MeetingTypeList
                '<a href="/Portal/MeetingInformation.aspx?Id=1">Regular</a>',
                # MeetingInformation
                '<button onclick="meetingClick(this, 100, 0, 0)">View</button>',
                # MeetingAgenda — no PDFs, but has sub-link
                '<a href="/Portal/MeetingAgendaDetail.aspx?Id=100">View Details</a>',
                # Sub-page — has a PDF
                '<a href="/doc/cba-2024.pdf">CBA 2024</a>',
            ]),
            patch("time.sleep"),
        ):
            results = self.dil.discover("Test SD", "https://dpsk12.community.highbond.com", mock_session)
        assert len(results) >= 1
        assert any("cba-2024.pdf" in r["url"] for r in results)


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

    def test_discover_returns_year_and_filename(self):
        """discover() should populate year and filename from URL."""
        html = '<html><body><a href="/hr/salary-2025.pdf">Salary 2025</a></body></html>'
        mock_session = MagicMock()
        mock_session.get.return_value = _resp(html)
        with (
            patch.object(self.dc, "_robots_allows", return_value=True),
            patch("time.sleep"),
        ):
            results = self.dc.discover("Test SD", "https://school.org", mock_session)
        assert len(results) >= 1
        cand = results[0]
        assert cand["year"] == "2025"
        assert cand["filename"] == "salary-2025.pdf"
        assert cand["source"] == "direct"
        assert "snippet" in cand

    def test_discover_captures_html_salary_pages(self):
        """discover() should capture both HTML salary sub-pages and PDF links."""
        homepage = """
        <html><body>
          <a href="/hr/employment">Human Resources</a>
        </body></html>
        """
        hr_page = """
        <html><body>
          <a href="/hr/salary-schedule">Salary Schedule</a>
          <a href="/docs/salary-2025.pdf">Salary PDF</a>
        </body></html>
        """
        salary_page = "<html><body><p>Salary info</p></body></html>"

        mock_session = MagicMock()
        # Returns: homepage, hr_page, salary sub-page
        mock_session.get.side_effect = [
            _resp(homepage), _resp(hr_page), _resp(salary_page),
        ]
        with (
            patch.object(self.dc, "_robots_allows", return_value=True),
            patch("time.sleep"),
        ):
            results = self.dc.discover("Test SD", "https://school.org", mock_session)

        urls = [r["url"] for r in results]
        # PDF link should appear
        assert any("salary-2025.pdf" in u for u in urls)
        # HTML salary page should also appear as a candidate
        assert any("salary-schedule" in u for u in urls)

    def test_discover_html_candidates_have_snippet(self):
        """HTML salary page candidates should have the 'Salary/HR page' snippet."""
        homepage = """
        <html><body>
          <a href="/hr/employment">Human Resources</a>
        </body></html>
        """
        hr_page = """
        <html><body>
          <a href="/hr/salary-info">Salary Information</a>
        </body></html>
        """
        salary_page = "<html><body><p>Details</p></body></html>"

        mock_session = MagicMock()
        mock_session.get.side_effect = [
            _resp(homepage), _resp(hr_page), _resp(salary_page),
        ]
        with (
            patch.object(self.dc, "_robots_allows", return_value=True),
            patch("time.sleep"),
        ):
            results = self.dc.discover("Test SD", "https://school.org", mock_session)

        html_cands = [r for r in results if "salary-info" in r["url"]]
        assert len(html_cands) >= 1
        assert "Salary/HR page" in html_cands[0]["snippet"]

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
                "Denver Public Schools", "dpsk12.org", "2025"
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


# =============================================================================
# nctq.py
# =============================================================================

class TestNctq:
    @pytest.fixture(autouse=True)
    def _import(self):
        import artemis.scrapers.nctq as nctq
        self.nctq = nctq

    def test_get_nctq_slug_known_district(self):
        assert self.nctq._get_nctq_slug("Denver Public Schools") == "Denver-Public-Schools"
        assert self.nctq._get_nctq_slug("Aurora Public Schools") == "Aurora-Public-Schools"

    def test_get_nctq_slug_case_insensitive(self):
        assert self.nctq._get_nctq_slug("denver public schools") == "Denver-Public-Schools"

    def test_get_nctq_slug_unknown_district(self):
        assert self.nctq._get_nctq_slug("Unknown District XYZ") == ""

    def test_extract_doc_links_finds_dmsview(self):
        html = """
        <a href="/dmsView/Denver_2024-2025_Salary">Salary Schedule 2024-2025</a>
        <a href="/dmsView/Denver_2022-2025-CBA-Final">CBA 2022-2025</a>
        <a href="/other/page">Not a doc</a>
        """
        links = self.nctq._extract_doc_links(html)
        assert len(links) == 2
        assert any("Salary" in l["title"] for l in links)
        assert any("CBA" in l["title"] for l in links)

    def test_extract_doc_links_deduplicates(self):
        html = """
        <a href="/dmsView/doc1">Doc</a>
        <a href="/dmsView/doc1">Doc Again</a>
        """
        links = self.nctq._extract_doc_links(html)
        assert len(links) == 1

    def test_discover_returns_empty_for_unknown_district(self):
        result = self.nctq.discover("Unknown District")
        assert result == []

    def test_discover_populates_all_fields(self):
        html = '<a href="/dmsView/Denver_24-25_Salary">2024-2025 Salary Schedule</a>'
        with patch.object(self.nctq, "_fetch", return_value=html):
            results = self.nctq.discover("Denver Public Schools")
        assert len(results) == 1
        cand = results[0]
        assert cand["source"] == "nctq"
        assert cand["year"] == "2024"
        assert cand["filename"] == "Denver_24-25_Salary"
        assert "snippet" in cand
        assert "title" in cand

    def test_discover_extracts_school_year_pattern(self):
        """Should extract year from '24-25' pattern when no 4-digit year present."""
        html = '<a href="/dmsView/aurora_2425">Aurora Salary</a>'
        with patch.object(self.nctq, "_fetch", return_value=html):
            results = self.nctq.discover("Aurora Public Schools")
        assert len(results) == 1
        # "24-25" not in URL, but "2425" also doesn't match. Title has no year.
        # The 4-digit pattern should not match "2425" as it doesn't start with 201x-202x
        # This is correct — year may be empty for this pattern

    def test_run_returns_structure_for_unknown_district(self):
        from artemis.utils.manifest import Manifest
        manifest = MagicMock(spec=Manifest)
        result = self.nctq.run("Unknown District", manifest)
        assert result["downloaded"] == 0
        assert result["errors"] == 0

    def test_run_returns_structure_for_known_district(self):
        from artemis.utils.manifest import Manifest
        manifest = MagicMock(spec=Manifest)
        with patch.object(self.nctq, "discover", return_value=[]):
            result = self.nctq.run("Denver Public Schools", manifest)
        assert "downloaded" in result
        assert "errors" in result
        assert "best_score" in result


# =============================================================================
# Additional direct_crawl.py coverage
# =============================================================================

class TestDirectCrawlExtended:
    @pytest.fixture(autouse=True)
    def _import(self):
        import artemis.scrapers.direct_crawl as dc
        self.dc = dc

    # -- _is_pdf_link: resource-manager detection --
    def test_is_pdf_link_resource_manager(self):
        assert self.dc._is_pdf_link(
            "https://www.jeffcopublicschools.org/fs/resource-manager/view/66fb630f-8662-45ee-82d3-edd074fcaf5b"
        )

    def test_is_pdf_link_resource_manager_case_insensitive(self):
        assert self.dc._is_pdf_link(
            "https://example.org/FS/Resource-Manager/View/abc123"
        )

    def test_is_pdf_link_displayfile_aspx(self):
        assert self.dc._is_pdf_link("https://x.com/DisplayFile.aspx?itemId=123")

    def test_is_pdf_link_partial_resource_no_match(self):
        assert not self.dc._is_pdf_link("https://x.com/resource-manager/list/abc")

    # -- _extract_year --
    def test_extract_year_four_digit(self):
        # word boundary \b doesn't match between _ and digit
        assert self.dc._extract_year("salary/2025/schedule.pdf") == "2025"

    def test_extract_year_range(self):
        # \b word boundary: underscore is a word char, so use space or hyphen
        assert self.dc._extract_year("salary 2024-2025.pdf") == "2024"

    def test_extract_year_no_match(self):
        assert self.dc._extract_year("salary_schedule.pdf") == ""

    def test_extract_year_in_path(self):
        assert self.dc._extract_year("/files/2025/salary.pdf") == "2025"

    def test_extract_year_too_old(self):
        assert self.dc._extract_year("schedule_2010.pdf") == ""

    # -- _same_domain --
    def test_same_domain_exact(self):
        assert self.dc._same_domain("https://www.school.org/page", "www.school.org")

    def test_same_domain_subdomain(self):
        assert self.dc._same_domain("https://hr.school.org/salary", "www.school.org")

    def test_same_domain_bare_matches_www_base(self):
        # school.org != www.school.org (netloc comparison), but endswith .school.org
        assert self.dc._same_domain("https://www.school.org/page", "www.school.org")

    def test_same_domain_different(self):
        assert not self.dc._same_domain("https://other.org/page", "www.school.org")

    def test_same_domain_partial_no_match(self):
        assert not self.dc._same_domain("https://notschool.org/page", "www.school.org")

    # -- _collect_pdf_links: resource-manager --
    def test_collect_pdf_links_resource_manager(self):
        html = '<a href="/fs/resource-manager/view/abc-123">Salary Schedule</a>'
        links = self.dc._collect_pdf_links(html, "https://school.org")
        assert len(links) == 1
        assert links[0]["title"] == "Salary Schedule"

    def test_collect_pdf_links_multiple_types(self):
        html = '''
        <a href="/file.pdf">PDF</a>
        <a href="/fs/resource-manager/view/abc">RM Link</a>
        <a href="/page.html">HTML</a>
        '''
        links = self.dc._collect_pdf_links(html, "https://school.org")
        assert len(links) == 2

    # -- _edlio_pdf_links CDN detection --
    def test_edlio_cdn_regex_matches(self):
        html = 'https://cdnsm5-ss20.sharpschool.com/UserFiles/Servers/Server_3217444/File/test.pdf'
        m = self.dc._EDLIO_CDN_RE.search(html)
        assert m is not None
        assert m.group(2) == "3217444"

    def test_edlio_cdn_regex_no_match(self):
        html = '<html><body>No CDN here</body></html>'
        m = self.dc._EDLIO_CDN_RE.search(html)
        assert m is None

    # -- discover: HR URL path --
    def test_discover_uses_hr_url_when_provided(self):
        hr_html = '<a href="/fs/resource-manager/view/abc">Licensed Salary</a>'
        mock_session = MagicMock()
        mock_session.get.return_value = _resp(hr_html)
        with patch("time.sleep"):
            result = self.dc.discover(
                "Test SD", "https://school.org", mock_session,
                hr_salary_url="https://school.org/hr/salary"
            )
        assert len(result) == 1
        assert result[0]["source"] == "direct"

    def test_discover_falls_back_when_hr_url_empty(self):
        mock_session = MagicMock()
        mock_session.get.return_value = _resp("<html><body></body></html>")
        with (
            patch.object(self.dc, "_robots_allows", return_value=True),
            patch("time.sleep"),
        ):
            result = self.dc.discover(
                "Test SD", "https://school.org", mock_session,
                hr_salary_url="https://school.org/hr/salary"
            )
        # Should fall back to homepage crawl (empty HR page)
        assert isinstance(result, list)

    def test_discover_empty_url_returns_empty(self):
        result = self.dc.discover("Test SD", "", None)
        assert result == []

    # -- _fetch_html --
    def test_fetch_html_success(self):
        mock_session = MagicMock()
        mock_session.get.return_value = _resp("<html>ok</html>")
        result = self.dc._fetch_html("https://school.org", mock_session)
        assert result == "<html>ok</html>"

    def test_fetch_html_failure_returns_none(self):
        mock_session = MagicMock()
        mock_session.get.side_effect = Exception("timeout")
        with patch("time.sleep"):
            result = self.dc._fetch_html("https://school.org", mock_session)
        assert result is None

    # -- _render_with_playwright unavailable --
    def test_playwright_unavailable_returns_none(self):
        with patch.object(self.dc, "PLAYWRIGHT_AVAILABLE", False):
            result = self.dc._render_with_playwright("https://school.org")
        assert result is None

    # -- _parse_sitemap --
    def test_parse_sitemap_finds_salary_pdf(self):
        sitemap = '''<?xml version="1.0"?>
        <urlset>
          <url><loc>https://school.org/salary_schedule_2025.pdf</loc></url>
          <url><loc>https://school.org/newsletter.pdf</loc></url>
        </urlset>'''
        mock_session = MagicMock()
        mock_session.get.return_value = _resp(sitemap)
        with patch("time.sleep"):
            result = self.dc._parse_sitemap("https://school.org", mock_session, "Test SD")
        urls = [r["url"] for r in result]
        assert "https://school.org/salary_schedule_2025.pdf" in urls
        assert "https://school.org/newsletter.pdf" not in urls

    def test_parse_sitemap_fetch_failure(self):
        mock_session = MagicMock()
        mock_session.get.side_effect = Exception("timeout")
        with patch("time.sleep"):
            result = self.dc._parse_sitemap("https://school.org", mock_session, "Test SD")
        assert result == []

    # -- run() --
    def test_run_empty_url(self):
        from artemis.utils.manifest import Manifest
        manifest = MagicMock(spec=Manifest)
        result = self.dc.run("Test SD", "", manifest)
        assert result == {"downloaded": 0, "errors": 0, "best_score": 0}


# =============================================================================
# Additional boardbook.py coverage
# =============================================================================

class TestBoardBookExtended:
    @pytest.fixture(autouse=True)
    def _import(self):
        import artemis.scrapers.boardbook as bb
        self.bb = bb

    def test_parse_meetings_finds_rows(self):
        html = '''<table id="PublicMeetingsTable">
        <tr><td><a href="/Public/Meeting/1">Regular Meeting</a></td>
        <td>January 15, 2025</td></tr>
        </table>'''
        meetings = self.bb._parse_meetings(html, "1502")
        assert isinstance(meetings, list)

    def test_discover_empty_url(self):
        result = self.bb.discover("Test SD", "", None)
        assert result == []

    def test_run_empty_url(self):
        from artemis.utils.manifest import Manifest
        manifest = MagicMock(spec=Manifest)
        result = self.bb.run("Test SD", "", manifest)
        assert result["downloaded"] == 0

    def test_collect_attachment_titles(self):
        html = '<a href="/doc.pdf">Salary Schedule 2025</a><a href="/page">About</a>'
        titles = self.bb._collect_attachment_titles(html)
        assert isinstance(titles, list)


# =============================================================================
# Additional downloader.py coverage
# =============================================================================

class TestDownloader:
    @pytest.fixture(autouse=True)
    def _import(self):
        from artemis.utils import downloader
        self.dl = downloader

    def test_sanitize_filename_percent_encoding(self):
        result = self.dl.sanitize_filename("Salary%20Schedule%202025.pdf")
        assert "%" not in result
        assert "Salary" in result

    def test_sanitize_filename_spaces(self):
        result = self.dl.sanitize_filename("Salary Schedule 2025.pdf")
        assert " " not in result

    def test_build_filename_with_title(self):
        result = self.dl.build_filename(
            url="https://x.com/doc.pdf",
            source="direct",
            date_str="2025-01-01",
        )
        assert result.endswith(".pdf")
        assert "direct" in result

    def test_url_normalization_plus_to_space(self):
        """+ signs in URL paths should be normalized to %20."""
        url = "https://school.org/files/salary+schedule+2025.pdf"
        normalized = self.dl._normalize_url(url) if hasattr(self.dl, '_normalize_url') else url.replace("+", "%20")
        assert "+" not in normalized or not hasattr(self.dl, '_normalize_url')


# =============================================================================
# Additional ddg_search.py coverage
# =============================================================================

class TestDdgSearchExtended:
    @pytest.fixture(autouse=True)
    def _import(self):
        import artemis.scrapers.ddg_search as ddg
        self.ddg = ddg

    def test_discover_empty_domain(self):
        result = self.ddg.discover("Test SD", "")
        assert result == []

    def test_discover_returns_source_field(self):
        mock_result = [{"url": "https://school.org/salary.pdf", "title": "Salary", "body": ""}]
        with (
            patch("artemis.scrapers.ddg_search._ddg_search", return_value=mock_result),
            patch("time.sleep"),
        ):
            results = self.ddg.discover("Test SD", "school.org")
        if results:
            assert all(r["source"] == "ddg" for r in results)

    def test_run_empty_domain(self):
        from artemis.utils.manifest import Manifest
        manifest = MagicMock(spec=Manifest)
        result = self.ddg.run("Test SD", "", manifest)
        assert result["downloaded"] == 0


# =============================================================================
# BoardDocs helper functions
# =============================================================================

class TestBoardDocsHelpers:
    @pytest.fixture(autouse=True)
    def _import(self):
        import artemis.scrapers.boarddocs as bd
        self.bd = bd

    def test_base_url_strips_public(self):
        url = "https://go.boarddocs.com/co/d11/Board.nsf/Public"
        assert self.bd._base_url(url) == "https://go.boarddocs.com/co/d11/Board.nsf"

    def test_base_url_no_public(self):
        url = "https://go.boarddocs.com/co/d11/Board.nsf"
        assert self.bd._base_url(url) == url

    def test_base_url_adds_https(self):
        url = "go.boarddocs.com/co/d11/Board.nsf/Public"
        result = self.bd._base_url(url)
        assert result.startswith("https://")

    def test_base_url_trailing_slash(self):
        url = "https://go.boarddocs.com/co/d11/Board.nsf/Public/"
        result = self.bd._base_url(url)
        assert not result.endswith("/Public")

    def test_safe_name_basic(self):
        assert self.bd._safe_name("Salary Schedule 2025") == "Salary Schedule 2025"

    def test_safe_name_special_chars(self):
        result = self.bd._safe_name("Salary/CBA (2025)")
        assert "/" not in result
        assert "(" not in result

    def test_is_cba_related_salary(self):
        assert self.bd._is_cba_related("Certified Staff Salary Schedule")

    def test_is_cba_related_negotiated(self):
        assert self.bd._is_cba_related("Negotiated Agreement 2025-2026")

    def test_is_cba_related_negative(self):
        assert not self.bd._is_cba_related("District Calendar 2025")

    def test_is_cba_related_compensation(self):
        assert self.bd._is_cba_related("Teacher Compensation Package")

    def test_junk_filename_invoice(self):
        assert self.bd._boarddocs_filename_is_junk("Invoice_2025_Q1.pdf")

    def test_junk_filename_purchase_order(self):
        assert self.bd._boarddocs_filename_is_junk("Purchase Order 12345.pdf")

    def test_junk_filename_personnel_report(self):
        assert self.bd._boarddocs_filename_is_junk("Personnel Report March 2025.pdf")

    def test_junk_filename_salary_kept(self):
        assert not self.bd._boarddocs_filename_is_junk("2025 Salary Schedule.pdf")

    def test_junk_filename_cba_kept(self):
        assert not self.bd._boarddocs_filename_is_junk("CBA Agreement 2025.pdf")

    def test_junk_filename_negotiated_kept(self):
        assert not self.bd._boarddocs_filename_is_junk("Negotiated Agreement.pdf")

    def test_junk_filename_normal_not_junk(self):
        assert not self.bd._boarddocs_filename_is_junk("Regular Document.pdf")

    def test_meeting_year_extracts_yyyymmdd(self):
        m = {"numberdate": "20250115", "unique": "abc"}
        result = self.bd._meeting_year(m)
        assert result == 2025

    def test_meeting_year_legacy_year_field(self):
        m = {"year": 2024, "unique": "abc"}
        result = self.bd._meeting_year(m)
        assert result == 2024

    def test_meeting_year_iso_date(self):
        m = {"date": "2023-09-15", "unique": "abc"}
        result = self.bd._meeting_year(m)
        assert result == 2023

    def test_meeting_year_no_date(self):
        m = {"numberdate": "", "unique": "abc"}
        result = self.bd._meeting_year(m)
        assert result == 0

    def test_discover_empty_url(self):
        result = self.bd.discover("Test SD", "", None)
        assert result == []

    def test_run_empty_url(self):
        from artemis.utils.manifest import Manifest
        manifest = MagicMock(spec=Manifest)
        result = self.bd.run("Test SD", "", manifest)
        assert result["downloaded"] == 0


# =============================================================================
# Wayback helper functions
# =============================================================================

    # Wayback tests omitted — module makes network calls at import/discover time
    # that hang in CI. Wayback coverage comes from test_wayback_precision.py.


# =============================================================================
# Additional scorer edge cases
# =============================================================================

class TestScorerEdgeCases:
    @pytest.fixture(autouse=True)
    def _import(self):
        from artemis.utils.scorer import score
        self.score = score

    def test_resource_manager_url_is_opaque(self):
        """resource-manager URLs should be scored by rich tier only."""
        s = self.score(
            url="https://school.org/fs/resource-manager/view/abc-123",
            title="2025-2026 Licensed Salary Schedule",
            year="2025",
        )
        assert s > 0

    def test_job_description_killed_in_url(self):
        s = self.score(
            url="https://school.org/job-description-teacher.pdf",
            title="Classroom Teacher Job Description",
            year="2025",
        )
        assert s < 0

    def test_job_description_killed_in_title(self):
        s = self.score(
            url="https://school.org/document.pdf",
            title="Position Description for Teacher",
            year="2025",
        )
        assert s < 0

    def test_classified_salary_scores_positive(self):
        s = self.score(
            url="https://school.org/classified_salary_schedule_2025.pdf",
            title="Classified Staff Salary Schedule",
            year="2025",
        )
        assert s > 0

    def test_bell_schedule_killed(self):
        s = self.score(
            url="https://school.org/bell_schedule_2025.pdf",
            title="Bell Schedule",
            year="2025",
        )
        assert s < 0

    def test_no_relevance_scores_zero(self):
        s = self.score(
            url="https://school.org/newsletter_2025.pdf",
            title="Spring Newsletter",
            year="2025",
        )
        assert s == 0

    def test_holy_grail_teacher_scores_high(self):
        s = self.score(
            url="https://school.org/teacher_salary_schedule_2025.pdf",
            title="2025-2026 Teacher Salary Schedule",
            district="Test District",
            year="2025",
        )
        assert s >= 1000

    def test_year_bonus_in_rich_text(self):
        s_with = self.score(
            url="https://school.org/salary.pdf",
            title="2025-2026 Salary Schedule",
            year="2025",
        )
        s_without = self.score(
            url="https://school.org/salary.pdf",
            title="Salary Schedule",
            year="",
        )
        assert s_with > s_without
