"""Active board sweeper.

Walks every job currently on the public board and asks Gemini whether
it's correctly categorized. Mismatches get flagged in the Review Queue
so the admin can triage them via the existing UI.

Different sample population from scripts/llm_categorization_monitor.py:
  - LLM monitor samples title_categorizations cache rows (titles ever
    seen, including ones not currently on the board)
  - This sweeper samples jobs WHERE is_active=TRUE (the live public
    surface — what teachers actually see)

Costs ~$1-2/year on Gemini at weekly full sweep cadence (~2000 active
jobs in batches of 50). Falls under the shared $25/mo budget cap.

Output:
  - Mismatches above 0.7 confidence → set cache row reviewed=FALSE
  - Slack summary if any flagged

Run weekly via APScheduler (Wednesdays 06:00 UTC) so it doesn't collide
with the Monday LLM monitor or Tuesday cluster flagger. Manual trigger
exposed via POST /api/admin/run-board-sweeper for ad-hoc audits.
"""

from __future__ import annotations

import logging
import os
import sys
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from storage.postgres_db import PostgresDB  # noqa: E402
from utils.slack import notify as slack_notify  # noqa: E402
from web.services.gemini_categorizer import categorize_batch, is_available  # noqa: E402

logger = logging.getLogger(__name__)

# Confidence floor for treating a Gemini disagreement as a real flag.
# Below this, Gemini was uncertain — don't escalate to the review queue.
DISAGREEMENT_CONFIDENCE_FLOOR = 0.70

# Categories Gemini returns that map to "this should be excluded from the board"
GEMINI_EXCLUDE_LABELS = {"EXCLUDE", "__EXCLUDED__"}


def _load_active_jobs(db: PostgresDB, limit: int | None = None) -> list[dict]:
    """Load active jobs joined with their cached categorization verdict."""
    cap = f"LIMIT {int(limit)}" if limit else ""
    sql = f"""
        SELECT j.title, j.district, j.category AS active_category,
               c.category AS cached_category, c.source AS cached_source,
               c.matched_pattern
          FROM jobs j
          LEFT JOIN title_categorizations c ON c.title_lower = LOWER(j.title)
         WHERE j.is_active = TRUE
        {cap}
    """
    with db._cursor() as cur:
        cur.execute(sql)
        return [
            {
                "title": r[0],
                "district": r[1],
                "active_category": r[2],
                "cached_category": r[3],
                "cached_source": r[4],
                "matched_pattern": r[5],
            }
            for r in cur.fetchall()
        ]


def _is_disagreement(job: dict, gemini: dict) -> bool:
    """True if Gemini disagrees with the active category at meaningful confidence."""
    active = job["active_category"]
    gem_cat = gemini.get("category", "")
    gem_conf = float(gemini.get("confidence", 0.0))
    if gem_conf < DISAGREEMENT_CONFIDENCE_FLOOR:
        return False
    # Gemini wants to exclude something that's currently on the board → flag
    if gem_cat in GEMINI_EXCLUDE_LABELS:
        return True
    # Gemini's __UNKNOWN__ at low conf already filtered above; if high-conf
    # __UNKNOWN__ that's still ambiguous — don't escalate
    if gem_cat == "__UNKNOWN__":
        return False
    # Different real category → flag
    return active != gem_cat


def run_sweeper(db: PostgresDB, limit: int | None = None) -> dict:
    if not is_available():
        return {"status": "skipped", "reason": "Gemini unavailable"}

    jobs = _load_active_jobs(db, limit)
    if not jobs:
        return {"status": "empty", "reason": "no active jobs"}

    # Dedupe titles — same title across districts gets one Gemini call,
    # the verdict applies to all matching active rows.
    by_title: dict[str, list[dict]] = {}
    for j in jobs:
        by_title.setdefault(j["title"].lower(), []).append(j)

    unique_titles = [v[0]["title"] for v in by_title.values()]
    logger.info(
        "Active board sweep: %d active jobs across %d unique titles",
        len(jobs), len(unique_titles),
    )

    results = categorize_batch(unique_titles)
    mismatches: list[dict] = []
    for r in results:
        title_l = (r.get("title") or "").lower()
        rows = by_title.get(title_l, [])
        if not rows:
            continue
        # Use the first matching row as the representative (categories
        # should be consistent across districts since cache is title-keyed)
        rep = rows[0]
        if _is_disagreement(rep, r):
            mismatches.append({
                "title_lower": title_l,
                "active_category": rep["active_category"],
                "cached_category": rep["cached_category"],
                "cached_source": rep["cached_source"],
                "cached_pattern": rep["matched_pattern"],
                "gemini_category": r.get("category"),
                "gemini_confidence": r.get("confidence"),
                "districts": [row["district"] for row in rows],
                "active_count": len(rows),
            })

    # Flag mismatches in the cache so they appear in /admin/review-queue.
    # Skip rows where source='manual' — those are admin-locked overrides.
    if mismatches:
        with db._cursor() as cur:
            cur.execute(
                "UPDATE title_categorizations SET reviewed = FALSE "
                "WHERE title_lower = ANY(%s::text[]) "
                "AND source <> 'manual'",
                ([m["title_lower"] for m in mismatches],),
            )

    summary = {
        "status": "ok",
        "active_jobs_examined": len(jobs),
        "unique_titles": len(unique_titles),
        "mismatches": len(mismatches),
        "categories_flagged": dict(Counter(m["active_category"] for m in mismatches)),
        "examples": mismatches[:15],
    }

    if mismatches:
        top_cats = ", ".join(
            f"{cat}={n}" for cat, n in summary["categories_flagged"].items()
        )
        slack_notify(
            f"🧹 Active board sweep: {len(mismatches)} title{'s' if len(mismatches) != 1 else ''} on the board "
            f"that Gemini disagrees with (out of {len(unique_titles)} unique titles). "
            f"Affected categories: {top_cats}. Review at /admin/review-queue."
        )

    return summary


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        print("ERROR: DATABASE_URL not set", file=sys.stderr)
        return 1
    db = PostgresDB(db_url)
    summary = run_sweeper(db)
    import json
    print(json.dumps(summary, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
