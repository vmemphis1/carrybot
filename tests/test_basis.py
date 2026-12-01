"""Idea 1: quarterly cash-and-carry module."""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pytest

from carrybot.backtest.basis import BasisSegment
from carrybot.backtest.data import ContractSeries, quarterly_contracts, quarterly_expiry_ms
from carrybot.backtest.fx_history import FxSeries
from carrybot.config import BasisCfg
from carrybot.strategy.basis import BasisOption, choose
from tests.test_backtest import T0, synthetic

DAY = 86_400_000


def test_expiry_calendar_matches_binance_contract_names():
    names = [c for c, _ in quarterly_contracts("BTCUSDT", "2024-01", "2026-12")]
    assert "BTCUSDT_240628" in names and "BTCUSDT_250328" in names and "BTCUSDT_261225" in names
    exp = quarterly_expiry_ms(2026, 12)
    assert datetime.fromtimestamp(exp / 1000, UTC) == datetime(2026, 12, 25, 8, tzinfo=UTC)


def opt(yield_days=90, gross=500.0, cost=60.0, capital=13_000.0, days=None, name="C1"):
    return BasisOption(name, 0, days or yield_days, 60_000, 61_000, 0.1, gross, cost, capital)


def test_choose_requires_yield_above_cash_plus_margin(cfg):
    b: BasisCfg = cfg.basis
    good = opt(gross=500, cost=60)  # (440/13000)*365/90 = 13.7%/yr
    assert good.annual_yield_pct == pytest.approx(440 / 13_000 * 365 / 90 * 100)
    best, why = choose([good], cash_rate_pct=4.35, cfg=b)
    assert best is good and "locked-in" in why
    poor = opt(gross=150, cost=60)  # 2.8%/yr
    assert choose([poor], 4.35, b)[0] is None
    near = opt(gross=500, cost=60, days=7)
    assert choose([near], 4.35, b)[0] is None  # below min_days_to_expiry
    a, c2 = opt(gross=400, name="A"), opt(gross=600, days=180, name="B")
    assert choose([a, c2], 0.0, b)[0].contract == "A"  # higher per-year yield wins, not higher total


def contract(d, name, start_day, expiry_day, basis_start_pct):
    """Future = spot x (1 + basis), basis decaying linearly to zero at delivery."""
    s, e = d.idx(T0 + start_day * DAY), d.idx(T0 + expiry_day * DAY)
    spot = d.spot_c[s:e]
    frac = 1.0 - (np.arange(e - s) / (e - s))
    fut = spot * (1.0 + basis_start_pct / 100.0 * frac)
    return ContractSeries(name, T0 + expiry_day * DAY, s, e, fut.copy(), fut * 1.0002, fut * 0.9998, fut.copy(), fut.copy(), fut.copy())


def test_basis_trade_held_to_delivery_realises_the_locked_in_carry(cfg):
    d = synthetic(days=100, premium=0.0, settled=0.0001, drift=0.10)
    c = contract(d, "BTCUSDT_TEST1", 0, 92, basis_start_pct=6.0)
    seg = BasisSegment(cfg, d, FxSeries(None, 1.5), 0, d.n, "in-sample", [c])
    res = seg.run()
    s = res.summary
    assert s["count_deliveries"] == 1 and s["round_trips"] == 1 and s["count_kills"] == 0
    rt = res.db.query("SELECT * FROM round_trips")[0]
    assert rt["status"] == "closed" and rt["exit_reason"].startswith("delivery")
    # held to delivery: realised net ~ predicted net (differences: fills vs estimates, delivery averaging)
    assert rt["realised_net_usdt"] == pytest.approx(rt["pred_net_horizon_usdt"], rel=0.15)
    assert rt["realised_net_usdt"] > 0
    assert s["funding_usdt"] == 0.0  # dated futures pay no funding
    assert seg.cur is None and not seg.holding
    v = seg.portfolio.value(float(d.spot_c[-1]), float(d.spot_c[-1]))
    assert v.total_pnl_usdt == pytest.approx(v.funding_usdt - v.costs_usdt + v.price_pnl_usdt)


