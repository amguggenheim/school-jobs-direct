#!/usr/bin/env python3
"""Sync Artemis manifest.csv to Postgres artemis_manifest table.

Reads OneBoard_Vault/manifest.csv and upserts rows into a new
`artemis_manifest` table. Idempotent — safe to run multiple times.

Usage:
  python3 scripts/sync_artemis_manifest.py
"""
from __future__ import annotations

import csv
import logging
import os
from datetime import datetime
from pathlib import Path

import psycopg2
import psycopg2.pool

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("sync_manifest")


def _get_vault_path() -> Path:
    """Resolve vault path from env override or default Mac location."""
    vault_env = os.environ.get("ARTEMIS_VAULT_PATH")
    if vault_env:
        return Path(vault_env)
    return Path.home() / "Desktop" / "OneBoard_Vault"


def _create_table(cur) -> None:
    """Create artemis_manifest table if it doesn't exist."""
    cur.execute("""
        CREATE TABLE IF NOT EXISTS artemis_manifest (
            id              SERIAL PRIMARY KEY,
            download_date   DATE,
            district        TEXT,
            source          TEXT,
            filename        TEXT,
            url             TEXT,
            file_size_kb    INTEGER,
            status          TEXT DEFAULT 'verified',
            verified_at     TIMESTAMP,
            created_at      TIMESTAMP DEFAULT NOW(),
            UNIQUE (download_date, district, source, filename)
        );
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_artemis_manifest_district_date
        ON artemis_manifest (district, download_date DESC);
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_artemis_manifest_source
        ON artemis_manifest (source);
    """)
    logger.info("Table artemis_manifest verified.")


def _sync_manifest(cur, vault_path: Path) -> int:
    """Read manifest.csv and upsert rows. Returns count of rows inserted/updated."""
    manifest_file = vault_path / "manifest.csv"
    if not manifest_file.exists():
        logger.warning(f"Manifest file not found: {manifest_file}")
        return 0

    rows_upserted = 0
    with open(manifest_file, "r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            if not row.get("url", "").strip():
                continue  # skip empty rows

            download_date = row.get("download_date")
            district = row.get("district", "").strip()
            source = row.get("source", "").strip()
            filename = row.get("filename", "").strip()
            url = row.get("url", "").strip()
            file_size_bytes = row.get("file_size_bytes", "0")
            try:
                file_size_kb = int(file_size_bytes) // 1024 if file_size_bytes else 0
            except (ValueError, TypeError):
                file_size_kb = 0

            # Upsert: on (download_date, district, source, filename) conflict, update status
            cur.execute("""
                INSERT INTO artemis_manifest
                  (download_date, district, source, filename, url, file_size_kb, status, verified_at)
                VALUES (%s, %s, %s, %s, %s, %s, 'verified', NOW())
                ON CONFLICT (download_date, district, source, filename)
                DO UPDATE SET
                  url = EXCLUDED.url,
                  file_size_kb = EXCLUDED.file_size_kb,
                  verified_at = NOW();
            """, (download_date, district, source, filename, url, file_size_kb))
            rows_upserted += 1

    return rows_upserted


def main():
    """Main entry point."""
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        logger.error("DATABASE_URL not set. Exiting.")
        return 1

    vault_path = _get_vault_path()
    logger.info(f"Vault path: {vault_path}")

    if not vault_path.exists():
        logger.error(f"Vault path not found: {vault_path}")
        return 1

    try:
        pool = psycopg2.pool.SimpleConnectionPool(1, 1, db_url, connect_timeout=5)
        with pool.getconn() as conn:
            with conn.cursor() as cur:
                _create_table(cur)
                rows = _sync_manifest(cur, vault_path)
                conn.commit()
                logger.info(f"✓ Synced {rows} manifest rows to artemis_manifest.")
        pool.closeall()
        return 0
    except Exception as exc:
        logger.error(f"Sync failed: {exc}", exc_info=True)
        return 1


if __name__ == "__main__":
    exit(main())
