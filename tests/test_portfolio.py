"""ETF portfolio bot: rules, data construction and the backtest engine."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import numpy as np
import pytest

from carrybot.config import with_overrides
from carrybot.portfolio import data as pdata
from carrybot.portfolio.backtest import compute_split, metrics, run_policy, select
from carrybot.portfolio.data import Dataset, bond_month_return, par_bond_price, parse_rba_csv, parse_rba_rows, returns_from_levels, to_aud
from carrybot.portfolio.strategy import Policy, plan_trades, rebalance_reason, strategic_weights, target_weights, trend_states

# ---- rules ----------------------------------------------------------------------------------------------


def test_strategic_and_trend_filtered_weights():
    p = Policy(30, "equities")
    w = strategic_weights(p, 40)
    assert w == pytest.approx({"aus": 0.12, "glob": 0.18, "bond": 0.70, "cash": 0.0})
    t = target_weights(p, 40, {"aus": False, "glob": True})
    assert t == pytest.approx({"aus": 0.0, "glob": 0.18, "bond": 0.70, "cash": 0.12})
    assert target_weights(Policy(30, "none"), 40, {}) == pytest.approx(w)


def test_trend_signal_uses_the_moving_average_of_month_ends():
    p = Policy(50, "all")
    up = [1.0 + 0.01 * k for k in range(12)]
    down = up[:-1] + [0.9]
    s = trend_states({"aus": up, "glob": down, "bond": up[:5]}, p, 10)
    assert s == {"aus": True, "glob": False, "bond": True}  # too little history counts as up
    assert trend_states({}, Policy(50, "none"), 10) == {}


def test_rebalance_triggers_and_trade_plan():
    target = {"aus": 0.2, "glob": 0.3, "bond": 0.5, "cash": 0.0}
    vals = {"aus": 2_000.0, "glob": 3_000.0, "bond": 5_000.0, "cash": 0.0}
    assert rebalance_reason(vals, 0.0, target, 5, False, True) == "initial investment"
    assert rebalance_reason(vals, 0.0, target, 5, True, False) == "trend signal changed"
    assert rebalance_reason(vals, 0.0, target, 5, False, False) is None
    drifted = {"aus": 2_700.0, "glob": 3_000.0, "bond": 4_300.0, "cash": 0.0}
    assert "drift 7.0 points" in rebalance_reason(drifted, 0.0, target, 5, False, False)
    trades = plan_trades(drifted, 0.0, target, 500)
    assert trades == [("aus", pytest.approx(-700.0)), ("bond", pytest.approx(700.0))]  # sells first; glob unchanged
    # a trend exit always sells the whole sleeve, however small
    out = {"aus": 0.0, "glob": 0.3, "bond": 0.5, "cash": 0.2}
    small = plan_trades({"aus": 120.0, "glob": 3_000.0, "bond": 5_000.0, "cash": 1_880.0}, 0.0, out, 500)
    assert ("aus", pytest.approx(-120.0)) in small


# ---- data construction -------------------------------------------------------------------------------------


def test_constant_maturity_bond_returns():
    assert par_bond_price(5.0, 5.0, 5.0) == pytest.approx(1.0)
    assert bond_month_return(6.0, 6.0, 10) == pytest.approx(0.06 / 12, abs=1e-12)  # unchanged yield: just the coupon
    up = bond_month_return(5.0, 6.0, 10)
    assert -0.08 < up < -0.065  # +1 point on a 10-year bond: about -7.5% (modified duration ~7.7)
    assert bond_month_return(5.0, 4.0, 5) > 0.04


def test_rba_parsers_take_month_end_values_from_daily_rows():
    blob = ("F2 TITLE\nTitle,x\nSeries ID,FCMYGBAG5D,FCMYGBAG10D\n"
            "30-Jan-2025,4.0,4.5\n31-Jan-2025,4.1,4.6\n27-Feb-2025,3.9,4.4\n").encode("utf-8-sig")
    assert parse_rba_csv(blob, "FCMYGBAG5D") == {"2025-01": 4.1, "2025-02": 3.9}
    f11 = b"Series ID,FIRMMBAB90\n30/06/1969,5.90\n31/07/1969,5.80\n"
    assert parse_rba_csv(f11, "FIRMMBAB90") == {"1969-06": 5.9, "1969-07": 5.8}
    rows = [["Mnemonic", "A", "B"], [1.0, 2.0, ""], [2.0, 3.0, 4.0]]
    to_date = lambda v: datetime(2000, int(v), 28, tzinfo=UTC).date()  # noqa: E731
    assert parse_rba_rows(rows, "B", to_date) == {"2000-02": 4.0}
    with pytest.raises(ValueError):
        parse_rba_csv(blob, "NOPE")


def test_usd_returns_convert_to_aud_for_an_unhedged_holding():
    months = ["2020-01", "2020-02"]
    usd = np.array([np.nan, 0.10])
    audusd = {"2020-01": 0.70, "2020-02": 0.63}  # AUD fell 10%: a USD asset gains in AUD
    assert to_aud(usd, audusd, months)[1] == pytest.approx(1.10 * 0.70 / 0.63 - 1)
    assert np.isnan(returns_from_levels({"2020-02": 1.0}, months)).all()


def _yahoo(symbol, months, monthly_ret, divs=()):
    ts, px = [], []
    level = 100.0
    for i, m in enumerate(months):
        y, mo = map(int, m.split("-"))
        if i:
            level *= 1 + monthly_ret
        ts.append(int(datetime(y, mo, 27, tzinfo=UTC).timestamp()))
        px.append(level)
    return {"chart": {"result": [{"meta": {"symbol": symbol}, "timestamp": ts, "indicators": {"quote": [{"close": px}], "adjclose": [{"adjclose": px}]},
                                  "events": {"dividends": {str(t): {"date": t, "amount": a} for t, a in divs}}}]}}


def test_dataset_splices_real_etfs_over_stand_ins(cfg, monkeypatch):
    months = pdata.month_range("2000-01", "2001-12")
    etf_from = months[12:]  # the ETFs list half-way
    px = cfg.portfolio.proxies
    sl = cfg.portfolio.sleeves
    yahoo = {px["aus_index"]: _yahoo(px["aus_index"], months, 0.01), px["aus_fund"]: _yahoo(px["aus_fund"], months[6:], 0.02),
             px["us"]: _yahoo(px["us"], months, 0.01), px["europe"]: _yahoo(px["europe"], months, 0.01), px["pacific"]: _yahoo(px["pacific"], months, 0.01),
             sl["aus"].ticker: _yahoo(sl["aus"].ticker, etf_from, 0.03), sl["glob"].ticker: _yahoo(sl["glob"].ticker, etf_from, 0.03),
             sl["bond"].ticker: _yahoo(sl["bond"].ticker, etf_from, 0.004), sl["cash"].ticker: _yahoo(sl["cash"].ticker, etf_from, 0.003)}
    flat = dict.fromkeys(months, 5.0)
    monkeypatch.setattr(pdata, "parse_rba_csv", lambda blob, sid: {"FIRMMBAB90": dict.fromkeys(months, 6.0), "FXRUSD": dict.fromkeys(months, 0.7)}.get(sid, flat))
    monkeypatch.setattr(pdata, "parse_rba_xls", lambda blob, sid: {})
    ds = pdata.build_dataset(cfg, yahoo, dict.fromkeys(pdata.RBA_FILES, b""), last_month="2001-12")
    i_proxy, i_etf = months.index("2000-03"), months.index("2001-06")
    assert ds.source["aus"][i_proxy].startswith(px["aus_index"]) and ds.source["aus"][months.index("2000-09")].startswith(px["aus_fund"])
    assert ds.source["aus"][i_etf] == sl["aus"].ticker and ds.ret["aus"][i_etf] == pytest.approx(0.03)
    dy = (cfg.portfolio.backtest.aus_proxy_dividend_yield_pct - sl["aus"].mer_pct) / 100 / 12
    assert ds.ret["aus"][i_proxy] == pytest.approx(0.01 + dy)  # price index + dividends - fee
    assert ds.ret["bond"][i_proxy] == pytest.approx(0.05 / 12 - sl["bond"].mer_pct / 100 / 12)  # flat 5% yields: coupon less fee
    assert ds.bench[i_proxy] == pytest.approx(0.06 / 12) and ds.first_valid == 1


# ---- engine ----------------------------------------------------------------------------------------------------


def synth_ds(n=240, aus=0.008, glob=0.007, bond=0.004, cash=0.003, crash_at=None, crash=-0.3) -> Dataset:
    months = pdata.month_range("1990-01", "2100-12")[:n]
    ret = {"aus": np.full(n, aus), "glob": np.full(n, glob), "bond": np.full(n, bond), "cash": np.full(n, cash)}
    if crash_at:
        for k in range(crash_at, crash_at + 6):
            ret["aus"][k] = ret["glob"][k] = crash / 6
    for r in ret.values():
        r[0] = np.nan
    bench = np.full(n, cash)
    bench[0] = np.nan
    return Dataset(months, ret, bench, {s: ["synthetic"] * n for s in ret}, {}, [], 1)


def test_buy_and_hold_grows_with_its_sleeves_and_pays_entry_costs(cfg):
    ds = synth_ds(n=30, aus=0.01, glob=0.01, bond=0.01, cash=0.01)
    run = run_policy(ds, cfg, Policy(50, "none"), 12, 24, 20_000.0)
    pc = cfg.portfolio
    entry = sum(20_000 * w * (pc.sleeves[s].half_spread_pct + pc.execution_slippage_pct) / 100 + pc.brokerage_aud
                for s, w in strategic_weights(Policy(50, "none"), 40).items() if w > 0)
    assert run.value[0] == pytest.approx(20_000 - entry, rel=1e-3)
    assert run.value[-1] == pytest.approx(run.value[0] * 1.01**12, rel=1e-6)  # equal returns: no drift, no more trades
    assert len(run.trades) == 3 and run.bench[-1] == pytest.approx(20_000 * 1.01**12)


def test_trend_filter_moves_shares_to_cash_in_a_falling_market(cfg):
    ds = synth_ds(n=120, crash_at=60, crash=-0.5)
    none = run_policy(ds, cfg, Policy(60, "none"), 12, 119, 20_000.0)
    trend = run_policy(ds, cfg, Policy(60, "equities"), 12, 119, 20_000.0)
    k = next(j for j, st in enumerate(trend.states) if not st.get("aus", True))
    assert 60 - 12 <= k <= 60 - 12 + 6  # switched out during the fall
    assert trend.weights["cash"][k] == pytest.approx(0.6, abs=0.01)
    assert metrics(trend, 5)["max_drawdown_pct"] < metrics(none, 5)["max_drawdown_pct"]
    assert any(t["reason"] == "trend signal changed" for t in trend.trades)


def test_metrics_drawdown_rolling_windows_and_split(cfg):
    ds = synth_ds(n=200, crash_at=100, crash=-0.3)
    run = run_policy(ds, cfg, Policy(100, "none"), 12, 199, 20_000.0)
    m = metrics(run, 5)
    assert 25 < m["max_drawdown_pct"] < 31 and m["rolling_windows"] == 187 - 60 + 1
    assert m["worst_12m_pct"] < -20 and m["excess_pct"] > 0
    cfg2 = with_overrides(cfg, {"portfolio": {"backtest": {"start_month": ds.months[12]}}})
    sp = compute_split(ds, cfg2)
    assert (sp.start_i, sp.end_i) == (12, 199) and sp.is_end_i == 12 + int((199 - 12) * cfg.portfolio.backtest.in_sample_fraction)


def test_selection_respects_the_drawdown_limit():
    rows = [{"name": n, "m": {"cagr_pct": c, "max_drawdown_pct": d}} for n, c, d in
            [("deep but best", 11.0, 25.0), ("ok", 9.0, 14.0), ("ok tie deeper", 9.0, 14.9), ("ok worse", 8.5, 9.0)]]
    sel, flagged = select(rows, 15.0)
    assert sel["name"] == "ok" and not flagged
    sel, flagged = select(rows, 5.0)
    assert sel["name"] == "ok worse" and flagged  # none qualifies: smallest drawdown, flagged


def test_report_json_is_valid(cfg, tmp_path):
    from carrybot.portfolio.report import write_portfolio_report

    ds = synth_ds(n=300, crash_at=150, crash=-0.3)
    cfg2 = with_overrides(cfg, {"portfolio": {"backtest": {"start_month": ds.months[12]}}})
    sp = compute_split(ds, cfg2)
    rows = [{"policy": p, "name": p.name, "m": metrics(r := run_policy(ds, cfg2, p, sp.start_i, sp.is_end_i, 20_000.0), 10), "run": r}
            for p in (Policy(30, "none"), Policy(30, "equities"))]
    sel, flagged = select(rows, 15.0)
    oos = run_policy(ds, cfg2, sel["policy"], sp.is_end_i, sp.end_i, 20_000.0)
    full = run_policy(ds, cfg2, sel["policy"], sp.start_i, sp.end_i, 20_000.0)
    res = {"ds": ds, "split": sp, "rows": rows, "selected": sel, "flagged": flagged, "capital": 20_000.0, "ledger_note": "first",
           "oos": {"run": oos, "m": metrics(oos, 10), "hash": "abc"}, "full": {"run": full, "m": metrics(full, 10)}}
    path = write_portfolio_report(cfg2, res, str(tmp_path))
    assert "Out-of-sample" in path.read_text() and json.loads(path.with_suffix(".json").read_text())["selected"] == sel["name"]


def test_asx_bars_are_dated_in_sydney_time():
    """10:00 Sydney on 1 Dec 2026 (AEDT) is 23:00 UTC on 30 Nov: it must count as December."""
    t = int(datetime(2026, 11, 30, 23, 0, tzinfo=UTC).timestamp())
    raw = {"chart": {"result": [{"meta": {"symbol": "VAS.AX", "exchangeTimezoneName": "Australia/Sydney", "gmtoffset": 39600},
                                 "timestamp": [t], "indicators": {"quote": [{"close": [100.0]}], "adjclose": [{"adjclose": [100.0]}]},
                                 "events": {"dividends": {str(t): {"date": t, "amount": 1.0}}}}]}}
    s = pdata.parse_yahoo(raw)
    assert s.dates[0].isoformat() == "2026-12-01" and s.dividends[0][0].isoformat() == "2026-12-01"
    assert pdata.month_end(s.dates, s.close) == {"2026-12": 100.0}


def test_hold_out_history_flags_a_second_look_with_different_rules():
    from carrybot.portfolio.report import hold_out_history

    prior = [{"recorded_utc": "2026-11-28T01:56:00+00:00", "params_hash": "aaa", "net_pnl_aud_unwound": 24_859.0},
             {"recorded_utc": "2026-11-28T02:30:00+00:00", "params_hash": "bbb", "net_pnl_aud_unwound": 30_000.0, "label": "70% shares"}]
    same_only = hold_out_history({"prior": prior[:1], "oos": {"hash": "aaa"}, "capital": 20_000.0})
    assert len(same_only) == 1 and "the same rules" in same_only[0] and "A$44,859" in same_only[0]
    mixed = hold_out_history({"prior": prior, "oos": {"hash": "bbb"}, "capital": 20_000.0})
    assert "different rules (hash aaa)" in mixed[0] and "the same rules (70% shares)" in mixed[0]
    assert "no longer an untouched test" in mixed[1]
    assert hold_out_history({"prior": [], "oos": {"hash": "x"}, "capital": 1.0}) == []
