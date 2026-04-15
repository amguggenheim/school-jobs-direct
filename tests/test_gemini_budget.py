"""Tests for web/services/gemini_budget.py."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from web.services import gemini_budget as gb


class _FakeDB:
    def __init__(self):
        self.rows = {}

    def get_gemini_spend(self, month):
        return self.rows.get(month)

    def upsert_gemini_spend(self, month, usd, alert_sent):
        self.rows[month] = {"usd": usd, "alert_sent": alert_sent}


def _reset_state():
    gb._state.update({"month": "", "usd": 0.0, "alert_sent": False, "loaded": False})


def _make_resp(in_tok, out_tok):
    return SimpleNamespace(
        usage_metadata=SimpleNamespace(
            prompt_token_count=in_tok,
            candidates_token_count=out_tok,
        )
    )


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    _reset_state()
    # Disable alert emailing so tests don't depend on sender.
    monkeypatch.setattr(gb, "_fire_alert_email", lambda *a, **kw: None)
    yield
    _reset_state()
    gb._db = None


def test_allow_true_when_under_cap(monkeypatch):
    monkeypatch.setattr(gb, "MONTHLY_USD_CAP", 25.0)
    gb.set_db(_FakeDB())
    assert gb.allow() is True


def test_record_accumulates_cost(monkeypatch):
    monkeypatch.setattr(gb, "MONTHLY_USD_CAP", 25.0)
    db = _FakeDB()
    gb.set_db(db)

    # gemini-2.5-flash: $0.075/1M in, $0.30/1M out
    # 1M in + 1M out = $0.375
    gb.record(_make_resp(1_000_000, 1_000_000), model="gemini-2.5-flash")

    status = gb.get_status()
    assert status["usd"] == pytest.approx(0.375, rel=1e-3)
    assert status["blocked"] is False
    # Persisted to DB
    assert db.rows[status["month"]]["usd"] == pytest.approx(0.375, rel=1e-3)


def test_trip_blocks_further_calls(monkeypatch):
    monkeypatch.setattr(gb, "MONTHLY_USD_CAP", 0.10)
    db = _FakeDB()
    gb.set_db(db)

    # 1M in tokens @ flash = $0.075 (under cap)
    gb.record(_make_resp(1_000_000, 0), model="gemini-2.5-flash")
    assert gb.allow() is True

    # Another 1M in → $0.15 total, trips the $0.10 cap
    gb.record(_make_resp(1_000_000, 0), model="gemini-2.5-flash")
    assert gb.allow() is False
    status = gb.get_status()
    assert status["blocked"] is True
    assert status["alert_sent"] is True


def test_alert_fires_only_once(monkeypatch):
    monkeypatch.setattr(gb, "MONTHLY_USD_CAP", 0.01)
    gb.set_db(_FakeDB())

    calls = []
    monkeypatch.setattr(gb, "_fire_alert_email", lambda m, t: calls.append((m, t)))

    gb.record(_make_resp(1_000_000, 0), model="gemini-2.5-flash")
    gb.record(_make_resp(1_000_000, 0), model="gemini-2.5-flash")
    gb.record(_make_resp(1_000_000, 0), model="gemini-2.5-flash")

    assert len(calls) == 1


def test_no_tokens_no_charge(monkeypatch):
    monkeypatch.setattr(gb, "MONTHLY_USD_CAP", 25.0)
    gb.set_db(_FakeDB())

    # Response with no usage_metadata
    gb.record(SimpleNamespace(), model="gemini-2.5-flash")

    status = gb.get_status()
    assert status["usd"] == 0.0


def test_unknown_model_uses_conservative_pricing(monkeypatch):
    monkeypatch.setattr(gb, "MONTHLY_USD_CAP", 25.0)
    gb.set_db(_FakeDB())

    # Default price (1.25, 5.00) per 1M. 1M in = $1.25.
    gb.record(_make_resp(1_000_000, 0), model="gemini-9.9-alpha")

    assert gb.get_status()["usd"] == pytest.approx(1.25, rel=1e-3)


def test_state_persists_across_refresh(monkeypatch):
    monkeypatch.setattr(gb, "MONTHLY_USD_CAP", 25.0)
    db = _FakeDB()
    gb.set_db(db)

    gb.record(_make_resp(1_000_000, 0), model="gemini-2.5-flash")
    month = gb.get_status()["month"]

    # Simulate process restart: wipe in-memory, reload from DB.
    _reset_state()
    gb.set_db(db)

    status = gb.get_status()
    assert status["month"] == month
    assert status["usd"] == pytest.approx(0.075, rel=1e-3)
