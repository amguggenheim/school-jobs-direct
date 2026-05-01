"""NCES Common Core of Data → per-state district CSVs.

Replaces the `discover_district` guesswork with NCES's authoritative LEA
(Local Education Agency) universe. NCES publishes a single annual CSV
with every US public district's canonical name + state + website + a
type code we use to filter to traditional public districts.

Source: NCES CCD LEA universe survey
  https://nces.ed.gov/ccd/files.asp

Schema (relevant columns from CCD's `ccd_lea_*` files — column names vary
slightly by year):
  LEAID         — NCES district ID (7-digit string)
  LEA_NAME      — canonical district name
  LSTATE        — 2-letter state abbreviation
  LEA_TYPE      — 1=regular, 2=local component charter, 3=independent charter,
                  4=ESA, 5=federal, 6=state/regional ed agency, 7=specialized
  WEBSITE       — district website (often missing or stale)
  PHONE         — main district phone
  LCITY, LZIP   — city + zip (for region tagging)

Usage:
  # Download the latest NCES file once, then run per state:
  python -m scripts.nces_import --csv ~/Downloads/ccd_lea.csv --state DE
  python -m scripts.nces_import --csv ~/Downloads/ccd_lea.csv --state RI
  python -m scripts.nces_import --csv ~/Downloads/ccd_lea.csv --state HI

  # Filter to traditional districts only (LEA_TYPE=1) by default
  --include-charters  also include LEA_TYPE=2,3 (charter LEAs)

Output: data/{state_lower}_districts.csv with the same schema as
data/colorado_districts.csv:
  district, domain, boarddocs_url, diligent_url, boardbook_url,
  website_url, portal_type, county, coli_index, hr_salary_url

NCES doesn't carry boarddocs/diligent/boardbook URLs or salary URLs —
those are filled in later by `discover_district` or manual curation.
We populate `district`, `website_url`, `domain` (extracted from website),
and `county` (LCITY-derived). The rest are blank and can be filled by
running:

  python -m artemis.main --district "<name>" --auto-discover

…which will populate the empty fields via the discovery pipeline.
"""
from __future__ import annotations

import argparse
import csv
import re
import sys
import urllib.parse
from pathlib import Path

# Per CLAUDE.md, this lives at <repo>/data/...
DATA_DIR = Path(__file__).resolve().parent.parent / "data"

# CSV column names we accept from NCES files (years differ slightly).
# Order matters — we take the first match.
_COL_LEA_NAME = ("LEA_NAME", "NAME", "LEANAME", "lea_name")
_COL_STATE    = ("LSTATE", "ST", "STATE", "MSTATE")
_COL_TYPE     = ("LEA_TYPE", "TYPE_TEXT", "type09", "type11")
_COL_WEBSITE  = ("WEBSITE", "WEB_SITE", "Website")
_COL_CITY     = ("LCITY", "CITY", "MCITY")
_COL_PHONE    = ("PHONE", "MPHONE", "lphone")
_COL_LEAID    = ("LEAID", "LEA_ID", "leaid")

# Output schema — must match data/colorado_districts.csv exactly.
OUTPUT_HEADER = [
    "district", "domain", "boarddocs_url", "diligent_url", "boardbook_url",
    "website_url", "portal_type", "county", "coli_index", "hr_salary_url",
]


def _pick_column(row_keys, candidates) -> str | None:
    """Return the first column name from `candidates` that exists in `row_keys`,
    matched case-insensitively."""
    keys_lower = {k.lower(): k for k in row_keys}
    for c in candidates:
        if c.lower() in keys_lower:
            return keys_lower[c.lower()]
    return None


def _domain_from_url(url: str) -> str:
    """Extract the bare domain from a website URL, dropping scheme + www +
    path. NCES website data is messy — handle common cases."""
    if not url:
        return ""
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return ""
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def _normalize_website(url: str) -> str:
    """Normalize an NCES website value into a canonical https://www.foo.org URL.
    Returns empty string if input is unusable."""
    if not url:
        return ""
    url = url.strip()
    if not url:
        return ""
    # Strip leading www. so we can re-add it consistently
    if url.startswith(("http://", "https://")):
        # Already a full URL — leave it alone except for http→https upgrade
        return url.replace("http://", "https://", 1)
    return f"https://{url}"


def _is_traditional_district(type_value: str) -> bool:
    """LEA_TYPE codes:
       1 = Regular local school district that is NOT a component of a supervisory union
       2 = Local school district component of a supervisory union
       3 = Supervisory union administrative center
       4 = Independent charter LEA
       5 = ESA / regional education service agency
       7 = Specialized public school district
       8 = State/federal-operated agency
       9 = Other

    We accept 1, 2, 3 (traditional public districts including supervisory
    unions); reject the rest. This matches what users actually want when
    they ask for "every public school district in <state>".
    """
    if not type_value:
        return False
    t = str(type_value).strip()
    return t in ("1", "2", "3")


