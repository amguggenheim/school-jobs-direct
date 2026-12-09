"""Merge a swipe-review export into data/jobsweep_decisions.json.

    python -m jobsweep.apply_decisions review-export.json [--decisions PATH] [--dry-run] [--force]

The HTML report's review mode exports a JSON file::

    {"reviewed_at": "2026-12-08T...", "decisions": [
        {"title": "...", "verdict": "target" | "other", "family": "ap" | ... | null,
         "bucket": "...", "reason": "...", "url": "..."}]}

Each title is normalized with the real ``normalize_title`` — the single
source of truth for decision keys — so the page never has to replicate the
normalization, and a decision lands on exactly the title the sweep sees.

Conflict rules (a decision for a title that already has one):

* same verdict -> unchanged, skipped (re-applying an export is idempotent);
* different verdict -> reported and skipped, unless ``--force`` overwrites.

Writes are atomic (temp file + rename) and the file stays sorted, so the
diff is reviewable. Nothing here touches the network, a database, or a
server: it is a local file merge, run by hand after exporting from the page.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import tempfile
from pathlib import Path

from .decisions import DEFAULT_DECISIONS_PATH, clear_decisions_cache, load_decisions
from .families import FAMILY_ORDER
from .filters import normalize_title

# One definition of the decisions file path: decisions.py owns it.
DEFAULT_PATH = DEFAULT_DECISIONS_PATH
VERDICTS = ("target", "other", "drop")
VALID_FAMILIES = frozenset(FAMILY_ORDER)


class ExportError(ValueError):
    """The review export is malformed; nothing was merged."""


def _review_date(data: dict) -> str:
    raw = str(data.get("reviewed_at") or "")[:10]
    try:
        datetime.date.fromisoformat(raw)
        return raw
    except ValueError:
        return datetime.date.today().isoformat()


def validate_export(data: object) -> list[dict]:
    """Return the export's decision list, or raise ExportError."""
    if not isinstance(data, dict) or not isinstance(data.get("decisions"), list):
        raise ExportError("expected an object with a \"decisions\" list "
                          "(export it from the report's review mode)")
    seen: set[str] = set()
    for item in data["decisions"]:
        if not isinstance(item, dict):
            raise ExportError(f"decision is not an object: {item!r}")
        title = item.get("title")
        if not isinstance(title, str) or not title.strip():
            raise ExportError(f"decision has no title: {item!r}")
        key = normalize_title(title)
        if not key:
            raise ExportError(f"title normalizes to nothing: {title!r}")
        if key in seen:
            raise ExportError(f"duplicate title in export: {title!r}")
        seen.add(key)
        verdict = item.get("verdict")
        if verdict not in VERDICTS:
            raise ExportError(f"{title!r}: verdict must be one of "
                              f"{', '.join(VERDICTS)}, got {verdict!r}")
        family = item.get("family")
        if family not in (None, "") and family not in VALID_FAMILIES:
            raise ExportError(f"{title!r}: unknown family {family!r} "
                              f"(expected one of {', '.join(FAMILY_ORDER)})")
    return data["decisions"]


def merge_decisions(decisions_path: Path, items: list[dict], date: str,
                    force: bool = False, dry_run: bool = False) -> dict:
    """Merge validated review items into the decisions file.

    Returns {"added": [...], "updated": [...], "unchanged": [...],
    "conflicts": [...]} with normalized-title keys. ``dry_run`` changes
    nothing on disk.
    """
    clear_decisions_cache()  # never merge against a stale in-process read
    existing = load_decisions(decisions_path)
    merged = dict(existing)
    summary = {"added": [], "updated": [], "unchanged": [], "conflicts": []}
    for item in items:
        key = normalize_title(str(item["title"]))
        verdict = str(item["verdict"])
        family = item.get("family") or None
        bucket = str(item.get("bucket") or "") or "unclassified"
        was = str(item.get("reason") or "")
        reason = f"reviewed {date}: marked {verdict} in swipe review"
        if was:
            reason += f" (was near miss: {was[:80]})"
        entry = {"verdict": verdict, "bucket": bucket, "reason": reason, "date": date}
        if family:
            entry["family"] = family
        old = existing.get(key)
        if old is None:
            merged[key] = entry
            summary["added"].append(key)
        elif str(old.get("verdict")) == verdict:
            summary["unchanged"].append(key)
        elif force:
            merged[key] = entry
            summary["updated"].append(key)
        else:
            summary["conflicts"].append(key)
    if not dry_run and (summary["added"] or summary["updated"]):
        decisions_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(decisions_path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(merged, fh, indent=2, ensure_ascii=False, sort_keys=True)
                fh.write("\n")
            os.replace(tmp, decisions_path)
            clear_decisions_cache()  # the file changed under the cache
        except BaseException:
            os.unlink(tmp)
            raise
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Merge a swipe-review export into the decisions file.")
    parser.add_argument("export", type=Path, help="JSON file exported from the report's review mode")
    parser.add_argument("--decisions", type=Path, default=DEFAULT_PATH,
                        help="decisions file to merge into (default: data/jobsweep_decisions.json)")
    parser.add_argument("--dry-run", action="store_true", help="report what would change, write nothing")
    parser.add_argument("--force", action="store_true", help="overwrite a recorded decision whose verdict differs")
    args = parser.parse_args(argv)
    try:
        data = json.loads(args.export.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        print(f"cannot read export {args.export}: {exc}", file=sys.stderr)
        return 2
    try:
        items = validate_export(data)
    except ExportError as exc:
        print(f"invalid export: {exc}", file=sys.stderr)
        return 2
    summary = merge_decisions(args.decisions, items, _review_date(data),
                              force=args.force, dry_run=args.dry_run)
    if not items:
        print("export has no decisions; nothing to do.")
        return 0
    for key in summary["added"]:
        print(f"  added     {key}")
    for key in summary["updated"]:
        print(f"  updated   {key} (forced)")
    for key in summary["unchanged"]:
        print(f"  unchanged {key} (already recorded the same way)")
    for key in summary["conflicts"]:
        old = load_decisions(args.decisions).get(key, {})
        print(f"  conflict  {key} (recorded: {old.get('verdict')}; "
              f"export says otherwise — skipped, use --force to overwrite)")
    print(f"{len(summary['added'])} added, {len(summary['updated'])} updated, "
          f"{len(summary['unchanged'])} unchanged, {len(summary['conflicts'])} conflicts"
          + (" (dry run — nothing written)" if args.dry_run else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
