#!/usr/bin/env python3
"""
OneBoard Scraper Health Check — reusable, read-only fleet sweep.

Runs each district's ``fetch_listings()`` and prints one row per district:
district, scraper type, job count, elapsed seconds, status, 3 sample titles.

Design guarantees
-----------------
* **No side effects.** Nothing is written to the database, no email is sent,
  no config is mutated. Safe to re-run as often as you like.
* **Hard per-district timeout.** Each district runs in its own *subprocess*,
  not a thread, so a wedged Playwright page or a socket stuck in C code can
  actually be killed. A thread-based timeout cannot do this.
* **Total failure isolation.** One district raising (or segfaulting, or
  hanging) can never abort the sweep. The worker's exception is captured and
  reported as a row.
* **Polite.** Randomized jitter between districts (default 5-15s), and one
  district at a time — never parallel requests to the same ATS vendor.

Usage
-----
    # One or more districts (case-insensitive substring match)
    python scripts/scraper_health.py "Jefferson County" Boulder

    # Everything in the registry that is marked active
    python scripts/scraper_health.py --all

    # Only a region (repeatable)
    python scripts/scraper_health.py --region "Denver Metro" --region "Chicago Suburbs"

    # Tighter timeout, heavier jitter, save machine-readable results
    python scripts/scraper_health.py --all --timeout 180 \
        --jitter-min 8 --jitter-max 20 --json /tmp/health.json

Exit code is 0 if every attempted district returned at least one job,
1 otherwise (so it can be used as a smoke check in a shell pipeline).
"""
from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import random
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

# ── Tunables ──────────────────────────────────────────────────────────────
DEFAULT_TIMEOUT_SECONDS = 150      # hard per-district wall clock
DEFAULT_JITTER_MIN = 5.0           # polite pause between districts
DEFAULT_JITTER_MAX = 15.0
SLOW_THRESHOLD_SECONDS = 60.0      # flagged as "slow" in the report

# Status values (kept short so the table stays readable)
ST_OK = "OK"
ST_ZERO = "ZERO"           # ran clean but parsed nothing — silent-zero risk
ST_BLOCKED = "BLOCKED"     # ScraperBlocked (403/429/503 truncation guard)
ST_ERROR = "ERROR"         # any other exception
ST_TIMEOUT = "TIMEOUT"     # killed at the hard deadline
ST_CRASH = "CRASH"         # subprocess died without reporting (segfault/OOM)
ST_SKIP = "SKIP"           # not attempted (inactive, or filtered out)


# ── Registry loading ──────────────────────────────────────────────────────
def load_registry(registry_path: Path | None = None) -> list[dict]:
    """Read config/district_registry.yaml into a list of scraper configs.

    The returned dicts are exactly what ``scrapers.registry.get_scraper``
    expects: a ``name``, ``url``, ``scraper`` type, plus the extra keys the
    scrapers read opportunistically (``city_state`` is used as a location
    fallback by several of them).
    """
    import yaml

    path = registry_path or (_PROJECT_ROOT / "config" / "district_registry.yaml")
    with open(path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}

    districts: list[dict] = []
    for name, cfg in (data.get("districts") or {}).items():
        cfg = cfg or {}
        districts.append({
            "name": name,
            "url": cfg.get("url", ""),
            "scraper": cfg.get("scraper", "generic_html"),
            "region": cfg.get("region", ""),
            "city_state": cfg.get("city_state", ""),
            "active": bool(cfg.get("active", True)),
            "notes": cfg.get("notes", ""),
        })
    return districts


