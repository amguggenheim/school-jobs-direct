"""Tests for `artemis.scrapers.union_associations`.

Pure unit tests — never hit the network. We mock `requests.Session.get`
to feed canned HTML, then verify the discovery shape: registry lookup,
PDF link extraction, deduplication, scoring + sort, and graceful
empty/no-match cases.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from artemis.scrapers import union_associations as ua


def _mock_html_resp(html: str = "", status: int = 200, ct: str = "text/html"):
    resp = MagicMock()
    resp.status_code = status
    resp.text = html
    resp.headers = {"Content-Type": ct}
    return resp


# ── _resolve_seeds ────────────────────────────────────────────────────────

def test_resolve_seeds_empty_for_unknown_district():
    assert ua._resolve_seeds("Mars Public Schools") == []


def test_resolve_seeds_empty_for_falsy_input():
    assert ua._resolve_seeds("") == []
    assert ua._resolve_seeds(None) == []


def test_resolve_seeds_exact_match_case_insensitive():
    assert ua._resolve_seeds("aurora public schools") == ["https://auroraea.org/"]
    assert ua._resolve_seeds("Aurora Public Schools") == ["https://auroraea.org/"]


def test_resolve_seeds_substring_match():
    """Caller may pass a shorter form ('Aurora' instead of full canonical)."""
    seeds = ua._resolve_seeds("Aurora")
    assert seeds == ["https://auroraea.org/"]


def test_resolve_seeds_substring_match_other_direction():
    """Caller may pass a longer form than the registry key."""
    # 'Denver Public Schools' is the registry key; pass a superset
    seeds = ua._resolve_seeds("Denver Public Schools (DPS)")
    assert seeds == ["https://denverteachers.org/"]


def test_resolve_seeds_returns_a_copy():
    """Mutating the returned list mustn't corrupt the registry."""
    seeds = ua._resolve_seeds("Aurora Public Schools")
    seeds.append("https://attacker.example/")
    again = ua._resolve_seeds("Aurora Public Schools")
    assert again == ["https://auroraea.org/"]


# ── _extract_pdf_links ────────────────────────────────────────────────────

def test_extract_pdf_links_finds_pdf_anchors():
    html = """
        <html><body>
          <a href="/wp-content/uploads/2024/08/teacher_salary_2024.pdf">Salary 2024</a>
          <a href="https://other.example/cba.pdf">CBA</a>
          <a href="/about">About us</a>
        </body></html>
    """
    out = ua._extract_pdf_links(html, "https://auroraea.org/contracts/")
    urls = sorted(u for u, _ in out)
    assert any(u.endswith("teacher_salary_2024.pdf") for u in urls)
    assert "https://other.example/cba.pdf" in urls
    # Non-PDF links must NOT come through
    assert not any(u.endswith("/about") for u in urls)


def test_extract_pdf_links_resolves_relative_against_base():
    html = '<a href="../uploads/cba.pdf">cba</a>'
    out = ua._extract_pdf_links(html, "https://example.org/contracts/")
    assert out == [("https://example.org/uploads/cba.pdf", "cba")]


def test_extract_pdf_links_includes_wp_uploads_without_pdf_extension():
    """Some WP themes link to a viewer that 302s to the file. Accept any
    /wp-content/uploads/ path so we don't miss those."""
    html = '<a href="/wp-content/uploads/2024/08/cba-viewer">CBA</a>'
    out = ua._extract_pdf_links(html, "https://example.org/")
    assert len(out) == 1
    assert "/wp-content/uploads/2024/08/cba-viewer" in out[0][0]


def test_extract_pdf_links_strips_query_string_for_extension_check():
    """'/foo.pdf?download=1' must still register as a PDF."""
    html = '<a href="/files/cba.pdf?v=2">cba</a>'
    out = ua._extract_pdf_links(html, "https://example.org/")
    assert len(out) == 1


def test_extract_pdf_links_skips_blank_hrefs():
    html = '<a href="">empty</a><a href="   ">whitespace</a><a href="/file.pdf">ok</a>'
    out = ua._extract_pdf_links(html, "https://example.org/")
    assert len(out) == 1


