"""Tests for `artemis.main._canonicalize_url` — cross-channel dedup helper."""
from __future__ import annotations

from artemis.main import _canonicalize_url as canon


def test_drops_fragment():
    assert canon("https://x.org/foo.pdf#page=3") == "https://x.org/foo.pdf"


def test_drops_utm_params():
    out = canon("https://x.org/foo.pdf?utm_source=email&utm_campaign=spring")
    assert out == "https://x.org/foo.pdf"


def test_keeps_meaningful_query_params():
    """`path=...` query is the real content for files.aspx-style URLs;
    must NOT be stripped."""
    out = canon("https://x.org/files.aspx?path=/hr/teacher.pdf")
    assert "path" in out


def test_drops_fbclid_gclid():
    out = canon("https://x.org/foo.pdf?fbclid=abc&gclid=xyz")
    assert out == "https://x.org/foo.pdf"


def test_lowercases_netloc():
    assert canon("https://X.ORG/foo.pdf") == "https://x.org/foo.pdf"


def test_strips_trailing_slash():
    assert canon("https://x.org/dir/") == "https://x.org/dir"


def test_collapses_dedup_variants():
    """The same PDF found via three channels with different tracking
    params should canonicalize to a single string."""
    a = canon("https://x.org/teacher_salary.pdf?utm_source=ddg")
    b = canon("https://x.org/teacher_salary.pdf?utm_source=bing&utm_campaign=2024")
    c = canon("https://x.org/teacher_salary.pdf#bookmark")
    assert a == b == c == "https://x.org/teacher_salary.pdf"


def test_preserves_wayback_id_url():
    """Wayback /web/<ts>id_/<orig> URLs preserve timestamp so different
    snapshots of the same archived PDF stay distinct."""
    a = canon("https://web.archive.org/web/20200101id_/https://x.org/foo.pdf")
    b = canon("https://web.archive.org/web/20210101id_/https://x.org/foo.pdf")
    assert a != b
    # Both should still strip fragments
    c = canon("https://web.archive.org/web/20200101id_/https://x.org/foo.pdf#frag")
    assert c == a


def test_handles_empty_input():
    assert canon("") == ""


def test_handles_malformed_url_gracefully():
    """Unparseable URL should fall through unchanged."""
    out = canon("not-a-url")
    # Either returns the original or a normalized empty form — but doesn't
    # raise
    assert isinstance(out, str)


def test_lowercases_scheme():
    assert canon("HTTPS://x.org/foo.pdf").startswith("https://")
