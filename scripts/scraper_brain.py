"""ScraperBrain: LLM pre-download filter + post-confirm metadata extractor.

Uses Gemini to classify URLs/titles before downloading (saves bandwidth) and
extracts structured metadata from confirmed salary/CBA documents.

Hash-based SQLite cache so no URL or file is processed twice.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
from pathlib import Path

logger = logging.getLogger(__name__)

_SCRAPER_BRAIN_CACHE = Path.home() / ".oneboard_cache" / "scraper_brain.db"


class ScraperBrain:
    """LLM pre-download filter + post-confirm metadata extractor for salary PDFs."""

    def __init__(self, cache_path: Path | None = None):
        self._cache_path = cache_path or _SCRAPER_BRAIN_CACHE
        self._cache_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _init_db(self):
        with sqlite3.connect(self._cache_path) as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS cache (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )"""
            )

    def _get_cache(self, key: str) -> str | None:
        try:
            with sqlite3.connect(self._cache_path) as conn:
                row = conn.execute(
                    "SELECT value FROM cache WHERE key = ?", (key,)
                ).fetchone()
            return row[0] if row else None
        except Exception:
            return None

    def _set_cache(self, key: str, value: str):
        try:
            with sqlite3.connect(self._cache_path) as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO cache (key, value) VALUES (?, ?)",
                    (key, value),
                )
        except Exception as exc:
            logger.debug("ScraperBrain cache write failed: %s", exc)

    def should_download(self, url: str, title: str) -> str:
        """Returns 'YES', 'NO', or 'MAYBE'. Returns 'YES' if API unavailable (fail-open)."""
        api_key = os.environ.get("GOOGLE_API_KEY", "")
        if not api_key:
            return "YES"

        cache_key = "url:" + hashlib.sha256(url.encode()).hexdigest()
        cached = self._get_cache(cache_key)
        if cached in ("YES", "NO", "MAYBE"):
            logger.debug("ScraperBrain cache hit for %s: %s", url[:60], cached)
            return cached

        try:
            from google import genai
            from google.genai import types

            client = genai.Client(api_key=api_key)
            prompt = (
                f"URL: {url}\nTitle: {title}\n\n"
                "Is this URL and title likely a K-12 teacher salary schedule or "
                "collective bargaining agreement (CBA)? "
                "Answer with exactly one word: YES, NO, or MAYBE."
            )
            resp = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=prompt,
                config=types.GenerateContentConfig(
                    thinking_config=types.ThinkingConfig(thinking_budget=0)
                ),
            )
            answer = resp.text.strip().upper().split()[0] if resp.text else "YES"
            if answer not in ("YES", "NO", "MAYBE"):
                answer = "YES"
            self._set_cache(cache_key, answer)
            logger.debug("ScraperBrain should_download %s → %s", url[:60], answer)
            return answer
        except Exception as exc:
            logger.debug("ScraperBrain should_download error: %s", exc)
            return "YES"

    def verify_maybe(self, pdf_bytes: bytes) -> bool:
        """Extract first 2 pages as text, ask Gemini if it's a salary/CBA doc."""
        api_key = os.environ.get("GOOGLE_API_KEY", "")
        if not api_key:
            return True

        try:
            import io

            text = ""
            try:
                import PyPDF2
                reader = PyPDF2.PdfReader(io.BytesIO(pdf_bytes))
                text = "\n".join(
                    (p.extract_text() or "") for p in reader.pages[:2]
                )
            except Exception:
                try:
                    from pdfminer.high_level import extract_text_to_fp
                    from pdfminer.layout import LAParams
                    out = io.StringIO()
                    extract_text_to_fp(
                        io.BytesIO(pdf_bytes), out,
                        laparams=LAParams(), maxpages=2,
                    )
                    text = out.getvalue()
                except Exception:
                    return True  # Can't parse → assume OK

            if not text.strip():
                return True

            from google import genai
            from google.genai import types

            client = genai.Client(api_key=api_key)
            prompt = (
                "First 2 pages of a PDF document:\n\n"
                f"{text[:3000]}\n\n"
                "Is this a K-12 teacher salary schedule or collective bargaining agreement? "
                "Answer with exactly one word: YES or NO."
            )
            resp = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=prompt,
                config=types.GenerateContentConfig(
                    thinking_config=types.ThinkingConfig(thinking_budget=0)
                ),
            )
            answer = resp.text.strip().upper().split()[0] if resp.text else "YES"
            logger.debug("ScraperBrain verify_maybe → %s", answer)
            return answer == "YES"
        except Exception as exc:
            logger.debug("ScraperBrain verify_maybe error: %s", exc)
            return True

    def extract_metadata(self, pdf_bytes: bytes) -> dict:
        """Extract document_type, start_year, end_year, is_ratified from confirmed PDF."""
        api_key = os.environ.get("GOOGLE_API_KEY", "")
        if not api_key:
            return {}

        cache_key = "meta:" + hashlib.sha256(pdf_bytes).hexdigest()
        cached = self._get_cache(cache_key)
        if cached:
            try:
                return json.loads(cached)
            except Exception:
                pass

        try:
            import io

            text = ""
            try:
                import PyPDF2
                reader = PyPDF2.PdfReader(io.BytesIO(pdf_bytes))
                text = "\n".join(
                    (p.extract_text() or "") for p in reader.pages[:3]
                )
            except Exception:
                try:
                    from pdfminer.high_level import extract_text_to_fp
                    from pdfminer.layout import LAParams
                    out = io.StringIO()
                    extract_text_to_fp(
                        io.BytesIO(pdf_bytes), out,
                        laparams=LAParams(), maxpages=3,
                    )
                    text = out.getvalue()
                except Exception:
                    return {}

            if not text.strip():
                return {}

            from google import genai
            from google.genai import types

            client = genai.Client(api_key=api_key)
            prompt = (
                "Extract metadata from this salary/CBA document. "
                "Return ONLY a JSON object with these fields:\n"
                "- document_type: 'salary_schedule', 'cba', or 'combined'\n"
                "- start_year: integer (e.g. 2024)\n"
                "- end_year: integer (e.g. 2025) or null\n"
                "- is_ratified: true, false, or null (unknown)\n\n"
                f"Document text:\n{text[:4000]}\n\nJSON:"
            )
            resp = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=prompt,
                config=types.GenerateContentConfig(
                    thinking_config=types.ThinkingConfig(thinking_budget=0)
                ),
            )
            raw = (resp.text or "").strip()
            if raw.startswith("```"):
                raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0]
            meta = json.loads(raw)
            self._set_cache(cache_key, json.dumps(meta))
            logger.debug("ScraperBrain extract_metadata → %s", meta)
            return meta
        except Exception as exc:
            logger.debug("ScraperBrain extract_metadata error: %s", exc)
            return {}
