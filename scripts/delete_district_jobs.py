#!/usr/bin/env python3
"""Delete all jobs for a specific district from the database."""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from storage.postgres_db import PostgresDB

def main():
    DATABASE_URL = os.environ.get("DATABASE_URL")
    if not DATABASE_URL:
        print("ERROR: DATABASE_URL environment variable not set")
        sys.exit(1)

    district = sys.argv[1] if len(sys.argv) > 1 else "Quincy Public Schools"

    db = PostgresDB(DATABASE_URL)

    print(f"Deleting all jobs for: {district}")

    with db._cursor() as cur:
        # Count before
        cur.execute("SELECT COUNT(*) FROM jobs WHERE district = %s", (district,))
        before_count = cur.fetchone()[0]
        print(f"  Found {before_count} jobs to delete")

        # Delete
        cur.execute("DELETE FROM jobs WHERE district = %s", (district,))

        # Count after
        cur.execute("SELECT COUNT(*) FROM jobs WHERE district = %s", (district,))
        after_count = cur.fetchone()[0]
        print(f"  Deleted {before_count - after_count} jobs")
        print(f"  Remaining: {after_count}")

    db.close()
    print("\n✓ Done!")

if __name__ == "__main__":
    main()
