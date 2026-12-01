"""SQLite persistence and restart resume."""

from __future__ import annotations

import pytest

from carrybot.models import FundingRecord, Market, Side
from carrybot.sim.ledger import Portfolio
from carrybot.storage.db import Database
from tests.test_ledger_funding import fill


def test_state_survives_reopen(tmp_path):
    path = tmp_path / "s.sqlite"
    db = Database(path)
    p = Portfolio(initial_usdt=12_000, spot_usdt=100, spot_btc=0.1, fut_wallet=6_000, perp_qty=-0.1, perp_entry=60_000)
    db.set_kv("portfolio", p.to_dict())
    db.set_kv("strategy_state", {"consecutive_negative": 2})
    db.close()
    db2 = Database(path)
    assert Portfolio.from_dict(db2.get_kv("portfolio")) == p
    assert db2.get_kv("strategy_state") == {"consecutive_negative": 2}


def test_transaction_rolls_back_atomically(tmp_path):
    db = Database(tmp_path / "s.sqlite")
    db.set_kv("x", 1)
    with pytest.raises(RuntimeError):
        with db.tx():
            db.set_kv("x", 2)
            db.set_kv("y", 3)
            raise RuntimeError("crash mid-write")
    assert db.get_kv("x") == 1 and db.get_kv("y") is None


def test_perp_position_reconstructed_from_fills():
    from carrybot.models import TradeResult

    db = Database(":memory:")
    t = TradeResult("t1", "entry", "r", 0, 0)
    t.legs = [fill(Market.PERP, Side.SELL, 0.1, 60_000, ts=100)]
    db.add_trade(t, None, None)
    t2 = TradeResult("t2", "exit", "r", 0, 0)
    t2.legs = [fill(Market.PERP, Side.BUY, 0.1, 60_000, ts=500)]
    db.add_trade(t2, None, None)
    assert db.perp_qty_at(99) == 0
    assert db.perp_qty_at(100) == pytest.approx(-0.1)
    assert db.perp_qty_at(499) == pytest.approx(-0.1)
    assert db.perp_qty_at(500) == pytest.approx(0.0)


def test_settled_rates_trailing_query():
    db = Database(":memory:")
    db.add_settled_rates([FundingRecord("BTCUSDT", t, t / 1e9, None) for t in (100, 200, 300, 400)])
    rows = db.recent_settled_rates(2, before_ms=400)
    assert [r["funding_time_ms"] for r in rows] == [200, 300]
