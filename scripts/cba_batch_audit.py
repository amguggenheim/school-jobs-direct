#!/usr/bin/env python3
"""
OneBoard CBA Batch Audit — scan a directory of downloaded CBA PDFs,
extract salary data via Gemini, run the audit layer, and produce a
single self-contained HTML report with direct links to pay-relevant pages.

Usage:
  python scripts/cba_batch_audit.py                          # scan data/cbas/
  python scripts/cba_batch_audit.py ~/Desktop/CBAs           # custom dir
  python scripts/cba_batch_audit.py ~/Desktop/CBAs --fresh   # re-extract (ignore cached JSON)
  python scripts/cba_batch_audit.py ~/Desktop/CBAs --limit 5 # first 5 PDFs only (testing)

Output:
  {input_dir}/cba_audit_report.html  — open in any browser
  {input_dir}/**/*.json              — per-PDF sidecar JSON (reused on next run)

PDF links use file:// URLs with #page=N fragments so clicking "View pay pages"
opens the right page in your default PDF viewer.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import logging
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("cba_batch_audit")

DATA_DIR = _PROJECT_ROOT / "data" / "cbas"
DEFAULT_OUTPUT_NAME = "cba_audit_report.html"


# ── Import wizard functions ───────────────────────────────────────────────────

def _load_wizard():
    """Import extraction and audit functions from wizard.py."""
    try:
        from wizard import (
            _extract_with_gemini,
            _gemini_result_to_rows,
            audit_district,
            CURRENT_SCHOOL_YEAR,
        )
        return _extract_with_gemini, _gemini_result_to_rows, audit_district, CURRENT_SCHOOL_YEAR
    except ImportError as exc:
        print(f"ERROR: Cannot import wizard.py: {exc}")
        print("Make sure you're running from the project root or have scripts/ on your path.")
        sys.exit(1)


# ── Per-PDF extraction ────────────────────────────────────────────────────────

def extract_pdf(
    pdf_path: Path,
    extract_fn,
    parse_fn,
    audit_fn,
    current_school_year: str,
    fresh: bool = False,
) -> dict[str, Any]:
    """Extract and audit a single PDF. Uses cached .json sidecar if available.

    Returns a result dict with top-level fields for the primary year (CURRENT_SCHOOL_YEAR
    if present, otherwise the most recent year), plus a 'years' list with per-year summaries.
    """
    sidecar = pdf_path.with_suffix(".json")

    if sidecar.exists() and not fresh:
        logger.info("[cache] %s", pdf_path.name)
        try:
            with open(sidecar, encoding="utf-8") as f:
                cached = json.load(f)
            cached["cached"] = True
            cached["pdf_path"] = str(pdf_path)
            return cached
        except Exception as exc:
            logger.warning("[cache] Failed to read %s: %s — re-extracting", sidecar.name, exc)

    logger.info("[extract] %s", pdf_path.name)

    try:
        raw = extract_fn(pdf_path)
    except Exception as exc:
        result = {
            "pdf_path": str(pdf_path),
            "district_name": "",
            "school_year": "",
            "rows": [],
            "rules": {},
            "extraction_flags": {},
            "audit": {"status": "ERROR", "issues": [str(exc)], "warnings": [], "stats": {}},
            "years": [],
            "error": str(exc),
            "cached": False,
        }
        _save_sidecar(sidecar, result)
        return result

    try:
        year_list = parse_fn(raw)
    except Exception as exc:
        result = {
            "pdf_path": str(pdf_path),
            "district_name": raw.get("district_name", ""),
            "school_year": "",
            "rows": [],
            "rules": {},
            "extraction_flags": {},
            "audit": {"status": "ERROR", "issues": [f"Parse error: {exc}"], "warnings": [], "stats": {}},
            "years": [],
            "error": str(exc),
            "cached": False,
        }
        _save_sidecar(sidecar, result)
        return result

    if not year_list or all(not rows for _, _, rows, _, _ in year_list):
        district_name = year_list[0][0] if year_list else raw.get("district_name", "")
        result = {
            "pdf_path": str(pdf_path),
            "district_name": district_name,
            "school_year": "",
            "rows": [],
            "rules": {},
            "extraction_flags": {},
            "audit": {
                "status": "ERROR",
                "issues": ["Gemini found 0 salary rows — not a salary schedule or couldn't read table"],
                "warnings": [],
                "stats": {},
            },
            "years": [],
            "error": "zero_rows",
            "cached": False,
        }
        _save_sidecar(sidecar, result)
        return result

    # Audit each year; pick primary year (current year or most recent)
    years_data = []
    primary_idx = next(
        (i for i, (_, sy, _, _, _) in enumerate(year_list) if sy == current_school_year),
        len(year_list) - 1,
    )
    for i, (district_name, school_year, rows, rules, extraction_flags) in enumerate(year_list):
        audit = audit_fn(rows, rules, extraction_flags) if rows else {
            "status": "ERROR", "issues": ["0 rows"], "warnings": [], "stats": {},
        }
        years_data.append({
            "school_year": school_year,
            "row_count": len(rows),
            "audit": audit,
            "rules": rules,
            "extraction_flags": extraction_flags,
        })

    primary = year_list[primary_idx]
    p_district, p_year, p_rows, p_rules, p_flags = primary
    p_audit = years_data[primary_idx]["audit"]

    result = {
        "pdf_path": str(pdf_path),
        "district_name": p_district,
        "school_year": p_year,
        "rows": p_rows,
        "rules": p_rules,
        "extraction_flags": p_flags,
        "audit": p_audit,
        "years": years_data,
        "error": None,
        "cached": False,
    }
    _save_sidecar(sidecar, result)
    return result


def _save_sidecar(path: Path, data: dict) -> None:
    try:
        # Don't store full rows in sidecar to keep it light
        slim = {k: v for k, v in data.items() if k != "rows"}
        slim["row_count"] = len(data.get("rows", []))
        with open(path, "w", encoding="utf-8") as f:
            json.dump(slim, f, indent=2)
    except Exception as exc:
        logger.warning("Could not save sidecar %s: %s", path, exc)


# ── Directory scanner ─────────────────────────────────────────────────────────

def read_manifest(district_dir: Path) -> str | None:
    """Extract district name from _manifest.txt."""
    m = district_dir / "_manifest.txt"
    if not m.exists():
        return None
    try:
        with open(m, encoding="utf-8") as f:
            for line in f:
                if line.startswith("District:"):
                    return line.split(":", 1)[1].strip()
    except Exception:
        pass
    return None


def scan_directory(root: Path) -> list[tuple[str, list[Path]]]:
    """Return list of (district_name, [pdf_paths]) for each district folder."""
    results = []

    # Check if root has subdirectories (normal cba_hunter output)
    subdirs = [d for d in sorted(root.iterdir()) if d.is_dir() and not d.name.startswith(".")]
    pdfs_in_root = list(root.glob("*.pdf"))

    if subdirs:
        for subdir in subdirs:
            pdfs = sorted(subdir.glob("*.pdf"))
            if not pdfs:
                continue
            district_name = read_manifest(subdir) or _name_from_slug(subdir.name)
            results.append((district_name, pdfs))
    elif pdfs_in_root:
        # Flat directory — treat all PDFs as one batch
        results.append(("(batch)", pdfs_in_root))

    return results


def _name_from_slug(slug: str) -> str:
    return slug.replace("_", " ").title()


# ── HTML report ───────────────────────────────────────────────────────────────

_H = html.escape  # shorthand


def _pdf_file_url(pdf_path: str, page: int | None = None) -> str:
    """Build a file:// URL for a local PDF, optionally with a page anchor."""
    path = Path(pdf_path).resolve()
    url = path.as_uri()
    if page:
        url += f"#page={page}"
    return url


