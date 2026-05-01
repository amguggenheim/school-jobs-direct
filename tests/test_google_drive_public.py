"""Tests for `artemis.scrapers.google_drive_public`.

Network-free — every requests.get is mocked. Coverage:
  - URL classification (folder / file / sheet / unknown)
  - download URL building (Drive vs Sheets)
  - folder HTML parsing (data-id + regex fallback)
  - discover dispatch shape
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from artemis.scrapers import google_drive_public as gd


# ── _classify_input ───────────────────────────────────────────────────────

def test_classify_folder_url():
    kind, ident = gd._classify_input(
        "https://drive.google.com/drive/folders/1aB2cD3eF4gH5iJ6kL7mN8oP9qR0sT1uV"
    )
    assert kind == "folder"
    assert ident == "1aB2cD3eF4gH5iJ6kL7mN8oP9qR0sT1uV"


def test_classify_folder_url_with_user_path():
    """Drive sometimes prefixes the folder URL with /u/0/."""
    kind, ident = gd._classify_input(
        "https://drive.google.com/drive/u/0/folders/1aB2cD3eF4gH5iJ6kL7mN8oP9qR0sT1uV"
    )
    assert kind == "folder"


def test_classify_file_url():
    kind, ident = gd._classify_input(
        "https://drive.google.com/file/d/1aB2cD3eF4gH5iJ6kL7mN8oP9qR0sT1uV/view"
    )
    assert kind == "file"
    assert ident == "1aB2cD3eF4gH5iJ6kL7mN8oP9qR0sT1uV"


def test_classify_sheet_url():
    kind, ident = gd._classify_input(
        "https://docs.google.com/spreadsheets/d/1aB2cD3eF4gH5iJ6kL7mN8oP9qR0sT1uV/edit"
    )
    assert kind == "sheet"
    assert ident == "1aB2cD3eF4gH5iJ6kL7mN8oP9qR0sT1uV"


def test_classify_naked_id_treated_as_folder():
    """A bare ID without a URL prefix is the most common 'I just have the
    ID' case — assume folder (the typical entry point)."""
    kind, ident = gd._classify_input("1aB2cD3eF4gH5iJ6kL7mN8oP9qR0sT1uV")
    assert kind == "folder"


def test_classify_random_url_returns_unknown():
    kind, ident = gd._classify_input("https://example.org/some/path")
    assert kind == "unknown"
    assert ident == ""


def test_classify_empty_string_returns_unknown():
    assert gd._classify_input("") == ("unknown", "")
    assert gd._classify_input(None) == ("unknown", "")


# ── _build_download_url ───────────────────────────────────────────────────

def test_build_download_url_drive_file_default():
    url = gd._build_download_url("ABC123XYZdefghijklmnop")
    assert url == "https://drive.google.com/uc?export=download&id=ABC123XYZdefghijklmnop"


def test_build_download_url_sheet_uses_pdf_export():
    url = gd._build_download_url("ABC123XYZdefghijklmnop", kind="sheet")
    assert url.startswith("https://docs.google.com/spreadsheets/d/")
    assert "export?format=pdf" in url


# ── _enumerate_folder ─────────────────────────────────────────────────────

def _mock_html_resp(html: str, status: int = 200):
    resp = MagicMock()
    resp.status_code = status
    resp.headers = {"Content-Type": "text/html"}
    resp.text = html
    return resp


def test_enumerate_folder_parses_data_id_blocks():
    html = """
        <html><body>
          <div data-id="folder_root_id_abc1234567890123456789">root</div>
          <div data-id="file_one_id_abcdefghijklmnopqrstuvw"
               data-tooltip="Teacher Salary 2024.pdf"></div>
          <div data-id="file_two_id_abcdefghijklmnopqrstuvw"
               data-tooltip="CBA 2024.pdf"></div>
        </body></html>
    """
    sess = MagicMock()
    sess.get.return_value = _mock_html_resp(html)
    out = gd._enumerate_folder("folder_root_id_abc1234567890123456789", sess)
    ids = sorted(x[0] for x in out)
    assert "file_one_id_abcdefghijklmnopqrstuvw" in ids
    assert "file_two_id_abcdefghijklmnopqrstuvw" in ids
    # Folder's own ID must NOT be returned as a file
    assert "folder_root_id_abc1234567890123456789" not in ids


