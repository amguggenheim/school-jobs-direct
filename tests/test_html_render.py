"""Tests for `artemis.scrapers.html_render`.

Network-free — we mock the HTTP fetch and the Playwright render. The
heuristic (looks_salary_shaped) gets the most coverage because that's the
gating logic that decides whether we spend the (expensive) Playwright
render on a page.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from artemis.scrapers import html_render as hr


# ── looks_salary_shaped ───────────────────────────────────────────────────

def _table_html(rows: int, role: str = "Teacher Salary", year: str = "2024-2025") -> str:
    rows_html = "".join(f"<tr><td>Step {i}</td><td>${50000+i*1000}</td></tr>" for i in range(rows))
    return f"""
        <html><body>
          <h1>{role} Schedule {year}</h1>
          <table>{rows_html}</table>
        </body></html>
    """


def test_empty_html_rejected():
    verdict, reason = hr.looks_salary_shaped("")
    assert verdict is False
    assert "empty" in reason


def test_missing_role_token_rejected():
    """Page with year and table but no teacher/certified/etc. token."""
    html = _table_html(rows=10, role="Custodian Schedule")  # no role token
    verdict, reason = hr.looks_salary_shaped(html)
    assert verdict is False
    assert "role" in reason


def test_missing_year_rejected():
    """Page with role and table but no year token."""
    html = """
      <html><body>
        <h1>Teacher Salary Schedule</h1>
        <table>
          <tr><td>step 1</td><td>50000</td></tr>
          <tr><td>step 2</td><td>51000</td></tr>
          <tr><td>step 3</td><td>52000</td></tr>
          <tr><td>step 4</td><td>53000</td></tr>
          <tr><td>step 5</td><td>54000</td></tr>
        </table>
      </body></html>
    """
    verdict, reason = hr.looks_salary_shaped(html)
    assert verdict is False
    assert "year" in reason


def test_table_too_small_rejected():
    """Year + role tokens but table has only 2 rows — likely a navbar table."""
    html = _table_html(rows=2)
    verdict, reason = hr.looks_salary_shaped(html)
    assert verdict is False
    assert "table" in reason


def test_full_signal_accepted():
    """All three signals present — verdict True."""
    html = _table_html(rows=10)
    verdict, reason = hr.looks_salary_shaped(html)
    assert verdict is True
    assert "year" in reason and "role" in reason and "table" in reason


def test_year_format_2024_25_short_form_accepted():
    """Short-form `2024-25` is the dominant salary-page format and must match."""
    html = _table_html(rows=10, year="2024-25")
    verdict, _ = hr.looks_salary_shaped(html)
    assert verdict is True


def test_certified_role_token_accepted():
    """Some districts publish 'Certified Salary Schedule' instead of 'Teacher'."""
    html = _table_html(rows=10, role="Certified Salary")
    verdict, _ = hr.looks_salary_shaped(html)
    assert verdict is True


def test_old_year_2017_rejected():
    """Years before 2018 fall outside the relevance window (we cover
    2018-2029 — 2017 is too old to be a current schedule)."""
    rows_html = "".join(f"<tr><td>Step {i}</td></tr>" for i in range(10))
    html = f"<html><body><h1>Teacher Salary 2017</h1><table>{rows_html}</table></body></html>"
    verdict, reason = hr.looks_salary_shaped(html)
    assert verdict is False
    assert "year" in reason


# ── _slug_from_url ────────────────────────────────────────────────────────

def test_slug_from_url_strips_special_chars():
    slug = hr._slug_from_url("https://district.k12.org/staff/salary?year=2024")
    assert " " not in slug
    assert "?" not in slug
    assert "/" not in slug
    assert "district.k12.org" in slug


def test_slug_from_url_caps_length():
    long_path = "/x" * 200
    slug = hr._slug_from_url(f"https://example.org{long_path}")
    assert len(slug) <= 80


def test_slug_from_url_handles_root_path():
    slug = hr._slug_from_url("https://example.org/")
    assert slug != ""


# ── render_page_to_pdf ────────────────────────────────────────────────────

def test_render_returns_none_when_playwright_unavailable(tmp_path, monkeypatch):
    """If Playwright import fails, return None — don't crash the scraper."""
    import builtins as _builtins
    real_import = _builtins.__import__

    def _failing_import(name, *args, **kwargs):
        if name.startswith("playwright"):
            raise ImportError("playwright missing in this env")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(_builtins, "__import__", _failing_import)
    out = hr.render_page_to_pdf("https://example.org/", tmp_path)
    assert out is None


