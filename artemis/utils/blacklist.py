"""Artemis URL blacklist — persists URLs that have failed repeatedly.

URLs that return 404 or 403 on every attempt are blacklisted so Artemis
stops retrying them on future runs.  The blacklist is a simple text file
(one URL per line) stored alongside the manifest in the vault root.

Thread-safe: multiple workers can read/write concurrently.
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path

logger = logging.getLogger("artemis")

_BLACKLIST_FILENAME = "blacklist.txt"


class Blacklist:
    def __init__(self, vault_root: Path):
        self.path = vault_root / _BLACKLIST_FILENAME
        self._lock = threading.Lock()
        self._urls: set[str] = set()
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                for line in f:
                    url = line.strip()
                    if url and not url.startswith("#"):
                        self._urls.add(url)
            logger.info("Blacklist loaded: %d URLs", len(self._urls))
        except Exception as exc:
            logger.warning("Could not load blacklist: %s", exc)

    def is_blacklisted(self, url: str) -> bool:
        with self._lock:
            return url in self._urls

    def add(self, url: str) -> None:
        with self._lock:
            if url in self._urls:
                return
            self._urls.add(url)
            try:
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(url + "\n")
            except Exception as exc:
                logger.warning("Could not write to blacklist: %s", exc)

    def __len__(self) -> int:
        with self._lock:
            return len(self._urls)
