"""Artemis Tuner — calibrate the UnifiedScorer from real-world logs.

Reads DISCARDED_NOISE log lines (from artemis.log or in-memory dig logs),
identifies near-misses and kill-switch false negatives, then produces a
JSON calibration report with keyword suggestions.

Two analysis modes
------------------
Near-misses (score 300–399)
    High-value documents that just missed the download gate.
    Word-frequency analysis reveals terms not yet in the scorer that
    repeatedly appear alongside legitimate salary documents.

Kill-switch false negatives (score < 0, base score ≥ 400)
    Documents where a kill-switch fired but the "base" positive score
    (score + 1000 per kill trigger) would have cleared the gate.
    These suggest the kill-switch is too broad or needs scoping.

CLI usage
---------
  python3 -m artemis.tuner                        # reads artemis.log + error.log
  python3 -m artemis.tuner --input path/to.log   # reads a specific log file
"""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# Import scorer constants so the tuner stays in sync automatically
# ---------------------------------------------------------------------------

from artemis.utils.scorer import (
    _URL_HOLY_GRAIL,
    _URL_STRONG_MATCH,
    _URL_KILL_WORDS,
    _RICH_HOLY_GRAIL,
    _RICH_STRONG_MATCH,
    _DOC_TYPE_PHRASES,
    _URL_KILL_PHRASES,
)

# All words already scored (positive or negative) — skip suggesting these
_ALL_KNOWN: frozenset[str] = frozenset({
    *_URL_HOLY_GRAIL,
    *_URL_STRONG_MATCH,
    *_RICH_HOLY_GRAIL,
    *_RICH_STRONG_MATCH,
    *_URL_KILL_WORDS,
})

_KILL_SET: frozenset[str] = frozenset(_URL_KILL_WORDS)

# Words too common or structural to be useful keyword suggestions
_STOP_WORDS: frozenset[str] = frozenset({
    "http", "https", "www", "pdf", "the", "and", "for", "with",
    "from", "this", "that", "are", "was", "has", "have", "not",
    "will", "can", "all", "its", "our", "org", "com", "edu",
    "net", "gov", "files", "file", "document", "documents",
    "public", "school", "schools", "district", "board", "k12",
    "co", "us", "userfiles", "servers", "server", "download",
    "web", "page", "site", "home", "index", "view", "get",
    "set", "data", "info", "about", "new", "old", "year", "date",
    "type", "name", "list", "item", "form", "report", "update",
    "hr", "human", "resources", "personnel", "staff", "employee",
    "employees", "2019", "2020", "2021", "2022", "2023", "2024",
    "2025", "2026", "19", "20", "21", "22", "23", "24", "25",
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
    "regular", "meeting", "agenda", "attachment", "minutes",
})

# ---------------------------------------------------------------------------
# Regex — parse DISCARDED_NOISE lines
# ---------------------------------------------------------------------------

