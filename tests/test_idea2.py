"""Idea 2 levers: maker-then-hedge fills, idle capital in AUD, FX P&L accrual."""

from __future__ import annotations

import numpy as np
import pytest

from carrybot.backtest.engine import BacktestSegment
from carrybot.backtest.fx_history import FxSeries
from carrybot.backtest.predicted import reconstruct
from carrybot.models import Market, OrderIntent, Side
from tests.conftest import override
from tests.test_backtest import H8, T0, synthetic


def _segment(cfg, data, fx=None, name="in-sample"):
    pred = reconstruct(data, cfg.backtest)
    return BacktestSegment(cfg, data, pred, fx or FxSeries(None, 1.5), 0, data.n, name)


def _entry(seg, i, qty=0.05):
    seg._start_programme(seg.data.time(0))
    seg.portfolio.transfer_spot_to_futures(seg.portfolio.spot_usdt / 2, 0.0)
    return seg._execute([OrderIntent(Market.SPOT, Side.BUY, qty), OrderIntent(Market.PERP, Side.SELL, qty)],
                        "entry", "test", T0 + H8, Market.SPOT, i, None, None)


def test_maker_fill_when_bars_trade_through(cfg):
    c = override(cfg, execution={"perp_order_type": "maker_hedge"})
    d = synthetic(days=2)
    i = 600
    d.perp_h[i + 2] = d.perp_c[i - 1] * 1.001  # a bar 2 minutes later trades 10 bps above
    seg = _segment(c, d)
    trade = _entry(seg, i)
    fut = trade.legs[0]
    assert fut.market is Market.PERP and seg.counters["maker_fills"] == 1
    limit = d.perp_c[i - 1] * (1 + c.backtest.assumed_half_spread_bps_perp / 1e4)
    assert fut.vwap == pytest.approx(limit)
    assert fut.fee_usdt == pytest.approx(0.05 * limit * c.fees.perp_maker_fee_pct / 100)
    assert fut.spread_impact_usdt == pytest.approx(0.0)
    assert fut.latency_usdt < 0  # sold above the decision mid: the half spread is earned
    assert trade.legs[1].market is Market.SPOT and trade.leg_risk_usdt > 0


def test_maker_times_out_and_crosses_as_taker(cfg):
    c = override(cfg, execution={"perp_order_type": "maker_hedge"})
    d = synthetic(days=2)
    d.perp_h[:] = d.perp_c  # the market never trades above its close
    seg = _segment(c, d)
    trade = _entry(seg, 600)
    assert seg.counters["maker_timeouts"] == 1 and seg.counters["maker_fills"] == 0
    assert "timed out" in trade.reason
    perp = next(lg for lg in trade.legs if lg.market is Market.PERP)
    assert perp.fee_usdt == pytest.approx(perp.qty * perp.vwap * c.fees.perp_taker_fee_pct / 100)
    assert trade.decision_ts_ms == d.time(600 + c.execution.maker_timeout_minutes)


def test_touching_the_limit_is_not_a_fill(cfg):
    c = override(cfg, execution={"perp_order_type": "maker_hedge"})
    d = synthetic(days=2)
    i = 600
    limit = d.perp_c[i - 1] * (1 + c.backtest.assumed_half_spread_bps_perp / 1e4)
    d.perp_h[:] = d.perp_c
    d.perp_h[i + 1] = limit  # touches but does not trade through
    seg = _segment(c, d)
    _entry(seg, i)
    assert seg.counters["maker_fills"] == 0


def test_idle_aud_earns_interest_converts_and_waits_for_funds(cfg):
    c = override(cfg, programme={"idle_capital": "aud", "idle_aud_transfer_delay_minutes": 60})
    # converting AUD both ways costs ~0.6% of capital, so only rich funding clears the hurdle
    d = synthetic(days=20, premium=0.003, settled=0.003)
    res = _segment(c, d).run()
    s = res.summary
    assert s["aud_interest_aud"] > 0  # flat for the first week (trailing history) earning the cash rate
    assert s["count_conversions"] == 1  # entered once (AUD -> USDT), never exited
    dec = res.db.query("SELECT ts_ms FROM decisions WHERE action='enter'")[0]["ts_ms"]
    entry = res.db.query("SELECT ts_ms FROM trades WHERE kind='entry'")[0]["ts_ms"]
    assert entry - dec >= 60 * 60_000  # waited for the transfer
    first_t = res.db.query("SELECT funding_time_ms FROM decisions WHERE action='enter'")[0]["funding_time_ms"]
    rec = res.db.query("SELECT * FROM interval_predictions WHERE funding_time_ms=?", (first_t,))[0]
    assert rec["hypothetical"] == 0 and rec["pred_funding_usdt"] == 0.0  # funds were not there in time for T


def test_idle_aud_converts_back_on_exit(cfg):
    c = override(cfg, programme={"idle_capital": "aud", "idle_aud_transfer_delay_minutes": 0})
    d = synthetic(days=30, premium=0.003, settled=0.003)
    k = len(d.funding_t) // 2
    d.funding_rate[k:] = -0.0002
    d.prem_c[d.idx(int(d.funding_t[k])) - 8 * 60:] = -0.002  # predictions turn strongly negative
    seg = _segment(c, d)
    res = seg.run()
    assert res.summary["round_trips"] >= 1
    assert res.summary["count_conversions"] >= 2
    assert seg.aud_cash > 0 and not seg.holding
    assert seg.portfolio.spot_usdt <= 1.0  # only dust left on the exchange


def test_fx_pnl_accrues_only_on_usdt_held(cfg):
    d = synthetic(days=5, premium=0.0, settled=0.00001)  # never enters
    days = {f"2024-01-{dd:02d}": 1.5 + 0.01 * dd for dd in range(1, 10)}
    usdt_mode = _segment(cfg, d, FxSeries(days, None)).run().summary
    assert usdt_mode["fx_translation_aud"] > 0  # all capital sat in USDT while USDT appreciated
    aud = override(cfg, programme={"idle_capital": "aud"})
    aud_mode = _segment(aud, d, FxSeries(days, None)).run().summary
    assert aud_mode["fx_translation_aud"] == pytest.approx(0.0)  # nothing held in USDT
    assert aud_mode["count_conversions"] == 0


def test_cost_model_uses_maker_fee_for_futures_leg(cfg):
    from carrybot.costs.model import CostModel
    from carrybot.costs.slippage import synthetic_snapshot

    c = override(cfg, execution={"perp_order_type": "maker_hedge"})
    cm = CostModel(c.fees, c.execution, c.strategy)
    snap = synthetic_snapshot("x", Market.PERP, "BTCUSDT", 60_000.0, 0.5, 2.0, 0)
    est = cm.estimate_leg(snap, Side.SELL, 0.1)
    assert est.fee_usdt == pytest.approx(0.1 * 60_000 * c.fees.perp_maker_fee_pct / 100)
    assert est.slippage_usdt == 0.0
    assert np.isfinite(est.total_usdt)


def test_idle_aud_raises_the_entry_bar(cfg):
    """At modest funding the conversion costs keep an AUD-idle bot out; the USDT-idle bot enters."""
    d = synthetic(days=20, premium=0.0008, settled=0.0005)
    usdt = _segment(cfg, d).run().summary
    aud = _segment(override(cfg, programme={"idle_capital": "aud"}), d).run().summary
    assert usdt["time_in_market_pct"] > 0 and aud["time_in_market_pct"] == 0
