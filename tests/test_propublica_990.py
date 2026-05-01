"""Tests for `artemis.scrapers.propublica_990`.

Network-free — both ProPublica API calls are mocked. Coverage:
  - search-stem extraction (stop-words removed, 'education association' suffix)
  - 'is teachers' association' heuristic (filters out unrelated CO nonprofits)
  - end-to-end discover with mocked search + filings JSON
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from artemis.scrapers import propublica_990 as pp


def _mock_resp(json_body: dict, status: int = 200):
    resp = MagicMock()
    resp.status_code = status
    resp.json.return_value = json_body
    return resp


# ── _district_search_stem ─────────────────────────────────────────────────

def test_search_stem_strips_stop_words():
    assert pp._district_search_stem("Denver Public Schools") == "denver education association"


def test_search_stem_keeps_distinctive_multiword_districts():
    stem = pp._district_search_stem("Cherry Creek Schools")
    assert "cherry" in stem
    assert "creek" in stem
    assert stem.endswith("education association")


def test_search_stem_handles_compound_districts():
    """Adams 12 Five Star → 'adams 12 education association' (Five Star drops)."""
    stem = pp._district_search_stem("Adams 12 Five Star")
    assert "adams" in stem
    assert "12" in stem
    assert "five" not in stem  # in stop list


def test_search_stem_empty_for_blank():
    assert pp._district_search_stem("") == ""
    assert pp._district_search_stem(None) == ""


def test_search_stem_handles_punctuation():
    stem = pp._district_search_stem("Eagle County RE-50J")
    assert "eagle" in stem
    assert "county" in stem


# ── _is_likely_teacher_assoc ──────────────────────────────────────────────

def test_is_teacher_assoc_matches_education_association():
    assert pp._is_likely_teacher_assoc({"name": "Denver Education Association"}) is True


def test_is_teacher_assoc_matches_classroom_teachers():
    assert pp._is_likely_teacher_assoc({"name": "Denver Classroom Teachers Association"}) is True


def test_is_teacher_assoc_matches_federation_of_teachers():
    assert pp._is_likely_teacher_assoc({"name": "Colorado Federation of Teachers"}) is True


def test_is_teacher_assoc_rejects_school_district():
    """The district itself shouldn't slip through — it's the EA we want."""
    assert pp._is_likely_teacher_assoc({"name": "Denver Public Schools"}) is False


def test_is_teacher_assoc_rejects_random_co_nonprofit():
    assert pp._is_likely_teacher_assoc({"name": "Denver Animal Shelter"}) is False


def test_is_teacher_assoc_rejects_blank_name():
    assert pp._is_likely_teacher_assoc({"name": ""}) is False
    assert pp._is_likely_teacher_assoc({}) is False


# ── _search_propublica / _fetch_org_filings ───────────────────────────────

def test_search_propublica_returns_orgs_on_200():
    sess = MagicMock()
    sess.get.return_value = _mock_resp({
        "organizations": [{"ein": 123, "name": "Denver EA"}]
    })
    out = pp._search_propublica("denver education association", sess)
    assert out == [{"ein": 123, "name": "Denver EA"}]


def test_search_propublica_empty_on_non_200():
    sess = MagicMock()
    sess.get.return_value = _mock_resp({}, status=503)
    assert pp._search_propublica("anything", sess) == []


def test_search_propublica_empty_on_request_exception():
    sess = MagicMock()
    sess.get.side_effect = Exception("connection refused")
    assert pp._search_propublica("anything", sess) == []


def test_fetch_org_filings_returns_filings_on_200():
    sess = MagicMock()
    sess.get.return_value = _mock_resp({
        "filings_with_data": [{"pdf_url": "https://x/y.pdf", "tax_prd_yr": 2023}]
    })
    out = pp._fetch_org_filings(123, sess)
    assert len(out) == 1


def test_fetch_org_filings_empty_on_404():
    sess = MagicMock()
    sess.get.return_value = _mock_resp({}, status=404)
    assert pp._fetch_org_filings(999, sess) == []


# ── discover ──────────────────────────────────────────────────────────────

def test_discover_returns_empty_for_blank_district():
    assert pp.discover("") == []


def test_discover_returns_empty_when_search_yields_nothing():
    sess = MagicMock()
    sess.get.return_value = _mock_resp({"organizations": []})
    with patch("artemis.scrapers.propublica_990.time.sleep"):
        result = pp.discover("Denver Public Schools", sess)
    assert result == []


def test_discover_filters_to_teacher_associations_only():
    """The search may return non-EA orgs (school district itself, random
    CO nonprofits). Only true teachers' associations should expand."""
    sess = MagicMock()
    # Two responses: search returns 2 orgs; only one is a teachers' assoc.
    # The org-filings call should only happen for the matching one.
    search_resp = _mock_resp({
        "organizations": [
            {"ein": 100, "name": "Denver Public Schools"},  # rejected
            {"ein": 200, "name": "Denver Classroom Teachers Association"},  # accepted
        ]
    })
    filings_resp = _mock_resp({
        "filings_with_data": [
            {"pdf_url": "https://propublica.org/990_2023.pdf", "tax_prd_yr": 2023},
        ]
    })
    sess.get.side_effect = [search_resp, filings_resp]

    with patch("artemis.scrapers.propublica_990.time.sleep"):
        result = pp.discover("Denver Public Schools", sess)
    # Only the EA's filings get expanded → 1 candidate
    assert len(result) == 1
    assert result[0]["source"] == "propublica_990"
    # Two HTTP calls: search + 1 org filings (NOT 2)
    assert sess.get.call_count == 2


