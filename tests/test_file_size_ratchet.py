"""File size ratchet tests — prevent critical modules from growing unbounded.

These tests enforce the principle: new domains → new modules. If a critical
service file is growing, it means new domain logic is being added inline rather
than in a new, focused module.

When a test fails:
  1. Check what new domain logic was added to the file.
  2. Create a new, focused module in the appropriate package.
  3. Move the logic to the new module.
  4. Update the ratchet threshold in this test when the refactor is complete.
"""

import subprocess
from pathlib import Path


def count_lines(file_path: str) -> int:
    """Count non-empty lines in a file."""
    path = Path(file_path)
    if not path.exists():
        return 0
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        return sum(1 for line in f if line.strip())


def test_postgres_db_size_ratchet():
    """postgres_db.py should not grow beyond 5504 lines.

    ratchet: new domains go to new modules

    postgres_db.py is the monolithic query layer. New query domains
    (like PDF vault ops, guest salary access patterns, etc.) should
    land in separate query modules and be imported into routes/services.
    """
    file_path = "/Users/aaronguggenheim/oneboard-app/storage/postgres_db.py"
    max_lines = 5504
    actual_lines = count_lines(file_path)
    assert actual_lines <= max_lines, (
        f"postgres_db.py has grown to {actual_lines} lines (max: {max_lines}). "
        "New query domains should be in dedicated modules."
    )


def test_comp_lab_service_size_ratchet():
    """comp_lab.py service should not grow beyond 4123 lines.

    ratchet: new domains go to new modules

    web/services/comp_lab.py contains 13 named analyses. Each analysis
    is a standalone domain. If a new analysis type is needed, create
    a new dedicated analysis module (comp_lab_analysis_*.py) and call it
    from comp_lab.py.
    """
    file_path = "/Users/aaronguggenheim/oneboard-app/web/services/comp_lab.py"
    max_lines = 4123
    actual_lines = count_lines(file_path)
    assert actual_lines <= max_lines, (
        f"comp_lab.py has grown to {actual_lines} lines (max: {max_lines}). "
        "New analyses should be extracted to dedicated modules."
    )


def test_admin_core_js_size_ratchet():
    """admin_core.js should not grow beyond 3884 lines.

    ratchet: new domains go to new modules

    admin_core.js is the core admin dashboard driver (auth, routing,
    dashboard tabs, health, analytics, scrape audit, modals). New
    admin features should land in dedicated JS modules (admin_*.js)
    and be loaded alongside, not inlined.
    """
    file_path = "/Users/aaronguggenheim/oneboard-app/web/static/admin_core.js"
    max_lines = 3884
    actual_lines = count_lines(file_path)
    assert actual_lines <= max_lines, (
        f"admin_core.js has grown to {actual_lines} lines (max: {max_lines}). "
        "New admin domains should be extracted to dedicated admin_*.js modules."
    )
