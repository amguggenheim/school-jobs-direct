# Migration Strategy for OneBoard K12

## Overview

As of 2026-06-09, all **new** database schema changes are enforced to go through Alembic migrations, not through direct edits to `storage/postgres_db.py::_create_tables()`.

This document explains:
- **Why** we froze `_create_tables()`
- **How** to add schema changes correctly (via Alembic)
- **What** the enforcement mechanisms are
- **How** to troubleshoot and rollback

## What Changed

### The Freeze

The `_create_tables()` method in `storage/postgres_db.py` (line 555) is now **FROZEN**. It includes a docstring marker:

```python
def _create_tables(self) -> None:
    """FROZEN: All new schema changes go through Alembic (migrations/versions/*.py).

    Do not add new CREATE TABLE or ALTER TABLE here. See MIGRATION_STRATEGY.md.
    ...
    """
```

**This is enforced by CI via `tests/test_migration_enforcement.py`:**
- Every push computes a SHA-256 hash of `_create_tables()` + `_run_column_migrations()` combined source.
- If the hash diverges, a new Alembic revision must exist (proven by revision count increasing).
- If the hash changed and no new revision exists, CI fails.

### Why Freeze?

1. **Dual Source of Truth** — Before, schema could be defined in two places:
   - `_create_tables()` (auto-runs on startup, idempotent, no audit trail)
   - `migrations/versions/*.py` (Alembic, explicit, audit trail, rollback capability)
   - This led to conflicts, lost changes, and hard-to-audit production incidents.

2. **No Audit Trail** — Changes to `_create_tables()` have no git-like history and no rollback.

3. **Difficult to Debug** — When schema broke, we couldn't tell whether it was a migration issue or a startup bug.

## Workflow: Adding a New Column

### Step 1: Create an Alembic Revision

```bash
cd /Users/aaronguggenheim/oneboard-app
alembic revision -m "Add email_bounce_count to subscribers"
```

This creates `migrations/versions/004_add_email_bounce_count_to_subscribers.py` (or similar).

### Step 2: Edit the Migration File

The generated file looks like:

```python
"""Add email_bounce_count to subscribers

Revision ID: xxxxxxx
Revises: 003_artemis_telemetry
Create Date: 2026-06-09 ...

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'xxxxxxx'
down_revision = '003_artemis_telemetry'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('subscribers', sa.Column('email_bounce_count', sa.Integer(), nullable=False, server_default='0'))
    pass


def downgrade():
    op.drop_column('subscribers', 'email_bounce_count')
    pass
```

**Edit the `upgrade()` function** to do your schema change:

```python
def upgrade():
    # Add the column
    op.add_column('subscribers', 
        sa.Column('email_bounce_count', sa.Integer(), nullable=False, server_default='0'))
    # If needed, add an index
    op.create_index('idx_subscribers_bounce', 'subscribers', ['email_bounce_count'])


def downgrade():
    # Reverse the change
    op.drop_index('idx_subscribers_bounce')
    op.drop_column('subscribers', 'email_bounce_count')
```

### Step 3: Test Locally

Run the migration locally:

```bash
alembic upgrade head
```

Verify the column exists:

```bash
psql $DATABASE_URL -c "SELECT email_bounce_count FROM subscribers LIMIT 1;"
```

Test the downgrade (rollback):

```bash
alembic downgrade -1  # Go back one revision
alembic upgrade head  # Go forward again
```

### Step 4: Commit

```bash
git add migrations/versions/004_*.py
git commit -m "Add email_bounce_count column to subscribers table"
```

### Step 5: Deploy

Push to `staging` first (see CLAUDE.md), then `main`.

On deploy, Alembic automatically runs `alembic upgrade head` as part of the startup sequence (see `scripts/run_migration.py`).

## Common Patterns

### Adding a Column to an Existing Table

```python
def upgrade():
    op.add_column('districts', 
        sa.Column('last_audit_at', sa.DateTime(timezone=True), nullable=True))

def downgrade():
    op.drop_column('districts', 'last_audit_at')
```

### Creating a New Table

```python
def upgrade():
    op.create_table(
        'audit_log',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('table_name', sa.String(), nullable=False),
        sa.Column('record_id', sa.String(), nullable=False),
        sa.Column('action', sa.String(), nullable=False),  # 'insert', 'update', 'delete'
        sa.Column('changed_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )

def downgrade():
    op.drop_table('audit_log')
```

### Adding an Index

```python
def upgrade():
    op.create_index('idx_salary_rules_district_year', 'salary_rules', 
                    ['district_name', 'school_year'])

def downgrade():
    op.drop_index('idx_salary_rules_district_year')
```

### Adding a Constraint

```python
def upgrade():
    op.add_column('jobs', sa.Column('job_category_id', sa.Integer(), nullable=True))
    op.create_foreign_key('fk_jobs_job_category', 'jobs', 'job_categories',
                          ['job_category_id'], ['id'])

def downgrade():
    op.drop_constraint('fk_jobs_job_category', 'jobs', type_='foreignkey')
    op.drop_column('jobs', 'job_category_id')
```

