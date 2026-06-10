"""Artemis manifest — thread-safe CSV reader/writer for the download log.

Manifest columns:
  district, source, url, filename, download_date, file_size_bytes, sha256_hash
  scorer_version, final_score, url_tier_score, rich_tier_score, kill_gate_penalty
  effective_date, amendment_date, union_name, negotiation_date, school_year,
  document_type, has_stipends, has_lanes, is_draft

Deduplication keys:
  1. URL  — skip if same URL already recorded (avoid re-downloading same link)
  2. (district, sha256_hash) — skip if same file already saved for this district
     from a different source (boarddocs vs google vs wayback same PDF)
"""
from __future__ import annotations

import csv
import hashlib
import threading
from datetime import date
from pathlib import Path
from typing import Optional

_FIELDNAMES = [
    "district", "source", "url", "filename",
    "download_date", "file_size_bytes", "sha256_hash",
    "scorer_version", "final_score", "url_tier_score", "rich_tier_score", "kill_gate_penalty",
    "effective_date", "amendment_date", "union_name", "negotiation_date", "school_year",
    "document_type", "has_stipends", "has_lanes", "is_draft",
]


class Manifest:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._urls: set[str] = set()
        self._hashes: dict[str, set[str]] = {}  # district → set of hashes
        self._load()

    # ------------------------------------------------------------------ load

    def _load(self) -> None:
        if not self.path.exists():
            with open(self.path, "w", newline="", encoding="utf-8") as f:
                csv.DictWriter(f, fieldnames=_FIELDNAMES).writeheader()
            return

        with open(self.path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                url = row.get("url", "").strip()
                if not url:
                    continue  # skip malformed rows entirely — no URL, no hash load
                self._urls.add(url)
                district = row.get("district", "").strip()
                h = row.get("sha256_hash", "").strip()
                if district and h:
                    self._hashes.setdefault(district, set()).add(h)

    # ---------------------------------------------------------------- check

    def already_have_url(self, url: str) -> bool:
        with self._lock:
            return url in self._urls

    def already_have_hash(self, district: str, sha256: str) -> bool:
        with self._lock:
            return sha256 in self._hashes.get(district, set())

    def skip_url(self, url: str) -> None:
        """Mark a URL as seen in-memory without persisting to CSV.

        Used for hash-duplicate URLs — prevents re-checking in this run
        without writing a phantom manifest row that points to no file on disk.
        """
        with self._lock:
            self._urls.add(url)

    # ---------------------------------------------------------------- append

    def record(
        self,
        district: str,
        source: str,
        url: str,
        filename: str,
        file_size_bytes: int,
        sha256_hash: str,
        scorer_version: str = "v3",
        final_score: int = 0,
        url_tier_score: int = 0,
        rich_tier_score: int = 0,
        kill_gate_penalty: int = 0,
        effective_date: str = "",
        amendment_date: str = "",
        union_name: str = "",
        negotiation_date: str = "",
        school_year: str = "",
        document_type: str = "",
        has_stipends: bool = False,
        has_lanes: bool = False,
        is_draft: bool = False,
    ) -> None:
        with self._lock:
            row = {
                "district": district,
                "source": source,
                "url": url,
                "filename": filename,
                "download_date": date.today().isoformat(),
                "file_size_bytes": file_size_bytes,
                "sha256_hash": sha256_hash,
                "scorer_version": scorer_version,
                "final_score": final_score,
                "url_tier_score": url_tier_score,
                "rich_tier_score": rich_tier_score,
                "kill_gate_penalty": kill_gate_penalty,
                "effective_date": effective_date,
                "amendment_date": amendment_date,
                "union_name": union_name,
                "negotiation_date": negotiation_date,
                "school_year": school_year,
                "document_type": document_type,
                "has_stipends": str(has_stipends),
                "has_lanes": str(has_lanes),
                "is_draft": str(is_draft),
            }
            with open(self.path, "a", newline="", encoding="utf-8") as f:
                csv.DictWriter(f, fieldnames=_FIELDNAMES).writerow(row)
            self._urls.add(url)
            self._hashes.setdefault(district, set()).add(sha256_hash)
