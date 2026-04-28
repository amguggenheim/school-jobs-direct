"""Artemis architecture: per-district disabled scrapers, freshness, and source telemetry.

Adds:
  - districts.disabled_scrapers TEXT (CSV)
  - districts.last_artemis_success_at TIMESTAMPTZ
  - artemis_source_runs table (per-(district, scraper) run telemetry)

The matching ALTER/CREATE statements also live in
postgres_db._create_tables() as `IF NOT EXISTS` ops so a fresh deploy works
without `alembic upgrade head` having run yet. This migration is the
canonical record for production environments that track Alembic state.

Revision ID: 003_artemis_telemetry
"""
from alembic import op


revision = "003_artemis_telemetry"
down_revision = "002_peak_jobs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE districts "
        "ADD COLUMN IF NOT EXISTS disabled_scrapers TEXT DEFAULT '';"
    )
    op.execute(
        "ALTER TABLE districts "
        "ADD COLUMN IF NOT EXISTS last_artemis_success_at TIMESTAMPTZ NULL;"
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS artemis_source_runs (
            id SERIAL PRIMARY KEY,
            district_name TEXT NOT NULL,
            scraper TEXT NOT NULL,
            run_started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            candidates_found INT NOT NULL DEFAULT 0,
            candidates_downloaded INT NOT NULL DEFAULT 0,
            duration_ms INT NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'ok',
            error_message TEXT DEFAULT ''
        );
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_artemis_source_runs_district_time "
        "ON artemis_source_runs (district_name, run_started_at DESC);"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_artemis_source_runs_district_time;")
    op.execute("DROP TABLE IF EXISTS artemis_source_runs;")
    op.execute("ALTER TABLE districts DROP COLUMN IF EXISTS last_artemis_success_at;")
    op.execute("ALTER TABLE districts DROP COLUMN IF EXISTS disabled_scrapers;")
