"""Uncertainty cluster flagger.

Find *systematic confusion patterns* — clusters of similarly-shaped titles
that the categorization system is repeatedly uncertain about. Run weekly
via APScheduler; Slacks the top flagged clusters so you can decide whether
to add an explicit category override or refine a category boundary.

This is the difference between:
  - "this exact job was unclear" (noise)
  - "jobs containing this structure are unclear" (signal)

How signatures work
-------------------
For each title in the cache, compute a small set of boolean feature flags
(has_tosa, has_coordinator, has_special_ed, has_instructional, etc.). The
signature is the tuple of flags that fired — titles with the same set of
flags fall into the same bucket regardless of exact wording.

A cluster is flagged when:
  - count >= MIN_CLUSTER_SIZE (default 20)
  - AND uncertainty_rate >= MIN_UNCERTAINTY_RATE (default 0.25)
  - over the lookback window (default 30 days)

Where uncertainty for a row means any of:
  - cached as __UNKNOWN__
  - source='gemini' AND confidence < 0.85
  - cached as __EXCLUDED__ via Gemini (not regex) — those are LLM judgment calls

Output: returns a structured report; if SLACK_WEBHOOK_URL is configured
and clusters were flagged, posts a summary line.
"""

from __future__ import annotations

import logging
import os
import sys
from collections import defaultdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from storage.postgres_db import PostgresDB  # noqa: E402
from utils.slack import notify as slack_notify  # noqa: E402

logger = logging.getLogger(__name__)

MIN_CLUSTER_SIZE = 20
MIN_UNCERTAINTY_RATE = 0.25
LOOKBACK_DAYS = 30


# Feature extractors. Each returns a flag string when present, else None.
# Order matters only for output stability — signatures are sorted before use.
_FEATURES: list[tuple[str, list[str]]] = [
    ("has_tosa",          ["tosa"]),
    ("has_coordinator",   ["coordinator"]),
    ("has_facilitator",   ["facilitator"]),
    ("has_specialist",    ["specialist"]),
    ("has_manager",       ["manager"]),
    ("has_instructor",    ["instructor"]),
    ("has_supervisor",    ["supervisor"]),
    ("has_director",      ["director"]),
    ("has_lead",          ["lead "]),  # space disambiguates from "leader"
    ("has_special_ed",    ["special education", "sped", "special ed "]),
    ("has_elementary",    ["elementary", "kindergarten", "primary"]),
    ("has_secondary",     ["high school", "middle school", "secondary"]),
    ("has_summer",        ["summer", "esy", "extended school year"]),
    ("has_intervention",  ["intervention", "interventionist"]),
    ("has_instructional", ["instructional"]),
    ("has_title_i",       ["title i", "title 1"]),
    ("has_mtss",          ["mtss", "multi-tiered", "multi tiered"]),
    ("has_charter",       ["charter"]),
    ("has_turnaround",    ["turnaround"]),
    ("has_grade_band",    ["k-5", "k-8", "k-12", "6-8", "9-12", "pk-"]),
    ("has_program",       ["program "]),  # space avoids "programmer"
]


def derive_signature(title_lower: str) -> tuple[str, ...]:
    """Return a sorted tuple of feature flags that fire for this title.

    Empty tuple means none of the features matched — those titles are
    unlikely to cluster meaningfully and get bucketed under '<no features>'.
    """
    flags: list[str] = []
    for name, needles in _FEATURES:
        if any(n in title_lower for n in needles):
            flags.append(name)
    return tuple(sorted(flags))


def signature_label(sig: tuple[str, ...]) -> str:
    """Human-readable signature label."""
    if not sig:
        return "<no features>"
    return "+".join(s.replace("has_", "") for s in sig)


def is_uncertain(row: dict) -> bool:
    """Is this cache row uncertain?"""
    cat = row.get("category", "")
    src = row.get("source", "")
    conf = float(row.get("confidence", 0.0))
    if cat == "__UNKNOWN__":
        return True
    if src == "gemini" and conf < 0.85:
        return True
    if cat == "__EXCLUDED__" and src == "gemini":
        return True  # LLM judgment call worth re-examining
    return False


