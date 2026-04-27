"""Pure-helper tests for `artemis.scrapers.boardbook`.

Mocks `requests.Session` so no live HTTP is performed.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from artemis.scrapers import boardbook as bb


# ── _parse_org_id ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("url,expected", [
    ("https://meetings.boardbook.org/Public/Organization/1502", "1502"),
    ("https://meetings.boardbook.org/Public/Organization/123/extra", "123"),
    ("https://meetings.boardbook.org/Public/Other/1502", ""),
    ("", ""),
])
def test_parse_org_id(url, expected):
    assert bb._parse_org_id(url) == expected


# ── _fetch ─────────────────────────────────────────────────────────────────

def test_fetch_returns_text_on_200():
    sess = MagicMock()
    resp = MagicMock()
    resp.text = "<html>OK</html>"
    resp.raise_for_status = MagicMock()
    sess.get.return_value = resp
    assert bb._fetch("https://x.example", sess) == "<html>OK</html>"


def test_fetch_returns_none_after_retries():
    sess = MagicMock()
    sess.get.side_effect = Exception("boom")
    with patch("artemis.scrapers.boardbook.time.sleep"):
        assert bb._fetch("https://x.example", sess, retries=2) is None
    assert sess.get.call_count == 3  # initial + 2 retries


def test_fetch_succeeds_on_retry():
    sess = MagicMock()
    good = MagicMock()
    good.text = "<html>OK</html>"
    good.raise_for_status = MagicMock()
    sess.get.side_effect = [Exception("transient"), good]
    with patch("artemis.scrapers.boardbook.time.sleep"):
        assert bb._fetch("https://x.example", sess, retries=2) == "<html>OK</html>"


# ── _parse_meetings ────────────────────────────────────────────────────────

def test_parse_meetings_main_table_path(monkeypatch):
    """Meetings table with proper structure → returns parsed meetings."""
    # Make TARGET_YEARS include 2025 so the year filter doesn't drop it
    monkeypatch.setattr(bb, "TARGET_YEARS", [2024, 2025, 2026])
    html = '''
    <html><body>
      <table id="PublicMeetingsTable">
        <tr><th>Date</th></tr>
        <tr>
          <td>February 26, 2025 at 4:00 PM - Regular Meeting</td>
          <td><a href="/Public/Agenda/1502?meeting=99001">Agenda</a></td>
        </tr>
        <tr>
          <td>March 18, 2024 - Special</td>
          <td><a href="/Public/Agenda/1502?meeting=99002">Agenda</a></td>
        </tr>
      </table>
    </body></html>
    '''
    meetings = bb._parse_meetings(html, "1502")
    assert len(meetings) == 2
    assert meetings[0].meeting_id == "99001"
    assert meetings[0].year == "2025"
    assert meetings[1].meeting_id == "99002"


def test_parse_meetings_filters_out_of_target_years(monkeypatch):
    monkeypatch.setattr(bb, "TARGET_YEARS", [2025, 2026])
    html = '''
    <table id="PublicMeetingsTable">
      <tr><td>February 26, 2018</td><td><a href="/Public/Agenda/1502?meeting=10001">a</a></td></tr>
      <tr><td>February 26, 2025</td><td><a href="/Public/Agenda/1502?meeting=10002">b</a></td></tr>
    </table>
    '''
    meetings = bb._parse_meetings(html, "1502")
    # 2018 is filtered, only 2025 survives
    assert len(meetings) == 1
    assert meetings[0].meeting_id == "10002"


def test_parse_meetings_falls_back_to_agenda_links_when_no_table():
    html = '''
    <html><body>
      <div>
        <a href="/Public/Agenda/1502?meeting=99001">Meeting A</a>
        <a href="/Public/Agenda/1502?meeting=99002">Meeting B</a>
      </div>
    </body></html>
    '''
    meetings = bb._parse_meetings(html, "1502")
    assert len(meetings) == 2
    assert {m.meeting_id for m in meetings} == {"99001", "99002"}


def test_parse_meetings_dedupes():
    html = '''<a href="/Public/Agenda/1502?meeting=99001">a</a>
              <a href="/Public/Agenda/1502?meeting=99001">b</a>'''
    assert len(bb._parse_meetings(html, "1502")) == 1


def test_parse_meetings_caps_at_max(monkeypatch):
    monkeypatch.setattr(bb, "_MAX_MEETINGS", 3)
    monkeypatch.setattr(bb, "TARGET_YEARS", [2024, 2025])
    rows = "\n".join(
        f'<tr><td>February 26, 2025</td><td><a href="/Public/Agenda/1502?meeting={i}">a</a></td></tr>'
        for i in range(10)
    )
    html = f'<table id="PublicMeetingsTable">{rows}</table>'
    meetings = bb._parse_meetings(html, "1502")
    assert len(meetings) == 3


# ── _collect_attachment_titles ─────────────────────────────────────────────

def test_collect_attachment_titles_from_doc_links():
    html = '''
    <a href="/Documents/FileViewer/abc">Salary Schedule 2025-26</a>
    <a href="/somepage.pdf">CBA Final.pdf</a>
    <a href="/Documents/Document/x">Personnel Report</a>
    <a href="/random-page">Random</a>
    '''
    titles = bb._collect_attachment_titles(html)
    assert "Salary Schedule 2025-26" in titles
    assert "CBA Final.pdf" in titles
    # non-document link not collected
    assert "Random" not in titles


def test_collect_attachment_titles_from_attachment_class_container():
    """Method 2: any container whose class contains 'attachment' contributes
    its anchors as titles, regardless of href content. Regression guard for
    the BS4 class-as-string vs class-as-list normalization."""
    html = '''
    <div class="attachment-row">
      <a href="/safe-path">Master Agreement 2024</a>
    </div>
    '''
    titles = bb._collect_attachment_titles(html)
    assert "Master Agreement 2024" in titles


def test_collect_attachment_titles_from_salary_signals():
    """Strong signals like 'salary schedule' in any text node should be collected."""
    html = '''
    <td>Discussion of teacher salary schedule for 2025-26</td>
    <td>Routine business unrelated</td>
    <li>Ratification of the Negotiated Agreement</li>
    '''
    titles = bb._collect_attachment_titles(html)
    assert any("salary schedule" in t.lower() for t in titles)
    assert any("negotiated" in t.lower() for t in titles)
    assert not any("routine business" in t.lower() for t in titles)


def test_collect_attachment_titles_dedupes():
    html = '''
    <a href="/Documents/F1">Same Title</a>
    <a href="/Documents/F2">Same Title</a>
    '''
    titles = bb._collect_attachment_titles(html)
    assert titles.count("Same Title") == 1


def test_collect_attachment_titles_empty_when_no_matches():
    html = "<html><body><p>Nothing here</p></body></html>"
    assert bb._collect_attachment_titles(html) == []


# ── discover ───────────────────────────────────────────────────────────────

def test_discover_returns_empty_for_blank_url():
    assert bb.discover("DistA", "") == []


def test_discover_returns_empty_when_no_org_id_in_url():
    """URLs lacking /Organization/{id} → log + empty."""
    assert bb.discover("DistA", "https://meetings.boardbook.org/foo") == []


def test_discover_returns_empty_when_org_page_fetch_fails():
    """If we can't fetch the org page, no candidates."""
    with patch("artemis.scrapers.boardbook._fetch", return_value=None):
        result = bb.discover(
            "DistA",
            "https://meetings.boardbook.org/Public/Organization/1502",
        )
    assert result == []


