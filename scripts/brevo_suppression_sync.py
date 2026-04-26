"""Pull Brevo's blocked/unsubscribed contacts and reconcile the local
``subscribers`` table.

Why this exists
---------------
Brevo silently suppresses recipients who hard-bounce, mark mail as spam,
or unsubscribe via Brevo's footer link. Our local ``subscribers.active``
flag never learns about these — so the admin reach number overstates
real deliverability and we keep handing Brevo addresses it has already
blocked, slowly eroding sender reputation.

This pulls Brevo's blocked-contact list daily and flips matching local
rows to ``active = FALSE``. Idempotent: rows that are already inactive
are left alone (no change counted).

Standalone:
    python -m scripts.brevo_suppression_sync

Cron-triggered from ``web/lifecycle.py`` daily at 04:30 UTC (before the
07:00 admin stats email so reach numbers are fresh).
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

import requests

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from storage.postgres_db import PostgresDB  # noqa: E402
from utils.slack import notify as slack_notify  # noqa: E402

logger = logging.getLogger(__name__)

# Brevo's blocked-contact endpoint covers hard bounces, spam complaints,
# and unsubscribes — every reason Brevo has stopped delivering to an
# address. See https://developers.brevo.com/reference/getcontacts
# (filter=blacklisted) and /reference/getcontactstats. The dedicated
# blockedContacts endpoint exposes everything we need in one call.
_BREVO_BLOCKED_URL = "https://api.brevo.com/v3/contacts/blockedContacts"
_PAGE_LIMIT = 500  # Brevo max per page


def _fetch_blocked_emails(api_key: str) -> list[str]:
    """Page through Brevo's blocked-contact list, return lowercased emails."""
    emails: list[str] = []
    offset = 0
    while True:
        try:
            resp = requests.get(
                _BREVO_BLOCKED_URL,
                headers={"api-key": api_key, "accept": "application/json"},
                params={"limit": _PAGE_LIMIT, "offset": offset},
                timeout=30,
            )
        except Exception as exc:
            logger.error("Brevo blockedContacts request failed: %s", exc)
            break

        if resp.status_code == 404:
            # Endpoint name drift / no blocked contacts — fall back to
            # /contacts?limit=...&modifiedSince=... with emailBlacklisted
            # filter would be the next attempt, but a clean exit is fine
            # for the daily pull (we just won't reconcile this run).
            logger.warning("Brevo blockedContacts returned 404 at offset %d.", offset)
            break
        if resp.status_code >= 300:
            logger.error(
                "Brevo blockedContacts HTTP %d: %s",
                resp.status_code, resp.text[:200],
            )
            break

        try:
            payload = resp.json()
        except Exception as exc:
            logger.error("Brevo blockedContacts JSON parse failed: %s", exc)
            break

        contacts = payload.get("contacts") or []
        if not contacts:
            break
        for c in contacts:
            email = (c.get("email") or "").strip().lower()
            if email:
                emails.append(email)

        if len(contacts) < _PAGE_LIMIT:
            break
        offset += _PAGE_LIMIT
        # Safety stop — we don't expect anywhere near this volume.
        if offset > 100_000:
            logger.warning("brevo_suppression_sync: hit 100k offset cap.")
            break

    return emails


def sync_suppressions(db: PostgresDB) -> dict:
    """Pull Brevo suppressions and deactivate matching local subscribers.

    Returns ``{"status": ..., "synced": N, "newly_suppressed": M}``.
    Skips cleanly if ``BREVO_API_KEY`` isn't set (local dev).
    """
    api_key = os.environ.get("BREVO_API_KEY")
    if not api_key:
        logger.info("brevo_suppression_sync: BREVO_API_KEY not set — skipping.")
        return {"status": "skipped", "reason": "no api key", "synced": 0, "newly_suppressed": 0}

    emails = _fetch_blocked_emails(api_key)
    if not emails:
        logger.info("brevo_suppression_sync: no blocked contacts returned.")
        return {"status": "ok", "synced": 0, "newly_suppressed": 0}

    # Deactivate local rows that are still active. Use a single UPDATE
    # with ANY(...) so we don't N+1 the DB. LOWER() on email side because
    # subscribers may have been stored with mixed case at signup.
    sql = """
        UPDATE subscribers
           SET active = FALSE
         WHERE LOWER(email) = ANY(%s)
           AND active = TRUE;
    """
    with db._cursor() as cur:
        cur.execute(sql, (emails,))
        newly_suppressed = cur.rowcount or 0

    summary = {
        "status": "ok",
        "synced": len(emails),
        "newly_suppressed": newly_suppressed,
    }
    logger.info("brevo_suppression_sync: %s", summary)

    if newly_suppressed > 0:
        slack_notify(
            f":mailbox_with_no_mail: Brevo suppression sync deactivated "
            f"{newly_suppressed} subscriber(s) "
            f"(Brevo reports {len(emails)} blocked contacts total)."
        )

    return summary


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        print("ERROR: DATABASE_URL not set", file=sys.stderr)
        return 1
    db = PostgresDB(db_url)
    summary = sync_suppressions(db)
    print(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
