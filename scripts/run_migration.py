#!/usr/bin/env python3
"""Run pending SQL migrations against the production database."""
import os, sys, re
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

try:
    import psycopg2
except ImportError:
    print("ERROR: psycopg2 not installed")
    sys.exit(1)

DATABASE_URL = os.environ.get("DATABASE_URL")
if not DATABASE_URL:
    print("ERROR: DATABASE_URL not set")
    sys.exit(1)

migration_file = Path(__file__).parent.parent / "migrations" / "002_salary_rules_per_year.sql"
sql = migration_file.read_text()

# Strip comments and split on semicolons
statements = [s.strip() for s in re.split(r";", re.sub(r"--[^\n]*", "", sql)) if s.strip()]

conn = psycopg2.connect(DATABASE_URL)
cur = conn.cursor()
for stmt in statements:
    print(f"Running: {stmt[:80]}...")
    cur.execute(stmt)
conn.commit()
cur.close()
conn.close()
print("Migration complete.")
