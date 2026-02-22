#!/usr/bin/env python3
"""
Upload Colorado district CBA / salary schedule PDFs to the server
and link each one to the appropriate salary schedule record(s) in the DB.

One CBA often covers multiple years — the same PDF is uploaded once (deduped by MD5)
then linked to each year it covers.

Files are looked up from ~/Desktop/CO_District_CBAs/ by default.
Documents may be named with "CBA", "Master Agreement", "Negotiated Agreement",
"Employee Agreement", or "Salary Schedule / Salary Guide" in the filename.

Usage (run locally — PDFs never leave your machine, only the MD5 key goes to the server):
    ADMIN_API_KEY=xxx python scripts/link_co_cbas.py
    ADMIN_API_KEY=xxx ADMIN_URL=https://school-jobs-direct.onrender.com python scripts/link_co_cbas.py
    ADMIN_API_KEY=xxx python scripts/link_co_cbas.py --dry-run
"""
import os, sys, json, hashlib, urllib.request, urllib.parse
from pathlib import Path

BASE_URL  = os.environ.get("ADMIN_URL", "https://school-jobs-direct.onrender.com")
API_KEY   = os.environ.get("ADMIN_API_KEY", "")
DRY_RUN   = "--dry-run" in sys.argv
CBA_DIR   = Path(os.path.expanduser("~/Desktop/CO_District_CBAs"))

if not API_KEY:
    print("ERROR: set ADMIN_API_KEY env var")
    sys.exit(1)

# ---------------------------------------------------------------------------
# Mapping: (district_name, school_year, relative_path_in_CBA_DIR)
#
# Notes:
#  • Multi-year CBAs appear multiple times (once per covered year).
#  • The same PDF is uploaded only once; subsequent entries reuse the cached pdf_key.
#  • Salary schedule PDFs take precedence over full CBAs for a given year when both exist.
# ---------------------------------------------------------------------------
LINKS = [
    # ── Denver Public Schools ─────────────────────────────────────────────────
    # Admin CBA only in folder — teacher CBA not present; leave source_url blank for now.

    # ── Jefferson County — 4-year CBA 2024-2028 ──────────────────────────────
    ("Jefferson County Public Schools", "2024-2025", "02_Jefferson_County/CBA_2024-2028_JCEA.pdf"),
    ("Jefferson County Public Schools", "2025-2026", "02_Jefferson_County/CBA_2024-2028_JCEA.pdf"),

    # ── Cherry Creek ─────────────────────────────────────────────────────────
    ("Cherry Creek School District", "2022-2023", "03_Cherry_Creek/Negotiated_Agreements/Agreement_2022-2023.pdf"),
    ("Cherry Creek School District", "2023-2024", "03_Cherry_Creek/Negotiated_Agreements/Agreement_2023-2024.pdf"),
    ("Cherry Creek School District", "2024-2025", "03_Cherry_Creek/Negotiated_Agreements/Agreement_2024-2025.pdf"),
    ("Cherry Creek School District", "2025-2026", "03_Cherry_Creek/Salary_Schedules/Salary_2025-2026.pdf"),

    # ── Aurora APS — 6-year agreement 2022-2028 ───────────────────────────────
    ("Aurora Public Schools", "2022-2023", "04_Aurora_APS/Master_Agreement_2022-2028_AEA.pdf"),
    ("Aurora Public Schools", "2023-2024", "04_Aurora_APS/Master_Agreement_2022-2028_AEA.pdf"),
    ("Aurora Public Schools", "2024-2025", "04_Aurora_APS/Master_Agreement_2022-2028_AEA.pdf"),
    ("Aurora Public Schools", "2025-2026", "04_Aurora_APS/Master_Agreement_2022-2028_AEA.pdf"),

    # ── Douglas County ────────────────────────────────────────────────────────
    ("Douglas County School District", "2023-2024", "05_Douglas_County/DCPEA_Salary_Schedule_2023-2024.pdf"),
    ("Douglas County School District", "2024-2025", "05_Douglas_County/Salary_Guide_2024-2025.pdf"),

    # ── Adams 12 — Master Agreement (year in doc, not filename) ──────────────
    ("Adams 12 Five Star Schools", "2024-2025", "06_Adams_12/Master_Agreement_DTEA.pdf"),
    ("Adams 12 Five Star Schools", "2025-2026", "06_Adams_12/Master_Agreement_DTEA.pdf"),

    # ── Boulder Valley — 2021-2024 CBA ────────────────────────────────────────
    ("Boulder Valley School District", "2021-2022", "07_Boulder_Valley/CBA_2021-2024_BVEA.pdf"),
    ("Boulder Valley School District", "2022-2023", "07_Boulder_Valley/CBA_2021-2024_BVEA.pdf"),
    ("Boulder Valley School District", "2023-2024", "07_Boulder_Valley/CBA_2021-2024_BVEA.pdf"),

    # ── St. Vrain Valley ──────────────────────────────────────────────────────
    ("St Vrain Valley Schools", "2022-2023", "08_St_Vrain_Valley/Salary_2022-2023.pdf"),
    ("St Vrain Valley Schools", "2023-2024", "08_St_Vrain_Valley/Salary_2023-2024.pdf"),
    ("St Vrain Valley Schools", "2024-2025", "08_St_Vrain_Valley/Salary_2024-2025.pdf"),

    # ── Westminster ───────────────────────────────────────────────────────────
    ("Westminster Public Schools", "2018-2019", "09_Westminster_Adams50/Negotiated_Agreement_2018-2019_WEA.pdf"),

    # ── Littleton (not in DB yet) ─────────────────────────────────────────────
    # Keeping for future reference; will skip gracefully.
    ("Littleton Public Schools", "2025-2026", "10_Littleton/Salary_2025-2026_Licensed.pdf"),

    # ── Poudre ────────────────────────────────────────────────────────────────
    ("Poudre School District", "2025-2026", "11_Poudre_Fort_Collins/Salary_Schedule_2025-2026.pdf"),
    # Full employee agreement (year unspecified in filename; use for CBA reference)
    ("Poudre School District", "2024-2025", "11_Poudre_Fort_Collins/Employee_Agreement_PEA.pdf"),
]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _store_pdf(local_path: Path) -> str:
    """Upload a PDF to the server and return its pdf_key. Caches by MD5."""
    pdf_bytes = local_path.read_bytes()
    pdf_key = hashlib.md5(pdf_bytes).hexdigest()

    if DRY_RUN:
        print(f"    [dry-run] would upload {local_path.name} → key {pdf_key[:8]}…")
        return pdf_key

    url = f"{BASE_URL}/api/admin/salary-wizard/store-pdf"
    boundary = "----CBABoundary" + pdf_key[:8]
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{local_path.name}"\r\n'
        f"Content-Type: application/pdf\r\n\r\n"
    ).encode() + pdf_bytes + f"\r\n--{boundary}--\r\n".encode()

    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "X-Admin-Key": API_KEY,
    })
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            result = json.loads(resp.read())
            return result["pdf_key"]
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"store-pdf HTTP {e.code}: {e.read().decode()}") from e


