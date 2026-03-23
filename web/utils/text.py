"""Text processing utilities extracted from web/app.py.

Pure functions — no database or app dependencies.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

_JS_JUNK_RE = re.compile(r"'\);\s*document\.write\('", re.IGNORECASE)

# Small words that stay lowercase in title case (unless first/last word)
_TITLE_SMALL_WORDS = {
    "a", "an", "the", "and", "but", "or", "nor", "for", "in", "on",
    "at", "to", "of", "by", "as", "is", "if", "vs",
}

# Common short words that happen to be all-caps in ALL CAPS text but aren't acronyms
_TITLE_NOT_ACRONYMS = {
    "math", "east", "west", "north", "south", "park", "high", "arts",
    "city", "hill", "lake", "view", "peak", "mesa", "fork", "rock",
    "tree", "pine", "oak", "elk", "bear", "deer", "fox", "hawk",
    "new", "old", "red", "blue", "gold", "camp", "fort", "bay",
    "day", "year", "fall", "rise", "star", "sun", "moon", "wind",
    "gate", "dale", "vale", "glen", "wood", "land", "sand", "creek",
    "best", "head", "lead", "main", "full", "part", "long", "free",
    "dual", "aide", "dean", "tech", "test", "core", "base", "fine",
    "open", "late", "life", "home", "work", "team", "data", "next",
}


def _title_case(text: str) -> str:
    """Convert text to proper title case, keeping small words lowercase.

    Handles parenthetical text like ``(K-5)`` by preserving uppercase after
    an opening parenthesis, and strips the leading ``(`` when checking the
    small-words set so ``(the`` is still lowercased.
    """
    words = text.split()
    result = []
    for i, word in enumerate(words):
        # For small-word check, strip a leading paren
        check = word.lstrip("(").lower()
        if i == 0 or i == len(words) - 1 or check not in _TITLE_SMALL_WORDS:
            # If word starts with '(' keep the paren and capitalize the rest
            if word.startswith("("):
                inner = word[1:]
                # Keep fully-uppercase parenthetical tokens like K-5, II, etc.
                if inner.isupper() or re.match(r'^[A-Z0-9][-A-Z0-9]*\)?$', inner):
                    result.append(word.upper())
                else:
                    result.append("(" + inner.capitalize())
            else:
                # Preserve short all-caps words that look like acronyms (ECC, STEM, IB, PK)
                # but not common English words (MATH, EAST, PARK, HIGH, etc.)
                if (word.isupper() and 2 <= len(word) <= 4 and word.isalpha()
                        and word.lower() not in _TITLE_NOT_ACRONYMS
                        and word.lower() not in _TITLE_SMALL_WORDS):
                    result.append(word)
                # Preserve acronym-number combos like ECE-8, PK-5, K-12
                elif re.match(r'^[A-Z]{1,4}[-][A-Z0-9]+$', word):
                    result.append(word)
                else:
                    result.append(word.capitalize())
        else:
            if word.startswith("("):
                result.append("(" + check)
            else:
                result.append(check)
    return " ".join(result)


def _normalize_location(loc: str) -> str:
    """Normalize location casing per segment (split on ' - ' or ', ').

    Handles mixed strings like 'MICHAEL E. CAPUANO ECC - Somerville, Massachusetts'
    by title-casing only the segments that are mostly uppercase.
    """
    if not loc or len(loc) <= 2:
        return loc
    # Split on ' - ' first (school - city pattern), then normalize each part
    parts = loc.split(" - ")
    normalized = []
    for part in parts:
        part = part.strip()
        alpha = [c for c in part if c.isalpha()]
        if alpha and sum(1 for c in alpha if c.isupper()) / len(alpha) > 0.5:
            normalized.append(_title_case(part))
        else:
            normalized.append(part)
    return " - ".join(normalized)


def _clean_title(title: str) -> str:
    """Strip JavaScript document.write() artifacts and normalize casing."""
    if not title:
        return title
    cleaned = _JS_JUNK_RE.sub(" ", title)
    # Also strip HTML entity leftovers and control chars
    cleaned = cleaned.replace("\r", "").replace("\n", " ")
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    # Normalize ALL CAPS (or mostly-caps) titles to title case
    alpha = [c for c in cleaned if c.isalpha()]
    if alpha and sum(1 for c in alpha if c.isupper()) / len(alpha) > 0.5:
        cleaned = _title_case(cleaned)
    return cleaned

_DATE_FORMATS = [
    "%Y-%m-%d",             # 2026-01-15
    "%Y-%m-%dT%H:%M:%S",   # 2026-01-15T08:00:00
    "%m/%d/%Y",             # 01/15/2026
    "%m/%d/%y",             # 01/15/26
    "%B %d, %Y",            # January 15, 2026
    "%b %d, %Y",            # Jan 15, 2026
    "%B %d %Y",             # January 15 2026
    "%b %d %Y",             # Jan 15 2026
    "%d-%b-%Y",             # 15-Jan-2026
]


def _validate_date(date_str: str | None) -> str | None:
    """Return date_str if it's a plausible job posting date, else None.

    Rejects dates older than 1 year or in the future (> 7 days).
    """
    if not date_str:
        return None
    # Strip timezone suffixes, milliseconds, and extra whitespace
    cleaned = date_str.strip().split("+")[0].split("Z")[0].strip()
    cleaned = re.sub(r'\.\d+$', '', cleaned)
    dt = None
    # Try ISO format first
    try:
        dt = datetime.fromisoformat(cleaned)
    except (ValueError, TypeError):
        pass
    if dt is None:
        for fmt in _DATE_FORMATS:
            try:
                dt = datetime.strptime(cleaned, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return None
    now = datetime.now(timezone.utc)
    dt_aware = dt.replace(tzinfo=timezone.utc)
    # Reject dates older than 1 year
    if dt_aware < now - timedelta(days=365):
        return None
    # Reject dates more than 7 days in the future
    if dt_aware > now + timedelta(days=7):
        return None
    return date_str



def _serialize_row(row: dict) -> dict:
    """Convert datetime objects to ISO strings for JSON serialization."""
    out = {}
    for k, v in row.items():
        if isinstance(v, datetime):
            out[k] = v.isoformat()
        elif k == "title" and isinstance(v, str):
            out[k] = _clean_title(v)
        elif k == "location" and isinstance(v, str) and len(v) > 2:
            out[k] = _normalize_location(v)
        elif k == "posted_date":
            out[k] = _validate_date(v) if isinstance(v, str) else v
        else:
            out[k] = v
    return out

def _serialize_rows(rows: list[dict]) -> list[dict]:
    return [_serialize_row(r) for r in rows]