def select_districts(
    all_districts: list[dict],
    names: list[str],
    regions: list[str],
    want_all: bool,
    include_inactive: bool,
    excludes: list[str] | None = None,
) -> list[dict]:
    """Resolve CLI selectors to a concrete district list, preserving order.

    ``names`` are case-insensitive substring matches so "Jefferson" or
    "jeffco county" style shorthand works without exact registry spelling.
    """
    selected: list[dict] = []

    if want_all or regions:
        for d in all_districts:
            if regions and d["region"] not in regions:
                continue
            selected.append(d)

    for needle in names:
        low = needle.lower()
        hits = [d for d in all_districts if low in d["name"].lower()]
        if not hits:
            print(f"  !! no district in the registry matches {needle!r}", file=sys.stderr)
            continue
        selected.extend(hits)

    # De-duplicate while preserving first-seen order
    seen: set[str] = set()
    unique: list[dict] = []
    for d in selected:
        if d["name"] in seen:
            continue
        seen.add(d["name"])
        unique.append(d)

    # Drop anything the caller asked to leave out (also substring-matched).
    for needle in (excludes or []):
        low = needle.lower()
        unique = [d for d in unique if low not in d["name"].lower()]

    if not include_inactive:
        for d in unique:
            if not d["active"]:
                d["_skip_reason"] = "marked active: false in registry"

    return unique


# ── The worker that actually runs a scraper ───────────────────────────────
def _worker(district: dict, settings: dict, result_queue) -> None:
    """Run one district's ``fetch_listings()`` and push a result dict.

    Runs in a *separate process*. Every exception is caught and reported —
    the parent must never be able to inherit a failure from here.
    """
    started = time.time()
    try:
        from scrapers.base import ScraperBlocked
        from scrapers.registry import get_scraper

        scraper = get_scraper(district, settings)
        listings = scraper.fetch_listings() or []
        titles = [(getattr(j, "title", "") or "").strip() for j in listings]
        titles = [t for t in titles if t]
        result_queue.put({
            "status": ST_OK if listings else ST_ZERO,
            "job_count": len(listings),
            "titles": titles,
            "elapsed": time.time() - started,
            "error": None,
        })
    except BaseException as exc:  # noqa: BLE001 — deliberately total
        # ScraperBlocked gets its own status so "they refused us" is
        # distinguishable from "our parser broke".
        is_blocked = type(exc).__name__ == "ScraperBlocked"
        result_queue.put({
            "status": ST_BLOCKED if is_blocked else ST_ERROR,
            "job_count": 0,
            "titles": [],
            "elapsed": time.time() - started,
            "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc(limit=6),
        })


def check_district(district: dict, timeout: float, settings: dict) -> dict:
    """Run one district under a hard wall-clock deadline. Never raises."""
    base = {
        "name": district["name"],
        "scraper": district["scraper"],
        "region": district.get("region", ""),
        "url": district.get("url", ""),
        "job_count": 0,
        "titles": [],
        "elapsed": 0.0,
        "error": None,
    }

    if district.get("_skip_reason"):
        return {**base, "status": ST_SKIP, "error": district["_skip_reason"]}

    # "spawn" gives the child a clean interpreter — no inherited sockets,
    # no inherited Playwright state from a previous district.
    ctx = mp.get_context("spawn")
    queue = ctx.Queue()
    proc = ctx.Process(target=_worker, args=(district, settings, queue), daemon=True)

    started = time.monotonic()
    proc.start()

    # Deliberately NOT proc.join(timeout).
    #
    # Process.join(timeout) is not a hard deadline. Internally it waits on the
    # child's sentinel pipe and, the moment that pipe reports readable, calls
    # os.waitpid() in BLOCKING mode ("this shouldn't block if wait() returned
    # successfully"). When a child spawns grandchildren that inherit the
    # sentinel's write end — exactly what Playwright does, launching node and
    # Chromium — the pipe can report readable while the child is still alive,
    # and that blocking waitpid then ignores the timeout completely.
    # Observed live 2026-12-04: Adams 12 ran 709s under a 180s cap.
    #
    # is_alive() calls poll(WNOHANG), which never blocks, so polling it
    # against a monotonic deadline is a real bound.
    deadline = started + timeout
    while proc.is_alive() and time.monotonic() < deadline:
        time.sleep(0.25)

    if proc.is_alive():
        proc.kill()                 # SIGKILL — the whole point of a subprocess
        # Reap without blocking indefinitely, for the same reason as above.
        reap_deadline = time.monotonic() + 10
        while proc.is_alive() and time.monotonic() < reap_deadline:
            time.sleep(0.1)
        return {
            **base,
            "status": ST_TIMEOUT,
            "elapsed": time.monotonic() - started,
            "error": f"hard timeout after {timeout:.0f}s (process killed)",
        }

    # The process exited. It normally left a result behind; if it died
    # violently (segfault, OOM-kill) the queue is empty.
    try:
        payload = queue.get_nowait()
    except Exception:
        return {
            **base,
            "status": ST_CRASH,
            "elapsed": time.monotonic() - started,
            "error": f"worker exited with code {proc.exitcode} and reported nothing",
        }
    finally:
        try:
            queue.close()
        except Exception:
            pass

    # The PARENT's wall clock is authoritative for `elapsed` — that is the
    # real cost of this district in a daily run, including interpreter spawn
    # and any time the worker spent handing its result back. The worker's own
    # measurement is kept separately so a gap between the two is visible
    # (a large gap means the deadline is not being enforced where we think).
    wall = time.monotonic() - started
    payload["worker_elapsed"] = payload.get("elapsed", wall)
    payload["elapsed"] = wall
    return {**base, **payload}