def test_discover_full_flow_returns_candidates(monkeypatch):
    monkeypatch.setattr(bb, "TARGET_YEARS", [2025, 2026])
    monkeypatch.setattr(bb, "DIRECT_DELAY_S", 0)

    org_html = '''
    <table id="PublicMeetingsTable">
      <tr>
        <td>February 26, 2025</td>
        <td><a href="/Public/Agenda/1502?meeting=99001">Agenda</a></td>
      </tr>
    </table>
    '''
    agenda_html = '<a href="/Documents/FileViewer/x">Salary Schedule 2025-26</a>'

    def _fake_fetch(url, sess, **kwargs):
        if "Organization" in url:
            return org_html
        if "Agenda" in url:
            return agenda_html
        return None

    with patch("artemis.scrapers.boardbook._fetch", side_effect=_fake_fetch):
        candidates = bb.discover(
            "DistA",
            "https://meetings.boardbook.org/Public/Organization/1502",
        )
    assert len(candidates) == 1
    c = candidates[0]
    assert c["source"] == "boardbook"
    assert "DownloadAgenda/1502" in c["url"]
    assert "meeting=99001" in c["url"]
    assert "Salary Schedule" in c["title"]


def test_discover_skips_meetings_without_titles(monkeypatch):
    """Meetings whose agenda has no salary-relevant titles are not emitted."""
    monkeypatch.setattr(bb, "TARGET_YEARS", [2025, 2026])
    monkeypatch.setattr(bb, "DIRECT_DELAY_S", 0)

    org_html = '''
    <table id="PublicMeetingsTable">
      <tr>
        <td>February 26, 2025</td>
        <td><a href="/Public/Agenda/1502?meeting=99001">Agenda</a></td>
      </tr>
    </table>
    '''
    boring_html = '<p>Just some random meeting minutes.</p>'

    def _fake_fetch(url, sess, **kwargs):
        if "Organization" in url:
            return org_html
        return boring_html

    with patch("artemis.scrapers.boardbook._fetch", side_effect=_fake_fetch):
        result = bb.discover(
            "DistA",
            "https://meetings.boardbook.org/Public/Organization/1502",
        )
    assert result == []
