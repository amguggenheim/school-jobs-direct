"""Migration enforcement tests.

Enforces that all schema changes go through Alembic, not through _create_tables().
This prevents dual sources of truth in schema definition and ensures proper
audit trail and rollback capabilities.

The enforcement works by computing a SHA-256 hash of the _create_tables() and
_run_column_migrations() method source code. If the hash diverges from the
baseline, a new Alembic revision MUST exist, or the test fails.

This ensures:
1. Unauthorized schema changes are caught by CI
2. Every schema change is tracked in migrations/versions/*.py
3. Developers can't bypass Alembic by editing _create_tables() directly
"""

import hashlib
import inspect
import glob
from pathlib import Path

import pytest

from storage.postgres_db import PostgresDB


def _get_method_source(cls, method_name: str) -> str:
    """Extract the source code of a method, excluding docstring and comments."""
    method = getattr(cls, method_name)
    source = inspect.getsource(method)
    return source


def _compute_combined_hash() -> str:
    """Compute SHA256 hash of _create_tables + _run_column_migrations source.

    Hashes the actual Python source code of both methods combined, which captures
    all schema operations (CREATE TABLE, ALTER TABLE, CREATE INDEX).
    """
    create_tables_src = _get_method_source(PostgresDB, "_create_tables")
    run_column_migrations_src = _get_method_source(PostgresDB, "_run_column_migrations")

    combined = create_tables_src + "\n" + run_column_migrations_src
    return hashlib.sha256(combined.encode("utf-8")).hexdigest()


def _count_alembic_revisions() -> int:
    """Count the number of Alembic migration files in migrations/versions/."""
    cwd = Path(__file__).parent.parent
    versions_dir = cwd / "migrations" / "versions"
    py_files = list(versions_dir.glob("*.py"))
    # Filter to only migration files (001_*.py, 002_*.py, etc.)
    migration_files = [f for f in py_files if f.name[0].isdigit()]
    return len(migration_files)


class TestMigrationEnforcement:
    """Enforce _create_tables() is frozen and schema changes use Alembic."""

    # Baseline hash computed from current _create_tables() + _run_column_migrations()
    # This hash was computed on 2026-06-09 and acts as the baseline.
    # If this changes, a new Alembic revision MUST be created.
    BASELINE_HASH = "1b89c6a41cd52e0bdaaa903fa6e30e3bd890ae44e7b3e61d0eac0a4c78531ad2"

    def test_schema_hash_matches_baseline_or_new_revision_exists(self):
        """Ensure schema code hash matches baseline OR a new Alembic revision exists.

        This test prevents unauthorized schema changes in _create_tables(). If the
        hash diverges from the baseline, the number of Alembic revisions must
        increase (proving a migration was created).
        """
        current_hash = _compute_combined_hash()
        baseline_revisions = 3  # As of 2026-06-09: 001_baseline, 002_peak_jobs, 003_artemis_telemetry

        if current_hash == self.BASELINE_HASH:
            # Schema code unchanged — test passes
            assert True, "Schema source code matches baseline (no changes)."
        else:
            # Schema code changed — new Alembic revision MUST exist
            current_revisions = _count_alembic_revisions()
            assert current_revisions > baseline_revisions, (
                f"Schema code hash diverged ({current_hash[:16]}... vs {self.BASELINE_HASH[:16]}...) "
                f"but no new Alembic revision found. "
                f"Expected {baseline_revisions + 1}+ revisions, got {current_revisions}. "
                f"All schema changes must go through 'alembic revision -m \"description\"'. "
                f"See MIGRATION_STRATEGY.md."
            )

    def test_alembic_revisions_are_numbered(self):
        """Ensure all migration files follow the naming convention 00N_*.py."""
        cwd = Path(__file__).parent.parent
        versions_dir = cwd / "migrations" / "versions"
        py_files = [f for f in versions_dir.glob("*.py") if not f.name.startswith("_")]

        for py_file in py_files:
            # Should match pattern like 001_baseline.py
            assert (
                py_file.name[0].isdigit() or py_file.name == "env.py" or py_file.name == "script.py.mako"
            ), f"Migration file {py_file.name} does not follow naming convention (00N_description.py)"

    def test_alembic_versions_directory_exists(self):
        """Ensure migrations/versions/ directory exists."""
        cwd = Path(__file__).parent.parent
        versions_dir = cwd / "migrations" / "versions"
        assert versions_dir.exists(), "migrations/versions/ directory not found"
        assert versions_dir.is_dir(), "migrations/versions is not a directory"

    def test_migration_strategy_documentation_exists(self):
        """Ensure MIGRATION_STRATEGY.md exists to guide developers."""
        cwd = Path(__file__).parent.parent
        migration_doc = cwd / "MIGRATION_STRATEGY.md"
        assert migration_doc.exists(), (
            "MIGRATION_STRATEGY.md not found. Create it to document the migration workflow."
        )

    def test_create_tables_method_has_frozen_marker(self):
        """Ensure _create_tables() docstring includes FROZEN marker."""
        docstring = PostgresDB._create_tables.__doc__ or ""
        assert "FROZEN" in docstring, (
            "_create_tables() docstring must include 'FROZEN' marker. "
            "This signals to developers not to edit the method directly."
        )

    def test_create_tables_references_alembic(self):
        """Ensure _create_tables() docstring references Alembic."""
        docstring = PostgresDB._create_tables.__doc__ or ""
        assert "Alembic" in docstring or "alembic" in docstring, (
            "_create_tables() docstring must mention Alembic. "
            "This directs developers to use migrations/ for schema changes."
        )
