"""Backtest components on synthetic data (no network)."""

from __future__ import annotations

import hashlib
import io
import zipfile

import numpy as np
import pytest

from carrybot.backtest.data import ChecksumError, HistoricalData, parse_funding, parse_klines, verify_checksum
from carrybot.backtest.engine import BacktestSegment
from carrybot.backtest.fx_history import FxSeries
from carrybot.backtest.predicted import funding_formula, reconstruct
from carrybot.backtest.split import HoldoutLedger, compute_split
from carrybot.timeutil import MS_PER_H, MS_PER_MIN

H8 = 8 * MS_PER_H
T0 = 1_704_067_200_000  # 2024-01-01 00:00 UTC (a funding boundary)


def zipped(name: str, text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(name, text)
    return buf.getvalue()


def test_parse_klines_header_and_microseconds():
    with_header = "open_time,open,high,low,close,volume,close_time,quote_volume,count,a,b,c\n1704067200000,1,2,0.5,1.5,10,1,1,7,0,0,0\n"
    micro = "1735689600000000,3,4,2,3.5,10,1,1,0,0,0,0\n"
    a = parse_klines(zipped("a.csv", with_header), ("open", "close", "count"))
    b = parse_klines(zipped("b.csv", micro), ("open", "close", "count"))
    assert a["t"][0] == 1704067200000 and a["close"][0] == 1.5 and a["count"][0] == 7
    assert b["t"][0] == 1735689600000  # microseconds -> ms
    assert b["count"][0] == 0


def test_parse_funding_rounds_jitter():
    f = parse_funding(zipped("f.csv", "calc_time,funding_interval_hours,last_funding_rate\n1790812800001,8,0.00007981\n"))
    assert f["t"][0] == 1790812800000 and f["rate"][0] == pytest.approx(0.00007981)


def test_checksum_verification():
    blob = b"hello"
    good = (hashlib.sha256(blob).hexdigest() + "  file.zip\n").encode()
    verify_checksum(blob, good)
    with pytest.raises(ChecksumError):
        verify_checksum(b"tampered", good)


def test_funding_formula_matches_binance_rule():
    interest, clamp, cap = 0.0001, 0.0005, 0.003
    # small premium: the interest term dominates -> exactly 0.01%
    assert funding_formula(np.array([0.0002]), interest, clamp, cap)[0] == pytest.approx(0.0001)
    # deeply negative premium: P + clamp(I - P) = -0.001 + 0.0005
    assert funding_formula(np.array([-0.001]), interest, clamp, cap)[0] == pytest.approx(-0.0005)
    # capped
    assert funding_formula(np.array([0.01]), interest, clamp, cap)[0] == pytest.approx(cap)


def synthetic(days: int = 30, premium: float = 0.0008, settled: float = 0.0005, drift: float = 0.0, zero_trade_at: int | None = None) -> HistoricalData:
    n = days * 24 * 60
    px = 60_000.0 * (1 + drift * np.arange(n) / n)
    spot = px.copy()
    perp = px * (1 + premium)
    if zero_trade_at is not None:
        spot[zero_trade_at: zero_trade_at + 5] = np.nan  # what load() produces for zero-trade minutes
    ft = np.array([T0 + k * H8 for k in range(1, days * 3)], dtype=np.int64)
    return HistoricalData(
        t0=T0, n=n, spot_o=spot, spot_c=spot.copy(), perp_o=perp, perp_h=perp * (1 + 0.0005), perp_l=perp * (1 - 0.0005),
        perp_c=perp.copy(), mark_o=perp.copy(), mark_h=perp.copy(),
        mark_c=perp.copy(), prem_c=np.full(n, premium), funding_t=ft, funding_rate=np.full(len(ft), settled),
        funding_interval_h=np.full(len(ft), 8.0),
    )


def test_reconstruct_has_no_lookahead_and_converges(cfg):
    d = synthetic(days=3, premium=0.0)
    d.prem_c[: 8 * 60] = -0.001  # first interval deeply negative premium
    pred = reconstruct(d, cfg.backtest)
    # inside the second interval (premium back to 0), the prediction uses only that interval's minutes
    assert pred.per_minute[8 * 60 + 30] == pytest.approx(0.0001)
    # final reconstruction of the first interval: -0.001 + 0.0005
    assert pred.final_at_settlement[0] == pytest.approx(-0.0005)


def test_split_is_chronological_60_40(cfg):
    d = synthetic(days=50)
    s = compute_split(d, 0.6)
    assert s.n_is == int(len(d.funding_t) * 0.6) and s.n_is + s.n_oos == len(d.funding_t)
    assert s.is_end_idx == s.oos_start_idx
    last_is_t = int(d.funding_t[s.n_is - 1])
    assert d.time(s.is_end_idx - 1) == last_is_t  # IS includes its last settlement minute, OOS starts right after
    assert all(t >= d.time(s.oos_start_idx) for t in d.funding_t[s.n_is:])


def test_holdout_ledger_flags_repeated_peeking(tmp_path):
    led = HoldoutLedger(tmp_path / "ledger.json")
    w = "window"
    assert "first" in led.note(w, "aaa")
    led.record(w, "aaa", "cfg1", {"excess_vs_cash_aud": 1.0})
    assert "WARNING" not in led.note(w, "aaa")
    led.record(w, "bbb", "cfg2", {"excess_vs_cash_aud": 2.0})
    assert "WARNING" in led.note(w, "aaa")


def test_zero_trade_minutes_are_masked(tmp_path):
    from carrybot.backtest.data import month_range

    base = tmp_path / "h"
    t = np.array([T0 + i * MS_PER_MIN for i in range(10)], dtype=np.int64)
    counts = np.array([5, 5, 0, 0, 5, 5, 5, 5, 5, 5], dtype=np.float64)
    for series in ("spot", "perp"):
        (base / "BTCUSDT" / series).mkdir(parents=True)
        np.savez(base / "BTCUSDT" / series / "2024-01.npz", t=t, open=np.full(10, 1.0), high=np.full(10, 1.0), low=np.full(10, 1.0),
                 close=np.full(10, 1.0), count=counts)
    d = HistoricalData.load(base, month_range("2024-01", "2024-01"), "BTCUSDT")
    assert np.isnan(d.spot_c[2]) and np.isnan(d.perp_o[3]) and d.spot_c[4] == 1.0
    assert d.zero_trade_minutes == 4


def test_segment_enters_books_settled_funding_and_identity_holds(cfg):
    d = synthetic(days=20, premium=0.0008, settled=0.0005, drift=0.05)
    pred = reconstruct(d, cfg.backtest)
    seg = BacktestSegment(cfg, d, pred, FxSeries(None, 1.5), 0, d.n, "in-sample")
    res = seg.run()
    s = res.summary
    assert s["round_trips"] == 0 and s["open_at_end"]  # entered once, never exited
    trades = res.db.query("SELECT kind FROM trades")
    assert [t["kind"] for t in trades] == ["entry"]
    held = res.db.query("SELECT rate, amount_usdt, perp_qty, mark_price FROM funding_events WHERE perp_qty != 0")
    assert held and all(r["rate"] == 0.0005 for r in held)
    for r in held:
        assert r["amount_usdt"] == pytest.approx(-r["perp_qty"] * r["mark_price"] * 0.0005)
    p = seg.portfolio
    v = p.value(float(d.spot_c[-1]), float(d.mark_c[-1]))
    assert v.total_pnl_usdt == pytest.approx(v.funding_usdt - v.costs_usdt + v.price_pnl_usdt)
    assert s["funding_usdt"] > 0 and s["count_kills"] == 0
    # decisions were blocked until 21 settled rates existed (no warm-up history in this synthetic set)
    first_entry = res.db.query("SELECT ts_ms FROM trades WHERE kind='entry'")[0]["ts_ms"]
    assert first_entry >= T0 + 21 * H8 - cfg.strategy.decision_lead_s * 1000


def test_segment_stale_spot_minutes_block_and_do_not_fake_basis(cfg):
    d = synthetic(days=10, premium=0.0008, settled=0.0005, zero_trade_at=8 * 24 * 60)
    pred = reconstruct(d, cfg.backtest)
    res = BacktestSegment(cfg, d, pred, FxSeries(None, 1.5), 0, d.n, "in-sample").run()
    assert res.summary["count_kills"] == 0  # 5 stale minutes < kill threshold, and no basis computed on missing data


def test_holdout_ledger_separates_symbols_and_modules(tmp_path):
    led = HoldoutLedger(tmp_path / "ledger.json")
    led.record("w", "aaa", "c", {}, symbol="BTCUSDT", module="carry")
    assert "first" in led.note("w", "bbb", symbol="ETHUSDT", module="carry")
    assert "first" in led.note("w", "bbb", symbol="BTCUSDT", module="basis")
    assert "WARNING" in led.note("w", "bbb", symbol="BTCUSDT", module="carry")