def run_flagger(
    db: PostgresDB,
    *,
    lookback_days: int = LOOKBACK_DAYS,
    min_cluster_size: int = MIN_CLUSTER_SIZE,
    min_rate: float = MIN_UNCERTAINTY_RATE,
) -> dict:
    """Aggregate uncertainty by title signature; flag clusters above thresholds."""
    with db._cursor() as cur:
        cur.execute(
            """
            SELECT title_lower, category, source, confidence, last_seen_at, matched_pattern
              FROM title_categorizations
             WHERE last_seen_at > NOW() - INTERVAL '%s days'
            """,
            (int(lookback_days),),
        )
        rows = [
            {
                "title_lower": r[0],
                "category": r[1],
                "source": r[2],
                "confidence": float(r[3]) if r[3] is not None else 0.0,
                "last_seen_at": r[4],
                "matched_pattern": r[5],
            }
            for r in cur.fetchall()
        ]

    if not rows:
        return {"status": "empty", "lookback_days": lookback_days}

    # Aggregate by signature
    by_sig: dict[tuple[str, ...], dict] = defaultdict(
        lambda: {"total": 0, "uncertain": 0, "examples": [], "uncertain_examples": []}
    )
    for row in rows:
        sig = derive_signature(row["title_lower"])
        bucket = by_sig[sig]
        bucket["total"] += 1
        if is_uncertain(row):
            bucket["uncertain"] += 1
            if len(bucket["uncertain_examples"]) < 5:
                bucket["uncertain_examples"].append({
                    "title": row["title_lower"],
                    "category": row["category"],
                    "source": row["source"],
                    "confidence": row["confidence"],
                })
        elif len(bucket["examples"]) < 3:
            bucket["examples"].append({
                "title": row["title_lower"],
                "category": row["category"],
            })

    # Flag clusters
    flagged: list[dict] = []
    for sig, bucket in by_sig.items():
        if bucket["total"] < min_cluster_size:
            continue
        rate = bucket["uncertain"] / bucket["total"] if bucket["total"] else 0.0
        if rate < min_rate:
            continue
        flagged.append({
            "signature": signature_label(sig),
            "flags": list(sig),
            "count": bucket["total"],
            "uncertain": bucket["uncertain"],
            "uncertainty_rate": round(rate, 3),
            "uncertain_examples": bucket["uncertain_examples"],
            "categorized_examples": bucket["examples"],
            "suggested_action": _suggest(sig, bucket),
        })

    flagged.sort(key=lambda x: -x["uncertain"])

    summary = {
        "status": "ok",
        "lookback_days": lookback_days,
        "rows_examined": len(rows),
        "signatures_examined": len(by_sig),
        "clusters_flagged": len(flagged),
        "clusters": flagged[:20],
    }

    # Slack alert
    if flagged:
        top = flagged[:3]
        lines = [
            f"🧭 Categorization uncertainty clusters ({lookback_days}d): "
            f"{len(flagged)} flagged out of {len(by_sig)} signatures examined."
        ]
        for c in top:
            lines.append(
                f"  • `{c['signature']}` — {c['uncertain']}/{c['count']} uncertain "
                f"({c['uncertainty_rate']*100:.0f}%): {c['suggested_action']}"
            )
        slack_notify("\n".join(lines))

    return summary


def _suggest(sig: tuple[str, ...], bucket: dict) -> str:
    """Heuristic suggestions for what to do about a flagged cluster."""
    flags = set(sig)
    if "has_tosa" in flags and "has_intervention" in flags:
        return "TOSA-intervention boundary — consider _CATEGORY_OVERRIDES entry"
    if "has_tosa" in flags and "has_mtss" in flags:
        return "TOSA-MTSS already overridden to student_support — verify cache invalidation"
    if "has_facilitator" in flags and "has_special_ed" in flags:
        return "SpEd facilitator — clarify sped vs student_support boundary"
    if "has_coordinator" in flags and "has_program" in flags:
        return "Program coordinator — likely senior_admin; consider explicit pattern"
    if "has_specialist" in flags and "has_instructional" in flags:
        return "Instructional specialist — clarify senior_admin vs instructional_coach boundary"
    if "has_charter" in flags:
        return "Charter cluster — currently excluded by !charter; verify policy still holds"
    if "has_turnaround" in flags:
        return "Turnaround cluster — verify allowlist coverage of all subject variants"
    if "has_summer" in flags:
        return "Summer cluster — verify summer_school routing for all role types"
    return "Add category override or refine the boundary; review the examples"


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        print("ERROR: DATABASE_URL not set", file=sys.stderr)
        return 1
    db = PostgresDB(db_url)
    summary = run_flagger(db)
    import json
    print(json.dumps(summary, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
