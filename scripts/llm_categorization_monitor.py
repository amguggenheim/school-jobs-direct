"""Weekly LLM correction loop for categorization decisions.

Samples cached categorization decisions, asks Gemini whether each is
correct, surfaces mismatches in the admin review queue, and pings Slack
with a summary. Designed to run as a Render cron job (weekly is fine).

Sampling strategy is *targeted*, not random — pure random sampling on a
warm cache mostly returns correct decisions because most decisions are
correct. Targeted samples find edge cases:

  - Recent Gemini decisions (last 14d): catches drift from the model
    deciding inconsistently across calls.
  - Recent regex changes: rows whose decided_by_section was edited in
    the last 14d. Catches "did my pattern change actually do what I
    thought?"
  - Low-confidence Gemini rows: anything below 0.85.
  - Ambiguous keyword rows: titles containing 'facilitator',
    'coordinator', 'specialist', 'manager', 'instructor' that landed
    in any category — these are the historical false-positive zones.
  - __EXCLUDED__ revalidation: 25 random __EXCLUDED__ rows. Catches
    "Gemini said exclude but a now-existing pattern would have caught
    it as a real category."

Cost: one Gemini batch call per run (~50-100 titles), <$0.10/run.

Output:
  - Mismatches → set reviewed=FALSE on the cache row so they appear in
    /admin/review-queue. Don't auto-overwrite the category — admin
    decides.
  - Slack: summary line ("LLM monitor: 8 mismatches in 75 sampled,
    top categories: ...").
"""

from __future__ import annotations

import logging
import os
import random
import sys
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from storage.postgres_db import PostgresDB  # noqa: E402
from utils.slack import notify as slack_notify  # noqa: E402
from web.services.gemini_categorizer import categorize_batch, is_available  # noqa: E402

logger = logging.getLogger(__name__)

SAMPLE_BUDGET = 75      # total titles per run
RECENT_GEMINI_N = 25
RECENT_CONFIG_N = 15
LOW_CONFIDENCE_N = 15
AMBIGUOUS_KW_N = 10
EXCLUDED_REVALIDATE_N = 10

AMBIGUOUS_KEYWORDS = (
    "facilitator", "coordinator", "specialist", "manager", "instructor",
)


def _sample_cache(db: PostgresDB) -> list[dict]:
    """Build a targeted sample across five buckets."""
    samples: list[dict] = []
    seen: set[str] = set()

    def _add(rows, n_max):
        for r in rows[:n_max]:
            if r["title_lower"] in seen:
                continue
            seen.add(r["title_lower"])
            samples.append(r)

    with db._cursor() as cur:
        # 1. Recent Gemini decisions
        cur.execute(
            """
            SELECT title_lower, category, confidence, source, matched_pattern
              FROM title_categorizations
             WHERE source = 'gemini'
               AND last_seen_at > NOW() - INTERVAL '14 days'
               AND category NOT IN ('__UNKNOWN__')
             ORDER BY RANDOM() LIMIT %s
            """,
            (RECENT_GEMINI_N,),
        )
        _add([_row(r) for r in cur.fetchall()], RECENT_GEMINI_N)

        # 2. Recent config-section changes — rows decided <14d ago via regex
        cur.execute(
            """
            SELECT title_lower, category, confidence, source, matched_pattern
              FROM title_categorizations
             WHERE source = 'regex'
               AND last_seen_at > NOW() - INTERVAL '14 days'
             ORDER BY RANDOM() LIMIT %s
            """,
            (RECENT_CONFIG_N,),
        )
        _add([_row(r) for r in cur.fetchall()], RECENT_CONFIG_N)

        # 3. Low-confidence Gemini rows
        cur.execute(
            """
            SELECT title_lower, category, confidence, source, matched_pattern
              FROM title_categorizations
             WHERE source = 'gemini' AND confidence < 0.85
               AND category NOT IN ('__UNKNOWN__', '__EXCLUDED__')
             ORDER BY RANDOM() LIMIT %s
            """,
            (LOW_CONFIDENCE_N,),
        )
        _add([_row(r) for r in cur.fetchall()], LOW_CONFIDENCE_N)

        # 4. Ambiguous-keyword titles, any category
        kw_pattern = "|".join(AMBIGUOUS_KEYWORDS)
        cur.execute(
            """
            SELECT title_lower, category, confidence, source, matched_pattern
              FROM title_categorizations
             WHERE category NOT IN ('__UNKNOWN__', '__EXCLUDED__')
               AND title_lower ~ %s
             ORDER BY RANDOM() LIMIT %s
            """,
            (kw_pattern, AMBIGUOUS_KW_N),
        )
        _add([_row(r) for r in cur.fetchall()], AMBIGUOUS_KW_N)

        # 5. __EXCLUDED__ revalidation
        cur.execute(
            """
            SELECT title_lower, category, confidence, source, matched_pattern
              FROM title_categorizations
             WHERE category = '__EXCLUDED__'
             ORDER BY RANDOM() LIMIT %s
            """,
            (EXCLUDED_REVALIDATE_N,),
        )
        _add([_row(r) for r in cur.fetchall()], EXCLUDED_REVALIDATE_N)

    return samples[:SAMPLE_BUDGET]


