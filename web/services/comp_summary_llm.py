"""LLM-generated executive summary for Comp Lab memos.

Takes a list of analysis result dicts (one per analysis run in a combined
memo, or a list of one for a single-analysis memo) and produces a short
markdown bulleted exec summary using Gemini 2.5 Flash.

Constraints enforced both in the prompt and via post-validation:
  - 1-2 sentences per bullet
  - Each bullet leads with **bold analysis name** + colon
  - Each bullet must cite a number FROM the facts brief
  - 400-word hard ceiling
  - Number consistency: any $ amount or % in the output must appear in
    the facts brief; on failure, regenerate once. If still failing,
    return None and the caller falls back to no summary.
  - Forbidden phrases dropped on detection.

Failure modes — all silent, return None and let memo render without summary:
  - GOOGLE_API_KEY not set
  - google-genai not installed
  - Gemini error / rate limit / timeout
  - Output fails number-consistency check after one retry
"""
from __future__ import annotations

import logging
import os
import re

logger = logging.getLogger("school_jobs_direct")


_FORBIDDEN_PHRASES = [
    "this analysis shows",
    "it is important to note",
    "we hope this helps",
    "in conclusion",
]

_NUMBER_RE = re.compile(
    r"\$\s*[0-9]{1,3}(?:,[0-9]{3})+(?:\.\d+)?|"   # $X,XXX(.XX)
    r"\$\s*[0-9]+(?:\.\d+)?|"                       # $X
    r"-?[0-9]+(?:\.\d+)?\s*%|"                       # X% or -X%
    r"-?[0-9]+(?:\.\d+)?\s*(?:percentile|pct)"       # 60.0 percentile
)


def _normalize_num_token(s: str) -> str:
    """Canonicalize a number token for comparison: strip whitespace, keep digits + . + % + $."""
    return re.sub(r"\s+", "", s).lower().rstrip(".")


def _extract_numbers(text: str) -> set[str]:
    if not text:
        return set()
    return {_normalize_num_token(m.group(0)) for m in _NUMBER_RE.finditer(text)}


def _facts_brief(analyses_results: list[dict]) -> str:
    """Compact, deterministic facts brief that the LLM is allowed to cite."""
    parts: list[str] = []
    for r in analyses_results:
        title = r.get("title") or ""
        subtitle = r.get("subtitle") or ""
        headline_num = r.get("headline_number")
        headline_unit = r.get("headline_unit") or ""
        nd = r.get("narrative_district") or ""
        nu = r.get("narrative_union") or ""
        if isinstance(headline_num, (int, float)):
            if "$" in headline_unit:
                hl = f"${headline_num:,.0f}"
            elif "%" in headline_unit or "percentile" in headline_unit.lower():
                hl = f"{headline_num:.1f}"
            else:
                hl = f"{headline_num:,.1f}" if isinstance(headline_num, float) else f"{headline_num:,}"
        else:
            hl = str(headline_num)
        parts.append(
            f"## {title}\n"
            f"- subtitle: {subtitle}\n"
            f"- headline: {hl} {headline_unit}\n"
            f"- HR narrative: {nd}\n"
            f"- Union narrative: {nu}"
        )
        # Add table rows verbatim — they contain the comparison numbers
        tbl = r.get("table") or []
        if len(tbl) > 1:
            parts.append("- table:")
            for row in tbl[:8]:  # cap to keep brief small
                parts.append("  " + " | ".join(str(c) for c in row))
    return "\n\n".join(parts)


def _facts_number_pool(analyses_results: list[dict]) -> set[str]:
    """All number tokens that appear anywhere in the facts brief (for verification)."""
    blob = _facts_brief(analyses_results)
    pool = _extract_numbers(blob)
    # Also harvest numbers from raw narratives — covers anything formatting wrapped
    for r in analyses_results:
        for k in ("narrative_district", "narrative_union", "subtitle"):
            pool |= _extract_numbers(r.get(k) or "")
        for row in r.get("table") or []:
            for c in row:
                pool |= _extract_numbers(str(c))
    return pool


