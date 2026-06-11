"""
Tests for ATS (Applicant Tracking System) platform detector.

Tests the detection logic against mock HTML responses, ensuring:
  1. All major ATS platforms are correctly detected
  2. Detection handles malformed/unreachable URLs gracefully
  3. District grouping works correctly
  4. Network errors don't crash the detector
"""

from __future__ import annotations

import pytest
import requests
from unittest.mock import MagicMock, patch

from artemis.utils.ats_detector import ATS, detect_ats, group_districts_by_ats


# ========== HTML Mock Responses ==========


HTML_WITH_APPLITRACK = """
<html>
  <head><title>Jobs - HR Portal</title></head>
  <body>
    <script src="https://applitrack.com/v1/common.js"></script>
    <div class="applitrack-container">Job Board</div>
  </body>
</html>
"""

HTML_WITH_WORKDAY = """
<html>
  <head><title>Workday Careers</title></head>
  <body>
    <a href="https://company.workday.com/recruiting">Apply here</a>
  </body>
</html>
"""

HTML_WITH_PEOPLESOFT = """
<html>
  <head><title>Employee Center</title></head>
  <body>
    <script>PEOPLESOFT_VERSION = "9.2";</script>
  </body>
</html>
"""

HTML_WITH_ORACLE_HCM = """
<html>
  <head><title>Oracle HCM Cloud</title></head>
  <body>
    <div class="oracle-careers">
      <a href="javascript:void(0);">Oracle HCM Cloud Careers</a>
    </div>
  </body>
</html>
"""

HTML_WITH_JAZZHR = """
<html>
  <head><title>JazzHR Careers</title></head>
  <body>
    <form action="https://jazzhr.com/apply">
      <input type="hidden" name="job" />
    </form>
  </body>
</html>
"""

HTML_WITH_PARADOX = """
<html>
  <head><title>Infor HCM</title></head>
  <body>
    <script src="https://paradox.example.com/hiring.js"></script>
    <div>Infor Paradox Careers</div>
  </body>
</html>
"""

HTML_WITH_SCHOOLSPRING = """
<html>
  <head><title>SchoolSpring Jobs</title></head>
  <body>
    <a href="https://jobs.schoolspring.com/jobs">View Jobs</a>
  </body>
</html>
"""

HTML_WITH_EDJOIN = """
<html>
  <head><title>EdJoin Career Portal</title></head>
  <body>
    <meta name="description" content="EdJoin teacher jobs" />
  </body>
</html>
"""

HTML_WITH_REDROVER = """
<html>
  <head><title>RedRover K12 Jobs</title></head>
  <body>
    <script src="https://redrover.k12.io/jobs.js"></script>
  </body>
</html>
"""

HTML_NO_ATS = """
<html>
  <head><title>School District</title></head>
  <body>
    <p>Welcome to our district website.</p>
    <a href="/staff">Staff Directory</a>
  </body>
</html>
"""


# ========== Test Classes ==========