def test_discover_caps_filings_per_association():
    """If an EA has many filings, cap to _MAX_FILINGS_PER_EA so we don't
    pull a 10-year-old 990 that's never going to contain a current CBA."""
    sess = MagicMock()
    search_resp = _mock_resp({
        "organizations": [{"ein": 200, "name": "Denver Classroom Teachers Association"}]
    })
    # 10 filings, but cap is 5
    filings_resp = _mock_resp({
        "filings_with_data": [
            {"pdf_url": f"https://propublica.org/990_{2024-i}.pdf", "tax_prd_yr": 2024-i}
            for i in range(10)
        ]
    })
    sess.get.side_effect = [search_resp, filings_resp]

    with patch("artemis.scrapers.propublica_990.time.sleep"):
        result = pp.discover("Denver Public Schools", sess)
    assert len(result) == pp._MAX_FILINGS_PER_EA


def test_discover_skips_filings_without_pdf_url():
    sess = MagicMock()
    search_resp = _mock_resp({
        "organizations": [{"ein": 200, "name": "Denver Classroom Teachers Association"}]
    })
    filings_resp = _mock_resp({
        "filings_with_data": [
            {"pdf_url": "", "tax_prd_yr": 2023},          # skip
            {"pdf_url": None, "tax_prd_yr": 2022},         # skip
            {"pdf_url": "https://propublica.org/990_2024.pdf", "tax_prd_yr": 2024},
        ]
    })
    sess.get.side_effect = [search_resp, filings_resp]

    with patch("artemis.scrapers.propublica_990.time.sleep"):
        result = pp.discover("Denver Public Schools", sess)
    assert len(result) == 1
    assert "990_2024.pdf" in result[0]["url"]


def test_discover_carries_propublica_990_source_and_year():
    sess = MagicMock()
    search_resp = _mock_resp({
        "organizations": [{"ein": 200, "name": "Denver Classroom Teachers Association"}]
    })
    filings_resp = _mock_resp({
        "filings_with_data": [
            {"pdf_url": "https://propublica.org/990_2024.pdf", "tax_prd_yr": 2024},
        ]
    })
    sess.get.side_effect = [search_resp, filings_resp]

    with patch("artemis.scrapers.propublica_990.time.sleep"):
        result = pp.discover("Denver Public Schools", sess)
    assert result[0]["source"] == "propublica_990"
    assert result[0]["year"] == "2024"
    assert "EIN" in result[0]["snippet"]