# ── Reporting ─────────────────────────────────────────────────────────────
def _fmt_samples(titles: list[str], n: int = 3, width: int = 46) -> str:
    """Render up to ``n`` sample titles as one compact cell."""
    if not titles:
        return "—"
    out = []
    for t in titles[:n]:
        t = " ".join(t.split())
        out.append(t if len(t) <= width else t[: width - 1] + "…")
    extra = len(titles) - len(out)
    joined = " | ".join(out)
    return f"{joined} (+{extra} more)" if extra > 0 else joined


def print_table(results: list[dict]) -> None:
    """Print the health table plus a verdict summary."""
    headers = ("DISTRICT", "SCRAPER", "JOBS", "ELAPSED", "STATUS", "SAMPLE TITLES (first 3)")
    name_w = max([len(r["name"]) for r in results] + [len(headers[0])])
    scr_w = max([len(r["scraper"]) for r in results] + [len(headers[1])])

    line = (
        f"{headers[0]:<{name_w}}  {headers[1]:<{scr_w}}  {headers[2]:>5}  "
        f"{headers[3]:>8}  {headers[4]:<8}  {headers[5]}"
    )
    print()
    print(line)
    print("─" * min(len(line) + 40, 200))

    for r in results:
        detail = _fmt_samples(r["titles"]) if r["titles"] else (r.get("error") or "—")
        if not r["titles"] and r.get("error"):
            detail = " ".join(str(r["error"]).split())[:110]
        slow = "*" if r["elapsed"] > SLOW_THRESHOLD_SECONDS else " "
        count = str(r["job_count"]) if r["status"] in (ST_OK, ST_ZERO) else "—"
        print(
            f"{r['name']:<{name_w}}  {r['scraper']:<{scr_w}}  {count:>5}  "
            f"{r['elapsed']:>7.1f}s{slow} {r['status']:<8}  {detail}"
        )

    attempted = [r for r in results if r["status"] != ST_SKIP]
    ok = [r for r in attempted if r["status"] == ST_OK]
    print("─" * min(len(line) + 40, 200))
    print(
        f"  {len(ok)} OK   "
        f"{sum(1 for r in attempted if r['status'] == ST_ZERO)} ZERO   "
        f"{sum(1 for r in attempted if r['status'] == ST_BLOCKED)} BLOCKED   "
        f"{sum(1 for r in attempted if r['status'] == ST_ERROR)} ERROR   "
        f"{sum(1 for r in attempted if r['status'] == ST_TIMEOUT)} TIMEOUT   "
        f"{sum(1 for r in attempted if r['status'] == ST_CRASH)} CRASH   "
        f"{sum(1 for r in results if r['status'] == ST_SKIP)} SKIP"
    )
    print(f"  Total jobs seen: {sum(r['job_count'] for r in results)}")

    slow_ones = [r for r in attempted if r["elapsed"] > SLOW_THRESHOLD_SECONDS]
    if slow_ones:
        print(
            f"  * slower than {SLOW_THRESHOLD_SECONDS:.0f}s: "
            + ", ".join(f"{r['name']} ({r['elapsed']:.0f}s)" for r in slow_ones)
        )
    print()


