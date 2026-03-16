"""In-memory response cache (invalidated after each scrape)."""
from __future__ import annotations

import time as _time
from typing import Any

_response_cache: dict[str, tuple[float, Any]] = {}
_CACHE_TTL = 300  # 5 minutes

def _cache_get(key: str):
    """Return cached value if still valid, else None."""
    entry = _response_cache.get(key)
    if entry and (_time.monotonic() - entry[0]) < _CACHE_TTL:
        return entry[1]
    return None

def _cache_set(key: str, value: Any) -> None:
    # Evict expired entries to prevent unbounded memory growth
    now = _time.monotonic()
    if len(_response_cache) > 50:
        expired = [k for k, (ts, _) in _response_cache.items() if now - ts > _CACHE_TTL]
        for k in expired:
            del _response_cache[k]
    _response_cache[key] = (now, value)

def _cache_clear() -> None:
    _response_cache.clear()
