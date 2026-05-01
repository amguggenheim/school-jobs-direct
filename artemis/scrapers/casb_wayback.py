"""Artemis — CASB / state-level Wayback search.

The Colorado Association of School Boards (CASB) and a couple of related
statewide associations occasionally archive member-district negotiated
agreements for reference. Their public sites churn (URLs change every few
years), so the live versions usually 404 — but Wayback often has them.

Strategy: run a Wayback CDX query against each CASB-class domain for PDFs
that mention the target district name. We reuse `wayback._cdx_fetch` and
its rate-limit / IP-throttle protection so this scraper can't independently
hammer Wayback.

This is a focused complement to the per-district `wayback` scraper:
  - `wayback.discover` searches the *district's own* domain.
  - This searches *statewide associations* that aggregate across districts.

Most CO districts won't have a hit here. The ones that do tend to be the
mid-sized districts whose own websites changed CMS but whose CBAs stayed
stable enough that CASB linked them.
"""
from __future__ import annotations

import logging
import re
import time
from typing import Optional

import requests

logger = logging.getLogger("artemis")


# Statewide associations whose archives sometimes carry district docs.
# Add more cautiously — Wayback CDX is rate-limited per IP, so each domain
# in this list is one more query the run does.
_STATEWIDE_DOMAINS: list[str] = [
    "casb.org",                # Colorado Association of School Boards
    "coloradoasb.org",         # alternate brand
    "coloradoea.org",          # Colorado Education Association (statewide union)
    "cea-online.org",
]

# Pull from the same date window as the per-district wayback scraper —
# 2018+ covers the relevant range. Older snapshots rarely yield wins.
_DATE_FROM = "20180101"
_DATE_TO = "20261231"

_MAX_CANDIDATES_PER_DISTRICT = 15
_BETWEEN_DOMAIN_DELAY_S = 2.0


def _district_tokens(district: str) -> list[str]:
    """Distinctive tokens to look for in CDX URLs/snapshots. We strip
    common stop words ('public schools', 'school district', 'sd') so a
    URL containing 'denver' matches 'Denver Public Schools' even if the
    archive didn't include the full canonical name."""
    if not district:
        return []
    stop = {
        "public", "schools", "school", "district", "sd", "co", "colorado",
        "the", "of", "and", "&",
    }
    raw = re.split(r"[\s\-_/]+", district.lower())
    return [t for t in raw if t and t not in stop and len(t) >= 4]


def _row_matches_district(url: str, tokens: list[str]) -> bool:
    """At least one distinctive district token must appear in the URL."""
    if not tokens:
        return False
    url_lower = url.lower()
    return any(t in url_lower for t in tokens)


def discover(
    district: str,
    session: Optional[requests.Session] = None,
) -> list[dict]:
    """Return CASB / statewide-association Wayback PDF candidates for `district`.

    Honours the wayback module's batch-backoff state — if the IP is
    flagged we short-circuit to [] without making any new requests.
    """
    if not district:
        return []

    tokens = _district_tokens(district)
    if not tokens:
        logger.debug("[%s] casb_wayback: no distinctive tokens — skipping", district)
        return []

    # Late import — wayback owns the CDX fetch and its throttling state.
    from artemis.scrapers import wayback as _wb
    if _wb._batch_backoff_active():
        logger.info("[%s] casb_wayback: wayback in cooldown — skipping", district)
        return []

    raw: list[dict] = []
    for domain in _STATEWIDE_DOMAINS:
        if _wb._batch_backoff_active():
            # Backoff might trip mid-loop if a prior CDX call hits 403/burst
            logger.info(
                "[%s] casb_wayback: cooldown engaged after %s — stopping",
                district, domain,
            )
            break

        try:
            # Single CDX page is enough — these association sites don't
            # archive thousands of PDFs. _cdx_fetch returns a list of rows
            # where row[0] is a header row with field names.
            rows = _wb._cdx_fetch(domain)
        except Exception as exc:
            logger.debug("[%s] casb_wayback: %s CDX failed: %s",
                         district, domain, exc)
            continue
        if not rows or len(rows) < 2:
            continue

        # Skip the header row
        for row in rows[1:]:
            if len(row) < 2:
                continue
            timestamp, original_url = row[0], row[1]
            if not _row_matches_district(original_url, tokens):
                continue
            year = timestamp[:4] if len(timestamp) >= 4 else ""
            wayback_url = f"https://web.archive.org/web/{timestamp}id_/{original_url}"
            filename = original_url.rstrip("/").split("/")[-1] or "document.pdf"
            raw.append({
                "url":     wayback_url,
                "title":   filename,
                "snippet": f"CASB/statewide ({domain}) snapshot {year}",
                "source":  "casb_wayback",
                "year":    year,
            })

        time.sleep(_BETWEEN_DOMAIN_DELAY_S)

    if not raw:
        return []

    from artemis.utils.scorer import score as _score
    for c in raw:
        c["score"] = _score(
            url=c["url"],
            title=c["title"],
            snippet=c["snippet"],
            year=c["year"],
        )

    raw.sort(key=lambda c: (c["score"], c["year"]), reverse=True)
    out = raw[:_MAX_CANDIDATES_PER_DISTRICT]
    logger.info(
        "[%s] casb_wayback: %d candidate(s) across %d statewide domain(s)",
        district, len(out), len(_STATEWIDE_DOMAINS),
    )
    return out