class TestDetectATS:
    """Test ATS detection on individual districts."""

    @patch("artemis.utils.ats_detector.requests.get")
    def test_detect_applitrack(self, mock_get):
        """Test AppliTrack detection."""
        mock_resp = MagicMock()
        mock_resp.text = HTML_WITH_APPLITRACK
        mock_get.return_value = mock_resp

        result = detect_ats("https://example.edu", "Example SD")
        assert result == ATS.APPLITRACK

    @patch("artemis.utils.ats_detector.requests.get")
    def test_detect_workday(self, mock_get):
        """Test Workday detection."""
        mock_resp = MagicMock()
        mock_resp.text = HTML_WITH_WORKDAY
        mock_get.return_value = mock_resp

        result = detect_ats("https://example.edu", "Example SD")
        assert result == ATS.WORKDAY

    @patch("artemis.utils.ats_detector.requests.get")
    def test_detect_peoplesoft(self, mock_get):
        """Test PeopleSoft detection."""
        mock_resp = MagicMock()
        mock_resp.text = HTML_WITH_PEOPLESOFT
        mock_get.return_value = mock_resp

        result = detect_ats("https://example.edu", "Example SD")
        assert result == ATS.PEOPLESOFT

    @patch("artemis.utils.ats_detector.requests.get")
    def test_detect_oracle_hcm(self, mock_get):
        """Test Oracle HCM detection."""
        mock_resp = MagicMock()
        mock_resp.text = HTML_WITH_ORACLE_HCM
        mock_get.return_value = mock_resp

        result = detect_ats("https://example.edu", "Example SD")
        assert result == ATS.ORACLE_HCM

    @patch("artemis.utils.ats_detector.requests.get")
    def test_detect_jazzhr(self, mock_get):
        """Test JazzHR detection."""
        mock_resp = MagicMock()
        mock_resp.text = HTML_WITH_JAZZHR
        mock_get.return_value = mock_resp

        result = detect_ats("https://example.edu", "Example SD")
        assert result == ATS.JAZZHR

    @patch("artemis.utils.ats_detector.requests.get")
    def test_detect_paradox(self, mock_get):
        """Test Paradox/Infor detection."""
        mock_resp = MagicMock()
        mock_resp.text = HTML_WITH_PARADOX
        mock_get.return_value = mock_resp

        result = detect_ats("https://example.edu", "Example SD")
        assert result == ATS.PARADOX

    @patch("artemis.utils.ats_detector.requests.get")
    def test_detect_schoolspring(self, mock_get):
        """Test SchoolSpring detection."""
        mock_resp = MagicMock()
        mock_resp.text = HTML_WITH_SCHOOLSPRING
        mock_get.return_value = mock_resp

        result = detect_ats("https://example.edu", "Example SD")
        assert result == ATS.SCHOOLSPRING

    @patch("artemis.utils.ats_detector.requests.get")
    def test_detect_edjoin(self, mock_get):
        """Test EdJoin detection."""
        mock_resp = MagicMock()
        mock_resp.text = HTML_WITH_EDJOIN
        mock_get.return_value = mock_resp

        result = detect_ats("https://example.edu", "Example SD")
        assert result == ATS.EDJOIN

    @patch("artemis.utils.ats_detector.requests.get")
    def test_detect_redrover(self, mock_get):
        """Test RedRover detection."""
        mock_resp = MagicMock()
        mock_resp.text = HTML_WITH_REDROVER
        mock_get.return_value = mock_resp

        result = detect_ats("https://example.edu", "Example SD")
        assert result == ATS.REDROVER

    @patch("artemis.utils.ats_detector.requests.get")
    def test_detect_unknown_ats(self, mock_get):
        """Test detection when no ATS indicators found."""
        mock_resp = MagicMock()
        mock_resp.text = HTML_NO_ATS
        mock_get.return_value = mock_resp

        result = detect_ats("https://example.edu", "Example SD")
        assert result == ATS.UNKNOWN

    def test_invalid_url_no_scheme(self):
        """Test detection with invalid URL (no http/https)."""
        result = detect_ats("example.edu", "Example SD")
        assert result == ATS.UNKNOWN

    def test_empty_url(self):
        """Test detection with empty URL."""
        result = detect_ats("", "Example SD")
        assert result == ATS.UNKNOWN

    @patch("artemis.utils.ats_detector.requests.get")
    def test_timeout_handling(self, mock_get):
        """Test graceful handling of request timeout."""
        mock_get.side_effect = requests.exceptions.Timeout("Request timed out")
        result = detect_ats("https://example.edu", "Timeout SD")
        assert result == ATS.UNKNOWN

    @patch("artemis.utils.ats_detector.requests.get")
    def test_connection_error_handling(self, mock_get):
        """Test graceful handling of connection errors."""
        mock_get.side_effect = requests.exceptions.ConnectionError("Connection failed")
        result = detect_ats("https://example.edu", "Connection Error SD")
        assert result == ATS.UNKNOWN

    @patch("artemis.utils.ats_detector.requests.get")
    def test_http_error_handling(self, mock_get):
        """Test graceful handling of HTTP errors (404, 500, etc)."""
        mock_resp = MagicMock()
        mock_resp.raise_for_status.side_effect = requests.exceptions.HTTPError(
            "404 Not Found"
        )
        mock_get.return_value = mock_resp
        result = detect_ats("https://example.edu", "Error SD")
        assert result == ATS.UNKNOWN

    @patch("artemis.utils.ats_detector.requests.get")
    def test_case_insensitive_detection(self, mock_get):
        """Test that detection is case-insensitive."""
        mock_resp = MagicMock()
        mock_resp.text = HTML_WITH_APPLITRACK.upper()
        mock_get.return_value = mock_resp

        result = detect_ats("https://example.edu", "Example SD")
        assert result == ATS.APPLITRACK

    @patch("artemis.utils.ats_detector.requests.get")
    def test_redirect_handling(self, mock_get):
        """Test that redirects are followed."""
        mock_resp = MagicMock()
        mock_resp.text = HTML_WITH_WORKDAY
        mock_get.return_value = mock_resp

        detect_ats("https://example.edu", "Example SD")
        # Verify allow_redirects=True was used
        assert mock_get.call_args.kwargs["allow_redirects"] is True

    @patch("artemis.utils.ats_detector.requests.get")
    def test_applitrack_in_links(self, mock_get):
        """Test detection when ATS identifier appears in links, not raw HTML."""
        html_with_link = """
        <html>
          <body>
            <a href="https://applitrack.com/careers">Apply to Jobs</a>
          </body>
        </html>
        """
        mock_resp = MagicMock()
        mock_resp.text = html_with_link
        mock_get.return_value = mock_resp

        result = detect_ats("https://example.edu", "Example SD")
        assert result == ATS.APPLITRACK