# ── _fetch_html ───────────────────────────────────────────────────────────

def test_fetch_html_returns_text_on_200():
    sess = MagicMock()
    sess.get.return_value = _mock_html_resp("<html>ok</html>")
    assert ua._fetch_html("https://example.org/", sess) == "<html>ok</html>"


def test_fetch_html_returns_none_on_404():
    sess = MagicMock()
    sess.get.return_value = _mock_html_resp("", status=404)
    assert ua._fetch_html("https://example.org/missing", sess) is None


def test_fetch_html_returns_none_on_non_html_content_type():
    sess = MagicMock()
    sess.get.return_value = _mock_html_resp("PDF binary", ct="application/pdf")
    assert ua._fetch_html("https://example.org/cba.pdf", sess) is None


def test_fetch_html_returns_none_on_request_exception():
    sess = MagicMock()
    sess.get.side_effect = Exception("connection refused")
    assert ua._fetch_html("https://example.org/", sess) is None


# ── discover ──────────────────────────────────────────────────────────────

def test_discover_returns_empty_for_unknown_district():
    sess = MagicMock()
    assert ua.discover("Mars Public Schools", sess) == []
    sess.get.assert_not_called()


def test_discover_returns_empty_when_all_pages_fail():
    sess = MagicMock()
    sess.get.return_value = _mock_html_resp("", status=404)
    with patch("artemis.scrapers.union_associations.time.sleep"):
        result = ua.discover("Aurora Public Schools", sess)
    assert result == []


def test_discover_extracts_scores_and_sorts(tmp_path):
    html = """
      <a href="/wp-content/uploads/2024/08/teacher_salary_schedule_2024.pdf">Teacher Salary 2024</a>
      <a href="/wp-content/uploads/2023/08/cba_2023.pdf">CBA 2023</a>
      <a href="/wp-content/uploads/random_doc.pdf">Random</a>
    """
    sess = MagicMock()
    sess.get.return_value = _mock_html_resp(html)
    with patch("artemis.scrapers.union_associations.time.sleep"):
        result = ua.discover("Aurora Public Schools", sess)
    assert len(result) >= 2
    # All sourced from union_associations
    for c in result:
        assert c["source"] == "union_associations"
        assert isinstance(c.get("score"), int)
    # Sorted by score descending
    scores = [c["score"] for c in result]
    assert scores == sorted(scores, reverse=True)


def test_discover_dedupes_links_seen_on_multiple_pages():
    """The same PDF linked from both /contracts and /resources should
    appear only once in the result."""
    html = '<a href="/wp-content/uploads/2024/cba.pdf">CBA</a>'
    sess = MagicMock()
    sess.get.return_value = _mock_html_resp(html)
    with patch("artemis.scrapers.union_associations.time.sleep"):
        result = ua.discover("Aurora Public Schools", sess)
    urls = [c["url"] for c in result]
    assert len(urls) == len(set(urls))


def test_discover_creates_session_when_none_passed():
    """When session=None, discover() should still work (creates its own)."""
    with (
        patch("artemis.scrapers.union_associations.requests.Session") as mock_sess_cls,
        patch("artemis.scrapers.union_associations.time.sleep"),
    ):
        mock_sess = MagicMock()
        mock_sess.get.return_value = _mock_html_resp("", status=404)
        mock_sess_cls.return_value = mock_sess
        ua.discover("Aurora Public Schools", session=None)
    mock_sess_cls.assert_called_once()


def test_discover_caps_at_max_candidates_per_district():
    """Even when the union site links to dozens of PDFs, we cap to keep
    the orchestrator's downstream phase tractable."""
    # 50 PDF links — well over the 25 cap
    links = "".join(f'<a href="/wp-content/uploads/file_{i}.pdf">F{i}</a>' for i in range(50))
    sess = MagicMock()
    sess.get.return_value = _mock_html_resp(f"<html><body>{links}</body></html>")
    with patch("artemis.scrapers.union_associations.time.sleep"):
        result = ua.discover("Aurora Public Schools", sess)
    assert len(result) <= ua._MAX_CANDIDATES_PER_DISTRICT
