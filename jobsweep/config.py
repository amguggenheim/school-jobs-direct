"""Configuration loading for the admin job sweep.

Reads the two existing YAML config files that other agents own
(``config/district_registry.yaml`` and ``config/scraper_config.yaml``) and
hands back plain dicts. Nothing here mutates those files, and nothing here
depends on the database or the web app.

Every loader is defensive: a missing file, a malformed file, or a district
entry with the wrong shape must degrade to "fewer districts, loud warning"
instead of an exception that kills the whole sweep.
"""

from __future__ import annotations

import functools
import logging
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

# Repository root, derived from this file's location rather than the process
# working directory — the sweep has to behave the same whether it is launched
# from the repo root, from a cron entry, or from a different directory.
REPO_ROOT = Path(__file__).resolve().parent.parent

DISTRICT_REGISTRY_PATH = REPO_ROOT / "config" / "district_registry.yaml"
SCRAPER_CONFIG_PATH = REPO_ROOT / "config" / "scraper_config.yaml"

# A second registry file that another agent is populating with Illinois K-8
# districts. The chief of staff merges it into district_registry.yaml by hand;
# we only look for it so we can warn if an unmerged file is sitting there
# (otherwise those districts would be silently absent from every digest).
PENDING_ADDITIONS_PATH = REPO_ROOT / "config" / "chicago_k8_additions.yaml"

# Default on-disk locations for the two files the sweep itself owns.
DEFAULT_STATE_PATH = REPO_ROOT / "data" / "jobsweep_seen.json"
DEFAULT_LOG_PATH = REPO_ROOT / "data" / "jobsweep.log"

# The regions this hunt covers. Denver Metro is where the user lives and works;
# Chicago Suburbs is the secondary market he is willing to move for.
TARGET_REGIONS: tuple[str, ...] = ("Denver Metro", "Chicago Suburbs")

# Districts to skip even though they sit in a target region. The user's
# instruction was simply "no charters" — these three are the non-PERA charter
# networks that OneBoard wired in as registry districts for a different
# feature. They are excluded here rather than deleted from
# config/district_registry.yaml (another agent owns that file, and the choice
# should stay reversible with --include-charters).
EXCLUDED_DISTRICTS: frozenset[str] = frozenset(
    {
        "DSST Public Schools",
        "KIPP Colorado Public Schools",
        "Rocky Mountain Prep",
    }
)

# Display order for regions in the digest. Anything not listed here sorts
# alphabetically after these, so a newly added region shows up rather than
# being dropped.
REGION_DISPLAY_ORDER: tuple[str, ...] = TARGET_REGIONS

# Fallback request settings, used when scraper_config.yaml is missing or
# unreadable. These mirror the committed values in that file.
_FALLBACK_REQUEST_SETTINGS: dict[str, Any] = {
    "delay_seconds": 2,
    "timeout_seconds": 30,
    "max_retries": 2,
}

# Fallback per-district wall-clock timeout (seconds) when the YAML can't be read.
FALLBACK_DISTRICT_TIMEOUT_SECONDS = 120


