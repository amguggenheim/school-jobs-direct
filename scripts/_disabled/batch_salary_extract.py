#!/usr/bin/env python3
"""
Batch Gemini salary extraction — scan a directory of PDFs, extract all, write JSON reports.

Usage:
  python scripts/batch_salary_extract.py data/pdfs/
  python scripts/batch_salary_extract.py data/pdfs/ --skip-existing
  python scripts/batch_salary_extract.py data/pdfs/ --report report.md

After running, review data/salaries/*/salary_final.json, then import approved files:
  python scripts/wizard.py --import

Requires GOOGLE_API_KEY env var.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("batch_extract")

# Re-use all the heavy lifting from wizard.py
from scripts.wizard import (  # type: ignore
    _extract_with_gemini,
    _gemini_result_to_rows,
    audit_district,
    export_district,
    _district_slug,
    OUTPUT_DIR,
    CURRENT_SCHOOL_YEAR,
)


def _already_extracted(district_name: str) -> bool:
    slug = _district_slug(district_name)
    return (OUTPUT_DIR / slug / "salary_final.json").exists()


def extract_pdf(pdf_path: Path, skip_existing: bool) -> dict:
    """Extract one PDF (all years). Returns a result dict for reporting."""
    result = {
        "file": pdf_path.name,
        "district": None,
        "school_year": None,
        "rows": 0,
        "audit_status": None,
        "issues": [],
        "skipped": False,
        "error": None,
        "output_path": None,
    }

    logger.info("Processing: %s", pdf_path.name)

    try:
        raw = _extract_with_gemini(pdf_path)
    except Exception as exc:
        result["error"] = str(exc)
        logger.error("  Gemini failed: %s", exc)
        return result

    try:
        year_list = _gemini_result_to_rows(raw)
    except ValueError as exc:
        result["error"] = str(exc)
        logger.error("  Parse failed: %s", exc)
        return result

    if not year_list or all(not rows for _, _, rows, _, _ in year_list):
        result["error"] = "Gemini returned 0 rows"
        logger.error("  0 rows returned.")
        return result

    # Use current year as the "primary" for reporting; fall back to most recent
    primary = next((t for t in year_list if t[1] == CURRENT_SCHOOL_YEAR), year_list[-1])
    district_name = primary[0]
    school_year = primary[1]

    result["district"] = district_name
    result["school_year"] = school_year

    if skip_existing and _already_extracted(district_name):
        result["skipped"] = True
        logger.info("  Skipping %s (already extracted)", district_name)
        return result

    if len(year_list) > 1:
        years_str = ", ".join(sy for _, sy, _, _, _ in year_list)
        logger.info("  Multi-year CBA: %s", years_str)

    last_out_path = None
    total_rows = 0
    for d, sy, rows, rules, extraction_flags in year_list:
        if not rows:
            continue
        audit = audit_district(rows, rules, extraction_flags)
        out_path = export_district(d, pdf_path, rows, rules, audit, extraction_flags)
        if sy == CURRENT_SCHOOL_YEAR:
            result["audit_status"] = audit["status"]
            result["issues"] = audit["issues"]
            result["output_path"] = str(out_path.relative_to(_PROJECT_ROOT))
            last_out_path = out_path
        total_rows += len(rows)

        icon = "✓" if audit["status"] == "OK" else "⚠"
        stats = audit["stats"]
        logger.info(
            "  %s %s (%s) — %d rows, %d lanes, %s",
            icon, d, sy, stats.get("total_rows", 0),
            len(stats.get("lanes", [])), audit["status"],
        )
        for issue in audit["issues"]:
            logger.warning("    ⚠ %s", issue)

    result["rows"] = total_rows
    if result["output_path"] is None and last_out_path:
        result["output_path"] = str(last_out_path.relative_to(_PROJECT_ROOT))

    return result


def write_markdown_report(results: list[dict], report_path: Path) -> None:
    lines = [
        "# Batch Salary Extraction Report",
        f"Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}",
        "",
        f"**{len(results)} PDFs processed**",
        "",
        "## Summary",
        "",
        "| File | District | Year | Rows | Status | Issues |",
        "|------|----------|------|------|--------|--------|",
    ]
    for r in results:
        status = "⚠ SKIPPED" if r["skipped"] else ("❌ ERROR" if r["error"] else ("✅ OK" if r["audit_status"] == "OK" else "⚠ REVIEW"))
        issues_str = "; ".join(r["issues"][:2]) if r["issues"] else ("— " + r["error"] if r["error"] else "—")
        district = r["district"] or "?"
        school_year = r["school_year"] or "?"
        lines.append(f"| {r['file']} | {district} | {school_year} | {r['rows']} | {status} | {issues_str} |")

    ok = sum(1 for r in results if r["audit_status"] == "OK")
    review = sum(1 for r in results if r["audit_status"] == "NEEDS_REVIEW")
    errors = sum(1 for r in results if r["error"])
    skipped = sum(1 for r in results if r["skipped"])

    lines += [
        "",
        "## Counts",
        f"- ✅ OK: {ok}",
        f"- ⚠ Needs review: {review}",
        f"- ❌ Errors: {errors}",
        f"- ⏩ Skipped (already extracted): {skipped}",
        "",
        "## Next Steps",
        "1. Review `data/salaries/*/salary_final.json` files marked NEEDS_REVIEW",
        "2. Import approved files: `python scripts/wizard.py --import`",
        "3. Force-import reviewed files: `python scripts/wizard.py --import-force --district \"Name\"`",
    ]

    report_path.write_text("\n".join(lines), encoding="utf-8")
    logger.info("Report written to: %s", report_path)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Batch Gemini salary extraction for a directory of PDFs",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("dir", metavar="DIR", help="Directory containing .pdf files")
    parser.add_argument(
        "--skip-existing", action="store_true",
        help="Skip PDFs whose district already has a salary_final.json",
    )
    parser.add_argument(
        "--report", metavar="FILE", default="",
        help="Write a markdown summary report to this file (default: batch_extract_report.md in DIR)",
    )
    args = parser.parse_args()

    pdf_dir = Path(args.dir)
    if not pdf_dir.is_dir():
        print(f"ERROR: Not a directory: {pdf_dir}")
        sys.exit(1)

    pdfs = sorted(pdf_dir.glob("*.pdf"))
    if not pdfs:
        print(f"No .pdf files found in: {pdf_dir}")
        sys.exit(0)

    print(f"Found {len(pdfs)} PDF(s) in {pdf_dir}/")
    print()

    results = []
    for pdf_path in pdfs:
        r = extract_pdf(pdf_path, skip_existing=args.skip_existing)
        results.append(r)
        print()

    ok = sum(1 for r in results if r["audit_status"] == "OK")
    review = sum(1 for r in results if r["audit_status"] == "NEEDS_REVIEW")
    errors = sum(1 for r in results if r["error"])
    skipped = sum(1 for r in results if r["skipped"])

    print("=" * 60)
    print(f"Done: {ok} OK | {review} NEEDS REVIEW | {errors} errors | {skipped} skipped")
    print()
    if review > 0 or errors > 0:
        print("Review flagged files before importing.")
    print(f"Output: {OUTPUT_DIR}/")
    print("Next step: python scripts/wizard.py --import")

    report_path = Path(args.report) if args.report else pdf_dir / "batch_extract_report.md"
    write_markdown_report(results, report_path)


if __name__ == "__main__":
    main()