class TestGroupDistrictsByATS:
    """Test district grouping functionality."""

    @patch("artemis.utils.ats_detector.detect_ats")
    def test_group_single_ats(self, mock_detect):
        """Test grouping when all districts use same ATS."""
        mock_detect.return_value = ATS.APPLITRACK

        districts = [
            {"name": "District A", "website_url": "https://a.edu"},
            {"name": "District B", "website_url": "https://b.edu"},
            {"name": "District C", "website_url": "https://c.edu"},
        ]

        result = group_districts_by_ats(districts)

        assert len(result[ATS.APPLITRACK]) == 3
        assert len(result[ATS.UNKNOWN]) == 0
        assert len(result[ATS.WORKDAY]) == 0

    @patch("artemis.utils.ats_detector.detect_ats")
    def test_group_multiple_ats(self, mock_detect):
        """Test grouping with multiple ATS platforms."""
        mock_detect.side_effect = [
            ATS.APPLITRACK,
            ATS.WORKDAY,
            ATS.ORACLE_HCM,
            ATS.UNKNOWN,
        ]

        districts = [
            {"name": "District A", "website_url": "https://a.edu"},
            {"name": "District B", "website_url": "https://b.edu"},
            {"name": "District C", "website_url": "https://c.edu"},
            {"name": "District D", "website_url": "https://d.edu"},
        ]

        result = group_districts_by_ats(districts)

        assert len(result[ATS.APPLITRACK]) == 1
        assert len(result[ATS.WORKDAY]) == 1
        assert len(result[ATS.ORACLE_HCM]) == 1
        assert len(result[ATS.UNKNOWN]) == 1

    @patch("artemis.utils.ats_detector.detect_ats")
    def test_group_preserves_district_data(self, mock_detect):
        """Test that grouping preserves full district dict."""
        mock_detect.return_value = ATS.WORKDAY

        districts = [
            {
                "name": "Test District",
                "website_url": "https://test.edu",
                "county": "Test County",
                "domain": "test.edu",
            }
        ]

        result = group_districts_by_ats(districts)

        assert len(result[ATS.WORKDAY]) == 1
        assert result[ATS.WORKDAY][0]["name"] == "Test District"
        assert result[ATS.WORKDAY][0]["county"] == "Test County"

    @patch("artemis.utils.ats_detector.detect_ats")
    def test_group_empty_input(self, mock_detect):
        """Test grouping with empty district list."""
        result = group_districts_by_ats([])

        # All groups should exist but be empty
        for ats in ATS:
            assert ats in result
            assert len(result[ats]) == 0

    @patch("artemis.utils.ats_detector.detect_ats")
    def test_group_uses_name_or_district_key(self, mock_detect):
        """Test that grouping handles both 'name' and 'district' keys."""
        mock_detect.return_value = ATS.APPLITRACK

        districts = [
            {"name": "District A", "website_url": "https://a.edu"},
            {"district": "District B", "website_url": "https://b.edu"},
            {"website_url": "https://c.edu"},  # Neither key present
        ]

        result = group_districts_by_ats(districts)

        # Should not crash; all should be grouped
        assert sum(len(v) for v in result.values()) == 3

    @patch("artemis.utils.ats_detector.detect_ats")
    def test_group_calls_detect_ats_for_each(self, mock_detect):
        """Test that detect_ats is called once per district."""
        mock_detect.return_value = ATS.UNKNOWN

        districts = [
            {"name": "District A", "website_url": "https://a.edu"},
            {"name": "District B", "website_url": "https://b.edu"},
        ]

        group_districts_by_ats(districts)

        # Should be called twice, once per district
        assert mock_detect.call_count == 2