def _salary_entry_ba(rows: list[dict]) -> int | None:
    if not rows:
        return None
    ba_rows = [r for r in rows if r.get("education_lane", "").upper().startswith("BA")]
    if not ba_rows:
        return None
    entry = min(ba_rows, key=lambda r: r.get("experience_years", 999))
    return entry.get("salary_amount")


def _salary_max(rows: list[dict]) -> int | None:
    if not rows:
        return None
    return max(r.get("salary_amount", 0) for r in rows) or None


def _badge(text: str, color: str) -> str:
    colors = {
        "green": ("background:#d1fae5;color:#065f46;border:1px solid #6ee7b7;",),
        "orange": ("background:#fff7ed;color:#92400e;border:1px solid #fdba74;",),
        "red": ("background:#fee2e2;color:#991b1b;border:1px solid #fca5a5;",),
        "blue": ("background:#eff6ff;color:#1d4ed8;border:1px solid #93c5fd;",),
        "gray": ("background:#f3f4f6;color:#4b5563;border:1px solid #d1d5db;",),
    }
    style = colors.get(color, colors["gray"])[0]
    return f'<span style="{style}display:inline-block;padding:2px 8px;border-radius:12px;font-size:11px;font-weight:600;">{_H(text)}</span>'


def _status_badge(audit: dict, error: str | None) -> str:
    if error or audit.get("status") == "ERROR":
        return _badge("ERROR", "red")
    if audit.get("status") == "OK":
        return _badge("✓ OK", "green")
    return _badge("⚠ NEEDS REVIEW", "orange")