def test_basis_too_thin_stays_flat(cfg):
    d = synthetic(days=60, premium=0.0, settled=0.0001)
    c = contract(d, "BTCUSDT_TEST2", 0, 50, basis_start_pct=0.3)
    res = BasisSegment(cfg, d, FxSeries(None, 1.5), 0, d.n, "in-sample", [c]).run()
    assert res.summary["round_trips"] == 0 and res.summary["time_in_market_pct"] == 0


def test_roll_into_next_contract_keeps_spot(cfg):
    d = synthetic(days=140, premium=0.0, settled=0.0001)
    c1 = contract(d, "BTCUSDT_TEST3", 0, 60, basis_start_pct=4.0)
    c2 = contract(d, "BTCUSDT_TEST4", 30, 135, basis_start_pct=6.0)
    seg = BasisSegment(cfg, d, FxSeries(None, 1.5), 0, d.n, "in-sample", [c1, c2])
    res = seg.run()
    assert res.summary["count_rolls"] == 1 and res.summary["count_deliveries"] == 2
    kinds = [r["kind"] for r in res.db.query("SELECT kind FROM trades ORDER BY ts_ms")]
    spot_buys = res.db.query("SELECT COUNT(*) n FROM fills WHERE market='spot' AND side='buy'")[0]["n"]
    assert spot_buys == 1  # the roll re-used the spot leg
    assert kinds.count("delivery") == 2


def test_basis_widening_kill_is_one_sided(cfg):
    d = synthetic(days=10)
    seg = BasisSegment(cfg, d, FxSeries(None, 1.5), 0, d.n, "in-sample", [])
    seg.entry_basis_pct = 4.0
    assert seg._risk_basis_pct(0, 100.0, 102.0) == 0.0  # converged from 4% to 2%: profit, not risk
    assert seg._risk_basis_pct(0, 100.0, 106.0) == pytest.approx(2.0)  # widened by 2 points: adverse


def test_basis_module_has_its_own_widening_limit_and_locked_drawdown(cfg):
    d = synthetic(days=10)
    seg = BasisSegment(cfg, d, FxSeries(None, 1.5), 0, d.n, "in-sample", [])
    assert seg.kill_cfg.max_abs_basis_pct == cfg.basis.max_basis_widening_pct
    assert cfg.kill_switch.max_abs_basis_pct != cfg.basis.max_basis_widening_pct  # the perp limit is untouched
    seg._start_programme(d.t0)
    assert seg._dd_locked_adjustment(100.0, 106.0) == 0.0  # flat: nothing to add back
    seg.cur = contract(d, "BTCUSDT_TEST5", 0, 9, 4.0)
    seg.portfolio.perp_qty = -0.5
    assert seg._dd_locked_adjustment(100.0, 106.0) == pytest.approx(0.5 * 6.0)  # widening converges back by delivery


def test_quiet_quarterly_uses_mark_and_stale_data_pauses(cfg):
    d = synthetic(days=10)
    c = contract(d, "BTCUSDT_TEST6", 0, 9, 4.0)
    c.c[100] = np.nan  # a minute without trades in the quarterly
    c.h[100] = np.nan
    seg = BasisSegment(cfg, d, FxSeries(None, 1.5), 0, d.n, "in-sample", [c])
    seg.cur = c
    assert seg._fut("c", 100) == pytest.approx(c.mark_c[100])  # book reference from the mark, not "stale"
    assert seg._fut("h", 100) is None  # but no trades means no maker fill
    assert seg.kill_cfg.max_stale_minutes == float("inf") and not cfg.basis.flatten_on_stale_data
    assert cfg.kill_switch.max_stale_minutes < float("inf")  # the funding carry keeps its rule
