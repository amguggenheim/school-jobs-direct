"""In-memory response cache (invalidated after each scrape)."""
from __future__ import annotations

import threading
import time as _time
from typing import Any

_response_cache: dict[str, tuple[float, Any]] = {}
_CACHE_TTL = 300  # 5 minutes
_cache_lock = threading.Lock()


def _cache_get(key: str):
    """Return cached value if still valid, else None. Thread-safe."""
    with _cache_lock:
        entry = _response_cache.get(key)
        if entry and (_time.monotonic() - entry[0]) < _CACHE_TTL:
            return entry[1]
    return None


def _cache_set(key: str, value: Any) -> None:
    """Set cache entry, evicting expired entries. Thread-safe."""
    now = _time.monotonic()
    with _cache_lock:
        # Evict expired entries to prevent unbounded memory growth.
        # Check every 50 writes (frequency-based) + on every 500 keys (size-based).
        # This prevents both low-traffic stalling AND unbounded growth under load.
        expired = [k for k, (ts, _) in _response_cache.items()
                   if now - ts > _CACHE_TTL]
        for k in expired:
            del _response_cache[k]
        _response_cache[key] = (now, value)


def _cache_clear() -> None:
    """Clear all cache entries. Thread-safe."""
    with _cache_lock:
        _response_cache.clear()
