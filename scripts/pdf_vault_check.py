"""Daily integrity check: PDF references vs. actual storage.

Salary schedules and CBAs both reference PDF blobs. New PDFs live in
Cloudflare R2 (bucket `oneboard`, prefixes `salary/` and `cba/`); legacy
PDFs are still served from PostgreSQL BYTEA tables (`salary_pdfs`,
`cba_pdfs`) as a fallback. A row whose PDF is missing in BOTH places is
"vault drift" — invisible until an admin clicks the link and gets a 500.

Reference columns:
  * salary_history.pdf_key       -> salary PDFs (per-import history)
  * salary_rules.cba_pdf_key     -> CBA PDFs (current per-district CBA)

For each non-empty pdf_key we check R2 first (HEAD via head_object), then
the legacy BYTEA fallback (LENGTH(pdf_data) > 0). Any reference that
resolves in neither location is reported.

Slack alert fires when any drift is found (suppressed on STAGING via the
shared `utils.slack.notify` helper).

Standalone run:
    python -m scripts.pdf_vault_check
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Iterable

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from storage.postgres_db import PostgresDB  # noqa: E402
from utils.slack import notify as slack_notify  # noqa: E402

logger = logging.getLogger(__name__)

_BUCKET = "oneboard"

# Single SQL pulls every row that *claims* to have a PDF, tagged by type.
# UNION ALL keeps duplicates (a salary_history row can share a key with
# another import — we still want to verify each reference).
_REFERENCED_PDFS_SQL = """
SELECT 'salary' AS kind,
       district_name,
       school_year,
       pdf_key
  FROM salary_history
 WHERE pdf_key IS NOT NULL AND pdf_key <> ''
UNION ALL
SELECT 'cba'    AS kind,
       district_name,
       school_year,
       cba_pdf_key AS pdf_key
  FROM salary_rules
 WHERE cba_pdf_key IS NOT NULL AND cba_pdf_key <> ''
"""


def _r2_client():
    """Return a boto3 R2 client, or None if boto3/credentials are missing."""
    try:
        import boto3
    except ImportError:
        logger.warning("boto3 unavailable — cannot check R2; treating all R2 keys as missing")
        return None
    try:
        return boto3.client(
            "s3",
            endpoint_url=os.environ.get("R2_ENDPOINT_URL", ""),
            aws_access_key_id=os.environ.get("R2_ACCESS_KEY_ID", ""),
            aws_secret_access_key=os.environ.get("R2_SECRET_ACCESS_KEY", ""),
            region_name="auto",
        )
    except Exception as exc:
        logger.warning("Failed to build R2 client: %s", exc)
        return None


def _r2_exists(client, prefix: str, pdf_key: str) -> bool:
    """HEAD the object in R2. False on 404, any other error, or missing client."""
    if client is None:
        return False
    key = f"{prefix}/{pdf_key}"
    try:
        client.head_object(Bucket=_BUCKET, Key=key)
        return True
    except Exception:
        return False


def _bytea_exists(db: PostgresDB, kind: str, pdf_key: str) -> bool:
    """Check legacy BYTEA fallback. True only if row exists with non-empty body."""
    table = "salary_pdfs" if kind == "salary" else "cba_pdfs"
    with db._cursor() as cur:
        cur.execute(
            f"SELECT 1 FROM {table} WHERE pdf_key = %s AND LENGTH(pdf_data) > 0",
            (pdf_key,),
        )
        return cur.fetchone() is not None


def _enumerate_references(db: PostgresDB) -> Iterable[tuple[str, str, str, str]]:
    with db._cursor() as cur:
        cur.execute(_REFERENCED_PDFS_SQL)
        for row in cur.fetchall():
            yield (row[0], row[1] or "", row[2] or "", row[3])


def check_pdf_vault(db: PostgresDB) -> dict:
    """Audit every PDF reference and return a summary.

    Summary shape:
      {
        "total": int,
        "missing": int,
        "orphans": [
            {"kind": "salary"|"cba", "district": ..., "school_year": ...,
             "pdf_key": ..., "expected_location": "r2://oneboard/<prefix>/<key>"},
            ...
        ],
        "alerted": bool,
      }
    """
    client = _r2_client()
    orphans: list[dict] = []
    total = 0

    for kind, district, school_year, pdf_key in _enumerate_references(db):
        total += 1
        prefix = "salary" if kind == "salary" else "cba"
        if _r2_exists(client, prefix, pdf_key):
            continue
        if _bytea_exists(db, kind, pdf_key):
            continue
        orphans.append({
            "kind": kind,
            "district": district,
            "school_year": school_year,
            "pdf_key": pdf_key,
            "expected_location": f"r2://{_BUCKET}/{prefix}/{pdf_key}",
        })

    summary = {"total": total, "missing": len(orphans), "orphans": orphans, "alerted": False}

    if orphans:
        # Log the full list (for Render logs) before truncating for Slack.
        for o in orphans:
            logger.warning(
                "PDF vault orphan: kind=%s district=%r year=%r key=%s expected=%s",
                o["kind"], o["district"], o["school_year"], o["pdf_key"], o["expected_location"],
            )
        preview = "\n".join(
            f"- [{o['kind']}] {o['district']} {o['school_year']} -> {o['expected_location']}"
            for o in orphans[:10]
        )
        more = "" if len(orphans) <= 10 else f"\n…and {len(orphans) - 10} more (full list in logs)."
        # Group orphans by district for the recovery hint
        by_district: dict[str, int] = {}
        for o in orphans:
            by_district[o["district"]] = by_district.get(o["district"], 0) + 1
        top_districts = sorted(by_district.items(), key=lambda kv: -kv[1])[:5]
        recovery_hint = (
            "\n*Recovery:*\n"
            "1. Check `~/Desktop/OneBoard_Vault/{district}/` for the missing PDFs and re-upload via the salary wizard.\n"
            "2. Or re-fetch with Artemis: `python3 -m artemis.main --district \"<name>\"`.\n"
            "Top affected districts: "
            + ", ".join(f"{d} (×{n})" for d, n in top_districts)
        )
        slack_notify(
            f":warning: PDF vault drift: {len(orphans)} orphan reference(s) "
            f"out of {total} checked.\n{preview}{more}{recovery_hint}"
        )
        summary["alerted"] = True
    else:
        logger.info("pdf_vault_check OK — %d PDF references, 0 orphans", total)

    return summary


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        print("ERROR: DATABASE_URL not set", file=sys.stderr)
        return 1
    db = PostgresDB(db_url)
    summary = check_pdf_vault(db)
    print(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