# Matches lines containing [DISCARDED_NOISE] with a score and trailing text.
# Handles both file log format and in-memory dig log format:
#   "2026-02-27 10:30:00 [INFO] [Denver PS] [DISCARDED_NOISE] WAYBACK score=350: title"
#   "[Denver PS] [DISCARDED_NOISE] WAYBACK score=350: title"
#   "[Denver PS] [DISCARDED_NOISE] Direct score=350 (<400): title"
_NOISE_RE = re.compile(
    r"\[DISCARDED_NOISE\].*?score=(-?\d+)(?:\s+\([^)]*\))?\s*:\s*(.+)$",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

def _tokenize(text: str) -> list[str]:
    """Extract lowercase words (3+ chars) from a URL or title, minus stopwords."""
    # Split on common URL/path/filename delimiters as well as spaces
    words = re.findall(r"[a-z][a-z0-9]{2,}", text.lower())
    return [w for w in words if w not in _STOP_WORDS]


def parse_noise_entries(log_lines: list[str]) -> list[dict]:
    """Parse DISCARDED_NOISE entries from raw log lines.

    Returns list of dicts::

        {
          "score":     int,
          "text":      str,   # title or URL from log line
          "tokens":    list[str],
          "killed_by": str | None,  # kill-switch word if score < 0
        }
    """
    entries: list[dict] = []
    for line in log_lines:
        m = _NOISE_RE.search(line)
        if not m:
            continue
        raw_score = int(m.group(1))
        text = m.group(2).strip()
        tokens = _tokenize(text)

        # Identify which kill-switch word fired (for negative-score entries)
        killed_by: Optional[str] = None
        if raw_score < 0:
            text_lower = text.lower()
            for kw in _KILL_SET:
                pattern = r"(?:^|[/\-_\.?&= ])" + re.escape(kw) + r"(?:$|[/\-_\.?&= ])"
                if re.search(pattern, text_lower):
                    killed_by = kw
                    break
            # Also check compound kill phrases
            if killed_by is None:
                for phrase in _URL_KILL_PHRASES:
                    if phrase in text_lower:
                        killed_by = phrase
                        break

        entries.append({
            "score":     raw_score,
            "text":      text,
            "tokens":    tokens,
            "killed_by": killed_by,
        })
    return entries


def _near_misses(entries: list[dict], low: int = 300, high: int = 399) -> list[dict]:
    """Return entries whose score falls within [low, high]."""
    return [e for e in entries if low <= e["score"] <= high]


def _false_negatives(entries: list[dict]) -> list[dict]:
    """Return kill-switch entries whose base score (+ 1000) would have cleared 400."""
    return [
        e for e in entries
        if e["score"] < 0 and e["killed_by"] and (e["score"] + 1000) >= 400
    ]


# ---------------------------------------------------------------------------
# Suggestion generation
# ---------------------------------------------------------------------------

def _word_suggestions(near: list[dict]) -> list[tuple[str, int]]:
    """Words in near-miss texts not already in the scorer, sorted by frequency.

    Only includes words appearing in at least 2 distinct near-miss entries
    (single occurrences are too likely to be noise).
    """
    counter: Counter = Counter()
    for e in near:
        for word in set(e["tokens"]):      # count each word once per entry
            if word not in _ALL_KNOWN:
                counter[word] += 1
    return [(w, c) for w, c in counter.most_common(20) if c >= 2]


def _suggested_weight(word: str, freq: int, total_near: int) -> int:
    """Heuristic weight based on coverage ratio across near-miss entries."""
    ratio = freq / max(total_near, 1)
    if ratio >= 0.50:
        return 150   # appears in ≥50 % of near-misses — very strong signal
    if ratio >= 0.30:
        return 100
    if ratio >= 0.15:
        return 75
    return 50


def _adjustment_suggestions(near: list[dict]) -> dict[str, int]:
    """Suggest weight increases for existing scorer keywords seen frequently in near-misses.

    A word that already has a weight but keeps appearing in near-misses
    probably deserves a small boost (e.g., nudge from 100 → 150).
    """
    counter: Counter = Counter()
    for e in near:
        for tok in set(e["tokens"]):
            if tok in _ALL_KNOWN and tok not in _KILL_SET:
                counter[tok] += 1

    total = len(near)
    adjustments: dict[str, int] = {}
    for word, cnt in counter.most_common(10):
        ratio = cnt / max(total, 1)
        if ratio >= 0.40:          # appears in ≥40 % of near-misses
            adjustments[word] = 50
    return adjustments


# ---------------------------------------------------------------------------
# Calibration report
# ---------------------------------------------------------------------------

def calibrate(log_lines: list[str], near_low: int = 300, near_high: int = 399) -> dict:
    """Run full calibration analysis on a list of raw log lines.

    Returns a calibration report dict with::

        summary             — aggregate counts
        near_miss_details   — top 20 near-miss entries
        false_negative_details — kill-switch entries that would have passed
        kill_switch_review  — which kill words most often fired on good docs
        calibration_json    — paste-ready JSON for scorer.py / config.py
    """
    entries  = parse_noise_entries(log_lines)
    near     = _near_misses(entries, near_low, near_high)
    fn       = _false_negatives(entries)
    total_near = len(near)

    suggestions_raw = _word_suggestions(near)
    adjustments     = _adjustment_suggestions(near)

    # Kill-switch review: which words most commonly blocked high-value docs
    kill_counter: Counter = Counter()
    for e in fn:
        if e["killed_by"]:
            kill_counter[e["killed_by"]] += 1

    # Build top-5 new keyword suggestions
    top5 = suggestions_raw[:5]
    new_keywords: dict[str, int] = {
        word: _suggested_weight(word, freq, total_near)
        for word, freq in top5
    }

    report: dict = {
        "summary": {
            "total_discarded_noise":       len(entries),
            "near_misses_300_399":         total_near,
            "kill_switch_false_negatives": len(fn),
        },
        "near_miss_details": [
            {"score": e["score"], "text": e["text"][:120]}
            for e in near[:20]
        ],
        "false_negative_details": [
            {
                "score":      e["score"],
                "base_score": e["score"] + 1000,
                "killed_by":  e["killed_by"],
                "text":       e["text"][:120],
            }
            for e in fn[:10]
        ],
        "kill_switch_review": [
            {
                "word":        w,
                "occurrences": c,
                "suggestion":  (
                    f"'{w}' blocked {c} document(s) that would have scored ≥400. "
                    f"Consider scoping to path-specific patterns (e.g. /{w}/ only)."
                ),
            }
            for w, c in kill_counter.most_common()
        ],
        "all_candidate_words": [
            {"word": w, "frequency": c, "suggested_weight": _suggested_weight(w, c, total_near)}
            for w, c in suggestions_raw
        ],
        "calibration_json": {
            "new_keywords":  new_keywords,
            "adjustments":   adjustments,
        },
    }
    return report


def calibrate_from_files(near_low: int = 300, near_high: int = 399) -> dict:
    """Run calibration reading artemis.log (INFO+) and error.log (WARNING+) from disk."""
    from artemis.config import VAULT_ROOT
    lines: list[str] = []
    for log_name in ("artemis.log", "error.log"):
        p = VAULT_ROOT / log_name
        if p.exists():
            with open(p, encoding="utf-8", errors="replace") as f:
                lines.extend(f.readlines())
    if not lines:
        return {
            "summary": {
                "total_discarded_noise": 0,
                "near_misses_300_399": 0,
                "kill_switch_false_negatives": 0,
            },
            "near_miss_details": [],
            "false_negative_details": [],
            "kill_switch_review": [],
            "all_candidate_words": [],
            "calibration_json": {"new_keywords": {}, "adjustments": {}},
            "_note": "No log data found. Run artemis CLI or trigger a Big Dig first.",
        }
    return calibrate(lines, near_low, near_high)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main() -> None:
    import argparse
    ap = argparse.ArgumentParser(
        description="Artemis Tuner — calibrate the UnifiedScorer from real-world logs"
    )
    ap.add_argument(
        "--input", metavar="PATH",
        help="Log file to analyse (default: reads artemis.log + error.log from Vault)",
    )
    ap.add_argument("--low",  type=int, default=300, help="Near-miss lower bound (default: 300)")
    ap.add_argument("--high", type=int, default=399, help="Near-miss upper bound (default: 399)")
    args = ap.parse_args()

    if args.input:
        with open(args.input, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        report = calibrate(lines, args.low, args.high)
    else:
        report = calibrate_from_files(args.low, args.high)

    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
