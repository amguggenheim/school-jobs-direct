"""Tests for scripts/discover_district.py — auto-domain acquisition tool."""
from __future__ import annotations

import io
from unittest.mock import MagicMock, patch

import pytest

from scripts import discover_district as dd


# ---------------------------------------------------------------------------
# Filtering
# ---------------------------------------------------------------------------

def test_filter_rejects_wikipedia_and_aggregators():
    urls = [
        "https://en.wikipedia.org/wiki/Chicago_Public_Schools",
        "https://www.greatschools.org/illinois/chicago/",
        "https://www.niche.com/k12/d/chicago-public-schools-il/",
        "https://www.cps.edu/",
    ]
    out = dd.filter_district_candidates(urls)
    assert out == ["https://www.cps.edu/"]


def test_filter_prefers_district_tlds():
    urls = [
        "https://www.indeed.com/q-cps-jobs.html",
        "https://www.dpsk12.org/",
        "https://www.bvsd.org/",
    ]
    out = dd.filter_district_candidates(urls)
    hosts = [u for u in out]
    assert "https://www.dpsk12.org/" in hosts
    assert "https://www.bvsd.org/" in hosts
    assert all("indeed.com" not in u for u in out)


def test_filter_dedupes_by_host():
    urls = [
        "https://www.dpsk12.org/page1",
        "https://www.dpsk12.org/page2",
    ]
    out = dd.filter_district_candidates(urls)
    assert len(out) == 1


# ---------------------------------------------------------------------------
# Portal detection
# ---------------------------------------------------------------------------

def test_detect_diligent_portal():
    html = '<a href="https://dpsk12.community.highbond.com/board">Board Meetings</a>'
    ptype, purl = dd.detect_portal_in_html(html)
    assert ptype == "diligent"
    assert "highbond.com" in purl


def test_detect_diligent_oneplatform():
    html = '<iframe src="https://jeffco.community.diligentoneplatform.com/dashboard"></iframe>'
    ptype, purl = dd.detect_portal_in_html(html)
    assert ptype == "diligent"


def test_detect_boardbook():
    html = '<a href="https://meetings.boardbook.org/Public/Organization/12345">Meetings</a>'
    ptype, purl = dd.detect_portal_in_html(html)
    assert ptype == "boardbook"
    assert "12345" in purl


def test_detect_boarddocs_in_html():
    html = '<a href="https://go.boarddocs.com/co/asd20/Board.nsf/Public">Board</a>'
    ptype, purl = dd.detect_portal_in_html(html)
    assert ptype == "boarddocs"


def test_detect_no_portal():
    ptype, purl = dd.detect_portal_in_html("<html><body>nothing here</body></html>")
    assert ptype == ""
    assert purl == ""


def test_detect_no_portal_empty():
    assert dd.detect_portal_in_html("") == ("", "")


# ---------------------------------------------------------------------------
# HR-page scoring
# ---------------------------------------------------------------------------

def test_hr_score_picks_salary_schedules():
    high = dd.score_hr_link("/hr/salary-schedules", "Salary Schedules")
    low = dd.score_hr_link("/about/staff", "Our Staff")
    assert high > low
    assert high > 100  # salary schedule(s) keyword fires twice


def test_hr_score_compensation():
    s = dd.score_hr_link("/employee-compensation", "Employee Compensation")
    assert s >= 70


def test_extract_links_from_homepage():
    html = """
    <html><body>
      <a href='/hr/salary-schedules'>Salary Schedules</a>
      <a href='/about'>About</a>
      <a href='#section'>jump</a>
      <a href='mailto:foo@bar'>email</a>
    </body></html>
    """
    links = dd.extract_links(html, "https://x.org/")
    hrefs = [u for u, _t in links]
    assert "https://x.org/hr/salary-schedules" in hrefs
    assert "https://x.org/about" in hrefs
    assert not any("#section" in u for u in hrefs)
    assert not any(u.startswith("mailto:") for u in hrefs)


def test_find_hr_page_picks_top_score():
    html = """
    <html><body>
      <a href='/about'>About</a>
      <a href='/hr/salary-schedules'>Salary Schedules</a>
      <a href='/news'>News</a>
    </body></html>
    """
    cache = dd._Cache()
    cache._get["https://x.org/"] = (200, "https://x.org/", html)
    cache._get["https://x.org/hr/salary-schedules"] = (200, "https://x.org/hr/salary-schedules", "<html>ok</html>")
    cache._get["https://x.org/about"] = (200, "https://x.org/about", "<html>ok</html>")
    cache._get["https://x.org/news"] = (200, "https://x.org/news", "<html>ok</html>")
    session = MagicMock()
    url = dd.find_hr_page("https://x.org/", session, cache)
    assert url.endswith("/hr/salary-schedules")