def test_enumerate_folder_picks_up_anchor_pattern_fallback():
    """When data-id divs aren't present, fall back to grepping anchors."""
    html = """
        <a href="/file/d/file_anchor_id_abcdefghijklmnopqrstu/view">file</a>
        <a href="/spreadsheets/d/sheet_anchor_id_abcdefghijklmnopqrstu/edit">sheet</a>
    """
    sess = MagicMock()
    sess.get.return_value = _mock_html_resp(html)
    out = gd._enumerate_folder("XXXXXXXXXXXXXXXXXXXXXXX", sess)
    ids = {x[0] for x in out}
    assert "file_anchor_id_abcdefghijklmnopqrstu" in ids
    assert "sheet_anchor_id_abcdefghijklmnopqrstu" in ids
    # The sheet should be classified as kind='sheet'
    kind_by_id = {x[0]: x[2] for x in out}
    assert kind_by_id["sheet_anchor_id_abcdefghijklmnopqrstu"] == "sheet"
    assert kind_by_id["file_anchor_id_abcdefghijklmnopqrstu"] == "drive_file"


def test_enumerate_folder_returns_empty_on_404():
    sess = MagicMock()
    sess.get.return_value = _mock_html_resp("", status=404)
    assert gd._enumerate_folder("XXXXXXXXXXXXXXXXXXXXXXX", sess) == []


def test_enumerate_folder_returns_empty_on_request_exception():
    sess = MagicMock()
    sess.get.side_effect = Exception("connection refused")
    assert gd._enumerate_folder("XXXXXXXXXXXXXXXXXXXXXXX", sess) == []


def test_enumerate_folder_skips_short_ids():
    """data-id values shorter than 20 chars aren't real Drive IDs."""
    html = '<div data-id="too_short_123">x</div>'
    sess = MagicMock()
    sess.get.return_value = _mock_html_resp(html)
    out = gd._enumerate_folder("XXXXXXXXXXXXXXXXXXXXXXX", sess)
    assert out == []


# ── discover ──────────────────────────────────────────────────────────────

def test_discover_returns_empty_for_blank_url():
    assert gd.discover("DistA", "") == []


def test_discover_returns_empty_for_unknown_url_type():
    assert gd.discover("DistA", "https://example.org/random") == []


def test_discover_single_file_yields_one_candidate():
    cands = gd.discover("DistA", "https://drive.google.com/file/d/A_long_file_id_12345678901234/view")
    assert len(cands) == 1
    assert cands[0]["source"] == "google_drive"
    assert "uc?export=download" in cands[0]["url"]


def test_discover_sheet_yields_pdf_export_url():
    cands = gd.discover("DistA",
                        "https://docs.google.com/spreadsheets/d/A_long_sheet_id_12345678901234/edit")
    assert len(cands) == 1
    assert "export?format=pdf" in cands[0]["url"]


def test_discover_folder_enumerates_files():
    html = """
        <div data-id="my_folder_root_id_1234567890123" data-tooltip="folder"></div>
        <div data-id="salary_file_id_abcdefghijklmnop" data-tooltip="Teacher Salary 2024.pdf"></div>
        <div data-id="cba_file_id_abcdefghijklmnopqr" data-tooltip="CBA 2024.pdf"></div>
    """
    sess = MagicMock()
    sess.get.return_value = _mock_html_resp(html)
    cands = gd.discover(
        "DistA",
        "https://drive.google.com/drive/folders/my_folder_root_id_1234567890123",
        session=sess,
    )
    assert len(cands) == 2
    for c in cands:
        assert c["source"] == "google_drive"
        assert isinstance(c["score"], int)
    # Sorted by score descending
    scores = [c["score"] for c in cands]
    assert scores == sorted(scores, reverse=True)


def test_discover_creates_session_when_none_passed():
    with patch("artemis.scrapers.google_drive_public.requests.Session") as mock_cls:
        mock_sess = MagicMock()
        mock_sess.get.return_value = _mock_html_resp("", status=404)
        mock_cls.return_value = mock_sess
        gd.discover("DistA", "https://drive.google.com/drive/folders/X_id_1234567890123456789")
    mock_cls.assert_called_once()