def _load_yaml_safely(path: Path) -> dict:
    """Read a YAML file into a dict, returning ``{}`` on any problem.

    Deliberately broad ``except``: a corrupt registry must not be able to
    abort the run with a traceback. The caller decides what "no config"
    means for it, and the warning is logged here so it always reaches the
    log file even if the caller swallows the empty result.
    """
    try:
        if not path.exists():
            logger.warning("Config file not found: %s", path)
            return {}
        with open(path, encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
    except Exception as exc:  # malformed YAML, permissions, encoding, ...
        logger.error("Could not read config file %s: %r", path, exc)
        return {}

    if not isinstance(data, dict):
        logger.error(
            "Config file %s did not parse to a mapping (got %s) — treating as empty.",
            path,
            type(data).__name__,
        )
        return {}
    return data


# Districts skipped because the registry marks them `active: false`.
# Populated by load_districts() and read by run.py so the report can say
# plainly which districts were deliberately not swept, and why.
_DEACTIVATED: list[tuple[str, str]] = []


def deactivated_districts() -> list[tuple[str, str]]:
    """(name, reason) for districts skipped via `active: false` on the last load."""
    return list(_DEACTIVATED)


def load_districts(
    regions: tuple[str, ...] = TARGET_REGIONS,
    include_excluded: bool = False,
) -> list[dict]:
    """Return district config dicts for the requested regions.

    Each returned dict is a *copy* of the registry entry with a ``"name"`` key
    populated from the registry's mapping key, which is exactly the shape
    ``scrapers.registry.get_scraper`` expects.

    Entries missing a usable ``url`` are skipped with a warning rather than
    being handed to a scraper that would immediately raise ``KeyError``.
    Names in :data:`EXCLUDED_DISTRICTS` (the charter networks) are skipped
    unless ``include_excluded`` is true. Ordering follows ``regions`` first,
    then registry order within a region, so the run is reproducible and the
    digest's region order is stable.
    """
    _DEACTIVATED.clear()
    registry = _load_yaml_safely(DISTRICT_REGISTRY_PATH)
    all_districts = registry.get("districts") or {}
    if not isinstance(all_districts, dict):
        logger.error(
            "district_registry.yaml 'districts' key is not a mapping — no districts loaded."
        )
        return []

    # Normalize the requested regions once: accept a single string as a
    # convenience, and compare case-insensitively so "denver metro" works.
    if isinstance(regions, str):
        regions = (regions,)
    wanted = {str(r).strip().casefold(): str(r).strip() for r in (regions or ())}

    # Bucket by region so we can emit in the caller's requested region order.
    by_region: dict[str, list[dict]] = {key: [] for key in wanted}

    for name, entry in all_districts.items():
        if not isinstance(entry, dict):
            logger.warning("Registry entry %r is not a mapping — skipped.", name)
            continue

        region_key = str(entry.get("region", "")).strip().casefold()
        if wanted and region_key not in wanted:
            continue

        # Honour the registry's own `active: false`. Jeffco carries it today
        # with a dated reason: its job board is deliberately offline
        # 2026-12-01..15 while the district migrates PeopleSoft -> Workday.
        # Ignoring the flag meant sweeping a district we had already
        # established was down, spending the time, and reporting it as a
        # failure on every single run — training the reader to skim past
        # failures, which is the opposite of what the status block is for.
        # Skipped-on-purpose is surfaced (see `deactivated_districts`) rather
        # than hidden, so it never becomes a silent gap in coverage.
        if entry.get("active") is False:
            reason = str(entry.get("notes") or "").strip()
            logger.info(
                "Skipping %r — registry has active: false.%s",
                name,
                f" Reason: {reason[:160]}" if reason else "",
            )
            _DEACTIVATED.append((str(name).strip(), reason))
            continue

        if not include_excluded and str(name).strip() in EXCLUDED_DISTRICTS:
            logger.info(
                "Skipping %r — in EXCLUDED_DISTRICTS (charter network). "
                "Pass --include-charters to sweep it anyway.",
                name,
            )
            continue

        url = str(entry.get("url") or "").strip()
        if not url:
            logger.warning(
                "District %r has no URL in the registry — skipped (cannot scrape).",
                name,
            )
            continue

        district = dict(entry)
        district["name"] = str(name).strip()
        district["url"] = url
        # Default the scraper type the same way scrapers.registry would, so a
        # registry entry without one is explicit in the log rather than silent.
        if not district.get("scraper"):
            logger.warning(
                "District %r has no scraper type — defaulting to generic_html.",
                name,
            )
            district["scraper"] = "generic_html"

        by_region.setdefault(region_key, []).append(district)

    ordered: list[dict] = []
    for region_key in wanted:
        ordered.extend(by_region.get(region_key, []))
    # Any region that was requested but is entirely absent from the registry is
    # worth shouting about — it usually means a region got renamed upstream.
    for region_key, original in wanted.items():
        if not by_region.get(region_key):
            logger.warning(
                "No districts found for requested region %r — check district_registry.yaml.",
                original,
            )

    logger.info(
        "Loaded %d districts across %d requested region(s).", len(ordered), len(wanted)
    )
    return ordered


@functools.lru_cache(maxsize=1)
def _scraper_config() -> dict:
    """The parsed ``scraper_config.yaml``, read once per process.

    Both loaders below read the same file; caching the parse keeps a run
    to one disk read. The loaders still build fresh dicts on every call,
    so callers can mutate the result freely.
    """
    return _load_yaml_safely(SCRAPER_CONFIG_PATH)


def _scraping_settings_from(config: dict) -> dict:
    """Build the per-request settings dict from a parsed scraper config."""
    scraper_section = config.get("scraper") or {}
    request = scraper_section.get("request") if isinstance(scraper_section, dict) else None
    if not isinstance(request, dict):
        logger.warning(
            "scraper.request missing from scraper_config.yaml — using built-in defaults."
        )
        request = {}

    def _num(key: str, default: float) -> float:
        """Coerce a YAML value to a number, falling back on junk input."""
        raw = request.get(key, default)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            logger.warning(
                "scraper.request.%s is not numeric (%r) — using %s.", key, raw, default
            )
            return default
        # A zero or negative timeout would hang or fail instantly; a negative
        # delay would blow up time.sleep. Clamp to the default instead.
        if value <= 0:
            logger.warning(
                "scraper.request.%s is non-positive (%r) — using %s.", key, raw, default
            )
            return default
        return value

    delay = _num("delay_seconds", _FALLBACK_REQUEST_SETTINGS["delay_seconds"])
    timeout = _num("timeout_seconds", _FALLBACK_REQUEST_SETTINGS["timeout_seconds"])
    retries = int(_num("max_retries", _FALLBACK_REQUEST_SETTINGS["max_retries"]))

    return {
        # Canonical keys read by BaseScraper.
        "request_delay_seconds": delay,
        "request_timeout_seconds": timeout,
        "max_retries": retries,
        # Alias spellings, kept in sync on purpose (see docstring).
        "request_delay": delay,
        "timeout": timeout,
    }


def load_scraping_settings() -> dict:
    """Return the per-request settings dict that scrapers are constructed with.

    ``BaseScraper.__init__`` reads ``request_delay_seconds``,
    ``request_timeout_seconds`` and ``max_retries``. The short aliases
    (``request_delay``, ``timeout``) are included too because they appear in
    other call sites in this repo and in the sweep's own contract; populating
    both spellings means a key-name drift degrades to "the other spelling is
    still right" instead of silently falling back to hardcoded defaults.
    """
    return _scraping_settings_from(_scraper_config())


def _district_timeout_from(config: dict) -> float:
    """Per-district hard wall-clock timeout, from a parsed scraper config."""
    scraper_section = config.get("scraper") or {}
    raw = (
        scraper_section.get("district_timeout_seconds")
        if isinstance(scraper_section, dict)
        else None
    )
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return float(FALLBACK_DISTRICT_TIMEOUT_SECONDS)
    return value if value > 0 else float(FALLBACK_DISTRICT_TIMEOUT_SECONDS)


def load_district_timeout_seconds() -> float:
    """Per-district hard wall-clock timeout, from ``scraper_config.yaml``."""
    return _district_timeout_from(_scraper_config())


def warn_if_unmerged_additions() -> str | None:
    """Return a human-readable warning if an unmerged registry file exists.

    The Illinois K-8 districts arrive in ``config/chicago_k8_additions.yaml``
    and are merged into the main registry by hand. If that file exists and
    contains districts that are *not* in the registry, the sweep would quietly
    skip them — which is exactly the kind of silent gap this project is
    paranoid about. Returns ``None`` when there is nothing to say.
    """
    if not PENDING_ADDITIONS_PATH.exists():
        return None

    pending = (_load_yaml_safely(PENDING_ADDITIONS_PATH).get("districts") or {})
    if not isinstance(pending, dict) or not pending:
        return None

    registry = (_load_yaml_safely(DISTRICT_REGISTRY_PATH).get("districts") or {})
    registry_names = set(registry) if isinstance(registry, dict) else set()
    missing = sorted(name for name in pending if name not in registry_names)
    if not missing:
        return None

    return (
        f"{len(missing)} district(s) in {PENDING_ADDITIONS_PATH.name} are not yet "
        f"merged into district_registry.yaml and were NOT swept: "
        + ", ".join(missing[:10])
        + ("..." if len(missing) > 10 else "")
    )
