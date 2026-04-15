"""Tests for search synonym expansion in PostgresDB._expand_search_terms."""
from __future__ import annotations

from storage.postgres_db import PostgresDB


def test_exact_match_expands_group():
    out = PostgresDB._expand_search_terms("english")
    assert set(out) == {"english", "ela", "language arts", "literacy"}


def test_ela_expands_same_group():
    out = PostgresDB._expand_search_terms("ELA")
    assert set(out) == {"english", "ela", "language arts", "literacy"}


def test_language_arts_expands():
    # Multi-word synonym
    assert "ela" in PostgresDB._expand_search_terms("language arts")


def test_longer_query_stays_literal():
    # "english teacher" shouldn't expand — user is being specific
    assert PostgresDB._expand_search_terms("english teacher") == ["english teacher"]


def test_unknown_query_stays_literal():
    assert PostgresDB._expand_search_terms("underwater basket weaving") == ["underwater basket weaving"]


def test_empty_query():
    assert PostgresDB._expand_search_terms("") == []
    assert PostgresDB._expand_search_terms("   ") == []


def test_case_insensitive():
    assert set(PostgresDB._expand_search_terms("Math")) == set(PostgresDB._expand_search_terms("math"))


def test_sped_group():
    out = set(PostgresDB._expand_search_terms("sped"))
    assert "special education" in out
    assert "special ed" in out


def test_ece_group():
    out = set(PostgresDB._expand_search_terms("pre-k"))
    assert "early childhood" in out
    assert "preschool" in out
