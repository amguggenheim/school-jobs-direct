"""Artemis — One-time legacy manifest migration utility.

Reads all per-district manifest.json files under a legacy vault directory
and appends their records to the artemis manifest.csv, deduplicating by URL.

Fail-safe: entries where downloaded=False are reset so they will be retried
on the next Artemis run (they were previously "permanently blacklisted" by
the legacy digest-add-on-failure bug).

Usage:
    python3 -m artemis.utils.migrate_legacy
    python3 -m artemis.utils.migrate_legacy --vault ~/Desktop/OneBoard_Vault
    python3 -m artemis.utils.migrate_legacy --dry-run
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from artemis.config import VAULT_ROOT, MANIFEST_PATH
from artemis.utils.manifest import Manifest

logger = logging.getLogger("artemis.migrate")


def migrate(vault_root: Path = VAULT_ROOT, dry_run: bool = False) -> dict:
    """Scan vault_root for per-district manifest.json files and migrate to CSV.

    Returns {found, migrated, skipped_duplicate, reset_failed}.
    """
    manifest = Manifest(MANIFEST_PATH)
    stats = {
        "found": 0,
        "migrated": 0,
        "skipped_duplicate": 0,
        "reset_failed": 0,
    }

    # Walk all manifest.json files two levels deep: {vault}/{district}/{source}/manifest.json
    for json_path in sorted(vault_root.rglob("manifest.json")):
        try:
            entries = json.loads(json_path.read_text())
        except Exception as exc:
            logger.warning("Could not read %s: %s", json_path, exc)
            continue

        if not isinstance(entries, list):
            continue

        for entry in entries:
            if not isinstance(entry, dict):
                continue

            # Normalise: legacy wayback entries use "original_url" not "url"
            url = (entry.get("url") or entry.get("original_url") or "").strip()
            if not url:
                continue

            stats["found"] += 1

            # Dedup by URL — skip if already in the CSV manifest
            if manifest.already_have_url(url):
                stats["skipped_duplicate"] += 1
                continue

            district   = entry.get("district", "unknown")
            source     = entry.get("source", "unknown")
            filename   = entry.get("filename", "")
            file_bytes = int(entry.get("file_size_bytes") or 0)
            sha256     = (entry.get("sha256_hash") or entry.get("digest") or "")

            # Fail-safe: reset failed downloads — they will be retried.
            # Previously the legacy scripts blacklisted failed digests
            # permanently; we do NOT carry that mistake forward.
            downloaded = entry.get("downloaded")
            if downloaded is not True:
                logger.debug("Reset failed/pending entry: %s", url[:80])
                stats["reset_failed"] += 1
                # Skip writing to manifest — omitting it means Artemis will
                # pick it up and attempt the download on the next run.
                continue

            if not dry_run:
                manifest.record(
                    district=district,
                    source=source,
                    url=url,
                    filename=filename,
                    file_size_bytes=file_bytes,
                    sha256_hash=sha256,
                )
            stats["migrated"] += 1

    return stats


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    parser = argparse.ArgumentParser(
        description="Migrate legacy per-district manifest.json files to artemis manifest.csv"
    )
    parser.add_argument(
        "--vault", default=str(VAULT_ROOT),
        help=f"Vault root to scan (default: {VAULT_ROOT})",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Show what would be migrated without writing anything",
    )
    args = parser.parse_args()

    vault = Path(args.vault).expanduser()
    if not vault.exists():
        logger.error("Vault not found: %s", vault)
        sys.exit(1)

    logger.info("Scanning vault: %s", vault)
    logger.info("Target manifest: %s", MANIFEST_PATH)
    if args.dry_run:
        logger.info("DRY RUN — nothing will be written")

    stats = migrate(vault_root=vault, dry_run=args.dry_run)

    print(f"\n{'='*55}")
    print(f"  Migration {'(dry run) ' if args.dry_run else ''}complete")
    print(f"{'='*55}")
    print(f"  JSON entries found       : {stats['found']}")
    print(f"  Migrated to manifest.csv : {stats['migrated']}")
    print(f"  Skipped (already in CSV) : {stats['skipped_duplicate']}")
    print(f"  Reset to PENDING (retry) : {stats['reset_failed']}")
    print(f"{'='*55}")
    if not args.dry_run:
        print(f"  Manifest location: {MANIFEST_PATH}")


if __name__ == "__main__":
    main()