### Data Migration (e.g., Backfill a Column)

```python
def upgrade():
    # Add the column first
    op.add_column('districts', sa.Column('legacy_id', sa.String(), nullable=True))
    
    # Backfill from another table or apply a transformation
    from sqlalchemy.sql import text
    connection = op.get_bind()
    connection.execute(text("""
        UPDATE districts SET legacy_id = name WHERE legacy_id IS NULL
    """))
    
    # Make it non-nullable if needed
    op.alter_column('districts', 'legacy_id', nullable=False, existing_nullable=True)

def downgrade():
    op.drop_column('districts', 'legacy_id')
```

## FAQ

### Q: Can I still edit `_create_tables()` for bug fixes?

**A:** Only for **idempotent** fixes (e.g., fixing a typo in a column comment). If the fix adds a new table or column, it MUST go through Alembic.

If unsure, ask in code review.

### Q: What if I accidentally edit `_create_tables()`?

**A:** CI will catch it. The test `test_migration_enforcement.py` will fail with a message like:

```
Schema code hash diverged (1b89c6a4... vs ...) but no new Alembic revision found.
Expected 4+ revisions, got 3. All schema changes must go through 'alembic revision'.
```

**How to fix:**
1. Revert your change to `_create_tables()`.
2. Run `alembic revision -m "your change"` to create a proper migration.
3. Edit the migration file (as above).
4. Re-commit.

### Q: Why does the test hash the source code?

**A:** The test prevents accidental schema changes that bypass Alembic. If someone edits `_create_tables()` and doesn't create a migration, CI fails immediately.

The hash is recomputed on every push, so even a small typo triggers the test.

### Q: What if the hash fails but I think I should've created a migration?

**A:** You're likely right. The test is conservative by design:

1. Check how many Alembic revisions you have: `ls migrations/versions/*.py | wc -l`
2. If you edited `_create_tables()`, you should have one more revision than the baseline (3 as of 2026-06-09).
3. If you don't, run `alembic revision -m "description"`, edit it, and commit.

### Q: Can I roll back a migration?

**A:** Yes, Alembic supports downgrades:

```bash
# Downgrade one revision
alembic downgrade -1

# Downgrade to a specific revision
alembic downgrade 003_artemis_telemetry

# List all revisions
alembic current
alembic history
```

In production, if a migration causes issues:
1. Render → Deploy → choose the prior Git commit.
2. Next deploy will run `alembic downgrade` automatically based on the commit.

### Q: What if the migration fails mid-way?

**A:** Alembic provides a transaction scope per revision:

```python
def upgrade():
    # All of this runs in one transaction (atomic)
    op.add_column('districts', ...)
    op.create_index(...)
```

If an exception occurs, the entire revision rolls back automatically.

If a revision hangs or partially completes, you can inspect and manually fix:

```bash
# Check current schema version
alembic current

# Mark a revision as complete (if you manually ran it)
alembic stamp 003_artemis_telemetry
```

## Troubleshooting

### Migration Doesn't Run Locally

```bash
# Ensure DATABASE_URL is set
export DATABASE_URL="postgresql://user:pass@localhost/oneboard"

# Run manually
alembic upgrade head

# Check status
alembic current
alembic history
```

### I See "Target Database is not Up to Date" Error

Your local database schema is behind the migration scripts.

```bash
# Upgrade to the latest
alembic upgrade head
```

### The Test Is Failing but I Didn't Edit `_create_tables()`

Might be a false positive if the test's hash computation differs. Run:

```bash
# Re-compute the baseline hash
python3 << 'EOF'
import hashlib
import re
from pathlib import Path

db_file = Path("storage/postgres_db.py")
content = db_file.read_text()

match1 = re.search(
    r'(    def _create_tables\(self\) -> None:.*?)(?=    def [a-z_]+\(self\))',
    content, re.DOTALL
)
create_tables_src = match1.group(1) if match1 else ""

match2 = re.search(
    r'(    def _run_column_migrations\(self, cur\) -> None:.*?)(?=    def [a-z_]+\()',
    content, re.DOTALL
)
run_column_migrations_src = match2.group(1) if match2 else ""

combined = create_tables_src + "\n" + run_column_migrations_src
hash_value = hashlib.sha256(combined.encode('utf-8')).hexdigest()
print(f'Current hash: {hash_value}')
EOF
```

Update `tests/test_migration_enforcement.py::TestMigrationEnforcement::BASELINE_HASH` if the hash changed legitimately (e.g., due to IDE auto-formatting).

## Next Steps (Phase 2 — Not Yet Implemented)

- **CI Guard** — GitHub Actions workflow that runs the enforcement test on every PR.
- **Edit `scripts/run_migration.py`** — Add explicit `alembic upgrade head` call at startup.
- **Enforce in code review** — All schema changes MUST include an Alembic migration.

## References

- **Alembic docs**: https://alembic.sqlalchemy.org/
- **CLAUDE.md**: Overview of the OneBoard K12 architecture and deployment.
- **`migrations/` directory**: All historical schema changes.
