"""CLI to consult Gemini Pro with a problem + optional file context.

Has its own $25/month budget cap (separate from the production Gemini budget
in web/services/gemini_budget.py — so my consults don't starve extraction).
Cap configured via CONSULT_MONTHLY_USD_CAP, default 25.0. Spend tracked in
data/consult_budget.json (per UTC month).

Usage:
    # General consult
    python -m scripts.consult_gemini --problem "..." --file path/to/file.py [--model gemini-2.5-pro]

    # Pre-commit / pre-push code review of the current diff
    python -m scripts.consult_gemini --review-diff [--against main]

Reads GOOGLE_API_KEY from environment (source .env.local first).
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

# Per-1M-token USD pricing (matches web/services/gemini_budget.py).
_PRICES = {
    "gemini-2.5-flash":      (0.075, 0.30),
    "gemini-2.5-flash-lite": (0.075, 0.30),
    "gemini-2.5-pro":        (1.25,  5.00),
    "gemini-1.5-flash":      (0.075, 0.30),
    "gemini-1.5-pro":        (1.25,  5.00),
}
_DEFAULT_PRICE = (1.25, 5.00)

_BUDGET_FILE = Path(__file__).resolve().parent.parent / "data" / "consult_budget.json"


def _load_budget() -> dict:
    if not _BUDGET_FILE.exists():
        return {}
    try:
        return json.loads(_BUDGET_FILE.read_text())
    except Exception:
        return {}


def _save_budget(data: dict) -> None:
    _BUDGET_FILE.parent.mkdir(parents=True, exist_ok=True)
    _BUDGET_FILE.write_text(json.dumps(data, indent=2, sort_keys=True))


def _current_month() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def _check_budget(cap_usd: float) -> tuple[bool, float]:
    data = _load_budget()
    month = _current_month()
    spent = float(data.get(month, 0.0))
    return spent < cap_usd, spent


def _record_spend(cost_usd: float) -> float:
    data = _load_budget()
    month = _current_month()
    data[month] = float(data.get(month, 0.0)) + cost_usd
    _save_budget(data)
    return data[month]


_REVIEW_PROMPT = """You are reviewing a code diff before it ships. Be terse, specific,
and skeptical. Surface only real issues — do not pad with praise or generic
"consider adding tests" suggestions.

For each issue found, output one line in this format:
  [SEVERITY] file:line — issue (proposed fix)

SEVERITY: BLOCK (ship-stopper bug), WARN (likely bug or risk), NIT (style only).

Focus on:
- Logic bugs, off-by-one errors, incorrect conditions
- Concurrency / race conditions
- SQL injection, XSS, SSRF, auth bypass
- Resource leaks (unclosed connections, files)
- Missing null/empty/exception handling at real boundaries (NOT internal code)
- API contract violations (wrong return type, missing async/await)
- Dead code paths or unreachable branches
- Inconsistencies with the repo's existing patterns (if visible)

Skip:
- Style preferences not enforced by the repo
- "You should add a test" unless the change is high-risk and untested
- Suggesting refactors of working code
- Defensive validation against impossible inputs

If the diff looks fine, say exactly: "No issues found." Nothing else.

Diff follows.

