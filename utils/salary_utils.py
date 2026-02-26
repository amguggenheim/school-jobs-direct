"""Pure salary calculation utility functions with no external dependencies.

These are extracted from web/app.py so that they can be imported and
unit-tested without triggering the database connection in app.py.
"""
from __future__ import annotations

import re


def apply_experience_to_step(experience: int, extra_rules: dict) -> int:
    """If the district maps experience bands to step numbers, translate here.

    Districts like Boulder Valley label rows as steps 0-3 (Lanes A-D) rather
    than storing each individual year. extra_rules.experience_to_step is an
    array of {"min": int, "max": int, "step": int} sorted ascending by min.
    Returns the original experience if no mapping is configured.
    """
    mapping = extra_rules.get("experience_to_step")
    if not mapping:
        return experience
    for band in mapping:
        if band.get("min", 0) <= experience <= band.get("max", 999):
            return band["step"]
    # If beyond all bands, return the last band's step
    return mapping[-1]["step"]


def lane_sort_key(lane: str) -> tuple:
    """Return a sort key that orders education lanes in pedagogical progression.

    Order: BA < BA+N (by credits) < MA < MA+N (by credits) < EdS < DOC-family
    Anything unrecognised sorts after DOC.
    """
    # Normalise: upper, strip spaces/dots, collapse slash aliases (BA/BS → BA)
    l = lane.strip().upper().replace(" ", "").replace(".", "")
    l = re.sub(r"BA/BS|BS/BA", "BA", l)
    l = re.sub(r"MA/MS|MS/MA", "MA", l)

    # DOC-family — always last
    if l in ("DOC", "DOCTORATE", "PHD", "EDD", "EDDOCTORAT", "EDDDOCTORATE"):
        return (5, 0, lane)
    if l in ("EDS", "EDSPEC", "EDSPECIALIST", "EDUCATIONSPECIALIST"):
        return (4, 0, lane)

    # MA+N (e.g. MA+30, MA45, MS+60)
    m = re.match(r"^(?:MA|MS|MED|MAED)[+]?(\d+)$", l)
    if m:
        return (3, int(m.group(1)), lane)
    # Bare MA/MS/MED
    if l in ("MA", "MS", "MAMS", "MAED", "MED", "MAORMA"):
        return (3, 0, lane)

    # BA+N / BS+N (e.g. BA+30, BA45, BS+60)
    m = re.match(r"^(?:BA|BS)[+]?(\d+)$", l)
    if m:
        return (2, int(m.group(1)), lane)
    # Bare BA/BS
    if l in ("BA", "BS", "BABS", "BACHELOR", "BACHELORS", "BACHELORSORARTSORBACHELOR"):
        return (1, 0, lane)

    # Unknown — sort after DOC
    return (6, 0, lane)


def parse_filename_hint(filename: str) -> tuple[str, str]:
    """Parse admin filename convention 'District Name - YYYY-YYYY.pdf'.

    Returns (district_name, school_year) — either may be empty string if not matched.
    Supports dash variants: regular hyphen, en-dash, em-dash.
    Example: 'Adams 12 Five Star - 2025-2026.pdf' → ('Adams 12 Five Star', '2025-2026')
    """
    stem = filename.rsplit(".", 1)[0]  # strip extension
    m = re.match(r'^(.+?)\s*[-\u2013\u2014]\s*(\d{4}-\d{4})\s*$', stem.strip())
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return "", ""
