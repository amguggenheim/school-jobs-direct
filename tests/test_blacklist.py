"""Tests for artemis/utils/blacklist.py — URL blacklist with TTL."""
from __future__ import annotations

import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from artemis.utils.blacklist import Blacklist


class TestBlacklist:
    def test_empty_blacklist(self, tmp_path):
        bl = Blacklist(tmp_path)
        assert len(bl) == 0
        assert not bl.is_blacklisted("https://example.com")

    def test_add_and_check(self, tmp_path):
        bl = Blacklist(tmp_path)
        bl.add("https://example.com/a.pdf", 404)
        assert bl.is_blacklisted("https://example.com/a.pdf")
        assert not bl.is_blacklisted("https://example.com/b.pdf")
        assert len(bl) == 1

    def test_add_duplicate_ignored(self, tmp_path):
        bl = Blacklist(tmp_path)
        bl.add("https://example.com/a.pdf", 404)
        bl.add("https://example.com/a.pdf", 403)
        assert len(bl) == 1

    def test_persists_to_file(self, tmp_path):
        bl = Blacklist(tmp_path)
        bl.add("https://example.com/a.pdf", 404)
        bl.add("https://example.com/b.pdf", 403)

        # New instance should load from file
        bl2 = Blacklist(tmp_path)
        assert len(bl2) == 2
        assert bl2.is_blacklisted("https://example.com/a.pdf")
        assert bl2.is_blacklisted("https://example.com/b.pdf")

    def test_legacy_format_no_tabs(self, tmp_path):
        # Legacy format: plain URL, no tabs
        (tmp_path / "blacklist.txt").write_text("https://old.com/doc.pdf\n")
        bl = Blacklist(tmp_path)
        assert len(bl) == 1
        assert bl.is_blacklisted("https://old.com/doc.pdf")

    def test_legacy_entry_never_expires(self, tmp_path):
        (tmp_path / "blacklist.txt").write_text("https://old.com/doc.pdf\n")
        bl = Blacklist(tmp_path)
        # Legacy entries (ts=0) should never expire
        assert bl.is_blacklisted("https://old.com/doc.pdf")

    def test_ttl_expiry(self, tmp_path):
        bl = Blacklist(tmp_path)
        bl.add("https://example.com/expired.pdf", 404)

        # Simulate time passing beyond TTL
        with patch("artemis.utils.blacklist.time") as mock_time:
            mock_time.time.return_value = time.time() + 999_999_999
            assert not bl.is_blacklisted("https://example.com/expired.pdf")
            # Expired entry should be removed
            assert len(bl) == 0

    def test_ttl_not_expired(self, tmp_path):
        bl = Blacklist(tmp_path)
        bl.add("https://example.com/recent.pdf", 404)
        # Should still be blacklisted (just added)
        assert bl.is_blacklisted("https://example.com/recent.pdf")

    def test_mixed_format_file(self, tmp_path):
        content = (
            "https://legacy.com/a.pdf\n"
            "# comment line\n"
            "\n"
            "https://new.com/b.pdf\t404\t1700000000.0\n"
            "https://new.com/c.pdf\t403\t1700000000.0\n"
        )
        (tmp_path / "blacklist.txt").write_text(content)
        bl = Blacklist(tmp_path)
        assert len(bl) == 3
        assert bl.is_blacklisted("https://legacy.com/a.pdf")

    def test_bad_tsv_values_fallback(self, tmp_path):
        content = "https://bad.com/x.pdf\tnotanumber\talsonotanumber\n"
        (tmp_path / "blacklist.txt").write_text(content)
        bl = Blacklist(tmp_path)
        assert len(bl) == 1
        # Bad parse → ts=0 → legacy/never-expire
        assert bl.is_blacklisted("https://bad.com/x.pdf")

    def test_file_write_error_handled(self, tmp_path):
        bl = Blacklist(tmp_path)
        # Make the file unwritable
        bl.path = Path("/nonexistent/dir/blacklist.txt")
        # Should not raise
        bl.add("https://example.com/fail.pdf", 500)
        # Entry is still in memory
        assert bl.is_blacklisted("https://example.com/fail.pdf")

    def test_load_error_handled(self, tmp_path):
        # Write a file that's a directory to trigger read error
        bad_path = tmp_path / "blacklist.txt"
        bad_path.mkdir()
        # Should not raise
        bl = Blacklist(tmp_path)
        assert len(bl) == 0