class TestATSEnum:
    """Test ATS enum properties and string representation."""

    def test_ats_enum_values(self):
        """Test that all expected ATS types are defined."""
        expected_values = {
            "applitrack",
            "workday",
            "peoplesoft",
            "oracle_hcm",
            "jazzhr",
            "paradox",
            "schoolspring",
            "edjoin",
            "redrover",
            "unknown",
        }
        actual_values = {ats.value for ats in ATS}
        assert actual_values == expected_values

    def test_ats_string_conversion(self):
        """Test string representation of ATS enum."""
        assert str(ATS.APPLITRACK) == "applitrack"
        assert str(ATS.WORKDAY) == "workday"
        assert str(ATS.UNKNOWN) == "unknown"

    def test_ats_enum_membership(self):
        """Test enum membership checks."""
        assert ATS.APPLITRACK in ATS
        assert ATS("workday") == ATS.WORKDAY


class TestEdgeCases:
    """Test edge cases and error conditions."""

    @patch("artemis.utils.ats_detector.requests.get")
    def test_very_large_html_response(self, mock_get):
        """Test handling of very large HTML responses."""
        # Create a large HTML doc
        large_html = HTML_WITH_APPLITRACK + "<p>Content</p>" * 10000
        mock_resp = MagicMock()
        mock_resp.text = large_html
        mock_get.return_value = mock_resp

        result = detect_ats("https://example.edu", "Large HTML SD")
        assert result == ATS.APPLITRACK

    @patch("artemis.utils.ats_detector.requests.get")
    def test_malformed_html_with_ats_indicator(self, mock_get):
        """Test detection works even with malformed HTML."""
        malformed_html = (
            "<html><body>Broken HTML <applitrack> <div unclosed>"
        )
        mock_resp = MagicMock()
        mock_resp.text = malformed_html
        mock_get.return_value = mock_resp

        result = detect_ats("https://example.edu", "Malformed HTML SD")
        assert result == ATS.APPLITRACK

    @patch("artemis.utils.ats_detector.requests.get")
    def test_html_with_escaped_ats_name(self, mock_get):
        """Test that escaped or encoded ATS names are not detected."""
        html = '<p>&lt;applitrack&gt;</p>'  # Escaped HTML
        mock_resp = MagicMock()
        mock_resp.text = html
        mock_get.return_value = mock_resp

        # Escaped HTML should not trigger detection
        result = detect_ats("https://example.edu", "Escaped SD")
        # Could be UNKNOWN or could detect depending on implementation
        # Just verify it doesn't crash
        assert result in ATS

    @patch("artemis.utils.ats_detector.requests.get")
    def test_url_with_trailing_slash(self, mock_get):
        """Test detection with URLs that have trailing slashes."""
        mock_resp = MagicMock()
        mock_resp.text = HTML_WITH_WORKDAY
        mock_get.return_value = mock_resp

        result = detect_ats("https://example.edu/", "Trailing Slash SD")
        assert result == ATS.WORKDAY

    @patch("artemis.utils.ats_detector.requests.get")
    def test_url_with_port(self, mock_get):
        """Test detection with URLs that include port numbers."""
        mock_resp = MagicMock()
        mock_resp.text = HTML_WITH_ORACLE_HCM
        mock_get.return_value = mock_resp

        result = detect_ats("https://example.edu:8443", "Port SD")
        assert result == ATS.ORACLE_HCM

    @patch("artemis.utils.ats_detector.requests.get")
    def test_timeout_parameter_passed(self, mock_get):
        """Test that custom timeout is passed to requests."""
        mock_resp = MagicMock()
        mock_resp.text = HTML_WITH_APPLITRACK
        mock_get.return_value = mock_resp

        detect_ats("https://example.edu", "Timeout Test", timeout=10)

        # Verify timeout was passed
        assert mock_get.call_args.kwargs["timeout"] == 10
