"""Channel silent-failure detection — canaries + distribution monitoring.

In a channel-parallel design, a broken scraper looks identical to "this
channel had nothing to offer." A wayback scraper returning 0 might mean
"district has no Wayback presence" (legit) or "Wayback's CDX endpoint
schema changed and our parser broke" (broken). The orchestrator can't
tell them apart from one run's data.

Two complementary detectors:

  1. Canary check (binary, immediate signal)
     For each channel, we hardcode 1-2 districts where the channel is
     historically known to find candidates. If those districts return
     0 candidates for that channel in the most recent run, the channel
     is broken regardless of run-wide totals. High signal, low complexity.

  2. Distribution drop check (rolling avg, slower signal)
     For each channel, track the rolling 30-day average of candidates
     found per district. Alert when the latest run drops > 50% from
     that baseline. Catches partial degradations (HTML structure shift,
     pagination break, API tweak) that the canary check would miss
     because canaries returned non-zero just barely.

Reads from the existing `artemis_source_runs` table — no new schema.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger("artemis")


# Channel → list of canary district names. A canary is a district where
# the channel has historically been productive — if it returns 0 here,
# the channel is broken, full stop. Keep this short (1-2 per channel)
# and update when new state expansions land.
_CHANNEL_CANARIES: dict[str, list[str]] = {
    # Wayback: Eagle County's HR finance subdir is reliably archived.
    "wayback":      ["Eagle County Schools RE-50J", "Lewis-Palmer SD 38"],
    # NCTQ: Denver + Cherry Creek are both in their database.
    "nctq":         ["Denver Public Schools", "Cherry Creek Schools"],
    # Direct crawl: BVSD's HR pages are stable and have predictable PDF
    # links; Mapleton's salary page is also reliable.
    "direct":       ["Boulder Valley SD", "Mapleton Public Schools"],
    # ProPublica 990: NEA-affiliated CO locals have public 990 PDFs
    # via Nonprofit Explorer. Denver's CTA is a strong canary.
    "propublica_990": ["Denver Public Schools"],
    # Union associations: Aurora's union site (auroraea.org) is the most
    # reliable in our seed registry.
    "union_associations": ["Aurora Public Schools"],
    # NB: DDG / Bing not canaried — they're rate-limited often enough
    # that 0 candidates in one run is normal noise. Distribution drop
    # check is the right detector for those.
    # NB: BoardDocs / Diligent / BoardBook not canaried — only fire for
    # districts whose portal_type matches, so canary noise is high.
}


# What counts as "broken" — if the most recent N runs for ALL canary
# districts of a channel all returned 0 candidates, the channel is dead.
_CANARY_LOOKBACK_RUNS = 2


@dataclass
class CanaryVerdict:
    channel: str
    status: str  # "ok" | "degraded" | "broken" | "unknown"
    canary_districts_checked: int
    canary_districts_zero: int
    last_seen_candidates: dict  # district → most-recent candidates_found
    reason: str

    def to_dict(self) -> dict:
        return {
            "channel": self.channel,
            "status": self.status,
            "checked": self.canary_districts_checked,
            "zero": self.canary_districts_zero,
            "last_seen": self.last_seen_candidates,
            "reason": self.reason,
        }


def check_channel(db, channel: str) -> CanaryVerdict:
    """Run the canary check for one channel.

    Returns:
      ok       — at least one canary district returned ≥1 candidate
      degraded — half-or-more canaries returned 0 (partial signal)
      broken   — every canary returned 0
      unknown  — no canaries configured, or no recent runs found
    """
    canaries = _CHANNEL_CANARIES.get(channel)
    if not canaries:
        return CanaryVerdict(channel, "unknown", 0, 0, {}, "no canaries configured")

    last_seen: dict[str, int] = {}
    no_data: list[str] = []

    for district in canaries:
        try:
            runs = db.get_latest_source_errors(district)
        except Exception as exc:
            logger.warning(
                "canary: %s/%s — get_latest_source_errors failed: %s",
                channel, district, exc,
            )
            no_data.append(district)
            continue

        # Filter to the channel of interest, take most recent run.
        rows = [r for r in (runs or []) if r.get("scraper") == channel]
        if not rows:
            no_data.append(district)
            continue
        last_seen[district] = int(rows[0].get("candidates_found") or 0)

    checked = len(last_seen)
    if checked == 0:
        return CanaryVerdict(
            channel, "unknown", 0, 0, {},
            f"no recent runs for any of {len(canaries)} canary districts",
        )

    zero = sum(1 for v in last_seen.values() if v == 0)
    if zero == checked:
        return CanaryVerdict(
            channel, "broken", checked, zero, last_seen,
            f"all {checked} canary districts returned 0 candidates "
            f"(districts: {', '.join(last_seen.keys())})",
        )
    if zero >= max(1, checked // 2):
        return CanaryVerdict(
            channel, "degraded", checked, zero, last_seen,
            f"{zero}/{checked} canary districts returned 0",
        )
    return CanaryVerdict(
        channel, "ok", checked, zero, last_seen,
        f"{checked - zero}/{checked} canaries returned ≥1 candidate",
    )


def check_all_channels(db) -> list[CanaryVerdict]:
    """Run canary checks for every configured channel. Returns one verdict
    per channel, in the order channels are declared in _CHANNEL_CANARIES."""
    return [check_channel(db, ch) for ch in _CHANNEL_CANARIES]


def distribution_drop_for_channel(
    db,
    channel: str,
    *,
    current_total: int,
    days: int = 30,
    minimum_baseline: int = 3,
) -> Optional[float]:
    """Return the fractional drop from the rolling avg, or None when the
    baseline is too thin to be meaningful.

    A return value of 0.0 means current matches baseline; 0.5 means the
    current total is half the baseline (50% drop). The orchestrator alerts
    when this exceeds 0.5 AND the baseline was ≥ `minimum_baseline`.

    If `current_total` is 0 (channel returned nothing in the latest run),
    the canary check is the right detector — distribution check returns
    None in that case to avoid double-alerting.
    """
    if current_total <= 0:
        return None
    try:
        stats = db.get_artemis_source_stats(days=days)
    except Exception as exc:
        logger.warning("distribution_drop: stats query failed: %s", exc)
        return None

    rows_for_channel = [r for r in (stats or []) if r.get("scraper") == channel]
    if not rows_for_channel:
        return None

    # Average candidates_found per district over the window (excluding the
    # latest run, which is `current_total`). Naive but adequate first-pass.
    total_cand = sum(int(r.get("total_candidates") or 0) for r in rows_for_channel)
    total_runs = sum(int(r.get("attempts") or 0) for r in rows_for_channel)
    if total_runs <= 0:
        return None
    baseline_avg = total_cand / total_runs
    if baseline_avg < minimum_baseline:
        return None  # baseline too thin to compute a meaningful drop

    drop = (baseline_avg - current_total) / baseline_avg
    return max(0.0, drop)


__all__ = [
    "CanaryVerdict",
    "check_channel",
    "check_all_channels",
    "distribution_drop_for_channel",
]
