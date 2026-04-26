"""Weekly check for excluded-job rollup coverage.

"Coverage" = the share of recently excluded jobs whose exclusion reason
maps to a named rollup bucket in `config/exclusion_rollups.json`. When
coverage drops, it means new long-tail exclusion patterns are slipping
through unnoticed and the admin should triage them (either by adding
them to a rollup or to `config/job_titles.txt`).

Runs weekly via APScheduler (Mondays 06:30 UTC). Slacks an alert when
coverage < 85% on a sample of >= 50 excluded jobs in the last 7 days.

Standalone run for manual testing:
    python -m scripts.exclusion_coverage_check
"""

from __future__ import annotations

import json
import logging
import os
import sys
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from storage.postgres_db import PostgresDB  # noqa: E402
from utils.slack import notify as slack_notify  # noqa: E402

logger = logging.getLogger(__name__)

ROLLUPS_PATH = REPO_ROOT / "config" / "exclusion_rollups.json"

COVERAGE_THRESHOLD = 0.85
MIN_SAMPLE = 50
LOOKBACK_DAYS = 7

# Reasons routed by title-aware buckets in admin_core.js — treat as covered.
TITLE_AWARE_REASONS = {
    "technician",
    "technicians",
    "llm excluded",
    "manual excluded",
}


def _load_rollups() -> list[dict] | None:
    """Load rollup config. Returns None if missing/unreadable."""
    if not ROLLUPS_PATH.exists():
        logger.warning(
            "exclusion_coverage: %s missing — skipping check", ROLLUPS_PATH,
        )
        return None
    try:
        with open(ROLLUPS_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list):
            logger.warning("exclusion_coverage: rollups file is not a list")
            return None
        return data
    except Exception as exc:
        logger.warning("exclusion_coverage: failed to read rollups: %s", exc)
        return None


def _rollup_for(reason: str, rollups: list[dict]) -> str | None:
    """Mirror of admin_core.js `_rollupFor`. Returns rollup label or None.

    Title-aware routers (technician / llm excluded / manual excluded) are
    treated as always-covered without inspecting the title — for the
    coverage metric, a routed reason is a covered reason.
    """
    r = (reason or "").lower().strip()
    if r in TITLE_AWARE_REASONS:
        return "__title_aware__"
    for ru in rollups:
        exact = ru.get("exact") or []
        if r in [e.lower() for e in exact]:
            return ru.get("label")
        contains = ru.get("contains") or []
        if any(s.lower() in r for s in contains):
            return ru.get("label")
    return None


def _fetch_excluded_reasons(db: PostgresDB) -> list[str]:
    """Query recent excluded jobs and return their exclusion reasons.

    Pulls from `jobs` joined with `title_categorizations`: jobs marked
    `category = '__EXCLUDED__'` and added in the last 7 days, joined to
    the cache to recover the `matched_pattern` (which is the exclusion
    reason / token displayed in the admin UI).
    """
    sql = """
        SELECT COALESCE(NULLIF(tc.matched_pattern, ''), 'no category match')
          FROM jobs j
          LEFT JOIN title_categorizations tc
            ON tc.title_lower = LOWER(j.title)
         WHERE j.category = '__EXCLUDED__'
           AND j.is_active = FALSE
           AND j.created_at > NOW() - INTERVAL '%s days'
    """
    reasons: list[str] = []
    with db._cursor() as cur:
        cur.execute(sql, (LOOKBACK_DAYS,))
        for row in cur.fetchall():
            reasons.append(row[0] or "no category match")
    return reasons


def check_exclusion_coverage(db: PostgresDB) -> dict:
    """Compute rollup coverage and Slack-alert if it drops below threshold."""
    rollups = _load_rollups()
    if rollups is None:
        return {"status": "skipped", "reason": "rollups config missing"}

    reasons = _fetch_excluded_reasons(db)
    total = len(reasons)
    if total < MIN_SAMPLE:
        logger.info(
            "exclusion_coverage: only %d excluded jobs in last %dd — "
            "skipping (need >= %d)",
            total, LOOKBACK_DAYS, MIN_SAMPLE,
        )
        return {"status": "skipped", "reason": "sample too small", "total": total}

    covered = 0
    uncovered_counter: Counter[str] = Counter()
    for r in reasons:
        bucket = _rollup_for(r, rollups)
        if bucket is not None:
            covered += 1
        else:
            uncovered_counter[r] += 1

    coverage = covered / total
    summary = {
        "status": "ok",
        "total": total,
        "covered": covered,
        "uncovered": total - covered,
        "coverage_pct": round(coverage * 100, 1),
        "top_uncovered": uncovered_counter.most_common(5),
    }

    if coverage < COVERAGE_THRESHOLD:
        top5 = ", ".join(
            f"{pat} (×{n})" for pat, n in uncovered_counter.most_common(5)
        )
        slack_notify(
            f":warning: Exclusion rollup coverage dropped to "
            f"{coverage * 100:.1f}% ({total - covered} of {total} titles "
            f"uncovered). Top 5 untriaged reasons: {top5}. "
            f"Add to config/exclusion_rollups.json or config/job_titles.txt."
        )
        summary["alerted"] = True
    else:
        summary["alerted"] = False

    logger.info("exclusion_coverage: %s", summary)
    return summary


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        print("ERROR: DATABASE_URL not set", file=sys.stderr)
        return 1
    db = PostgresDB(db_url)
    summary = check_exclusion_coverage(db)
    print(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
