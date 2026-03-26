"""Baseline — marks existing schema as already applied.

This migration does nothing. It exists so that Alembic knows
the database is at the starting point. All tables were created
by postgres_db.py._create_tables() prior to adopting Alembic.

Revision ID: 001_baseline
"""
from alembic import op

revision = "001_baseline"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Existing schema — nothing to do."""
    pass


def downgrade() -> None:
    """Cannot downgrade past baseline."""
    pass