# ---------------------------------------------------------------------------
# Cross-redirect domain capture
# ---------------------------------------------------------------------------

def test_find_website_follows_redirect_chain():
    cache = dd._Cache()
    # DDG search response
    ddg_html = '<a href="https://www.cps.edu/">Chicago Public Schools</a>'
    cache._get["https://duckduckgo.com/html/?q=%22Chicago%20Public%20Schools%22%20official%20website"] = (
        200, "https://duckduckgo.com/", ddg_html,
    )
    cache._get["https://duckduckgo.com/html/?q=%22Chicago%20Public%20Schools%22%20salary%20schedule"] = (
        200, "https://duckduckgo.com/", "",
    )
    cache._get["https://duckduckgo.com/html/?q=%22Chicago%20Public%20Schools%22%20school%20district"] = (
        200, "https://duckduckgo.com/", "",
    )
    # Final URL after redirect
    cache._get["https://www.cps.edu/"] = (200, "https://www.cps.edu/welcome", "<html>ok</html>")
    session = MagicMock()
    domain, website = dd.find_website("Chicago Public Schools", session, cache)
    assert domain == "cps.edu"
    assert website.startswith("https://www.cps.edu")


# ---------------------------------------------------------------------------
# Pipeline timeout / no-results
# ---------------------------------------------------------------------------

def test_discover_district_no_website_returns_none_confidence():
    cache = dd._Cache()
    # All DDG queries return empty
    import requests as _r
    for q in (
        '"Phantom District" official website',
        '"Phantom District" salary schedule',
        '"Phantom District" school district',
    ):
        url = f"https://duckduckgo.com/html/?q={_r.utils.quote(q)}"
        cache._get[url] = (200, url, "")
    session = MagicMock()
    row = dd.discover_district("Phantom District", session=session, cache=cache)
    assert row["confidence"] == "none"
    assert row["district"] == "Phantom District"
    assert row["domain"] == ""


def test_discover_district_timeout_doesnt_crash(monkeypatch):
    """Simulate hitting the per-district deadline — should return a 'none' row."""
    cache = dd._Cache()
    session = MagicMock()
    # Force time.monotonic to jump past the deadline immediately on second call
    times = iter([0.0, 9999.0, 9999.0, 9999.0, 9999.0])
    monkeypatch.setattr(dd.time, "monotonic", lambda: next(times))
    row = dd.discover_district("Anything", session=session, cache=cache)
    assert row["district"] == "Anything"
    assert row["confidence"] == "none"


# ---------------------------------------------------------------------------
# Confidence levels
# ---------------------------------------------------------------------------

def test_confidence_high_when_portal_and_salary_and_cba():
    cache = dd._Cache()
    # DDG returns the district site
    ddg_html = '<a href="https://www.example.org/">Example</a>'
    for tail in ("official%20website", "salary%20schedule", "school%20district"):
        url = f"https://duckduckgo.com/html/?q=%22Example%20District%22%20{tail}"
        cache._get[url] = (200, url, ddg_html)
    homepage_html = """
    <html><body>
      <a href='https://example.community.highbond.com/board'>Board</a>
      <a href='/hr/salary-schedules'>Salary Schedules</a>
      <a href='/hr/negotiated-agreements'>Negotiated Agreements</a>
    </body></html>
    """
    cache._get["https://www.example.org/"] = (200, "https://www.example.org/", homepage_html)
    cache._get["https://www.example.org/hr/salary-schedules"] = (
        200, "https://www.example.org/hr/salary-schedules", "<html>ok</html>",
    )
    cache._get["https://www.example.org/hr/negotiated-agreements"] = (
        200, "https://www.example.org/hr/negotiated-agreements", "<html>ok</html>",
    )
    session = MagicMock()
    row = dd.discover_district("Example District", session=session, cache=cache)
    assert row["confidence"] == "high"
    assert row["portal_type"] == "diligent"
    assert "highbond.com" in row["diligent_url"]
    assert row["hr_salary_url"].endswith("/hr/salary-schedules")
    assert row["cba_url"].endswith("/hr/negotiated-agreements")