def _confidence_badge(flags: dict) -> str:
    conf = (flags.get("confidence") or "high").lower()
    return _badge(f"confidence: {conf}", "green" if conf == "high" else ("orange" if conf == "medium" else "red"))


def build_report(
    districts: list[tuple[str, list[dict]]],
    scan_root: Path,
    generated_at: str,
) -> str:
    """Build the full HTML report string."""
    total_pdfs = sum(len(results) for _, results in districts)
    ok_count = sum(1 for _, results in districts for r in results if not r.get("error") and r.get("audit", {}).get("status") == "OK")
    review_count = sum(1 for _, results in districts for r in results if not r.get("error") and r.get("audit", {}).get("status") == "NEEDS_REVIEW")
    error_count = sum(1 for _, results in districts for r in results if r.get("error") or r.get("audit", {}).get("status") == "ERROR")

    district_cards = ""
    for district_name, results in districts:
        pdf_items = ""
        for r in results:
            flags = r.get("extraction_flags") or {}
            audit = r.get("audit") or {}
            rows = r.get("rows") or []
            pages = flags.get("salary_table_pages") or []
            pdf_path = r.get("pdf_path", "")
            pdf_name = Path(pdf_path).name if pdf_path else "unknown.pdf"

            # Pay-pages link
            first_page = pages[0] if pages else None
            last_page = pages[-1] if pages else None
            pay_link_html = ""
            if pdf_path and pages:
                page_range = f"pages {first_page}–{last_page}" if len(pages) > 1 else f"page {first_page}"
                file_url = _pdf_file_url(pdf_path, first_page)
                pay_link_html = f'<a href="{_H(file_url)}" target="_blank" style="display:inline-flex;align-items:center;gap:4px;padding:3px 9px;background:#eff6ff;border:1px solid #93c5fd;border-radius:4px;color:#1d4ed8;font-size:11.5px;font-weight:600;text-decoration:none;white-space:nowrap;">📄 Salary table — {_H(page_range)}</a>'
            elif pdf_path:
                file_url = _pdf_file_url(pdf_path)
                pay_link_html = f'<a href="{_H(file_url)}" target="_blank" style="display:inline-flex;align-items:center;gap:4px;padding:3px 9px;background:#f3f4f6;border:1px solid #d1d5db;border-radius:4px;color:#374151;font-size:11.5px;text-decoration:none;">📄 Open PDF</a>'

            # Key salary metrics
            entry_ba = _salary_entry_ba(rows) or r.get("rules", {}).get("_entry_ba_cached")
            sal_max = _salary_max(rows)
            metrics_parts = []
            all_years = r.get("years") or []
            if len(all_years) > 1:
                years_str = ", ".join(y["school_year"] for y in all_years if y.get("school_year"))
                metrics_parts.append(f"<span style='color:#6b7280;font-size:11.5px;' title='Multi-year CBA'>📅 {_H(years_str)}</span>")
            elif r.get("school_year"):
                metrics_parts.append(f"<span style='color:#6b7280;font-size:11.5px;'>{_H(r['school_year'])}</span>")
            if entry_ba:
                metrics_parts.append(f"<span style='font-size:11.5px;'>Entry BA: <strong>${entry_ba:,}</strong></span>")
            if sal_max:
                metrics_parts.append(f"<span style='font-size:11.5px;'>Max: <strong>${sal_max:,}</strong></span>")
            stats = audit.get("stats") or {}
            if stats.get("total_rows"):
                metrics_parts.append(f"<span style='color:#6b7280;font-size:11px;'>{stats['total_rows']} rows · {len(stats.get('lanes', []))} lanes</span>")
            metrics_html = "  ".join(metrics_parts) if metrics_parts else ""

            # Issues
            issues_html = ""
            if audit.get("issues"):
                issue_items = "".join(
                    f'<li style="margin-bottom:4px;">{_H(i)}</li>'
                    for i in audit["issues"]
                )
                issues_html = f'<ul style="margin:8px 0 0 0;padding-left:18px;font-size:12px;color:#92400e;">{issue_items}</ul>'

            # Extraction meta
            meta_parts = []
            emp_class = flags.get("employee_classification", "")
            if emp_class and emp_class != "Certified/Licensed Classroom Teacher":
                meta_parts.append(f'<span style="color:#b45309;font-size:11px;">⚠ {_H(emp_class)}</span>')
            if flags.get("multiple_tables_detected"):
                meta_parts.append('<span style="color:#b45309;font-size:11px;">⚠ Multiple tables detected</span>')
            if flags.get("concerns"):
                meta_parts.append(f'<span style="color:#6b7280;font-size:11px;font-style:italic;">{_H(flags["concerns"])}</span>')
            doc_status = flags.get("document_status", "")
            if doc_status and doc_status not in ("Adopted", "Approved", "Ratified", "Unknown", ""):
                meta_parts.append(f'<span style="color:#b45309;font-size:11px;">Status: {_H(doc_status)}</span>')
            if r.get("cached"):
                meta_parts.append('<span style="color:#9ca3af;font-size:10.5px;">cached</span>')
            meta_html = "  ·  ".join(meta_parts) if meta_parts else ""

            cached_indicator = ""
            if rows:
                cached_indicator = ""
            else:
                cached_indicator = f'<span style="color:#6b7280;font-size:11px;font-style:italic;">{_H(r.get("error", "no rows"))}</span>'

            pdf_items += f"""
            <div style="border:1px solid #e5e7eb;border-radius:6px;padding:12px 14px;margin-bottom:8px;background:#fafafa;">
              <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:flex-start;justify-content:space-between;">
                <div style="flex:1;min-width:0;">
                  <div style="font-weight:600;font-size:13px;color:#1f2937;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;" title="{_H(pdf_name)}">{_H(pdf_name)}</div>
                  {f'<div style="margin-top:4px;">{metrics_html}</div>' if metrics_html else ''}
                  {f'<div style="margin-top:4px;">{meta_html}</div>' if meta_html else ''}
                  {f'<div style="margin-top:4px;">{cached_indicator}</div>' if cached_indicator else ''}
                  {issues_html}
                </div>
                <div style="display:flex;flex-direction:column;align-items:flex-end;gap:6px;flex-shrink:0;">
                  {_status_badge(audit, r.get("error"))}
                  {_confidence_badge(flags) if not r.get("error") and rows else ''}
                  {pay_link_html}
                </div>
              </div>
            </div>"""

        district_ok = sum(1 for r in results if not r.get("error") and r.get("audit", {}).get("status") == "OK")
        district_review = sum(1 for r in results if not r.get("error") and r.get("audit", {}).get("status") == "NEEDS_REVIEW")
        district_err = sum(1 for r in results if r.get("error") or r.get("audit", {}).get("status") == "ERROR")
        dist_summary_color = "#d1fae5" if district_review == 0 and district_err == 0 else ("#fff7ed" if district_err == 0 else "#fee2e2")
        dist_border_color = "#6ee7b7" if district_review == 0 and district_err == 0 else ("#fdba74" if district_err == 0 else "#fca5a5")

        summary_chips = []
        if district_ok:
            summary_chips.append(f'<span style="color:#065f46;font-size:12px;">✓ {district_ok} OK</span>')
        if district_review:
            summary_chips.append(f'<span style="color:#92400e;font-size:12px;">⚠ {district_review} review</span>')
        if district_err:
            summary_chips.append(f'<span style="color:#991b1b;font-size:12px;">✗ {district_err} error</span>')

        district_cards += f"""
        <div style="background:#fff;border:1.5px solid {dist_border_color};border-radius:10px;padding:20px;margin-bottom:18px;">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:14px;">
            <div style="font-size:17px;font-weight:700;color:#1e3a5f;">{_H(district_name)}</div>
            <div style="display:flex;gap:10px;align-items:center;background:{dist_summary_color};padding:4px 12px;border-radius:20px;border:1px solid {dist_border_color};">
              {'  ·  '.join(summary_chips)}
            </div>
          </div>
          {pdf_items}
        </div>"""

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>CBA Batch Audit Report — {_H(str(scan_root.name))}</title>
  <style>
    *, *::before, *::after {{ box-sizing: border-box; }}
    body {{
      font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif;
      line-height: 1.5;
      color: #1f2937;
      background: #f9fafb;
      margin: 0;
      padding: 24px;
    }}
    .page-header {{
      background: #1e3a5f;
      color: #fff;
      border-radius: 10px;
      padding: 24px 28px;
      margin-bottom: 24px;
    }}
    .page-title {{ font-size: 22px; font-weight: 700; margin: 0 0 4px 0; }}
    .page-sub {{ font-size: 13px; color: rgba(255,255,255,0.7); margin: 0; }}
    .summary-bar {{
      display: flex;
      gap: 14px;
      flex-wrap: wrap;
      background: #fff;
      border: 1px solid #e5e7eb;
      border-radius: 8px;
      padding: 16px 20px;
      margin-bottom: 24px;
    }}
    .summary-stat {{
      text-align: center;
      min-width: 80px;
    }}
    .summary-stat .num {{ font-size: 28px; font-weight: 700; }}
    .summary-stat .lbl {{ font-size: 11px; color: #6b7280; text-transform: uppercase; letter-spacing: .5px; }}
    a {{ color: #1d4ed8; }}
    a:hover {{ text-decoration: underline; }}
  </style>
</head>
<body>
  <div class="page-header">
    <div class="page-title">CBA Batch Audit Report</div>
    <div class="page-sub">Scanned: {_H(str(scan_root.resolve()))} &nbsp;·&nbsp; Generated: {_H(generated_at)} &nbsp;·&nbsp; {total_pdfs} PDF(s) across {len(districts)} district(s)</div>
  </div>

  <div class="summary-bar">
    <div class="summary-stat">
      <div class="num">{total_pdfs}</div>
      <div class="lbl">Total PDFs</div>
    </div>
    <div class="summary-stat">
      <div class="num" style="color:#065f46;">{ok_count}</div>
      <div class="lbl">Passed Audit</div>
    </div>
    <div class="summary-stat">
      <div class="num" style="color:#92400e;">{review_count}</div>
      <div class="lbl">Needs Review</div>
    </div>
    <div class="summary-stat">
      <div class="num" style="color:#991b1b;">{error_count}</div>
      <div class="lbl">Errors / No Data</div>
    </div>
    <div class="summary-stat">
      <div class="num" style="color:#1d4ed8;">{len(districts)}</div>
      <div class="lbl">Districts</div>
    </div>
  </div>

  {district_cards}

  <div style="margin-top:32px;padding-top:16px;border-top:1px solid #e5e7eb;font-size:12px;color:#9ca3af;text-align:center;">
    OneBoard CBA Batch Audit &nbsp;·&nbsp; Generated {_H(generated_at)}<br>
    PDF links use file:// URLs — click to open in your PDF viewer at the salary table pages.
    Re-run with --fresh to re-extract all PDFs from scratch.
  </div>
</body>
</html>"""


# ── Main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="OneBoard CBA Batch Audit — extract & audit downloaded CBAs, generate HTML report",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python scripts/cba_batch_audit.py                          # scan data/cbas/
  python scripts/cba_batch_audit.py ~/Desktop/CBAs           # custom folder
  python scripts/cba_batch_audit.py ~/Desktop/CBAs --fresh   # ignore cached results
  python scripts/cba_batch_audit.py ~/Desktop/CBAs --limit 3 # process 3 PDFs only (test)
""",
    )
    parser.add_argument(
        "directory",
        nargs="?",
        default=str(DATA_DIR),
        help=f"Directory to scan (default: {DATA_DIR})",
    )
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="Re-extract all PDFs even if a .json sidecar already exists",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Process at most N PDFs total (useful for testing API costs before full run)",
    )
    parser.add_argument(
        "--output",
        metavar="FILE",
        help="Path for the HTML report (default: {directory}/cba_audit_report.html)",
    )
    args = parser.parse_args()

    scan_root = Path(args.directory).expanduser().resolve()
    if not scan_root.exists():
        print(f"ERROR: Directory not found: {scan_root}")
        sys.exit(1)

    output_path = Path(args.output).expanduser().resolve() if args.output else scan_root / DEFAULT_OUTPUT_NAME

    extract_fn, parse_fn, audit_fn, current_school_year = _load_wizard()

    if not os.getenv("GOOGLE_API_KEY"):
        # Check if all PDFs have cached JSON — if so, we don't need the key
        all_pdfs = list(scan_root.rglob("*.pdf"))
        cached_count = sum(1 for p in all_pdfs if p.with_suffix(".json").exists())
        if cached_count < len(all_pdfs) and not args.fresh:
            print("WARNING: GOOGLE_API_KEY not set — uncached PDFs will fail extraction.")
            print("Set GOOGLE_API_KEY or run with --fresh after setting it.")
            if cached_count == 0:
                print("ERROR: No cached results and no API key — nothing to process.")
                sys.exit(1)

    districts_raw = scan_directory(scan_root)
    if not districts_raw:
        print(f"No PDF files found under {scan_root}")
        sys.exit(1)

    total_pdfs = sum(len(pdfs) for _, pdfs in districts_raw)
    print(f"\nOneBoard CBA Batch Audit")
    print(f"  Directory:  {scan_root}")
    print(f"  Districts:  {len(districts_raw)}")
    print(f"  PDFs found: {total_pdfs}")
    if args.limit:
        print(f"  Limit:      {args.limit} PDFs")
    if args.fresh:
        print(f"  Mode:       FRESH (ignoring cached JSON)")
    print()

    processed = 0
    districts_results: list[tuple[str, list[dict]]] = []

    for district_name, pdfs in districts_raw:
        if args.limit and processed >= args.limit:
            break

        pdf_results = []
        for pdf_path in pdfs:
            if args.limit and processed >= args.limit:
                break

            # Skip manifest and hidden files
            if pdf_path.name.startswith("_") or pdf_path.name.startswith("."):
                continue

            result = extract_pdf(pdf_path, extract_fn, parse_fn, audit_fn, current_school_year, fresh=args.fresh)
            pdf_results.append(result)
            processed += 1

            status = result["audit"].get("status", "ERROR")
            cached_tag = " (cached)" if result.get("cached") else ""
            pages = result.get("extraction_flags", {}).get("salary_table_pages") or []
            page_tag = f" [pp. {pages[0]}–{pages[-1]}]" if len(pages) > 1 else (f" [p. {pages[0]}]" if pages else "")
            icon = "✓" if status == "OK" else ("⚠" if status == "NEEDS_REVIEW" else "✗")
            print(f"  {icon} {pdf_path.name}{page_tag}{cached_tag}")
            if result["audit"].get("issues"):
                for issue in result["audit"]["issues"][:3]:
                    print(f"      → {issue}")
            if len(result["audit"].get("issues", [])) > 3:
                print(f"      → … and {len(result['audit']['issues']) - 3} more issues")

            # Polite delay between API calls
            if not result.get("cached"):
                time.sleep(1)

        if pdf_results:
            districts_results.append((district_name, pdf_results))

    if not districts_results:
        print("No results to report.")
        sys.exit(0)

    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M")
    report_html = build_report(districts_results, scan_root, generated_at)

    output_path.write_text(report_html, encoding="utf-8")
    print(f"\nReport saved → {output_path}")
    print(f"Open in browser: file://{output_path}")

    ok = sum(1 for _, results in districts_results for r in results if r.get("audit", {}).get("status") == "OK")
    review = sum(1 for _, results in districts_results for r in results if r.get("audit", {}).get("status") == "NEEDS_REVIEW")
    errors = sum(1 for _, results in districts_results for r in results if r.get("error") or r.get("audit", {}).get("status") == "ERROR")
    print(f"\nSummary: {ok} OK · {review} needs review · {errors} errors/no-data")
    print()


if __name__ == "__main__":
    main()
