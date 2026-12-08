"""Location scope: is a posting inside the area the user is hunting in?

Driven entirely by an optional per-district registry block, e.g.::

    location_scope:
      include_prefixes: ["North/Northwest Side"]   # in scope at any role level
      district_level_prefixes: ["Central"]         # in scope only for district-level roles
      exclude_prefixes: ["West Side", "South Side"] # explicitly out of area
      ambiguous_prefixes: ["Multiple Locations"]   # kept, flagged area-unknown

An area that matches none of the lists is UNKNOWN (kept, flagged), never
silently out: only ``exclude_prefixes`` and the district-level rule drop a
posting, and every drop is listed in the JSON ``out_of_area_jobs``.
A district with no ``location_scope`` is never filtered. Pure and
deterministic; never raises.
"""

from __future__ import annotations

import re

from .filters import (
    BUCKET_CURRICULUM_INSTRUCTION,
    BUCKET_DISTRICT_ADMIN,
    BUCKET_EXECUTIVE,
)

SCOPE_IN = "in"
SCOPE_OUT = "out"
SCOPE_UNKNOWN = "unknown"  # kept, but the area could not be determined

# Buckets that count as "district level" for district_level_prefixes.
# Executive and unclassified (safety-net rescued) roles count as district-level:
# "Executive Director of Literacy" and "ELA Curriculum Writer" belong at Central.
# ("unclassified" has no filters.py constant: it is the fallback bucket for
# roles no classifier bucket claimed.)
DISTRICT_LEVEL_BUCKETS = frozenset(
    {BUCKET_DISTRICT_ADMIN, BUCKET_CURRICULUM_INSTRUCTION, BUCKET_EXECUTIVE, "unclassified"}
)

_SCHOOL_PAREN = re.compile(r"\(([^()]*)\)\s*$")
# The area ends at the first hyphen that starts the address ("-4420 N Beacon"),
# so "North-Northwest Side-4420 N Beacon" keeps its own hyphen.
_AREA_THEN_ADDRESS = re.compile(r"^(.*?)\s*-\s*(?=\d)")


def parse_location(location: object) -> tuple[str, str]:
    """Split ``"<area>-<address> (<school>)"`` into ``(area, school)``.

    Either part may be ``""``. With no ``-``, the whole string is taken as the
    area only if it has no digits ("Multiple Locations"); otherwise the area is
    unknown ("").
    """
    try:
        text = " ".join(str(location or "").split())
    except Exception:
        return "", ""
    if not text:
        return "", ""
    school = ""
    match = _SCHOOL_PAREN.search(text)
    if match:
        school = match.group(1).strip()
    if "-" in text:
        match = _AREA_THEN_ADDRESS.match(text)
        area = (match.group(1) if match else text.split("-", 1)[0]).strip()
    else:
        area = "" if any(ch.isdigit() for ch in text) else _SCHOOL_PAREN.sub("", text).strip()
    return area, school


def _starts(area: str, prefixes) -> bool:
    folded = area.casefold()
    return any(folded.startswith(str(p).strip().casefold()) for p in (prefixes or ()) if str(p).strip())


def decide_scope(scope_cfg: object, location: object, bucket: str) -> tuple[str, str]:
    """Return ``(SCOPE_IN|SCOPE_OUT|SCOPE_UNKNOWN, area)``.

    ``area`` is the parsed region label ("" if unknown).
    """
    area, _school = parse_location(location)
    if not isinstance(scope_cfg, dict) or not scope_cfg:
        return SCOPE_IN, area
    if not area or _starts(area, scope_cfg.get("ambiguous_prefixes")):
        return SCOPE_UNKNOWN, area
    if _starts(area, scope_cfg.get("include_prefixes")):
        return SCOPE_IN, area
    if _starts(area, scope_cfg.get("district_level_prefixes")):
        return (SCOPE_IN if bucket in DISTRICT_LEVEL_BUCKETS else SCOPE_OUT), area
    if _starts(area, scope_cfg.get("exclude_prefixes")):
        return SCOPE_OUT, area
    # An area label nobody listed ("Citywide", "Network 1", "TBD") is unknown,
    # not out: kept and flagged, so a real role is never hidden by a typo.
    return SCOPE_UNKNOWN, area


def is_district_level_area(scope_cfg: object, location: object) -> bool:
    """True when the location's area is one of ``district_level_prefixes``."""
    if not isinstance(scope_cfg, dict):
        return False
    area, _school = parse_location(location)
    return bool(area) and _starts(area, scope_cfg.get("district_level_prefixes"))
