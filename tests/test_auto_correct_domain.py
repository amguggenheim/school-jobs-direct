"""Tests for the auto-domain-correction path in artemis/main.py.

When a CSV-listed website_url is dead, _try_auto_correct_domain calls
discover_district() to find the real domain, verifies it's reachable,
and swaps it into the district dict for THIS run only. The CSV is not
written automatically — admin reviews.
"""
from __future__ import annotations

from unittest.mock import patch

from artemis.main import _try_auto_correct_domain, _check_domain_reachable


def test_check_domain_returns_true_on_200():
    with patch("requests.head") as mock_head:
        mock_head.return_value.status_code = 200
        assert _check_domain_reachable("Test", "https://example.com") is True


def test_check_domain_returns_false_on_5xx():
    with patch("requests.head") as mock_head:
        mock_head.return_value.status_code = 503
        assert _check_domain_reachable("Test", "https://example.com") is False


def test_check_domain_returns_false_on_exception():
    with patch("requests.head", side_effect=ConnectionError("dns")):
        assert _check_domain_reachable("Test", "https://example.com") is False


def test_check_domain_empty_url_returns_false():
    assert _check_domain_reachable("Test", "") is False


def test_auto_correct_swaps_when_discovery_finds_reachable_domain():
    d = {
        "name": "Elizabeth SD C-1",
        "website_url": "https://www.elizabethschools.org",  # dead
        "domain": "elizabethschools.org",
    }
    with patch("scripts.discover_district.discover_district") as mock_dd, \
         patch("artemis.main._check_domain_reachable", return_value=True):
        mock_dd.return_value = {
            "website_url": "https://www.elizabeth.k12.co.us",
            "domain": "elizabeth.k12.co.us",
        }
        assert _try_auto_correct_domain(d) is True
        assert d["website_url"] == "https://www.elizabeth.k12.co.us"
        assert d["domain"] == "elizabeth.k12.co.us"


def test_auto_correct_skips_when_discovery_returns_nothing():
    d = {"name": "X", "website_url": "https://dead.example.com", "domain": "dead.example.com"}
    with patch("scripts.discover_district.discover_district") as mock_dd:
        mock_dd.return_value = {"website_url": "", "domain": ""}
        assert _try_auto_correct_domain(d) is False
        # district dict untouched
        assert d["website_url"] == "https://dead.example.com"


def test_auto_correct_skips_when_discovery_finds_same_url():
    d = {"name": "X", "website_url": "https://x.org", "domain": "x.org"}
    with patch("scripts.discover_district.discover_district") as mock_dd:
        mock_dd.return_value = {"website_url": "https://x.org", "domain": "x.org"}
        assert _try_auto_correct_domain(d) is False


def test_auto_correct_skips_when_discovered_domain_also_dead():
    """If discovery finds a candidate but it's also unreachable, don't swap."""
    d = {"name": "X", "website_url": "https://dead.example.com", "domain": "dead.example.com"}
    with patch("scripts.discover_district.discover_district") as mock_dd, \
         patch("artemis.main._check_domain_reachable", return_value=False):
        mock_dd.return_value = {
            "website_url": "https://also-dead.example.com",
            "domain": "also-dead.example.com",
        }
        assert _try_auto_correct_domain(d) is False
        assert d["website_url"] == "https://dead.example.com"


def test_auto_correct_handles_discovery_exception():
    d = {"name": "X", "website_url": "https://dead.example.com", "domain": "dead.example.com"}
    with patch("scripts.discover_district.discover_district", side_effect=RuntimeError("boom")):
        assert _try_auto_correct_domain(d) is False
        assert d["website_url"] == "https://dead.example.com"
