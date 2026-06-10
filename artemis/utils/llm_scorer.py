"""Artemis LLM Scoring Sidecar — Gemini Flash copilot for borderline candidates.

When a candidate scores between LLM_FLOOR and MIN_DOWNLOAD_SCORE (the "gray
zone"), the LLM gets a shot at promoting it. This catches:
  - CBAs with unusual names ("Professional Negotiation Agreement")
  - Salary docs on opaque URLs (DisplayFile.aspx with good title context)
  - False negatives from kill-switch collisions ("Classified Staff Salary")

Cost: ~$0.001 per candidate (Gemini 2.5 Flash), 5-30 borderline candidates
per district = $0.005-$0.03 per district run.

The sidecar is OPTIONAL — requires GEMINI_API_KEY (or GOOGLE_API_KEY as fallback).
If unavailable or if the LLM call fails, candidates stay rejected. No false
promotions on failure.
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Optional

logger = logging.getLogger("artemis")

# Gray zone: candidates scoring in this range get LLM review.
# Below LLM_FLOOR = obvious noise. Above MIN_DOWNLOAD_SCORE = already approved.
LLM_FLOOR = 150

# Batch size — send multiple candidates in one prompt to reduce API calls
_BATCH_SIZE = 10

# Rate limit between LLM calls
_LLM_DELAY = 0.5

# Per-run safety cap on borderline candidates sent to the LLM. If a district
# dump exceeds this, something is wrong upstream (scorer too lenient, site
# returning garbage). Better to cap the blast radius than rely solely on the
# monthly budget to catch it. 50 batches × 10 = 500 candidates × ~$0.001 =
# ~$0.50 worst case per district per run.
_MAX_CANDIDATES_PER_RUN = 500

_SYSTEM_PROMPT = """You are a document relevance classifier for a K-12 school district salary data project.

You will receive a list of candidate documents (URL, title, snippet) found on school district websites.
Your job: determine which ones are ACTUALLY salary schedules, collective bargaining agreements (CBAs),
or compensation documents for certified/licensed teachers.

KEEP these:
- Teacher/certified/licensed staff salary schedules
- Collective bargaining agreements (CBAs), negotiated agreements, master agreements
- Compensation plans, pay schedules, step-and-lane tables
- Stipend schedules for teachers
- Documents with unusual names that ARE salary/CBA docs (e.g. "Professional Negotiation Agreement")

REJECT these:
- Bell schedules, event schedules, game schedules
- Handbooks, newsletters, calendars, yearbooks
- Job descriptions, applications, referral forms
- Bus schedules, facility rental schedules, fee schedules
- Classified/non-certified staff docs (custodians, bus drivers, etc.)
- Board meeting minutes, agendas (unless they contain embedded salary tables)
- Workers compensation, insurance documents
- Supply lists, textbook lists, curriculum documents

Respond with ONLY a JSON array. For each candidate, return:
{"index": <0-based index>, "keep": true/false, "reason": "<10 words max>", "metadata": {<metadata fields if keep=true>}}