def _patch_source_url(district: str, year: str, pdf_key: str) -> None:
    source_url = f"/api/admin/salary-wizard/pdf/{pdf_key}"

    if DRY_RUN:
        print(f"    [dry-run] would patch source_url for {district} {year} → …{pdf_key[:8]}")
        return

    url = f"{BASE_URL}/api/admin/salary-wizard/district/{urllib.parse.quote(district)}/source-url"
    payload = json.dumps({"school_year": year, "source_url": source_url}).encode()
    req = urllib.request.Request(url, data=payload, method="PATCH", headers={
        "Content-Type": "application/json",
        "X-Admin-Key": API_KEY,
    })
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            json.loads(resp.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"patch-source-url HTTP {e.code}: {e.read().decode()}") from e


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    if not CBA_DIR.exists():
        print(f"ERROR: CBA folder not found at {CBA_DIR}")
        print("Set CBA_DIR at the top of this script to the correct path.")
        sys.exit(1)

    if DRY_RUN:
        print("── DRY RUN — no changes will be made ──\n")

    # Cache uploaded PDFs by local path so we upload each file only once
    upload_cache: dict[Path, str] = {}
    errors = []

    for district, year, rel_path in LINKS:
        local = CBA_DIR / rel_path
        if not local.exists():
            print(f"  ⚠  SKIP  {district} {year} — file not found: {rel_path}")
            continue

        print(f"  →  {district} ({year})")
        print(f"     {local.name}")

        try:
            if local not in upload_cache:
                print("     Uploading PDF…", end=" ", flush=True)
                key = _store_pdf(local)
                upload_cache[local] = key
                print(f"key {key[:8]}…")
            else:
                key = upload_cache[local]
                print(f"     Reusing cached key {key[:8]}…")

            _patch_source_url(district, year, key)
            print(f"     ✓  linked")
        except Exception as exc:
            print(f"     ✗  ERROR: {exc}")
            errors.append((district, year, str(exc)))

    print(f"\n{'─'*60}")
    print(f"Done. {len(LINKS) - len(errors)} linked, {len(errors)} errors.")
    if errors:
        for d, y, e in errors:
            print(f"  ✗ {d} {y}: {e}")


if __name__ == "__main__":
    main()
