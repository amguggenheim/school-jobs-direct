"""Artemis utility functions shared across all scrapers."""
from __future__ import annotations

import re


def safe_slug(name: str) -> str:
    """Convert a district name to a safe filesystem slug.

    Replaces any non-word, non-hyphen character with underscore and strips
    leading/trailing underscores.

    >>> safe_slug("Denver Public Schools")
    'Denver_Public_Schools'
    >>> safe_slug("Foo & Bar (CO)")
    'Foo___Bar__CO_'
    """
    return re.sub(r"[^\w\-]", "_", name).strip("_")
