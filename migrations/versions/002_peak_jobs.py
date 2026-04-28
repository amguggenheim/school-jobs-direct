"""Peak jobs baseline tracker on districts.

Adds three columns used by the peak-baseline drift alert (Layer 3 — soft
signal for scrapers without a truth source). All nullable / defaulted so
this is a safe, backwards-compatible add.

Revision ID: 002_peak_jobs
"""
from alembic import op


revision = "002_peak_jobs"
down_revision = "001_baseline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE districts "
        "ADD COLUMN IF NOT EXISTS peak_jobs_count INT NOT NULL DEFAULT 0;"
    )
    op.execute(
        "ALTER TABLE districts "
        "ADD COLUMN IF NOT EXISTS peak_jobs_at TIMESTAMP NULL;"
    )
    op.execute(
        "ALTER TABLE districts "
        "ADD COLUMN IF NOT EXISTS peak_drift_alerted_at TIMESTAMP NULL;"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE districts DROP COLUMN IF EXISTS peak_drift_alerted_at;")
    op.execute("ALTER TABLE districts DROP COLUMN IF EXISTS peak_jobs_at;")
    op.execute("ALTER TABLE districts DROP COLUMN IF EXISTS peak_jobs_count;")