"""


def _git_diff(against: str | None) -> str:
    """Return the diff to review.

    With no --against ref, returns staged + unstaged (uncommitted) changes
    against HEAD. With --against, returns the diff between that ref and HEAD.
    """
    cmd = ["git", "diff"]
    if against:
        cmd.extend([f"{against}...HEAD"])
    else:
        cmd.append("HEAD")
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=True)
        return result.stdout
    except subprocess.CalledProcessError as exc:
        print(f"error: git diff exited {exc.returncode}: {exc.stderr.strip()}", file=sys.stderr)
        sys.exit(2)
    except Exception as exc:
        print(f"error: git diff failed: {exc}", file=sys.stderr)
        sys.exit(2)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--problem")
    ap.add_argument("--file", action="append", default=[])
    ap.add_argument("--model", default="gemini-2.5-pro")
    ap.add_argument("--max-bytes-per-file", type=int, default=20_000)
    ap.add_argument("--show-budget", action="store_true", help="Print month-to-date spend and exit")
    ap.add_argument("--review-diff", action="store_true", help="Review the current git diff (uncommitted by default)")
    ap.add_argument("--against", help="With --review-diff, diff this ref against HEAD (e.g. main, origin/main, HEAD~1)")
    args = ap.parse_args()

    cap_usd = float(os.environ.get("CONSULT_MONTHLY_USD_CAP", "25.0"))

    if args.show_budget:
        ok, spent = _check_budget(cap_usd)
        print(f"month={_current_month()} spent=${spent:.4f} cap=${cap_usd:.2f} blocked={not ok}")
        return 0

    if args.review_diff:
        diff = _git_diff(args.against)
        if not diff.strip():
            scope = f"{args.against}...HEAD" if args.against else "uncommitted vs HEAD"
            print(f"No diff to review ({scope}).")
            return 0
        # Truncate huge diffs — Pro context is large but cost grows linearly
        max_diff_bytes = 80_000
        if len(diff) > max_diff_bytes:
            print(
                f"warning: diff is {len(diff)} bytes; truncating to {max_diff_bytes}",
                file=sys.stderr,
            )
            diff = diff[:max_diff_bytes] + "\n... [truncated]\n"
        args.problem = _REVIEW_PROMPT + diff
        # Diff review is well-bounded — Flash is plenty and ~17x cheaper than Pro.
        # Only override the default; respect explicit --model gemini-2.5-pro.
        cli_specified_model = "--model" in sys.argv
        if args.model == "gemini-2.5-pro" and not cli_specified_model:
            args.model = "gemini-2.5-flash"
            print("(review-diff: defaulting to gemini-2.5-flash; override with --model gemini-2.5-pro)", file=sys.stderr)

    if not args.problem:
        ap.error("--problem is required (unless --show-budget or --review-diff)")

    api_key = os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print("error: GOOGLE_API_KEY not set (source .env.local)", file=sys.stderr)
        return 2

    ok, spent = _check_budget(cap_usd)
    if not ok:
        print(
            f"error: consult budget exhausted for {_current_month()} "
            f"(${spent:.4f} >= ${cap_usd:.2f}). "
            f"Raise CONSULT_MONTHLY_USD_CAP or wait for next month.",
            file=sys.stderr,
        )
        return 3

    try:
        from google import genai
    except ImportError:
        print("error: google-genai not installed", file=sys.stderr)
        return 2

    parts = [args.problem.strip(), ""]
    for path_str in args.file:
        p = Path(path_str)
        if not p.exists():
            print(f"warning: file not found: {p}", file=sys.stderr)
            continue
        try:
            text = p.read_text(errors="replace")[: args.max_bytes_per_file]
        except Exception as exc:
            print(f"warning: could not read {p}: {exc}", file=sys.stderr)
            continue
        parts.extend([f"--- BEGIN {p} ---", text, f"--- END {p} ---", ""])

    prompt = "\n".join(parts)

    client = genai.Client(api_key=api_key)
    # Retry on transient 503/UNAVAILABLE — Pro especially gets overloaded.
    import time
    last_exc = None
    for attempt in range(3):
        try:
            resp = client.models.generate_content(
                model=args.model,
                contents=prompt,
                config={"http_options": {"timeout": 120_000}},
            )
            break
        except Exception as exc:
            last_exc = exc
            if "503" in str(exc) or "UNAVAILABLE" in str(exc).upper():
                if attempt < 2:
                    delay = 2 ** attempt * 2  # 2s, 4s
                    print(f"transient error (attempt {attempt+1}/3): retrying in {delay}s", file=sys.stderr)
                    time.sleep(delay)
                    continue
            raise
    else:
        raise last_exc  # type: ignore[misc]

    in_tok = int(getattr(getattr(resp, "usage_metadata", None), "prompt_token_count", 0) or 0)
    out_tok = int(getattr(getattr(resp, "usage_metadata", None), "candidates_token_count", 0) or 0)
    p_in, p_out = _PRICES.get(args.model, _DEFAULT_PRICE)
    cost = (in_tok * p_in + out_tok * p_out) / 1_000_000.0
    new_total = _record_spend(cost)

    print(resp.text or "")
    print(
        f"\n--- consult cost: ${cost:.4f} "
        f"(in={in_tok}, out={out_tok}, model={args.model}) | "
        f"month-to-date: ${new_total:.4f} / ${cap_usd:.2f} ---",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