# ── CLI ───────────────────────────────────────────────────────────────────
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Health-check district scrapers. Read-only: no DB writes, no email.",
    )
    parser.add_argument("districts", nargs="*", metavar="NAME",
                        help="District name substrings (case-insensitive)")
    parser.add_argument("--all", action="store_true",
                        help="Check every district in the registry")
    parser.add_argument("--region", action="append", default=[], metavar="REGION",
                        help='Check a whole region, e.g. --region "Denver Metro" (repeatable)')
    parser.add_argument("--exclude", action="append", default=[], metavar="NAME",
                        help="Leave a district out of the sweep (substring, repeatable)")
    parser.add_argument("--include-inactive", action="store_true",
                        help="Also run districts marked active: false (default: report as SKIP)")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS,
                        metavar="SECONDS", help=f"Hard per-district deadline (default {DEFAULT_TIMEOUT_SECONDS:.0f})")
    parser.add_argument("--jitter-min", type=float, default=DEFAULT_JITTER_MIN, metavar="SECONDS")
    parser.add_argument("--jitter-max", type=float, default=DEFAULT_JITTER_MAX, metavar="SECONDS")
    parser.add_argument("--json", dest="json_path", metavar="PATH",
                        help="Also write the full results (all titles) to this JSON file")
    parser.add_argument("--request-timeout", type=float, default=30.0, metavar="SECONDS",
                        help="Per-HTTP-request timeout handed to the scraper (default 30)")
    args = parser.parse_args(argv)

    if not (args.districts or args.all or args.region):
        parser.error("name at least one district, or pass --all / --region")

    registry = load_registry()
    targets = select_districts(
        registry, args.districts, args.region, args.all,
        args.include_inactive, args.exclude,
    )
    if not targets:
        print("No districts selected.", file=sys.stderr)
        return 1

    # Matches what web/services/scrape_orchestrator.py hands the scrapers, so
    # a health result reflects how the district behaves in a real run. The UA
    # is resolved here rather than left to a None default: a request with no
    # User-Agent header at all gets different (sometimes empty) responses.
    from scrapers.base import _random_ua

    settings = {
        "request_delay_seconds": 1,
        "request_timeout_seconds": args.request_timeout,
        "user_agent": _random_ua(),
        "max_retries": 2,
        "initial_base_delay": 1.0,
    }

    started_at = datetime.now(timezone.utc)
    runnable = [d for d in targets if not d.get("_skip_reason")]
    print(f"\nScraper health check — {len(targets)} district(s), "
          f"{len(runnable)} runnable — READ ONLY (no DB, no email)")
    print(f"Started {started_at.astimezone().strftime('%Y-%m-%d %H:%M:%S %Z')} · "
          f"timeout {args.timeout:.0f}s · jitter {args.jitter_min:.0f}-{args.jitter_max:.0f}s")
    print("─" * 78)

    results: list[dict] = []
    for idx, district in enumerate(targets, 1):
        label = f"[{idx}/{len(targets)}] {district['name']} ({district['scraper']})"
        print(f"  {label} …", end="", flush=True)

        result = check_district(district, args.timeout, settings)
        results.append(result)

        if result["status"] == ST_SKIP:
            print("  SKIP")
            continue
        print(f"  {result['status']} · {result['job_count']} jobs · {result['elapsed']:.1f}s")
        if result.get("error"):
            print(f"      -> {' '.join(str(result['error']).split())[:160]}")

        # Polite pause before the next district (skip after the last one)
        if idx < len(targets):
            nap = random.uniform(args.jitter_min, args.jitter_max)
            time.sleep(nap)

    print_table(results)

    if args.json_path:
        payload = {
            "generated_at": started_at.isoformat(),
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "timeout_seconds": args.timeout,
            "results": results,
        }
        out = Path(args.json_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
        print(f"  JSON → {out}\n")

    attempted = [r for r in results if r["status"] != ST_SKIP]
    return 0 if attempted and all(r["status"] == ST_OK for r in attempted) else 1


if __name__ == "__main__":
    sys.exit(main())
