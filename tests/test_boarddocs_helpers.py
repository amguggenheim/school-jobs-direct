"""Pure-helper tests for `artemis.scrapers.boarddocs`.

Targets URL normalization, filename junk detection, year parsing, and the
HTML/JSON parsers for committees / meetings / agenda items / files. We
mock `requests.Session.get`/`post` so no live HTTP runs.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from artemis.scrapers import boarddocs as bd


# ── _base_url ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("input_url,expected", [
    ("https://go.boarddocs.com/co/d11/Board.nsf/Public",
     "https://go.boarddocs.com/co/d11/Board.nsf"),
    ("https://go.boarddocs.com/co/d11/Board.nsf/Public/",
     "https://go.boarddocs.com/co/d11/Board.nsf"),
    ("https://go.boarddocs.com/co/d11/Board.nsf",
     "https://go.boarddocs.com/co/d11/Board.nsf"),
    # Auto-prepend https
    ("go.boarddocs.com/co/d11/Board.nsf/Public",
     "https://go.boarddocs.com/co/d11/Board.nsf"),
])
def test_base_url(input_url, expected):
    assert bd._base_url(input_url) == expected


# ── _safe_name ─────────────────────────────────────────────────────────────

def test_safe_name_keeps_alnum_space_dash_underscore():
    assert bd._safe_name("Adams 12 - 5_Star") == "Adams 12 - 5_Star"


def test_safe_name_replaces_other_chars_with_underscore():
    assert bd._safe_name("Adams/12$") == "Adams_12_"


# ── _is_cba_related ────────────────────────────────────────────────────────

def test_is_cba_related_matches_keywords(monkeypatch):
    monkeypatch.setattr(bd, "AGENDA_KEYWORDS", ("salary", "negotiated"))
    assert bd._is_cba_related("Teacher Salary Schedule") is True
    assert bd._is_cba_related("Negotiated Agreement Renewal") is True
    assert bd._is_cba_related("Building Maintenance Report") is False


# ── _boarddocs_filename_is_junk ────────────────────────────────────────────

@pytest.mark.parametrize("name,expected", [
    ("personnel report Q3.pdf", True),
    ("invoice_2025.pdf", True),
    ("bond contract A.pdf", True),
    ("Salary Schedule 2025-26.pdf", False),
    ("CBA 2024-2027.pdf", False),
    ("certified staff salary schedule.pdf", False),
    ("Random meeting minutes.pdf", False),
    # Keep wins over junk: junk pattern present + keep pattern present
    ("personnel report - salary appendix.pdf", False),
])
def test_boarddocs_filename_is_junk(name, expected):
    assert bd._boarddocs_filename_is_junk(name) is expected


# ── _meeting_year ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("meeting,expected", [
    # 2026 numberdate
    ({"numberdate": "20250611"}, 2025),
    # legacy explicit year
    ({"year": 2024}, 2024),
    ({"year": "2023"}, 2023),
    # legacy ISO
    ({"date": "2019-09-24"}, 2019),
    # legacy US slash
    ({"meeting_date": "9/24/2019"}, 2019),
    # missing data
    ({}, 0),
    # Bogus year string
    ({"year": "not-a-number"}, 0),
    # numberdate must be exactly 8 digits
    ({"numberdate": "2025"}, 0),
])
def test_meeting_year(meeting, expected):
    assert bd._meeting_year(meeting) == expected


# ── _get_committees ────────────────────────────────────────────────────────

def _mock_session_get(html_by_url: dict[str, tuple[int, str]]):
    sess = MagicMock()

    def _get(url, **kwargs):
        status, body = html_by_url.get(url, (404, ""))
        resp = MagicMock()
        resp.status_code = status
        resp.text = body
        resp.raise_for_status = MagicMock(
            side_effect=Exception("HTTP %d" % status) if status >= 400 else None
        )
        return resp

    sess.get.side_effect = _get
    return sess


def test_get_committees_parses_committeeid_anchors():
    base = "https://go.boarddocs.com/co/d11/Board.nsf"
    html = '''<html><body>
      <a committeeid="AB1MAN5A1234" href="#">Main Board</a>
      <a committeeid="AB1MAN5A5678">Curriculum</a>
      <a href="#">No committee id</a>
    </body></html>'''
    sess = _mock_session_get({f"{base}/Public": (200, html)})
    result = bd._get_committees(base, sess)
    assert len(result) == 2
    assert result[0] == {"id": "AB1MAN5A1234", "name": "Main Board"}
    assert result[1] == {"id": "AB1MAN5A5678", "name": "Curriculum"}


def test_get_committees_dedupes():
    base = "https://x.example/Board.nsf"
    html = '''<a committeeid="DUP1234567">A</a>
              <a committeeid="DUP1234567">B</a>'''
    sess = _mock_session_get({f"{base}/Public": (200, html)})
    result = bd._get_committees(base, sess)
    assert len(result) == 1


def test_get_committees_falls_back_to_option_tags():
    base = "https://x.example/Board.nsf"
    # No committeeid anchors — only <option>
    html = '''<select>
      <option value="OPTAB123456">Main</option>
      <option value="">Choose…</option>
      <option value="short">Short</option>
    </select>'''
    sess = _mock_session_get({f"{base}/Public": (200, html)})
    result = bd._get_committees(base, sess)
    # 'short' is too short to be valid (needs len>=8); empty is skipped
    assert len(result) == 1
    assert result[0]["id"] == "OPTAB123456"


def test_get_committees_retries_base_url_on_404():
    base = "https://x.example/Board.nsf"
    html = '<a committeeid="OK1234567">Main</a>'
    sess = _mock_session_get({
        f"{base}/Public": (404, ""),
        base: (200, html),
    })
    result = bd._get_committees(base, sess)
    assert result and result[0]["id"] == "OK1234567"


def test_get_committees_returns_empty_when_all_fail():
    base = "https://x.example/Board.nsf"
    sess = _mock_session_get({})  # everything 404s
    assert bd._get_committees(base, sess) == []


# ── _get_meetings ──────────────────────────────────────────────────────────

def _mock_post(response_kwargs: dict):
    """Build a session where .post returns a single canned response."""
    sess = MagicMock()
    resp = MagicMock()
    resp.status_code = response_kwargs.get("status", 200)
    resp.text = response_kwargs.get("text", "")
    resp.content = response_kwargs.get("content", resp.text.encode("utf-8"))
    resp.headers = response_kwargs.get("headers", {})
    resp.json.return_value = response_kwargs.get("json", [])
    resp.raise_for_status = MagicMock()
    if response_kwargs.get("status", 200) >= 400:
        resp.raise_for_status.side_effect = Exception("HTTP error")
    sess.post.return_value = resp
    return sess


def test_get_meetings_returns_filtered_dicts():
    sess = _mock_post({
        "text": '[{"unique": "M1", "name": "May"}, {"unid": "U2", "name": "June"}, "junk"]',
        "json": [
            {"unique": "M1", "name": "May"},
            {"unid": "U2", "name": "June"},
            "junk",  # Should be filtered out
        ],
    })
    result = bd._get_meetings("https://x.example/Board.nsf", "C1", sess)
    assert len(result) == 2


def test_get_meetings_returns_empty_on_html_response():
    sess = _mock_post({"text": "<html>Error</html>", "json": []})
    assert bd._get_meetings("https://x.example/Board.nsf", "C1", sess) == []


def test_get_meetings_returns_empty_on_html_content_type():
    sess = _mock_post({
        "text": '[]',
        "headers": {"Content-Type": "text/html; charset=utf-8"},
    })
    assert bd._get_meetings("https://x.example/Board.nsf", "C1", sess) == []


def test_get_meetings_returns_empty_on_empty_body():
    sess = _mock_post({"text": "", "content": b""})
    assert bd._get_meetings("https://x.example/Board.nsf", "C1", sess) == []


def test_get_meetings_returns_empty_on_non_list_json():
    sess = _mock_post({"text": '{"error": "x"}', "json": {"error": "x"}})
    assert bd._get_meetings("https://x.example/Board.nsf", "C1", sess) == []


def test_get_meetings_returns_empty_on_request_failure():
    sess = MagicMock()
    sess.post.side_effect = Exception("network down")
    assert bd._get_meetings("https://x.example/Board.nsf", "C1", sess) == []


# ── _get_agenda_items ──────────────────────────────────────────────────────

def test_get_agenda_items_parses_li_item():
    html = '''<ul>
      <li class="item" unique="I1" unid="U1"><span class="title">Salary Discussion</span></li>
      <li class="item" unique="I2" unid="U2"><span class="title">Custodian Contracts</span></li>
      <li class="item"><span class="title">Skipped (no unique)</span></li>
    </ul>'''
    sess = _mock_post({"text": html, "content": html.encode("utf-8")})
    result = bd._get_agenda_items("https://x.example/Board.nsf", "M1", "C1", sess)
    assert len(result) == 2
    assert result[0] == {"unique": "I1", "unid": "U1", "title": "Salary Discussion"}


def test_get_agenda_items_returns_empty_on_empty_body():
    sess = _mock_post({"text": "", "content": b""})
    assert bd._get_agenda_items("https://x.example/Board.nsf", "M1", "C1", sess) == []


def test_get_agenda_items_returns_empty_on_request_failure():
    sess = MagicMock()
    sess.post.side_effect = Exception("boom")
    assert bd._get_agenda_items("https://x.example/Board.nsf", "M1", "C1", sess) == []


# ── _get_item_files ────────────────────────────────────────────────────────

def test_get_item_files_extracts_pdf_links_with_unid():
    html = '''<div>
      <a href="/files/ABCDEF0123456789ABCDEF0123456789/$file/Salary 2025.pdf">Salary 2025.pdf</a>
      <a href="https://elsewhere.com/doc.pdf">External</a>
      <a href="/agenda/page.html">Skip</a>
    </div>'''
    sess = _mock_post({"text": html, "content": html.encode("utf-8")})
    result = bd._get_item_files("https://x.example/Board.nsf", "I1", sess)
    assert len(result) == 2
    salary = next(r for r in result if "Salary" in r["filename"])
    # absolute URL prepended
    assert salary["url"].startswith("https://go.boarddocs.com/")
    # 32-char UNID extracted
    assert salary["unid"] == "ABCDEF0123456789ABCDEF0123456789"
    # External direct link kept
    external = next(r for r in result if r["url"].endswith("doc.pdf"))
    assert external["unid"] == ""


def test_get_item_files_returns_empty_on_failure():
    sess = MagicMock()
    sess.post.side_effect = Exception("nope")
    assert bd._get_item_files("https://x.example/Board.nsf", "I1", sess) == []
