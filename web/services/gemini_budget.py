"""Shared monthly spend cap across all Gemini callers.

Purpose: safety net. If some service loops, a scraper floods junk titles, or
a bug causes runaway API calls, this hard-stops all Gemini work for the month
and emails the admin once. Not intended to fire in normal operation.

Usage at each callsite:

    from web.services import gemini_budget

    if not gemini_budget.allow():
        return <degraded fallback>

    resp = client.models.generate_content(model=M, contents=prompt)
    gemini_budget.record(resp, model=M)

`allow()` checks the monthly total. `record()` reads usage metadata from the
response (input + output tokens) and adds the USD estimate to the running
total. On the first call that crosses the cap, `record()` flips a flag and
fires a single email to ADMIN_EMAIL; subsequent `allow()` calls return False.

Month boundary is UTC calendar month. Totals persist in a DB table so restarts
don't reset the meter.
"""
from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, timezone
from typing import Any, Optional

logger = logging.getLogger(__name__)

MONTHLY_USD_CAP = float(os.environ.get("GEMINI_MONTHLY_USD_CAP", "25.0"))

# Per-1M-token USD pricing (approximate, gemini-2.5-* family).
# We err slightly high so the cap trips sooner rather than later.
_PRICES = {
    "gemini-2.5-flash":      (0.075, 0.30),
    "gemini-2.5-flash-lite": (0.075, 0.30),
    "gemini-2.5-pro":        (1.25,  5.00),
    "gemini-1.5-flash":      (0.075, 0.30),
    "gemini-1.5-pro":        (1.25,  5.00),
}
_DEFAULT_PRICE = (1.25, 5.00)  # treat unknown models as pro-tier (conservative)

_lock = threading.Lock()
# In-memory mirror of the current month's row. Refreshed lazily.
_state = {
    "month": "",          # "YYYY-MM"
    "usd": 0.0,
    "alert_sent": False,
    "loaded": False,
}

# Injected by postgres_db.py at startup. Kept as a module-level hook so test
# code can substitute a fake DB without touching env.
_db: Any = None


def set_db(db: Any) -> None:
    """Wire the Postgres handle. Called once from app startup."""
    global _db
    _db = db
    _refresh_state(force=True)


def _current_month() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def _refresh_state(force: bool = False) -> None:
    """Load the current month's row into _state from DB, creating if missing."""
    month = _current_month()
    with _lock:
        if not force and _state["loaded"] and _state["month"] == month:
            return
        if _db is None:
            # No DB wired yet — operate in degraded in-memory mode.
            _state.update({"month": month, "usd": 0.0, "alert_sent": False, "loaded": True})
            return
        try:
            row = _db.get_gemini_spend(month)
        except Exception as exc:
            logger.warning("Failed to load Gemini spend row: %s", exc)
            _state.update({"month": month, "usd": 0.0, "alert_sent": False, "loaded": True})
            return
        if row is None:
            _state.update({"month": month, "usd": 0.0, "alert_sent": False, "loaded": True})
        else:
            _state.update({
                "month": month,
                "usd": float(row.get("usd", 0.0)),
                "alert_sent": bool(row.get("alert_sent", False)),
                "loaded": True,
            })


def allow() -> bool:
    """Return True if this month's spend is still below the cap."""
    _refresh_state()
    with _lock:
        return _state["usd"] < MONTHLY_USD_CAP


def record(resp: Any, model: str) -> None:
    """Add the cost of a completed Gemini response to this month's total.

    Reads `resp.usage_metadata.prompt_token_count` and `candidates_token_count`.
    Falls back to 0 if unavailable — callers that skip record() don't get
    charged, which is fine for the safety-net use case.
    """
    in_tok, out_tok = _extract_tokens(resp)
    if in_tok == 0 and out_tok == 0:
        return

    p_in, p_out = _PRICES.get(model, _DEFAULT_PRICE)
    cost = (in_tok * p_in + out_tok * p_out) / 1_000_000.0

    _refresh_state()
    with _lock:
        _state["usd"] += cost
        new_total = _state["usd"]
        month = _state["month"]
        just_tripped = (
            not _state["alert_sent"] and new_total >= MONTHLY_USD_CAP
        )
        if just_tripped:
            _state["alert_sent"] = True

    # Persist + alert outside the lock.
    if _db is not None:
        try:
            _db.upsert_gemini_spend(month, new_total, _state["alert_sent"])
        except Exception as exc:
            logger.warning("Failed to persist Gemini spend: %s", exc)

    if just_tripped:
        logger.error(
            "GEMINI MONTHLY CAP TRIPPED: $%.2f >= $%.2f for %s. "
            "Further Gemini calls are blocked until next month.",
            new_total, MONTHLY_USD_CAP, month,
        )
        _fire_alert_email(month, new_total)
        try:
            from utils.slack import notify as _slack
            _slack(
                f":rotating_light: *Gemini monthly cap tripped*\n"
                f"Month: {month} | Spend: ${new_total:.2f} / ${MONTHLY_USD_CAP:.2f}\n"
                f"All Gemini features are blocked until next month."
            )
        except Exception:
            pass


def get_status() -> dict:
    """For admin dashboard display."""
    _refresh_state()
    with _lock:
        return {
            "month": _state["month"],
            "usd": round(_state["usd"], 4),
            "cap_usd": MONTHLY_USD_CAP,
            "blocked": _state["usd"] >= MONTHLY_USD_CAP,
            "alert_sent": _state["alert_sent"],
        }


def _extract_tokens(resp: Any) -> tuple[int, int]:
    meta = getattr(resp, "usage_metadata", None)
    if meta is None:
        return 0, 0
    in_tok = getattr(meta, "prompt_token_count", 0) or 0
    out_tok = getattr(meta, "candidates_token_count", 0) or 0
    try:
        return int(in_tok), int(out_tok)
    except (TypeError, ValueError):
        return 0, 0


def _fire_alert_email(month: str, total: float) -> None:
    admin_email = os.environ.get("ADMIN_EMAIL")
    if not admin_email:
        return
    try:
        from utils.sender import send_email
        html = (
            f"<h3>Gemini monthly spend cap tripped</h3>"
            f"<p>Month: <strong>{month}</strong></p>"
            f"<p>Spend: <strong>${total:.2f}</strong> (cap ${MONTHLY_USD_CAP:.2f})</p>"
            f"<p>All Gemini-powered features are now blocked until next month: "
            f"salary extraction, CBA hunt scoring, job categorization, location "
            f"inference, scraper diagnostics, analytics ask.</p>"
            f"<p>Investigate the cause before raising <code>GEMINI_MONTHLY_USD_CAP</code>.</p>"
        )
        send_email(admin_email, f"[OneBoard] Gemini cap tripped — ${total:.2f}", html)
    except Exception as exc:
        logger.error("Failed to send Gemini cap alert: %s", exc)
