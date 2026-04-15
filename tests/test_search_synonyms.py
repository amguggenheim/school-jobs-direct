"""Tests for search synonym expansion in PostgresDB._expand_search_terms.

Coverage goal: lock in the contract that user-typed variants (case,
punctuation, spacing) all resolve to the same synonym group, while
multi-word queries stay literal.
"""
from __future__ import annotations

import pytest

from storage.postgres_db import PostgresDB


# ---------------------------------------------------------------------------
# Core contract: normalization + group expansion
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("query", [
    "english", "ENGLISH", "English", " english ",
    "ela", "ELA", "Ela", "E.L.A.", "e.l.a", "e-l-a",
    "language arts", "Language Arts", "LANGUAGE ARTS",
    "language-arts", "language  arts", "LanguageArts",
    "literacy", "Literacy", "LITERACY",
])
def test_english_group_variants_all_expand(query):
    out = set(PostgresDB._expand_search_terms(query))
    assert out == {"english", "ela", "language arts", "literacy"}


@pytest.mark.parametrize("query", [
    "math", "MATH", "Math", "mathematics", "Mathematics",
    "maths", "  math  ",
])
def test_math_group_variants(query):
    out = set(PostgresDB._expand_search_terms(query))
    assert {"math", "mathematics", "maths"}.issubset(out)


@pytest.mark.parametrize("query", [
    "pe", "PE", "P.E.", "p.e.", "Phys Ed", "phys-ed",
    "physical education", "Physical Education", "PHYSICAL EDUCATION",
])
def test_pe_group_variants(query):
    out = set(PostgresDB._expand_search_terms(query))
    assert "pe" in out and "physical education" in out


@pytest.mark.parametrize("query", [
    "sped", "SPED", "SpEd", "Sp.Ed.",
    "special education", "Special Education",
    "special ed", "special-ed",
])
def test_sped_group_variants(query):
    out = set(PostgresDB._expand_search_terms(query))
    assert "sped" in out and "special education" in out


@pytest.mark.parametrize("query", [
    "pre-k", "Pre-K", "PreK", "pre k", "PRE K", "prek",
    "early childhood", "Early Childhood", "ECE", "ece",
    "preschool", "Preschool",
])
def test_ece_group_variants(query):
    out = set(PostgresDB._expand_search_terms(query))
    assert "ece" in out and "early childhood" in out


@pytest.mark.parametrize("query", [
    "esl", "ESL", "ELL", "ell", "MLL", "mll",
    "english language learner", "English Language Learner",
])
def test_esl_group_variants(query):
    out = set(PostgresDB._expand_search_terms(query))
    assert "esl" in out and "ell" in out


# ---------------------------------------------------------------------------
# Literal-mode preservation: multi-word queries don't over-expand
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("query", [
    "english teacher",
    "math specialist",
    "ela coach",
    "language arts interventionist",
    "sped director",
    "preschool facilitator",
])
def test_longer_query_stays_literal(query):
    # Multi-word queries should return just the lowercased query, not expand
    out = PostgresDB._expand_search_terms(query)
    assert out == [query.lower().strip()]


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------

def test_empty_query_returns_empty():
    assert PostgresDB._expand_search_terms("") == []
    assert PostgresDB._expand_search_terms("   ") == []
    # Punctuation-only — normalizes to empty string
    assert PostgresDB._expand_search_terms("!!!") == []


def test_unknown_single_word_stays_literal():
    assert PostgresDB._expand_search_terms("astronaut") == ["astronaut"]


def test_none_returns_empty():
    # Defensive — route should never pass None, but don't crash if it does
    assert PostgresDB._expand_search_terms(None) == []  # type: ignore[arg-type]


def test_normalize_helper():
    n = PostgresDB._normalize_search
    assert n("E.L.A.") == "ela"
    assert n("Pre-K") == "prek"
    assert n("Phys Ed") == "physed"
    assert n("  Language Arts  ") == "languagearts"
    assert n("") == ""
    assert n("!!!") == ""