def test_confidence_medium_when_only_salary_no_cba():
    cache = dd._Cache()
    ddg_html = '<a href="https://www.example.org/">Example</a>'
    for tail in ("official%20website", "salary%20schedule", "school%20district"):
        url = f"https://duckduckgo.com/html/?q=%22Example%20District%22%20{tail}"
        cache._get[url] = (200, url, ddg_html)
    homepage_html = """
    <html><body>
      <a href='/hr/salary-schedules'>Salary Schedules</a>
    </body></html>
    """
    cache._get["https://www.example.org/"] = (200, "https://www.example.org/", homepage_html)
    cache._get["https://www.example.org/hr/salary-schedules"] = (
        200, "https://www.example.org/hr/salary-schedules", "<html>just salary here</html>",
    )
    session = MagicMock()
    row = dd.discover_district("Example District", session=session, cache=cache)
    assert row["confidence"] == "medium"
    assert row["hr_salary_url"].endswith("/hr/salary-schedules")
    assert row["cba_url"] == ""


def test_combined_page_fills_both_fields():
    """When salary and CBA share a single page, both fields should point to it."""
    cache = dd._Cache()
    ddg_html = '<a href="https://www.bvsd.org/">BVSD</a>'
    for tail in ("official%20website", "salary%20schedule", "school%20district"):
        url = f"https://duckduckgo.com/html/?q=%22BVSD%22%20{tail}"
        cache._get[url] = (200, url, ddg_html)
    homepage_html = """
    <html><body>
      <a href='/departments/human-resources/negotiated-agreements-salary-schedules'>
        Negotiated Agreements & Salary Schedules
      </a>
    </body></html>
    """
    combined_url = "https://www.bvsd.org/departments/human-resources/negotiated-agreements-salary-schedules"
    cache._get["https://www.bvsd.org/"] = (200, "https://www.bvsd.org/", homepage_html)
    cache._get[combined_url] = (
        200, combined_url,
        "<html>Salary Schedule and Master Agreement and Collective Bargaining content</html>",
    )
    session = MagicMock()
    row = dd.discover_district("BVSD", session=session, cache=cache)
    assert row["hr_salary_url"] == combined_url
    assert row["cba_url"] == combined_url


def test_score_cba_link_picks_negotiated_agreement():
    s = dd.score_cba_link("/staff/master-agreement", "Master Agreement")
    assert s >= 100


def test_score_salary_link_prefers_salary_schedule():
    s = dd.score_salary_link("/staff/salary-schedules", "Salary Schedules")
    assert s >= 120


def test_csv_header_includes_cba_url():
    assert "cba_url" in dd.CSV_HEADER
    # cba_url should come after hr_salary_url, before confidence
    i_salary = dd.CSV_HEADER.index("hr_salary_url")
    i_cba = dd.CSV_HEADER.index("cba_url")
    i_conf = dd.CSV_HEADER.index("confidence")
    assert i_salary < i_cba < i_conf


# ---------------------------------------------------------------------------
# Batch mode
# ---------------------------------------------------------------------------

def test_batch_mode_one_row_per_line(tmp_path):
    f = tmp_path / "inputs.txt"
    f.write_text("District A\nDistrict B\n\nDistrict C\n", encoding="utf-8")

    captured = []

    def fake_discover(name, session=None, cache=None):
        return {
            "district": name,
            "domain": "",
            "boarddocs_url": "",
            "diligent_url": "",
            "boardbook_url": "",
            "website_url": "",
            "portal_type": "",
            "county": "",
            "coli_index": "100",
            "hr_salary_url": "",
            "cba_url": "",
            "confidence": "none",
        }

    with patch.object(dd, "discover_district", side_effect=fake_discover):
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            rc = dd.main(["--file", str(f)])
    assert rc == 0
    out = buf.getvalue().splitlines()
    # 1 header + 3 data rows
    assert len(out) == 4
    assert out[0].startswith("district,")
    assert "District A" in out[1]
    assert "District B" in out[2]
    assert "District C" in out[3]


def test_ddg_parser_extracts_uddg_redirects():
    html = '<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.cps.edu%2F&rut=x">CPS</a>'
    out = dd._parse_ddg_results(html)
    assert any("cps.edu" in u for u in out)


def test_state_code_hint_chicago():
    codes = dd.guess_state_codes("Chicago Public Schools")
    assert codes[0] == "il"


def test_state_code_hint_denver():
    codes = dd.guess_state_codes("Denver Public Schools")
    assert codes[0] == "co"
