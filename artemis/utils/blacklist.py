"""Artemis URL blacklist — persists URLs that have failed repeatedly.

URLs that return 404 or 403 on every attempt are blacklisted so Artemis
stops retrying them on future runs.  The blacklist is a TSV file stored
alongside the manifest in the vault root.

Format (one entry per line):
  URL\tSTATUS_CODE\tTIMESTAMP
Legacy lines (plain URL, no tabs) are treated as never-expiring.

Thread-safe: multiple workers can read/write concurrently.
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from artemis.config import BLACKLIST_TTL_DAYS

logger = logging.getLogger("artemis")

_BLACKLIST_FILENAME = "blacklist.txt"
_TTL_SECONDS = BLACKLIST_TTL_DAYS * 86400


class Blacklist:
    def __init__(self, vault_root: Path):
        self.path = vault_root / _BLACKLIST_FILENAME
        self._lock = threading.Lock()
        # url -> (status_code, timestamp)  — timestamp=0 means legacy/never-expire
        self._entries: dict[str, tuple[int, float]] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    parts = line.split("\t")
                    url = parts[0]
                    if len(parts) >= 3:
                        try:
                            status = int(parts[1])
                            ts = float(parts[2])
                        except (ValueError, IndexError):
                            status, ts = 0, 0.0
                    else:
                        # Legacy format — plain URL, never expires
                        status, ts = 0, 0.0
                    self._entries[url] = (status, ts)
            logger.info("Blacklist loaded: %d URLs", len(self._entries))
        except Exception as exc:
            logger.warning("Could not load blacklist: %s", exc)

    def is_blacklisted(self, url: str) -> bool:
        with self._lock:
            entry = self._entries.get(url)
            if entry is None:
                return False
            _status, ts = entry
            # Legacy entries (ts=0) never expire
            if ts == 0.0:
                return True
            # Check TTL — expired entries are removed lazily
            if time.time() - ts > _TTL_SECONDS:
                del self._entries[url]
                return False
            return True

    def add(self, url: str, status_code: int = 0) -> None:
        with self._lock:
            if url in self._entries:
                return
            ts = time.time()
            self._entries[url] = (status_code, ts)
            try:
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(f"{url}\t{status_code}\t{ts}\n")
            except Exception as exc:
                logger.warning("Could not write to blacklist: %s", exc)

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)