For kept documents, extract metadata where present:
- effective_date: exact text like "Effective July 1, 2025" or null
- amendment_date: exact text like "Amended March 15, 2025" or null
- union_name: name of the teachers union (if a CBA)
- negotiation_date: when negotiated (year range or date)
- school_year: school year like "2025-2026" or null
- document_type: "Salary Schedule", "CBA", "Side Letter", "Stipend Schedule", or null
- has_stipends: boolean
- has_lanes: boolean (education/degree lanes)
- is_draft: boolean"""


def _build_prompt(candidates: list[dict], district: str) -> str:
    """Build the user prompt with candidate details."""
    lines = [f"District: {district}\n\nCandidates:\n"]
    for i, c in enumerate(candidates):
        url = c.get("url", "")
        title = c.get("title", "")
        snippet = c.get("snippet", "")
        pdf_text = c.get("_first_page_text", "")
        lines.append(f"[{i}] URL: {url[:120]}")
        if title:
            lines.append(f"    Title: {title[:100]}")
        if snippet:
            lines.append(f"    Snippet: {snippet[:150]}")
        if pdf_text:
            lines.append(f"    PDF First Page: {pdf_text[:300]}")
        lines.append("")
    return "\n".join(lines)


def _call_gemini(prompt: str) -> Optional[str]:
    """Call Gemini Flash and return the text response."""
    try:
        from google import genai
    except ImportError:
        logger.debug("google-genai not installed — LLM scorer disabled")
        return None

    api_key = os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        return None

    try:
        from web.services import gemini_budget
    except ImportError:
        gemini_budget = None  # Artemis can be run standalone without web stack

    if gemini_budget is not None and not gemini_budget.allow():
        logger.info("Gemini monthly cap reached — LLM scorer skipped")
        return None

    try:
        client = genai.Client(api_key=api_key)
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=[
                {"role": "user", "parts": [{"text": _SYSTEM_PROMPT + "\n\n" + prompt}]},
            ],
        )
        if gemini_budget is not None:
            gemini_budget.record(response, model="gemini-2.5-flash")
        return response.text
    except Exception as exc:
        logger.warning("LLM scorer Gemini call failed: %s", exc)
        return None


def _parse_response(text: str, batch_size: int) -> dict[int, tuple[bool, str, dict]]:
    """Parse the LLM response into {index: (keep, reason, metadata)}.

    metadata is a dict with keys: effective_date, amendment_date, union_name,
    negotiation_date, school_year, document_type, has_stipends, has_lanes, is_draft
    """
    results: dict[int, tuple[bool, str, dict]] = {}
    try:
        # Strip markdown code fences if present
        cleaned = text.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.split("\n", 1)[1] if "\n" in cleaned else cleaned[3:]
            if cleaned.endswith("```"):
                cleaned = cleaned[:-3]
            cleaned = cleaned.strip()

        items = json.loads(cleaned)
        if not isinstance(items, list):
            return results
        for item in items:
            if not isinstance(item, dict):
                continue
            idx = item.get("index")
            keep = item.get("keep", False)
            reason = str(item.get("reason", ""))[:50]
            metadata = item.get("metadata", {})
            if not isinstance(metadata, dict):
                metadata = {}
            if isinstance(idx, int) and 0 <= idx < batch_size:
                results[idx] = (bool(keep), reason, metadata)
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        logger.debug("LLM scorer parse error: %s — response: %s", exc, text[:200])
    return results


def _enrich_with_pdf_text(candidates: list[tuple[int, dict]]) -> None:
    """For PDF candidates, fetch first page text and attach as _first_page_text.

    This gives the LLM actual document content to evaluate, not just URL/title.
    Quick HEAD + partial GET — downloads only first ~50KB to extract page 1.
    Modifies candidates in place. Uses streaming to avoid loading large files.
    """
    import io
    import requests as _req

    from pypdf import PdfReader

    for _, cand in candidates:
        url = cand.get("url", "")
        if not url.lower().rstrip("/").endswith(".pdf"):
            continue
        try:
            resp = _req.get(url, timeout=(5, 10), stream=True,
                           headers={"Range": "bytes=0-51200",
                                    "User-Agent": "Mozilla/5.0"})
            if resp.status_code not in (200, 206):
                resp.close()
                continue
            # Stream body instead of loading entire response into memory
            data = bytearray()
            for chunk in resp.iter_content(chunk_size=8192):
                if chunk:
                    data.extend(chunk)
            resp.close()
            if not bytes(data[:4]) == b"%PDF":
                del data
                continue
            reader = PdfReader(io.BytesIO(bytes(data)))
            del data  # free the buffer immediately
            if reader.pages:
                text = (reader.pages[0].extract_text() or "").strip()
                if len(text) > 20:
                    cand["_first_page_text"] = text[:500]
            del reader
        except Exception:
            pass  # non-fatal — LLM still has URL/title/snippet


def review_borderline(
    candidates: list[tuple[int, dict]],
    district: str,
    min_score: int,
) -> list[tuple[int, dict]]:
    """Review borderline candidates via Gemini Flash and return promoted ones.

    Args:
        candidates: list of (score, candidate_dict) that scored in [LLM_FLOOR, min_score)
        district: district name for context
        min_score: the MIN_DOWNLOAD_SCORE threshold

    Returns:
        list of (promoted_score, candidate_dict) for candidates the LLM approved.
        promoted_score = min_score (just enough to pass the gate).
    """
    if not candidates:
        return []

    if len(candidates) > _MAX_CANDIDATES_PER_RUN:
        logger.warning(
            "[%s] LLM scorer: %d borderline candidates exceeds per-run cap of %d — "
            "truncating. This usually means the scorer is too lenient or the site "
            "returned junk; investigate rather than raising the cap.",
            district, len(candidates), _MAX_CANDIDATES_PER_RUN,
        )
        candidates = candidates[:_MAX_CANDIDATES_PER_RUN]

    api_key = os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        logger.debug("[%s] LLM scorer: no GOOGLE_API_KEY/GEMINI_API_KEY — skipping", district)
        return []

    # Hard budget gate: if the monthly cap is already blown, skip the entire
    # review (including the expensive PDF first-page fetch below). Without this
    # guard we'd download ~50KB per PDF candidate before discovering every
    # _call_gemini() returns None. A bulk dig with hundreds of borderlines
    # would waste minutes of bandwidth for zero Gemini work.
    try:
        from web.services import gemini_budget as _budget
    except ImportError:
        _budget = None  # Artemis standalone — no gate available
    if _budget is not None and not _budget.allow():
        logger.info(
            "[%s] LLM scorer: Gemini monthly cap already reached — skipping %d candidates",
            district, len(candidates),
        )
        return []

    # Enrich PDF candidates with first-page text (partial download, ~50KB each)
    pdf_candidates = [(s, c) for s, c in candidates if c.get("url", "").lower().rstrip("/").endswith(".pdf")]
    if pdf_candidates:
        logger.info("[%s] LLM scorer: fetching first-page text for %d PDF candidates", district, len(pdf_candidates))
        _enrich_with_pdf_text(pdf_candidates)
        enriched = sum(1 for _, c in pdf_candidates if c.get("_first_page_text"))
        logger.info("[%s] LLM scorer: enriched %d/%d with PDF text", district, enriched, len(pdf_candidates))

    promoted: list[tuple[int, dict]] = []
    total_reviewed = 0
    total_kept = 0

    # Process in batches
    for batch_start in range(0, len(candidates), _BATCH_SIZE):
        # Re-check budget between batches. A single Artemis run can review
        # dozens of batches; if the first few trip the cap, bail out of the
        # rest instead of looping through no-op _call_gemini() calls.
        if _budget is not None and not _budget.allow():
            remaining = len(candidates) - batch_start
            logger.info(
                "[%s] LLM scorer: budget cap hit mid-run — skipping remaining %d candidates",
                district, remaining,
            )
            break

        batch = candidates[batch_start:batch_start + _BATCH_SIZE]
        batch_cands = [c for _, c in batch]
        batch_scores = [s for s, _ in batch]

        prompt = _build_prompt(batch_cands, district)
        time.sleep(_LLM_DELAY)
        response_text = _call_gemini(prompt)

        if not response_text:
            logger.debug("[%s] LLM scorer: no response for batch %d", district, batch_start)
            continue

        verdicts = _parse_response(response_text, len(batch))
        total_reviewed += len(batch)

        for i, (orig_score, cand) in enumerate(batch):
            if i not in verdicts:
                continue
            keep, reason, metadata = verdicts[i]
            title_or_url = (cand.get("title") or cand.get("url", ""))[:60]
            if keep:
                total_kept += 1
                logger.info(
                    "[%s] [LLM_PROMOTED] score=%d→%d  %s  reason=%s",
                    district, orig_score, min_score, title_or_url, reason,
                )
                # Attach extracted metadata to candidate for downstream use
                cand["_llm_metadata"] = metadata
                promoted.append((min_score, cand))
            else:
                logger.info(
                    "[%s] [LLM_REJECTED] score=%d  %s  reason=%s",
                    district, orig_score, title_or_url, reason,
                )

    if total_reviewed:
        logger.info(
            "[%s] LLM scorer: reviewed %d borderline, promoted %d, rejected %d",
            district, total_reviewed, total_kept, total_reviewed - total_kept,
        )

    return promoted
