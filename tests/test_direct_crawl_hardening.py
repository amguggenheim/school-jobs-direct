"""Hardening tests for artemis.scrapers.direct_crawl and artemis.utils.downloader.

Covers:
  - _fetch_html_with_url returns final URL after redirect
  - _same_domain works against the post-redirect netloc
  - Cross-domain redirect logs WARNING from discover()
  - Downloader: specific exception types produce specific log messages
  - _fetch_html exhaustion logs WARNING (not DEBUG)
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))


def _resp(text="", status=200, url=None):
    r = MagicMock()
    r.status_code = status
    r.text = text
    r.url = url or "https://example.com/"
    r.raise_for_status = MagicMock()
    return r


# ---------------------------------------------------------------------------
# direct_crawl: redirect / final-URL handling
# ---------------------------------------------------------------------------


class TestFetchHtmlWithUrl:
    def test_returns_final_url_after_redirect(self):
        from artemis.scrapers import direct_crawl as dc
        sess = MagicMock()
        sess.get.return_value = _resp(
            text="<html>migrated</html>",
            status=200,
            url="https://wps.org/",
        )
        html, final_url = dc._fetch_html_with_url("https://westminsterpublicschools.org/", sess)
        assert html == "<html>migrated</html>"
        assert final_url == "https://wps.org/"

    def test_returns_none_on_failure(self):
        from artemis.scrapers import direct_crawl as dc
        sess = MagicMock()
        sess.get.side_effect = requests.ConnectionError("boom")
        html, final_url = dc._fetch_html_with_url("https://nope.example/", sess, retries=0)
        assert html is None
        assert final_url is None

    def test_exhaustion_logs_warning(self, caplog):
        from artemis.scrapers import direct_crawl as dc
        sess = MagicMock()
        sess.get.side_effect = requests.ConnectionError("dns failure")
        with patch.object(dc.time, "sleep"):
            with caplog.at_level(logging.WARNING, logger="artemis"):
                html, final_url = dc._fetch_html_with_url(
                    "https://broken.example/hr", sess, retries=1,
                )
        assert html is None
        assert final_url is None
        warning_records = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert any("Direct fetch failed" in r.getMessage() for r in warning_records)
        # Exception class is captured
        assert any("ConnectionError" in r.getMessage() for r in warning_records)

    def test_legacy_fetch_html_returns_text_only(self):
        from artemis.scrapers import direct_crawl as dc
        sess = MagicMock()
        sess.get.return_value = _resp(text="hello", url="https://x.test/")
        result = dc._fetch_html("https://x.test/", sess)
        assert result == "hello"


class TestSameDomainPostRedirect:
    def test_same_domain_uses_redirected_netloc(self):
        from artemis.scrapers.direct_crawl import _same_domain
        # After redirect from old.org → new.org, links on new.org should match
        assert _same_domain("https://hr.new.org/jobs", "new.org") is True
        assert _same_domain("https://new.org/about", "new.org") is True
        # Old domain links should NOT match the new netloc
        assert _same_domain("https://old.org/page", "new.org") is False


class TestDiscoverDomainMigration:
    def test_cross_domain_redirect_logs_warning(self, caplog):
        from artemis.scrapers import direct_crawl as dc

        sess = MagicMock()
        # Homepage fetch returns redirected URL
        homepage_html = '<html><body><a href="/hr">HR</a></body></html>'
        sess.get.return_value = _resp(
            text=homepage_html,
            status=200,
            url="https://wps.org/",
        )

        with patch.object(dc.time, "sleep"), \
             patch.object(dc, "_robots_allows", return_value=True), \
             patch.object(dc, "_parse_sitemap", return_value=[]), \
             patch.object(dc, "_edlio_pdf_links", return_value=[]):
            with caplog.at_level(logging.WARNING, logger="artemis"):
                dc.discover(
                    "Westminster",
                    "https://westminsterpublicschools.org/",
                    session=sess,
                )

        warning_msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any("Domain migration detected" in m for m in warning_msgs)
        assert any("westminsterpublicschools.org" in m and "wps.org" in m for m in warning_msgs)

    def test_www_to_apex_does_not_warn(self, caplog):
        """www.x.org → x.org is the same registrable domain — no warning."""
        from artemis.scrapers import direct_crawl as dc

        sess = MagicMock()
        sess.get.return_value = _resp(
            text="<html></html>",
            status=200,
            url="https://district.org/",
        )
        with patch.object(dc.time, "sleep"), \
             patch.object(dc, "_robots_allows", return_value=True), \
             patch.object(dc, "_parse_sitemap", return_value=[]), \
             patch.object(dc, "_edlio_pdf_links", return_value=[]):
            with caplog.at_level(logging.WARNING, logger="artemis"):
                dc.discover("D", "https://www.district.org/", session=sess)

        warning_msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert not any("Domain migration" in m for m in warning_msgs)


# ---------------------------------------------------------------------------
# downloader: specific exception logging
# ---------------------------------------------------------------------------


class TestDownloaderExceptionLogging:
    @pytest.fixture
    def fake_setup(self, tmp_path):
        from artemis.utils import downloader as dl
        from artemis.utils.manifest import Manifest

        manifest = MagicMock(spec=Manifest)
        manifest.already_have_url.return_value = False
        manifest.already_have_hash.return_value = False

        # Disable blacklist for these tests
        with patch.object(dl, "_blacklist", None):
            yield dl, manifest, tmp_path

    def _run(self, dl, manifest, tmp_path, side_effect):
        sess = MagicMock()
        sess.get.side_effect = side_effect
        with patch.object(dl.time, "sleep"):
            return dl.download_pdf(
                url="https://x.test/file.pdf",
                district="D",
                source="direct",
                dest_dir=tmp_path / "out",
                manifest=manifest,
                session=sess,
            )

    def test_timeout_logs_timeout_message(self, fake_setup, caplog):
        dl, manifest, tmp_path = fake_setup
        with caplog.at_level(logging.WARNING, logger="artemis"):
            result = self._run(dl, manifest, tmp_path,
                               requests.exceptions.Timeout("read timed out"))
        assert result is False
        msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any("Timeout" in m for m in msgs)

    def test_connection_error_logs_connection_message(self, fake_setup, caplog):
        dl, manifest, tmp_path = fake_setup
        with caplog.at_level(logging.WARNING, logger="artemis"):
            result = self._run(dl, manifest, tmp_path,
                               requests.exceptions.ConnectionError("dns"))
        assert result is False
        msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any("ConnectionError" in m for m in msgs)

    def test_generic_request_exception_named(self, fake_setup, caplog):
        dl, manifest, tmp_path = fake_setup

        class WeirdReqExc(requests.exceptions.RequestException):
            pass

        with caplog.at_level(logging.WARNING, logger="artemis"):
            result = self._run(dl, manifest, tmp_path, WeirdReqExc("weird"))
        assert result is False
        msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any("RequestException" in m and "WeirdReqExc" in m for m in msgs)

    def test_unexpected_exception_logs_traceback(self, fake_setup, caplog):
        dl, manifest, tmp_path = fake_setup
        with caplog.at_level(logging.ERROR, logger="artemis"):
            result = self._run(dl, manifest, tmp_path, RuntimeError("unexpected"))
        assert result is False
        # logger.exception logs at ERROR with exc_info attached
        err_records = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert err_records, "expected an ERROR-level record from logger.exception"
        assert any("unexpected" in r.getMessage().lower() for r in err_records)
        assert any(r.exc_info is not None for r in err_records)