def test_render_returns_none_when_pdf_too_small(tmp_path):
    """Sanity check: if Playwright produced a 0-byte file we treat it as
    failure — don't pass a corrupt PDF to the downstream verifier."""
    fake_pdf = tmp_path / "html_render" / "example.org_.pdf"
    fake_pdf.parent.mkdir(parents=True, exist_ok=True)
    fake_pdf.write_bytes(b"")  # empty

    fake_pw_module = MagicMock()
    fake_browser = MagicMock()
    fake_ctx = MagicMock()
    fake_page = MagicMock()
    fake_pw_module.chromium.launch.return_value = fake_browser
    fake_browser.new_context.return_value = fake_ctx
    fake_ctx.new_page.return_value = fake_page

    fake_sync_pw = MagicMock()
    fake_sync_pw.return_value.__enter__ = lambda s: fake_pw_module
    fake_sync_pw.return_value.__exit__ = MagicMock(return_value=False)

    with patch.dict(
        "sys.modules",
        {"playwright.sync_api": MagicMock(sync_playwright=fake_sync_pw)},
    ):
        out = hr.render_page_to_pdf("https://example.org/", tmp_path)
    # The test doesn't actually invoke playwright (mocked), so the file
    # we pre-created is what gets size-checked. 0 bytes → None.
    assert out is None


# ── discover ──────────────────────────────────────────────────────────────

def test_discover_returns_empty_for_no_candidates():
    assert hr.discover("DistA", []) == []


def test_discover_skips_pdf_urls():
    """Already-a-PDF URLs aren't our concern — those go through the
    standard download path."""
    sess = MagicMock()
    sess.get.return_value = MagicMock(
        status_code=200,
        headers={"Content-Type": "text/html"},
        text=_table_html(rows=10),
    )
    with (
        patch("artemis.scrapers.html_render.render_page_to_pdf",
              return_value=Path("/dev/null")),
        patch("artemis.scrapers.html_render.time.sleep"),
    ):
        result = hr.discover(
            "DistA",
            ["https://example.org/salary.pdf", "https://example.org/salary"],
            session=sess,
        )
    # The .pdf URL should be skipped; only the HTML one might process
    fetched_urls = [c.args[0] for c in sess.get.call_args_list]
    assert all(not u.lower().endswith(".pdf") for u in fetched_urls)


def test_discover_skips_pages_failing_heuristic(tmp_path, monkeypatch):
    """A page that returns 200 HTML but lacks year/role/table must NOT
    trigger Playwright render."""
    monkeypatch.setattr("artemis.config.VAULT_ROOT", tmp_path)
    sess = MagicMock()
    sess.get.return_value = MagicMock(
        status_code=200,
        headers={"Content-Type": "text/html"},
        text="<html><body><p>About us page</p></body></html>",
    )
    with (
        patch("artemis.scrapers.html_render.render_page_to_pdf") as render_mock,
        patch("artemis.scrapers.html_render.time.sleep"),
    ):
        result = hr.discover("DistA", ["https://example.org/about"], session=sess)
    render_mock.assert_not_called()
    assert result == []


def test_discover_skips_non_html_responses(tmp_path, monkeypatch):
    monkeypatch.setattr("artemis.config.VAULT_ROOT", tmp_path)
    sess = MagicMock()
    sess.get.return_value = MagicMock(
        status_code=200,
        headers={"Content-Type": "application/octet-stream"},
        text="binary",
    )
    with (
        patch("artemis.scrapers.html_render.render_page_to_pdf") as render_mock,
        patch("artemis.scrapers.html_render.time.sleep"),
    ):
        hr.discover("DistA", ["https://example.org/file"], session=sess)
    render_mock.assert_not_called()
