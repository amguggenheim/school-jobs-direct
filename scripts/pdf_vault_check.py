"""Daily integrity check: PDF references vs. actual storage, with auto-recovery.

Salary schedules and CBAs both reference PDF blobs. New PDFs live in
Cloudflare R2 (bucket `oneboard`, prefixes `salary/` and `cba/`); legacy
PDFs are still served from PostgreSQL BYTEA tables (`salary_pdfs`,
`cba_pdfs`) as a fallback. A row whose PDF is missing in BOTH places is
"vault drift" — invisible until an admin clicks the link and gets a 500.

Reference columns:
  * salary_history.pdf_key       -> salary PDFs (per-import history)
  * salary_rules.cba_pdf_key     -> CBA PDFs (current per-district CBA)

Flow:
  1. HEAD/BYTEA check every reference.
  2. For each district with orphans, try Artemis re-fetch (subprocess).
  3. Re-check orphans. Recovered ones go to `pdf_recovery_log` for admin UI.
  4. Slack: ✅ Auto-recovered list + ⚠️ Truly unrecoverable list.

Slack alert is suppressed on STAGING via the shared `utils.slack.notify`.

Standalone run:
    python -m scripts.pdf_vault_check
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from typing import Iterable

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from storage.postgres_db import PostgresDB  # noqa: E402
from utils.slack import notify as slack_notify  # noqa: E402

logger = logging.getLogger(__name__)

_BUCKET = "oneboard"
_ARTEMIS_TIMEOUT_SECS = 180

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


def _orphan_present_now(db: PostgresDB, client, orphan: dict) -> bool:
    """Re-check single orphan after Artemis run."""
    prefix = "salary" if orphan["kind"] == "salary" else "cba"
    if _r2_exists(client, prefix, orphan["pdf_key"]):
        return True
    if _bytea_exists(db, orphan["kind"], orphan["pdf_key"]):
        return True
    return False


def _try_artemis_refetch(district: str) -> bool:
    """Trigger a single-district Artemis run. Return True if it completed without error.

    Artemis being uninvokable (FileNotFoundError, etc.) is non-fatal — we just
    fall back to listing the orphan as unrecoverable.
    """
    try:
        proc = subprocess.run(
            ["python3", "-m", "artemis.main", "--district", district],
            timeout=_ARTEMIS_TIMEOUT_SECS,
            capture_output=True,
            cwd=str(REPO_ROOT),
        )
        if proc.returncode != 0:
            logger.warning(
                "Artemis re-fetch for %r exited %d: %s",
                district, proc.returncode, (proc.stderr or b"").decode("utf-8", "replace")[:500],
            )
            return False
        return True
    except subprocess.TimeoutExpired:
        logger.warning("Artemis re-fetch for %r timed out after %ds", district, _ARTEMIS_TIMEOUT_SECS)
        return False
    except FileNotFoundError as exc:
        logger.warning("Artemis not invokable (%s) — skipping auto-recovery", exc)
        return False
    except Exception as exc:
        logger.warning("Artemis re-fetch for %r raised: %s", district, exc)
        return False


def _format_orphan_short(o: dict) -> str:
    """Human-readable orphan label for Slack: 'Adams 12 (2026-27 salary)'."""
    bits = []
    if o.get("school_year"):
        bits.append(o["school_year"])
    if o.get("kind"):
        bits.append(o["kind"])
    suffix = f" ({' '.join(bits)})" if bits else ""
    return f"{o['district']}{suffix}"


def check_pdf_vault(db: PostgresDB) -> dict:
    """Audit every PDF reference, attempt auto-recovery, then alert on what remains.

    Returns:
      {
        "total": int,
        "missing": int,                  # initial orphan count
        "recovered": [orphan, ...],
        "unrecoverable": [orphan, ...],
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

    summary = {
        "total": total,
        "missing": len(orphans),
        "recovered": [],
        "unrecoverable": [],
        "alerted": False,
    }

    if not orphans:
        logger.info("pdf_vault_check OK — %d PDF references, 0 orphans", total)
        return summary

    # Log everything before recovery (full Render-log audit trail)
    for o in orphans:
        logger.warning(
            "PDF vault orphan: kind=%s district=%r year=%r key=%s expected=%s",
            o["kind"], o["district"], o["school_year"], o["pdf_key"], o["expected_location"],
        )

    # Group orphans by district for batched Artemis re-fetch
    by_district: dict[str, list[dict]] = defaultdict(list)
    for o in orphans:
        by_district[o["district"]].append(o)

    recovered: list[dict] = []
    unrecoverable: list[dict] = []

    for district, district_orphans in by_district.items():
        logger.info(
            "Auto-recovery: re-fetching %d orphan(s) for district=%r via Artemis",
            len(district_orphans), district,
        )
        artemis_ok = _try_artemis_refetch(district)

        if not artemis_ok:
            # Artemis couldn't run (or errored) — everything stays unrecoverable
            unrecoverable.extend(district_orphans)
            continue

        # Re-check each orphan after Artemis
        for o in district_orphans:
            if _orphan_present_now(db, client, o):
                recovered.append(o)
                try:
                    db.log_pdf_recovery(
                        o["district"], o["school_year"], o["kind"], o["pdf_key"],
                    )
                except Exception as exc:
                    logger.warning("Failed to log pdf_recovery row: %s", exc)
            else:
                unrecoverable.append(o)

    summary["recovered"] = recovered
    summary["unrecoverable"] = unrecoverable

    if not recovered and not unrecoverable:
        # Defensive — shouldn't happen since orphans was non-empty, but be safe
        return summary

    # Build Slack message
    lines: list[str] = []
    if recovered:
        rec_districts = sorted({r["district"] for r in recovered})
        rec_preview = ", ".join(_format_orphan_short(r) for r in recovered[:10])
        more = "" if len(recovered) <= 10 else f", …+{len(recovered) - 10} more"
        lines.append(
            f":white_check_mark: *Auto-recovered:* {len(recovered)} PDF(s) "
            f"across {len(rec_districts)} district(s): {rec_preview}{more}"
        )
    if unrecoverable:
        unr_preview = ", ".join(_format_orphan_short(u) for u in unrecoverable[:10])
        more = "" if len(unrecoverable) <= 10 else f", …+{len(unrecoverable) - 10} more"
        lines.append(
            f":warning: *Unrecoverable — please check ~/Desktop/OneBoard_Vault/:* "
            f"{len(unrecoverable)} PDF(s): {unr_preview}{more}"
        )

    if lines:
        slack_notify("\n".join(lines))
        summary["alerted"] = True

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
