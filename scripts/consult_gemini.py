"""CLI to consult Gemini Pro with a problem + optional file context.

Has its own $25/month budget cap (separate from the production Gemini budget
in web/services/gemini_budget.py — so my consults don't starve extraction).
Cap configured via CONSULT_MONTHLY_USD_CAP, default 25.0. Spend tracked in
data/consult_budget.json (per UTC month).

Usage:
    python -m scripts.consult_gemini --problem "..." --file path/to/file.py [--file ...] [--model gemini-2.5-pro]

Reads GOOGLE_API_KEY from environment (source .env.local first).
"""
from __future__ import annotations

import argparse
import json
import os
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


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--problem")
    ap.add_argument("--file", action="append", default=[])
    ap.add_argument("--model", default="gemini-2.5-pro")
    ap.add_argument("--max-bytes-per-file", type=int, default=20_000)
    ap.add_argument("--show-budget", action="store_true", help="Print month-to-date spend and exit")
    args = ap.parse_args()

    cap_usd = float(os.environ.get("CONSULT_MONTHLY_USD_CAP", "25.0"))

    if args.show_budget:
        ok, spent = _check_budget(cap_usd)
        print(f"month={_current_month()} spent=${spent:.4f} cap=${cap_usd:.2f} blocked={not ok}")
        return 0

    if not args.problem:
        ap.error("--problem is required (unless --show-budget)")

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
    resp = client.models.generate_content(
        model=args.model,
        contents=prompt,
        config={"http_options": {"timeout": 120_000}},
    )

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
