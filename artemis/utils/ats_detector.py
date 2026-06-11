"""
ATS (Applicant Tracking System) platform detector.

Detects which job posting platform a district uses by sniffing their website HTML.
Supports: AppliTrack, Workday, PeopleSoft, Oracle HCM, JazzHR, Paradox, SchoolSpring,
EdJoin, RedRover, and others.

Usage:
    ats = detect_ats("https://example.edu", "Example SD")
    grouped = group_districts_by_ats([
        {"name": "District A", "website_url": "..."},
        {"name": "District B", "website_url": "..."},
    ])
"""

from __future__ import annotations

import logging
import re
from enum import Enum
from typing import Optional

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)


class ATS(str, Enum):
    """Job posting platforms (ATS) used by school districts."""

    APPLITRACK = "applitrack"
    WORKDAY = "workday"
    PEOPLESOFT = "peoplesoft"
    ORACLE_HCM = "oracle_hcm"
    JAZZHR = "jazzhr"
    PARADOX = "paradox"
    SCHOOLSPRING = "schoolspring"
    EDJOIN = "edjoin"
    REDROVER = "redrover"
    UNKNOWN = "unknown"

    def __str__(self) -> str:
        return self.value


def detect_ats(
    district_website_url: str, district_name: str = "", timeout: int = 5
) -> ATS:
    """
    Detect ATS platform by visiting district website and sniffing HTML/URLs.

    Attempts to fetch the main district website and searches for indicators of
    various ATS platforms. Returns UNKNOWN if unreachable or no ATS detected.

    Args:
        district_website_url: Main district website URL (must start with http/https)
        district_name: District name for logging context
        timeout: Request timeout in seconds (default 5)

    Returns:
        ATS enum value (UNKNOWN if detection fails or no ATS found)
    """

    if not district_website_url or not (
        district_website_url.startswith("http://")
        or district_website_url.startswith("https://")
    ):
        logger.debug(f"{district_name}: invalid URL, returning UNKNOWN")
        return ATS.UNKNOWN

    try:
        # Fetch the main page
        resp = requests.get(
            district_website_url, timeout=timeout, allow_redirects=True
        )
        resp.raise_for_status()
        html = resp.text

        # Quick regex sniffs on raw HTML (before parsing, for speed)
        ats_patterns = [
            (r"applitrack", ATS.APPLITRACK),
            (r"workday\.com", ATS.WORKDAY),
            (r"peoplesoft", ATS.PEOPLESOFT),
            (r"oracle.*hcm", ATS.ORACLE_HCM),
            (r"jazzhr", ATS.JAZZHR),
            (r"paradox|infor", ATS.PARADOX),
            (r"schoolspring", ATS.SCHOOLSPRING),
            (r"edjoin", ATS.EDJOIN),
            (r"redrover", ATS.REDROVER),
        ]

        html_lower = html.lower()
        for pattern, ats in ats_patterns:
            if re.search(pattern, html_lower):
                logger.info(f"{district_name}: detected {ats.value}")
                return ats

        # Parse HTML for deeper search (links, text nodes)
        try:
            soup = BeautifulSoup(html, "html.parser")
            all_links = " ".join([a.get("href", "") for a in soup.find_all("a")])
            all_links_lower = all_links.lower()

            # Check links again with more patterns
            for pattern, ats in ats_patterns:
                if re.search(pattern, all_links_lower):
                    logger.info(f"{district_name}: detected {ats.value} (in links)")
                    return ats
        except Exception as parse_err:
            logger.debug(
                f"{district_name}: HTML parse failed, continuing: {parse_err}"
            )

        logger.debug(f"{district_name}: no ATS detected")
        return ATS.UNKNOWN

    except requests.exceptions.Timeout:
        logger.warning(f"{district_name}: request timeout")
        return ATS.UNKNOWN
    except requests.exceptions.ConnectionError as e:
        logger.warning(f"{district_name}: connection error: {e}")
        return ATS.UNKNOWN
    except requests.exceptions.HTTPError as e:
        logger.warning(f"{district_name}: HTTP error: {e}")
        return ATS.UNKNOWN
    except Exception as e:
        logger.warning(f"{district_name}: ATS detection failed: {e}")
        return ATS.UNKNOWN


def group_districts_by_ats(districts: list[dict]) -> dict[ATS, list[dict]]:
    """
    Group districts by detected ATS platform.

    Iterates through a list of districts, detects each one's ATS, and groups
    the results by platform. All detected platforms get entries (even if empty).

    Args:
        districts: List of dicts with keys: 'name' (or 'district'), 'website_url'

    Returns:
        Dict mapping ATS -> list of districts using that ATS
    """
    grouped = {ats: [] for ats in ATS}

    for dist in districts:
        district_name = dist.get("name") or dist.get("district", "Unknown")
        website_url = dist.get("website_url", "")
        ats = detect_ats(website_url, district_name)
        grouped[ats].append(dist)

    return grouped