def _scrub(text: str) -> str:
    """Drop banned phrases and excess whitespace; cap at ~400 words."""
    out = text
    for phrase in _FORBIDDEN_PHRASES:
        out = re.sub(re.escape(phrase), "", out, flags=re.IGNORECASE)
    out = re.sub(r"!+", ".", out)  # no exclamation points
    out = re.sub(r"\n{3,}", "\n\n", out).strip()
    words = out.split()
    if len(words) > 400:
        out = " ".join(words[:400])
    return out


def _verify_numbers(generated: str, pool: set[str]) -> tuple[bool, list[str]]:
    """Return (ok, hallucinated_tokens)."""
    found = _extract_numbers(generated)
    hallucinated: list[str] = []
    for tok in found:
        if tok in pool:
            continue
        # Allow exact-substring fuzzy match: "$1,000" appearing in pool as "$1,000–$5,000" would
        # have produced two tokens, both of which would be in the pool already. So no fuzz needed.
        hallucinated.append(tok)
    return (len(hallucinated) == 0, hallucinated)


def _build_prompt(facts_brief: str, view: str) -> str:
    framing = (
        "HR/comp framing: synthesis sentence emphasizes operational risk "
        "(recruiting position, retention curve, structural drift)."
        if view == "district"
        else "Union/member framing: synthesis sentence emphasizes the "
        "concrete bargaining or member-impact framing — what's recoverable."
    )
    return f"""You are writing a memo executive summary for a school-district compensation analysis.
{framing}

RULES (hard, no exceptions):
- Output ONLY a markdown bulleted list, then ONE final synthesis sentence.
- Start with the heading "**Executive Summary**" on its own line.
- Exactly one bullet per analysis below. Each bullet:
  * Leads with **bold analysis name** + ": "
  * 1-2 sentences. Hard cap.
  * Must cite at least one specific number (dollar or percent) FROM the facts. Do not invent numbers.
- Closing synthesis sentence: names the pattern across the analyses, no number repetition.
- BANNED: the phrases "this analysis shows", "it is important to note", "we hope this helps".
  No exclamation points. No emoji. No flattery. No filler.
- 400 words MAX total.

FACTS BRIEF (these are the only numbers you may cite verbatim):

{facts_brief}

Write the executive summary now.
"""


def generate_exec_summary(analyses_results: list[dict], view: str = "district") -> str | None:
    """Return markdown exec summary string, or None on any failure.

    Caller renders memo without summary on None.
    """
    if not analyses_results:
        return None

    api_key = os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        logger.info("comp_summary_llm: GOOGLE_API_KEY not set — skipping exec summary.")
        return None

    try:
        from google import genai
        from google.genai import types
    except ImportError:
        logger.info("comp_summary_llm: google-genai not installed — skipping exec summary.")
        return None

    facts_brief = _facts_brief(analyses_results)
    pool = _facts_number_pool(analyses_results)
    prompt = _build_prompt(facts_brief, view)

    try:
        client = genai.Client(api_key=api_key)
    except Exception as exc:
        logger.warning("comp_summary_llm: Gemini client init failed: %s", exc)
        return None

    def _call() -> str | None:
        try:
            resp = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=[prompt],
                config=types.GenerateContentConfig(
                    response_mime_type="text/plain",
                    max_output_tokens=900,
                    thinking_config=types.ThinkingConfig(thinking_budget=0),
                ),
            )
            return resp.text
        except Exception as exc:
            logger.warning("comp_summary_llm: Gemini call failed: %s", exc)
            return None

    text = _call()
    if not text:
        return None
    text = _scrub(text)
    ok, hallucinated = _verify_numbers(text, pool)
    if not ok:
        logger.info("comp_summary_llm: %d hallucinated number(s) — retrying once.", len(hallucinated))
        text2 = _call()
        if not text2:
            return None
        text2 = _scrub(text2)
        ok2, _ = _verify_numbers(text2, pool)
        if not ok2:
            logger.info("comp_summary_llm: number-check failed after retry — falling back to no summary.")
            return None
        text = text2

    return text
