"""Diff categorization outcomes between two config versions.

Loads distinct (title, location) pairs from the jobs table over a lookback
window, runs each through both old and new categorization pipelines (cache
bypassed), and emits a bucket diff + per-pattern attribution.

Outcomes are one of:
  - a category name           e.g. "secondary"
  - "excluded:<term>"          e.g. "excluded:!facilitator"
  - "no_match"                 (passes exclusion, no category pattern matches)

Usage
-----
Diff working-tree config against main:

    python -m scripts.diff_categorization --since 30d

Diff against a specific config snapshot:

    python -m scripts.diff_categorization --since 30d --before-config /tmp/old_titles.txt

Probe a single pattern against the historical title set:

    python -m scripts.diff_categorization --probe '!intern' --since 30d

The script bypasses title_categorizations cache deliberately — we want to
diff "what would happen on a fresh re-categorization", not "what happens
on the next scrape" (which would be shadowed by stale cache rows).

Known limitation
----------------
Both before and after configs are evaluated with the *current* matcher
logic in utils/text_match.py (word-boundary exclusions, etc.). So this
tool diffs *config changes*, not *matcher changes*. To diff a matcher
change, snapshot the title outcomes against `main` first, then change
the matcher, then re-run; compare the two output files manually.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

# Make the repo importable when run as a script.
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from utils.config_loader import load_job_titles  # noqa: E402
from utils.text_match import (  # noqa: E402
    _ALLOWLIST,
    _CATEGORY_OVERRIDES,
    _compile_exclusion,
    _normalize_for_match,
)


# ---------------------------------------------------------------------------
# Self-contained classifier with attribution
# ---------------------------------------------------------------------------
#
# We re-implement the matching logic from utils.text_match here (instead of
# calling matches_any_title / get_exclusion_reason directly) so we can return
# *which pattern matched* alongside the outcome. The original functions only
# return the outcome.
#
# The logic must stay in lockstep with utils/text_match.py — see the
# corresponding sections there for the source of truth.


# Phase order, mirrors matches_any_title in utils/text_match.py.
_PHASE_1 = [
    "executive",
    "senior_admin",
    "school_admin",
    "instructional_coach",
    "summer_school",
    "student_support",
]
_PHASE_2 = [
    "early_childhood",
    "sped/interventionist",
    "elementary",
    "secondary",
]


@dataclass
class Outcome:
    """Result of running a (title, location) through the pipeline."""
    label: str          # category name, "excluded:<term>", or "no_match"
    matched: str | None  # the specific pattern/phrase that decided it


def classify(
    title: str,
    location: str,
    categories: dict[str, list[str]],
) -> Outcome:
    """Run the full pipeline (exclusion + categorization) and return outcome
    plus the deciding pattern. Bypasses any cache."""
    title_lower = title.lower()
    loc_lower = location.lower()

    # Allowlist short-circuit
    for phrase in _ALLOWLIST:
        if phrase in title_lower:
            break  # not excluded; fall through to categorization
    else:
        # No allowlist match — run exclusions
        check_text = f"{title_lower} {loc_lower}"
        for term in categories.get("_exclusions", []):
            if _compile_exclusion(term).search(check_text):
                return Outcome(label=f"excluded:{term}", matched=term)

    # Categorization (mirrors matches_any_title)
    title_alt = _normalize_for_match(title_lower)
    title_search = title_lower if title_alt == title_lower else f"{title_lower} {title_alt}"
    check_text = f"{title_search} {loc_lower}"

    # Phase 0 — overrides
    for pattern, forced_cat in _CATEGORY_OVERRIDES:
        if pattern in title_search:
            return Outcome(label=forced_cat, matched=f"override:{pattern}")

    # Phase 1 — title-only role categories
    for cat in _PHASE_1:
        for term in categories.get(cat, []):
            if term in title_search:
                return Outcome(label=cat, matched=term)

    # Phase 2 — title+location school-level categories
    for cat in _PHASE_2:
        for term in categories.get(cat, []):
            if term in check_text:
                return Outcome(label=cat, matched=term)

    # Phase 3 — remaining role categories on combined text
    for cat in _PHASE_1:
        for term in categories.get(cat, []):
            if term in check_text:
                return Outcome(label=cat, matched=term)

    # Anything else
    checked = set(_PHASE_1) | set(_PHASE_2)
    for cat, terms in categories.items():
        if cat in checked or cat == "_exclusions":
            continue
        for term in terms:
            if term in check_text:
                return Outcome(label=cat, matched=term)

    return Outcome(label="no_match", matched=None)


# ---------------------------------------------------------------------------
# Title source
# ---------------------------------------------------------------------------


def load_titles_with_cached_outcome(
    since_days: int,
    limit: int | None = None,
) -> list[tuple[str, str, str | None]]:
    """Load (title, location, cached_category) triples.

    cached_category is the historical decision (from title_categorizations).
    None when no row exists — those titles will be re-evaluated fresh.
    """
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        return []

    import psycopg2

    cap = f"LIMIT {int(limit)}" if limit else ""
    sql = f"""
        SELECT DISTINCT j.title,
                        COALESCE(j.location, '') AS location,
                        c.category AS cached_category
          FROM jobs j
          LEFT JOIN title_categorizations c ON c.title_lower = LOWER(j.title)
         WHERE j.first_seen > NOW() - INTERVAL '{int(since_days)} days'
            OR j.last_active > NOW() - INTERVAL '{int(since_days)} days'
        {cap}
    """
    with psycopg2.connect(db_url) as conn:
        with conn.cursor() as cur:
            cur.execute(sql)
            return [(t or "", l or "", c) for t, l, c in cur.fetchall()]


def load_titles_from_db(since_days: int, limit: int | None = None) -> list[tuple[str, str]]:
    """Load distinct (title, location) pairs from the jobs table.

    Falls back gracefully if DATABASE_URL isn't configured — returns an empty
    list with a stderr warning so dry-run / CI usage works.
    """
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        print(
            "WARNING: DATABASE_URL not set — cannot load historical titles. "
            "Use --titles-file <path> for a static input list.",
            file=sys.stderr,
        )
        return []

    import psycopg2  # imported lazily so the script runs without psycopg2 in path

    cap = f"LIMIT {int(limit)}" if limit else ""
    sql = f"""
        SELECT DISTINCT title, COALESCE(location, '') AS location
        FROM jobs
        WHERE first_seen > NOW() - INTERVAL '{int(since_days)} days'
           OR last_active > NOW() - INTERVAL '{int(since_days)} days'
        {cap}
    """
    with psycopg2.connect(db_url) as conn:
        with conn.cursor() as cur:
            cur.execute(sql)
            return [(t or "", l or "") for t, l in cur.fetchall()]


def load_titles_from_file(path: Path) -> list[tuple[str, str]]:
    """Load (title, location) pairs from a TSV/CSV file. Supports both."""
    rows: list[tuple[str, str]] = []
    if path.suffix.lower() == ".csv":
        with path.open() as f:
            reader = csv.reader(f)
            for row in reader:
                if not row:
                    continue
                title = row[0]
                loc = row[1] if len(row) > 1 else ""
                rows.append((title, loc))
    else:
        # TSV / plain text
        for line in path.read_text().splitlines():
            if not line.strip():
                continue
            parts = line.split("\t")
            title = parts[0]
            loc = parts[1] if len(parts) > 1 else ""
            rows.append((title, loc))
    return rows


# ---------------------------------------------------------------------------
# Config loading (file or git ref)
# ---------------------------------------------------------------------------


def resolve_config(spec: str) -> dict[str, list[str]]:
    """Load a config from either a file path or a git ref (e.g. 'main',
    'HEAD~1', 'abc1234'). Git refs always read config/job_titles.txt at that
    revision."""
    p = Path(spec)
    if p.exists() and p.is_file():
        return load_job_titles(str(p))

    # Try as git ref
    try:
        result = subprocess.run(
            ["git", "show", f"{spec}:config/job_titles.txt"],
            capture_output=True,
            text=True,
            cwd=REPO_ROOT,
            check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        raise SystemExit(
            f"ERROR: --before-config '{spec}' is not a file path and not a "
            f"resolvable git ref (tried `git show {spec}:config/job_titles.txt`)."
        )

    with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as tmp:
        tmp.write(result.stdout)
        tmp_path = tmp.name
    try:
        return load_job_titles(tmp_path)
    finally:
        os.unlink(tmp_path)


# ---------------------------------------------------------------------------
# Diff
# ---------------------------------------------------------------------------


_REAL_CATEGORIES = {
    "executive", "senior_admin", "school_admin", "instructional_coach",
    "summer_school", "student_support", "early_childhood",
    "sped/interventionist", "elementary", "secondary",
}


def _classify_regression(was: str, is_: str) -> str:
    """Tag a (was → is) bucket so CI can alert on regressions but not on wins.

    - regression:        a real category becomes no_match or excluded
    - recategorization:  one real category becomes another (deliberate?)
    - win:               no_match or excluded becomes a real category
    - informational:     other (e.g. excluded → no_match)
    """
    was_real = was in _REAL_CATEGORIES
    is_real = is_ in _REAL_CATEGORIES
    was_excluded = was.startswith("excluded:")
    is_excluded = is_.startswith("excluded:")

    if was_real and (is_ == "no_match" or is_excluded):
        return "regression"
    if was_real and is_real:
        return "recategorization"
    if (was == "no_match" or was_excluded) and is_real:
        return "win"
    return "informational"


@dataclass
class Bucket:
    was: str
    is_: str
    count: int = 0
    examples: list[dict] = field(default_factory=list)
    matched_before: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    matched_after: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    regression_class: str = "informational"


def diff_outcomes(
    titles: Iterable[tuple[str, str]],
    before: dict[str, list[str]],
    after: dict[str, list[str]],
    examples_per_bucket: int = 20,
) -> dict:
    buckets: dict[tuple[str, str], Bucket] = {}
    total = 0
    changed = 0

    for title, location in titles:
        if not title:
            continue
        total += 1
        before_out = classify(title, location, before)
        after_out = classify(title, location, after)
        if before_out.label == after_out.label and before_out.matched == after_out.matched:
            continue
        changed += 1
        key = (before_out.label, after_out.label)
        bucket = buckets.setdefault(
            key,
            Bucket(
                was=before_out.label,
                is_=after_out.label,
                regression_class=_classify_regression(before_out.label, after_out.label),
            ),
        )
        bucket.count += 1
        if before_out.matched:
            bucket.matched_before[before_out.matched] += 1
        if after_out.matched:
            bucket.matched_after[after_out.matched] += 1
        if len(bucket.examples) < examples_per_bucket:
            bucket.examples.append({
                "title": title,
                "location": location,
                "matched_before": before_out.matched,
                "matched_after": after_out.matched,
            })

    # Sort buckets by count descending — biggest impact first.
    sorted_buckets = sorted(buckets.values(), key=lambda b: b.count, reverse=True)

    return {
        "summary": {
            "total_titles": total,
            "changed": changed,
            "pct_changed": round(changed / total * 100, 2) if total else 0.0,
            "bucket_count": len(sorted_buckets),
        },
        "buckets": [
            {
                "was": b.was,
                "is": b.is_,
                "regression_class": b.regression_class,
                "count": b.count,
                "pct": round(b.count / total * 100, 2) if total else 0.0,
                "matched_before_top": dict(sorted(b.matched_before.items(), key=lambda x: -x[1])[:5]),
                "matched_after_top": dict(sorted(b.matched_after.items(), key=lambda x: -x[1])[:5]),
                "examples": b.examples,
            }
            for b in sorted_buckets
        ],
        "regression_summary": {
            cls: sum(b.count for b in sorted_buckets if b.regression_class == cls)
            for cls in ("regression", "recategorization", "win", "informational")
        },
    }


# ---------------------------------------------------------------------------
# Diff against cache (default mode — no --before-config required)
# ---------------------------------------------------------------------------


def diff_against_cache(
    titles_or_unused,
    after: dict[str, list[str]],
    since_days: int,
    limit: int | None,
    examples_per_bucket: int = 20,
) -> dict:
    """Compare cached historical decisions against a fresh run of the current
    matcher. The cache is the artifact of (old matcher × old config), so
    this naturally handles both config and matcher changes without needing
    to execute old code.

    Note: titles_or_unused is accepted for arg-shape compatibility with
    diff_outcomes but ignored — we always re-load with cached_category here.
    """
    rows = load_titles_with_cached_outcome(since_days, limit)
    if not rows:
        return {"summary": {"error": "no titles loaded"}, "buckets": []}

    buckets: dict[tuple[str, str], Bucket] = {}
    total = 0
    changed = 0

    for title, location, cached_category in rows:
        if not title:
            continue
        total += 1
        # Use cached_category as the 'before' if present; otherwise classify
        # with the after-config and label the before as 'uncached' (the
        # title was scraped but never made it into the cache for some reason
        # — usually means it was excluded so old pipeline never upserted it).
        before_label = cached_category or "uncached"
        after_out = classify(title, location, after)
        if before_label == after_out.label:
            continue
        changed += 1
        key = (before_label, after_out.label)
        bucket = buckets.setdefault(
            key,
            Bucket(
                was=before_label,
                is_=after_out.label,
                regression_class=_classify_regression(before_label, after_out.label),
            ),
        )
        bucket.count += 1
        if after_out.matched:
            bucket.matched_after[after_out.matched] += 1
        if len(bucket.examples) < examples_per_bucket:
            bucket.examples.append({
                "title": title,
                "location": location,
                "matched_after": after_out.matched,
            })

    sorted_buckets = sorted(buckets.values(), key=lambda b: b.count, reverse=True)
    return {
        "summary": {
            "mode": "cache-vs-current",
            "total_titles": total,
            "changed": changed,
            "pct_changed": round(changed / total * 100, 2) if total else 0.0,
            "bucket_count": len(sorted_buckets),
        },
        "buckets": [
            {
                "was": b.was,
                "is": b.is_,
                "regression_class": b.regression_class,
                "count": b.count,
                "pct": round(b.count / total * 100, 2) if total else 0.0,
                "matched_after_top": dict(sorted(b.matched_after.items(), key=lambda x: -x[1])[:5]),
                "examples": b.examples,
            }
            for b in sorted_buckets
        ],
        "regression_summary": {
            cls: sum(b.count for b in sorted_buckets if b.regression_class == cls)
            for cls in ("regression", "recategorization", "win", "informational")
        },
    }


# ---------------------------------------------------------------------------
# Self-audit — does the current matcher still agree with every cached verdict?
# ---------------------------------------------------------------------------


def self_audit(
    after: dict[str, list[str]],
    limit: int | None = None,
    examples_per_bucket: int = 20,
) -> dict:
    """Audit every cached categorization against the current matcher.

    For each row in title_categorizations (excluding source='manual' —
    those are intentional admin overrides), re-run the current matcher
    on the bare title (cache and Gemini bypassed) and compare to the
    cached category. Bucket disagreements with the same (was, is) +
    regression_class schema as the rest of the diff tool.

    Locations aren't stored on cache rows, so the matcher runs with
    empty-string location — matching how the row's title was originally
    keyed (cache primary key is title_lower alone).

    Answers: "does the current matcher still agree with everything we
    have cached?" Useful after big rule changes to find rows that
    section-hash invalidation didn't catch (e.g. legacy rows with
    decided_by_section=NULL).
    """
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        return {"summary": {"error": "DATABASE_URL not set"}, "buckets": []}

    import psycopg2

    cap = f"LIMIT {int(limit)}" if limit else ""
    sql = f"""
        SELECT title_lower, category, source
          FROM title_categorizations
         WHERE source <> 'manual'
        {cap}
    """
    with psycopg2.connect(db_url) as conn:
        with conn.cursor() as cur:
            cur.execute(sql)
            rows = cur.fetchall()

    if not rows:
        return {"summary": {"error": "no cache rows to audit"}, "buckets": []}

    buckets: dict[tuple[str, str], Bucket] = {}
    audited = 0
    disagreements = 0

    for title_lower, cached_cat, cached_source in rows:
        if not title_lower:
            continue
        audited += 1
        # Re-run matcher with empty location — cache key is title-only.
        fresh = classify(title_lower, "", after)

        # Treat cache labels and our classify() labels in the same shape:
        # cache uses "__EXCLUDED__" / "__UNKNOWN__" / category-name; classify
        # returns "no_match" / "excluded:<term>" / category-name.
        # Normalize for comparison so we don't bucket trivial label noise:
        cached_label = cached_cat
        if cached_label == "__UNKNOWN__":
            cached_label = "no_match"
        elif cached_label == "__EXCLUDED__":
            cached_label = "excluded:gemini"  # cache lost the specific reason for legacy rows

        fresh_label = fresh.label

        if cached_label == fresh_label:
            continue
        # Soft-match excluded-on-both-sides: if both are "excluded:..." we
        # treat that as agreement on the outcome (still excluded), even if
        # the specific exclusion term differs from a legacy gemini decision.
        if cached_label.startswith("excluded:") and fresh_label.startswith("excluded:"):
            continue

        disagreements += 1
        key = (cached_label, fresh_label)
        bucket = buckets.setdefault(
            key,
            Bucket(
                was=cached_label,
                is_=fresh_label,
                regression_class=_classify_regression(cached_label, fresh_label),
            ),
        )
        bucket.count += 1
        if fresh.matched:
            bucket.matched_after[fresh.matched] += 1
        if len(bucket.examples) < examples_per_bucket:
            bucket.examples.append({
                "title": title_lower,
                "cached_source": cached_source,
                "matched_after": fresh.matched,
            })

    sorted_buckets = sorted(buckets.values(), key=lambda b: b.count, reverse=True)
    return {
        "summary": {
            "mode": "self-audit",
            "rows_audited": audited,
            "disagreements": disagreements,
            "pct_disagreement": round(disagreements / audited * 100, 2) if audited else 0.0,
            "bucket_count": len(sorted_buckets),
        },
        "buckets": [
            {
                "was": b.was,
                "is": b.is_,
                "regression_class": b.regression_class,
                "count": b.count,
                "pct": round(b.count / audited * 100, 2) if audited else 0.0,
                "matched_after_top": dict(sorted(b.matched_after.items(), key=lambda x: -x[1])[:5]),
                "examples": b.examples,
            }
            for b in sorted_buckets
        ],
        "regression_summary": {
            cls: sum(b.count for b in sorted_buckets if b.regression_class == cls)
            for cls in ("regression", "recategorization", "win", "informational")
        },
    }


# ---------------------------------------------------------------------------
# Probe — per-pattern introspection
# ---------------------------------------------------------------------------


def explain_classification(
    title: str,
    location: str,
    categories: dict[str, list[str]],
) -> dict:
    """Walk through the full pipeline and return every step's verdict.

    Answers the operational question: "why did this title end up here / why
    didn't it show up at all?" Common debugging entry point for support
    tickets like "Where's the Roaring Fork science teacher?"
    """
    title_lower = title.lower()
    loc_lower = location.lower()
    title_alt = _normalize_for_match(title_lower)
    title_search = title_lower if title_alt == title_lower else f"{title_lower} {title_alt}"
    check_text = f"{title_search} {loc_lower}"

    trace: list[dict] = []
    final: dict | None = None

    # Allowlist
    allowlist_hit = next((p for p in _ALLOWLIST if p in title_lower), None)
    trace.append({
        "step": "allowlist",
        "result": "matched" if allowlist_hit else "no match",
        "matched": allowlist_hit,
        "note": "Allowlisted titles bypass exclusion entirely." if allowlist_hit else None,
    })

    if not allowlist_hit:
        # Exclusions
        excl_match: tuple[str, str] | None = None
        for term in categories.get("_exclusions", []):
            if _compile_exclusion(term).search(check_text):
                excl_match = (term, _compile_exclusion(term).pattern)
                break
        trace.append({
            "step": "exclusions",
            "result": "excluded" if excl_match else "passed",
            "matched": excl_match[0] if excl_match else None,
            "compiled_regex": excl_match[1] if excl_match else None,
        })
        if excl_match:
            final = {"outcome": f"excluded:{excl_match[0]}", "matched_pattern": excl_match[0]}
            return {"title": title, "location": location, "trace": trace, "final": final}

    # Phase 0 — overrides
    override_hit = next(((p, c) for p, c in _CATEGORY_OVERRIDES if p in title_search), None)
    trace.append({
        "step": "phase_0_overrides",
        "result": f"matched → {override_hit[1]}" if override_hit else "no match",
        "matched": override_hit[0] if override_hit else None,
    })
    if override_hit:
        final = {"outcome": override_hit[1], "matched_pattern": f"override:{override_hit[0]}"}
        return {"title": title, "location": location, "trace": trace, "final": final}

    # Phase 1
    for cat in _PHASE_1:
        terms = categories.get(cat, [])
        hit = next((t for t in terms if t in title_search), None)
        if hit:
            trace.append({"step": f"phase_1:{cat}", "result": f"matched → {cat}", "matched": hit})
            final = {"outcome": cat, "matched_pattern": hit, "section": cat}
            return {"title": title, "location": location, "trace": trace, "final": final}
    trace.append({"step": "phase_1", "result": "no match in any title-only role category"})

    # Phase 2
    for cat in _PHASE_2:
        terms = categories.get(cat, [])
        hit = next((t for t in terms if t in check_text), None)
        if hit:
            trace.append({"step": f"phase_2:{cat}", "result": f"matched → {cat}", "matched": hit})
            final = {"outcome": cat, "matched_pattern": hit, "section": cat}
            return {"title": title, "location": location, "trace": trace, "final": final}
    trace.append({"step": "phase_2", "result": "no match in school-level categories"})

    # Phase 3 — Phase 1 categories on combined text
    for cat in _PHASE_1:
        terms = categories.get(cat, [])
        hit = next((t for t in terms if t in check_text), None)
        if hit:
            trace.append({"step": f"phase_3:{cat}", "result": f"matched → {cat}", "matched": hit})
            final = {"outcome": cat, "matched_pattern": hit, "section": cat}
            return {"title": title, "location": location, "trace": trace, "final": final}
    trace.append({"step": "phase_3", "result": "no match in role categories on combined text"})

    final = {"outcome": "no_match", "matched_pattern": None}
    return {"title": title, "location": location, "trace": trace, "final": final}


def probe_pattern(
    pattern: str,
    titles: Iterable[tuple[str, str]],
    examples: int = 20,
) -> dict:
    """Show what a pattern would match against the historical title set.

    Pattern can be either:
      - "!foo"      — treat as exclusion regex (word-boundary compiled)
      - "foo bar"   — treat as raw substring (category-style match)
    """
    is_exclusion = pattern.startswith("!")
    raw = pattern[1:] if is_exclusion else pattern
    raw_lower = raw.lower()
    if is_exclusion:
        regex = _compile_exclusion(raw_lower)

    matched: list[dict] = []
    total = 0
    for title, location in titles:
        if not title:
            continue
        total += 1
        text = f"{title.lower()} {location.lower()}"
        if is_exclusion:
            if regex.search(text):
                matched.append({"title": title, "location": location})
        else:
            if raw_lower in text:
                matched.append({"title": title, "location": location})

    return {
        "pattern": pattern,
        "match_kind": "exclusion (word-bounded)" if is_exclusion else "substring",
        "total_titles": total,
        "matches": len(matched),
        "match_pct": round(len(matched) / total * 100, 2) if total else 0.0,
        "examples": matched[:examples],
    }


# ---------------------------------------------------------------------------
# Per-pattern usage stats (for the full config)
# ---------------------------------------------------------------------------


def pattern_usage(
    titles: Iterable[tuple[str, str]],
    categories: dict[str, list[str]],
    top_n_examples: int = 5,
) -> dict:
    """Count how many titles each pattern (exclusion + category) would match,
    plus top examples. Use this to spot overly-broad patterns before merging
    a config change."""
    counts: dict[str, dict] = {}

    # Exclusion patterns
    for term in categories.get("_exclusions", []):
        counts[f"!{term}"] = {"kind": "exclusion", "count": 0, "examples": []}

    # Category patterns (flat)
    for cat, terms in categories.items():
        if cat == "_exclusions":
            continue
        for term in terms:
            counts[f"{cat}:{term}"] = {"kind": cat, "count": 0, "examples": []}

    titles_list = [(t, l) for t, l in titles if t]

    # Exclusions
    for term in categories.get("_exclusions", []):
        regex = _compile_exclusion(term)
        for title, location in titles_list:
            text = f"{title.lower()} {location.lower()}"
            if regex.search(text):
                entry = counts[f"!{term}"]
                entry["count"] += 1
                if len(entry["examples"]) < top_n_examples:
                    entry["examples"].append({"title": title, "location": location})

    # Category patterns (substring)
    for cat, terms in categories.items():
        if cat == "_exclusions":
            continue
        for term in terms:
            for title, location in titles_list:
                text = f"{title.lower()} {location.lower()}"
                if term in text:
                    entry = counts[f"{cat}:{term}"]
                    entry["count"] += 1
                    if len(entry["examples"]) < top_n_examples:
                        entry["examples"].append({"title": title, "location": location})

    # Sort by count descending; flag the broadest matchers.
    sorted_items = sorted(counts.items(), key=lambda x: -x[1]["count"])
    return {
        "total_titles": len(titles_list),
        "patterns": [
            {"pattern": k, **v}
            for k, v in sorted_items
            if v["count"] > 0
        ],
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_since(spec: str) -> int:
    """Parse a 'since' spec like '30d', '7d', '1d' into days."""
    m = re.match(r"^(\d+)d$", spec)
    if not m:
        raise SystemExit(f"--since must be of form '<N>d', got {spec!r}")
    return int(m.group(1))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument(
        "--since", default="365d",
        help="Lookback window for historical titles. Default: 365d "
             "(K12 hiring is seasonal — shorter windows miss summer/admin/pre-K rhythms).",
    )
    parser.add_argument(
        "--before-config", default=None,
        help="Optional file path or git ref for the 'before' config. "
             "If omitted, the cache (title_categorizations table) is used as 'before' "
             "— it's the historical record of decisions made by old matcher × old config.",
    )
    parser.add_argument(
        "--explain", default=None,
        help="Trace mode: walk through the pipeline for a single title and print "
             "every step's verdict. Use with --location for full context.",
    )
    parser.add_argument(
        "--location", default="",
        help="Location string for --explain mode.",
    )
    parser.add_argument(
        "--after-config", default="config/job_titles.txt",
        help="File path for the 'after' config. Default: working-tree config",
    )
    parser.add_argument(
        "--titles-file", default=None,
        help="Path to a TSV/CSV of (title, location) pairs. If unset, loads from DB.",
    )
    parser.add_argument(
        "--limit", type=int, default=None,
        help="Cap number of distinct titles loaded (for fast iteration).",
    )
    parser.add_argument(
        "--regression-class",
        choices=["regression", "recategorization", "win", "informational"],
        default=None,
        help="Filter the diff to a single regression class. Use --regression-class win "
             "to audit titles that newly appear on the board (most useful for "
             "verifying you didn't accidentally include something).",
    )
    parser.add_argument("--probe", help="Probe a single pattern instead of full diff.")
    parser.add_argument("--usage", action="store_true",
                        help="Per-pattern usage stats for the after-config (instead of diff).")
    parser.add_argument("--self-audit", action="store_true",
                        help="Audit every cache row against the current matcher. "
                             "Answers 'does the current matcher still agree with every "
                             "cached verdict?' Skips source='manual' rows.")
    parser.add_argument("--output", default=None, help="Write JSON to this file.")
    parser.add_argument("--csv", default=None, help="Write CSV bucket summary to this file.")
    parser.add_argument("--quiet", action="store_true",
                        help="Suppress stdout; only write to --output / --csv.")

    args = parser.parse_args(argv)
    since_days = parse_since(args.since)

    # Explain mode — single title, no input set required
    if args.explain:
        after = resolve_config(args.after_config)
        result = explain_classification(args.explain, args.location, after)
        _emit(result, args)
        return 0

    # Self-audit mode — every cache row against the current matcher
    if getattr(args, "self_audit", False):
        after = resolve_config(args.after_config)
        result = self_audit(after, args.limit)
        if args.regression_class and "buckets" in result:
            result["buckets"] = [
                b for b in result["buckets"]
                if b.get("regression_class") == args.regression_class
            ]
            result["summary"]["filtered_by_regression_class"] = args.regression_class
        _emit(result, args, csv_format="diff")
        return 0

    # Load titles for the bulk modes
    if args.titles_file:
        titles = load_titles_from_file(Path(args.titles_file))
    else:
        titles = load_titles_from_db(since_days, args.limit)

    if not titles:
        print("ERROR: no titles loaded. Set DATABASE_URL or pass --titles-file.", file=sys.stderr)
        return 1

    # Probe mode
    if args.probe:
        result = probe_pattern(args.probe, titles)
        _emit(result, args)
        return 0

    # Usage mode
    if args.usage:
        after = resolve_config(args.after_config)
        result = pattern_usage(titles, after)
        _emit(result, args)
        return 0

    # Diff mode
    after = resolve_config(args.after_config)
    if args.before_config:
        # Explicit before-config: re-run the matcher with that config too.
        before = resolve_config(args.before_config)
        result = diff_outcomes(titles, before, after)
    else:
        # Default: cache is the historical record. Compare cached category
        # against fresh re-run with the after-config.
        result = diff_against_cache(titles, after, since_days, args.limit)

    # Regression-class filter
    if args.regression_class and "buckets" in result:
        result["buckets"] = [
            b for b in result["buckets"]
            if b.get("regression_class") == args.regression_class
        ]
        result["summary"]["filtered_by_regression_class"] = args.regression_class

    _emit(result, args, csv_format="diff")
    return 0


def _emit(result: dict, args, csv_format: str | None = None) -> None:
    if args.output:
        Path(args.output).write_text(json.dumps(result, indent=2, default=str))
    if args.csv and csv_format == "diff":
        with open(args.csv, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["was", "is", "count", "pct", "top_match_before", "top_match_after"])
            for b in result.get("buckets", []):
                top_before = next(iter(b["matched_before_top"]), "")
                top_after = next(iter(b["matched_after_top"]), "")
                w.writerow([b["was"], b["is"], b["count"], b["pct"], top_before, top_after])
    if not args.quiet:
        if "trace" in result:
            _print_explain(result)
        elif "buckets" in result:
            _print_diff_summary(result)
        elif "matches" in result:
            _print_probe_summary(result)
        elif "patterns" in result:
            _print_usage_summary(result)


def _print_explain(result: dict) -> None:
    print(f"\n=== Explain: {result['title']!r} @ {result['location']!r} ===\n")
    for step in result["trace"]:
        marker = "→" if step.get("matched") else " "
        print(f"  {marker} {step['step']:<26} {step['result']}")
        if step.get("matched"):
            print(f"      matched: {step['matched']!r}")
        if step.get("note"):
            print(f"      note:    {step['note']}")
    final = result["final"]
    print(f"\n  FINAL: {final['outcome']}  (matched_pattern={final.get('matched_pattern')!r})")


def _print_diff_summary(result: dict) -> None:
    s = result["summary"]
    if s.get("error"):
        print(f"\nERROR: {s['error']}", file=sys.stderr)
        return
    rs = result.get("regression_summary", {})
    print(f"\n=== Categorization diff ===")
    if "mode" in s:
        print(f"Mode:             {s['mode']}")
    if s.get("mode") == "self-audit":
        print(f"Rows audited:     {s.get('rows_audited', '?')}")
        print(f"Disagreements:    {s.get('disagreements', '?')}  ({s.get('pct_disagreement', '?')}%)")
        print(f"Buckets:          {s.get('bucket_count', '?')}")
        if rs:
            print(
                f"Regression summary:  "
                f"regression={rs.get('regression', 0)}  "
                f"recategorization={rs.get('recategorization', 0)}  "
                f"win={rs.get('win', 0)}  "
                f"informational={rs.get('informational', 0)}"
            )
        print()
        for b in result.get("buckets", [])[:30]:
            rc = f"[{b.get('regression_class', '?')}]"
            print(f"  {rc:<18} {b['was']:<32} → {b['is']:<25} {b['count']:>5}  ({b['pct']}%)")
            for ex in b.get("examples", [])[:3]:
                print(f"      • {ex['title']}  (cached_source={ex.get('cached_source', '?')})")
            print()
        return
    print(f"Titles compared:  {s.get('total_titles', '?')}")
    print(f"Outcome changed:  {s.get('changed', '?')}  ({s.get('pct_changed', '?')}%)")
    print(f"Buckets:          {s.get('bucket_count', '?')}")
    if rs:
        print(
            f"Regression summary:  "
            f"regression={rs.get('regression', 0)}  "
            f"recategorization={rs.get('recategorization', 0)}  "
            f"win={rs.get('win', 0)}  "
            f"informational={rs.get('informational', 0)}"
        )
    print()
    for b in result["buckets"][:30]:
        arrow = "→"
        rc = f"[{b.get('regression_class', '?')}]"
        print(f"  {rc:<18} {b['was']:<32} {arrow} {b['is']:<25} {b['count']:>5}  ({b['pct']}%)")
        for ex in b["examples"][:3]:
            loc = f" @ {ex['location']}" if ex["location"] else ""
            print(f"      • {ex['title']}{loc}")
        print()


def _print_probe_summary(result: dict) -> None:
    print(f"\n=== Pattern probe: {result['pattern']} ===")
    print(f"Match kind:       {result['match_kind']}")
    print(f"Titles scanned:   {result['total_titles']}")
    print(f"Matches:          {result['matches']}  ({result['match_pct']}%)\n")
    for ex in result["examples"]:
        loc = f" @ {ex['location']}" if ex["location"] else ""
        print(f"  • {ex['title']}{loc}")


def _print_usage_summary(result: dict) -> None:
    print(f"\n=== Pattern usage (top 30 by match count) ===")
    print(f"Titles scanned:   {result['total_titles']}\n")
    for p in result["patterns"][:30]:
        print(f"  {p['count']:>5}  {p['pattern']}  ({p['kind']})")
        for ex in p["examples"][:2]:
            loc = f" @ {ex['location']}" if ex["location"] else ""
            print(f"         • {ex['title']}{loc}")


if __name__ == "__main__":
    sys.exit(main())