def _row(r) -> dict:
    return {
        "title_lower": r[0],
        "category": r[1],
        "confidence": float(r[2]) if r[2] is not None else 0.0,
        "source": r[3],
        "matched_pattern": r[4],
    }


def _disagreement(cached: dict, gemini: dict) -> bool:
    """Treat a Gemini verdict as disagreement when it materially differs.

    - Same category → agree.
    - cached is __EXCLUDED__ but Gemini gave a real category at high
      confidence → disagree (exclusion drift).
    - cached is a real category but Gemini says EXCLUDE at >=0.85 → disagree.
    - Both EXCLUDE / both __UNKNOWN__ → agree.
    - Different real categories → disagree (always worth a look).
    """
    cached_cat = cached["category"]
    gem_cat = gemini.get("category", "")
    gem_conf = float(gemini.get("confidence", 0.0))

    if cached_cat == gem_cat:
        return False
    if cached_cat in ("__UNKNOWN__",) and gem_cat in ("__UNKNOWN__",):
        return False
    if gem_cat in ("__UNKNOWN__",) and gem_conf < 0.5:
        return False  # Gemini shrugged, don't escalate
    if cached_cat == "__EXCLUDED__" and gem_cat in ("EXCLUDE", "__EXCLUDED__"):
        return False
    if gem_cat == "EXCLUDE" and cached_cat == "__EXCLUDED__":
        return False
    # Real disagreement only at meaningful confidence.
    return gem_conf >= 0.7


def run_monitor(db: PostgresDB) -> dict:
    if not is_available():
        logger.warning("Gemini unavailable — skipping LLM monitor")
        return {"status": "skipped", "reason": "no Gemini key"}

    samples = _sample_cache(db)
    if not samples:
        return {"status": "empty", "reason": "no cache rows to sample"}

    titles = [s["title_lower"] for s in samples]
    by_title = {s["title_lower"]: s for s in samples}
    results = categorize_batch(titles)

    mismatches: list[dict] = []
    for r in results:
        title = (r.get("title") or "").lower()
        cached = by_title.get(title)
        if not cached:
            continue
        if _disagreement(cached, r):
            mismatches.append({
                "title_lower": title,
                "cached_category": cached["category"],
                "cached_source": cached["source"],
                "cached_pattern": cached["matched_pattern"],
                "gemini_category": r.get("category"),
                "gemini_confidence": r.get("confidence"),
            })

    # Flag mismatches for human review — set reviewed=FALSE so they
    # surface in the existing /admin/review-queue endpoint.
    # Skip source='manual' rows — those are admin-locked verdicts and
    # re-flagging them would make the queue keep popping back titles
    # the admin already triaged.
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
        "sampled": len(samples),
        "mismatches": len(mismatches),
        "categories_flagged": dict(Counter(m["cached_category"] for m in mismatches)),
        "examples": mismatches[:10],
    }

    # Slack alert if mismatches
    if mismatches:
        top_cats = ", ".join(
            f"{cat}={n}" for cat, n in summary["categories_flagged"].items()
        )
        slack_notify(
            f"📊 LLM categorization monitor: {len(mismatches)} mismatches "
            f"in {len(samples)} sampled titles. Top affected categories: "
            f"{top_cats}. Review at /admin/review-queue."
        )

    return summary


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        print("ERROR: DATABASE_URL not set", file=sys.stderr)
        return 1
    db = PostgresDB(db_url)
    summary = run_monitor(db)
    print(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