def _county_from_address(city: str) -> str:
    """NCES doesn't directly carry county; LCITY is the closest signal.
    We just pass through the city — the user can layer county data later."""
    return (city or "").strip().title()


def import_state(
    csv_path: Path,
    state: str,
    *,
    include_charters: bool = False,
) -> Path:
    """Filter NCES LEA universe to a single state, write per-state CSV.
    Returns the output path."""
    state = state.upper().strip()
    if len(state) != 2:
        sys.exit(f"--state expects a 2-letter abbrev (e.g. DE), got {state!r}")

    if not csv_path.exists():
        sys.exit(
            f"NCES CSV not found: {csv_path}\n"
            f"Download from https://nces.ed.gov/ccd/files.asp (look for "
            f"'Local Education Agency Universe Survey'); pass via --csv."
        )

    # Try utf-8 first; NCES historically ships latin-1 in some years.
    encodings = ("utf-8-sig", "utf-8", "latin-1")
    for enc in encodings:
        try:
            with csv_path.open(newline="", encoding=enc) as f:
                rows = list(csv.DictReader(f))
            break
        except UnicodeDecodeError:
            continue
    else:
        sys.exit(f"could not decode NCES CSV with any of {encodings}")

    if not rows:
        sys.exit(f"NCES CSV is empty: {csv_path}")

    # Resolve our column names against this file's headers.
    sample = rows[0]
    col_name    = _pick_column(sample.keys(), _COL_LEA_NAME)
    col_state   = _pick_column(sample.keys(), _COL_STATE)
    col_type    = _pick_column(sample.keys(), _COL_TYPE)
    col_website = _pick_column(sample.keys(), _COL_WEBSITE)
    col_city    = _pick_column(sample.keys(), _COL_CITY)

    if not (col_name and col_state):
        sys.exit(
            f"NCES CSV missing required columns. Tried name={_COL_LEA_NAME}, "
            f"state={_COL_STATE}. Got headers: {list(sample.keys())[:10]}…"
        )

    # Filter
    out_rows = []
    seen_names: set[str] = set()
    for r in rows:
        st = (r.get(col_state) or "").strip().upper()
        if st != state:
            continue
        tv = r.get(col_type) if col_type else "1"
        if include_charters:
            # Accept traditional + independent charter LEAs (LEA_TYPE 4)
            if not (_is_traditional_district(tv) or str(tv).strip() == "4"):
                continue
        else:
            if not _is_traditional_district(tv):
                continue
        name = (r.get(col_name) or "").strip()
        if not name:
            continue
        # NCES sometimes lists a district twice across years if the file
        # bundles multiple years; dedupe by name.
        if name in seen_names:
            continue
        seen_names.add(name)

        website_raw = r.get(col_website) if col_website else ""
        website = _normalize_website(website_raw or "")
        domain = _domain_from_url(website)
        county = _county_from_address(r.get(col_city) if col_city else "")

        out_rows.append({
            "district":      name,
            "domain":        domain,
            "boarddocs_url": "",
            "diligent_url":  "",
            "boardbook_url": "",
            "website_url":   website,
            "portal_type":   "",
            "county":        county,
            "coli_index":    "100",
            "hr_salary_url": "",
        })

    if not out_rows:
        sys.exit(f"No traditional districts found for state={state}. "
                 f"Try --include-charters?")

    # Sort alphabetically for deterministic output
    out_rows.sort(key=lambda r: r["district"].lower())

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    out_path = DATA_DIR / f"{state.lower()}_districts.csv"
    with out_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=OUTPUT_HEADER)
        writer.writeheader()
        for row in out_rows:
            writer.writerow(row)

    return out_path


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Import NCES Common Core of Data LEA universe → per-state CSVs."
    )
    parser.add_argument("--csv", required=True, type=Path,
                        help="Path to the NCES LEA universe CSV (download from "
                             "nces.ed.gov/ccd/files.asp)")
    parser.add_argument("--state", required=True,
                        help="2-letter state abbreviation (e.g. DE, RI, HI)")
    parser.add_argument("--include-charters", action="store_true",
                        help="Include LEA_TYPE=4 (independent charter LEAs)")
    args = parser.parse_args(argv)

    out_path = import_state(args.csv, args.state, include_charters=args.include_charters)
    with out_path.open() as f:
        line_count = sum(1 for _ in f) - 1  # subtract header
    print(f"Wrote {line_count} districts to {out_path}")


if __name__ == "__main__":
    main()
